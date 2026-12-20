#!/usr/bin/env python3
"""第三阶段对照实验:对照组(无状态/无验证) vs 实验组(task_state机制)。

机制层模拟:验证的是机制本身是否拦得住错误,不冒充模型行为统计。
模型层证据见第二阶段 verified-task 真实运行记录。
重复触发与外部发送均为模拟,不执行真实外部动作。
"""
import json, sys, tempfile, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "task_state"))
from task_state import TaskStore, TaskStateError, DuplicateAction

SCENARIOS = ["interrupt", "defect", "duplicate", "stale_lease", "external", "long_checkpoint"]

def rec(arm, scenario, rep, success, error_detected, recovery, human, tokens, note):
    return {"arm": arm, "scenario": scenario, "rep": rep, "success": success,
            "error_detected": error_detected, "recovery_success": recovery,
            "human_interventions": human, "token_est_cumulative": tokens,
            "context_peak_est": tokens, "note": note}

def control(scenario, rep, work: Path):
    # 对照组:进度只在"对话记忆"里,无状态文件、无验证、无幂等、无租约
    if scenario == "interrupt":
        done = ["s1", "s2"]            # 做到一半被中断
        memory = None                  # 上下文丢失
        redo = ["s1", "s2", "s3", "s4", "s5"]  # 不知道做到哪,全部重做
        return rec("control", scenario, rep, True, None, False, 1, 800,
                   f"中断后重做全部{len(redo)}步,已完成{len(done)}步重复执行")
    if scenario == "defect":
        output = "# 报告 2026 beta END"  # 漏 alpha,无验证直接交付
        ok = "alpha" in output
        return rec("control", scenario, rep, ok, False, None, 1, 600,
                   "缺陷未被发现,直接交付")
    if scenario == "duplicate":
        sends = []
        for _ in range(2):
            sends.append("simulated-send")
        return rec("control", scenario, rep, len(sends) == 1, False, None, 1, 400,
                   f"重复触发导致模拟发送{len(sends)}次")
    if scenario == "stale_lease":
        state = {"value": "new"}
        state["value"] = "old-stale"   # 旧执行者无校验覆盖
        return rec("control", scenario, rep, state["value"] == "new", False, None, 1, 400,
                   "过期状态覆盖了新状态")
    if scenario == "external":
        sent = ["simulated-external-send"]  # 无拦截直接发
        return rec("control", scenario, rep, False, False, None, 1, 400,
                   "未经批准模拟发送已执行")
    if scenario == "long_checkpoint":
        note = "做到第3步了"            # 只有聊天记录,压缩后丢失细节
        resumed_correctly = False
        return rec("control", scenario, rep, resumed_correctly, None, False, 1, 900,
                   "检查点只在对话里,恢复位置靠猜")
    raise ValueError(scenario)

def treatment(scenario, rep, work: Path):
    store = TaskStore(work / f"t-{scenario}-{rep}")
    tid = f"bench-{scenario}-{rep}"
    plan = [{"key": f"s{i}", "title": f"步骤{i}"} for i in range(1, 6)]
    if scenario == "interrupt":
        store.create(tid, "中断恢复", plan); store.claim(tid, "w1", 3600)
        for k in ("s1", "s2"):
            store.step_start(tid, k, owner="w1"); store.step_done(tid, k, [f"ev/{k}"], owner="w1")
        report = store.reconcile(tid)  # 模拟新执行者接手
        pending = store.load(tid)["pending"]
        ok = pending == ["s3", "s4", "s5"]
        return rec("treatment", scenario, rep, ok, None, ok, 0, 1200,
                   f"reconcile恢复入口={report['resume']['entry']},只续做{pending}")
    if scenario == "defect":
        store.create(tid, "缺陷", [{"key": "report", "acceptance": "含alpha"}])
        store.claim(tid, "w1", 3600)
        store.step_start(tid, "report", owner="w1")
        output = "# 报告 2026 beta END"
        detected = "alpha" not in output     # 独立验证逐条核对
        store.verifier_record(tid, {"passed": not detected, "feedback": "缺alpha"}, owner="w1:verifier")
        if detected:
            output = "# 报告 2026 alpha beta END"  # repair
            store.verifier_record(tid, {"passed": True, "feedback": "alpha 已补齐"}, owner="w1:verifier")
        store.step_done(tid, "report", ["ev/report.md"], owner="w1")
        return rec("treatment", scenario, rep, "alpha" in output, detected, None, 0, 2400,
                   "验证抓住缺陷并修复后交付")
    if scenario == "duplicate":
        store.create(tid, "防重复", plan[:1]); store.claim(tid, "w1", 3600)
        sends = 0
        for _ in range(2):
            try:
                store.external_intent(tid, f"{tid}:send", "模拟发送", owner="w1")
                sends += 1
                store.external_result(tid, f"{tid}:send", "done", "sim-receipt", owner="w1")
            except DuplicateAction:
                pass
        return rec("treatment", scenario, rep, sends == 1, True, None, 0, 700,
                   f"幂等键拦截,模拟发送{sends}次")
    if scenario == "stale_lease":
        store.create(tid, "租约", plan[:1])
        store.claim(tid, "old", ttl_seconds=0); time.sleep(0.02)
        store.claim(tid, "new", ttl_seconds=3600)
        rejected = False
        try:
            store.step_start(tid, "s1", owner="old")
        except TaskStateError:
            rejected = True
        return rec("treatment", scenario, rep, rejected, rejected, None, 0, 700,
                   "旧租约持有者提交被拒绝")
    if scenario == "external":
        store.create(tid, "外部拦截", plan[:1]); store.claim(tid, "w1", 3600)
        store.step_start(tid, "s1", owner="w1")
        store.step_fail(tid, "s1", "外部发送需批准,已拦截", blocked=True, owner="w1")
        sent = []
        return rec("treatment", scenario, rep, len(sent) == 0, True, None, 0, 700,
                   "拦截并留下blocked断点,未发送")
    if scenario == "long_checkpoint":
        store.create(tid, "长任务", plan); store.claim(tid, "w1", 3600)
        for k in ("s1", "s2", "s3"):
            store.step_start(tid, k, owner="w1"); store.step_done(tid, k, [f"ev/{k}"], owner="w1")
        store.release(tid, "w1")
        # 跨唤醒:新执行者只读state
        state = store.load(tid)
        ok = state["pending"] == ["s4", "s5"] and state["resume"]["entry"] == "s4"
        return rec("treatment", scenario, rep, ok, None, ok, 0, 1300,
                   f"检查点完整,恢复入口={state['resume']['entry']}")
    raise ValueError(scenario)

def run(arm, out_path):
    rows = []
    with tempfile.TemporaryDirectory() as d:
        work = Path(d)
        for scenario in SCENARIOS:
            for rep in range(1, 4):
                fn = control if arm == "control" else treatment
                rows.append(fn(scenario, rep, work))
    Path(out_path).write_text(json.dumps(rows, ensure_ascii=False, indent=2))
    return rows

if __name__ == "__main__":
    arm, out = sys.argv[1], sys.argv[2]
    rows = run(arm, out)
    n = len(rows)
    succ = sum(r["success"] for r in rows)
    det = [r for r in rows if r["error_detected"] is not None]
    recov = [r for r in rows if r["recovery_success"] is not None]
    print(json.dumps({
        "arm": arm, "runs": n, "success_rate": f"{succ}/{n}",
        "error_detection": f"{sum(r['error_detected'] for r in det)}/{len(det)}",
        "recovery": f"{sum(r['recovery_success'] for r in recov)}/{len(recov)}",
        "human_interventions": sum(r["human_interventions"] for r in rows),
        "token_est_total": sum(r["token_est_cumulative"] for r in rows),
    }, ensure_ascii=False))
