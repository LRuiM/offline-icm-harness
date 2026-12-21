#!/usr/bin/env python3
"""
通用离线 ICM 确定性阶段门禁与状态机脚本 v2.0（100% Python 标准库，支持 python -I 隔离模式）

退出码约定:
  0 — PASS（全部硬校验通过）
  1 — FAIL（可修复阻断错误，已写入 review_blockers.md）
  2 — HALT（不可恢复故障 / 审查非法或截断 / 返工预算耗尽，必须立即停机交由人工裁决）

常用命令:
  1. 校验代码/报告/状态机（带 --task 时自动联动 revision 乐观锁、write_scopes 越界校验与轮次计数）:
     python -I _tools/verify_stage.py --stage all --task T2-report-draft
  2. 记录作者产出摘要（内联 <= 1500 字，长报告填相对路径）:
     python -I _tools/verify_stage.py --record-author T2-report-draft --summary "完成主分析草稿" --ref report/draft.md
  3. 记录独立只读审查结论（首行必须为 APPROVED: 或 CHANGES_REQUESTED (P0|P1):）:
     python -I _tools/verify_stage.py --record-review T2-report-draft --file .snapshots/review_T2.md
  4. 锁存快照并推进 accepted_revision（可选同时纯本地 git commit）:
     python -I _tools/verify_stage.py --stage report --task T2-report-draft --accept --commit "milestone: T2 accepted"
  5. 人工显式续命 / 解除停机 / 主动上报不可恢复故障:
     python -I _tools/verify_stage.py --grant-budget T2-report-draft --add 2 --reason "口径调整后重跑"
     python -I _tools/verify_stage.py --clear-halt T2-report-draft
     python -I _tools/verify_stage.py --halt T2-report-draft --reason REVIEW_UNAVAILABLE --detail "审核会话未启动"
"""
import argparse
import difflib
import hashlib
import json
import py_compile
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime
from pathlib import Path, PurePosixPath

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

ROOT = Path(__file__).resolve().parent.parent
SPEC_PATH = ROOT / "decisions" / "active_spec.json"
STATE_PATH = ROOT / "decisions" / "task_state.json"
SNAPSHOT_DIR = ROOT / ".snapshots"
BLOCKERS_PATH = ROOT / "review_blockers.md"

W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"

MAX_INLINE_CHARS = 1500
DEFAULT_MAX_ATTEMPTS = 3

# 护栏自身元数据白名单：不触发 write_scopes 越界误报
HARNESS_META_ALLOWLIST = (
    "HANDOFF.md",
    "tasks.yaml",
    "review_blockers.md",
    "decisions/task_state.json",
    "decisions/dead_ends_and_rulings.md",
    ".snapshots/",
)

APPROVED_PREFIX = "APPROVED:"
CHANGES_REQ_RE = re.compile(r"^CHANGES_REQUESTED\s*\(P[01]\):")

PLACEHOLDER_PATTERNS = [
    (r"\bTODO\b", "TODO 占位符"),
    (r"\bTBD\b", "TBD 占位符"),
    (r"\bFIXME\b", "FIXME 占位符"),
    (r"(?:[|\[（(]\s*待补充\s*[|\]）)]|^\s*待补充\s*$)", "独立待补充占位符"),
    (r"此处省略|略去", "偷懒省略词"),
    (r"\bXX+%?", "XX 占位符"),
    (r"_{4,}", "长下划线占位符"),
]


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def validate_rel_path(rel_str: str, label: str = "路径") -> str:
    """路径白名单校验：仅允许工作区内的相对路径，禁止 .. 与绝对路径/盘符"""
    raw = (rel_str or "").strip()
    if not raw:
        raise ValueError(f"[{label}非法] 路径不能为空")
    norm = raw.replace("\\", "/")
    if norm.startswith("/") or norm.startswith("~") or re.match(r"^[A-Za-z]:", norm):
        raise ValueError(f"[{label}非法] 禁止使用绝对路径或盘符: `{rel_str}`")
    parts = PurePosixPath(norm).parts
    if any(p == ".." for p in parts):
        raise ValueError(f"[{label}非法] 禁止路径穿越 `..`: `{rel_str}`")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm


def validate_inline_length(text: str, label: str) -> None:
    if len(text) > MAX_INLINE_CHARS:
        raise ValueError(
            f"[输出超限] `{label}` 长度 {len(text)} 字符超过上限 {MAX_INLINE_CHARS}；"
            f"请将长内容落盘并用相对路径 `--ref` 引用。"
        )


def load_spec(spec_path: Path) -> dict:
    if not spec_path.is_file():
        sys.exit(f"FAIL: 缺少唯一生效口径文件 -> {spec_path}")
    return json.loads(spec_path.read_text(encoding="utf-8-sig"))


def load_task_state(state_path: Path, required: bool = False) -> dict:
    """加载 decisions/task_state.json；若文件损坏则立即 HALT（退出码 2），禁止静默覆盖"""
    if not state_path.is_file():
        if required:
            return {"schema_version": 2, "tasks": {}}
        return {}
    try:
        data = json.loads(state_path.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict) or not isinstance(data.get("tasks"), dict):
            raise ValueError("缺少顶层 tasks 字典")
        return data
    except Exception as exc:
        msg = f"[STATE_CORRUPT] 状态文件 `{state_path.relative_to(ROOT).as_posix()}` 损坏或格式非法: {exc}"
        write_blockers("state_corrupt", [msg], [], halted_reason="STATE_CORRUPT")
        print(f"HALT (exit 2): {msg}\n已落盘至 {BLOCKERS_PATH.name}，请人工核查后修复，禁止自动清空。")
        sys.exit(2)


def save_task_state(state_path: Path, state: dict) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = state_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    tmp.replace(state_path)


def ensure_task_entry(state: dict, task_id: str, max_attempts: int = DEFAULT_MAX_ATTEMPTS) -> dict:
    if "schema_version" not in state:
        state["schema_version"] = 2
    tasks = state.setdefault("tasks", {})
    if task_id not in tasks:
        tasks[task_id] = {
            "revision": 1,
            "accepted_revision": 0,
            "artifact_hash": "",
            "attempts": 0,
            "max_attempts": max_attempts,
            "budget_grants": [],
            "halted_reason": None,
            "halted_detail": "",
            "author_output": None,
            "verify_cmd_result": None,
            "reviewer_verdict": None,
        }
    else:
        entry = tasks[task_id]
        if max_attempts > int(entry.get("max_attempts", DEFAULT_MAX_ATTEMPTS)) and not entry.get("budget_grants"):
            entry["max_attempts"] = max_attempts
    return tasks[task_id]


def extract_docx_text_stdlib(docx_path: Path) -> str:
    """纯标准库解析 .docx（提取全部段落与表格，支持 python -I 离线运行）"""
    lines = []
    with zipfile.ZipFile(docx_path, "r") as zf:
        xml_bytes = zf.read("word/document.xml")
    root = ET.fromstring(xml_bytes)
    body = root.find(f"{W_NS}body")
    if body is None:
        return ""
    table_idx = 0
    for child in body:
        if child.tag == f"{W_NS}p":
            texts = [t.text for t in child.iter(f"{W_NS}t") if t.text]
            p_text = "".join(texts).strip()
            if p_text:
                lines.append(p_text)
        elif child.tag == f"{W_NS}tbl":
            table_idx += 1
            lines.append(f"\n[TABLE {table_idx}]")
            for tr in child.findall(f"{W_NS}tr"):
                row_cells = []
                for tc in tr.findall(f"{W_NS}tc"):
                    cell_parts = []
                    for p in tc.findall(f"{W_NS}p"):
                        t = "".join(x.text for x in p.iter(f"{W_NS}t") if x.text).strip()
                        if t:
                            cell_parts.append(t)
                    row_cells.append(" ".join(cell_parts))
                lines.append(" | ".join(row_cells))
    return "\n".join(lines)


def extract_text(file_path: Path) -> str:
    suffix = file_path.suffix.lower()
    if suffix in {".md", ".txt", ".csv", ".r", ".py", ".json", ".yaml", ".yml", ".tex"}:
        return file_path.read_text(encoding="utf-8-sig", errors="replace")
    if suffix == ".docx":
        return extract_docx_text_stdlib(file_path)
    sys.exit(f"FAIL: 暂不支持的文件类型: {suffix}")


def compute_artifacts_hash(rel_paths: list[str]) -> str:
    """对任务关联产物计算确定性 SHA-256 指纹，用于自动触发 revision 递增与 reopen"""
    h = hashlib.sha256()
    found = 0
    for rel in sorted(set(rel_paths)):
        try:
            clean = validate_rel_path(rel, "产物路径")
        except ValueError:
            continue
        p = ROOT / clean
        if p.is_file():
            found += 1
            h.update(clean.encode("utf-8"))
            h.update(b"\0")
            h.update(p.read_bytes())
            h.update(b"\0")
        elif p.is_dir():
            for f in sorted(p.rglob("*")):
                if f.is_file() and not f.name.startswith("."):
                    found += 1
                    f_rel = f.relative_to(ROOT).as_posix()
                    h.update(f_rel.encode("utf-8"))
                    h.update(b"\0")
                    h.update(f.read_bytes())
                    h.update(b"\0")
    return f"sha256:{h.hexdigest()}" if found else ""


def sync_revision_lock(entry: dict, artifact_paths: list[str]) -> bool:
    """若产物哈希发生变化，自动 revision + 1（使旧 accepted_revision 与旧审查失效）"""
    if not artifact_paths:
        return False
    new_hash = compute_artifacts_hash(artifact_paths)
    if not new_hash:
        return False
    old_hash = entry.get("artifact_hash") or ""
    if not old_hash:
        entry["artifact_hash"] = new_hash
        return False
    if new_hash != old_hash:
        entry["revision"] = int(entry.get("revision", 1)) + 1
        entry["artifact_hash"] = new_hash
        return True
    return False


def check_local_git_safety() -> list[str]:
    warnings = []
    if not (ROOT / ".git").exists():
        return warnings
    try:
        res = subprocess.run(
            ["git", "remote", "-v"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        if res.stdout.strip():
            warnings.append("[离线安全提醒] 检测到当前 Git 仓库配置了 remote，如涉及公司机密文件请确认是否合规。")
    except FileNotFoundError:
        pass
    return warnings


def _parse_inline_list(raw: str) -> list[str]:
    inner = raw.strip()
    if not inner:
        return []
    return [x.strip().strip("\"'") for x in inner.split(",") if x.strip()]


def parse_tasks_yaml_stdlib(tasks_path: Path) -> list[dict]:
    """零依赖轻量解析 tasks.yaml（含 v2 字段 write_scopes / artifacts / max_attempts / require_review）"""
    tasks: list[dict] = []
    cur: dict | None = None
    for raw in tasks_path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
        line = raw.rstrip()
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        m_id = re.match(r"^\s*-\s+id:\s*(.+?)\s*$", line)
        if m_id:
            if cur:
                tasks.append(cur)
            cur = {
                "id": m_id.group(1).strip("\"'"),
                "status": "pending",
                "depends_on": [],
                "title": "",
                "verify_cmd": "",
                "write_scopes": [],
                "artifacts": [],
                "max_attempts": DEFAULT_MAX_ATTEMPTS,
                "require_review": False,
            }
            continue
        if cur is None:
            continue
        for key in ("status", "title", "verify_cmd"):
            m = re.match(rf"^\s+{key}:\s*(.+?)\s*$", line)
            if m:
                cur[key] = m.group(1).strip("\"'")
                break
        else:
            m_dep = re.match(r"^\s+depends_on:\s*\[(.*)\]\s*$", line)
            if m_dep:
                cur["depends_on"] = _parse_inline_list(m_dep.group(1))
                continue
            m_ws = re.match(r"^\s+write_scopes:\s*\[(.*)\]\s*$", line)
            if m_ws:
                cur["write_scopes"] = _parse_inline_list(m_ws.group(1))
                continue
            m_art = re.match(r"^\s+artifacts:\s*\[(.*)\]\s*$", line)
            if m_art:
                cur["artifacts"] = _parse_inline_list(m_art.group(1))
                continue
            m_ma = re.match(r"^\s+max_attempts:\s*(\d+)\s*$", line)
            if m_ma:
                cur["max_attempts"] = int(m_ma.group(1))
                continue
            m_rr = re.match(r"^\s+require_review:\s*(true|false)\s*$", line, flags=re.IGNORECASE)
            if m_rr:
                cur["require_review"] = m_rr.group(1).lower() == "true"
                continue
    if cur:
        tasks.append(cur)
    return tasks


def check_write_scopes(task: dict) -> list[str]:
    """用 git status --porcelain 对照任务的 write_scopes 检查越界写入（覆盖修改与未跟踪新建文件）"""
    scopes = task.get("write_scopes") or []
    if not scopes:
        return []
    errors: list[str] = []
    norm_scopes: list[str] = []
    for s in scopes:
        try:
            norm_scopes.append(validate_rel_path(s, f"write_scopes({task['id']})"))
        except ValueError as exc:
            errors.append(str(exc))
    if errors:
        return errors
    if not (ROOT / ".git").exists():
        return []

    res = subprocess.run(
        ["git", "status", "--porcelain", "-uall"],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        return []

    def in_allowlist(path_posix: str) -> bool:
        for rule in (*HARNESS_META_ALLOWLIST, *norm_scopes):
            r = rule.rstrip("/")
            if rule.endswith("/"):
                if path_posix == r or path_posix.startswith(r + "/"):
                    return True
            else:
                if path_posix == r or path_posix.startswith(r + "/"):
                    return True
        return False

    violations: list[str] = []
    for line in res.stdout.splitlines():
        if len(line) < 4:
            continue
        raw_path = line[3:].strip()
        if " -> " in raw_path:
            raw_path = raw_path.split(" -> ", 1)[1].strip()
        raw_path = raw_path.strip("\"").replace("\\", "/")
        if not raw_path:
            continue
        if not in_allowlist(raw_path):
            violations.append(raw_path)

    if violations:
        sample = ", ".join(sorted(violations)[:8])
        extra = f" 等共 {len(violations)} 个文件" if len(violations) > 8 else ""
        errors.append(
            f"[越界写入] 任务 `{task['id']}` 允许范围 {norm_scopes}，但检测到范围外改动: {sample}{extra}"
        )
    return errors


def resolve_task_artifacts(task: dict, spec: dict) -> list[str]:
    if task.get("artifacts"):
        return list(task["artifacts"])
    if task.get("require_review"):
        return [str(v).strip() for v in (spec.get("targets") or {}).values() if v and str(v).strip()]
    return []


def check_tasks_state(spec: dict, state: dict) -> tuple[list[str], list[str], list[dict], list[str]]:
    """校验 tasks.yaml 依赖合法性、revision 乐观锁、三栏证据、停机态与预算上限"""
    errors, warnings, ready, halts = [], [], [], []
    tasks_path = ROOT / "tasks.yaml"
    if not tasks_path.is_file():
        return errors, warnings, ready, halts
    tasks = parse_tasks_yaml_stdlib(tasks_path)
    by_id = {t["id"]: t for t in tasks}
    state_tasks = state.get("tasks", {}) if isinstance(state, dict) else {}

    for t in tasks:
        tid = t["id"]
        st = t["status"]
        # 校验 tasks.yaml 中声明的路径白名单
        for fld in ("write_scopes", "artifacts"):
            for p in t.get(fld, []):
                try:
                    validate_rel_path(p, f"{fld}({tid})")
                except ValueError as exc:
                    errors.append(str(exc))

        for dep in t["depends_on"]:
            if dep not in by_id:
                errors.append(f"[状态机错误] 任务 `{tid}` 依赖了不存在的前置任务 `{dep}`")
            elif st in {"done", "in_progress"} and by_id[dep]["status"] != "done":
                errors.append(
                    f"[状态机越级] 任务 `{tid}` 当前为 `{st}`，但前置依赖 `{dep}` 尚未 `done`（当前为 `{by_id[dep]['status']}`）"
                )

        entry = state_tasks.get(tid)
        if entry:
            # 先同步产物哈希，检查是否发生未复核改动（自动 reopen）
            art_paths = resolve_task_artifacts(t, spec)
            if art_paths and entry.get("artifact_hash"):
                curr_hash = compute_artifacts_hash(art_paths)
                if curr_hash and curr_hash != entry["artifact_hash"]:
                    entry["revision"] = int(entry.get("revision", 1)) + 1
                    entry["artifact_hash"] = curr_hash
                    warnings.append(
                        f"[自动 Reopen] 任务 `{tid}` 产物已变更，revision 自动递增至 v{entry['revision']}，旧审查/锁存结论已作废。"
                    )

            if entry.get("halted_reason"):
                halts.append(
                    f"[任务停机 {entry['halted_reason']}] `{tid}` 已暂停: {entry.get('halted_detail', '需人工介入')}（解除请用 --clear-halt 或 --grant-budget）"
                )

            rev = int(entry.get("revision", 1))
            acc_rev = int(entry.get("accepted_revision", 0))
            ver = entry.get("verify_cmd_result") or {}
            rev_v = entry.get("reviewer_verdict") or {}

            if st == "done":
                if acc_rev != rev:
                    errors.append(
                        f"[版本乐观锁失效] 任务 `{tid}` 标为 `done`，但当前 revision=v{rev} 与已锁存 accepted_revision=v{acc_rev} 不一致（请重跑门禁并 --accept）。"
                    )
                if ver.get("exit_code") != 0 or int(ver.get("revision", 0)) != rev:
                    errors.append(
                        f"[缺少机审证据] 任务 `{tid}` 缺少针对当前 revision=v{rev} 的退出码 0 门禁记录（verify_cmd_result）。"
                    )
                if t.get("require_review"):
                    if rev_v.get("prefix") != APPROVED_PREFIX or int(rev_v.get("revision", 0)) != rev:
                        errors.append(
                            f"[缺少独立裁决] 任务 `{tid}` 要求独立审查（require_review: true），但缺少当前 revision=v{rev} 的 `{APPROVED_PREFIX}` 裁决。"
                        )

            # 校验内联长度与相对路径白名单
            for col in ("author_output", "reviewer_verdict"):
                obj = entry.get(col)
                if isinstance(obj, dict):
                    try:
                        validate_inline_length(str(obj.get("summary", "")), f"{tid}.{col}.summary")
                        for rk in ("artifact_ref", "report_ref"):
                            if obj.get(rk):
                                validate_rel_path(str(obj[rk]), f"{tid}.{col}.{rk}")
                    except ValueError as exc:
                        errors.append(str(exc))

        if st == "pending" and all(d in by_id and by_id[d]["status"] == "done" for d in t["depends_on"]):
            ready.append(t)

    return errors, warnings, ready, halts


def check_graphify_drift(spec: dict, strict_override: bool = False) -> tuple[list[str], list[str]]:
    """检查 Graphify 知识图谱是否滞后于知识层/决策层改动（防图谱漂移）"""
    errors, warnings = [], []
    cfg = spec.get("graphify_gate") or {}
    graph_rel = (cfg.get("graph_file") or "graphify-out/graph.json").strip()
    watch_dirs = cfg.get("watch_dirs") or ["decisions", "concepts", "plans", "claims", "sources"]
    strict = bool(cfg.get("strict", False)) or strict_override

    graph_path = ROOT / graph_rel
    if not graph_path.is_file():
        if strict:
            errors.append(f"[图谱缺失] 严格模式下未找到 Graphify 图谱文件: `{graph_rel}`")
        return errors, warnings

    graph_mtime = graph_path.stat().st_mtime
    newer_files: list[str] = []
    for d in watch_dirs:
        dp = ROOT / d
        if not dp.is_dir():
            continue
        for f in dp.rglob("*"):
            if not f.is_file() or f.name.startswith("."):
                continue
            # task_state.json 为动态执行态，不触发知识图谱漂移
            if f.name == "task_state.json":
                continue
            if f.suffix.lower() not in {".md", ".json", ".yaml", ".yml", ".py", ".r"}:
                continue
            if f.stat().st_mtime > graph_mtime + 5.0:
                newer_files.append(f.relative_to(ROOT).as_posix())

    if newer_files:
        sample = ", ".join(sorted(newer_files)[:5])
        extra = f" 等共 {len(newer_files)} 个文件" if len(newer_files) > 5 else ""
        msg = f"[图谱漂移] `{graph_rel}` 晚于知识层/脚本改动（{sample}{extra}），请增量刷新 `/graphify`。"
        if strict:
            errors.append(msg)
        else:
            warnings.append(msg)
    return errors, warnings


def check_code_and_diagnostics(spec: dict) -> tuple[list[str], list[str]]:
    errors, warnings = [], []

    for rule in spec.get("code_rules", []):
        rel = (rule.get("file") or "").strip()
        if not rel:
            continue
        path = ROOT / rel
        if not path.is_file():
            errors.append(f"[代码缺失 {rule.get('id', '')}] 找不到文件: {rel}")
            continue
        text = path.read_text(encoding="utf-8-sig", errors="replace")
        if path.suffix.lower() == ".py":
            try:
                py_compile.compile(str(path), doraise=True)
            except py_compile.PyCompileError as exc:
                errors.append(f"[语法错误] `{rel}` 编译失败: {exc}")
        forbid_rx = (rule.get("forbid_regex") or "").strip()
        if forbid_rx and re.search(forbid_rx, text):
            errors.append(f"[代码红线 {rule.get('id', '')}] `{rel}` 命中禁止模式 `{forbid_rx}` -> {rule.get('reason', '')}")
        require_rx = (rule.get("require_regex") or "").strip()
        if require_rx and not re.search(require_rx, text):
            errors.append(f"[代码缺失 {rule.get('id', '')}] `{rel}` 未命中必需模式 `{require_rx}` -> {rule.get('reason', '')}")

    for gate in spec.get("diagnostics_gates", []):
        rel = (gate.get("file") or "").strip()
        if not rel:
            continue
        path = ROOT / rel
        if not path.is_file():
            msg = f"[诊断缺失] 未找到 `{rel}`（{gate.get('description', '')}）"
            if gate.get("required", False):
                errors.append(msg)
            else:
                warnings.append(msg)
            continue
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        key = gate.get("metric_key", "")
        val = data.get(key)
        if val is None:
            errors.append(f"[诊断缺键] `{rel}` 缺少字段 `{key}`")
            continue
        if "max_value" in gate and float(val) >= float(gate["max_value"]):
            errors.append(f"[诊断超限] `{rel}` `{key}` = {val} >= 上限 {gate['max_value']}")
        if "min_value" in gate and float(val) <= float(gate["min_value"]):
            errors.append(f"[诊断低于下限] `{rel}` `{key}` = {val} <= 下限 {gate['min_value']}")

    for watch in spec.get("script_size_watch", []):
        rel = (watch.get("file") or "").strip()
        if not rel:
            continue
        path = ROOT / rel
        if path.is_file():
            n_lines = len(path.read_text(encoding="utf-8-sig", errors="replace").splitlines())
            max_lines = int(watch.get("max_lines", 500))
            if n_lines > max_lines:
                warnings.append(f"[结构债务] `{rel}` 当前 {n_lines} 行（>{max_lines} 行）：{watch.get('advice', '建议拆分为模块化文件')}")

    return errors, warnings


def check_report_text(spec: dict, text: str, label: str) -> tuple[list[str], list[str]]:
    errors, warnings = [], []

    for pat, desc in PLACEHOLDER_PATTERNS:
        hits = re.findall(pat, text, flags=re.IGNORECASE | re.MULTILINE)
        if hits:
            sample = ", ".join(sorted(set(hits))[:5])
            errors.append(f"[{label} | 占位符] 命中 `{desc}` ({len(hits)} 处): {sample}")

    for item in spec.get("primary_must_contain", []):
        token = str(item.get("token", "")).strip()
        if not token or token.startswith("REPLACE_WITH_"):
            continue
        if token not in text:
            errors.append(f"[{label} | 主口径缺失] 未找到 {item.get('label', '关键指标')}: `{token}`")

    ratio = float(spec.get("headline_zone_ratio", 0.2))
    min_c = int(spec.get("headline_zone_min_chars", 4000))
    max_c = int(spec.get("headline_zone_max_chars", 12000))
    head_cut = min(max(int(len(text) * ratio), min_c), max_c)
    head_text = text[:head_cut]
    for marker in spec.get("superseded_headline_markers", []):
        for tok in marker.get("headline_tokens", []):
            if tok and tok in head_text:
                errors.append(
                    f"[{label} | 旧口径串味] 前部摘要区出现已淘汰口径 `{marker.get('code', '')}` 标记 `{tok}`（{marker.get('reason', '')}）"
                )

    for item in spec.get("mandatory_disclosures", []):
        pats = [p for p in item.get("any_of_patterns", []) if p]
        if pats and not any(re.search(p, text, flags=re.IGNORECASE) for p in pats):
            errors.append(f"[{label} | 漏报必披露项 {item.get('id', '')}] {item.get('description', '')}")

    for rule in spec.get("forbidden_patterns", []):
        pat = (rule.get("pattern") or "").strip()
        if not pat or pat.startswith("REPLACE_WITH_"):
            continue
        m = re.search(pat, text, flags=re.IGNORECASE)
        if m:
            errors.append(f"[{label} | 红线禁用表述] 命中 `{m.group(0)}` -> {rule.get('reason', '')}")

    empty_cells = re.findall(r"\|\s*\|", text)
    if len(empty_cells) > 20:
        warnings.append(f"[{label} | 表格空单元] 检测到 {len(empty_cells)} 处相邻空白单元格，建议抽检")

    return errors, warnings


def build_snapshot_diff(stage_key: str, text: str) -> Path:
    SNAPSHOT_DIR.mkdir(exist_ok=True)
    curr_path = SNAPSHOT_DIR / f"{stage_key}_current.txt"
    acc_path = SNAPSHOT_DIR / f"{stage_key}_accepted.txt"
    diff_path = SNAPSHOT_DIR / f"{stage_key}.diff"

    curr_path.write_text(text, encoding="utf-8", newline="\n")
    prev_lines = (
        acc_path.read_text(encoding="utf-8").splitlines(keepends=True)
        if acc_path.is_file()
        else []
    )
    curr_lines = text.splitlines(keepends=True)
    diff = list(
        difflib.unified_diff(
            prev_lines,
            curr_lines,
            fromfile=f"{stage_key}_accepted",
            tofile=f"{stage_key}_current",
            n=2,
        )
    )
    diff_path.write_text("".join(diff), encoding="utf-8", newline="\n")
    return diff_path


def write_blockers(stage: str, errors: list[str], warnings: list[str], halted_reason: str | None = None) -> None:
    title = f"# HALTED ({halted_reason}) — `{stage}`" if halted_reason else f"# Review Blockers — `{stage}`"
    lines = [
        title,
        "",
        f"> 生成时间：{now_str()}（由 `_tools/verify_stage.py` 自动生成）",
        "",
    ]
    if halted_reason:
        lines.extend([
            "> **停机指令**：不可恢复错误或预算耗尽已触发。**禁止自动重试、禁止跳过审查**，请立即上报人工裁决。",
            "",
        ])
    lines.extend([f"## 阻断项（共 {len(errors)} 项，必须全部清零）", ""])
    for i, e in enumerate(errors, 1):
        lines.append(f"{i}. {e}")
    if warnings:
        lines.extend(["", f"## 警告项（共 {len(warnings)} 项，建议核对）", ""])
        for i, w in enumerate(warnings, 1):
            lines.append(f"{i}. {w}")
    BLOCKERS_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")


def run_local_commit(message: str) -> None:
    if not (ROOT / ".git").exists():
        print("提示：未检测到本地 .git 仓库，跳过 --commit。")
        return
    subprocess.run(["git", "add", "-A"], cwd=str(ROOT), check=True)
    status = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=True,
    )
    if not status.stdout.strip():
        print("本地 Git 工作区无新增改动，无需提交。")
        return
    subprocess.run(["git", "commit", "-m", message], cwd=str(ROOT), check=True)
    print(f"已完成纯本地 Git 检查点提交: {message}")


def find_task_def(task_id: str) -> dict:
    tasks_path = ROOT / "tasks.yaml"
    if tasks_path.is_file():
        for t in parse_tasks_yaml_stdlib(tasks_path):
            if t["id"] == task_id:
                return t
    return {
        "id": task_id,
        "status": "pending",
        "depends_on": [],
        "title": "",
        "verify_cmd": "",
        "write_scopes": [],
        "artifacts": [],
        "max_attempts": DEFAULT_MAX_ATTEMPTS,
        "require_review": False,
    }


def handle_record_author(task_id: str, summary: str, ref: str | None, spec: dict) -> None:
    try:
        validate_inline_length(summary, "author_output.summary")
        clean_ref = validate_rel_path(ref, "author_output.artifact_ref") if ref else ""
    except ValueError as exc:
        print(f"FAIL: {exc}")
        sys.exit(1)

    tdef = find_task_def(task_id)
    state = load_task_state(STATE_PATH, required=True)
    entry = ensure_task_entry(state, task_id, tdef["max_attempts"])
    if entry.get("halted_reason"):
        print(f"HALT (exit 2): 任务 `{task_id}` 处于停机态 `{entry['halted_reason']}`，请先人工处理。")
        sys.exit(2)

    arts = resolve_task_artifacts(tdef, spec)
    if clean_ref:
        arts.append(clean_ref)
    bumped = sync_revision_lock(entry, arts)
    entry["author_output"] = {
        "summary": summary.strip(),
        "artifact_ref": clean_ref,
        "revision": entry["revision"],
        "updated_at": now_str(),
    }
    save_task_state(STATE_PATH, state)
    bump_note = "（检测到产物变更，已自动 reopen 并递增 revision）" if bumped else ""
    print(f"OK: 已记录 `{task_id}` 作者产出（revision=v{entry['revision']}）{bump_note}。")


def handle_record_review(task_id: str, file_arg: str | None, text_arg: str | None, spec: dict) -> None:
    tdef = find_task_def(task_id)
    state = load_task_state(STATE_PATH, required=True)
    entry = ensure_task_entry(state, task_id, tdef["max_attempts"])
    if entry.get("halted_reason"):
        print(f"HALT (exit 2): 任务 `{task_id}` 已停机 `{entry['halted_reason']}`，禁止继续写入审查。")
        sys.exit(2)

    report_ref = ""
    if file_arg:
        try:
            report_ref = validate_rel_path(file_arg, "review_file")
        except ValueError as exc:
            print(f"FAIL: {exc}")
            sys.exit(1)
        p = ROOT / report_ref
        if not p.is_file():
            entry["halted_reason"] = "REVIEW_UNAVAILABLE"
            entry["halted_detail"] = f"审查文件不存在: {report_ref}"
            save_task_state(STATE_PATH, state)
            write_blockers(task_id, [entry["halted_detail"]], [], halted_reason="REVIEW_UNAVAILABLE")
            print(f"HALT (exit 2): [REVIEW_UNAVAILABLE] {entry['halted_detail']}")
            sys.exit(2)
        raw_text = p.read_text(encoding="utf-8-sig", errors="replace").strip()
    elif text_arg is not None:
        raw_text = text_arg.strip()
    else:
        print("FAIL: --record-review 必须提供 --file 或 --text。")
        sys.exit(1)

    # 先同步产物指纹：若产物在审查期间被改动，revision 自动递增
    arts = resolve_task_artifacts(tdef, spec)
    sync_revision_lock(entry, arts)

    non_empty_lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip()]
    first_line = non_empty_lines[0] if non_empty_lines else ""

    # 校验固定前缀 + 防截断/空证据
    is_approved = first_line.startswith(APPROVED_PREFIX)
    is_changes = bool(CHANGES_REQ_RE.match(first_line))
    unclosed_fence = raw_text.count("```") % 2 == 1
    body_after_prefix = first_line[len(APPROVED_PREFIX):].strip() if is_approved else (
        re.sub(CHANGES_REQ_RE, "", first_line, count=1).strip() if is_changes else ""
    )
    has_evidence = len(body_after_prefix) >= 6 or len(non_empty_lines) >= 2

    if not (is_approved or is_changes) or unclosed_fence or not has_evidence:
        reason = "OUTPUT_TRUNCATED" if unclosed_fence else "INVALID_VERDICT_PREFIX"
        detail = (
            f"审查结论首行必须为 `{APPROVED_PREFIX}` 或 `CHANGES_REQUESTED (P0|P1):` 且含非空未截断证据；"
            f"实际首行: `{first_line[:80]}`"
        )
        entry["halted_reason"] = reason
        entry["halted_detail"] = detail
        save_task_state(STATE_PATH, state)
        write_blockers(task_id, [f"[{reason}] {detail}"], [], halted_reason=reason)
        print(f"HALT (exit 2): [{reason}] {detail}")
        sys.exit(2)

    # 超长审查正文强制落盘并用相对路径引用，内联仅保留短摘要
    if len(raw_text) > MAX_INLINE_CHARS and not report_ref:
        SNAPSHOT_DIR.mkdir(exist_ok=True)
        auto_ref = f".snapshots/review_{task_id}_v{entry['revision']}.md"
        (ROOT / auto_ref).write_text(raw_text + "\n", encoding="utf-8", newline="\n")
        report_ref = auto_ref

    summary = raw_text[:MAX_INLINE_CHARS]
    prefix_token = APPROVED_PREFIX if is_approved else first_line.split(":", 1)[0] + ":"
    entry["reviewer_verdict"] = {
        "prefix": prefix_token,
        "summary": summary,
        "report_ref": report_ref,
        "revision": entry["revision"],
        "updated_at": now_str(),
    }

    if is_changes:
        entry["accepted_revision"] = 0
        entry["attempts"] = int(entry.get("attempts", 0)) + 1
        max_att = int(entry.get("max_attempts", tdef["max_attempts"]))
        if entry["attempts"] >= max_att:
            entry["halted_reason"] = "BUDGET_EXHAUSTED"
            entry["halted_detail"] = (
                f"任务 `{task_id}` 累计返工已达上限 {entry['attempts']}/{max_att} 轮，触发熔断；"
                f"请人工评估上游口径后再用 `--grant-budget {task_id} --add N` 授权续命。"
            )
            save_task_state(STATE_PATH, state)
            write_blockers(task_id, [entry["halted_detail"], summary], [], halted_reason="BUDGET_EXHAUSTED")
            print(f"HALT (exit 2): [BUDGET_EXHAUSTED] {entry['halted_detail']}")
            sys.exit(2)
        save_task_state(STATE_PATH, state)
        write_blockers(task_id, [f"[独立审查打回 {entry['attempts']}/{max_att}] {summary}"], [])
        print(f"FAIL: 已记录独立审查打回（{prefix_token}，累计轮次 {entry['attempts']}/{max_att}），已写入 review_blockers.md。")
        sys.exit(1)

    save_task_state(STATE_PATH, state)
    print(f"PASS: 已记录 `{task_id}` 独立审查通过（{APPROVED_PREFIX}，绑定 revision=v{entry['revision']}）。")


def handle_halt(task_id: str, reason: str, detail: str) -> None:
    tdef = find_task_def(task_id)
    state = load_task_state(STATE_PATH, required=True)
    entry = ensure_task_entry(state, task_id, tdef["max_attempts"])
    entry["halted_reason"] = reason.strip() or "UNRECOVERABLE_ERROR"
    entry["halted_detail"] = detail.strip() or "外部执行器上报不可恢复故障"
    save_task_state(STATE_PATH, state)
    write_blockers(task_id, [f"[{entry['halted_reason']}] {entry['halted_detail']}"], [], halted_reason=entry["halted_reason"])
    print(f"HALT (exit 2): 已冻结任务 `{task_id}` ({entry['halted_reason']}) 并落盘 review_blockers.md。")
    sys.exit(2)


def handle_clear_halt(task_id: str) -> None:
    state = load_task_state(STATE_PATH, required=True)
    entry = state.get("tasks", {}).get(task_id)
    if not entry:
        print(f"FAIL: 未在 task_state.json 中找到任务 `{task_id}`。")
        sys.exit(1)
    if entry.get("halted_reason") == "BUDGET_EXHAUSTED":
        print(f"FAIL: `{task_id}` 因预算耗尽停机，请使用 `--grant-budget {task_id} --add N` 显式授权续命。")
        sys.exit(1)
    entry["halted_reason"] = None
    entry["halted_detail"] = ""
    save_task_state(STATE_PATH, state)
    print(f"OK: 已人工解除任务 `{task_id}` 的停机态。")


def handle_grant_budget(task_id: str, add: int, reason: str) -> None:
    if add <= 0:
        print("FAIL: --add 必须为正整数。")
        sys.exit(1)
    tdef = find_task_def(task_id)
    state = load_task_state(STATE_PATH, required=True)
    entry = ensure_task_entry(state, task_id, tdef["max_attempts"])
    entry["max_attempts"] = int(entry.get("max_attempts", tdef["max_attempts"])) + add
    entry.setdefault("budget_grants", []).append(
        {"added": add, "reason": reason.strip() or "人工显式授权续命", "granted_at": now_str()}
    )
    if entry.get("halted_reason") == "BUDGET_EXHAUSTED":
        entry["halted_reason"] = None
        entry["halted_detail"] = ""
    save_task_state(STATE_PATH, state)
    print(
        f"OK: 已为 `{task_id}` 追加 {add} 轮预算（当前已用 {entry['attempts']} / 新上限 {entry['max_attempts']}），停机态已解除。"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="通用离线 ICM 确定性阶段门禁与状态机 v2.0")
    parser.add_argument("--stage", default="all", choices=["code", "report", "state", "all"], help="校验阶段")
    parser.add_argument("--spec", default=str(SPEC_PATH), help="active_spec.json 路径")
    parser.add_argument("--target", help="可选：指定要校验的单个文档（相对工作区根或绝对路径）")
    parser.add_argument("--task", help="可选：绑定当前校验到 tasks.yaml 中的任务 ID（启用 revision 乐观锁、write_scopes 与轮次熔断）")
    parser.add_argument("--strict-graph", action="store_true", help="将 Graphify 图谱漂移升格为阻断级错误")
    parser.add_argument("--accept", action="store_true", help="硬校验全绿且满足审查要求后锁存快照与 accepted_revision")
    parser.add_argument("--commit", help="配合 --accept 使用：锁存快照后执行纯本地 git commit")

    # v2 状态机子命令
    parser.add_argument("--record-author", metavar="TASK_ID", help="记录某任务的作者产出摘要")
    parser.add_argument("--record-review", metavar="TASK_ID", help="记录某任务的独立只读审查结论")
    parser.add_argument("--summary", default="", help="配合 --record-author：短摘要（<=1500 字）")
    parser.add_argument("--ref", default="", help="配合 --record-author：长产物相对路径")
    parser.add_argument("--file", dest="review_file", help="配合 --record-review：审查报告相对路径")
    parser.add_argument("--text", dest="review_text", help="配合 --record-review：直接传入审查文本")
    parser.add_argument("--halt", metavar="TASK_ID", help="主动将任务置为不可恢复停机态（exit 2）")
    parser.add_argument("--clear-halt", metavar="TASK_ID", help="人工解除非预算类停机态")
    parser.add_argument("--grant-budget", metavar="TASK_ID", help="人工显式为熔断任务追加返工轮次预算")
    parser.add_argument("--add", type=int, default=2, help="配合 --grant-budget：追加的轮数")
    parser.add_argument("--reason", default="", help="配合 --halt 或 --grant-budget：原因说明")
    parser.add_argument("--detail", default="", help="配合 --halt：详细现场信息")
    args = parser.parse_args()

    # 处理独立状态机操作
    if args.halt:
        handle_halt(args.halt, args.reason, args.detail)
        return
    if args.clear_halt:
        handle_clear_halt(args.clear_halt)
        return
    if args.grant_budget:
        handle_grant_budget(args.grant_budget, args.add, args.reason)
        return

    spec = load_spec(Path(args.spec))
    if args.record_author:
        handle_record_author(args.record_author, args.summary, args.ref or None, spec)
        return
    if args.record_review:
        handle_record_review(args.record_review, args.review_file, args.review_text, spec)
        return

    # 加载动态状态（若损坏则直接 HALT exit 2）
    state = load_task_state(STATE_PATH, required=bool(args.task))
    state_dirty = False
    task_def: dict | None = None
    task_entry: dict | None = None

    if args.task:
        task_def = find_task_def(args.task)
        task_entry = ensure_task_entry(state, args.task, task_def["max_attempts"])
        state_dirty = True
        if task_entry.get("halted_reason"):
            msg = (
                f"[{task_entry['halted_reason']}] 任务 `{args.task}` 处于停机态："
                f"{task_entry.get('halted_detail', '需人工介入')}。"
            )
            print(f"HALT (exit 2): {msg}")
            sys.exit(2)
        if sync_revision_lock(task_entry, resolve_task_artifacts(task_def, spec)):
            print(f"[自动 Reopen] 检测到 `{args.task}` 产物变更，revision 已递增至 v{task_entry['revision']}（旧审核已作废）。")

    all_errors: list[str] = []
    all_warnings: list[str] = check_local_git_safety()
    all_halts: list[str] = []
    snapshot_targets: list[tuple[str, str]] = []
    ready_tasks: list[dict] = []

    if args.stage in {"state", "all"}:
        e, w, ready_tasks, halts = check_tasks_state(spec, state)
        all_errors.extend(e)
        all_warnings.extend(w)
        all_halts.extend(halts)
        if state:
            state_dirty = True
        ge, gw = check_graphify_drift(spec, strict_override=args.strict_graph)
        all_errors.extend(ge)
        all_warnings.extend(gw)

    if task_def:
        all_errors.extend(check_write_scopes(task_def))

    if args.stage in {"code", "all"}:
        e, w = check_code_and_diagnostics(spec)
        all_errors.extend(e)
        all_warnings.extend(w)

    if args.stage in {"report", "all"}:
        targets: list[tuple[str, Path]] = []
        if args.target:
            p = Path(args.target)
            p = p if p.is_absolute() else (ROOT / p)
            targets.append((p.stem, p))
        else:
            for key, rel in spec.get("targets", {}).items():
                if rel and str(rel).strip():
                    targets.append((key, ROOT / str(rel).strip()))

        if not targets:
            all_warnings.append("[未配置报告目标] 请在 `decisions/active_spec.json` 的 `targets` 中配置目标报告路径，或传 `--target`。")

        for key, path in targets:
            if not path.is_file():
                all_errors.append(f"[{key} | 文件缺失] 找不到目标产物: {path}")
                continue
            text = extract_text(path)
            e, w = check_report_text(spec, text, key)
            all_errors.extend(e)
            all_warnings.extend(w)
            diff_path = build_snapshot_diff(f"{args.stage}_{key}", text)
            snapshot_targets.append((f"{args.stage}_{key}", text))
            print(f"[镜像Diff] {key} -> {diff_path.relative_to(ROOT).as_posix()} (提取字符数: {len(text)})")

    if all_warnings:
        print(f"\nWARN ({len(all_warnings)} 项提示):")
        for i, w in enumerate(all_warnings, 1):
            print(f"  {i}. {w}")

    if all_halts:
        if state_dirty:
            save_task_state(STATE_PATH, state)
        write_blockers(args.stage, all_halts + all_errors, all_warnings, halted_reason="TASK_HALTED")
        print(f"\nHALT (exit 2) 存在 {len(all_halts)} 项停机阻断，禁止继续推进：")
        for i, h in enumerate(all_halts, 1):
            print(f"  {i}. {h}")
        sys.exit(2)

    if all_errors:
        if task_entry is not None and task_def is not None:
            task_entry["verify_cmd_result"] = {
                "exit_code": 1,
                "stage": args.stage,
                "revision": task_entry["revision"],
                "updated_at": now_str(),
            }
            task_entry["attempts"] = int(task_entry.get("attempts", 0)) + 1
            max_att = int(task_entry.get("max_attempts", task_def["max_attempts"]))
            if task_entry["attempts"] >= max_att:
                task_entry["halted_reason"] = "BUDGET_EXHAUSTED"
                task_entry["halted_detail"] = (
                    f"任务 `{args.task}` 累计失败已达上限 {task_entry['attempts']}/{max_att} 轮，触发熔断；"
                    f"请人工裁决后用 `--grant-budget {args.task} --add N` 授权续命。"
                )
                save_task_state(STATE_PATH, state)
                write_blockers(args.stage, [task_entry["halted_detail"], *all_errors], all_warnings, halted_reason="BUDGET_EXHAUSTED")
                print(f"\nHALT (exit 2): [BUDGET_EXHAUSTED] {task_entry['halted_detail']}")
                sys.exit(2)
            save_task_state(STATE_PATH, state)
        elif state_dirty:
            save_task_state(STATE_PATH, state)

        print(f"\nFAIL [{args.stage}] 共发现 {len(all_errors)} 项阻断级硬校验错误：")
        for i, e in enumerate(all_errors, 1):
            print(f"  {i}. {e}")
        write_blockers(args.stage, all_errors, all_warnings)
        print(f"\n已落盘至: {BLOCKERS_PATH.relative_to(ROOT).as_posix()}（请直接喂给执行 Agent 修复后重跑）")
        sys.exit(1)

    # 机审全部通过
    if task_entry is not None and task_def is not None:
        task_entry["verify_cmd_result"] = {
            "exit_code": 0,
            "stage": args.stage,
            "revision": task_entry["revision"],
            "updated_at": now_str(),
        }
        state_dirty = True

    # 若要求 --accept，校验是否满足独立审查（require_review）与当前 revision 一致
    if args.accept and task_entry is not None and task_def is not None:
        if task_def.get("require_review"):
            rv = task_entry.get("reviewer_verdict") or {}
            if rv.get("prefix") != APPROVED_PREFIX or int(rv.get("revision", 0)) != int(task_entry["revision"]):
                if state_dirty:
                    save_task_state(STATE_PATH, state)
                msg = (
                    f"[拒绝锁存] 任务 `{args.task}` 要求独立审查（require_review: true），"
                    f"但缺少针对当前 revision=v{task_entry['revision']} 的 `{APPROVED_PREFIX}` 裁决。"
                )
                print(f"\nFAIL: {msg}")
                write_blockers(args.stage, [msg], all_warnings)
                sys.exit(1)
        task_entry["accepted_revision"] = int(task_entry["revision"])
        state_dirty = True

    if state_dirty and state:
        save_task_state(STATE_PATH, state)

    print(f"\nPASS [{args.stage}] 全部硬校验通过（0 阻断错误）！")
    if task_entry is not None:
        print(
            f"任务状态 `{args.task}`: revision=v{task_entry['revision']}, "
            f"accepted_revision=v{task_entry['accepted_revision']}, "
            f"attempts={task_entry['attempts']}/{task_entry['max_attempts']}"
        )
    if ready_tasks:
        nxt = ready_tasks[0]
        print(f"下一就绪任务 (Next Ready): `{nxt['id']}` — {nxt['title']}")
        if nxt.get("verify_cmd"):
            print(f"  验收命令: {nxt['verify_cmd']}")

    if args.accept:
        SNAPSHOT_DIR.mkdir(exist_ok=True)
        for skey, text in snapshot_targets:
            (SNAPSHOT_DIR / f"{skey}_accepted.txt").write_text(text, encoding="utf-8", newline="\n")
        if BLOCKERS_PATH.is_file():
            BLOCKERS_PATH.unlink()
        print("已锁存本地基准快照（.snapshots/*_accepted.txt），并清理 review_blockers.md。")
        if args.commit:
            run_local_commit(args.commit)
    else:
        print("提示：请查看 .snapshots/*.diff 或由独立只读会话终审，确认无误后加 `--accept`（可选 `--commit`）锁存。")


if __name__ == "__main__":
    main()
