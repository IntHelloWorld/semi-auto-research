# Stage 01: Ideation

**Output**: `docs/ideation/vX/idea.md` (frontmatter + sections from the template) and a verified
`docs/ideation/vX/literature.bib`. **Exit**: Gate 1.

1. **Scope.** Pin down the CS/SE subfield, target venue style, compute/data constraints, and `languages.docs`.
2. **Search literature (three-source workflow).**
   - **arXiv API** (direct, no key required): search recent preprints, filter by category/year, inspect `summary` and
     `comment` (acceptance notices), or fetch exact IDs. For recent work, combine `--sort-by date` with `--year-from`.
     ```
     lit_search.py --query "<keywords>" --sources arxiv --arxiv-field title --arxiv-categories cs.SE,cs.AI --year-from 2026 --sort-by date --limit 20 --pages 2 --out-bib <repo>/docs/ideation/vX/literature.bib --append
     ```
   - **OpenAlex API** (direct, peer-reviewed venues, citation counts, abstracts, and free DOI lookups):
     ```
     lit_search.py --query "<keywords>" --sources openalex --openalex-field title_and_abstract --year-from 2026 --sort-by citations --limit 15 --out-bib <repo>/docs/ideation/vX/literature.bib --append
     ```
     Run `lit_search.py --check-openalex` before broad OpenAlex searches (or whenever `setup_hints` reports
     `needs_api_key: true` / anonymous HTTP 429). If unconfigured, **prompt the user** with clear setup instructions:
     create a free instant key at `https://openalex.org/settings/api` ($1/day free budget, 30 req/s), then either
     (a) share the key so you can save it locally via `lit_search.py --set-openalex-key <KEY>`
     (`~/.config/semi-auto-research/config.json`, never inside the repo), or (b) have the user set `OPENALEX_API_KEY`
     or run `lit_search.py --set-openalex-key` in their terminal.
   - **Harness Web Search** (e.g., `search_web` / WebSearch): complement both APIs for freshly accepted CCF-A/venue
     programs, OpenReview, ACL Anthology, and exploratory discovery.
   - **Close the verification loop.** Resolve papers found via web search into canonical API BibTeX with
     `lit_search.py --arxiv-ids 2610.11858,2611.26256 --out-bib ... --append` or
     `lit_search.py --dois 10.1145/... --out-bib ... --append` (OpenAlex single-DOI lookup costs 0 credits even
     without a key). Only for papers verified directly on official venue/publisher pages not yet indexed by
     arXiv/OpenAlex, add the entry with an adjacent comment directly above it (no blank line) plus a `doi`, `eprint`,
     or `url` field: `% verified_via: web_search`, `% verified_via: doi`, or `% verified_via: user_provided`.
     Never invent references. `--append` skips keys and titles already present.
3. **Verify.** `verify_bib.py --bib <bib> --require-provenance` (add `--online` when the network allows; it
   re-resolves DOIs/arXiv ids and rejects title mismatches).
4. **Gap → falsifiable idea.** Compare the closest works on framing, mechanism, benchmark assumptions, and failure
   modes. Write measurable RQs, and state what observation would show the idea does not work.
5. **Feasibility.** Check dataset/benchmark availability and licenses, baseline availability (for `third_party/`),
   and compute budget; optional probes store data under `artifacts/datasets/`. Set `feasibility_verdict` to `go`,
   `conditional`, or `no-go`; `no-go` cannot pass Gate 1, so pivot or stop.
