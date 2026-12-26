"""Read-only dashboard: stage, versions, gates, runs, open circuit breakers, hygiene, next action."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import (  # noqa: E402
    circuit_breaker_status,
    exp_dir,
    history_entry,
    hypothesis_verdict,
    load_json,
    load_state,
    print_json,
    version_status,
)
from audit_hygiene import audit_repository  # noqa: E402


def _next_action(st: dict[str, Any], state: dict[str, Any]) -> str:
    if st["open_circuit_breakers"]:
        return (f"HALT: discuss {st['open_circuit_breakers'][0]} with the user, then bump the plan "
                "(new_version.py --stage plan) or pivot the idea (--stage ideation).")
    if st["lock_drift"]:
        return "HALT: approved content was modified; revert it or create a new version (see audit_hygiene.py)."
    if not st["hygiene_ok"]:
        return "Fix hygiene violations reported by audit_hygiene.py before any gate."
    v, ex = st["versions"], st["experiments"]
    stage = state.get("active_stage")
    if stage == "01_ideation":
        return "Complete idea.md + literature.bib, then pass Gate 1."
    if stage == "02_plan":
        return ("Scaffold the plan: new_version.py --stage plan" if not v["plan"]["version"]
                else "Complete plan.md (with circuit_breakers), then pass Gate 2.")
    if stage == "03_experiments":
        if ex["total_runs"] == 0:
            return "Commit src/, run the pilot into artifacts/plan_<vY>/<run_id>/, and register it."
        if ex["hypothesis_verdict"] in (None, "", "pending"):
            return "Finish evaluation runs and analysis.md (set hypothesis_verdict)."
        return "Pass Gate 3 (new_version.py --stage experiments --approve-current)."
    if stage == "04_paper":
        if not v["paper"]["version"]:
            return "Scaffold the paper: new_version.py --stage paper --latex-template <tpl>"
        if v["paper"]["status"] == "approved":
            return "Paper approved: submission-ready."
        return "Draft LaTeX + traceability.json, run sync_macros.py, then pass Gate 4."
    return "Run validate_contract.py --stage all."


def build_status(repo_root: Path) -> dict[str, Any]:
    state = load_state(repo_root)
    active = state.get("active_versions", {})
    plan = active.get("plan")
    summary = {}
    if plan and (exp_dir(repo_root, plan) / "results.json").is_file():
        summary = load_json(exp_dir(repo_root, plan) / "results.json").get("summary") or {}
    open_cbs = [f"experiments/plan_{e['version']}/circuit_breaker.md"
                for e in state.get("version_history", {}).get("plan", [])
                if e.get("status") != "superseded" and circuit_breaker_status(repo_root, e["version"]) == "open"]
    hygiene = audit_repository(repo_root)
    plan_entry = history_entry(state, "plan", plan) or {}
    st = {
        "ok": True,
        "project_name": state.get("project_name"),
        "active_stage": state.get("active_stage"),
        "versions": {k: {"version": active.get(k), "status": version_status(state, k, active.get(k))}
                     for k in ("ideation", "plan", "paper")},
        "gate3_passed": bool(plan_entry.get("experiments_approved_at")),
        "experiments": {**{k: summary.get(f"{k}_runs", 0) for k in ("total", "passed", "failed", "falsified", "aborted")},
                        "hypothesis_verdict": hypothesis_verdict(repo_root, plan) or None if plan else None},
        "open_circuit_breakers": open_cbs,
        "lock_drift": [v["message"] for v in hygiene["violations"] if v["rule"] == "lock_drift"],
        "hygiene_ok": hygiene["ok"],
        "violation_count": hygiene["violation_count"],
    }
    st["recommended_next_action"] = _next_action(st, state)
    return st


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Show semi-auto-research repository status.")
    parser.add_argument("--root", required=True)
    parser.add_argument("--human", action="store_true", help="Compact text instead of JSON.")
    args = parser.parse_args(argv)
    try:
        st = build_status(Path(args.root).expanduser().resolve())
    except Exception as exc:  # noqa: BLE001 - CLI boundary
        print_json({"ok": False, "error": str(exc)})
        return 1
    if not args.human:
        print_json(st)
        return 0
    v, ex = st["versions"], st["experiments"]
    print("\n".join([
        f"Project: {st['project_name']}  |  Stage: {st['active_stage']}  |  Gate 3 passed: {st['gate3_passed']}",
        "Versions: " + ", ".join(f"{k}={d['version']} ({d['status']})" for k, d in v.items()),
        f"Runs: total={ex['total']} passed={ex['passed']} failed={ex['failed']} falsified={ex['falsified']} "
        f"aborted={ex['aborted']} verdict={ex['hypothesis_verdict']}",
        f"Open Circuit Breakers: {len(st['open_circuit_breakers'])}  |  Lock drift: {len(st['lock_drift'])}  |  "
        f"Hygiene: {'OK' if st['hygiene_ok'] else 'FAIL'} ({st['violation_count']} violations)",
        f"Next Action: {st['recommended_next_action']}",
    ]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
