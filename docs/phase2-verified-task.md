# 第二阶段：通用自主执行 workflow

## 使用边界
只用于多步骤、验收明确、需要证据的任务。简单任务直接执行，普通多步骤可用 task_state 不强制 workflow——真实全流程累计输入约 107 万 token，成本决定了它不能日常滥用。

## 流程
inspect（只读对账）→ produce → 独立 verify → 有限 repair（默认≤2）→ deliver。
- 执行者与验证者是不同子 agent；验证者只拿到目标、完整验收标准、证据路径，必须亲自打开证据逐条核对，判定经 CLI 登记且原始判定保留。
- 子 agent 只能经 task_state CLI 更新状态，禁止直接改 state.json；租约持有者之外与过期持有者的提交被拒绝（跨进程并发测试验证：4 进程×5 写 version 精确递增、flock 阻塞真实有效）。
- 外部发送/消费/删除/账号授权在 workflow 内一律拦截返回 blocked。
- 验收矛盾在 inspect 阶段即 blocked，不浪费执行。

## 种子缺陷实验（核心证据，n=1 全流程）
五项验收（标题、年份、alpha、beta、END），测试配置只注入执行者：首轮故意遗漏 alpha 且不提及。验证者不知情，第一轮精确指出缺 alpha 并引用证据原文；repair 补齐后第二轮通过。attempts=2、repairs=1，两次判定均登记在案。
实验中发现真实缺陷：已 done 步骤无法重新登记修复——新增 step-reopen（旧证据保留在 evidence_history）后修复。

## 失败与边界（完整保留）
- 确定性逻辑错误：重启复用缓存后原样再失败。恢复机制只救瞬时故障，不救逻辑错误。
- 子 agent 超时：resume 复用已完成步骤、重跑失败步骤，成功恢复。
- blocked 的运行在平台侧呈 paused 状态，需人工 stop 收尾，否则状态栏长期挂起（真实踩坑）。
- workflow 本体依赖 Muse 运行时契约（meta/agent/schema/blocked 控制结果/稳定 key 缓存），属专属实现；inspect-verify-repair 方法论与 task_state 为通用部分。
