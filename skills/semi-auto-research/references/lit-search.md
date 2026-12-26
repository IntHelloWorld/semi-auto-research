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

1. **Gate check**: `lit_search.py check`.
2. **Harvest**: pipe a Plan JSON via stdin (`--plan -`) with `--format tsv` (on Windows PowerShell use single-quoted
   here-strings `@' ... '@ | python ...`). `harvest` runs arXiv and OpenAlex in parallel, filters repository
   artifacts, runs one batched arXiv `id_list` call to recover acceptance comments and exact dates for OpenAlex-only
   hits, tags venues, saves `session.json`, and prints compact TSV (`id`, `date`, `tier`, `venue`, `cites`, `score`,
   `eprint`, `doi`, `title`, `warnings`).
3. **Slice & supplement**: use `list --session <S> --tier ... --keyword-any ... --exclude-non-arxiv-preprints --format tsv`
   to slice the session without dumping all rows. Run only 2–4 targeted harness web searches for blind spots (freshly
   accepted CCF-A programs, OpenReview notices, or branded system names).
4. **Resolve, inspect, export**:
   - `resolve --session <S> --arxiv-ids ... --dois ... --enrich --verify-dois --compact`
   - `inspect --session <S> --ids P001,P004,... --format brief` for fast 3-line triage.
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
  "max_queries_per_source": 5,
  "per_query_limit": 30
}
```

Key limits and latency trade-offs:
- `facets`: at most **3 groups**, and only the **first 6 terms per group** are compiled. The arXiv `venue_comment`
  sweep uses `facet[0][:5]` + `facet[1][:6]` (or `facet[0][:5]` alone if `"broad_venue_sweep": true`).
- `extra_queries`: supports explicit uppercase `AND`/`OR`/`ANDNOT`, parentheses, and quoted phrases on arXiv as well
  as plain keyword phrases. **Recall tip**: alongside exact phrase facets, include at least **1 broad non-phrase
  `extra_query`** (e.g., `agent AND skill AND (evolution OR repair OR localization)`) to catch works using variant
  terminology such as `SkillBank` or `skill-augmented`.
- `max_queries_per_source`: defaults to **`4`**. If compiled queries exceed this cap, core queries are kept plus at
  most 1 extra query; dropped extras are reported in `stats.dropped_queries` (and in the TSV header).
- `arxiv_core_sorts`: defaults to `["date", "relevance"]`. Each arXiv query adds ~3–9s because of the polite 3.1s
  rate-limit pause; set `["relevance"]` when `year_from == year_to` and `per_query_limit >= 40` to roughly halve
  arXiv wait time.
- `openalex_core_sorts`: defaults to `["citations", "date"]` (also accepts `"relevance"`). Note that OpenAlex
  throttles queries with more than 5 boolean operators to 2 req/s.
- `auto_enrich_arxiv`: defaults to `true` when both `arxiv` and `openalex` are enabled; performs a single batched
  arXiv `id_list` call (up to `auto_enrich_arxiv_limit`, default `80`, also detecting arXiv IDs from
  `10.48550/arxiv.<id>` DOIs) prioritized toward OpenAlex-only preprints, placeholder dates (`YYYY-01-01`), and
  high-citation papers. Disable with `"auto_enrich_arxiv": false` or `--no-auto-enrich-arxiv`.
- `sources`: defaults to `["arxiv", "openalex"]`. `exclude_artifacts`: defaults to `true` (drops Zenodo/Figshare
  replication packages, datasets, software artifacts, and anonymous-only repo records).
- `per_query_limit`: defaults to `25`.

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
| `check` | `[--openalex-api-key K] [--contact-email E] [--timeout S]` (read-only gate check) |
| `setup` | `[--openalex-key K] [--contact-email E] [--check]` (writes outside repo) |
| `harvest` | `--plan <file\|@path\|-> [--session S] [--top 60] [--format json\|tsv] [--no-auto-enrich-arxiv] [--timeout 20]` |
| `list` | `--session S [--tier ccf_a,top_ai] [--status accepted_main,preprint] [--min-score F] [--year-from Y] [--year-to Y] [--venue-year-from Y] [--venue-year-to Y] [--keyword SUBSTR] [--keyword-any A,B,C] [--has-eprint] [--exclude-hosts zenodo,chemrxiv] [--exclude-non-arxiv-preprints] [--include-artifacts] [--sort-by score\|date\|citations] [--offset 0] [--limit 60] [--format json\|tsv]` |
| `resolve` | `[--session S] [--arxiv-ids ID1,ID2] [--dois D1,D2] [--web-records <json\|@path\|->] [--enrich] [--enrich-all] [--enrich-ids P001,...] [--verify-dois] [--verify-ids P001,...] [--compact]` |
| `inspect` | `--session S [--ids P001,...] [--top N] [--fields f1,f2] [--max-abstract-chars 0] [--format json\|markdown\|brief] [--out <file>]` |
| `export-bib` | `--session S --ids P001,... --out-bib <bib> [--append] [--verify-dois]` |

Key scoping & compactness rules:
- `resolve --enrich`: when `--arxiv-ids`, `--dois`, or `--web-records` is passed (and `--enrich-ids` is omitted),
  only newly added/updated records are enriched by default. Pass `--enrich-all` to enrich every single-source
  record in the session.
- `resolve --compact`: always returns `enriched_count` and `doi_checks_summary`, keeps only `mismatch`/`error` rows
  in `doi_checks`, and omits `enriched_ids` if more than 20 IDs were enriched.
- `resolve --web-records`: only for papers verified directly on official venue/publisher pages not yet indexed by
  any API; requires `title`, `authors`, `year`, and `url` or `doi` (stamped `% verified_via: web_search`).
- `inspect --format brief`: 3-line triage block per paper (authors capped at 3 + `et al.`, abstract capped at 240
  chars unless `--max-abstract-chars` is set).
- `inspect --out <file>`: writes formatted `json`/`markdown`/`brief` output atomically to `<file>` and prints only a
  compact JSON confirmation (`ok`, `format`, `count`, `out_path`, `bytes`, `missing_ids`).
- `export-bib`: picks highest-authority provenance (`openalex` > `crossref` > `arxiv` > `web_search`), strips any
  rejected mismatched DOI, and deduplicates keys and titles on `--append`. Follow with
  `verify_bib.py --bib <bib> --require-provenance [--online]`.
