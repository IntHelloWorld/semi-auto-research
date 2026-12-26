"""Audit repository hygiene: layout allowlists, size caps, state sync, approval locks, English-only code."""

from __future__ import annotations

import argparse
import os
import sys
from fnmatch import fnmatch
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import (  # noqa: E402
    CODE_EXTENSIONS,
    DEFAULT_ALLOWED_ROOT_DIRS,
    DEFAULT_ALLOWED_ROOT_FILES,
    DEFAULT_MAX_TRACKED_MB,
    PLAN_DIR_RE,
    VERSION_RE,
    WALK_IGNORED_DIRS,
    git_listed_files,
    has_cjk,
    is_under,
    load_state,
    resolve_artifacts_root,
    run_cli,
    verify_locks,
)

_EXPERIMENT_FILES = frozenset({"results.json", "analysis.md", "circuit_breaker.md"})
_DOCS_DIRS = frozenset({"ideation", "plans"})


def _candidate_files(repo_root: Path, skip_prefixes: tuple[str, ...]) -> tuple[list[str], str]:
    """Files Git would track (honors .gitignore); falls back to a filtered walk outside Git."""
    listed = git_listed_files(repo_root)
    mode = "git"
    if listed is None:
        mode, listed = "walk", []
        for dirpath, dirnames, filenames in os.walk(repo_root):
            rel_dir = Path(dirpath).relative_to(repo_root)
            dirnames[:] = [d for d in dirnames if d not in WALK_IGNORED_DIRS
                           and not f"{(rel_dir / d).as_posix()}/".startswith(skip_prefixes)]
            listed += [(rel_dir / f).as_posix() for f in filenames]
    return [p for p in listed if not p.startswith(skip_prefixes)], mode


def audit_repository(repo_root: Path) -> dict[str, Any]:
    state = load_state(repo_root)
    violations: list[dict[str, str]] = []
    warnings: list[dict[str, str]] = []

    def flag(rule: str, path: str, message: str, sink: list[dict[str, str]] = violations) -> None:
        sink.append({"rule": rule, "path": path, "message": message})

    hygiene = state.get("hygiene", {})
    extra = set(hygiene.get("extra_allowed_root_entries") or [])
    cjk_globs = list(hygiene.get("cjk_allowed_globs") or [])
    allowed_dirs, allowed_files = DEFAULT_ALLOWED_ROOT_DIRS | extra, DEFAULT_ALLOWED_ROOT_FILES | extra
    max_bytes = float(state.get("storage", {}).get("max_tracked_file_mb", DEFAULT_MAX_TRACKED_MB)) * 1024 * 1024

    artifacts_root = resolve_artifacts_root(repo_root, state)
    skip = ["third_party/"]
    if is_under(artifacts_root, repo_root) and artifacts_root != repo_root.resolve():
        art_rel = artifacts_root.relative_to(repo_root.resolve()).as_posix()
        allowed_dirs = allowed_dirs | {art_rel.split("/")[0]}
        skip.append(art_rel + "/")
        ignore = (repo_root / ".gitignore").read_text(encoding="utf-8").split() if (repo_root / ".gitignore").is_file() else []
        top = art_rel.split("/")[0]
        if not {top, f"{top}/", f"/{top}", f"/{top}/"} & set(ignore):
            flag("gitignore_artifacts", ".gitignore", f".gitignore must ignore '{top}/'")

    for entry in sorted(repo_root.iterdir()):
        if entry.name not in (allowed_dirs if entry.is_dir() else allowed_files):
            flag("root_allowlist", entry.name, f"Unexpected root {'directory' if entry.is_dir() else 'file'}")

    files, mode = _candidate_files(repo_root, tuple(skip))
    for rel in files:
        path = repo_root / rel
        if not path.is_file():
            continue
        cjk_ok = any(fnmatch(rel, g) for g in cjk_globs)
        if has_cjk(rel) and not cjk_ok:
            flag("english_only_name", rel, "CJK characters in path")
        if path.stat().st_size > max_bytes:
            flag("max_tracked_size", rel, f"{path.stat().st_size / 1048576:.2f} MB exceeds the "
                                          f"{max_bytes / 1048576:.0f} MB cap (move it to artifacts/)")
        if rel.startswith("src/") and path.suffix.lower() in CODE_EXTENSIONS and not cjk_ok:
            try:
                if has_cjk(path.read_text(encoding="utf-8")):
                    flag("english_only_code", rel, "CJK characters in src/ (codebase must be English)")
            except UnicodeDecodeError:
                flag("encoding", rel, "Not UTF-8", warnings)

    docs = repo_root / "docs"
    for child in sorted(docs.iterdir()) if docs.is_dir() else []:
        if not (child.is_dir() and child.name in _DOCS_DIRS):
            flag("docs_layout", f"docs/{child.name}", "Only docs/ideation/ and docs/plans/ are allowed")

    history = state.get("version_history", {})
    known = {key: {e["version"] for e in history.get(key, []) if e.get("version")} for key in ("ideation", "plan", "paper")}
    exp_root = repo_root / "experiments"
    for child in sorted(exp_root.iterdir()) if exp_root.is_dir() else []:
        m = PLAN_DIR_RE.match(child.name)
        rel = f"experiments/{child.name}"
        if not (child.is_dir() and m):
            flag("experiments_layout", rel, "Only plan_v<N>/ directories belong in experiments/")
            continue
        if f"v{m.group(1)}" not in known["plan"]:
            flag("state_sync", rel, f"Plan v{m.group(1)} is not in research_state.json")
        for inner in sorted(child.iterdir()):
            if inner.is_dir() and inner.name != "figures":
                flag("experiments_no_run_dirs", f"{rel}/{inner.name}", "Per-run outputs belong in artifacts/plan_vN/<run_id>/")
            elif inner.is_file() and inner.name not in _EXPERIMENT_FILES:
                flag("experiments_layout", f"{rel}/{inner.name}", "Unexpected file")

    for key, base in (("ideation", docs / "ideation"), ("plan", docs / "plans"), ("paper", repo_root / "paper")):
        on_disk = set()
        for child in sorted(base.iterdir()) if base.is_dir() else []:
            if child.is_dir() and VERSION_RE.match(child.name):
                on_disk.add(child.name)
            else:
                flag("version_dir_naming", child.relative_to(repo_root).as_posix(), "Expected v<N>/ directories only")
        base_rel = base.relative_to(repo_root).as_posix()
        for v in sorted(on_disk - known[key]):
            flag("state_sync", f"{base_rel}/{v}", "Version exists on disk but not in research_state.json")
        for v in sorted(known[key] - on_disk):
            flag("state_sync", f"{base_rel}/{v}", "Version in research_state.json is missing on disk")

    for problem in verify_locks(repo_root, state):
        flag("lock_drift", "research_state.json", problem)

    for ds in state.get("datasets") or []:
        if isinstance(ds, dict) and ds.get("path"):
            p = Path(str(ds["path"])).expanduser()
            if not (p if p.is_absolute() else artifacts_root / p).exists():
                flag("dataset_missing", str(ds["path"]), f"Dataset '{ds.get('name', '?')}' not found", warnings)

    return {"ok": not violations, "mode": mode, "violation_count": len(violations),
            "violations": violations, "warnings": warnings}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Audit semi-auto-research repository hygiene.")
    parser.add_argument("--root", required=True)
    parser.add_argument("--strict", action="store_true", help="Treat warnings as failures.")
    args = parser.parse_args(argv)

    def handler() -> dict[str, Any]:
        result = audit_repository(Path(args.root).expanduser().resolve())
        if args.strict and result["warnings"]:
            result["ok"] = False
        return result

    return run_cli(handler)


if __name__ == "__main__":
    raise SystemExit(main())
