#!/usr/bin/env python3
"""task_state 单元测试：全部在临时目录运行，不碰真实任务。"""
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from task_state import DuplicateAction, TaskStateError, TaskStore, make_task_id

PLAN = [
    {"key": "inspect", "title": "检查现状", "acceptance": "有记录"},
    {"key": "produce", "title": "产出", "acceptance": "文件存在"},
    {"key": "send", "title": "外部发送", "idempotent": False},
]


class TaskStateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = TaskStore(Path(self.tmp.name) / "tasks")
        self.tid = make_task_id("demo", "msg-1", date="20261219")
        self.store.create(self.tid, "演示目标", PLAN, {"chat": "test"})

    def tearDown(self):
        self.tmp.cleanup()

    def test_deterministic_id_and_no_duplicate_create(self):
        self.assertEqual(self.tid, make_task_id("demo", "msg-1", date="20261219"))
        with self.assertRaises(TaskStateError):
            self.store.create(self.tid, "重复建档", PLAN)

    def test_happy_path_with_evidence(self):
        self.store.step_start(self.tid, "inspect")
        self.store.step_done(self.tid, "inspect", ["evidence/inspect.txt"])
        state = self.store.load(self.tid)
        self.assertEqual(state["status"], "running")
        self.assertEqual(state["completed"], {"inspect": ["evidence/inspect.txt"]})
        self.assertEqual(state["pending"], ["produce", "send"])
        self.assertEqual(state["resume"]["entry"], "produce")

    def test_done_requires_evidence_and_no_rerun(self):
        with self.assertRaises(TaskStateError):
            self.store.step_done(self.tid, "inspect", [])
        self.store.step_start(self.tid, "inspect")
        self.store.step_done(self.tid, "inspect", ["e.txt"])
        with self.assertRaises(TaskStateError):
            self.store.step_start(self.tid, "inspect")
        with self.assertRaises(TaskStateError):
            self.store.step_done(self.tid, "inspect", ["again.txt"])

    def test_illegal_transition_and_done_gate(self):
        with self.assertRaises(TaskStateError):
            self.store.transition(self.tid, "done")
        self.store.transition(self.tid, "running")
        self.store.transition(self.tid, "verifying")
        with self.assertRaises(TaskStateError):  # 步骤未完成
            self.store.transition(self.tid, "done")

    def test_attempt_limit(self):
        for _ in range(3):
            self.store.step_start(self.tid, "produce")
            self.store.step_fail(self.tid, "produce", "boom")
        with self.assertRaises(TaskStateError):
            self.store.step_start(self.tid, "produce")

    def test_version_optimistic_lock(self):
        state = self.store.load(self.tid)
        self.store.transition(self.tid, "running",
                              expected_version=state["version"])
        with self.assertRaises(TaskStateError):
            self.store.transition(self.tid, "blocked",
                                  expected_version=state["version"])

    def test_concurrent_writes_serialized(self):
        errors = []
        def worker(n):
            try:
                self.store.verifier_record(self.tid, {"passed": True, "n": n})
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
        threads = [threading.Thread(target=worker, args=(i,)) for i in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        state = self.store.load(self.tid)
        self.assertEqual(len(state["verifier_records"]), 10)
        # state.json 始终是合法 JSON（原子替换，无半截文件）
        json.loads((self.store.task_dir(self.tid) / "state.json").read_text())

    def test_lease_claim_and_expiry(self):
        self.store.claim(self.tid, "agent-a", ttl_seconds=60)
        with self.assertRaises(TaskStateError):
            self.store.claim(self.tid, "agent-b", ttl_seconds=60)
        self.store.release(self.tid, "agent-a")
        self.store.claim(self.tid, "agent-b", ttl_seconds=0)
        time.sleep(0.05)
        self.store.claim(self.tid, "agent-c", ttl_seconds=60)  # 过期可接管

    def test_external_action_dedupe(self):
        key = f"{self.tid}:send"
        self.store.external_intent(self.tid, key, "发一封邮件")
        with self.assertRaises(DuplicateAction):
            self.store.external_intent(self.tid, key, "再发一封")
        self.store.external_result(self.tid, key, "unknown")
        report = self.store.reconcile(self.tid)
        self.assertEqual(report["external_actions_needing_check"], [key])
        self.store.external_result(self.tid, key, "done", receipt="msg-42")
        report = self.store.reconcile(self.tid)
        self.assertEqual(report["external_actions_needing_check"], [])

    def test_reconcile_in_progress(self):
        self.store.step_start(self.tid, "inspect")   # 幂等
        self.store.step_start(self.tid, "send")      # 不幂等
        report = self.store.reconcile(self.tid)
        actions = {f["step"]: f["suggested_action"]
                   for f in report["in_progress_findings"]}
        self.assertIn("可重跑", actions["inspect"])
        self.assertIn("禁止直接重跑", actions["send"])

    def test_events_log_appended(self):
        self.store.step_start(self.tid, "inspect")
        lines = (self.store.task_dir(self.tid) / "events.jsonl").read_text().splitlines()
        events = [json.loads(line)["event"] for line in lines]
        self.assertEqual(events, ["created", "step_start"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
