# HANDOFF — 下一会话冷读交接单

> **更新日期**：{{DATE}}  
> **项目**：{{PROJECT_NAME}}  
> **当前阶段**：`T0-harness-bootstrap`（护栏骨架已初始化，待填写 `decisions/active_spec.json` 与 `tasks.yaml`）

## 1. 当前唯一生效口径

- 详见 [decisions/active_spec.json](decisions/active_spec.json) 与 [decisions/dead_ends_and_rulings.md](decisions/dead_ends_and_rulings.md)。

## 2. 本轮已完成与验证

- 已初始化 Offline ICM Harness 护栏骨架（`decisions/`、`tasks.yaml`、`HANDOFF.md`、`_tools/verify_stage.py`、`.gitignore`）。

## 3. 当前阻塞项 / 待办重点

- 补全 `decisions/active_spec.json` 中的项目专属指标、禁词红线与目标交付文件路径。
- 按 `tasks.yaml` 逐阶段推进。

## 4. 下一会话第一步（冷读入口）

1. 先只读：`AGENTS.md` → `HANDOFF.md` → `decisions/dead_ends_and_rulings.md` → `tasks.yaml`。
2. 执行 `tasks.yaml` 中第一个 `pending` 任务。
3. 完成后运行 `python -I _tools/verify_stage.py --stage all`（退出码 0 才算通过）。
