# Stage 02: Plan

**Input**: the approved idea. **Output**: `docs/plans/vY/plan.md` bound to that idea, with machine-readable
`circuit_breakers`. **Exit**: Gate 2 (scaffolds `experiments/plan_vY/results.json` and `analysis.md`).

1. **Scaffold.** `new_version.py --root <repo> --stage plan --reason "<why>"`.
2. **RQ → experiment matrix.** Each RQ maps to hypothesis IDs, an experiment, dataset/benchmark, fair baselines, a
   primary metric, and a statistical test.
3. **Hypotheses and circuit breakers.** Hypotheses are directional and quantitative ("H1: on Defects4J v2.0, X beats
   B by ≥ 5 pp Top-1, p < 0.05"). Each gets a rule in frontmatter (syntax in
   [versioning-and-hitl.md](versioning-and-hitl.md#circuit-breakers)), e.g. `"CB1: delta_top1 < 0.02 @pilot"`. Rules
   are pre-committed: once Gate 2 passes they are locked, which guards against p-hacking and drift.
4. **Rigor checklist.**
   - Baselines: strong, recent, version-pinned in `third_party/`, tuned with equal effort.
   - Datasets: versions, splits, deduplication/leakage checks, licenses, recorded in `research_state.json["datasets"]`.
   - Statistics: paired → Wilcoxon signed-rank + Cliff's delta (or rank-biserial); unpaired → Mann-Whitney U +
     Cliff's delta; binary outcomes → McNemar (paired) or Fisher/chi-square; bootstrap 95% CIs; Holm or
     Benjamini-Hochberg across multiple tests; ≥ 5 seeds for stochastic methods/LLMs when the budget allows.
5. **Pilot before full.** A small, fast pilot tests the hypothesis direction against the circuit breakers; full runs and
   ablations start only after the pilot clears them.
