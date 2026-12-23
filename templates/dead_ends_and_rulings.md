---
type: decision-log
description: {{PROJECT_NAME}} 的跨会话裁决与死胡同账本。
tags: [decisions, dead-ends, rulings]
status: active
---

# 裁决与死胡同账本

只有会影响后续决策或跨会话复用的内容才写入本文件。一次性调试过程放入 .snapshots/ 或 docs/，正文保留路径指针。

## 记录格式

    ## R-001 [ACTIVE] — short title
    decision: one-sentence rule | supersedes: none
    evidence: .snapshots/r001.md | scope: project

    ## DE-001 [ACTIVE] — short title
    failure: one-sentence failure mode | supersedes: none
    evidence: docs/de001.md | recovery: short action

verify_stage.py 会解析 R-xx 和 DE-xx，并根据 supersedes 关系生成 decisions/active_index.md。人工只维护本账本，不手工维护活跃索引。
