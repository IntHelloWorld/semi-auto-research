# Versioning, Gates & Circuit Breakers

## Gate Chain

| Gate | `--stage` | Requires | Locks (hash) | Next stage |
| :--- | :--- | :--- | :--- | :--- |
| 1 | `ideation` | strict `01_ideation`; feasibility not `no-go`/`infeasible` | `idea.md`, `literature.bib` | `02_plan` |
| 2 | `plan` | Gate 1 on the plan's `idea_version`; strict `02_plan` (≥1 parseable circuit breaker) | `plan.md` | `03_experiments` |
| 3 | `experiments` | Gate 2; no open circuit breaker; verdict ≠ `falsified`; ≥1 passed run | `results.json` runs, `analysis.md` | `04_paper` |
| 4 | `paper` | Gate 3 on the paper's plan; strict `04_paper` (non-empty traceability, fresh macros) | paper `.tex`/`.bib`, `traceability.json` | — |

Every gate also requires zero lock drift anywhere and an `--approval-note` quoting the user. Locks ignore lifecycle
frontmatter (`status`, `supersedes_reason`, …) and line endings, so superseding never counts as drift. After Gate 3,
`results.json` is frozen: new runs need a new plan version.

## New Versions

`new_version.py --stage <ideation|plan|paper> --reason "<why>"` creates `v(N+1)`; `--reason` is mandatory when
superseding. Versions are never overwritten.

- **Plan revision** supersedes the active plan (doc, state, `results.json`) and auto-resolves its open circuit
  breaker (`resolved_to_version: plan_vN`, recorded as the new plan's `from_circuit_breaker`).
- **Idea pivot** supersedes the active idea, plan (resolving its circuit breaker to `ideation_vN`), and paper;
  verified references are copied forward.
- **Paper revision** requires Gate 3 and supersedes the previous paper.

## Circuit Breakers

Declare machine-readable rules in `plan.md` frontmatter; the run is **falsified when the comparison is true**:

```yaml
circuit_breakers:
  - "CB1: top1_acc < 0.60 @pilot,full"
  - "CB2: delta_vs_baseline < 0.02 @pilot"   # report derived metrics explicitly in each run
```

Kinds default to `pilot,full,ablation`. `register_run.py` evaluates them for every `passed` run; missing metrics are
an error, and a violated rule rewrites the status to `falsified` (keeping `reported_status`). On falsification
(automatic or reported by you when evidence clearly refutes a hypothesis):

1. Stop. Do not tweak the method, drop hard cases, or reinterpret thresholds.
2. Complete `experiments/plan_vY/circuit_breaker.md`: violated rule, observed vs. expected, root cause (rule out
   implementation bugs first), options (revise plan / pivot idea / narrow scope).
3. Brief the user and wait. Apply their decision with a plan bump or idea pivot (which closes the report).

Falsified records can never be overwritten. Inconclusive results (wide CIs, too few seeds) are not passes: report
them and ask whether to add trials within the plan or revise it.

## Engineering Failures

Crashes, path/import errors, OOMs, and timeouts are fixed in `src/` under the same plan, each attempt registered
as a new `run_id` (`failed`/`aborted`). After 3 consecutive failures `register_run.py` refuses further runs; brief the
user and continue only with `--retry-override "<user's approval>"`. `--overwrite` revises a non-falsified record and
archives the old one under `revisions`.

## Mid-Way Entry

Normalize existing material into the contracts before advancing: backfill `idea.md`/`literature.bib` (verify every
reference), then `plan.md`; move code to `src/`, baselines to `third_party/`, raw outputs to
`artifacts/plan_v1/<run_id>/`, and register historical runs. `--skip-validation` (drafts) and `--allow-draft` (runs)
only bootstrap drafts; every gate still requires its predecessor.
