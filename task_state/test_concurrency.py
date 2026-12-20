#!/usr/bin/env python3
"""跨进程并发与租约接管测试（第二阶段前置小修）。"""
import json
import multiprocessing as mp
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from task_state import TaskStateError, TaskStore, make_task_id

PLAN = [{"key": "a", "title": "A"}, {"key": "b", "title": "B"}]


def _worker(root: str, tid: str, n: int) -> None:
    store = TaskStore(root)
    for i in range(5):
        store.verifier_record(tid, {"passed": True, "feedback": "ok", "worker": n, "i": i}, owner="vt-owner:verifier")


class ConcurrencyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "tasks"
        self.store = TaskStore(self.root)
        self.tid = make_task_id("conc", "msg-conc", date="20261219")
        self.store.create(self.tid, "并发测试", PLAN)

    def tearDown(self):
        self.tmp.cleanup()

    def test_cross_process_writes_serialized(self):
        before = self.store.load(self.tid)["version"]
        procs = [mp.Process(target=_worker, args=(str(self.root), self.tid, n))
                 for n in range(4)]
        for p in procs:
            p.start()
        for p in procs:
            p.join(30)
            self.assertEqual(p.exitcode, 0)
        state = self.store.load(self.tid)
        self.assertEqual(len(state["verifier_records"]), 20)
        self.assertEqual(state["version"], before + 20)
        events = (self.store.task_dir(self.tid) / "events.jsonl").read_text().splitlines()
        self.assertEqual(len(events), 21)  # created + 20
        for line in events:
            json.loads(line)

    def test_flock_blocks_other_process(self):
        lock = self.store.task_dir(self.tid) / "state.lock"
        holder = subprocess.Popen(
            [sys.executable, "-c",
             "import fcntl,time,sys;"
             "f=open(sys.argv[1],'a+');fcntl.flock(f,fcntl.LOCK_EX);time.sleep(2)",
             str(lock)])
        try:
            time.sleep(0.3)
            with self.assertRaises(TaskStateError):
                self.store._mutate(self.tid, "probe", lambda s: {},
                                   lock_timeout=0.5)
        finally:
            holder.wait(10)
        # 锁释放后恢复可写
        self.store.verifier_record(self.tid, {"passed": True, "feedback": "ok"}, owner="vt-owner:verifier")

    def test_stale_lease_holder_cannot_submit(self):
        self.store.claim(self.tid, "agent-old", ttl_seconds=0)
        time.sleep(0.05)
        # 过期持有者自己也不能提交
        with self.assertRaises(TaskStateError):
            self.store.step_start(self.tid, "a", owner="agent-old")
        # 新持有者接管，epoch 递增
        state = self.store.claim(self.tid, "agent-new", ttl_seconds=60)
        self.assertEqual(state["lease"]["epoch"], 2)
        # 旧持有者提交过期状态被拒绝
        with self.assertRaises(TaskStateError):
            self.store.step_start(self.tid, "a", owner="agent-old")
        # 无 owner 提交也被拒绝
        with self.assertRaises(TaskStateError):
            self.store.step_start(self.tid, "a")
        # 新持有者正常提交
        self.store.step_start(self.tid, "a", owner="agent-new")
        self.store.step_done(self.tid, "a", ["evidence/a.txt"], owner="agent-new")
        self.assertEqual(self.store.load(self.tid)["completed"],
                         {"a": ["evidence/a.txt"]})


if __name__ == "__main__":
    unittest.main(verbosity=2)
