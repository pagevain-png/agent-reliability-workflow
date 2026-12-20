#!/usr/bin/env python3
"""patrol 只读异常分类测试。"""
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from patrol import collect_task_anomalies


def state(status="running", verifier=None, blocker=None):
    return {
        "task_id": "demo",
        "status": status,
        "plan": [{"key": "a", "status": "done"}],
        "verifier_records": verifier or [],
        "blocker": blocker,
        "lease": None,
        "updated_at": "2026-12-19T23:00:00+08:00",
    }


class PatrolTest(unittest.TestCase):
    def types(self, s):
        return {item["type"] for item in collect_task_anomalies(s, time.time())}

    def test_unverified_complete(self):
        self.assertIn("unverified_complete", self.types(state()))

    def test_verified_unclosed(self):
        self.assertIn("verified_unclosed",
                      self.types(state(verifier=[{"passed": True}])))

    def test_blocked_without_blocker(self):
        self.assertIn("blocked_without_blocker",
                      self.types(state(status="blocked")))

    def test_done_task_not_reported_as_unverified(self):
        self.assertNotIn("unverified_complete", self.types(state(status="done")))


if __name__ == "__main__":
    unittest.main(verbosity=2)
