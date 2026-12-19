#!/usr/bin/env python3
"""任务状态管理：state.json 唯一事实来源，events.jsonl 只追加日志。

设计约束（第一阶段，2026-12-19 项目批准）：
- 所有状态写入都经过本模块：文件锁 + 乐观锁 version + 原子替换。
- 步骤完成必须带证据；已完成步骤不可重跑；外部动作先记意图和幂等键。
- 只用标准库。状态文件是机器读的，不规定任何汇报格式。
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

SCHEMA_VERSION = 1
DEFAULT_ROOT = Path.home() / "workspace" / "tasks"
TASK_TRANSITIONS = {
    "planned": {"running", "blocked", "cancelled"},
    "running": {"verifying", "blocked", "failed", "cancelled"},
    "verifying": {"running", "done", "blocked", "failed"},
    "blocked": {"running", "cancelled"},
    "failed": {"running", "cancelled"},
    "done": set(),
    "cancelled": set(),
}
STEP_STATUSES = {"pending", "in_progress", "done", "failed", "blocked"}


class TaskStateError(Exception):
    pass


class DuplicateAction(TaskStateError):
    pass


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def make_task_id(slug: str, source_key: str, date: str | None = None) -> str:
    """确定性 task-id：同一来源重复建档会撞到同一个 id。"""
    clean = re.sub(r"[^a-z0-9-]+", "-", slug.lower()).strip("-") or "task"
    digest = hashlib.sha256(source_key.encode("utf-8")).hexdigest()[:8]
    day = date or datetime.now().strftime("%Y%m%d")
    return f"{day}-{clean}-{digest}"


def _atomic_write_json(path: Path, data: dict) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    dir_fd = os.open(path.parent, os.O_DIRECTORY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


class TaskStore:
    def __init__(self, root: Path | str = DEFAULT_ROOT):
        self.root = Path(root)

    # ---------- 路径 ----------
    def task_dir(self, task_id: str) -> Path:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", task_id):
            raise TaskStateError(f"非法 task_id: {task_id!r}")
        return self.root / task_id

    def state_path(self, task_id: str) -> Path:
        return self.task_dir(task_id) / "state.json"

    # ---------- 创建与读取 ----------
    def create(self, task_id: str, goal: str, plan: list[dict],
               source: dict | None = None) -> dict:
        if not goal.strip():
            raise TaskStateError("goal 不能为空")
        keys = [s.get("key") for s in plan]
        if len(keys) != len(set(keys)) or any(not k for k in keys):
            raise TaskStateError("plan 每步必须有唯一非空 key")
        tdir = self.task_dir(task_id)
        if self.state_path(task_id).exists():
            raise TaskStateError(f"任务已存在，不重复建档: {task_id}")
        (tdir / "evidence").mkdir(parents=True, exist_ok=True)
        steps = []
        for s in plan:
            steps.append({
                "key": s["key"],
                "title": s.get("title", s["key"]),
                "acceptance": s.get("acceptance", ""),
                "idempotent": bool(s.get("idempotent", True)),
                "status": "pending",
                "attempts": 0,
                "max_attempts": int(s.get("max_attempts", 3)),
                "evidence": [],
                "last_error": None,
            })
        state = {
            "schema_version": SCHEMA_VERSION,
            "task_id": task_id,
            "goal": goal,
            "source": source or {},
            "status": "planned",
            "plan": steps,
            "current_step": None,
            "completed": {},
            "pending": [s["key"] for s in steps],
            "evidence": [],
            "blocker": None,
            "resume": {"next_action": "开始第一步", "entry": None},
            "external_actions": {},
            "verifier_records": [],
            "lease": None,
            "lease_epoch": 0,
            "version": 1,
            "created_at": now_iso(),
            "updated_at": now_iso(),
        }
        self._validate(state)
        _atomic_write_json(self.state_path(task_id), state)
        self._append_event(task_id, "created", {"goal": goal})
        return state

    def load(self, task_id: str) -> dict:
        path = self.state_path(task_id)
        if not path.exists():
            raise TaskStateError(f"任务不存在: {task_id}")
        with open(path, encoding="utf-8") as fh:
            state = json.load(fh)
        self._validate(state)
        return state

    def list_tasks(self) -> list[str]:
        if not self.root.exists():
            return []
        return sorted(p.name for p in self.root.iterdir()
                      if (p / "state.json").exists())

    # ---------- 内部：锁 + 变更 ----------
    def _append_event(self, task_id: str, event: str, detail: dict) -> None:
        path = self.task_dir(task_id) / "events.jsonl"
        line = json.dumps({"at": now_iso(), "event": event, "detail": detail},
                          ensure_ascii=False)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
            fh.flush()
            os.fsync(fh.fileno())

    def _mutate(self, task_id: str, event: str, fn,
                expected_version: int | None = None,
                lock_timeout: float = 5.0,
                owner: str | None = None,
                enforce_lease: bool = True) -> dict:
        tdir = self.task_dir(task_id)
        tdir.mkdir(parents=True, exist_ok=True)
        lock_path = tdir / "state.lock"
        deadline = time.monotonic() + lock_timeout
        with open(lock_path, "a+") as lock_fh:
            while True:
                try:
                    fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TaskStateError(f"拿不到状态锁（{lock_timeout}s）: {task_id}")
                    time.sleep(0.05)
            state = self.load(task_id)
            lease = state.get("lease")
            if enforce_lease and lease:
                if lease["expires_at"] <= time.time():
                    raise TaskStateError("租约已过期，旧持有者不得提交状态；请重新 claim")
                if owner != lease["owner"]:
                    raise TaskStateError(
                        f"租约由 {lease['owner']} 持有，提交者 {owner!r} 无权写状态")
            if expected_version is not None and state["version"] != expected_version:
                raise TaskStateError(
                    f"version 冲突: 期望 {expected_version}，实际 {state['version']}，请重读后再改")
            detail = fn(state) or {}
            self._refresh_derived(state)
            self._validate(state)
            state["version"] += 1
            state["updated_at"] = now_iso()
            _atomic_write_json(self.state_path(task_id), state)
            self._append_event(task_id, event, detail)
            return state

    @staticmethod
    def _refresh_derived(state: dict) -> None:
        state["completed"] = {s["key"]: s["evidence"] for s in state["plan"]
                              if s["status"] == "done"}
        state["pending"] = [s["key"] for s in state["plan"]
                            if s["status"] in ("pending", "failed", "blocked")]
        in_progress = [s["key"] for s in state["plan"] if s["status"] == "in_progress"]
        state["current_step"] = in_progress[0] if in_progress else None
        evidence: list[str] = []
        for s in state["plan"]:
            evidence.extend(s["evidence"])
        state["evidence"] = evidence

    @staticmethod
    def _validate(state: dict) -> None:
        if state.get("schema_version") != SCHEMA_VERSION:
            raise TaskStateError("schema_version 不匹配")
        if state.get("status") not in TASK_TRANSITIONS:
            raise TaskStateError(f"非法任务状态: {state.get('status')}")
        for s in state.get("plan", []):
            if s.get("status") not in STEP_STATUSES:
                raise TaskStateError(f"非法步骤状态: {s}")
            if s["status"] == "done" and not s.get("evidence"):
                raise TaskStateError(f"步骤 {s['key']} 已完成但无证据")

    @staticmethod
    def _step(state: dict, key: str) -> dict:
        for s in state["plan"]:
            if s["key"] == key:
                return s
        raise TaskStateError(f"步骤不存在: {key}")

    # ---------- 任务级操作 ----------
    def transition(self, task_id: str, new_status: str,
                   blocker: str | None = None,
                   expected_version: int | None = None,
                   owner: str | None = None) -> dict:
        def fn(state):
            allowed = TASK_TRANSITIONS[state["status"]]
            if new_status not in allowed:
                raise TaskStateError(
                    f"非法状态转换: {state['status']} -> {new_status}")
            if new_status == "done":
                unfinished = [s["key"] for s in state["plan"] if s["status"] != "done"]
                if unfinished:
                    raise TaskStateError(f"还有未完成步骤，不能 done: {unfinished}")
            state["status"] = new_status
            if new_status == "blocked":
                state["blocker"] = {"reason": blocker or "未说明",
                                     "since": now_iso()}
                state["resume"] = {"next_action": "解决阻塞后恢复",
                                   "entry": state.get("current_step")}
            elif state.get("blocker") and new_status == "running":
                state["blocker"] = None
            return {"to": new_status, "blocker": blocker}
        return self._mutate(task_id, "transition", fn, expected_version, owner=owner)

    # ---------- 步骤级操作 ----------
    def step_start(self, task_id: str, key: str, owner: str | None = None) -> dict:
        def fn(state):
            step = self._step(state, key)
            if step["status"] == "done":
                raise TaskStateError(f"步骤 {key} 已完成，禁止重跑")
            if step["status"] == "in_progress":
                raise TaskStateError(f"步骤 {key} 已在执行中")
            if step["attempts"] >= step["max_attempts"]:
                raise TaskStateError(
                    f"步骤 {key} 尝试次数已达上限 {step['max_attempts']}")
            step["status"] = "in_progress"
            step["attempts"] += 1
            if state["status"] == "planned":
                state["status"] = "running"
            state["resume"] = {"next_action": f"完成步骤 {key}", "entry": key}
            return {"step": key, "attempt": step["attempts"]}
        return self._mutate(task_id, "step_start", fn, owner=owner)

    def step_done(self, task_id: str, key: str, evidence: list[str],
                  owner: str | None = None) -> dict:
        if not evidence:
            raise TaskStateError("步骤完成必须提供证据")
        def fn(state):
            step = self._step(state, key)
            if step["status"] == "done":
                raise TaskStateError(f"步骤 {key} 已完成，不重复记账")
            step["status"] = "done"
            step["evidence"] = list(evidence)
            step["last_error"] = None
            remaining = [s["key"] for s in state["plan"] if s["status"] != "done"]
            state["resume"] = {
                "next_action": f"开始步骤 {remaining[0]}" if remaining else "验收并交付",
                "entry": remaining[0] if remaining else None,
            }
            return {"step": key, "evidence": evidence}
        return self._mutate(task_id, "step_done", fn, owner=owner)

    def step_fail(self, task_id: str, key: str, error: str,
                  blocked: bool = False, owner: str | None = None) -> dict:
        def fn(state):
            step = self._step(state, key)
            if step["status"] == "done":
                raise TaskStateError(f"步骤 {key} 已完成，不能标失败")
            step["status"] = "blocked" if blocked else "failed"
            step["last_error"] = error
            state["resume"] = {"next_action": f"处理步骤 {key} 的失败",
                               "entry": key}
            return {"step": key, "error": error, "blocked": blocked}
        return self._mutate(task_id, "step_fail", fn, owner=owner)

    def step_reopen(self, task_id: str, key: str, reason: str,
                    owner: str | None = None) -> dict:
        """验证未通过时重开已完成步骤：保留旧证据记录，状态回 failed 待修复。"""
        def fn(state):
            step = self._step(state, key)
            if step["status"] != "done":
                raise TaskStateError(f"步骤 {key} 不是 done，无需重开")
            step.setdefault("evidence_history", []).append(
                {"evidence": list(step["evidence"]), "reopened_reason": reason,
                 "at": now_iso()})
            step["status"] = "failed"
            step["last_error"] = reason
            state["resume"] = {"next_action": f"修复步骤 {key}", "entry": key}
            return {"step": key, "reason": reason}
        return self._mutate(task_id, "step_reopen", fn, owner=owner)

    # ---------- 租约 ----------
    def claim(self, task_id: str, owner: str, ttl_seconds: int = 900) -> dict:
        def fn(state):
            lease = state.get("lease")
            if lease and lease["owner"] != owner and lease["expires_at"] > time.time():
                raise TaskStateError(f"任务已被 {lease['owner']} 认领，租约未过期")
            state["lease_epoch"] = int(state.get("lease_epoch", 0)) + 1
            state["lease"] = {"owner": owner, "epoch": state["lease_epoch"],
                              "heartbeat_at": time.time(),
                              "expires_at": time.time() + ttl_seconds}
            return {"owner": owner, "epoch": state["lease_epoch"]}
        return self._mutate(task_id, "claim", fn, enforce_lease=False)

    def heartbeat(self, task_id: str, owner: str, ttl_seconds: int = 900) -> dict:
        def fn(state):
            lease = state.get("lease")
            if not lease or lease["owner"] != owner:
                raise TaskStateError("没有可续期的租约（owner 不匹配）")
            lease["heartbeat_at"] = time.time()
            lease["expires_at"] = time.time() + ttl_seconds
            return {"owner": owner}
        return self._mutate(task_id, "heartbeat", fn, enforce_lease=False)

    def release(self, task_id: str, owner: str) -> dict:
        def fn(state):
            lease = state.get("lease")
            if lease and lease["owner"] != owner:
                raise TaskStateError("不能释放别人的租约")
            state["lease"] = None
            return {"owner": owner}
        return self._mutate(task_id, "release", fn, enforce_lease=False)

    # ---------- 外部动作防重复 ----------
    def external_intent(self, task_id: str, idempotency_key: str,
                        description: str, owner: str | None = None) -> dict:
        def fn(state):
            actions = state.setdefault("external_actions", {})
            if idempotency_key in actions:
                raise DuplicateAction(
                    f"外部动作已登记，禁止重复执行: {idempotency_key} "
                    f"（当前状态 {actions[idempotency_key]['status']}）")
            actions[idempotency_key] = {
                "description": description, "status": "intent",
                "receipt": None, "at": now_iso(),
            }
            return {"key": idempotency_key}
        return self._mutate(task_id, "external_intent", fn, owner=owner)

    def external_result(self, task_id: str, idempotency_key: str,
                        status: str, receipt: str | None = None,
                        owner: str | None = None) -> dict:
        if status not in ("done", "failed", "unknown"):
            raise TaskStateError(f"非法外部动作结果: {status}")
        def fn(state):
            actions = state.setdefault("external_actions", {})
            if idempotency_key not in actions:
                raise TaskStateError(f"外部动作未登记意图: {idempotency_key}")
            actions[idempotency_key]["status"] = status
            actions[idempotency_key]["receipt"] = receipt
            actions[idempotency_key]["result_at"] = now_iso()
            return {"key": idempotency_key, "status": status}
        return self._mutate(task_id, "external_result", fn, owner=owner)

    # ---------- Verifier 记录 ----------
    def verifier_record(self, task_id: str, record: dict,
                        owner: str | None = None) -> dict:
        def fn(state):
            entry = dict(record)
            entry.setdefault("at", now_iso())
            state.setdefault("verifier_records", []).append(entry)
            return {"passed": entry.get("passed")}
        return self._mutate(task_id, "verifier_record", fn, owner=owner)

    # ---------- 中断恢复对账 ----------
    def reconcile(self, task_id: str) -> dict:
        state = self.load(task_id)
        findings = []
        for step in state["plan"]:
            if step["status"] != "in_progress":
                continue
            if step["evidence"]:
                action = "证据已存在，补记 done"
            elif step["idempotent"]:
                action = "无证据且幂等，可重跑（先 step_fail 释放 in_progress）"
            else:
                action = "无证据且不幂等，先核查外部结果，禁止直接重跑"
            findings.append({"step": step["key"], "attempts": step["attempts"],
                             "suggested_action": action})
        unknown_external = [k for k, v in state.get("external_actions", {}).items()
                            if v["status"] in ("intent", "unknown")]
        return {
            "task_id": task_id,
            "status": state["status"],
            "current_step": state.get("current_step"),
            "blocker": state.get("blocker"),
            "resume": state.get("resume"),
            "in_progress_findings": findings,
            "external_actions_needing_check": unknown_external,
            "lease": state.get("lease"),
        }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="任务状态管理")
    parser.add_argument("--root", default=str(DEFAULT_ROOT))
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("init")
    p.add_argument("task_id"); p.add_argument("goal")
    p.add_argument("--plan", required=True, help="JSON 数组字符串")
    p.add_argument("--source", default="{}")

    p = sub.add_parser("show"); p.add_argument("task_id")
    p = sub.add_parser("list")
    p = sub.add_parser("transition")
    p.add_argument("task_id"); p.add_argument("status")
    p.add_argument("--blocker", default=None); p.add_argument("--owner", default=None)
    p = sub.add_parser("step-start"); p.add_argument("task_id"); p.add_argument("key"); p.add_argument("--owner", default=None)
    p = sub.add_parser("step-done")
    p.add_argument("task_id"); p.add_argument("key")
    p.add_argument("--owner", default=None); p.add_argument("evidence", nargs="+")
    p = sub.add_parser("step-fail")
    p.add_argument("task_id"); p.add_argument("key"); p.add_argument("error")
    p.add_argument("--blocked", action="store_true"); p.add_argument("--owner", default=None)
    p = sub.add_parser("reconcile"); p.add_argument("task_id")
    p = sub.add_parser("step-reopen")
    p.add_argument("task_id"); p.add_argument("key"); p.add_argument("reason")
    p.add_argument("--owner", default=None)
    for name in ("claim", "heartbeat", "release"):
        p = sub.add_parser(name); p.add_argument("task_id"); p.add_argument("owner")
        p.add_argument("--ttl", type=int, default=900)
    p = sub.add_parser("verifier-record")
    p.add_argument("task_id"); p.add_argument("record", help="JSON 对象字符串")
    p.add_argument("--owner", default=None)
    # 给写操作统一加 --owner（在各自 parser 上补）

    args = parser.parse_args(argv)
    store = TaskStore(args.root)
    try:
        if args.cmd == "init":
            out = store.create(args.task_id, args.goal, json.loads(args.plan),
                               json.loads(args.source))
        elif args.cmd == "show":
            out = store.load(args.task_id)
        elif args.cmd == "list":
            out = {"tasks": store.list_tasks()}
        elif args.cmd == "transition":
            out = store.transition(args.task_id, args.status, args.blocker, owner=args.owner)
        elif args.cmd == "step-start":
            out = store.step_start(args.task_id, args.key, owner=args.owner)
        elif args.cmd == "step-done":
            out = store.step_done(args.task_id, args.key, args.evidence, owner=args.owner)
        elif args.cmd == "step-fail":
            out = store.step_fail(args.task_id, args.key, args.error, args.blocked, owner=args.owner)
        elif args.cmd == "step-reopen":
            out = store.step_reopen(args.task_id, args.key, args.reason, owner=args.owner)
        elif args.cmd == "reconcile":
            out = store.reconcile(args.task_id)
        elif args.cmd == "claim":
            out = store.claim(args.task_id, args.owner, args.ttl)
        elif args.cmd == "heartbeat":
            out = store.heartbeat(args.task_id, args.owner, args.ttl)
        elif args.cmd == "release":
            out = store.release(args.task_id, args.owner)
        elif args.cmd == "verifier-record":
            out = store.verifier_record(args.task_id, json.loads(args.record),
                                        owner=args.owner)
        else:  # pragma: no cover
            parser.error("unknown command")
    except TaskStateError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
