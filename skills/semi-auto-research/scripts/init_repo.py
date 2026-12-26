"""Initialize a compliant CS/SE semi-auto-research repository (never overwrites existing content)."""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import (  # noqa: E402
    ARTIFACTS_ENV,
    DEFAULT_MAX_TRACKED_MB,
    SCHEMA_VERSION,
    format_artifacts_root_for_state,
    has_cjk,
    now_utc_iso,
    read_text,
    resolve_artifacts_root,
    run_cli,
    save_json,
    templates_dir,
    update_frontmatter,
    write_text_atomic,
)

_README = """# {name}

Domain: `{domain}`. Managed with the `semi-auto-research` human-in-the-loop workflow.

- `research_state.json`: stage, versions, lineage, approval locks, storage.
- `docs/ideation/vN/`, `docs/plans/vN/`: versioned idea and plan contracts.
- `src/`: English-only research code. `third_party/`: external baselines.
- `experiments/plan_vN/`: run ledger (`results.json`), `analysis.md`, `circuit_breaker.md`, `figures/`.
- `paper/vN/`: LaTeX project + `traceability.json`.
- `artifacts/`: git-ignored datasets and per-run outputs (`plan_vN/<run_id>/`).
"""


def _merge_gitignore(path: Path) -> None:
    template_lines = read_text(templates_dir() / "gitignore.research").splitlines()
    if not path.exists():
        write_text_atomic(path, "\n".join(template_lines) + "\n")
        return
    current = read_text(path)
    existing = {line.strip() for line in current.splitlines()}
    missing = [line for line in template_lines if line.strip() and not line.startswith("#") and line.strip() not in existing]
    if missing:
        write_text_atomic(path, current.rstrip("\n") + "\n\n# Added by semi-auto-research\n" + "\n".join(missing) + "\n")


def _git_init(repo_root: Path) -> dict[str, bool]:
    def git(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["git", *args], cwd=str(repo_root), capture_output=True, text=True, check=False)

    result = {"git_initialized": False, "initial_commit": False}
    if not (repo_root / ".git").exists():
        if git("init").returncode != 0:
            raise RuntimeError("git init failed")
        result["git_initialized"] = True
    # Commit only when the user already has an identity configured; never invent one.
    if git("config", "user.email").stdout.strip() and git("rev-parse", "HEAD").returncode != 0:
        git("add", "-A")
        result["initial_commit"] = git("commit", "-m", "Initialize semi-auto-research repository").returncode == 0
    return result


def init_repository(args: argparse.Namespace) -> dict:
    repo_root = Path(args.root).expanduser().resolve()
    if has_cjk(args.project_name):
        raise ValueError("Project name must use ASCII/English characters.")
    state_path = repo_root / "research_state.json"
    if state_path.exists():
        raise FileExistsError(f"Already initialized: {state_path} (use status.py to resume)")

    for rel in ("docs/ideation/v1", "docs/plans", "src", "third_party", "experiments", "paper"):
        (repo_root / rel).mkdir(parents=True, exist_ok=True)

    now = now_utc_iso()
    artifacts_setting = format_artifacts_root_for_state(repo_root, args.artifacts_root)
    state = {
        "schema_version": SCHEMA_VERSION,
        "project_name": args.project_name,
        "domain": args.domain,
        "created_at": now,
        "updated_at": now,
        "active_stage": "01_ideation",
        "languages": {"code": "en", "docs": args.doc_lang, "paper": args.paper_lang},
        "storage": {"artifacts_root": artifacts_setting, "max_tracked_file_mb": float(args.max_tracked_mb)},
        "hygiene": {"extra_allowed_root_entries": [], "cjk_allowed_globs": []},
        "active_versions": {"ideation": "v1", "plan": None, "paper": None},
        "version_history": {
            "ideation": [{"version": "v1", "status": "draft", "parent_version": None,
                          "supersedes_reason": None, "created_at": now}],
            "plan": [],
            "paper": [],
        },
        "datasets": [],
        "circuit_breakers": [],
    }
    artifacts_root = resolve_artifacts_root(repo_root, state)
    (artifacts_root / "datasets").mkdir(parents=True, exist_ok=True)

    _merge_gitignore(repo_root / ".gitignore")
    readme = repo_root / "README.md"
    if not readme.exists():
        write_text_atomic(readme, _README.format(name=args.project_name, domain=args.domain))
    idea = repo_root / "docs" / "ideation" / "v1" / "idea.md"
    if not idea.exists():
        shutil.copyfile(templates_dir() / "idea.md", idea)
        update_frontmatter(idea, {"version": "v1", "status": "draft", "domain": args.domain, "created_at": now})
    bib = idea.parent / "literature.bib"
    if not bib.exists():
        write_text_atomic(bib, "% Verified bibliography. Each entry needs an adjacent '% verified_via: <source>' line\n"
                               "% and a doi/eprint/url field (except verified_via: user_provided).\n")
    save_json(state_path, state)

    result = {
        "ok": True,
        "repo_root": repo_root.as_posix(),
        "artifacts_root": artifacts_root.as_posix(),
        "active_stage": state["active_stage"],
        "git_initialized": False,
        "initial_commit": False,
        "warnings": [],
    }
    if Path(artifacts_setting).is_absolute():
        result["warnings"].append(
            f"artifacts_root is an absolute path; collaborators on other machines should set {ARTIFACTS_ENV}."
        )
    if args.init_git:
        result.update(_git_init(repo_root))
        if not result["initial_commit"]:
            result["warnings"].append("No initial commit (git identity missing or HEAD exists); commit before full runs.")
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Initialize a compliant semi-auto-research repository.")
    parser.add_argument("--root", required=True, help="Target repository directory.")
    parser.add_argument("--project-name", required=True, help="ASCII/English project name.")
    parser.add_argument("--domain", default="cs-se")
    parser.add_argument("--doc-lang", default="en", help="Language of narrative docs.")
    parser.add_argument("--paper-lang", default="en", help="Language of the LaTeX paper.")
    parser.add_argument("--artifacts-root", default="artifacts",
                        help=f"Heavy-artifact root (repo-relative or absolute; overridable via {ARTIFACTS_ENV}).")
    parser.add_argument("--max-tracked-mb", type=float, default=DEFAULT_MAX_TRACKED_MB)
    parser.add_argument("--init-git", action="store_true", help="git init (+ initial commit if identity is set).")
    args = parser.parse_args(argv)
    return run_cli(lambda: init_repository(args))


if __name__ == "__main__":
    raise SystemExit(main())
