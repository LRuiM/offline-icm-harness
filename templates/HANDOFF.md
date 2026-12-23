# HANDOFF — 下一会话交接摘要

> 更新日期：{{DATE}}
> 项目：{{PROJECT_NAME}}
> 当前阶段：T0-harness-bootstrap

## 当前状态

- 唯一生效口径：decisions/active_spec.json
- 活跃裁决索引：decisions/active_index.md
- 完整历史账本：decisions/dead_ends_and_rulings.md
- 动态任务状态：运行 python -I _tools/verify_stage.py --status

## 本轮已完成

- 已初始化单项目 Offline ICM Harness 控制面。
- 已生成任务契约、状态文件和确定性门禁入口。

## 当前阻塞和待办

- 补全 decisions/active_spec.json 中的项目指标、红线和目标产物。
- 按 tasks.yaml 执行第一个 pending 任务。
- 只有跨会话可复用的裁决或死胡同才追加到账本。

## 下一会话入口

1. 读取本文件、decisions/CONTEXT.md、active_spec.json 和 active_index.md。
2. 运行 python -I _tools/verify_stage.py --status。
3. 按当前任务需要读取 tasks.yaml 和账本相关条目。
4. 完成后运行 python -I _tools/verify_stage.py --stage all。
