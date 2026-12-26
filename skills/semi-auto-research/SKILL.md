---
name: semi-auto-research
description: >-
  Human-in-the-loop automated research for computer science and software engineering (CS/SE): four versioned,
  gated stages (literature-grounded ideation, falsifiable experiment planning, local-first experiments with
  auto-evaluated circuit breakers, traceable LaTeX papers) inside a strictly organized, hash-locked research
  repository. Use when the user wants to start, resume, run, audit, or iterate on a CS/SE research project.
---

# Semi-Auto-Research (CS/SE)

`<skill_dir>` is the directory containing this file. Scripts live in `<skill_dir>/scripts/`, need only Python 3.9+
(`python` or `python3`), print JSON, and exit non-zero on failure.

## Iron Rules

1. **Humans pass every gate.** Run `--approve-current` only after the user explicitly approves in the conversation,
   and pass their words verbatim via `--approval-note`.
2. **Never move the goalposts.** Approved docs, Gate-3 results, and approved papers are hash-locked; any edit is
   flagged as drift and blocks every gate. To change approved content, create a new version.
3. **Falsification halts work.** `register_run.py` auto-evaluates the plan's `circuit_breakers`; a falsified run opens
   `circuit_breaker.md` and blocks further runs and gates until the user decides. Engineering failures may be
   retried, but after 3 consecutive failures registration is refused until the user approves continuing.
4. **Nothing outside the layout.** Only `docs/`, `src/`, `third_party/`, `experiments/`, `paper/`, `artifacts/`.
   Per-run outputs go to `artifacts/plan_vY/<run_id>/`, never `experiments/`.
5. **Nothing unverifiable.** No invented citations or numbers: BibTeX entries carry provenance and a locator;
   paper numbers come from registered runs via `traceability.json` and generated macros.
6. **English codebase.** Code, paths, identifiers, logs, and commits are English. Talk to the user in their
   language; narrative docs follow `languages.docs`, the paper follows `languages.paper`.
7. **Local first.** Use [remote-execution.md](references/remote-execution.md) only when the user asks.
8. **Literature setup gate.** Any literature search (Stage 01 or standalone) MUST begin with
   `lit_search.py check` (read-only; see [lit-search.md](references/lit-search.md) for schema, limits, venue tiers,
   and flags — no need to inspect scripts). If either the OpenAlex API key or the CrossRef Polite Pool
   `contact_email` is missing or invalid, halt immediately and ask the user to configure both
   (`lit_search.py setup --openalex-key <KEY> --contact-email <EMAIL>`) before running any search (never bypass via
   arXiv-only or web search first).

## Start or Resume

- New: `init_repo.py --root <repo> --project-name <Name> --init-git`, then read
  [repo-architecture.md](references/repo-architecture.md).
- Existing: `status.py --root <repo> --human` first and follow `recommended_next_action`. Open circuit breakers or
  lock drift must be resolved with the user before anything else.
- Gates, versioning, circuit breakers, retries, mid-way entry: [versioning-and-hitl.md](references/versioning-and-hitl.md).

| Active stage | Procedure | Exit gate (`new_version.py --stage …`) |
| :--- | :--- | :--- |
| `01_ideation` | [stage-01-ideation.md](references/stage-01-ideation.md) | `ideation` → plan |
| `02_plan` | [stage-02-plan.md](references/stage-02-plan.md) | `plan` → experiments |
| `03_experiments` | [stage-03-experiments.md](references/stage-03-experiments.md) | `experiments` → paper |
| `04_paper` | [stage-04-paper.md](references/stage-04-paper.md) | `paper` → submission-ready |

## Gate Procedure (identical for all four gates)

1. `validate_contract.py --root <repo> --stage <01_ideation|02_plan|03_experiments|04_paper> --strict` and
   `audit_hygiene.py --root <repo>` both pass.
2. Brief the user: **verdict & key evidence**, **risks & open questions**, **file paths**, **decision requested**.
3. After explicit approval: `new_version.py --root <repo> --stage <stage> --approve-current --approval-note "<user's words>"`.

## Scripts

| Script | Use |
| :--- | :--- |
| `status.py` | Dashboard and recommended next action. |
| `init_repo.py` | Scaffold a repository (never overwrites existing files). |
| `new_version.py` | Pass a gate (`--approve-current`) or create the next version (`--reason` when superseding). |
| `lit_search.py` | Script-first literature pipeline ([lit-search.md](references/lit-search.md)): `check` (read-only compact output), `setup [--check]`, `harvest [--append] [--format tsv] [--out] [--no-auto-enrich-arxiv] [--no-auto-enrich-openalex]`, `list [--title-only] [--keyword-fields] [--keyword-any] [--exclude-keyword] [--exclude-ids] [--exclude-non-arxiv-preprints] [--format json\|tsv\|brief] [--out]`, `resolve [--enrich\|--enrich-all\|--enrich-ids] [--verify-dois\|--verify-ids] [--force-verify] [--compact] [--inspect-out]`, `inspect [--format brief\|markdown\|json] [--out]`, `export-bib`. Parallel arXiv + OpenAlex (with `select=` projection and decoupled query caps), concurrent bi-directional auto-enrichment, CrossRef Polite Pool fallback, artifact filtering, CCF-A/top-AI tagging (with arXiv track refinement), smart DOI verification, and OpenAlex + contact-email setup gate. |
| `verify_bib.py` | BibTeX syntax, duplicates, provenance, locators; `--online` re-checks titles via DOI/arXiv. |
| `register_run.py` | Record a run, auto-evaluate circuit breakers, hash artifacts, enforce retry/dirty/freeze rules. |
| `validate_contract.py` | Stage contracts, approval locks, citations, traceability, macro freshness. |
| `sync_macros.py` | Regenerate `paper/vZ/results_macros.tex` from `traceability.json`. |
| `audit_hygiene.py` | Layout allowlists, size caps, state sync, lock drift, English-only code. |
| `prune_heavy.py` | Free disk from superseded plans' artifacts (dry-run unless `--execute`). |
