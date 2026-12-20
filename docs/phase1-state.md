# 第一阶段：任务状态管理（事后整理）

> 本报告为事后整理：原始验收记录在项目聊天中，未当时落盘；本文根据代码、测试与状态文件重建，数据均可由仓库内文件复核。

## 问题
助手执行多步骤任务时，进度只存在于对话上下文：压缩或中断后靠记忆猜测，已完成步骤可能重跑，外部动作可能重复，失败原因丢失。

## 做法
- 工作协议写入助手的常驻规则文件（脱敏示例见 examples/）：分类决定是否动手、不决定语气；简单任务直接执行；跨步骤/跨对话/易中断任务建状态记录；无证据不宣称完成；人格与核心规则变更需用户批准。
- `task_state.py`（纯标准库）：每任务一个目录，state.json 为唯一事实源，events.jsonl 为追加审计日志，evidence/ 存证据。
  - 状态机 planned→running→verifying→done，blocked/failed 可恢复，终态不可逆；done 要求全部步骤完成且每步有证据。
  - 原子写入（临时文件+fsync+os.replace+目录 fsync）；flock 串行化+version 乐观锁。
  - 租约 claim/heartbeat/release，过期可接管，旧持有者提交被拒绝（第二阶段强化）。
  - 外部动作先登记意图与幂等键再执行，结果不明先核查、禁止盲目重试。
  - reconcile 对账：进行中步骤按幂等性给出建议（有证据登记完成/幂等可重跑/非幂等先查外部结果）。

## 测试
11 个单元测试（临时目录）：确定性 ID 防重复创建、证据门禁、非法迁移、尝试上限、乐观锁、10 线程并发、租约过期、外部动作去重、对账区分幂等性、事件日志。集成自测经真实 CLI 模拟中断对账。全部通过。

## 边界
普通短任务不强制建档（避免流程压过日常）；状态记录是否建立仍依赖助手自觉，协议是约定而非代码强制。

## 后续可靠性修复（2026-12-19 晚）
真实使用发现：步骤全部 done 后仍可绕过 verifier 关闭任务，workflow blocked 时 blocker 也可能没有写入 state。修复后 `done` 要求最新 verifier 记录为通过，`step-reopen` 使旧通过失效；新增 `workflow-register`、`workflow-blocked`、`workflow-resume`、`workflow-done`，分别登记 executor/verifier、幂等记录 blocker、凭实际解除证据恢复、原子收尾并释放租约。verifier 写入要求独立 owner，并可校验 token 哈希。state 仍为 schema v1，`workflow`、`blocker`、`resume` 与 verifier 新增键属于向后兼容扩展，旧 state 缺少这些键仍可读取。
