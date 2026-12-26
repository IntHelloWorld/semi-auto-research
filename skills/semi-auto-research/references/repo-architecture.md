# Repository Architecture

```text
<repo>/
├── research_state.json     # stage, active versions, lineage, approval notes + locks, storage, datasets
├── README.md  .gitignore
├── docs/ideation/vN/       # idea.md + literature.bib            (Stage 01 → 02)
├── docs/plans/vN/          # plan.md with circuit_breakers        (Stage 02 → 03)
├── src/                    # English-only research code
├── third_party/            # external repos/baselines (submodules or pinned clones)
├── experiments/plan_vN/    # results.json, analysis.md, [circuit_breaker.md], [figures/] — nothing else
├── paper/vN/               # any LaTeX layout + traceability.json + results_macros.tex
└── artifacts/              # git-ignored: datasets/, plan_vN/<run_id>/ (configs, logs, checkpoints, traces)
```

## Light vs. Heavy

- Git tracks everything except `artifacts/`. Record datasets in `research_state.json["datasets"]`
  (`name`, `version`, `source`, `license`, `sha256`, `path` relative to the artifacts root).
- `--artifacts-root` may be repo-relative (it must then be git-ignored) or an external disk. Machine-specific paths
  should be supplied per machine via the `SEMI_AUTO_RESEARCH_ARTIFACTS_ROOT` environment variable.
- Commit `src/` before `full`/`ablation` runs; `register_run.py` records `git_commit` and `git_dirty` and refuses
  dirty full/ablation runs unless `--allow-dirty` (recorded).

## Hygiene (`audit_hygiene.py`)

Run before commits and gates. In a Git repo it inspects exactly what Git would track (`.gitignore` honored);
otherwise it walks the tree skipping caches, virtualenvs, and build outputs. Checks:

1. Root allowlist: the six directories, standard manifests/lockfiles, tool dirs (`.git`, `.github`, `.agents`,
   `.vscode`, `.devcontainer`, …), plus `hygiene.extra_allowed_root_entries`.
2. `docs/` holds only `ideation/` and `plans/`; `experiments/plan_vN/` holds only the four allowed entries.
3. Tracked files ≤ `storage.max_tracked_file_mb` (default 10 MB).
4. Version directories match `research_state.json`; approval locks match file contents.
5. No CJK in paths or `src/` code/config, except `hygiene.cjk_allowed_globs` (e.g., `src/fixtures/*`).
6. A repo-internal artifacts root is git-ignored; dataset paths that do not exist produce warnings.

## Pruning

`prune_heavy.py` deletes `artifacts/plan_vN/` only for superseded plans (dry-run unless `--execute`; confirm with the
user first). Ledgers in `experiments/` are kept and stamped with `artifacts_pruned_at`.
