# Stage 03: Experiments

**Input**: the approved plan. **Output**: runs registered in `experiments/plan_vY/results.json`, per-run files in
`artifacts/plan_vY/<run_id>/`, `analysis.md`, optional `figures/`. **Exit**: Gate 3 (freezes the results).

1. **Implement** in `src/` (English code, comments, logs, commits); baselines in `third_party/`; datasets in
   `artifacts/datasets/`. Commit before `full`/`ablation` runs.
2. **Run locally** unless the user asked for remote execution. Write everything a run produces (frozen config,
   stdout/stderr, `summary.log`, checkpoints, predictions, traces) to `artifacts/plan_vY/<run_id>/`.
3. **Register every run** right after it finishes:
   `register_run.py --root <repo> --run-id run_001_pilot --kind pilot --status passed --command "<cmd>" --config-json @<cfg> --metrics-json @<metrics> --scan-artifacts`
   Include every metric the circuit breakers reference (derived ones such as deltas vs. baseline too).
4. **React to the outcome** (details in [versioning-and-hitl.md](versioning-and-hitl.md)):

   | Outcome | Action |
   | :--- | :--- |
   | `passed` | Continue: pilot → full → ablations. |
   | `falsified` (auto or reported) | Stop, complete `circuit_breaker.md`, brief the user, apply their decision. |
   | `failed` / `aborted` | Fix `src/`, rerun under a new `run_id`; after 3 in a row, ask the user. |

5. **Analyze.** After full evaluation, save plots/tables to `experiments/plan_vY/figures/` and complete
   `analysis.md`: exact metrics, tests, effect sizes, CIs, failure analysis, threats to validity, and
   `hypothesis_verdict` (`supported`, `mixed`, `inconclusive`, or `falsified`).
