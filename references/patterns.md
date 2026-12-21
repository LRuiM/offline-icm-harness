# Offline ICM Harness — 领域适配、v2 状态机规范、独立审查与跨机安装指南

## 一、`active_spec.json` 领域适配示例

### 1. 药理统计 / C-QTc / PopPK（NONMEM）监管报告
- `primary_must_contain`：主分析集代码、N/n、核心点估计与 90%CI 上限（或关键参数 CL/V/OFV）。
- `superseded_headline_markers`：已淘汰口径代码与旧版摘要数值（防止摘要仍挂旧主分析，敏感性表不受影响）。
- `code_rules`：拦截硬编码受试者 ID、检查协变量重标或标准模板调用。
- `diagnostics_gates`：由 R/NONMEM 后处理导出 `diagnostics_gate.json`（如双优化器 `-2LL` 差 `< 0.05`、最大 RSE、收缩率或 `$COVARIANCE` 成功标记）。
- `script_size_watch`：监控 `.docx` / `.html` 报告组装脚本行数（>500 行提示拆分 `sections/`）。

### 2. 常规企业数据分析 / 商业研究 Word/PDF 报告
- `primary_must_contain`：从 Python/Excel 算出的核心指标原值（防大模型抄错数或乱四舍五入）。
- `forbidden_patterns`：口语化模糊词（如“大概”“左右”无区间时）、旧品牌名或禁用术语。
- `targets`：同时登记草稿 `.md` 与成品 `.docx`，利用 `.snapshots/*.diff` 30 秒核对每次改动是否误删前文。

### 3. 纯代码工程（离线内网仓库）
- `code_rules`：关键配置/接口守卫；`diagnostics_gates`：由单测脚本写出 `test_summary.json`（`failed_count < 1`）。
- 阶段结束跑 `verify_stage.py --stage code --task <TASK_ID> --accept --commit "stage: ..."` 固化本地 Git 检查点。

---

## 二、v2.0 确定性状态机与五项硬护栏规范

静态任务图留在 `tasks.yaml`，动态执行态由 `_tools/verify_stage.py` 自动维护在 `decisions/task_state.json`（100% 纯 Python 标准库 `json` 原子写入）：

1. **`revision` 乐观锁 + 自动 `reopen`**：
   - 脚本对任务关联的 `artifacts`（或 `active_spec.json` 的 `targets`）计算 SHA-256 指纹。
   - 只要产物文件被任何会话或工具（`agy`/`codex`/`dsh`）改动，下一次运行门禁时 `revision` 自动 `+1`，旧的 `accepted_revision` 与旧审查结论自动失效，杜绝“审的是 v1，交出去的是 v2”。
2. **三类证据分栏**：
   - `author_output`（`--record-author` 写入）、`verify_cmd_result`（门禁脚本自动写入退出码与版本号）、`reviewer_verdict`（`--record-review` 写入）。
   - 任务标为 `done` 时，脚本强制校验 `accepted_revision == revision`、`verify_cmd_result.exit_code == 0` 且版本号一致；若 `require_review: true`，还必须存在同版本的 `APPROVED:` 裁决。
3. **固定前缀 + 不可恢复错误即停机（退出码 2）**：
   - 审查报告首行必须严格以 `APPROVED:` 或 `CHANGES_REQUESTED (P0):` / `CHANGES_REQUESTED (P1):` 开头且正文非空、无未闭合代码块截断。
   - 遇到 `STATE_CORRUPT`、`REVIEW_UNAVAILABLE`、`INVALID_VERDICT_PREFIX`、`OUTPUT_TRUNCATED` 或外部上报 `--halt <TASK_ID> --reason <CODE> --detail "<现场>"` 时，立即落盘 `review_blockers.md` 并以退出码 `2` 停机，禁止自动重试或跳过审查；人工确认后用 `--clear-halt <TASK_ID>` 解除。
4. **`output` 长度封顶 + 相对路径白名单 + `write_scopes` 越界校验**：
   - 内联摘要上限 `1500` 字符，超长内容必须落盘并用相对路径引用；所有路径字段正则拦截 `..`、绝对路径与盘符。
   - 带 `--task <TASK_ID>` 运行时，脚本通过 `git status --porcelain -uall` 核对全部已修改与新建未跟踪文件；除任务声明的 `write_scopes` 与护栏自身元数据白名单（`HANDOFF.md`、`tasks.yaml`、`review_blockers.md`、`decisions/task_state.json`、`decisions/dead_ends_and_rulings.md`、`.snapshots/`）外，任何改动直接判 `[越界写入]` 阻断。
5. **显式轮次与续命授权**：
   - 每次门禁失败或独立审查打回，跨会话持久累加 `attempts`；达到 `max_attempts`（默认 3）自动进入 `BUDGET_EXHAUSTED` 停机态（退出码 2）。
   - 禁止 Agent 自动加预算，必须由人工显式执行：
     ```bash
     python -I _tools/verify_stage.py --grant-budget <TASK_ID> --add 2 --reason "人工确认口径调整后重跑"
     ```

---

## 三、干净上下文独立只读审查者（Auditor）提示词模板

重大交付前，新开一个**完全干净的会话**（不继承写作会话任何上下文），直接发送：

```text
你现在是独立只读审查者（Auditor），不修改任何源代码或报告文件。
请仅基于以下材料进行对抗式核查：
1. decisions/active_spec.json 与 decisions/dead_ends_and_rulings.md
2. 原始分析日志 / diagnostics_gate.json
3. .snapshots/ 下的最新 .diff 与目标交付文件

硬性输出格式（缺失首行前缀或截断将自动触发门禁停机）：
- 通过时首行必须严格以 `APPROVED:` 开头，后接不少于一条可核验的证据摘要（引用具体数值/文件名）。
- 不通过时首行必须严格以 `CHANGES_REQUESTED (P0):` 或 `CHANGES_REQUESTED (P1):` 开头，后接逐条阻塞清单。

核查重点：
- 正文摘要与主表是否 100% 匹配唯一生效口径，无旧口径串味；
- 日志中的显著结果、异常或边界跨阈是否全部透明披露，无选择性漏报；
- 方法描述与脚本实现是否一致。
```

---

## 四、跨电脑 / 跨工具安装方法

本 skill 为**纯文件 + Python 3 标准库**（零 pip 依赖、零网络请求），将整个 `offline-icm-harness/` 文件夹（或 `offline-icm-harness.zip` 解压后）放到目标电脑对应目录即可生效：

| 工具 | 放置路径 |
|---|---|
| **Antigravity (Windows)** | `C:\Users\<用户名>\.gemini\config\skills\offline-icm-harness\` |
| **Antigravity (macOS/Linux)** | `~/.gemini/config/skills/offline-icm-harness/` |
| **Claude Code** | `~/.claude/skills/offline-icm-harness/`（或项目内 `.claude/skills/`） |
| **Codex / 通用 `.agents`** | `~/.agents/skills/offline-icm-harness/` |

无需安装额外包；任何安装了 Python 3.10+ 的内网/离线电脑开箱即用。
