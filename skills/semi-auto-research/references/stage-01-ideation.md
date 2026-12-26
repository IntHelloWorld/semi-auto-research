# Stage 01: Ideation

**Output**: `docs/ideation/vX/idea.md` (frontmatter + sections from the template) and a verified
`docs/ideation/vX/literature.bib`. **Exit**: Gate 1.

1. **Scope.** Pin down the CS/SE subfield, target venue style, compute/data constraints, and `languages.docs`.
2. **Search literature (script-first subcommand pipeline).**
   Use `lit_search.py` subcommands so the script owns query compilation, multi-source merging, rate limiting,
   venue classification, session storage (in a temp directory outside the repo), and DOI cross-checking.
   - **Step 2.1 — Initial setup gate (mandatory).** Run `lit_search.py check` before any search (Stage 01 or
     standalone). Both an **OpenAlex API key** and a real **CrossRef Polite Pool `contact_email`** (not a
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
       "extra_queries": ["multi-agent failure attribution"],
       "year_from": 2025,
       "year_to": 2026,
       "arxiv_categories": ["cs.SE", "cs.AI", "cs.CL", "cs.MA", "cs.CR"],
       "venue_tiers": ["ccf_a", "top_ai", "preprint"],
       "extra_venues": [],
       "exclude_artifacts": true,
       "per_query_limit": 25
     }
     ```
     Run `lit_search.py harvest --plan - --format tsv`. It queries arXiv (date, relevance, and facet-scoped
     venue-comment sweeps) and OpenAlex concurrently, merges duplicates across sources without letting `YYYY-01-01`
     placeholder dates overwrite exact dates, filters repository replication packages/datasets by default, tags
     venues against `assets/venues.json` plus DOI patterns (`ccf_a`, `top_ai`, `accepted_main`,
     `accepted_workshop`, `accepted_other_track`, `under_review`, `preprint`, `artifact`), stores the full corpus
     in a temp `session.json`, and prints a compact TSV table (`P001`, ...) without full abstracts. Use
     `lit_search.py list --session <session_path> --tier ccf_a,top_ai --keyword <kw> --format tsv` to filter and
     slice the session without ad-hoc scripts.
     `extra_queries` supports explicit uppercase `AND`/`OR`/`ANDNOT` and parentheses on arXiv as well as plain
     keyword phrases.
   - **Step 2.3 — Bounded harness web supplement.** Review the compact table and coverage breakdown. Run
     only 2–4 targeted harness web searches (e.g., `search_web` / WebSearch) for blind spots such as freshly
     accepted CCF-A programs, OpenReview notices, or system nicknames not yet indexed. Collect arXiv IDs/DOIs.
   - **Step 2.4 — Resolve, enrich & cross-check DOIs.** Merge web findings back into the session, cross-enrich
     single-source records (`--enrich` fetches citations/DOIs from OpenAlex for arXiv-only rows and comments/dates
     from arXiv for OpenAlex-only rows), and verify DOIs via OpenAlex batch lookup with concurrent CrossRef Polite
     Pool fallback/empty-venue enrichment (self-referential `10.48550/arxiv.<same_eprint>` DOIs are verified without
     redundant HTTP calls; mismatched DOIs are stripped and flagged):
     ```
     lit_search.py resolve --session <session_path> --arxiv-ids 2610.11858,2611.26256 --dois 10.1145/... --enrich --verify-dois
     ```
     Only for papers verified directly on official venue/publisher pages not yet indexed by any API, pass
     `--web-records <json|->` (requires `title`, `authors`, `year`, and `url` or `doi`; stamped
     `% verified_via: web_search`). Never invent references.
   - **Step 2.5 — Inspect & export.** Fetch abstracts only for shortlisted IDs (use `--max-abstract-chars` to
     avoid oversized output), then export verified BibTeX:
     ```
     lit_search.py inspect --session <session_path> --ids P001,P004 --format markdown --max-abstract-chars 500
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
