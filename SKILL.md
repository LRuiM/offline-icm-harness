---
name: offline-icm-harness
description: 长流程离线护栏（ICM + Graphify 叠加层）：搭建纯本地决策账本、负向记忆、换班交接、确定性门禁、revision 乐观锁、三栏证据状态机、verify_cmd 真实执行（超时/环境脱敏/输出封顶）、write_scopes 越界守卫与 .docx/.md 镜像 Diff，适用于机密/离线建模与报告项目。
---

# Offline ICM Harness

在现有 ICM（文件夹路由）+ Graphify（知识图谱）底座上，叠加**零外部重框架依赖、100% 离线合规**的长流程执行护栏：用磁盘状态机、确定性脚本门禁（*red/green/halt*）与换班交接替代易衰减的长对话。

当前版本：v2.1（`scripts/verify_stage.py` v2.1，纯 Python 标准库）。

## 何时加载外置参考

- 需要领域适配示例、`decisions/task_state.json` 三栏证据与停机态完整规范、固定前缀独立审查者提示词、或跨电脑/跨工具安装路径时，读 [`references/patterns.md`](references/patterns.md)。
- 脚手架与门禁逻辑以本 skill 自带的 [`scripts/init_harness.py`](scripts/init_harness.py) 与 [`scripts/verify_stage.py`](scripts/verify_stage.py) 为单一事实源（纯 Python 标准库，支持 `python -I`）。

## 五步标准流程

### 1. 初始化护栏骨架（Bootstrap）

在目标项目根目录运行脚手架（已有文件默认不覆盖，传 `--force` 才覆盖）：

```bash
python -I "<SKILL_DIR>/scripts/init_harness.py" --root "<PROJECT_ROOT>" --project "<PROJECT_NAME>" --git-init
```

随后把 `HANDOFF.md` 与 `decisions/dead_ends_and_rulings.md` 写入根目录 `AGENTS.md` / `CONTEXT.md` 的**冷读第一顺位**。

**完成判据**：目标目录已生成 `decisions/active_spec.json`、`decisions/dead_ends_and_rulings.md`、`decisions/task_state.json`、`HANDOFF.md`、`tasks.yaml`、`_tools/verify_stage.py`、`.gitignore`；若启用 `--git-init`，`git remote -v` 必须为空且已创建本地基线提交。

### 2. 锁定唯一生效口径与任务契约（Spec & Tasks）

1. 编辑 `decisions/active_spec.json`：填入主口径必现锚点（`primary_must_contain`）、已淘汰口径防串味标记（`superseded_headline_markers`）、必披露项（`mandatory_disclosures`）、术语/事实红线（`forbidden_patterns`）与脚本代码红线（`code_rules`）。
2. 编辑 `decisions/dead_ends_and_rulings.md`：记录已生效 `Ruling` 与已证伪死胡同 `DE-xx`（只增不删；推翻旧裁决时写 `supersedes`）。
3. 编辑 `tasks.yaml`：将长任务拆成带 `depends_on`、`write_scopes`、`max_attempts`、`require_review` 与 `verify_cmd` 的原子阶段（`T0` → `Tn`）。动态执行态由脚本自动维护在 `decisions/task_state.json`，禁止手改伪造。

**完成判据**：`active_spec.json` 为合法 JSON 且至少定义了目标交付物路径与一项硬校验规则；`tasks.yaml` 每个任务都有可执行的 `verify_cmd` 与合法的相对路径 `write_scopes`。

### 3. 单阶段执行与硬门禁（Tight Red/Green/Halt Loop）

每个阶段只做 `tasks.yaml` 中当前就绪的 1–2 个任务。完成后记录作者产出摘要（内联 ≤ 1500 字，长报告填相对路径，禁止 `..` 与绝对路径）并跑确定性门禁，以退出码为准：

```bash
python -I _tools/verify_stage.py --record-author <TASK_ID> --summary "<短摘要>" --ref "<相对路径>"
python -I _tools/verify_stage.py --stage all --task <TASK_ID>
```

- **Green（退出码 0）**：内置校验通过后，若 `tasks.yaml` 声明了 `verify_cmd`（且不是调用 `verify_stage.py` 自身的自引用门禁），脚本会在工作区根**真实执行**它：默认超时 300s（任务级 `verify_timeout` 可调，1–3600s），超时杀进程树；子进程环境自动剔除密钥/凭据/加载器类变量；stdout/stderr 各封顶 1 MiB，失败输出脱敏后落盘 `.snapshots/verify_<TASK_ID>.log`。`verify_cmd_result` 记录真实退出码、耗时、是否超时并绑定当前 `revision`；脚本同步检查 `tasks.yaml` 依赖守卫、`write_scopes` 越界写入、`graphify-out/graph.json` 漂移，并输出 `Next Ready` 任务。
- **Red（退出码 1）**：自动生成 `review_blockers.md` 并将跨会话累计 `attempts + 1`；若失败来自真实 `verify_cmd`，阻断清单只带脱敏后的输出预览（≤1500 字）并指向完整日志；逐项修复后重跑。
- **Halt（退出码 2）**：触发不可恢复故障（`STATE_CORRUPT` / `REVIEW_UNAVAILABLE` / `INVALID_VERDICT_PREFIX` / `OUTPUT_TRUNCATED`）或返工轮次达 `max_attempts` 上限（`BUDGET_EXHAUSTED`）。**必须立即停机上报人工**，严禁自动重试、跳过审查或私自加预算；人工确认后通过 `--grant-budget <TASK_ID> --add N` 或 `--clear-halt <TASK_ID>` 显式放行。
- **调试开关**：`--skip-verify-cmd` 只跳过 `verify_cmd` 的真实执行（内置校验仍跑），仅用于排障，不可作为验收依据。

**完成判据**：本阶段 `verify_cmd`、`verify_stage.py` 与既有 ICM 校验全部退出码 0，且 0 越界写入。

### 4. 独立只读审查、乐观锁锁存与换班（Audit, Accept & Handoff）

1. 查看 `.snapshots/*.diff`（纯本地 `.docx`/`.md` 文本镜像差异）。
2. `require_review: true` 的阶段必须起一个**全新上下文的只读审查会话**（提示词见 [`references/patterns.md`](references/patterns.md)），强制首行输出 `APPROVED:` 或 `CHANGES_REQUESTED (P0|P1):` 并附证据；落盘后写入状态机。裁决只认字面首行（引用 `>`、代码块、标题、列表等装饰行无效），首行冒号后须含实质证据；同一份报告里同时出现 `APPROVED` 与 `CHANGES_REQUESTED` 标记按矛盾裁决处理，触发 `INVALID_VERDICT_PREFIX` 停机：

```bash
python -I _tools/verify_stage.py --record-review <TASK_ID> --file .snapshots/review_<TASK_ID>.md
```

3. 确认无误后锁存快照与 `accepted_revision`，同时写入 `accepted_digest`（覆盖任务契约要点、作者产出摘要/引用与产物哈希的 16 位 SHA-256 证据摘要）。若产物随后被改动，SHA-256 指纹会自动令 `revision + 1` 并触发 `reopen`，旧审核立即失效；若 `title` / `verify_cmd` / `verify_timeout` / `write_scopes` / `artifacts` / `require_review`、作者摘要或产物任一在审查后变化，`done` 校验与 `--accept` 都会报 `[证据摘要失效]`，必须重新独立审查：

```bash
python -I _tools/verify_stage.py --stage report --task <TASK_ID> --accept --commit "milestone: <stage-id> accepted"
```

4. 更新 `HANDOFF.md`（≤ 60 行）与 `tasks.yaml` 状态，将新踩的坑用 3 行追加进 `decisions/dead_ends_and_rulings.md`。

**完成判据**：三栏证据（`author_output`、`verify_cmd_result`、`reviewer_verdict`）齐全且 `accepted_revision == revision`、本地 `git status` 干净、`HANDOFF.md` 指向下一阶段入口。

### 5. 物理清上下文接班与图谱收口（Fresh Session & Sync）

- **一阶段一新会话**：完成第 4 步后开新会话（跨 `agy`/`codex`/`dsh` 同样适用），冷读顺序固定为 `AGENTS.md` → `HANDOFF.md` → `decisions/dead_ends_and_rulings.md` → `tasks.yaml`。
- **防图谱与卡片漂移**：口径变更或里程碑定稿后，将失效的旧 `concepts/` 卡片标为 `status: superseded`，重建 `_index.md`，并增量刷新根目录 `graphify-out/`；收口前跑 `python -I _tools/verify_stage.py --stage state --strict-graph` 确认 0 图谱漂移、0 状态机越级。

**完成判据**：新会话仅凭 `HANDOFF.md` 与 `decisions/` 即可直接接续下一阶段；图谱与索引与最新口径一致。

## 核心护栏

- **100% 离线合规**：本地 `git init` 绝不配置 `remote`；大体积原始数据、PDF、Office 二进制列入 `.gitignore`；`.docx` 差异通过本地 `.snapshots/` 文本镜像比对。
- **单一事实源**：历史 `concepts/` 或旧草稿与 `decisions/` 冲突时，一律以 `decisions/` 最新 `Ruling` 与 `active_spec.json` 为准。
- **产物指纹回退与依赖环守卫**：`artifacts:` 显式声明优先；未声明且 `require_review: false` 的任务自动以其 `write_scopes` 为 `artifact_hash` 来源（剔除 `decisions/`、`_tools/`、`HANDOFF.md`、`tasks.yaml` 等账本/状态路径）；`depends_on` 出现环直接报 `[状态机错误]` 并阻断。
- **结构拆解**：单文件报告组装脚本超过 500 行时，按章节拆分为 `sections/` 模块，降低长上下文局部修改漏改风险。
- **真实门禁**：`verify_cmd_result.exit_code` 来自真实执行（仅未声明 `verify_cmd`、自引用门禁或嵌套调用时才回落到内置校验，并标记 `executed: false`）；`verify_cmd` 不应产生 `write_scopes` 之外的改动，否则下次门禁会被 `[越界写入]` 阻断。
- **受保护路径**：`write_scopes` 不得声明 `.git` / `.svn` / `.hg` / `.ssh` 目录或 `.env*`、`*.pem`、`*.key`、`id_rsa`、`.git-credentials`、`secrets.json` 等凭据/密钥类文件；Windows 下 `write_scopes` 匹配大小写不敏感。

## 反借口清单（Anti-Rationalization）

| 常见偷懒借口 | 硬性反驳（禁止妥协） |
| --- | --- |
| “只是微调了小数位/表注，不用重跑门禁或重审” | 任何产物改动都会令 `revision + 1`，未对当前版本重新验过即属未过审。 |
| “门禁脚本已过，表里数值应该一致，不核对原始日志了” | 脚本只查锚点，不查统计语义与选择性漏报；独立审查必须对照原始日志。 |
| “审查会话/环境报错了，我先在当前对话自查凑合过” | 同上下文自审无效；不可恢复故障必须 `--halt` 停机上报，严禁跳过。 |
| “改动很小，没必要记进 `HANDOFF.md` 或 `dead_ends_and_rulings.md`” | 3 行留痕是下个会话（或跨 `agy`/`codex`/`dsh`）不重踩坑的唯一依据。 |
| “已失败 3 轮只差一点，我顺手再试第 4 轮” | 达 `max_attempts` 熔断说明上游口径或假设可能有误，必须停机交人工裁决。 |
