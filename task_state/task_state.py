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

    @staticmethod
    def _latest_verifier(state: dict) -> dict | None:
        records = state.get("verifier_records") or []
        return records[-1] if records else None

    @classmethod
    def _require_done_gate(cls, state: dict) -> None:
        unfinished = [s["key"] for s in state["plan"] if s["status"] != "done"]
        if unfinished:
            raise TaskStateError(f"还有未完成步骤，不能 done: {unfinished}")
        latest = cls._latest_verifier(state)
        if not latest or latest.get("passed") is not True:
            raise TaskStateError("尚未通过独立 verifier，不能 done")

    @staticmethod
    def _claim_or_check_lease(state: dict, owner: str, ttl_seconds: int = 900) -> None:
        if not owner:
            raise TaskStateError("workflow 状态写入必须提供 owner")
        lease = state.get("lease")
        now = time.time()
        if lease and lease.get("owner") != owner and lease.get("expires_at", 0) > now:
            raise TaskStateError(
                f"租约由 {lease['owner']} 持有，提交者 {owner!r} 无权写状态")
        if not lease or lease.get("owner") != owner or lease.get("expires_at", 0) <= now:
            state["lease_epoch"] = int(state.get("lease_epoch", 0)) + 1
            state["lease"] = {
                "owner": owner,
                "epoch": state["lease_epoch"],
                "heartbeat_at": now,
                "expires_at": now + ttl_seconds,
            }
        else:
            lease["heartbeat_at"] = now
            lease["expires_at"] = now + ttl_seconds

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
                self._require_done_gate(state)
            state["status"] = new_status
            if new_status == "blocked":
                state["blocker"] = {"reason": (blocker or "未说明")[:2000],
                                     "since": now_iso()}
                state["resume"] = {"next_action": "确认 blocker 已实际解除后恢复",
                                   "entry": state.get("current_step"),
                                   "requires_blocker_resolution": True}
            elif state.get("blocker") and new_status == "running":
                state["blocker"] = None
            return {"to": new_status, "blocker": blocker}
        return self._mutate(task_id, "transition", fn, expected_version, owner=owner)

    # ---------- verified-task 状态同步 ----------
    # state schema 仍为 v1；workflow/blocker/resume/verifier 的新增键是
    # 向后兼容的可选扩展，旧代码会忽略未知键，旧 state 缺少这些键也可读。
    def workflow_register(self, task_id: str, executor_owner: str,
                          verifier_owner: str,
                          verifier_token_hash: str | None = None) -> dict:
        if not executor_owner or not verifier_owner:
            raise TaskStateError("executor_owner 和 verifier_owner 不能为空")
        if executor_owner == verifier_owner:
            raise TaskStateError("verifier_owner 必须不同于 executor_owner")
        if verifier_token_hash is not None and not re.fullmatch(
                r"[0-9a-f]{64}", verifier_token_hash):
            raise TaskStateError("verifier_token_hash 必须是 SHA-256 十六进制摘要")
        def fn(state):
            if state["status"] in ("done", "cancelled"):
                raise TaskStateError(f"任务已 {state['status']}，不能登记 workflow")
            self._claim_or_check_lease(state, executor_owner)
            workflow = state.setdefault("workflow", {})
            workflow.update({
                "executor_owner": executor_owner,
                "verifier_owner": verifier_owner,
                "status": "blocked" if state["status"] == "blocked" else "running",
                "updated_at": now_iso(),
            })
            if verifier_token_hash is not None:
                workflow["verifier_token_hash"] = verifier_token_hash
            if state["status"] == "planned":
                state["status"] = "running"
            return {"executor_owner": executor_owner,
                    "verifier_owner": verifier_owner,
                    "status": state["status"]}
        return self._mutate(task_id, "workflow_register", fn, enforce_lease=False)

    def workflow_blocked(self, task_id: str, reason: str, owner: str,
                         phase: str | None = None, entry: str | None = None,
                         requires: list[str] | None = None) -> dict:
        def fn(state):
            if state["status"] in ("done", "cancelled"):
                raise TaskStateError(f"任务已 {state['status']}，不能标记 blocked")
            workflow = state.setdefault("workflow", {})
            allowed_owners = {workflow.get("executor_owner"),
                              workflow.get("verifier_owner")}
            allowed_owners.discard(None)
            if allowed_owners and owner not in allowed_owners:
                raise TaskStateError("只有已登记的 executor/verifier owner 可登记 blocker")
            # verifier 登记 blocker 时不夺取 executor 的有效租约；其余情况
            # 按普通租约规则检查或接管过期租约。
            lease = state.get("lease")
            if not (owner == workflow.get("verifier_owner") and lease
                    and lease.get("owner") == workflow.get("executor_owner")
                    and lease.get("expires_at", 0) > time.time()):
                self._claim_or_check_lease(state, owner)
            state["status"] = "blocked"
            state["blocker"] = {
                "reason": (reason or "未说明")[:2000],
                "since": now_iso(),
                "phase": phase,
                "entry": entry or state.get("current_step"),
                "requires": list(requires or []),
            }
            state["resume"] = {
                "next_action": "确认 blocker 已实际解除后恢复",
                "entry": entry or state.get("current_step"),
                "requires_blocker_resolution": True,
            }
            workflow["status"] = "blocked"
            workflow["updated_at"] = now_iso()
            return {"status": "blocked", "phase": phase,
                    "reason": state["blocker"]["reason"]}
        return self._mutate(task_id, "workflow_blocked", fn, enforce_lease=False)

    def workflow_resume(self, task_id: str, owner: str,
                        resolution_evidence: str) -> dict:
        if not resolution_evidence or not resolution_evidence.strip():
            raise TaskStateError("恢复 blocked 任务必须提供 blocker 已解除的证据")
        def fn(state):
            if state["status"] != "blocked":
                raise TaskStateError(f"任务状态为 {state['status']}，不是 blocked")
            workflow = state.setdefault("workflow", {})
            executor_owner = workflow.get("executor_owner")
            if executor_owner and owner != executor_owner:
                raise TaskStateError("只有已登记的 executor owner 可恢复 workflow")
            self._claim_or_check_lease(state, owner)
            previous_blocker = state.get("blocker")
            state["status"] = "running"
            state["blocker"] = None
            all_done = all(s["status"] == "done" for s in state["plan"])
            latest = self._latest_verifier(state)
            if all_done and (not latest or latest.get("passed") is not True):
                next_action = "补独立验证"
            elif all_done:
                next_action = "验证已通过，只收尾"
            else:
                next_action = "继续未完成步骤"
            state["resume"] = {"next_action": next_action,
                               "entry": state.get("current_step"),
                               "requires_blocker_resolution": False}
            workflow["status"] = "running"
            workflow["updated_at"] = now_iso()
            workflow["last_blocker_resolution"] = {
                "evidence": resolution_evidence.strip()[:2000],
                "previous_blocker": previous_blocker,
                "at": now_iso(),
            }
            return {"status": "running", "next_action": next_action}
        return self._mutate(task_id, "workflow_resume", fn, enforce_lease=False)

    def workflow_done(self, task_id: str, owner: str) -> dict:
        def fn(state):
            if state["status"] == "done":
                return {"status": "done", "already_done": True}
            if state["status"] == "cancelled":
                raise TaskStateError("任务已 cancelled，不能标记 done")
            workflow = state.setdefault("workflow", {})
            executor_owner = workflow.get("executor_owner")
            if executor_owner and owner != executor_owner:
                raise TaskStateError("只有已登记的 executor owner 可收尾 workflow")
            self._claim_or_check_lease(state, owner)
            self._require_done_gate(state)
            state["status"] = "done"
            state["blocker"] = None
            state["resume"] = {"next_action": "已交付", "entry": None,
                               "requires_blocker_resolution": False}
            workflow["status"] = "done"
            workflow["updated_at"] = now_iso()
            state["lease"] = None
            return {"status": "done", "already_done": False}
        return self._mutate(task_id, "workflow_done", fn, enforce_lease=False)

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
            latest = self._latest_verifier(state)
            if latest and latest.get("passed") is True:
                state.setdefault("verifier_records", []).append({
                    "passed": False,
                    "feedback": f"步骤 {key} 已重开，旧 verifier 通过记录失效",
                    "invalidated": True,
                    "at": now_iso(),
                })
            if state.get("workflow"):
                state["workflow"]["status"] = "running"
                state["workflow"]["updated_at"] = now_iso()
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
                        owner: str | None = None,
                        verifier_token: str | None = None) -> dict:
        if not isinstance(record, dict):
            raise TaskStateError("verifier record 必须是对象")
        if not isinstance(record.get("passed"), bool):
            raise TaskStateError("verifier record.passed 必须是布尔值")
        if not isinstance(record.get("feedback", ""), str):
            raise TaskStateError("verifier record.feedback 必须是字符串")
        checked = record.get("checked_evidence", [])
        if not isinstance(checked, list) or not all(
                isinstance(item, str) for item in checked):
            raise TaskStateError("verifier record.checked_evidence 必须是字符串数组")
        def fn(state):
            workflow = state.get("workflow") or {}
            executor_owner = workflow.get("executor_owner")
            verifier_owner = workflow.get("verifier_owner")
            if not owner:
                raise TaskStateError("verifier record 必须提供 verifier owner")
            if executor_owner and owner == executor_owner:
                raise TaskStateError("executor owner 不能写入 verifier 结果")
            if verifier_owner and owner != verifier_owner:
                raise TaskStateError("只有已登记的 verifier owner 可写入 verifier 结果")
            if not verifier_owner and not owner.endswith(":verifier"):
                raise TaskStateError("未登记 workflow 时 verifier owner 必须以 :verifier 结尾")
            token_hash = workflow.get("verifier_token_hash")
            if token_hash:
                if not verifier_token:
                    raise TaskStateError("verifier record 缺少 verifier token")
                actual = hashlib.sha256(verifier_token.encode()).hexdigest()
                if actual != token_hash:
                    raise TaskStateError("verifier token 不匹配")
            entry = dict(record)
            entry["feedback"] = entry.get("feedback", "")[:4000]
            entry["checked_evidence"] = list(checked)
            entry["verifier_owner"] = owner
            entry.setdefault("at", now_iso())
            state.setdefault("verifier_records", []).append(entry)
            return {"passed": entry.get("passed"), "verifier_owner": owner}
        # verifier 与 executor 使用不同 owner；不能用 executor 的租约规则
        # 把独立验证者挡在外面。权限由上面的登记 owner + token 校验。
        return self._mutate(task_id, "verifier_record", fn, enforce_lease=False)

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
        all_done = all(s["status"] == "done" for s in state["plan"])
        latest = self._latest_verifier(state)
        verifier_passed = bool(latest and latest.get("passed") is True)
        needs_verification = bool(all_done and not verifier_passed
                                  and state["status"] != "done")
        verified_unclosed = bool(all_done and verifier_passed
                                 and state["status"] != "done")
        if state["status"] == "blocked":
            next_action = "先确认 blocker 已实际解除，再 workflow-resume"
        elif needs_verification:
            next_action = "补独立验证"
        elif verified_unclosed:
            next_action = "验证已通过，只收尾"
        else:
            next_action = (state.get("resume") or {}).get("next_action")
        return {
            "task_id": task_id,
            "status": state["status"],
            "current_step": state.get("current_step"),
            "blocker": state.get("blocker"),
            "resume": state.get("resume"),
            "needs_verification": needs_verification,
            "verified_unclosed": verified_unclosed,
            "blocker_requires_resolution": state["status"] == "blocked",
            "next_action": next_action,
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
    p.add_argument("--verifier-token", default=None)
    p = sub.add_parser("workflow-register")
    p.add_argument("task_id"); p.add_argument("executor_owner")
    p.add_argument("verifier_owner")
    p.add_argument("--verifier-token-hash", default=None)
    p = sub.add_parser("workflow-blocked")
    p.add_argument("task_id"); p.add_argument("reason")
    p.add_argument("--owner", required=True); p.add_argument("--phase", default=None)
    p.add_argument("--entry", default=None); p.add_argument("--requires", default="[]")
    p = sub.add_parser("workflow-resume")
    p.add_argument("task_id"); p.add_argument("resolution_evidence")
    p.add_argument("--owner", required=True)
    p = sub.add_parser("workflow-done")
    p.add_argument("task_id"); p.add_argument("--owner", required=True)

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
                                        owner=args.owner,
                                        verifier_token=args.verifier_token)
        elif args.cmd == "workflow-register":
            out = store.workflow_register(
                args.task_id, args.executor_owner, args.verifier_owner,
                verifier_token_hash=args.verifier_token_hash)
        elif args.cmd == "workflow-blocked":
            out = store.workflow_blocked(
                args.task_id, args.reason, owner=args.owner, phase=args.phase,
                entry=args.entry, requires=json.loads(args.requires))
        elif args.cmd == "workflow-resume":
            out = store.workflow_resume(
                args.task_id, owner=args.owner,
                resolution_evidence=args.resolution_evidence)
        elif args.cmd == "workflow-done":
            out = store.workflow_done(args.task_id, owner=args.owner)
        else:  # pragma: no cover
            parser.error("unknown command")
    except TaskStateError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
