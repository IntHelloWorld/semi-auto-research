"""Approve stage gates (chained, hash-locked, human-attested) or create new immutable versions."""

from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import (  # noqa: E402
    circuit_breaker_status,
    compute_locks,
    exp_dir,
    history_entry,
    hypothesis_verdict,
    latex_templates_dir,
    load_json,
    load_state,
    next_version_label,
    now_utc_iso,
    read_frontmatter,
    run_cli,
    save_json,
    save_state,
    state_lock,
    templates_dir,
    update_frontmatter,
    verify_locks,
    version_status,
    write_text_atomic,
)
from validate_contract import render_macros, validate_stage  # noqa: E402

_STAGE_DIRS = {"ideation": ("docs", "ideation"), "plan": ("docs", "plans"), "paper": ("paper",)}


# ---------------------------------------------------------------- helpers

def _require(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


def _validated(repo_root: Path, stage: str, version: str) -> None:
    check = validate_stage(repo_root, stage, version=version, strict=True)
    _require(check["ok"], f"{stage} {version} failed strict validation: {check['errors']}")


def _no_drift(repo_root: Path, state: dict[str, Any]) -> None:
    drift = verify_locks(repo_root, state)
    _require(not drift, f"Approval locks violated: {drift}")


def _draft_entry(state: dict[str, Any], key: str) -> tuple[str, dict[str, Any]]:
    version = state.get("active_versions", {}).get(key)
    entry = history_entry(state, key, version)
    _require(entry is not None, f"No active {key} version")
    _require(entry.get("status") == "draft", f"{key} {version} is '{entry.get('status')}', not 'draft'")
    return version, entry


def _approve(entry: dict[str, Any], note: str, locks: dict[str, str], prefix: str = "") -> None:
    now = now_utc_iso()
    if not prefix:
        entry["status"] = "approved"
    entry[f"{prefix}approved_at"] = now
    entry[f"{prefix}approval_note"] = note
    entry.setdefault("locks", {}).update(locks)


def _next_label(repo_root: Path, state: dict[str, Any], key: str) -> str:
    existing = [h["version"] for h in state.get("version_history", {}).get(key, [])]
    base = repo_root.joinpath(*_STAGE_DIRS[key])
    if base.is_dir():
        existing += [p.name for p in base.iterdir() if p.is_dir()]
    return next_version_label(existing)


def _supersede(state: dict[str, Any], key: str, version: str | None, reason: str) -> None:
    entry = history_entry(state, key, version)
    if entry is not None and entry.get("status") != "superseded":
        entry["status"] = "superseded"
        entry["supersedes_reason"] = reason


def _supersede_plan(repo_root: Path, state: dict[str, Any], plan_v: str, reason: str, resolved_to: str) -> str | None:
    """Supersede a plan; auto-resolve its open circuit breaker. Returns the CB report path if resolved."""
    _supersede(state, "plan", plan_v, reason)
    plan_md = repo_root / "docs" / "plans" / plan_v / "plan.md"
    if plan_md.is_file():
        update_frontmatter(plan_md, {"status": "superseded", "supersedes_reason": reason})
    results = exp_dir(repo_root, plan_v) / "results.json"
    if results.is_file():
        data = load_json(results)
        data.update(status="superseded", updated_at=now_utc_iso())
        save_json(results, data)
    if circuit_breaker_status(repo_root, plan_v) != "open":
        return None
    cb = exp_dir(repo_root, plan_v) / "circuit_breaker.md"
    update_frontmatter(cb, {"resolution_status": "resolved", "resolved_to_version": resolved_to})
    rel = cb.relative_to(repo_root).as_posix()
    state.setdefault("circuit_breakers", []).append(
        {"source_report": rel, "plan": plan_v, "resolved_to": resolved_to, "reason": reason, "resolved_at": now_utc_iso()}
    )
    return rel


# ---------------------------------------------------------------- gates

def _approve_ideation(repo_root: Path, state: dict[str, Any], note: str) -> dict[str, Any]:
    ver, entry = _draft_entry(state, "ideation")
    _validated(repo_root, "01_ideation", ver)
    idea_dir = repo_root / "docs" / "ideation" / ver
    update_frontmatter(idea_dir / "idea.md", {"status": "approved"})
    _approve(entry, note, compute_locks(repo_root, [idea_dir / "idea.md", idea_dir / "literature.bib"]))
    state["active_stage"] = "02_plan"
    return {"version": ver}


def _approve_plan(repo_root: Path, state: dict[str, Any], note: str) -> dict[str, Any]:
    ver, entry = _draft_entry(state, "plan")
    plan_md = repo_root / "docs" / "plans" / ver / "plan.md"
    idea_ver = str(read_frontmatter(plan_md).get("idea_version", ""))
    _require(
        version_status(state, "ideation", idea_ver) == "approved" and idea_ver == state["active_versions"]["ideation"],
        f"Gate 1 not passed: plan {ver} is bound to ideation '{idea_ver}', which is not the approved active idea",
    )
    _validated(repo_root, "02_plan", ver)
    update_frontmatter(plan_md, {"status": "approved"})
    _approve(entry, note, compute_locks(repo_root, [plan_md]))
    edir = exp_dir(repo_root, ver)
    if not (edir / "results.json").is_file():
        data = load_json(templates_dir() / "results.json")
        data.update(plan_version=ver, idea_version=idea_ver, status="active", updated_at=now_utc_iso())
        save_json(edir / "results.json", data)
    if not (edir / "analysis.md").is_file():
        shutil.copyfile(templates_dir() / "analysis.md", edir / "analysis.md")
        update_frontmatter(edir / "analysis.md", {"plan_version": ver, "idea_version": idea_ver,
                                                  "status": "draft", "hypothesis_verdict": "pending",
                                                  "updated_at": now_utc_iso()})
    state["active_stage"] = "03_experiments"
    return {"version": ver, "results_json": (edir / "results.json").relative_to(repo_root).as_posix()}


def _approve_experiments(repo_root: Path, state: dict[str, Any], note: str) -> dict[str, Any]:
    ver = state.get("active_versions", {}).get("plan")
    entry = history_entry(state, "plan", ver)
    _require(entry is not None and entry.get("status") == "approved", f"Gate 2 not passed for plan '{ver}'")
    _require(not entry.get("experiments_approved_at"), f"Gate 3 already approved for plan {ver}")
    _require(circuit_breaker_status(repo_root, ver) != "open", f"Open circuit breaker blocks Gate 3 (plan {ver})")
    _require(hypothesis_verdict(repo_root, ver) != "falsified",
             "hypothesis_verdict is 'falsified': bump the plan or pivot the idea instead")
    _validated(repo_root, "03_experiments", ver)
    edir = exp_dir(repo_root, ver)
    update_frontmatter(edir / "analysis.md", {"status": "approved", "updated_at": now_utc_iso()})
    data = load_json(edir / "results.json")
    data.update(status="approved", updated_at=now_utc_iso())
    save_json(edir / "results.json", data)
    _approve(entry, note, compute_locks(repo_root, [edir / "results.json", edir / "analysis.md"]), "experiments_")
    state["active_stage"] = "04_paper"
    return {"version": ver}


def _approve_paper(repo_root: Path, state: dict[str, Any], note: str) -> dict[str, Any]:
    ver, entry = _draft_entry(state, "paper")
    plan_entry = history_entry(state, "plan", entry.get("plan_version"))
    _require(bool(plan_entry and plan_entry.get("experiments_approved_at")),
             f"Gate 3 not passed for plan '{entry.get('plan_version')}' backing paper {ver}")
    _validated(repo_root, "04_paper", ver)
    paper_dir = repo_root / "paper" / ver
    files = [*paper_dir.rglob("*.tex"), *paper_dir.rglob("*.bib"), paper_dir / "traceability.json"]
    _approve(entry, note, compute_locks(repo_root, files))
    return {"version": ver}


_GATES = {"ideation": _approve_ideation, "plan": _approve_plan,
          "experiments": _approve_experiments, "paper": _approve_paper}


# ---------------------------------------------------------------- new versions

def _bump_ideation(repo_root: Path, state: dict[str, Any], reason: str, _: argparse.Namespace) -> dict[str, Any]:
    prev = state["active_versions"].get("ideation")
    new = _next_label(repo_root, state, "ideation")
    root = repo_root / "docs" / "ideation"
    if prev:
        _supersede(state, "ideation", prev, reason)
        if (root / prev / "idea.md").is_file():
            update_frontmatter(root / prev / "idea.md", {"status": "superseded", "supersedes_reason": reason})
    resolved_cb = None
    if state["active_versions"].get("plan"):
        resolved_cb = _supersede_plan(repo_root, state, state["active_versions"]["plan"],
                                      f"Idea pivot to {new}: {reason}", f"ideation_{new}")
        state["active_versions"]["plan"] = None
    if state["active_versions"].get("paper"):
        _supersede(state, "paper", state["active_versions"]["paper"], f"Idea pivot to {new}: {reason}")
        state["active_versions"]["paper"] = None

    (root / new).mkdir(parents=True, exist_ok=True)
    shutil.copyfile(templates_dir() / "idea.md", root / new / "idea.md")
    now = now_utc_iso()
    update_frontmatter(root / new / "idea.md", {"version": new, "status": "draft", "parent_version": prev or "none",
                                                "supersedes_reason": reason, "domain": state.get("domain", "cs-se"),
                                                "created_at": now})
    if prev and (root / prev / "literature.bib").is_file():
        shutil.copyfile(root / prev / "literature.bib", root / new / "literature.bib")
    else:
        write_text_atomic(root / new / "literature.bib", "% Verified bibliography.\n")
    state["version_history"]["ideation"].append(
        {"version": new, "status": "draft", "parent_version": prev, "supersedes_reason": reason, "created_at": now}
    )
    state["active_versions"]["ideation"] = new
    state["active_stage"] = "01_ideation"
    return {"version": new, "parent_version": prev, "resolved_circuit_breaker": resolved_cb}


def _bump_plan(repo_root: Path, state: dict[str, Any], reason: str, args: argparse.Namespace) -> dict[str, Any]:
    idea = state["active_versions"].get("ideation")
    if not args.skip_validation:
        _require(version_status(state, "ideation", idea) == "approved",
                 f"Gate 1 not passed for ideation '{idea}' (or pass --skip-validation to bootstrap a draft)")
    prev = state["active_versions"].get("plan")
    new = _next_label(repo_root, state, "plan")
    from_cb = _supersede_plan(repo_root, state, prev, reason, f"plan_{new}") if prev else None
    plan_md = repo_root / "docs" / "plans" / new / "plan.md"
    plan_md.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(templates_dir() / "plan.md", plan_md)
    now = now_utc_iso()
    update_frontmatter(plan_md, {"version": new, "idea_version": idea, "status": "draft",
                                 "parent_version": prev or "none", "supersedes_reason": reason,
                                 "from_circuit_breaker": from_cb or "none", "created_at": now})
    state["version_history"]["plan"].append(
        {"version": new, "idea_version": idea, "status": "draft", "parent_version": prev,
         "supersedes_reason": reason, "from_circuit_breaker": from_cb, "created_at": now}
    )
    state["active_versions"]["plan"] = new
    state["active_stage"] = "02_plan"
    return {"version": new, "idea_version": idea, "parent_version": prev, "from_circuit_breaker": from_cb}


def _bump_paper(repo_root: Path, state: dict[str, Any], reason: str, args: argparse.Namespace) -> dict[str, Any]:
    plan = state["active_versions"].get("plan")
    idea = state["active_versions"].get("ideation")
    if not args.skip_validation:
        plan_entry = history_entry(state, "plan", plan)
        _require(bool(plan_entry and plan_entry.get("experiments_approved_at")),
                 f"Gate 3 not passed for plan '{plan}' (or pass --skip-validation to bootstrap a draft)")
        _no_drift(repo_root, state)
    prev = state["active_versions"].get("paper")
    new = _next_label(repo_root, state, "paper")
    if prev:
        _supersede(state, "paper", prev, reason)
    paper_dir = repo_root / "paper" / new
    paper_dir.mkdir(parents=True, exist_ok=True)
    if args.latex_template != "custom":
        for item in (latex_templates_dir() / args.latex_template).iterdir():
            if item.is_file():
                shutil.copyfile(item, paper_dir / item.name)
    if idea and (repo_root / "docs" / "ideation" / idea / "literature.bib").is_file():
        shutil.copyfile(repo_root / "docs" / "ideation" / idea / "literature.bib", paper_dir / "references.bib")
    trace = load_json(templates_dir() / "traceability.json")
    trace.update(paper_version=new, idea_version=idea, plan_version=plan)
    save_json(paper_dir / "traceability.json", trace)
    write_text_atomic(paper_dir / "results_macros.tex", render_macros(repo_root, trace)[0])
    state["version_history"]["paper"].append(
        {"version": new, "idea_version": idea, "plan_version": plan, "status": "draft", "parent_version": prev,
         "supersedes_reason": reason, "latex_template": args.latex_template, "created_at": now_utc_iso()}
    )
    state["active_versions"]["paper"] = new
    state["active_stage"] = "04_paper"
    return {"version": new, "plan_version": plan, "latex_template": args.latex_template}


_BUMPS = {"ideation": _bump_ideation, "plan": _bump_plan, "paper": _bump_paper}


def run(args: argparse.Namespace) -> dict[str, Any]:
    repo_root = Path(args.root).expanduser().resolve()
    with state_lock(repo_root):
        state = load_state(repo_root)
        if args.approve_current:
            _require(bool(args.approval_note and args.approval_note.strip()),
                     "--approval-note is required: quote the user's explicit approval")
            result = _GATES[args.stage](repo_root, state, args.approval_note.strip())
            action = "approve_current"
        else:
            _require(args.stage != "experiments",
                     "Experiments are versioned through plans: use --stage plan to iterate")
            has_prev = bool(state["active_versions"].get(args.stage)) or bool(
                state.get("version_history", {}).get(args.stage))
            _require(bool(args.reason) or not has_prev, "--reason is required when superseding a version")
            result = _BUMPS[args.stage](repo_root, state, args.reason or "Initial version", args)
            action = "new_version"
        save_state(repo_root, state)
    return {"ok": True, "action": action, "stage": args.stage, "active_stage": state["active_stage"], **result}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Approve a gate or create the next immutable version.")
    parser.add_argument("--root", required=True)
    parser.add_argument("--stage", required=True, choices=("ideation", "plan", "experiments", "paper"))
    parser.add_argument("--approve-current", action="store_true", help="Pass the gate for the active version.")
    parser.add_argument("--approval-note", help="Verbatim user approval (required with --approve-current).")
    parser.add_argument("--reason", help="Why this version exists (required when superseding).")
    parser.add_argument("--latex-template", default="acm-sigconf",
                        choices=("acm-sigconf", "ieee-conference", "generic-cs", "custom"))
    parser.add_argument("--skip-validation", action="store_true",
                        help="Mid-way bootstrap: create a draft without the upstream gate (gates still chain).")
    args = parser.parse_args(argv)
    return run_cli(lambda: run(args))


if __name__ == "__main__":
    raise SystemExit(main())
