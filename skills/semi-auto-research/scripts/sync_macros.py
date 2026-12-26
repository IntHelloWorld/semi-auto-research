"""Regenerate paper/vZ/results_macros.tex from traceability.json claims that declare a `macro`."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import load_json, load_state, run_cli, write_text_atomic  # noqa: E402
from validate_contract import MACROS_FILE, render_macros  # noqa: E402


def sync(repo_root: Path, version: str | None) -> dict:
    ver = version or load_state(repo_root).get("active_versions", {}).get("paper")
    paper = repo_root / "paper" / str(ver)
    if not ver or not (paper / "traceability.json").is_file():
        raise FileNotFoundError(f"No traceability.json for paper version '{ver}'")
    text, count = render_macros(repo_root, load_json(paper / "traceability.json"))
    write_text_atomic(paper / MACROS_FILE, text)
    return {"ok": True, "path": (paper / MACROS_FILE).relative_to(repo_root).as_posix(), "macro_count": count}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Write LaTeX result macros from traceability.json.")
    parser.add_argument("--root", required=True)
    parser.add_argument("--version", help="Paper version (defaults to the active one).")
    args = parser.parse_args(argv)
    return run_cli(lambda: sync(Path(args.root).expanduser().resolve(), args.version))


if __name__ == "__main__":
    raise SystemExit(main())
