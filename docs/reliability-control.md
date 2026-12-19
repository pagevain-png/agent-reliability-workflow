# Reliability Control：可靠性策略管理机制

定位：**可复用的可靠性策略管理机制**。它决定「这次任务用多强的保护」，不执行任务本身。当前 Muse 上的 Skill 是它的一个平台适配实例（adapters/muse/）；更换 Agent 平台时，只需重写适配层（规则注入方式、查询/切换入口），模式定义、状态格式与管理逻辑不变。

## 三种模式

只覆盖用户发起的工作任务，不覆盖 Cron、Heartbeat 等固定后台流程；闲聊不是任务。

| 模式 | 行为 | 适用场景 |
|---|---|---|
| forced 强制 | 每个工作任务都建 task_state 并进入 verified-task，不自行跳过（例外：闲聊、查询/切换模式本身） | 高风险期、验收期、宁可慢不可错；代价是小任务也付 workflow 成本 |
| smart 智能判断（默认） | 按复杂度、风险、可验证性、成本定等级：简单一步直接执行；多步骤/跨对话/易中断至少 task_state；验收可写清、产出可留证据、出错代价高进 verified-task。定级后可升不可降，降级只能由用户切换模式 | 日常默认 |
| off 关闭 | 不主动建档或调用 verified-task，底层工具保留，用户点名照样可用 | 闲聊为主、快速探索、成本敏感期 |

任何模式都不绕过外部动作授权和既有权限边界；verified-task 内的外部发送拦截保留。

## 通用模式管理逻辑（reliability_control/mode.py，纯标准库）

- 状态持久化：`mode.json`（mode/updated_at/source），原子写入（临时文件+fsync+os.replace），重启与上下文压缩后从文件恢复，不依赖对话记忆。
- 模式切换：`mode.py set forced|smart|off [source]`；查询 `get`；记录 `log`。
- 日志记录：每次切换向 `mode-log.jsonl` 追加 {at, from, to, source}，只追加不改写。
- 非法输入：未知模式拒绝并以退出码 2 报错，不写文件；mode.json 缺失或损坏时回退默认 smart，不崩溃。
- 默认模式 smart。

## 与其他组件的关系和调用边界

- Reliability Control 是策略层：任务开始前读模式，决定保护等级。
- task_state 是状态层：被选中时记录步骤、证据、租约与恢复点；不决定用不用自己。
- verified-task 是执行层：被选中时跑 inspect→produce→verify→repair→deliver；外部高风险动作在内拦截。
- patrol 是监督层：只读巡检卡住任务与漂移，不受模式开关控制，off 模式下仍可运行。
- work-mode（工作/闲聊分辨）是独立组件，不纳入本项目、不与本机制合并；冲突时保护等级以当前模式为准。

## 平台适配

通用部分：模式定义、mode.py、mode.json/mode-log.jsonl 格式、本文件的方法论。
平台相关部分（adapters/muse/）：Skill 说明文档的触发方式、常驻规则文件中的指针、自然语言查询/切换入口、管理界面的模式开关。换平台时重写这一层即可。

## 已知限制（如实说明）

强制模式目前依赖规则提醒和事后审计，不具备代码级强制能力：Skill 是被动说明文档，没有每条消息的确定性钩子。能保证的是模式持久化可查、常驻规则每轮提醒、任务是否建档进 workflow 事后可由 task_state 与切换日志核查。不要声称实现了代码级强制拦截。
