---
plan_version: v1
idea_version: v1
triggered_by_run: run_001_pilot
triggered_at: 2026-01-01T00:00:00Z
resolution_status: open
resolved_to_version: none
---

# Circuit-Breaker Report

## Violated Hypothesis & Falsification Criterion

<Copy the exact hypothesis ID and falsification criterion from `docs/plans/<plan_version>/plan.md` that were violated.>

## Observed vs. Expected Evidence

- **Triggering Run**: `<run_id>` (recorded in `experiments/plan_<plan_version>/results.json`)
- **Expected Threshold**: <Exact expected result>
- **Observed Result**: <Exact measured metrics and variance>

## Root-Cause Diagnosis

<Distinguish carefully between implementation defects (ruled out or verified), flawed assumptions, dataset mismatch, baseline strength, or fundamental conceptual limitation.>

## Proposed Iteration Options

1. **Option A — Revise Plan (`docs/plans/v(N+1)/`)**: <Keep core idea, adjust method/design/dataset with clear rationale.>
2. **Option B — Pivot Idea (`docs/ideation/v(M+1)/`)**: <Revisit problem framing, gap, or core mechanism.>
3. **Option C — Narrow Scope / Reframe Contribution**: <Document negative result or pivot target setting.>

## Human Decision Record

- **Selected Option**: `pending`
- **User Notes & Constraints**: <Record explicit user approval and changes authorized before bumping version.>
