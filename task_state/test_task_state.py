#!/usr/bin/env python3
"""task_state 单元测试：全部在临时目录运行，不碰真实任务。"""
import hashlib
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
                self.store.verifier_record(self.tid, {"passed": True, "feedback": "ok", "n": n}, owner="vt-owner:verifier")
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

    def _complete_all_steps(self):
        for key in ("inspect", "produce", "send"):
            self.store.step_start(self.tid, key)
            self.store.step_done(self.tid, key, [f"evidence/{key}.txt"])

    def test_done_requires_latest_verifier_pass(self):
        self._complete_all_steps()
        self.store.transition(self.tid, "verifying")
        with self.assertRaises(TaskStateError):
            self.store.transition(self.tid, "done")
        self.store.verifier_record(
            self.tid, {"passed": False, "feedback": "证据不足"},
            owner="vt-owner:verifier")
        with self.assertRaises(TaskStateError):
            self.store.transition(self.tid, "done")
        self.store.verifier_record(
            self.tid, {"passed": True, "feedback": "通过",
                       "checked_evidence": ["evidence/inspect.txt"]},
            owner="vt-owner:verifier")
        state = self.store.transition(self.tid, "done")
        self.assertEqual(state["status"], "done")

    def test_workflow_blocked_idempotent_and_resume_requires_evidence(self):
        token = "verifier-secret-for-test"
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        self.store.workflow_register(self.tid, "vt-owner", "vt-owner:verifier",
                                     verifier_token_hash=token_hash)
        state = self.store.workflow_blocked(
            self.tid, "等待用户批准", owner="vt-owner", phase="produce",
            entry="send", requires=["用户明确批准"])
        self.assertEqual(state["status"], "blocked")
        self.assertEqual(state["blocker"]["phase"], "produce")
        self.assertTrue(state["resume"]["requires_blocker_resolution"])
        state = self.store.workflow_blocked(
            self.tid, "仍等待用户批准", owner="vt-owner", phase="produce")
        self.assertEqual(state["blocker"]["reason"], "仍等待用户批准")
        with self.assertRaises(TaskStateError):
            self.store.workflow_resume(self.tid, owner="vt-owner",
                                       resolution_evidence="")
        state = self.store.workflow_resume(
            self.tid, owner="vt-owner",
            resolution_evidence="用户已在当前对话明确批准")
        self.assertEqual(state["status"], "running")
        self.assertIsNone(state["blocker"])
        self.assertEqual(
            state["workflow"]["last_blocker_resolution"]["evidence"],
            "用户已在当前对话明确批准")

    def test_verifier_permission_and_token(self):
        token = "verifier-secret-for-test"
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        self.store.workflow_register(self.tid, "vt-owner", "vt-owner:verifier",
                                     verifier_token_hash=token_hash)
        record = {"passed": True, "feedback": "通过", "checked_evidence": []}
        with self.assertRaises(TaskStateError):
            self.store.verifier_record(self.tid, record, owner="vt-owner",
                                       verifier_token=token)
        with self.assertRaises(TaskStateError):
            self.store.verifier_record(self.tid, record,
                                       owner="vt-owner:verifier",
                                       verifier_token="wrong")
        with self.assertRaises(TaskStateError):
            self.store.verifier_record(
                self.tid, {"passed": "yes", "feedback": "bad"},
                owner="vt-owner:verifier", verifier_token=token)
        state = self.store.verifier_record(
            self.tid, record, owner="vt-owner:verifier", verifier_token=token)
        self.assertEqual(state["verifier_records"][-1]["verifier_owner"],
                         "vt-owner:verifier")

    def test_step_reopen_invalidates_verifier_pass(self):
        self._complete_all_steps()
        self.store.verifier_record(
            self.tid, {"passed": True, "feedback": "通过"},
            owner="vt-owner:verifier")
        self.store.step_reopen(self.tid, "produce", "发现证据错误")
        latest = self.store.load(self.tid)["verifier_records"][-1]
        self.assertFalse(latest["passed"])
        self.assertTrue(latest["invalidated"])

    def test_workflow_done_closes_verified_unclosed_and_is_idempotent(self):
        token = "verifier-secret-for-test"
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        self.store.workflow_register(self.tid, "vt-owner", "vt-owner:verifier",
                                     verifier_token_hash=token_hash)
        for key in ("inspect", "produce", "send"):
            self.store.step_start(self.tid, key, owner="vt-owner")
            self.store.step_done(self.tid, key, [f"evidence/{key}.txt"],
                                 owner="vt-owner")
        report = self.store.reconcile(self.tid)
        self.assertTrue(report["needs_verification"])
        with self.assertRaises(TaskStateError):
            self.store.workflow_done(self.tid, owner="vt-owner")
        self.store.verifier_record(
            self.tid, {"passed": True, "feedback": "通过",
                       "checked_evidence": ["evidence/produce.txt"]},
            owner="vt-owner:verifier", verifier_token=token)
        report = self.store.reconcile(self.tid)
        self.assertTrue(report["verified_unclosed"])
        state = self.store.workflow_done(self.tid, owner="vt-owner")
        self.assertEqual(state["status"], "done")
        self.assertIsNone(state["lease"])
        state = self.store.workflow_done(self.tid, owner="vt-owner")
        self.assertEqual(state["status"], "done")

    def test_legacy_done_without_verifier_still_loads(self):
        state_path = self.store.state_path(self.tid)
        state = json.loads(state_path.read_text())
        state["status"] = "done"
        state["verifier_records"] = []
        state_path.write_text(json.dumps(state, ensure_ascii=False))
        loaded = self.store.load(self.tid)
        self.assertEqual(loaded["status"], "done")


if __name__ == "__main__":
    unittest.main(verbosity=2)
