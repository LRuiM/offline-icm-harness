#!/usr/bin/env python3
"""
一键初始化 Offline ICM Harness 护栏骨架（100% Python 标准库，纯本地离线）

用法:
  python -I init_harness.py --root <项目根目录> --project "<项目名称>" [--git-init] [--force]
"""
import argparse
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

SKILL_DIR = Path(__file__).resolve().parent.parent
TMPL_DIR = SKILL_DIR / "templates"
GATE_SRC = SKILL_DIR / "scripts" / "verify_stage.py"


def render_template(src: Path, dst: Path, mapping: dict[str, str], force: bool) -> str:
    if dst.exists() and not force:
        return f"SKIP (已存在): {dst}"
    dst.parent.mkdir(parents=True, exist_ok=True)
    text = src.read_text(encoding="utf-8")
    for k, v in mapping.items():
        text = text.replace(k, v)
    dst.write_text(text, encoding="utf-8", newline="\n")
    return f"CREATE: {dst}"


def copy_file(src: Path, dst: Path, force: bool) -> str:
    if dst.exists() and not force:
        return f"SKIP (已存在): {dst}"
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)
    return f"CREATE: {dst}"


def init_local_git(root: Path, project_name: str) -> None:
    if (root / ".git").exists():
        print("SKIP (.git 已存在，保持原仓库)")
        return
    try:
        subprocess.run(["git", "init"], cwd=str(root), check=True)
        subprocess.run(["git", "add", "-A"], cwd=str(root), check=True)
        subprocess.run(
            ["git", "commit", "-m", f"chore: bootstrap offline-icm-harness for {project_name} (local-only)"],
            cwd=str(root),
            check=True,
        )
        print("OK: 已初始化纯本地 Git 仓库并完成基线提交（无 remote）。")
    except FileNotFoundError:
        print("WARN: 未找到 git 命令，已跳过 --git-init。")
    except subprocess.CalledProcessError as exc:
        print(f"WARN: git 初始化/提交未完成（可能未配置 user.name / user.email）: {exc}")


def main() -> None:
    parser = argparse.ArgumentParser(description="初始化 Offline ICM Harness 护栏骨架")
    parser.add_argument("--root", required=True, help="目标项目根目录")
    parser.add_argument("--project", default="MyProject", help="项目名称")
    parser.add_argument("--git-init", action="store_true", help="初始化纯本地 Git 仓库（不配 remote）")
    parser.add_argument("--force", action="store_true", help="覆盖已存在的护栏文件")
    args = parser.parse_args()

    root = Path(args.root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    today = datetime.now().strftime("%Y-%m-%d")
    mapping = {
        "{{PROJECT_NAME}}": args.project,
        "{{DATE}}": today,
    }

    actions = [
        render_template(TMPL_DIR / "AGENTS.md", root / "AGENTS.md", mapping, args.force),
        render_template(TMPL_DIR / "decisions-CONTEXT.md", root / "decisions" / "CONTEXT.md", mapping, args.force),
        render_template(TMPL_DIR / "active_spec.json", root / "decisions" / "active_spec.json", mapping, args.force),
        render_template(TMPL_DIR / "dead_ends_and_rulings.md", root / "decisions" / "dead_ends_and_rulings.md", mapping, args.force),
        render_template(TMPL_DIR / "task_state.json", root / "decisions" / "task_state.json", mapping, args.force),
        render_template(TMPL_DIR / "active_index.md", root / "decisions" / "active_index.md", mapping, args.force),
        render_template(TMPL_DIR / "HANDOFF.md", root / "HANDOFF.md", mapping, args.force),
        render_template(TMPL_DIR / "tasks.yaml", root / "tasks.yaml", mapping, args.force),
        render_template(TMPL_DIR / "gitignore.tmpl", root / ".gitignore", mapping, args.force),
        copy_file(TMPL_DIR / "gitattributes.tmpl", root / ".gitattributes", False),
        copy_file(GATE_SRC, root / "_tools" / "verify_stage.py", args.force),
    ]

    for line in actions:
        print(line)

    if args.git_init:
        init_local_git(root, args.project)

    print("\n下一步：")
    print(f"  1. 编辑 {root / 'decisions' / 'active_spec.json'} 填入主口径锚点、旧口径黑名单与目标产物路径")
    print(f"  2. 仅在项目任务触发时读取 L0：decisions/CONTEXT.md、HANDOFF.md、active_spec.json、active_index.md")
    print(f"  3. 运行: python -I \"{root / '_tools' / 'verify_stage.py'}\" --stage all")


if __name__ == "__main__":
    main()
