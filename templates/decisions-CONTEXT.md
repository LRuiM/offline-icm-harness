# decisions — 唯一生效口径、裁决账本与负向记忆

One job: 存放本项目的**唯一生效口径**（`active_spec.json`）与**负向记忆/口径裁决账本**（`dead_ends_and_rulings.md`）。新会话冷读时，本目录优先级高于历史 `concepts/` 与 `plans/` 卡片。

| 文件 | 用途 |
|---|---|
| [active_spec.json](active_spec.json) | 机器可读的唯一生效主口径、必现锚点、已淘汰口径黑名单、代码红线与目标交付件（供 `_tools/verify_stage.py` 直接读取） |
| [dead_ends_and_rulings.md](dead_ends_and_rulings.md) | 只增不删的负向记忆与裁决记录（被否决方案、已证伪旧卡片、踩坑禁区） |

## 规则

1. 历史概念卡与当前裁决冲突时，以本目录最新 `Ruling` 为准，并将旧卡标为 `status: superseded`。
2. 改动后运行：`python -I _tools/verify_stage.py --stage all`。
