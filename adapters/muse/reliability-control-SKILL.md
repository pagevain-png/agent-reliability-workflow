---
name: reliability-control
description: 可靠性模式管理。执行用户发起的工作任务前,先查当前模式(forced/smart/off)决定保护等级:直接执行、task_state 建档、还是 verified-task 工作流。用户用自然语言查询或切换可靠性模式时也用这个。
---

# Reliability Control（Muse 平台适配实例）

> 本文件是 Reliability Control 策略机制在 Muse 平台的适配层：Skill 触发、常驻规则指针、自然语言入口属平台相关部分；模式定义与管理逻辑见 docs/reliability-control.md 与 reliability_control/mode.py，换平台只需重写本层。

模式状态在 `<reliability-control 状态目录>/mode.json`,用脚本读写,不要口头答应代替落盘:
- 查询:`python3 <reliability-control 状态目录>/mode.py get`
- 切换:`python3 <reliability-control 状态目录>/mode.py set forced|smart|off user`
- 记录:`python3 <reliability-control 状态目录>/mode.py log`

用户说「现在是什么模式」「切到强制/智能/关闭模式」等自然语言时,跑对应命令并把结果告诉她。

## 三种模式(只覆盖用户发起的工作任务,不覆盖 Cron/Heartbeat 等固定后台流程;闲聊不是任务)

- **forced 强制**:每个工作任务都建 task_state 并进入 verified-task,不自行跳过。例外:闲聊、查询/切换模式本身。
- **smart 智能判断(默认)**:按复杂度、风险、可验证性、成本定等级——简单一步直接执行;多步骤/跨对话/易中断至少 task_state;验收可写清、产出可留证据、出错代价高进 verified-task。定级后执行中可升不可降,不能为省事中途降级或跳过验证;降级只能由用户切换模式。
- **off 关闭**:不主动建档或调用 verified-task,底层工具保留,用户点名要用照样用。

## 边界

- 任何模式都不绕过外部动作授权和既有权限边界;verified-task 内的外部发送拦截保留。
- 技术限制(如实说明):skill 是被动说明文档,没有每条消息的确定性钩子。强制模式靠 AGENTS.md 每轮注入的指针+本 skill+模式文件多层提醒,事后可由 task_state 与切换日志核查,不是代码级强制拦截。不要声称实现了代码级强制。
- 与 work-mode 分工:work-mode 管工作/闲聊分辨与效率,本 skill 管保护等级;冲突时保护等级以本 skill 当前模式为准,work-mode 本身不修改。
