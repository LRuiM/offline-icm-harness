from pathlib import Path
import hashlib
import shutil

SOURCE = Path(r"C:\Users\Administrator\.gemini\config\skills\offline-icm-harness")
MIRRORS = [
    Path(r"C:\Users\Administrator\.codex\skills\offline-icm-harness"),
    Path(r"C:\Users\Administrator\.codebuddy\skills\offline-icm-harness"),
]
EXCLUDED_DIRS = {".git", ".magpie-library", "__pycache__", "runs", "logs"}

def files(root: Path):
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        if any(part in EXCLUDED_DIRS for part in path.relative_to(root).parts):
            continue
        yield path

def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()

source_files = {path.relative_to(SOURCE): path for path in files(SOURCE)}
for mirror in MIRRORS:
    for rel, source_path in source_files.items():
        target = mirror / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source_path, target)
    print(f"SYNCED {mirror}")
    mismatches = []
    for rel, source_path in source_files.items():
        target = mirror / rel
        if not target.exists() or digest(source_path) != digest(target):
            mismatches.append(rel.as_posix())
    if mismatches:
        raise SystemExit(f"MIRROR_MISMATCH {mirror}: {mismatches}")
    print(f"VERIFIED {mirror} files={len(source_files)}")
print("MIRROR_SYNC_OK")