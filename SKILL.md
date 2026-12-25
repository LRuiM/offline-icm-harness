---
name: offline-icm-harness
description: 长流程离线护栏（ICM + Graphify 叠加层）：搭建纯本地决策账本、负向记忆、换班交接、确定性门禁、revision 乐观锁、三栏证据状态机、verify_cmd 真实执行、write_scopes 越界守卫与 .docx/.md 镜像 Diff，适用于机密/离线建模与报告项目。
---

# Offline ICM Harness (v2.4)

本 skill 只负责单项目的离线控制面，不定义多 Agent 调度、CLI 编排、模型探活或跨项目路由。

在现有 ICM（文件夹路由）+ Graphify（知识图谱）底座上，叠加**零外部重框架依赖、100% 离线合规**的长流程执行护栏：用磁盘状态机、确定性脚本门禁（*red/green/halt*）与换班交接替代易衰减的长对话。

- 领域适配、v2.1 状态机参数细则、独立审查者提示词与跨机安装路径见 [`references/patterns.md`](references/patterns.md)。
- 脚手架与门禁以 [`scripts/init_harness.py`](scripts/init_harness.py) 与 [`scripts/verify_stage.py`](scripts/verify_stage.py) 为单一事实源（纯 Python 标准库，支持 `python -I`）。

## 五步标准流程

### 1. 初始化护栏骨架（Bootstrap）
```bash
python -I "<SKILL_DIR>/scripts/init_harness.py" --root "<PROJECT_ROOT>" --project "<PROJECT_NAME>" --git-init
```
生成带任务触发条件的根目录导航、单项目冷读入口和用于稳定文本产物字节指纹的 Git 换行规则。确认 `git remote -v` 为空。

### 2. 锁定唯一生效口径与任务契约（Spec & Tasks）
1. 编辑 `decisions/active_spec.json`：填入主口径锚点、旧口径防串味标记、必披露项、红线与代码规则。
2. 编辑 `decisions/dead_ends_and_rulings.md`：只增不删记录 `Ruling` 与死胡同 `DE-xx`（推翻旧裁决写 `supersedes`）。
3. 编辑 `tasks.yaml`：拆成带 `depends_on`、`write_scopes`、`max_attempts`、`require_review` 与 `verify_cmd` 的原子任务。动态执行态由脚本自动维护在 `decisions/task_state.json`。审查任务在登记作者前明确列出 `artifacts`，并把用于审查的 `--ref` 纳入同一清单。

### 3. 单阶段执行与硬门禁（Tight Red/Green/Halt Loop）
每阶段只做 1–2 个就绪任务。完成后记录作者摘要（≤1500 字，长报告填相对路径）并跑门禁：
```bash
python -I _tools/verify_stage.py --record-author <TASK_ID> --summary "<短摘要>" --ref "<相对路径>"
python -I _tools/verify_stage.py --stage all --task <TASK_ID>
```
- **Green（exit 0）**：内置校验通过后，自动真实执行 `tasks.yaml` 的 `verify_cmd`（含超时杀进程树、自引用防递归、输出封顶落盘），同步校验依赖守卫、`write_scopes` 越界与 Graphify 图谱漂移，并输出 `Next Ready` 任务。
- **Red（exit 1）**：写 `review_blockers.md` 且跨会话累计 `attempts + 1`；逐项修复后重跑。
- **Halt（exit 2）**：触发不可恢复故障（`STATE_CORRUPT` / `REVIEW_UNAVAILABLE` / `INVALID_VERDICT_PREFIX` / `OUTPUT_TRUNCATED`）或达 `max_attempts` 熔断（`BUDGET_EXHAUSTED`）。**必须立即停机上报人工**，严禁自动重试或跳过审查；人工确认后用 `--grant-budget <TASK_ID> --add N` 或 `--clear-halt <TASK_ID>` 显式放行。

### 4. 独立只读审查、乐观锁锁存与换班（Audit, Accept & Handoff）
1. 核对 `.snapshots/*.diff`。
2. `require_review: true` 的阶段必须新开**干净上下文的只读审查会话**（提示词见 [`references/patterns.md`](references/patterns.md)），字面首行必须为 `APPROVED:` 或 `CHANGES_REQUESTED (P0|P1):` 并附实质证据，落盘写入状态机：
```bash
python -I _tools/verify_stage.py --record-review <TASK_ID> --file .snapshots/review_<TASK_ID>.md
```
3. 锁存快照、`accepted_revision` 与 `accepted_digest`（产物或契约后续任一改动均自动触发 `revision + 1` / `[证据摘要失效]`，旧审核立即作废）：
```bash
python -I _tools/verify_stage.py --stage report --task <TASK_ID> --accept --commit "milestone: <stage-id> accepted"
```
4. 更新 `HANDOFF.md` 的摘要和路径指针。只有跨会话可复用的裁决或死胡同才追加到 `decisions/dead_ends_and_rulings.md`，每条使用结构化短格式，长证据只保留相对路径。

### 5. 物理清上下文接班与图谱收口（Fresh Session & Sync）
- **一阶段一新会话**使用下方的冷读协议。普通项目请求只有在任务进入本项目受控目录时才触发 L0。
- 口径变更或里程碑定稿后，旧 `concepts/` 标为 `status: superseded`、增量刷新 `graphify-out/`，并跑 `python -I _tools/verify_stage.py --stage state --strict-graph` 确认 0 漂移。


## 冷读协议 v2.2

冷读协议只适用于单项目控制面。根目录 AGENTS.md 负责条件路由，只有任务进入受控项目目录时才触发下面的读取层级。

### L0 启动上下文

默认读取 decisions/CONTEXT.md、HANDOFF.md 中的当前状态和路径指针、decisions/active_spec.json、自动生成的 decisions/active_index.md，以及 python -I _tools/verify_stage.py --status 的当前任务摘要。

tasks.yaml、decisions/task_state.json 和完整 dead_ends_and_rulings.md 不进入默认 L0。任务执行时按任务 ID读取任务定义和动态状态。

### L1 按需上下文

只有在当前任务或审查目标需要时才读取 tasks.yaml 中当前任务的完整条目、账本中的相关 R-xx 或 DE-xx 条目、具体契约、方案、快照和与当前 revision 对应的原始证据。

### 预算和诊断

HANDOFF.md 和 L0 的预算从 decisions/active_spec.json 的 cold_read_policy.budget_warning 读取，缺省时使用 8 KB、80 行和 12 KB。预算检查由 --stage report、--status 或 --check-handoff 触发。Warning 不改变任务状态，不增加 attempts，不写入阻断清单。

### 账本写入规则

dead_ends_and_rulings.md 只记录跨会话可复用且会影响后续决策的裁决或死胡同。每条使用包含编号、状态、决策或失败模式、取代关系和证据路径的短格式。长证据放入 .snapshots/ 或 docs/，正文只保留路径指针。

decisions/active_index.md 是脚本派生文件。verify_stage.py 从账本解析 R-xx 与 DE-xx，根据 supersedes 关系生成仍然活跃的条目，并报告无法解析的标题、缺失的 supersedes 目标和状态冲突。人工只维护账本，不手工维护索引。

## 核心护栏
- **100% 离线合规**：本地 `git init` 绝不配 `remote`；大体积数据与 Office 二进制入 `.gitignore`；`.docx` 靠本地 `.snapshots/` 文本镜像比对。
- **单一事实源**：历史卡片/旧草稿与 `decisions/` 冲突时，一律以 `decisions/` 最新 `Ruling` 与 `active_spec.json` 为准。
- **结构拆解**：单文件报告组装脚本超 500 行时按章节拆为 `sections/` 模块。

## 反借口清单（Anti-Rationalization）

| 常见偷懒借口 | 硬性反驳（禁止妥协） |
| --- | --- |
| “只是微调了小数位/表注，不用重跑门禁或重审” | 任何产物改动都会令 `revision + 1`，未对当前版本重新验过即属未过审。 |
| “门禁脚本已过，表里数值应该一致，不核对原始日志了” | 脚本只查锚点，不查统计语义与选择性漏报；独立审查必须对照原始日志。 |
| “审查会话/环境报错了，我先在当前对话自查凑合过” | 同上下文自审无效；不可恢复故障必须 `--halt` 停机上报，严禁跳过。 |
| “改动很小，没必要记进 `HANDOFF.md` 或 `dead_ends_and_rulings.md`” | 只有会影响后续决策或跨会话复用的裁决、死胡同才入账本。一次性调试过程放入快照或日志路径，不把长正文写入历史账本。 |
| “已失败 3 轮只差一点，我顺手再试第 4 轮” | 达 `max_attempts` 熔断说明上游口径或假设可能有误，必须停机交人工裁决。 |
