# 任务状态恢复说明

适用范围：`~/workspace/tasks/<task-id>/` 下的 `state.json` 与 `events.jsonl`。

## 谁说了算

`state.json` 是唯一事实来源。`events.jsonl` 是只追加的审计日志，
用来回答「发生过什么」，不用来决定「现在是什么状态」。

写入顺序是先原子替换 `state.json`（临时文件 + fsync + rename + 目录 fsync），
再追加一行事件并 fsync。因此进程被杀时只可能出现一种不一致：
**state 已更新、events 少最后一行**。不会出现 events 有记录但 state 没更新。

## 不一致时怎么恢复

1. 先跑 `python3 task_state.py reconcile <task-id>`，看当前状态、恢复入口、
   in_progress 步骤和待核查的外部动作。
2. events 少一行：不影响恢复。按 state.json 的 `resume.entry` 继续；
   缺失的那条事件可在任务记录里注明「事件日志缺口，state 为准」，
   不要手工伪造事件行补回去。
3. events 最后一行写了一半（JSON 解析失败）：同样以 state 为准，
   截断的尾行保留原样作为证据，后续事件继续追加。
4. state.json 本身损坏（理论上原子替换保证不会半截；若磁盘故障导致）：
   用 events.jsonl 从头回放事件类型和 detail，重建近似状态，
   再人工核对证据目录后，用 `init` 建新任务并在 source 里注明来源。
   这是最后手段，正常流程走不到这里。

## 租约与过期提交

- 有租约时，只有租约持有者（`--owner` 与 lease.owner 一致且未过期）
  能写状态；旧持有者、无 owner 的提交都会被拒绝。
- 租约过期后新执行者 `claim` 接管，`lease_epoch` 递增。
  旧执行者即使后来醒来，也提交不了过期状态。
- 长步骤应定期 `heartbeat` 续期；判断「对方是不是死了」看租约过期，
  不看进程猜测。

## 外部动作结果不明

`external_actions` 里状态为 `intent` 或 `unknown` 的动作，
恢复时先去目标系统核查是否已生效，再用 `external_result` 补记，
禁止直接重做。`reconcile` 会把它们列在
`external_actions_needing_check` 里。

## blocked、待补验证与已验证未关闭

- `reconcile` 的 `needs_verification=true` 表示步骤全部 done，但最新 verifier 未通过。应重新启动 verified-task 补独立验证，不要直接标记 done。
- `verified_unclosed=true` 表示 verifier 已通过但任务状态未关闭。调用 `workflow-done` 只收尾，不重跑步骤或验证。
- 任务为 `blocked` 时，先实际核查 blocker 是否解除。重新启动 workflow 本身不是解除证据；确认解除后用 `workflow-resume <task-id> "<具体解除证据>" --owner <executor-owner>` 恢复。
- 旧 paused workflow run 使用启动时的脚本快照，不会自动获得新逻辑；补验证应新启动 verified-task。
