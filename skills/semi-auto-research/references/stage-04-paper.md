# Stage 04: Paper

**Input**: approved idea, plan, and Gate-3 results. **Output**: a LaTeX project in `paper/vZ/` (any internal
layout) with `traceability.json` and generated `results_macros.tex`. **Exit**: Gate 4.

1. **Scaffold.** Ask which template to use, then
   `new_version.py --root <repo> --stage paper --latex-template <acm-sigconf|ieee-conference|generic-cs|custom>`.
   `acm-sigconf` (`acmart`: ICSE, FSE, ASE, ISSTA, OOPSLA, CCS…), `ieee-conference` (`IEEEtran`), `generic-cs`
   (`article`), or `custom` (drop in the venue's kit). References are copied from the approved idea's bib.
2. **Write** in `languages.paper`. Every reported number comes from a registered run through a macro; every citation
   is a verified key (new entries must pass `verify_bib.py`). Copy figures from `experiments/plan_vY/figures/`.
   Include an honest Threats to Validity section.
3. **Trace.** Record claims and figures in `traceability.json`, then run `sync_macros.py --root <repo>` and use the
   macros (e.g. `\TopOneAcc\%`) in the text:

   ```json
   {"paper_version": "v1", "idea_version": "v1", "plan_version": "v2",
    "claims": [{"claim_id": "C1", "plan_version": "v2", "run_id": "run_003_full", "metric_key": "top1_acc",
                "value": 82.3, "scale": 100, "decimals": 1, "macro": "TopOneAcc"}],
    "figures_and_tables": [{"id": "fig_rq1", "path": "figures/rq1.pdf", "plan_version": "v2",
                            "run_ids": ["run_003_full", "run_004_ablation"]}]}
   ```

   `scale`/`decimals` match rounded or percentage values. Superseded plans may be cited only with
   `"is_historical_comparison": true`; failed/aborted runs never. Figure paths must exist inside `paper/vZ/`.
   Validation checks cited keys only, so bundled sample `.bib` files are harmless.
4. **Compile** with `latexmk`/`pdflatex` when available (build files are git-ignored) and report the result in the
   Gate 4 brief. Post-approval edits require a new paper version.
