#!/usr/bin/env python3
"""
通用离线 ICM 确定性阶段门禁与状态机脚本 v2.2（100% Python 标准库，支持 python -I 隔离模式）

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
  6. 真实执行 verify_cmd（带 --task 且门禁内置校验全绿后自动触发）:
     - tasks.yaml 可用 verify_timeout 指定超时秒数（默认 300，上限 3600），超时杀进程树；
     - 子进程环境自动剔除密钥/加载器类变量，输出封顶 1 MiB，失败输出脱敏后落盘 .snapshots/verify_<TASK_ID>.log；
     - verify_cmd 若指向 verify_stage.py 自身（自引用门禁）则跳过重复执行，由本次内置校验承担；
     - 仅调试时可用 --skip-verify-cmd 跳过真实执行。
"""
import argparse
import difflib
import hashlib
import json
import os
import py_compile
import re
import signal
import subprocess
import sys
import tempfile
import time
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
ACTIVE_INDEX_PATH = ROOT / "decisions" / "active_index.md"
HANDOFF_PATH = ROOT / "HANDOFF.md"
SNAPSHOT_DIR = ROOT / ".snapshots"
BLOCKERS_PATH = ROOT / "review_blockers.md"

W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"

MAX_INLINE_CHARS = 1500
DEFAULT_HANDOFF_WARN_BYTES = 8192
DEFAULT_HANDOFF_WARN_LINES = 80
DEFAULT_L0_WARN_BYTES = 12288
DEFAULT_COLD_READ_POLICY = {
    "handoff_max_bytes": DEFAULT_HANDOFF_WARN_BYTES,
    "handoff_max_lines": DEFAULT_HANDOFF_WARN_LINES,
    "l0_total_max_bytes": DEFAULT_L0_WARN_BYTES,
}
DEFAULT_MAX_ATTEMPTS = 3

# ---- verify_cmd 真实执行（verify-gate）参数 ----
DEFAULT_VERIFY_TIMEOUT_SECONDS = 300
MAX_VERIFY_TIMEOUT_SECONDS = 3600
VERIFY_CAPTURE_CAP_BYTES = 1024 * 1024
VERIFY_PREVIEW_CHARS = 1500
VERIFY_ENV_GUARD = "OFFLINE_ICM_INSIDE_VERIFY"
VERIFY_SELF_REF_RE = re.compile(r"verify_stage\.py", re.IGNORECASE)

# 护栏自身元数据白名单：不触发 write_scopes 越界误报
HARNESS_META_ALLOWLIST = (
    "HANDOFF.md",
    "tasks.yaml",
    "review_blockers.md",
    "decisions/task_state.json",
    "decisions/dead_ends_and_rulings.md",
    "decisions/active_index.md",
    ".snapshots/",
)

# 产物指纹回退（artifacts 未声明时取 write_scopes）要剔除的账本/状态路径：
# 这些文件由 harness 自身或人工裁决维护，不应让任务的产物指纹跟着抖动而反复 reopen。
ARTIFACT_FALLBACK_EXCLUDE = (
    "HANDOFF.md",
    "tasks.yaml",
    "review_blockers.md",
    ".gitignore",
    "AGENTS.md",
    "CONTEXT.md",
    "decisions/",
    "_tools/",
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


def compute_evidence_digest(task_def: dict, entry: dict) -> str:
    """审查/锁存所覆盖内容的规范化指纹：任务契约要点 + 作者产出 + 产物哈希（显示型元数据不参与）"""
    author = entry.get("author_output") or {}
    payload = {
        "id": task_def.get("id", ""),
        "title": task_def.get("title", ""),
        "verify_cmd": task_def.get("verify_cmd", ""),
        "verify_timeout": int(task_def.get("verify_timeout", DEFAULT_VERIFY_TIMEOUT_SECONDS)),
        "write_scopes": list(task_def.get("write_scopes") or []),
        "artifacts": list(task_def.get("artifacts") or []),
        "require_review": bool(task_def.get("require_review")),
        "author_summary": str(author.get("summary", "") or ""),
        "author_ref": str(author.get("artifact_ref", "") or ""),
        "artifact_hash": str(entry.get("artifact_hash", "") or ""),
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _kill_process_tree(proc) -> None:
    """优先杀整棵进程树（Windows: taskkill /T /F；POSIX: killpg），失败时退回 proc.kill() 并做短宽限等待"""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, check=False)
        else:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except Exception:
        pass
    try:
        proc.wait(timeout=2)
        return
    except Exception:
        pass
    try:
        proc.kill()
    except Exception:
        pass
    try:
        proc.wait(timeout=2)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def run_verify_command(cmd: str, timeout_seconds: int) -> dict:
    """真实执行 verify_cmd：超时杀进程树、stdout/stderr 各封顶 1 MiB（临时文件承接，避免管道死锁）"""
    started = time.monotonic()
    outcome = {"exit_code": None, "timed_out": False, "duration_ms": 0, "output": "", "error": ""}
    try:
        with tempfile.TemporaryFile() as out_f, tempfile.TemporaryFile() as err_f:
            kwargs = {
                "cwd": str(ROOT),
                "env": {**os.environ, VERIFY_ENV_GUARD: "1"},
                "stdin": subprocess.DEVNULL,
                "stdout": out_f,
                "stderr": err_f,
                "shell": True,
            }
            if os.name == "nt":
                kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            else:
                kwargs["start_new_session"] = True
            proc = subprocess.Popen(cmd, **kwargs)
            try:
                proc.wait(timeout=timeout_seconds)
            except subprocess.TimeoutExpired:
                outcome["timed_out"] = True
                _kill_process_tree(proc)
            outcome["exit_code"] = proc.returncode
            out_f.seek(0)
            err_f.seek(0)
            stdout = out_f.read(VERIFY_CAPTURE_CAP_BYTES).decode("utf-8", errors="replace")
            stderr = err_f.read(VERIFY_CAPTURE_CAP_BYTES).decode("utf-8", errors="replace")
            parts = []
            if stderr.strip():
                parts.append("stderr:\n" + stderr.rstrip())
            if stdout.strip():
                parts.append("stdout:\n" + stdout.rstrip())
            outcome["output"] = "\n\n".join(parts)
    except Exception as exc:
        outcome["error"] = f"{type(exc).__name__}: {exc}"
    outcome["duration_ms"] = int((time.monotonic() - started) * 1000)
    return outcome


def record_verify_execution(task_def: dict, entry: dict, stage: str, skip: bool) -> list[str]:
    """门禁内置校验全绿后真实执行 tasks.yaml 的 verify_cmd，并把退出码/耗时/日志引用绑定进 verify_cmd_result。

    返回阻断错误列表：空列表表示通过（含未声明 verify_cmd、自引用门禁或显式跳过）。
    自引用门禁（verify_cmd 调用 verify_stage.py 自身）不重复执行，避免递归与状态读写竞争。
    """
    tid = task_def["id"]
    cmd = (task_def.get("verify_cmd") or "").strip()
    rev = int(entry.get("revision", 1))
    base = {"stage": stage, "revision": rev, "updated_at": now_str()}
    self_ref = bool(VERIFY_SELF_REF_RE.search(cmd))
    if not cmd:
        entry["verify_cmd_result"] = {**base, "exit_code": 0, "executed": False, "timed_out": False, "duration_ms": 0,
                                      "note": "未声明 verify_cmd，仅内置门禁校验通过"}
        return []
    if skip or self_ref or os.environ.get(VERIFY_ENV_GUARD) == "1":
        if skip:
            note = "已按 --skip-verify-cmd 跳过真实执行（仅内置门禁校验通过）"
        elif self_ref:
            note = "自引用验收命令（调用 verify_stage.py 自身），由本次门禁内置校验承担，不重复执行"
        else:
            note = "嵌套调用保护：当前已在 verify_cmd 执行内，不重复执行"
        print(f"[verify_cmd] 跳过真实执行: `{tid}` — {note}")
        entry["verify_cmd_result"] = {**base, "exit_code": 0, "executed": False, "timed_out": False, "duration_ms": 0, "note": note}
        return []

    timeout_s = min(max(1, int(task_def.get("verify_timeout", DEFAULT_VERIFY_TIMEOUT_SECONDS))), MAX_VERIFY_TIMEOUT_SECONDS)
    outcome = run_verify_command(cmd, timeout_s)
    exit_code = outcome["exit_code"]
    passed = (not outcome["timed_out"]) and (not outcome["error"]) and exit_code == 0
    if passed:
        entry["verify_cmd_result"] = {
            **base,
            "exit_code": 0,
            "executed": True,
            "timed_out": False,
            "duration_ms": outcome["duration_ms"],
            "summary": f"verify_cmd passed (exit 0, {outcome['duration_ms']}ms)",
        }
        print(f"[verify_cmd] 通过: `{tid}` (exit 0, {outcome['duration_ms']}ms, timeout {timeout_s}s)")
        return []

    # 失败/超时：完整输出落盘，阻断信息只带短预览
    raw_out = outcome["output"]
    header = (
        f"# verify_cmd log\n# task: {tid}\n# revision: v{rev}\n# cmd: {cmd}\n"
        f"# exit_code: {exit_code}\n# timed_out: {outcome['timed_out']}\n# duration_ms: {outcome['duration_ms']}\n"
    )
    if outcome["error"]:
        header += f"# error: {outcome['error']}\n"
    SNAPSHOT_DIR.mkdir(exist_ok=True)
    safe_id = re.sub(r"[^A-Za-z0-9._-]", "_", tid)
    log_path = SNAPSHOT_DIR / f"verify_{safe_id}.log"
    body = raw_out if raw_out.endswith("\n") or not raw_out else raw_out + "\n"
    log_path.write_text(header + "\n" + body, encoding="utf-8", newline="\n")
    log_ref = log_path.relative_to(ROOT).as_posix()
    preview = raw_out.strip()
    if len(preview) > VERIFY_PREVIEW_CHARS:
        preview = preview[:VERIFY_PREVIEW_CHARS].rstrip() + "…"
    summary = (
        f"verify_cmd timed out after {timeout_s}s"
        if outcome["timed_out"]
        else f"verify_cmd failed (exit {exit_code}, {outcome['duration_ms']}ms)"
    )
    entry["verify_cmd_result"] = {
        **base,
        "exit_code": exit_code if isinstance(exit_code, int) else -1,
        "executed": True,
        "timed_out": outcome["timed_out"],
        "duration_ms": outcome["duration_ms"],
        "summary": summary,
        "log_ref": log_ref,
    }
    msg = f"[verify_cmd 失败] 任务 `{tid}` 验收命令未通过（{summary}）；完整输出: `{log_ref}`"
    if outcome["error"]:
        msg += f"\n    执行错误: {outcome['error'][:300]}"
    if preview:
        msg += f"\n    输出预览:\n{preview}"
    return [msg]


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



DECISION_HEADING_RE = re.compile(r"^#{2,3}\s+(?:(?P<legacy>Ruling)-(?P<legacy_num>\d+)|(?P<code>(?:R|DE)-\d+))\s*(?:\[(?P<status>ACTIVE|SUPERSEDED|RETIRED)\])?\s*(?:[—-]\s*)?(?P<title>.*)$", re.IGNORECASE | re.MULTILINE)
CODE_RE = re.compile(r"\b(?:R|DE)-\d+\b", re.IGNORECASE)


def parse_decision_entries() -> list[dict]:
    ledger = ROOT / "decisions" / "dead_ends_and_rulings.md"
    if not ledger.is_file():
        return []
    text = ledger.read_text(encoding="utf-8-sig", errors="replace")
    matches = list(DECISION_HEADING_RE.finditer(text))
    entries: list[dict] = []
    for index, match in enumerate(matches):
        body_end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        body = text[match.end():body_end]
        entry_id = (f"R-{match.group('legacy_num')}" if match.group('legacy') else match.group('code')).upper()
        explicit = (match.group('status') or "").upper()
        title = " ".join((match.group('title') or "").split()).strip() or "(untitled)"
        supersedes: list[str] = []
        for marker in re.finditer(r"(?:supersedes|替代|supersede)\s*[:：]?\s*([^\n]+)", body, re.IGNORECASE):
            supersedes.extend(code.upper() for code in CODE_RE.findall(marker.group(1)))
        status = explicit
        if not status:
            status_match = re.search(r"(?:status|状态)\s*[:：]\s*(active|superseded|retired|生效|已替代|退役)", body, re.IGNORECASE)
            status = (status_match.group(1).upper() if status_match else "ACTIVE")
            status = {"生效": "ACTIVE", "已替代": "SUPERSEDED", "退役": "RETIRED"}.get(status, status)
        entries.append({"id": entry_id, "title": title, "status": status, "supersedes": supersedes})
    known = {entry["id"] for entry in entries}
    for legacy in re.finditer(r"^\s*\|\s*\*\*(DE-\d+)\*\*\s*\|\s*([^|]+)\|", text, re.IGNORECASE | re.MULTILINE):
        entry_id = legacy.group(1).upper()
        if entry_id not in known:
            entries.append({"id": entry_id, "title": " ".join(legacy.group(2).split()), "status": "ACTIVE", "supersedes": []})
    replaced = {code for entry in entries for code in entry["supersedes"]}
    for entry in entries:
        entry["active"] = entry["status"] not in {"SUPERSEDED", "RETIRED"} and entry["id"] not in replaced
    return entries


def build_active_index() -> str:
    ledger = ROOT / "decisions" / "dead_ends_and_rulings.md"
    digest = hashlib.sha256(ledger.read_bytes()).hexdigest() if ledger.is_file() else "missing"
    entries = [entry for entry in parse_decision_entries() if entry["active"]]
    lines = [
        "# Active decision index",
        "",
        "> GENERATED FILE. Do not edit manually.",
        "> Source: decisions/dead_ends_and_rulings.md",
        f"> Source SHA-256: {digest}",
        "",
    ]
    if not entries:
        lines.append("No active R-xx or DE-xx entries have been indexed yet.")
    else:
        lines.extend(["| ID | Title | Supersedes |", "|---|---|---|"])
        for entry in entries:
            supersedes = ", ".join(entry["supersedes"]) or "—"
            lines.append(f"| {entry['id']} | {entry['title']} | {supersedes} |")
    return "\n".join(lines) + "\n"


def refresh_active_index() -> None:
    ACTIVE_INDEX_PATH.parent.mkdir(parents=True, exist_ok=True)
    temp = ACTIVE_INDEX_PATH.with_suffix(".md.tmp")
    temp.write_text(build_active_index(), encoding="utf-8", newline="\n")
    temp.replace(ACTIVE_INDEX_PATH)


def cold_read_policy(spec: dict | None) -> dict[str, int]:
    policy = dict(DEFAULT_COLD_READ_POLICY)
    configured = (spec or {}).get("cold_read_policy", {})
    budget = configured.get("budget_warning", {}) if isinstance(configured, dict) else {}
    for key in policy:
        value = budget.get(key)
        if isinstance(value, (int, float)) and int(value) > 0:
            policy[key] = int(value)
    return policy


def decision_index_warnings() -> list[str]:
    ledger = ROOT / "decisions" / "dead_ends_and_rulings.md"
    if not ledger.is_file():
        return []
    text = ledger.read_text(encoding="utf-8-sig", errors="replace")
    entries = parse_decision_entries()
    known = {entry["id"] for entry in entries}
    warnings: list[str] = []
    replaced = {code for entry in entries for code in entry["supersedes"]}
    for entry in entries:
        for code in entry["supersedes"]:
            if code not in known:
                warnings.append(f"[活跃索引] {entry['id']} 的 supersedes 指向不存在的 {code}")
        if entry["status"] == "ACTIVE" and entry["id"] in replaced:
            warnings.append(f"[活跃索引] {entry['id']} 标记为 ACTIVE，但已被其他条目 supersedes")
    heading_like = re.compile(r"^#{2,6}\s+(?:(?:Ruling)-\d+|(?:R|DE)-\d+)", re.IGNORECASE | re.MULTILINE)
    recognized = list(DECISION_HEADING_RE.finditer(text))
    if len(heading_like.findall(text)) > len(recognized):
        warnings.append("[活跃索引] 存在无法解析的裁决标题，已跳过索引；请改为 R-xx/DE-xx 或 Ruling-xxx 格式")
    table_ids = {match.group(1).upper() for match in re.finditer(r"^\s*\|\s*\*\*(DE-\d+)\*\*\s*\|", text, re.IGNORECASE | re.MULTILINE)}
    missing_table = sorted(table_ids - known)
    if missing_table:
        warnings.append("[活跃索引] 表格死胡同未被索引: " + ", ".join(missing_table))
    return warnings


def cold_read_warnings(spec: dict | None = None) -> list[str]:
    warnings: list[str] = []
    policy = cold_read_policy(spec)
    if not HANDOFF_PATH.is_file():
        warnings.append("[冷读预算] 缺少 HANDOFF.md")
        return warnings
    handoff = HANDOFF_PATH.read_bytes()
    lines = HANDOFF_PATH.read_text(encoding="utf-8-sig", errors="replace").splitlines()
    if len(handoff) > policy["handoff_max_bytes"]:
        warnings.append(f"[冷读预算] HANDOFF.md 为 {len(handoff)} bytes，超过 {policy['handoff_max_bytes']} bytes 警戒值")
    if len(lines) > policy["handoff_max_lines"]:
        warnings.append(f"[冷读预算] HANDOFF.md 为 {len(lines)} 行，超过 {policy['handoff_max_lines']} 行警戒值")
    l0_paths = [ROOT / "decisions" / "CONTEXT.md", HANDOFF_PATH, ROOT / "decisions" / "active_spec.json", ACTIVE_INDEX_PATH]
    total = sum(path.stat().st_size for path in l0_paths if path.is_file())
    if total > policy["l0_total_max_bytes"]:
        warnings.append(f"[冷读预算] L0 文件合计 {total} bytes，超过 {policy['l0_total_max_bytes']} bytes 警戒值")
    warnings.extend(decision_index_warnings())
    return warnings


def print_compact_status(spec: dict) -> None:
    state = load_task_state(STATE_PATH, required=False)
    tasks = state.get("tasks", {}) if isinstance(state, dict) else {}
    active = []
    for task_id, item in tasks.items():
        status = item.get("status", "pending")
        if status not in {"accepted", "done"}:
            active.append(f"{task_id}: status={status}, revision={item.get('revision', 0)}, attempts={item.get('attempts', 0)}/{item.get('max_attempts', DEFAULT_MAX_ATTEMPTS)}")
    ready_tasks = []
    try:
        _, _, ready_tasks, _ = check_tasks_state(spec, state)
    except Exception:
        ready_tasks = []
    print("OFFLINE_ICM_STATUS")
    print(f"project={spec.get('project_name', '<unnamed>')}")
    print(f"active_index={'present' if ACTIVE_INDEX_PATH.is_file() else 'missing'}")
    print("tasks=" + ("; ".join(active[:12]) if active else "none"))
    if ready_tasks:
        first = ready_tasks[0]
        print(f"next_ready={first.get('id', '')} — {first.get('title', '')}")
        if first.get("verify_cmd"):
            print(f"next_ready_verify={first['verify_cmd']}")
        if len(ready_tasks) > 1:
            print("next_ready_more=" + ", ".join(item.get("id", "") for item in ready_tasks[1:8] if item.get("id")))
    else:
        print("next_ready=none")
    for warning in cold_read_warnings(spec):
        print("WARNING " + warning)


def ensure_task_entry(state: dict, task_id: str, max_attempts: int = DEFAULT_MAX_ATTEMPTS) -> dict:
    if "schema_version" not in state:
        state["schema_version"] = 2
    tasks = state.setdefault("tasks", {})
    if task_id not in tasks:
        tasks[task_id] = {
            "revision": 1,
            "accepted_revision": 0,
            "accepted_digest": "",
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
                "verify_timeout": DEFAULT_VERIFY_TIMEOUT_SECONDS,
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
            m_vt = re.match(r"^\s+verify_timeout:\s*(\d+)\s*$", line)
            if m_vt:
                cur["verify_timeout"] = int(m_vt.group(1))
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

    fold = (lambda value: value.lower()) if os.name == "nt" else (lambda value: value)

    def in_allowlist(path_posix: str) -> bool:
        target = fold(path_posix)
        for rule in (*HARNESS_META_ALLOWLIST, *norm_scopes):
            r = fold(rule.rstrip("/"))
            if target == r or target.startswith(r + "/"):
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


def _is_artifact_fallback_excluded(rel_posix: str) -> bool:
    fold = (lambda value: value.lower()) if os.name == "nt" else (lambda value: value)
    target = fold(rel_posix.rstrip("/"))
    for rule in ARTIFACT_FALLBACK_EXCLUDE:
        r = fold(rule.rstrip("/"))
        if target == r or target.startswith(r + "/"):
            return True
    return False


def resolve_task_artifacts(task: dict, spec: dict) -> list[str]:
    if task.get("artifacts"):
        return list(task["artifacts"])
    if task.get("require_review"):
        return [str(v).strip() for v in (spec.get("targets") or {}).values() if v and str(v).strip()]
    # 未声明 artifacts 的普通任务：退化为 write_scopes 中的产出路径（剔除账本/状态路径），
    # 否则 artifact_hash 恒为空，产物被改也不会触发 revision + 1 / reopen。
    fallback: list[str] = []
    for scope in task.get("write_scopes") or []:
        try:
            norm = validate_rel_path(str(scope), f"write_scopes({task.get('id', '?')})").rstrip("/")
        except ValueError:
            continue
        if not norm or norm == "." or _is_artifact_fallback_excluded(norm):
            continue
        fallback.append(norm)
    return fallback


def find_dependency_cycles(tasks: list[dict]) -> list[list[str]]:
    """在 tasks.yaml 的 depends_on 依赖图中查找环（三色 DFS，按 tasks.yaml 顺序确定性遍历）"""
    graph = {t["id"]: [d for d in t["depends_on"] if isinstance(d, str)] for t in tasks}
    white, gray, black = 0, 1, 2
    color = {tid: white for tid in graph}
    stack: list[str] = []
    cycles: list[list[str]] = []
    seen: set[tuple[str, ...]] = set()

    def visit(node: str) -> None:
        color[node] = gray
        stack.append(node)
        for nxt in graph.get(node, []):
            if nxt not in graph:
                continue
            if color[nxt] == gray:
                ring = stack[stack.index(nxt):] + [nxt]
                body = ring[:-1]
                start = body.index(min(body))
                canonical = tuple(body[start:] + body[:start]) + (body[start],)
                if canonical not in seen:
                    seen.add(canonical)
                    cycles.append(list(canonical))
            elif color[nxt] == white:
                visit(nxt)
        stack.pop()
        color[node] = black

    for tid in graph:
        if color[tid] == white:
            visit(tid)
    return cycles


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
        for p in t.get("write_scopes", []):
            try:
                validate_rel_path(p, f"write_scopes({tid})")
            except ValueError as exc:
                errors.append(str(exc))
        for p in t.get("artifacts", []):
            try:
                validate_rel_path(p, f"artifacts({tid})")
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
            cur_digest = compute_evidence_digest(t, entry)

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
                    elif rev_v.get("evidence_digest") and rev_v.get("evidence_digest") != cur_digest:
                        errors.append(
                            f"[证据摘要失效] 任务 `{tid}` 独立审查通过后，任务契约要点/作者产出/产物发生了变更（证据摘要不一致），请重新独立审查。"
                        )
                if entry.get("accepted_digest") and entry.get("accepted_digest") != cur_digest:
                    errors.append(
                        f"[证据摘要失效] 任务 `{tid}` 锁存后证据内容已变化（accepted_digest 不一致），请重跑门禁并重新 --accept。"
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

    for ring in find_dependency_cycles(tasks):
        errors.append(
            f"[状态机错误] 任务依赖图存在环: {' -> '.join(ring)}（环内任务永远无法变为 ready，请修订 tasks.yaml 的 depends_on）"
        )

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

    # 校验固定前缀 + 防截断/空证据 + 防矛盾标记（只认字面首行；引用/代码块/标题/列表装饰的行均不算裁决）
    is_approved = first_line.startswith(APPROVED_PREFIX)
    is_changes = bool(CHANGES_REQ_RE.match(first_line))
    unclosed_fence = raw_text.count("```") % 2 == 1
    body_after_prefix = first_line[len(APPROVED_PREFIX):].strip() if is_approved else (
        re.sub(CHANGES_REQ_RE, "", first_line, count=1).strip() if is_changes else ""
    )
    has_alnum = bool(re.search(r"[0-9A-Za-z\u4e00-\u9fff]", body_after_prefix))
    has_evidence = (len(body_after_prefix) >= 6 or len(non_empty_lines) >= 2) and has_alnum
    contradictory = False
    if is_approved and any(re.match(r"^\s*CHANGES_REQUESTED\b", ln, re.IGNORECASE) for ln in non_empty_lines):
        contradictory = True
    if is_changes and any(re.match(r"^\s*APPROVED\s*:", ln, re.IGNORECASE) for ln in non_empty_lines):
        contradictory = True

    if not (is_approved or is_changes) or unclosed_fence or not has_evidence or contradictory:
        reason = "OUTPUT_TRUNCATED" if unclosed_fence else "INVALID_VERDICT_PREFIX"
        if contradictory:
            detail = (
                f"审查报告同时出现互相矛盾的裁决标记（APPROVED 与 CHANGES_REQUESTED 并存），按非法裁决停机；"
                f"实际首行: `{first_line[:80]}`"
            )
        elif not (is_approved or is_changes):
            detail = (
                f"审查结论首行必须为 `{APPROVED_PREFIX}` 或 `CHANGES_REQUESTED (P0|P1):` 且含非空未截断证据；"
                f"实际首行: `{first_line[:80]}`"
            )
        elif unclosed_fence:
            detail = f"审查报告存在未闭合代码块（疑似输出截断）；实际首行: `{first_line[:80]}`"
        else:
            detail = (
                f"审查结论缺少可核验证据（首行冒号后须含字母/数字等实质内容，或补充证据正文）；"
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
        "evidence_digest": compute_evidence_digest(tdef, entry),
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
    parser = argparse.ArgumentParser(description="通用离线 ICM 确定性阶段门禁与状态机 v2.1")
    parser.add_argument("--stage", default="all", choices=["code", "report", "state", "all"], help="校验阶段")
    parser.add_argument("--spec", default=str(SPEC_PATH), help="active_spec.json 路径")
    parser.add_argument("--target", help="可选：指定要校验的单个文档（相对工作区根或绝对路径）")
    parser.add_argument("--task", help="可选：绑定当前校验到 tasks.yaml 中的任务 ID（启用 revision 乐观锁、write_scopes 与轮次熔断）")
    parser.add_argument("--strict-graph", action="store_true", help="将 Graphify 图谱漂移升格为阻断级错误")
    parser.add_argument("--skip-verify-cmd", action="store_true", help="仅调试用：跳过真实执行 tasks.yaml 的 verify_cmd（默认在 --task 门禁通过后真实执行）")
    parser.add_argument("--accept", action="store_true", help="硬校验全绿且满足审查要求后锁存快照与 accepted_revision")
    parser.add_argument("--commit", help="配合 --accept 使用：锁存快照后执行纯本地 git commit")
    parser.add_argument("--status", action="store_true", help="输出精简项目状态、活跃索引状态和冷读预算 Warning")
    parser.add_argument("--refresh-active-index", action="store_true", help="从账本重新生成 active_index.md")
    parser.add_argument("--check-handoff", action="store_true", help="只检查冷读预算，不改变任务状态或 attempts")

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
    if args.refresh_active_index:
        refresh_active_index()
        print(f"OK: 已生成 {ACTIVE_INDEX_PATH.relative_to(ROOT).as_posix()}")
        return
    if args.check_handoff:
        warnings = cold_read_warnings(spec)
        if warnings:
            for warning in warnings:
                print("WARNING " + warning)
        else:
            print("OK: 冷读预算未超警戒值。")
        return
    if args.status:
        refresh_active_index()
        print_compact_status(spec)
        return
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
    refresh_active_index()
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

    if args.stage == "report":
        all_warnings.extend(cold_read_warnings(spec))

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

    # 内置门禁全绿后，真实执行当前任务的 verify_cmd（自引用门禁 / 嵌套调用自动跳过）
    if task_entry is not None and task_def is not None:
        verify_errors = record_verify_execution(task_def, task_entry, args.stage, args.skip_verify_cmd)
        if verify_errors:
            all_errors.extend(verify_errors)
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
            print(f"\nFAIL [{args.stage}] verify_cmd 真实执行未通过：")
            for i, e in enumerate(all_errors, 1):
                print(f"  {i}. {e}")
            write_blockers(args.stage, all_errors, all_warnings)
            print(f"\n已落盘至: {BLOCKERS_PATH.relative_to(ROOT).as_posix()}（请直接喂给执行 Agent 修复后重跑）")
            sys.exit(1)
        state_dirty = True

    # 机审全部通过
    if task_entry is not None and task_def is not None:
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
            if rv.get("evidence_digest") and rv.get("evidence_digest") != compute_evidence_digest(task_def, task_entry):
                if state_dirty:
                    save_task_state(STATE_PATH, state)
                msg = (
                    f"[拒绝锁存] 任务 `{args.task}` 的独立裁决所覆盖的证据摘要与当前不符"
                    f"（审查通过后任务契约要点/作者产出/产物已变更），请重新独立审查。"
                )
                print(f"\nFAIL: {msg}")
                write_blockers(args.stage, [msg], all_warnings)
                sys.exit(1)
        task_entry["accepted_revision"] = int(task_entry["revision"])
        task_entry["accepted_digest"] = compute_evidence_digest(task_def, task_entry)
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
