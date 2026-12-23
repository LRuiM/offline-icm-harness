# decisions — 唯一生效口径与历史裁决

本目录存放项目唯一生效口径、动态任务状态、跨会话裁决和脚本生成的活跃索引。新会话优先读取摘要和索引，完整账本按需查证。

| 文件 | 用途 |
|---|---|
| active_spec.json | 机器可读的唯一生效主口径、红线和目标产物 |
| active_index.md | 由门禁脚本从历史账本自动生成的活跃 R/DE 摘要 |
| dead_ends_and_rulings.md | 只增不删的跨会话裁决和死胡同原始账本 |
| task_state.json | 由门禁脚本维护的动态任务状态，不作为默认冷读全文 |

规则：

1. 历史概念卡与当前裁决冲突时，以 active_spec.json 和账本中仍活跃的裁决为准。
2. 人工只修改 dead_ends_and_rulings.md，不要手工编辑 active_index.md 或 task_state.json。
3. 改动后运行 python -I _tools/verify_stage.py --stage all。
