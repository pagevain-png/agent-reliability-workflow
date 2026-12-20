#!/usr/bin/env python3
"""只读巡检:卡住任务 / 自改进变更 / 人格文件哈希 / 渠道规则脱节。

阈值(避免误报正常长任务):
- 租约过期: lease 已过期超过 15 分钟,且任务仍 running/verifying
- blocked 超时: blocker.since 超过 2 小时
- 无心跳: 有 in_progress 步骤、state 超过 2 小时未更新、且租约已过期
  (三者同时满足才报;正常长任务有租约续期或状态更新,不会误报)
- 人格哈希: 与基准不一致只报告,不恢复不覆盖
- 渠道脱节: 渠道上下文快照比人格源文件旧超过 1 天
输出 JSON;anomalies 为空表示无异常。
"""
import hashlib, json, os, time
from datetime import datetime
from pathlib import Path

HOME = Path.home()
# 路径可配置:环境变量覆盖,默认值与 Muse 布局兼容;通用部署按本地结构设置
def _path(env, default):
    return Path(os.environ.get(env, str(default))).expanduser()
LEASE_GRACE = 900
BLOCKED_TIMEOUT = 7200
NO_HEARTBEAT = 7200

def sha(p): return hashlib.sha256(p.read_bytes()).hexdigest()

def collect_task_anomalies(s, now):
    """只读检查单个 task_state；不恢复、不重启、不改状态。"""
    anomalies = []
    tid = s.get("task_id", "unknown")
    lease = s.get("lease")
    lease_expired_long = bool(lease and now - lease.get("expires_at", now) > LEASE_GRACE)
    if lease_expired_long and s.get("status") in ("running", "verifying"):
        anomalies.append({"type": "lease_expired", "task": tid,
                          "detail": f"租约过期超过{LEASE_GRACE//60}分钟,状态{s['status']}"})
    blocker = s.get("blocker")
    if s.get("status") == "blocked" and not blocker:
        anomalies.append({"type": "blocked_without_blocker", "task": tid,
                          "detail": "任务状态为 blocked，但 blocker 为空"})
    if blocker and blocker.get("since"):
        try:
            since = datetime.fromisoformat(blocker["since"]).timestamp()
            if now - since > BLOCKED_TIMEOUT:
                anomalies.append({"type": "blocked_timeout", "task": tid,
                                  "detail": blocker.get("reason", "")})
        except ValueError:
            pass
    plan = s.get("plan", [])
    all_done = bool(plan) and all(x.get("status") == "done" for x in plan)
    records = s.get("verifier_records") or []
    latest = records[-1] if records else None
    verifier_passed = bool(latest and latest.get("passed") is True)
    if all_done and s.get("status") != "done" and not verifier_passed:
        anomalies.append({"type": "unverified_complete", "task": tid,
                          "detail": "步骤全部 done，但最新 verifier 未通过，需要补独立验证"})
    if all_done and s.get("status") != "done" and verifier_passed:
        anomalies.append({"type": "verified_unclosed", "task": tid,
                          "detail": "最新 verifier 已通过，但任务状态尚未 done，只需收尾"})
    in_prog = [x["key"] for x in plan if x.get("status") == "in_progress"]
    if in_prog and lease and lease.get("expires_at", now) < now:
        try:
            updated = datetime.fromisoformat(s["updated_at"]).timestamp()
            if now - updated > NO_HEARTBEAT:
                anomalies.append({"type": "no_heartbeat", "task": tid,
                                  "detail": f"步骤{in_prog}超过2小时无更新且租约过期"})
        except (ValueError, KeyError):
            pass
    return anomalies

def main():
    anomalies = []
    now = time.time()
    tasks_root = _path("PATROL_TASKS_ROOT", HOME / "workspace/tasks")
    for state_path in sorted(tasks_root.glob("*/state.json")):
        try:
            s = json.loads(state_path.read_text())
        except Exception as e:
            anomalies.append({"type": "state_unreadable", "task": state_path.parent.name, "detail": str(e)})
            continue
        anomalies.extend(collect_task_anomalies(s, now))
    # 自改进 NOTES 近 25 小时内有更新 -> 提示查看(不判断对错)
    si = _path("PATROL_SELF_IMPROVEMENT_DIR", HOME / "workspace/self_improvement")
    if si.exists():
        for notes in si.glob("*/NOTES.md"):
            if now - notes.stat().st_mtime < 90000:
                anomalies.append({"type": "self_improvement_recent", "task": notes.parent.name,
                                  "detail": "NOTES 近25小时内更新,请核对是否涉及人格/核心规则"})
    # 人格哈希
    baseline = _path("PATROL_PERSONALITY_BASELINE", HOME / "workspace/tasks/phase3/personality-hashes-before.txt")
    if baseline.exists():
        for line in baseline.read_text().splitlines():
            parts = line.split()
            if len(parts) == 2:
                expected, path = parts
                p = Path(path)
                if p.exists() and sha(p) != expected:
                    anomalies.append({"type": "personality_hash_changed", "task": p.name,
                                      "detail": "哈希与第三阶段基准不一致,只报告不恢复"})
    # 渠道规则脱节
    shared = _path("PATROL_CHANNEL_CONTEXT", HOME / "hooks/state/shared-context.md")
    soul = _path("PATROL_PERSONA_FILE", HOME / "PERSONA.md")
    if shared.exists() and soul.exists():
        if soul.stat().st_mtime - shared.stat().st_mtime > 86400:
            anomalies.append({"type": "channel_context_stale", "task": "shared-context",
                              "detail": "渠道上下文快照比人格源文件旧超过1天"})
    print(json.dumps({"checked_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                      "anomalies": anomalies}, ensure_ascii=False, indent=2))

if __name__ == "__main__":
    main()
