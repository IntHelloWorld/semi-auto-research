# Stage 01: Ideation

**Output**: `docs/ideation/vX/idea.md` (frontmatter + sections from the template) and a verified
`docs/ideation/vX/literature.bib`. **Exit**: Gate 1.

1. **Scope.** Pin down the CS/SE subfield, target venue style, compute/data constraints, and `languages.docs`.
2. **Search literature (script-first subcommand pipeline).**
   See [lit-search.md](lit-search.md) for the complete self-contained Plan JSON schema, hard query limits, built-in
   venue tiers, and CLI flag reference (no need to read `lit_search.py` or `assets/venues.json`).
   - **Step 2.1 — Initial setup gate (mandatory).** Run `lit_search.py check` (read-only) before any search (Stage 01
     or standalone). Both an **OpenAlex API key** and a real **CrossRef Polite Pool `contact_email`** (not a
     placeholder domain such as `example.org`) are required. If `check` exits non-zero or `missing_requirements` is
     non-empty, **stop immediately** and prompt the user:
     1. Create a free instant OpenAlex key at `https://openalex.org/settings/api` ($1/day free budget, 30 req/s).
     2. Provide a real contact email so CrossRef routes requests through its higher-quota Polite Pool.
     3. Save and verify both in one command via `lit_search.py setup --openalex-key <KEY> --contact-email <EMAIL> --check`
        (`~/.config/semi-auto-research/config.json`, never inside the repo), or set `OPENALEX_API_KEY` and
        `SEMI_AUTO_RESEARCH_CONTACT_EMAIL` in their terminal.
     Do **not** run arXiv or web searches until both are configured (`harvest` enforces this gate with no bypass
     flag).
   - **Step 2.2 — Plan & harvest.** Write a concise search plan JSON and pipe it via stdin (`--plan -`, using
     PowerShell single-quoted here-strings `@' ... '@ | python ...` on Windows to avoid escaping issues):
     ```json
     {
       "topic": "agent skill fault localization and repair",
       "facets": {
         "target": ["agent skill", "agent skills", "SKILL.md", "skill library"],
         "actions": ["fault localization", "defect", "repair", "self-evolution"]
       },
       "extra_queries": ["agent AND skill AND (evolution OR repair OR localization)"],
       "year_from": 2025,
       "year_to": 2026,
       "arxiv_categories": ["cs.SE", "cs.AI", "cs.CL", "cs.MA", "cs.CR"],
       "venue_tiers": ["ccf_a", "top_ai", "preprint"],
       "extra_venues": [],
       "exclude_artifacts": true,
       "arxiv_core_sorts": ["relevance"],
       "per_query_limit": 25
     }
     ```
     Run `lit_search.py harvest --plan - --format tsv`. It queries arXiv (decoupled default cap `3`, single-year
     `relevance` sort + facet-scoped venue-comment sweep) and OpenAlex (default cap `6`, `select=` projection)
     concurrently, filters repository artifacts by default, auto-runs concurrent bi-directional enrichment (batched
     arXiv `id_list` for OpenAlex-only hits + batched OpenAlex DOI lookup for arXiv-only hits), tags venues against
     `assets/venues.json` plus DOI patterns and arXiv track comments, stores the full corpus in a temp `session.json`,
     and prints a compact TSV table (`id`, `date`, `tier`, `venue`, `cites`, `score`, `eprint`, `doi`, `title`,
     `warnings`; self-arXiv DOIs omitted when `eprint` is shown, and `extra_ccf_a_beyond_top` listed when CCF-A rows
     rank past `--top 50`). Slice the session with:
     `lit_search.py list --session <session_path> --tier ccf_a,top_ai --title-only --keyword-any fault,repair,drift --exclude-keyword survey --exclude-non-arxiv-preprints --format tsv`.
     Include at least 1 broad non-phrase `extra_query` alongside exact phrase facets to avoid missing variant terms
     (e.g., `SkillBank`, `skill-augmented`). Dropped extras appear in `stats.dropped_queries`.
   - **Step 2.3 — Bounded harness web supplement.** **First inspect `harvest` results and tier counts**; only run
     0–2 targeted harness web searches (e.g., `search_web` / WebSearch) for genuine blind spots such as freshly
     accepted CCF-A programs, OpenReview notices, or system nicknames not yet indexed. Collect arXiv IDs/DOIs.
   - **Step 2.4 — Resolve, enrich, cross-check DOIs & inspect.** Merge web findings back into the session (or verify
     and inspect shortlisted IDs in a single call). Passing `--enrich-ids` implies `--enrich`; passing `--verify-ids`
     implies `--verify-dois`. Trusted official DOIs with non-empty venues are auto-verified unless `--force-verify`
     is passed; `--compact` prints summary counts and only `mismatch`/`error` DOI checks; `--inspect-out` writes
     formatted abstracts atomically without extra round-trips:
     ```
     lit_search.py resolve --session <session_path> --arxiv-ids 2610.11858,2611.26256 --dois 10.1145/... --enrich --verify-dois --compact --inspect-out <tmp.md>
     ```
     Only for papers verified directly on official venue/publisher pages not yet indexed by any API, pass
     `--web-records <json|->` (requires `title`, `authors`, `year`, and `url` or `doi`; stamped
     `% verified_via: web_search`). Never invent references.
   - **Step 2.5 — Inspect & export.** If not already written via `resolve --inspect-out`, triage shortlisted IDs with
     `--format brief`, fetch full abstracts to a file with `--out` (avoiding stdout truncation), then export verified
     BibTeX:
     ```
     lit_search.py inspect --session <session_path> --ids P001,P004 --format brief
     lit_search.py inspect --session <session_path> --ids P001,P004 --format markdown --out <tmp.md>
     lit_search.py export-bib --session <session_path> --ids P001,P004 --out-bib <repo>/docs/ideation/vX/literature.bib --append --verify-dois
     ```
     `export-bib` picks the highest-authority provenance source (`openalex` > `crossref` > `arxiv` >
     `web_search`), omits any rejected mismatched DOI, and deduplicates keys and titles on `--append`.
3. **Verify.** `verify_bib.py --bib <bib> --require-provenance` (add `--online` when the network allows; it
   re-resolves DOIs/arXiv ids and rejects title mismatches).
4. **Gap → falsifiable idea.** Compare the closest works on framing, mechanism, benchmark assumptions, and failure
   modes. Write measurable RQs, and state what observation would show the idea does not work.
5. **Feasibility.** Check dataset/benchmark availability and licenses, baseline availability (for `third_party/`),
   and compute budget; optional probes store data under `artifacts/datasets/`. Set `feasibility_verdict` to `go`,
   `conditional`, or `no-go`; `no-go` cannot pass Gate 1, so pivot or stop.
