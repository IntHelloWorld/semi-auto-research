# Literature Search Reference (`lit_search.py`)

This reference is self-contained for both **standalone literature searches** and **Stage 01 ideation**. You do not
need to read `lit_search.py`, `_lit_*.py`, or `assets/venues.json` before searching.

- **`lit_search.py check` is strictly read-only** — it never creates or modifies files or config. Run it directly
  as your first command.
- Sessions are stored in a temp directory outside the repository (`%TEMP%/semi-auto-research/lit_sessions/` or
  `/tmp/semi-auto-research/lit_sessions/`). Zero files are written into the repo unless you call `export-bib` or
  `inspect --out`.

## Mandatory Setup Gate

Both an **OpenAlex API key** and a real **CrossRef Polite Pool `contact_email`** (not a placeholder like
`example.org`) are required before running `harvest`.

```bash
python <skill_dir>/scripts/lit_search.py check
```

If `check` exits non-zero or `missing_requirements` is non-empty, **stop immediately** (do not bypass via arXiv-only
or web search) and ask the user to:
1. Create a free instant OpenAlex key at `https://openalex.org/settings/api` (\$1/day free budget, 30 req/s).
2. Provide a real contact email for CrossRef's Polite Pool.
3. Run: `python <skill_dir>/scripts/lit_search.py setup --openalex-key <KEY> --contact-email <EMAIL> --check`
   (saved outside any repo at `~/.config/semi-auto-research/config.json`; env overrides: `OPENALEX_API_KEY`,
   `SEMI_AUTO_RESEARCH_CONTACT_EMAIL`).

## Fast Recommended Workflow

1. **Gate check**: `lit_search.py check` (compact output with `ready_for_harvest` and remaining OpenAlex budget).
2. **Harvest**: pipe a Plan JSON via stdin (`--plan -`) with `--format tsv` (on Windows PowerShell use single-quoted
   here-strings `@' ... '@ | python ...`). `harvest` runs arXiv (default cap 3, single-year `relevance` sort) and
   OpenAlex (default cap 6, `select=` field projection, up to 4 concurrent requests) in parallel, filters repository
   artifacts, runs concurrent bi-directional auto-enrichment (batched arXiv `id_list` for OpenAlex-only hits +
   batched OpenAlex DOI lookup for arXiv-only hits), tags venues (including arXiv `comment` track refinement),
   saves `session.json`, and prints compact TSV (`id`, `date`, `tier`, `venue`, `cites`, `score`, `eprint`, `doi`,
   `title`, `warnings`; plus `extra_ccf_a_beyond_top` in the header when CCF-A rows fall beyond `--top 50`). For
   multi-round broad searches (additional sub-topics or year ranges), pass `--session <S> --append` to merge and
   deduplicate into the same session while preserving existing `local_id`s.
3. **Slice & targeted supplement (zero-overlap browsing)**: use `list --session <S> --tier ... --title-only --keyword-any ... --exclude-keyword ... --exclude-ids ... --exclude-non-arxiv-preprints --format tsv|brief`
   (or `--out <file>`) to slice without truncating stdout; `--format brief` prints 3-line abstract previews in one
   step, and `--exclude-ids` accepts inclusive ranges (e.g., `P001-P080,P087`) so you never re-read earlier batches.
   - For broad sequential screening, paginate with `--offset` / `--limit` and `--format brief` (mutually exclusive, zero overlap).
   - Avoid firing multiple overlapping keyword slices over the same full pool; combine tail topics into one `--keyword-any`
     union query with `--exclude-ids P001-P080` (or `--exclude-ids P001-P<prev_max>` after `harvest --append` to view only newly added papers).
   - Inspect `extra_ccf_a_beyond_top` IDs from the `harvest` header directly via `inspect --ids ... --format brief` instead of opening another full-corpus slice.
   **Inspect `harvest` results and tier counts first**;
   only run 0–2 targeted harness web searches if genuine blind spots remain (e.g., freshly accepted CCF-A programs
   or OpenReview notices not yet indexed). Avoid firing broad web searches while `harvest` is running.
4. **Resolve, inspect, export**:
   - `resolve --session <S> --arxiv-ids ... --dois ... --enrich --verify-dois --compact --inspect-out <tmp.md>`
     (`--enrich-ids` implies `--enrich`; `--verify-ids` implies `--verify-dois`; trusted official DOIs with
     non-empty venues and no conflicts are auto-verified unless `--force-verify` is set).
   - `inspect --session <S> --ids P001,P004,... --format brief` for fast 3-line triage (or pass `--inspect-format brief`
     directly to `resolve --inspect-out`).
   - `inspect --session <S> --ids P001,P004,... --format markdown --out <tmp.md>` (or `--max-abstract-chars 500`)
     for full abstracts without truncating stdout.
   - `export-bib --session <S> --ids P001,P004,... --out-bib <path/to/literature.bib> --append --verify-dois`

## Plan JSON Schema & Hard Limits

```json
{
  "topic": "agent skill fault localization and repair",
  "facets": {
    "target": ["agent skill", "agent skills", "SKILL.md", "skill library"],
    "actions": ["fault localization", "defect", "repair", "self-evolution"]
  },
  "extra_queries": [
    "agent AND skill AND (evolution OR repair OR localization)"
  ],
  "year_from": 2026,
  "year_to": 2026,
  "arxiv_categories": ["cs.SE", "cs.AI", "cs.CL", "cs.MA", "cs.CR"],
  "venue_tiers": ["ccf_a", "top_ai", "preprint"],
  "extra_venues": [],
  "exclude_artifacts": true,
  "arxiv_core_sorts": ["relevance"],
  "openalex_core_sorts": ["citations", "date"],
  "auto_enrich_arxiv": true,
  "auto_enrich_arxiv_limit": 80,
  "auto_enrich_openalex": true,
  "auto_enrich_openalex_limit": 80,
  "max_arxiv_queries": 3,
  "max_openalex_queries": 6,
  "per_query_limit": 30
}
```

Key limits and latency trade-offs:
- `facets`: at most **3 groups**, and only the **first 6 terms per group** are compiled. The arXiv `venue_comment`
  sweep uses `facet[0][:5]` + `facet[1][:6]` (or `facet[0][:5]` alone if `"broad_venue_sweep": true`).
- `extra_queries`: supports explicit uppercase `AND`/`OR`/`ANDNOT`, parentheses, and quoted phrases on arXiv as well
  as plain keyword phrases. **Recall tip**: alongside exact phrase facets, include at least **1 broad non-phrase
  `extra_query`** (e.g., `agent AND skill AND (evolution OR repair OR localization)`) to catch works using variant
  terminology such as `SkillBank` or `skill-augmented`. **Ordering tip**: list `extra_queries` from broadest to
  narrowest so `max_arxiv_queries` (default `3`) runs the broadest queries on serial arXiv while `max_openalex_queries`
  (default `6`) runs all finer-grained angles concurrently on OpenAlex.
- `max_arxiv_queries` / `max_openalex_queries`: decoupled defaults are **`3`** for arXiv (serial, 3.1s polite pause)
  and **`6`** for OpenAlex (concurrent, `select=` projection). `max_queries_per_source` still works as a shared
  fallback override if explicitly provided. Dropped extras are reported in `stats.dropped_queries` (and in the TSV
  header). Core queries are kept first, then `extra_queries` fill all remaining slots.
- `arxiv_core_sorts`: defaults to `["relevance"]` when `year_from == year_to`, else `["date", "relevance"]`. Each
  extra arXiv query adds ~3–9s because of the polite 3.1s rate-limit pause.
- `openalex_core_sorts`: defaults to `["citations", "date"]` (also accepts `"relevance"`). All OpenAlex requests use
  `select=` field projection to cut payload size by ~75–85%. Note that OpenAlex throttles queries with more than 5
  boolean operators to 2 req/s.
- `auto_enrich_arxiv` / `auto_enrich_openalex`: both default to `true` when both `arxiv` and `openalex` are enabled.
  `harvest` executes them **concurrently** in one phase (batched arXiv `id_list` up to `auto_enrich_arxiv_limit`,
  default `80`, for OpenAlex-only hits + batched OpenAlex DOI lookup up to `auto_enrich_openalex_limit`, default `80`,
  for arXiv-only hits). Disable individually with `--no-auto-enrich-arxiv` / `--no-auto-enrich-openalex`.
- `sources`: defaults to `["arxiv", "openalex"]`. `exclude_artifacts`: defaults to `true` (drops Zenodo/Figshare
  replication packages, datasets, software artifacts, and anonymous-only repo records).
- `per_query_limit`: defaults to `25`. For broad searches, prefer raising `per_query_limit` (e.g., `50–80`) before
  increasing `max_arxiv_queries`, since one larger arXiv page avoids repeated 3.1s polite rate-limit pauses.

## Built-in Venue Tiers (`assets/venues.json`)

No need to open `assets/venues.json` unless adding a custom venue via `extra_venues`.

- **`ccf_a`**:
  - **SE / PL**: ICSE, FSE (incl. PACMSE), ASE, ISSTA, CAV, OOPSLA, PLDI, POPL, TOPLAS, TSE, TOSEM
  - **AI / NLP**: NeurIPS, ICML, AAAI, IJCAI, ACL, CVPR, ICCV, TPAMI, JMLR, AIJ
  - **Security**: CCS, USENIX Security, IEEE S&P, NDSS, TIFS, TDSC
  - **Systems / Net**: SOSP, OSDI, ASPLOS, USENIX ATC, EuroSys, FAST, SIGCOMM, NSDI, SC
  - **DB / IR / HCI / MM / CG**: SIGMOD, VLDB, ICDE, TKDE, SIGIR, KDD, WWW, TOIS, CHI, UIST, ACM MM, SIGGRAPH
- **`top_ai`**: ICLR, EMNLP, COLM, TMLR, ECCV
- **`custom`**: any name/object passed in `extra_venues`
- **`other_peer_reviewed`**: matched peer-reviewed venues outside the lists above
- **`preprint`**: `arXiv` and other preprint servers (`under_review` comments tagged `review` in TSV)

Compact TSV `tier` column combines tier and status: `ccf_a:main`, `ccf_a:ws`, `ccf_a:other`, `top_ai:main`,
`other:main`, `preprint`, `review`, `artifact`. Redundant `10.48550/arxiv.<eprint>` DOIs are omitted when `eprint`
is already shown; `arXiv preprint` is shortened to `arXiv`.

## CLI Subcommand Quick Reference

| Subcommand | Key Flags |
| :--- | :--- |
| `check` | `[--openalex-api-key K] [--contact-email E] [--timeout S]` (read-only compact gate check) |
| `setup` | `[--openalex-key K] [--contact-email E] [--check]` (writes outside repo) |
| `harvest` | `--plan <file\|@path\|-> [--session S] [--append] [--top 50] [--format json\|tsv] [--out <file>] [--no-auto-enrich-arxiv] [--no-auto-enrich-openalex] [--timeout 20]` |
| `list` | `--session S [--tier ccf_a,top_ai] [--status accepted_main,preprint] [--min-score F] [--year-from Y] [--year-to Y] [--venue-year-from Y] [--venue-year-to Y] [--keyword SUBSTR] [--keyword-any A,B,C] [--keyword-fields title,abstract,comment,venue] [--title-only] [--exclude-keyword X,Y] [--exclude-ids P001-P080,P087] [--has-eprint] [--exclude-hosts zenodo,chemrxiv] [--exclude-non-arxiv-preprints] [--include-artifacts] [--sort-by score\|date\|citations] [--offset 0] [--limit 50] [--max-abstract-chars 0] [--format json\|tsv\|brief] [--out <file>]` |
| `resolve` | `[--session S] [--arxiv-ids ID1,ID2] [--dois D1,D2] [--web-records <json\|@path\|->] [--enrich] [--enrich-all] [--enrich-ids P001,...] [--verify-dois] [--verify-ids P001,...] [--force-verify] [--compact] [--inspect-ids P001,...] [--inspect-format json\|markdown\|brief] [--inspect-out <file>] [--max-abstract-chars 0]` |
| `inspect` | `--session S [--ids P001,...] [--top N] [--fields f1,f2] [--max-abstract-chars 0] [--format json\|markdown\|brief] [--out <file>]` |
| `export-bib` | `--session S --ids P001,... --out-bib <bib> [--append] [--verify-dois] [--force-verify]` |

Key scoping & compactness rules:
- `resolve --enrich` / `--verify-dois`: passing `--enrich-ids` implies `--enrich`; passing `--verify-ids` or
  `--force-verify` implies `--verify-dois` (no silent no-ops). When `--arxiv-ids`, `--dois`, or `--web-records` is
  passed (and `--enrich-ids` is omitted), `--enrich` only targets newly added/updated records. Pass `--enrich-all` to
  enrich every single-source record in the session.
- Smart DOI verification: DOIs returned directly by OpenAlex/CrossRef with a non-empty, non-preprint venue and no
  `doi_conflict` warning are auto-accepted as `official_trusted` without redundant HTTP checks (self-arXiv DOIs on
  dual-source records are likewise skipped as `arxiv_self_doi`). Non-arXiv publisher DOIs are never overwritten by
  `10.48550/arxiv.*`. Pass `--force-verify` to force re-checking via HTTP.
- `resolve --compact`: always returns `enriched_count`, `doi_checks_summary`, and `timing_breakdown` (`enrich`/`verify`/`total`),
  keeps only `mismatch`/`error` rows in `doi_checks`, omits `enriched_ids` if more than 20 IDs were enriched, and
  scopes `warnings` to target/added/updated IDs (reporting omitted session warnings in `other_warnings_count`).
- `resolve --inspect-out <file>`: writes formatted `markdown`/`brief`/`json` details atomically for `--inspect-ids`
  (falling back to `--verify-ids`, then `--enrich-ids`, then added/updated IDs) and attaches an `inspect` summary.
- `resolve --web-records`: only for papers verified directly on official venue/publisher pages not yet indexed by
  any API; requires `title`, `authors`, `year`, and `url` or `doi` (stamped `% verified_via: web_search`).
- `inspect --format brief`: 3-line triage block per paper (authors capped at 3 + `et al.`, abstract capped at 240
  chars unless `--max-abstract-chars` is set).
- `--out <file>` (supported on `harvest`, `list`, and `inspect`): writes formatted output atomically to `<file>`
  and prints only a compact JSON confirmation (`ok`, `format`, counts, `out_path`, `bytes`, `written`).
- `export-bib`: picks highest-authority provenance (`openalex` > `crossref` > `arxiv` > `web_search`), strips any
  rejected mismatched DOI, and deduplicates keys and titles on `--append`. Follow with
  `verify_bib.py --bib <bib> --require-provenance [--online]`.
