"""Register an experiment run: auto-evaluates circuit breakers, enforces retry limits and freezes."""

from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import (  # noqa: E402
    RETRY_LIMIT,
    RUN_ID_RE,
    VALID_RUN_KINDS,
    VALID_RUN_STATUSES,
    VERSION_RE,
    circuit_breaker_status,
    evaluate_circuit_breakers,
    exp_dir,
    git_head_sha,
    git_is_dirty,
    history_entry,
    load_json,
    load_state,
    normalize_relpath,
    now_utc_iso,
    parse_circuit_breakers,
    parse_json_or_file,
    read_frontmatter,
    read_text,
    resolve_artifacts_root,
    run_cli,
    save_json,
    sha256_file,
    state_lock,
    templates_dir,
    update_frontmatter,
    write_text_atomic,
)


def _failure_streak(runs: list[dict[str, Any]]) -> int:
    """Consecutive trailing failed/aborted runs (any kind); a user-approved override resets the count."""
    count = 0
    for run in reversed(runs):
        if run.get("status") not in ("failed", "aborted"):
            break
        count += 1
        if run.get("retry_override"):
            break
    return count


def _summary(runs: list[dict[str, Any]]) -> dict[str, Any]:
    counts = {s: sum(1 for r in runs if r.get("status") == s) for s in ("passed", "failed", "falsified", "aborted")}
    passed = [r for r in runs if r.get("status") == "passed"]
    return {"total_runs": len(runs), **{f"{k}_runs": v for k, v in counts.items()},
            "latest_passed_run_id": passed[-1]["run_id"] if passed else None,
            "latest_metrics": dict(passed[-1].get("metrics", {})) if passed else {}}


def _open_circuit_breaker(repo_root: Path, plan_v: str, idea_v: str, record: dict[str, Any]) -> Path:
    cb = exp_dir(repo_root, plan_v) / "circuit_breaker.md"
    fresh = not cb.is_file()
    if fresh:
        shutil.copyfile(templates_dir() / "circuit_breaker.md", cb)
    update_frontmatter(cb, {"plan_version": plan_v, "idea_version": idea_v, "triggered_by_run": record["run_id"],
                            "triggered_at": record["timestamp_utc"], "resolution_status": "open",
                            "resolved_to_version": "none"})
    if fresh:
        metrics = ", ".join(f"{k}={v}" for k, v in record["metrics"].items()) or "none recorded"
        auto = f" (auto-falsified by {', '.join(record['auto_falsified_by'])})" if record.get("auto_falsified_by") else ""
        body = read_text(cb).replace("<run_id>", record["run_id"]).replace("<plan_version>", plan_v)
        body = body.replace("<Exact measured metrics and variance>", metrics + auto)
        write_text_atomic(cb, body)
    return cb


def register_run(args: argparse.Namespace) -> dict[str, Any]:
    if not RUN_ID_RE.match(args.run_id):
        raise ValueError(f"Invalid run_id '{args.run_id}': ASCII [A-Za-z0-9._-], no path separators")
    repo_root = Path(args.root).expanduser().resolve()
    with state_lock(repo_root):
        state = load_state(repo_root)
        plan_v = args.plan_version or state.get("active_versions", {}).get("plan")
        if not plan_v or not VERSION_RE.match(plan_v):
            raise ValueError(f"No valid plan version: {plan_v}")
        entry = history_entry(state, "plan", plan_v)
        if entry is None:
            raise RuntimeError(f"Plan '{plan_v}' is not in research_state.json")
        if entry.get("status") == "superseded":
            raise RuntimeError(f"Plan '{plan_v}' is superseded; register runs against the active plan")
        if entry.get("status") == "draft" and not args.allow_draft:
            raise RuntimeError(f"Plan '{plan_v}' is an unapproved draft (pass Gate 2, or --allow-draft to bootstrap)")
        if entry.get("experiments_approved_at"):
            raise RuntimeError(f"Gate 3 passed for plan '{plan_v}': results are frozen; bump the plan for new runs")

        results_path = exp_dir(repo_root, plan_v) / "results.json"
        if results_path.is_file():
            data = load_json(results_path)
        else:
            data = load_json(templates_dir() / "results.json")
            data.update(plan_version=plan_v, idea_version=entry.get("idea_version"), status="active")
        runs: list[dict[str, Any]] = data.setdefault("runs", [])

        existing = next((i for i, r in enumerate(runs) if r.get("run_id") == args.run_id), None)
        if existing is not None:
            if not args.overwrite:
                raise FileExistsError(f"Run '{args.run_id}' already exists (use --overwrite to revise)")
            if runs[existing].get("status") == "falsified":
                raise RuntimeError(f"Run '{args.run_id}' is falsified evidence and cannot be overwritten")
        if circuit_breaker_status(repo_root, plan_v) == "open":
            raise RuntimeError(f"Plan '{plan_v}' has an open circuit breaker: halt and resolve it with the user")
        streak = _failure_streak(runs if existing is None else runs[:existing])
        if streak >= RETRY_LIMIT and not args.retry_override:
            raise RuntimeError(f"{streak} consecutive failed/aborted runs: halt and escalate to the user; "
                               "continue only with --retry-override \"<user's approval>\"")

        metrics = parse_json_or_file(args.metrics_json)
        status, auto = args.status, []
        if status == "passed":
            rules, _ = parse_circuit_breakers(
                read_frontmatter(repo_root / "docs" / "plans" / plan_v / "plan.md").get("circuit_breakers"))
            auto, missing = evaluate_circuit_breakers(rules, args.kind, metrics)
            if missing:
                raise ValueError(f"Metrics lack numeric values required by circuit breakers: {', '.join(missing)}")
            if auto:
                status = "falsified"

        dirty = git_is_dirty(repo_root)
        if dirty and args.kind in ("full", "ablation") and not args.allow_dirty:
            raise RuntimeError("Uncommitted changes in src/ or third_party/: commit before full/ablation runs "
                               "(or pass --allow-dirty, which is recorded)")

        art_dir = resolve_artifacts_root(repo_root, state) / f"plan_{plan_v}" / args.run_id
        art_dir.mkdir(parents=True, exist_ok=True)
        now = now_utc_iso()
        record: dict[str, Any] = {
            "run_id": args.run_id, "kind": args.kind, "status": status, "plan_version": plan_v,
            "idea_version": data.get("idea_version"), "timestamp_utc": now,
            "git_commit": git_head_sha(repo_root), "git_dirty": dirty, "command": args.command,
            "config": parse_json_or_file(args.config_json), "metrics": metrics, "notes": args.notes,
            "artifact_dir": normalize_relpath(art_dir, repo_root),
            "artifact_files": [
                {"path": p.relative_to(art_dir).as_posix(), "size_bytes": p.stat().st_size, "sha256": sha256_file(p)}
                for p in sorted(art_dir.rglob("*")) if p.is_file()
            ] if args.scan_artifacts else [],
        }
        if auto:
            record.update(reported_status=args.status, auto_falsified_by=auto)
        if args.retry_override:
            record["retry_override"] = args.retry_override
        if args.allow_dirty and dirty:
            record["allow_dirty"] = True

        if existing is not None:
            data.setdefault("revisions", []).append({"run_id": args.run_id, "replaced_at": now, "record": runs[existing]})
            runs[existing] = record
        else:
            runs.append(record)
        data.update(updated_at=now, summary=_summary(runs))
        save_json(results_path, data)

        cb_rel = None
        if status == "falsified":
            cb_rel = _open_circuit_breaker(repo_root, plan_v, str(data.get("idea_version")), record)
            cb_rel = cb_rel.relative_to(repo_root).as_posix()
        streak_after = _failure_streak(runs)

    return {
        "ok": True, "plan_version": plan_v, "run_id": args.run_id, "status": status,
        "auto_falsified_by": auto, "git_dirty": dirty,
        "results_json": results_path.relative_to(repo_root).as_posix(), "artifact_dir": record["artifact_dir"],
        "engineering_retry_count": streak_after, "retry_limit_exceeded": streak_after >= RETRY_LIMIT,
        "circuit_breaker_triggered": status == "falsified", "circuit_breaker_report": cb_rel,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Register a run in experiments/plan_vY/results.json.")
    parser.add_argument("--root", required=True)
    parser.add_argument("--run-id", required=True, help="ASCII id, e.g. run_001_pilot.")
    parser.add_argument("--kind", required=True, choices=sorted(VALID_RUN_KINDS))
    parser.add_argument("--status", required=True, choices=sorted(VALID_RUN_STATUSES))
    parser.add_argument("--plan-version", help="Defaults to the active plan.")
    parser.add_argument("--command", default="", help="Exact command executed.")
    parser.add_argument("--config-json", help="JSON object or @path.")
    parser.add_argument("--metrics-json", help="JSON object or @path (must include circuit-breaker metrics).")
    parser.add_argument("--notes", default="")
    parser.add_argument("--scan-artifacts", action="store_true", help="SHA256 every file in the run's artifact dir.")
    parser.add_argument("--overwrite", action="store_true", help="Revise a non-falsified record (old one archived).")
    parser.add_argument("--allow-draft", action="store_true", help="Bootstrap only: allow an unapproved plan.")
    parser.add_argument("--allow-dirty", action="store_true", help="Allow full/ablation runs on uncommitted code.")
    parser.add_argument("--retry-override", help="User's approval to continue past the retry limit (recorded).")
    args = parser.parse_args(argv)
    return run_cli(lambda: register_run(args))


if __name__ == "__main__":
    raise SystemExit(main())
