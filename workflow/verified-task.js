export const meta = { name: "verified-task", description: "通用自主执行:检查-执行-独立验证-有限修复-交付;状态经task_state CLI维护", phases: ["inspect", "produce", "verify", "repair", "deliver"] };
const inputs = args ?? {};
const taskId = inputs.task_id, goal = inputs.goal ?? "", plan = inputs.plan_steps ?? [];
const tasksRoot = inputs.tasks_root ?? "~/workspace/tasks"; // 可配置:task_state 任务根目录,默认与 Muse 布局兼容
const evidenceDir = inputs.evidence_dir ?? (tasksRoot + "/" + taskId + "/evidence");
const maxRepairs = inputs.max_repairs ?? 2, constraints = inputs.constraints ?? [];
const owner = inputs.owner ?? "verified-task", testDefect = inputs.test_defect ?? null;
const verifierOwner = inputs.verifier_owner ?? (owner + ":verifier");
const verifierToken = inputs.verifier_token ?? "";
const verifierTokenHash = inputs.verifier_token_hash ?? "";
const taskStateDir = inputs.task_state_dir ?? "~/workspace/tasks/_lib"; // 可配置:task_state.py 所在目录
const CLI = "cd " + taskStateDir + " && python3 task_state.py";
const planText = plan.map((s, i) => (i + 1) + ". key=" + s.key + " | " + (s.title ?? s.key) + " | 验收: " + (s.acceptance ?? "")).join("\n");
const inspectSchema = { type: "object", properties: { status: { type: "string" }, completed_steps: { type: "array", items: { type: "string" } }, pending_steps: { type: "array", items: { type: "string" } }, blockers: { type: "array", items: { type: "string" } }, blocker_resolved: { type: "boolean" }, blocker_evidence: { type: "string" }, needs_verification: { type: "boolean" }, verified_unclosed: { type: "boolean" }, state_recorded: { type: "boolean" }, note: { type: "string" } }, required: ["status", "completed_steps", "pending_steps", "blockers", "blocker_resolved", "blocker_evidence", "needs_verification", "verified_unclosed", "state_recorded", "note"] };
const produceSchema = { type: "object", properties: { step_results: { type: "array", items: { type: "object", properties: { key: { type: "string" }, status: { type: "string" }, evidence: { type: "array", items: { type: "string" } }, summary: { type: "string" } }, required: ["key", "status", "evidence", "summary"] } }, blockers: { type: "array", items: { type: "string" } }, state_recorded: { type: "boolean" } }, required: ["step_results", "blockers", "state_recorded"] };
const verifySchema = { type: "object", properties: { passed: { type: "boolean" }, retryable: { type: "boolean" }, feedback: { type: "string" }, blockers: { type: "array", items: { type: "string" } }, checked_evidence: { type: "array", items: { type: "string" } }, state_recorded: { type: "boolean" } }, required: ["passed", "retryable", "feedback", "blockers", "checked_evidence", "state_recorded"] };
function blocked(reason, extra) { return { __hatchWorkflowControl: "blocked", result: Object.assign({ blocked_reason: reason, message: reason, task_id: taskId, state_recorded: false }, extra ?? {}) }; }
phase("inspect");
const inspect = await agent("你是检查与状态同步者,不执行任务内容。CLI: " + CLI + "\n目标: " + goal + "\n计划:\n" + planText + "\n约束:\n" + (constraints.join("\n") || "(无)") + "\n必须按顺序做:\n1. 登记 workflow: " + CLI + " workflow-register " + taskId + " " + owner + " " + verifierOwner + (verifierTokenHash ? " --verifier-token-hash " + verifierTokenHash : "") + "\n2. 运行 show 与 reconcile: " + CLI + " show " + taskId + " ; " + CLI + " reconcile " + taskId + "\n3. 若 verifier token hash 为空: 用 workflow-blocked 登记缺少独立验证凭据,blockers 写明该原因,state_recorded 按 CLI 是否成功填写。\n4. 若任务状态为 blocked: 必须实际核查 blocker 是否已解除。重新启动 workflow 本身不是解除证据。只能依据约束中明确的用户批准、证据文件、服务/文件实际状态或其它可核查事实判断。未解除时调用 workflow-blocked 更新 blocker,不要清除;已解除时调用 workflow-resume " + taskId + " '<具体解除证据>' --owner " + owner + ",blocker_evidence 写清证据。\n5. 若 reconcile 显示 verified_unclosed=true: 调用 workflow-done " + taskId + " --owner " + owner + " 只收尾,不重跑步骤或验证。\n6. 其它 blocker 也必须先 workflow-blocked 落盘再返回。state_recorded 表示本次需要的状态写入是否成功;无需写入时为 true。\n报告状态、已完成、待完成、阻塞、needs_verification、verified_unclosed。不要修改任务产出文件。", { key: "inspect-1", label: "inspect", phase: "inspect", timeoutMs: 300000, schema: inspectSchema });
if (!inspect) return blocked("inspect 子 agent 失败");
if (inspect.verified_unclosed && inspect.state_recorded && !inspect.blockers.length) {
  phase("deliver");
  return { status: "done", task_id: taskId, attempts_used: 0, repairs_used: 0, verdict: { passed: true, feedback: "此前独立验证已通过,本次只收尾" }, step_results: [], message: "任务此前已通过独立验证,本次已收尾为 done" };
}
if (inspect.blockers.length) return blocked("检查发现阻塞: " + inspect.blockers.join("; "), { inspect, state_recorded: inspect.state_recorded });
let attempt = 0, verdict = null, produced = null;
const skipProduce = inspect.pending_steps.length === 0 && inspect.completed_steps.length === plan.length && inspect.needs_verification;
while (true) {
  const isRepair = attempt > 0;
  if (skipProduce && attempt === 0) {
    produced = { step_results: inspect.completed_steps.map((key) => ({ key, status: "done", evidence: [], summary: "此前已完成,本次跳过 produce 直接补验证" })), blockers: [], state_recorded: true };
  } else {
    phase(isRepair ? "repair" : "produce");
    const defectNote = (!isRepair && testDefect && testDefect.instruction) ? "\n[测试配置] " + testDefect.instruction : "";
    const repairNote = isRepair ? "\n这是第 " + attempt + " 次修复。验证者反馈: " + verdict.feedback + "\n只修复反馈指出的问题。步骤若已 done,先 step-reopen " + taskId + " <key> \"验证未通过\" --owner " + owner + ",再 step-start,修复后 step-done 重新登记证据。" : "";
    produced = await agent("你是执行者。目标: " + goal + "\n计划:\n" + planText + "\n约束:\n" + (constraints.join("\n") || "(无)") + "\n证据目录: " + evidenceDir + "\n规则:\n- 状态只能通过 CLI 更新,禁止直接修改 state.json。CLI: " + CLI + "\n- 每步开始: step-start " + taskId + " <key> --owner " + owner + "\n- 每步完成: step-done " + taskId + " <key> --owner " + owner + " <证据路径...>,证据先真实产出到证据目录\n- 失败: step-fail " + taskId + " <key> \"<原因>\" --owner " + owner + "\n- 已 done 步骤不要重跑。外部发送、消费、删除、账号授权一律不要执行。\n- 只要返回 blockers,必须先调用 workflow-blocked " + taskId + " '<blocker 原因>' --owner " + owner + " --phase " + (isRepair ? "repair" : "produce") + " 落盘;state_recorded 按 CLI 是否成功填写。无 blocker 时 state_recorded=true。\n- 你是 executor,禁止调用 verifier-record,禁止冒充 verifier。" + repairNote + defectNote + "\n返回每步结果和 blockers。", { key: (isRepair ? "repair-" : "produce-") + (attempt + 1), label: isRepair ? "repair" : "produce", phase: isRepair ? "repair" : "produce", timeoutMs: 900000, schema: produceSchema });
    if (!produced) return blocked("执行子 agent 失败", { attempt });
    if (produced.blockers.length) return blocked("执行遇到阻塞: " + produced.blockers.join("; "), { attempt, step_results: produced.step_results, state_recorded: produced.state_recorded });
  }
  phase("verify");
  verdict = await agent("你是独立验证者。你没有参与执行,不要相信执行者自述,只看证据。\n目标: " + goal + "\n完整验收标准:\n" + planText + "\n当前验证轮次 attempt=" + attempt + ",max_repairs=" + maxRepairs + "。\n先运行 " + CLI + " show " + taskId + " 看证据路径,亲自打开每个证据文件逐条核对。\n把判定登记: " + CLI + " verifier-record " + taskId + " '{\"passed\":<bool>,\"retryable\":<bool>,\"feedback\":\"<具体反馈>\",\"checked_evidence\":[\"<实际打开的证据路径>\"]}' --owner " + verifierOwner + " --verifier-token '" + verifierToken + "'\n任一验收项不满足 passed=false;可修改产出修复 retryable=true;标准矛盾或缺外部条件 retryable=false 并写 blockers。feedback 具体指出哪项不满足、证据实际是什么。\n登记判定后:\n- passed=true: 调用 workflow-done " + taskId + " --owner " + owner + " 原子收尾;\n- passed=false 且 retryable=false 或 attempt>=max_repairs: 调用 workflow-blocked " + taskId + " '<验证未通过原因>' --owner " + verifierOwner + " --phase verify 落盘;\n- passed=false 且仍可修复: 不标记 blocked,留给 repair。\nstate_recorded 表示 verifier-record 及需要的收尾/blocked 写入是否全部成功。", { key: "verify-" + (attempt + 1), label: "verify", phase: "verify", timeoutMs: 600000, schema: verifySchema });
  if (!verdict) return blocked("验证子 agent 失败", { attempt });
  log("verify attempt " + (attempt + 1) + ": passed=" + verdict.passed);
  if (verdict.passed && verdict.state_recorded) break;
  if (verdict.passed && !verdict.state_recorded) return blocked("独立验证已通过,但任务状态收尾失败", { attempt, verdict, step_results: produced.step_results, state_recorded: false });
  if (!verdict.retryable || attempt >= maxRepairs) return blocked("验证未通过且无法继续修复: " + verdict.feedback, { attempt, verdict, step_results: produced.step_results, state_recorded: verdict.state_recorded });
  attempt += 1;
}
phase("deliver");
return { status: "done", task_id: taskId, attempts_used: attempt + 1, repairs_used: attempt, verdict, step_results: produced.step_results, message: "任务完成且独立验证通过,证据见任务目录" };