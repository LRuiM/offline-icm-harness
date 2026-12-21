---
name: offline-icm-harness
description: 长流程离线护栏（ICM + Graphify 叠加层）：搭建纯本地决策账本、负向记忆、换班交接、确定性门禁、revision 乐观锁、三栏证据状态机、verify_cmd 真实执行、write_scopes 越界守卫与 .docx/.md 镜像 Diff，适用于机密/离线建模与报告项目。
---

# Offline ICM Harness (v2.1)

在现有 ICM（文件夹路由）+ Graphify（知识图谱）底座上，叠加**零外部重框架依赖、100% 离线合规**的长流程执行护栏：用磁盘状态机、确定性脚本门禁（*red/green/halt*）与换班交接替代易衰减的长对话。

- 领域适配、v2.1 状态机参数细则、独立审查者提示词与跨机安装路径见 [`references/patterns.md`](references/patterns.md)。
- 脚手架与门禁以 [`scripts/init_harness.py`](scripts/init_harness.py) 与 [`scripts/verify_stage.py`](scripts/verify_stage.py) 为单一事实源（纯 Python 标准库，支持 `python -I`）。

## 五步标准流程

### 1. 初始化护栏骨架（Bootstrap）
```bash
python -I "<SKILL_DIR>/scripts/init_harness.py" --root "<PROJECT_ROOT>" --project "<PROJECT_NAME>" --git-init
```
将 `HANDOFF.md` 与 `decisions/dead_ends_and_rulings.md` 写入根目录 `AGENTS.md` / `CONTEXT.md` 的**冷读第一顺位**；确认 `git remote -v` 为空。

### 2. 锁定唯一生效口径与任务契约（Spec & Tasks）
1. 编辑 `decisions/active_spec.json`：填入主口径锚点、旧口径防串味标记、必披露项、红线与代码规则。
2. 编辑 `decisions/dead_ends_and_rulings.md`：只增不删记录 `Ruling` 与死胡同 `DE-xx`（推翻旧裁决写 `supersedes`）。
3. 编辑 `tasks.yaml`：拆成带 `depends_on`、`write_scopes`、`max_attempts`、`require_review` 与 `verify_cmd` 的原子任务（动态执行态由脚本自动维护在 `decisions/task_state.json`，禁止手改）。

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
4. 更新 `HANDOFF.md`（≤60 行）与 `tasks.yaml`，将新踩的坑用 3 行追加进 `decisions/dead_ends_and_rulings.md`。

### 5. 物理清上下文接班与图谱收口（Fresh Session & Sync）
- **一阶段一新会话**（跨 `agy`/`codex`/`dsh` 通用），冷读顺序固定：`AGENTS.md` → `HANDOFF.md` → `decisions/dead_ends_and_rulings.md` → `tasks.yaml`。
- 口径变更或里程碑定稿后，旧 `concepts/` 标为 `status: superseded`、增量刷新 `graphify-out/`，并跑 `python -I _tools/verify_stage.py --stage state --strict-graph` 确认 0 漂移。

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
| “改动很小，没必要记进 `HANDOFF.md` 或 `dead_ends_and_rulings.md`” | 3 行留痕是下个会话（或跨 `agy`/`codex`/`dsh`）不重踩坑的唯一依据。 |
| “已失败 3 轮只差一点，我顺手再试第 4 轮” | 达 `max_attempts` 熔断说明上游口径或假设可能有误，必须停机交人工裁决。 |
