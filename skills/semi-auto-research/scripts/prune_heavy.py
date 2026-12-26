"""Delete artifacts/plan_vN/ only for superseded plans (dry-run by default); ledgers stay intact."""

from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import (  # noqa: E402
    VERSION_RE,
    exp_dir,
    load_json,
    load_state,
    now_utc_iso,
    resolve_artifacts_root,
    run_cli,
    save_json,
    state_lock,
)


def prune(repo_root: Path, plan_version: str | None, execute: bool) -> dict[str, Any]:
    with state_lock(repo_root):
        state = load_state(repo_root)
        superseded = {e["version"] for e in state.get("version_history", {}).get("plan", [])
                      if e.get("status") == "superseded"}
        if plan_version:
            if not VERSION_RE.match(plan_version) or plan_version not in superseded:
                raise RuntimeError(f"Refusing to prune plan '{plan_version}': only superseded plans can be pruned")
            targets = [plan_version]
        else:
            targets = sorted(superseded)
        root = resolve_artifacts_root(repo_root, state)
        pruned, skipped, total = [], [], 0
        for pv in targets:
            target = (root / f"plan_{pv}").resolve()
            if target.parent != root:
                raise RuntimeError(f"Safety check failed for {target}")
            if not target.is_dir():
                skipped.append(pv)
                continue
            size = sum(p.stat().st_size for p in target.rglob("*") if p.is_file())
            total += size
            if execute:
                shutil.rmtree(target)
                results = exp_dir(repo_root, pv) / "results.json"
                if results.is_file():
                    data = load_json(results)
                    data["artifacts_pruned_at"] = now_utc_iso()
                    save_json(results, data)
            pruned.append({"plan_version": pv, "path": target.as_posix(), "bytes": size, "deleted": execute})
    return {"ok": True, "mode": "execute" if execute else "dry-run", "total_bytes": total,
            "targets": pruned, "skipped_missing": skipped}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Reclaim disk from superseded plans' artifacts.")
    parser.add_argument("--root", required=True)
    parser.add_argument("--plan-version", help="A specific superseded plan (default: all superseded).")
    parser.add_argument("--execute", action="store_true", help="Actually delete (default: dry-run).")
    args = parser.parse_args(argv)
    return run_cli(lambda: prune(Path(args.root).expanduser().resolve(), args.plan_version, args.execute))


if __name__ == "__main__":
    raise SystemExit(main())
