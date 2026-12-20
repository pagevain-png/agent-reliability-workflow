# agent-reliability-workflow

一套让 AI Agent 自主执行多步骤任务时更可靠的轻量工具与方法：**任务状态管理、独立验证与有限修复、长期运行巡检、可靠性策略管理**。

本项目主要是在 Muse 上设计、实测并长期使用的，仓库里的 workflow 与 Skill 适配层是 Muse 专属；但核心机制（任务状态、巡检、可靠性策略、对照实验与方法论）不依赖 Muse，其他 Agent 只要能跑 Python、能读写本地文件，就可以直接复用通用组件，再按自己的编排方式重写适配层（见下「通用组件与 Muse 专属组件」）。

## 它解决什么问题

Agent 执行长任务时常见的失败方式：

- 进度只存在于对话上下文，中断或上下文压缩后靠记忆猜测，已完成步骤被重跑；
- 执行者自查自报，遗漏的验收项没人发现，产出带着缺陷交付；
- 外部动作（发送、消费、删除）重复执行，或结果不明时盲目重试；
- 定时/后台任务卡住、重复触发，无人察觉；
- 为可靠性堆流程，把有人格的助手压成机械的任务执行器。

本项目用三个机制分别对付：状态外置到文件并可对账恢复；执行与验证分离、修复次数有界；只读巡检发现卡住与漂移。核心原则：**执行机制是工具，不是性格**——机制只约束内部执行与交接，不规定 Agent 的日常表达。

## 核心能力

1. **任务状态管理**（`task_state/`）：每任务一个目录，`state.json` 为唯一事实源，事件日志追加审计，证据文件落盘。状态机、原子写入、文件锁+乐观版本、租约与过期拒绝、外部动作幂等键、中断对账（reconcile 按幂等性给出恢复建议，并识别待补验证/已验证未关闭）。`done` 要求全部步骤完成且最新独立 verifier 记录为通过；步骤重开会使旧通过失效。纯 Python 标准库。
2. **独立验证与有限修复**（`workflow/` + 方法论）：inspect → produce → 独立 verify → 有限 repair → deliver。验证者与执行者分离，只看目标、完整验收标准与证据，亲自打开证据核对，判定登记在案且原始判定保留；外部高风险动作在流程内拦截。
3. **可靠性策略管理**（`reliability_control/`）：Reliability Control 机制决定每次任务的保护等级——强制（forced）、智能判断（smart，默认）、关闭（off）三种模式，状态持久化、切换留日志。当前 Muse 上的 Skill 是它的平台适配实例（`adapters/muse/`），换平台只需重写适配层。强制模式依赖规则提醒与事后审计，不是代码级强制，详见 docs/reliability-control.md。
4. **长期运行巡检**（`patrol/`）：只读检查卡住任务（租约过期、blocked 超时、无心跳三重阈值防误报）、步骤全完成但未验证、已验证未关闭、blocked 状态缺少 blocker、自改进变更提示、人格文件哈希变化只报告不自动恢复、渠道规则快照过期提示。

## 适合什么场景

- 长期运行、有人格与记忆的个人 AI 助手，需要自主推进多步骤任务；
- 任务可拆步、验收标准可写清、产出可留证据的执行类工作；
- 有定时/后台任务，需要防重复触发与卡住告警的部署。

不适合：简单问答与短任务（直接执行即可，建档是负担）；验收标准无法写清的开放创作；对 token 成本敏感的高频小任务（真实全流程累计输入约 107 万 token，见下）。

## 通用组件与 Muse 专属组件

| 组件 | 类型 | 说明 |
|---|---|---|
| `task_state/` | 通用 | 纯标准库，任何能跑 Python 的 Agent 环境可直接用 |
| `reliability_control/` | 通用 | 模式管理逻辑（持久化/切换/日志/非法输入处理），纯标准库 |
| `adapters/muse/` | Muse 专属 | Reliability Control 的 Skill 适配实例与自然语言入口 |
| `patrol/` | 通用 | 只读巡检，路径按本地布局调整 |
| `benchmark/` + `data/` | 通用 | 对照实验脚本与完整原始数据 |
| `docs/` 方法论 | 通用 | 人格与执行分离、种子缺陷测试设计 |
| `workflow/verified-task.js` | Muse 专属 | 依赖 Muse workflow 运行时契约（meta/agent/schema/blocked 控制结果/稳定 key 缓存）；流程设计可移植到其他编排器 |
| `examples/agents-protocol.md` | 通用示例 | 脱敏版工作协议，可改写进自己的常驻规则 |

## 优势与局限

优势：零依赖、状态可审计可恢复、验证独立于执行、失败数据完整保留、机制与人格解耦。
局限：机制是否被使用取决于 Agent 自觉建档与调用 workflow（协议是约定非代码强制，当前没有每条消息进入主 Agent 前的统一入口钩子）；验证者是模型判断，验收写含糊会漏检；子 Agent 本身崩溃时可能来不及登记 blocked；workflow 成本高；部分结论为机制层证据而非模型可靠性统计（见实验边界）。

## 结果（2026-12-19 现场测量）

六个场景（中断恢复、种子缺陷、重复触发、过期租约、权限阻塞、长任务检查点）每组 3 次，机制层对照：

| 指标 | 对照组（无状态/无验证） | 实验组（本项目机制） |
|---|---|---|
| 成功率 | 3/18 | 18/18 |
| 错误发现率 | 0/12 | 12/12 |
| 恢复成功率 | 0/6 | 6/6 |
| 人工介入 | 18 | 0 |
| token 估算总量 | 10,500 | 21,000 |

原始数据（含全部失败记录）在 `data/`。真实 workflow 全流程（种子缺陷，n=1）累计输入约 107 万 token——可靠性不免费，workflow 只适合高价值多步骤任务。累计 token 消耗与单次上下文量是两种口径，不可混报。

## 实验边界（先读这一段）

- 对照实验是**机制层**模拟：证明机制在场时能拦住错误，不证明模型每次都会正确使用机制。模型层证据是种子缺陷全流程 n=1。
- 验证者是模型判断，验收标准写得含糊时缺陷可能漏过。
- 机制是否被使用取决于助手自觉建档与调用 workflow；工作协议是约定，不是代码强制。当前没有每条消息进入主 Agent 前的统一入口钩子，work 识别与 workflow 触发仍依赖主 Agent 判断。
- verifier token 只隔离 executor 与 verifier 的写入权限；启动 workflow 的主 Agent 仍知道 token，这不是对主 Agent 的密码学隔离。
- 自改进机制不修改人格文件是文档与观察结论，非技术强制；巡检只提示、不自动恢复。
- token 数据与测量日期、模型、平台上下文注入方式相关，复现时数值会不同。

## 复现

环境：Python 3.12+，仅标准库。workflow 部分需要 Muse 运行时。

```bash
cd task_state && python3 -m unittest test_task_state test_concurrency   # 20 个测试
cd patrol && python3 -m unittest test_patrol   # 4 个测试
python3 benchmark/benchmark.py control /tmp/control.json
python3 benchmark/benchmark.py treatment /tmp/treatment.json
python3 -m unittest reliability_control.test_mode  # 或 cd reliability_control && python3 -m unittest test_mode
python3 reliability_control/mode.py get
python3 patrol/patrol.py    # 只读巡检，阈值见脚本注释
# patrol 路径可用环境变量配置（默认值与 Muse 布局兼容）：
#   PATROL_TASKS_ROOT / PATROL_SELF_IMPROVEMENT_DIR / PATROL_PERSONALITY_BASELINE
#   PATROL_CHANNEL_CONTEXT / PATROL_PERSONA_FILE
# verified-task 路径可用 args 配置：tasks_root、task_state_dir、evidence_dir
```

task_state CLI 示例：

```bash
cd task_state
mkdir -p /tmp/demo && echo ok > /tmp/demo/evidence.txt
python3 task_state.py --root /tmp/demo init my-task "示例任务" \
  --plan '[{"key":"s1","title":"第一步","acceptance":"证据文件存在","idempotent":true}]'
python3 task_state.py --root /tmp/demo claim my-task main
python3 task_state.py --root /tmp/demo transition my-task running --owner main
python3 task_state.py --root /tmp/demo step-start my-task s1 --owner main
python3 task_state.py --root /tmp/demo step-done my-task s1 --owner main /tmp/demo/evidence.txt
python3 task_state.py --root /tmp/demo reconcile my-task   # needs_verification=true
python3 task_state.py --root /tmp/demo verifier-record my-task \
  '{"passed":true,"feedback":"证据已核对","checked_evidence":["/tmp/demo/evidence.txt"]}' \
  --owner main:verifier
python3 task_state.py --root /tmp/demo workflow-done my-task --owner main
```

以上命令已实际运行验证。可靠性修复后，task_state、patrol 与 reliability_control 合计 29 个自动化测试。

## 背景：这个项目怎么来的

它来自一个长期运行的个人 AI 助手（下称「助手」）与主人（下称「用户」）在 2026-12-19 一天内的三阶段改造，叙事经匿名化改写，不含私人聊天与人格文件：

1. **任务状态管理**（docs/phase1-state.md，事后整理）：工作协议与 task_state 落地。
2. **通用自主执行 workflow**（docs/phase2-verified-task.md）：种子缺陷实验证明独立验证者能抓住执行者故意遗漏的验收项。
3. **长期运行可靠性**（docs/phase3-long-running.md）：巡检、渠道规则对齐、定时任务检查点与防重复触发，含改造前后对照实验。

改造全程人格文件哈希不变；用户确立的约束是「不把助手变成机械任务执行器」，方法论见 docs/personality-separation.md。

后续真实使用暴露了 workflow paused 后绕过验证、blocked 未落盘、deliver 未关闭任务等问题。2026-12-19 晚完成第一阶段可靠性修复：verifier 完成门禁、独立 verifier owner 与 token 哈希、blocked/resume/done 状态同步、补验证与只收尾路径、patrol 未验证异常报告。state 仍为 schema v1，新增字段属于向后兼容扩展。

## License

MIT，见 LICENSE。通用代码为本项目原创，仅依赖 Python 标准库。
