# semi-auto-research

A harness-agnostic, OS-agnostic Agent Skill for human-in-the-loop automated research in computer science and
software engineering. The skill lives in [`skills/semi-auto-research/`](skills/semi-auto-research/SKILL.md).

## What it enforces

- **Versioned, human-gated stages**: ideation → plan → experiments → paper. Each gate requires a validated
  contract, the previous gate, and a recorded user approval note.
- **No goalpost moving**: approved documents, Gate-3 results, and approved papers are hash-locked. Any edit is
  reported as drift and blocks every gate. Changes require a new version.
- **Circuit breakers**: plans declare machine-readable falsification rules. `register_run.py` evaluates them on
  every run; a falsified run halts further runs and gates until the user chooses to revise the plan or pivot the idea.
- **A tidy research repository**: six top-level directories. Heavy data and per-run outputs live in git-ignored
  `artifacts/`. Hygiene audits are `.gitignore`-aware.
- **Traceable papers**: citations come from a script-first `lit_search.py` subcommand pipeline (`check`, `setup`,
  `harvest`, `list`, `resolve`, `inspect`, `export-bib`) across parallel arXiv + OpenAlex, batch DOI lookup with
  CrossRef Polite Pool fallback/enrichment, and bounded harness web search—gated by mandatory local setup of both a
  free OpenAlex API key (`OPENALEX_API_KEY`) and a real contact email (`SEMI_AUTO_RESEARCH_CONTACT_EMAIL`) via
  `lit_search.py setup --check`, with built-in CCF-A/top-AI venue tagging (`assets/venues.json` + DOI inference),
  repository/artifact filtering, compact TSV views, temp-directory sessions, and DOI-title mismatch detection. All
  citations need provenance and a locator (re-verified online concurrently via OpenAlex/CrossRef/arXiv), and paper
  numbers come from registered runs through generated LaTeX macros.

```text
<repo>/  research_state.json  docs/{ideation,plans}/vN/  src/  third_party/
         experiments/plan_vN/  paper/vN/  artifacts/{datasets,plan_vN/<run_id>}/
```

## Install

Copy or symlink `skills/semi-auto-research/` into your harness's skills directory. Examples:
`.agents/skills/` (Antigravity and cross-tool), `~/.gemini/config/skills/`, `.claude/skills/`,
or `~/.codex/skills/`. Antigravity can also reference this repo's `skills/` folder from `.agents/skills.json`.
The scripts require only Python 3.9+ (standard library); Git is optional but recommended.

## Develop

```bash
python -m unittest discover -s tests -v
```
