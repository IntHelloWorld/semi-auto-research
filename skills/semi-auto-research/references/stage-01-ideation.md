# Stage 01: Ideation

**Output**: `docs/ideation/vX/idea.md` (frontmatter + sections from the template) and a verified
`docs/ideation/vX/literature.bib`. **Exit**: Gate 1.

1. **Scope.** Pin down the CS/SE subfield, target venue style, compute/data constraints, and `languages.docs`.
2. **Search literature.**
   `lit_search.py --query "<keywords>" --sources dblp,arxiv,openalex,crossref --limit 8 --out-bib <repo>/docs/ideation/vX/literature.bib --append`
   DBLP covers CS/SE venues; arXiv/OpenAlex/CrossRef cover preprints and DOIs. `--append` skips keys and titles
   already present. If the network is blocked, use the harness's search tools or the user's PDFs/BibTeX and add each
   entry with a comment directly above it (no blank line) plus a `doi`, `eprint`, or `url` field:
   `% verified_via: doi` (checked via DOI/publisher) or `% verified_via: user_provided`. Never invent references.
3. **Verify.** `verify_bib.py --bib <bib> --require-provenance` (add `--online` when the network allows; it
   re-resolves DOIs/arXiv ids and rejects title mismatches).
4. **Gap → falsifiable idea.** Compare the closest works on framing, mechanism, benchmark assumptions, and failure
   modes. Write measurable RQs, and state what observation would show the idea does not work.
5. **Feasibility.** Check dataset/benchmark availability and licenses, baseline availability (for `third_party/`),
   and compute budget; optional probes store data under `artifacts/datasets/`. Set `feasibility_verdict` to `go`,
   `conditional`, or `no-go`; `no-go` cannot pass Gate 1, so pivot or stop.
