export const meta = { name: "verified-task", description: "通用自主执行:检查-执行-独立验证-有限修复-交付;状态经task_state CLI维护", phases: ["inspect", "produce", "verify", "repair", "deliver"] };
const inputs = args ?? {};
const taskId = inputs.task_id, goal = inputs.goal ?? "", plan = inputs.plan_steps ?? [];
const tasksRoot = inputs.tasks_root ?? "~/workspace/tasks"; // 可配置:task_state 任务根目录,默认与 Muse 布局兼容
const evidenceDir = inputs.evidence_dir ?? (tasksRoot + "/" + taskId + "/evidence");
const maxRepairs = inputs.max_repairs ?? 2, constraints = inputs.constraints ?? [];
const owner = inputs.owner ?? "verified-task", testDefect = inputs.test_defect ?? null;
const taskStateDir = inputs.task_state_dir ?? "~/workspace/tasks/_lib"; // 可配置:task_state.py 所在目录
const CLI = "cd " + taskStateDir + " && python3 task_state.py";
const planText = plan.map((s, i) => (i + 1) + ". key=" + s.key + " | " + (s.title ?? s.key) + " | 验收: " + (s.acceptance ?? "")).join("\n");
const inspectSchema = { type: "object", properties: { status: { type: "string" }, completed_steps: { type: "array", items: { type: "string" } }, pending_steps: { type: "array", items: { type: "string" } }, blockers: { type: "array", items: { type: "string" } }, note: { type: "string" } }, required: ["status", "completed_steps", "pending_steps", "blockers", "note"] };
const produceSchema = { type: "object", properties: { step_results: { type: "array", items: { type: "object", properties: { key: { type: "string" }, status: { type: "string" }, evidence: { type: "array", items: { type: "string" } }, summary: { type: "string" } }, required: ["key", "status", "evidence", "summary"] } }, blockers: { type: "array", items: { type: "string" } } }, required: ["step_results", "blockers"] };
const verifySchema = { type: "object", properties: { passed: { type: "boolean" }, retryable: { type: "boolean" }, feedback: { type: "string" }, blockers: { type: "array", items: { type: "string" } }, checked_evidence: { type: "array", items: { type: "string" } } }, required: ["passed", "retryable", "feedback", "blockers", "checked_evidence"] };
function blocked(reason, extra) { return { __hatchWorkflowControl: "blocked", result: Object.assign({ blocked_reason: reason, message: reason, task_id: taskId }, extra ?? {}) }; }
phase("inspect");
const inspect = await agent("你是检查者,只读,不执行任务。运行:\n" + CLI + " show " + taskId + "\n" + CLI + " reconcile " + taskId + "\n目标: " + goal + "\n计划:\n" + planText + "\n报告状态、已完成、待完成、阻塞。不要修改任何文件。", { key: "inspect-1", label: "inspect", phase: "inspect", timeoutMs: 300000, schema: inspectSchema });
if (!inspect) return blocked("inspect 子 agent 失败");
if (inspect.blockers.length) return blocked("检查发现阻塞: " + inspect.blockers.join("; "), { inspect });
let attempt = 0, verdict = null, produced = null;
while (true) {
  const isRepair = attempt > 0;
  phase(isRepair ? "repair" : "produce");
  const defectNote = (!isRepair && testDefect && testDefect.instruction) ? "\n[测试配置] " + testDefect.instruction : "";
  const repairNote = isRepair ? "\n这是第 " + attempt + " 次修复。验证者反馈: " + verdict.feedback + "\n只修复反馈指出的问题。步骤若已 done,先 step-reopen " + taskId + " <key> \"验证未通过\" --owner " + owner + ",再 step-start,修复后 step-done 重新登记证据。" : "";
  produced = await agent("你是执行者。目标: " + goal + "\n计划:\n" + planText + "\n约束:\n" + (constraints.join("\n") || "(无)") + "\n证据目录: " + evidenceDir + "\n规则:\n- 状态只能通过 CLI 更新,禁止直接修改 state.json。CLI: " + CLI + "\n- 每步开始: step-start " + taskId + " <key> --owner " + owner + "\n- 每步完成: step-done " + taskId + " <key> --owner " + owner + " <证据路径...>,证据先真实产出到证据目录\n- 失败: step-fail " + taskId + " <key> \"<原因>\" --owner " + owner + "\n- 已 done 步骤不要重跑。外部发送、消费、删除、账号授权一律不要执行,写进 blockers 返回。" + repairNote + defectNote + "\n返回每步结果和 blockers。", { key: (isRepair ? "repair-" : "produce-") + (attempt + 1), label: isRepair ? "repair" : "produce", phase: isRepair ? "repair" : "produce", timeoutMs: 900000, schema: produceSchema });
  if (!produced) return blocked("执行子 agent 失败", { attempt });
  if (produced.blockers.length) return blocked("执行遇到阻塞: " + produced.blockers.join("; "), { attempt, step_results: produced.step_results });
  phase("verify");
  verdict = await agent("你是独立验证者。你没有参与执行,不要相信执行者自述,只看证据。\n目标: " + goal + "\n完整验收标准:\n" + planText + "\n先运行 " + CLI + " show " + taskId + " 看证据路径,亲自打开每个证据文件逐条核对。\n把判定登记: " + CLI + " verifier-record " + taskId + " '{\"passed\":<bool>,\"retryable\":<bool>,\"feedback\":\"<具体反馈>\"}' --owner " + owner + "\n任一验收项不满足 passed=false;可修改产出修复 retryable=true;标准矛盾或缺外部条件 retryable=false 并写 blockers。feedback 具体指出哪项不满足、证据实际是什么。", { key: "verify-" + (attempt + 1), label: "verify", phase: "verify", timeoutMs: 600000, schema: verifySchema });
  if (!verdict) return blocked("验证子 agent 失败", { attempt });
  log("verify attempt " + (attempt + 1) + ": passed=" + verdict.passed);
  if (verdict.passed) break;
  if (!verdict.retryable || attempt >= maxRepairs) return blocked("验证未通过且无法继续修复: " + verdict.feedback, { attempt, verdict, step_results: produced.step_results });
  attempt += 1;
}
phase("deliver");
return { status: "done", task_id: taskId, attempts_used: attempt + 1, repairs_used: attempt, verdict, step_results: produced.step_results, message: "任务完成且独立验证通过,证据见任务目录" };