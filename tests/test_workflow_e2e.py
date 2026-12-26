"""End-to-end and regression tests for the semi-auto-research skill scripts."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "skills" / "semi-auto-research" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import _common  # noqa: E402
import _lit_corpus  # noqa: E402
import lit_search  # noqa: E402
import verify_bib  # noqa: E402

NOTE = ("--approval-note", "User: approved, go ahead.")


def run(name: str, *args: object) -> tuple[int, dict, str]:
    proc = subprocess.run([sys.executable, str(SCRIPTS / name), *map(str, args)],
                          capture_output=True, text=True, encoding="utf-8", check=False)
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError:
        payload = {}
    return proc.returncode, payload, proc.stdout + proc.stderr


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)


def idea(version: str = "v1", verdict: str = "go") -> str:
    return f"""---
version: {version}
status: draft
parent_version: none
domain: cs-se
target_venue: ICSE
research_questions:
  - "RQ1: Does fault-slice pruning improve APR patch correctness?"
feasibility_verdict: {verdict}
created_at: 2026-12-25T00:00:00Z
---

## Problem & Motivation
APR wastes budget on irrelevant patch candidates.

## Related Work & Gap
Prior work focuses on generation without slice filtering.

## Core Idea
Prune candidates with dynamic fault slices before running tests.

## Research Questions
- RQ1: Does pruning improve Top-1 correctness on Defects4J?

## Feasibility Check Verdict
Benchmarks and baselines run locally.
"""


def plan(version: str = "v1", parent: str = "none") -> str:
    return f"""---
version: {version}
idea_version: v1
status: draft
parent_version: {parent}
circuit_breakers:
  - "CB1: top1_acc < 0.60 @pilot,full"
created_at: 2026-12-25T00:00:00Z
---

## Research Questions & Experiment Matrix
RQ1 / H1 / Defects4J-lite / BaselineA / top1_acc / Wilcoxon.

## Hypotheses
H1: top1_acc >= 0.70.

## Falsification & Circuit-Breaker Criteria
CB1 halts when pilot top1_acc < 0.60.

## Method & System Design
Slice pruning in src/pruner.py.

## Datasets & Benchmarks
Defects4J-lite in artifacts/datasets/.

## Baselines
BaselineA in third_party/.

## Evaluation Metrics & Statistical Tests
top1_acc, alpha = 0.05, Holm correction.

## Execution Plan (Pilot to Full)
Pilot on 20 bugs, then full with 5 seeds.
"""


def analysis(plan_version: str, verdict: str = "supported") -> str:
    return f"""---
plan_version: {plan_version}
idea_version: v1
status: completed
hypothesis_verdict: {verdict}
---

## Run Summary
Pilot and full runs completed.

## Hypothesis Verification
H1 supported (0.82).

## Decision
Proceed to paper.
"""


BIB = """% verified_via: dblp | id: dblp-1
@inproceedings{smith2024repair,
  title = {Fast Fault Slice Pruning for Program Repair},
  author = {Alice Smith and Bob Lee},
  year = {2024},
  booktitle = {ICSE},
  doi = {10.1145/0000001},
}

% verified_via: arxiv | id: 2501.00001
@misc{zhang2025llm,
  title = {LLM Guided Patch Verification},
  author = {Wei Zhang},
  year = {2025},
  eprint = {2501.00001},
}
"""


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.repo = self.tmp / "repo"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def ok(self, name: str, *args: object) -> dict:
        rc, payload, out = run(name, *args)
        self.assertEqual(rc, 0, out)
        return payload

    def fail(self, name: str, *args: object, contains: str | None = None) -> dict:
        rc, payload, out = run(name, *args)
        self.assertNotEqual(rc, 0, out)
        if contains:
            self.assertIn(contains, out)
        return payload

    def init(self, *extra: object) -> dict:
        return self.ok("init_repo.py", "--root", self.repo, "--project-name", "Lab", *extra)

    def nv(self, *args: object) -> dict:
        return self.ok("new_version.py", "--root", self.repo, *args)

    def reg(self, run_id: str, kind: str = "pilot", status: str = "passed", metrics: dict | None = None,
            *extra: object) -> dict:
        args = ["--root", self.repo, "--run-id", run_id, "--kind", kind, "--status", status, *extra]
        if metrics is not None:
            args += ["--metrics-json", json.dumps(metrics)]
        return self.ok("register_run.py", *args)

    def gate1(self) -> None:
        write(self.repo / "docs/ideation/v1/idea.md", idea())
        write(self.repo / "docs/ideation/v1/literature.bib", BIB)
        self.nv("--stage", "ideation", "--approve-current", *NOTE)

    def gate2(self, version: str = "v1", parent: str = "none", reason: str = "Initial plan") -> None:
        self.nv("--stage", "plan", "--reason", reason)
        write(self.repo / f"docs/plans/{version}/plan.md", plan(version, parent))
        self.nv("--stage", "plan", "--approve-current", *NOTE)

    def state(self) -> dict:
        return json.loads((self.repo / "research_state.json").read_text(encoding="utf-8"))

    def results(self, plan_version: str) -> dict:
        return json.loads((self.repo / f"experiments/plan_{plan_version}/results.json").read_text(encoding="utf-8"))

    def audit_rules(self) -> set[str]:
        _, payload, _ = run("audit_hygiene.py", "--root", self.repo)
        return {v["rule"] for v in payload["violations"]}


class TestCore(Base):
    def test_init_layout_external_artifacts_and_gitignore_merge(self) -> None:
        ext = self.tmp / "external"
        res = self.init("--artifacts-root", ext, "--init-git")
        self.assertTrue(res["git_initialized"])
        self.assertTrue((ext / "datasets").is_dir())
        self.assertTrue(any(_common.ARTIFACTS_ENV in w for w in res["warnings"]))
        for rel in ("docs/ideation/v1/idea.md", "docs/plans", "src", "third_party", "experiments", "paper",
                    "README.md", ".gitignore", "research_state.json"):
            self.assertTrue((self.repo / rel).exists(), rel)
        self.ok("audit_hygiene.py", "--root", self.repo)
        self.fail("init_repo.py", "--root", self.repo, "--project-name", "Lab", contains="Already initialized")

        other = self.tmp / "other"
        write(other / ".gitignore", "custom_cache/\n")
        self.ok("init_repo.py", "--root", other, "--project-name", "Other")
        merged = (other / ".gitignore").read_text(encoding="utf-8")
        self.assertIn("custom_cache/", merged)
        self.assertIn("artifacts/", merged)

        os.environ[_common.ARTIFACTS_ENV] = str(self.tmp / "elsewhere")
        try:
            self.assertEqual(_common.resolve_artifacts_root(other, {}), (self.tmp / "elsewhere").resolve())
        finally:
            os.environ.pop(_common.ARTIFACTS_ENV)

    def test_parsers_placeholders_circuit_breakers_and_digests(self) -> None:
        meta, body = _common.parse_frontmatter("\ufeff---\r\nversion: v1\r\nstatus: draft\r\n---\r\n# Title\r\n")
        self.assertEqual((meta["version"], meta["status"]), ("v1", "draft"))
        self.assertIn("# Title", body)

        self.assertTrue(_common.has_placeholder_text("TODO: fill this in"))
        self.assertTrue(_common.has_placeholder_text("| <Target> |"))
        self.assertFalse(_common.has_placeholder_text("We mine TODO comments in code."))
        self.assertFalse(_common.has_placeholder_text("The parser returns Map<String> objects."))
        self.assertFalse(_common.has_placeholder_text("Use `<Target>` literally."))

        rules, errors = _common.parse_circuit_breakers(["CB1: top1_acc < 0.6 @pilot,full", "CB2: delta >= -0.02"])
        self.assertEqual((len(rules), errors), (2, []))
        self.assertEqual(rules[1]["kinds"], ["pilot", "full", "ablation"])
        self.assertEqual(_common.evaluate_circuit_breakers(rules, "pilot", {"top1_acc": 0.5, "delta": 0}),
                         (["CB1", "CB2"], []))
        self.assertEqual(_common.evaluate_circuit_breakers(rules, "debug", {}), ([], []))
        self.assertEqual(_common.evaluate_circuit_breakers(rules[:1], "full", {})[1], ["CB1 (top1_acc)"])
        self.assertEqual(len(_common.parse_circuit_breakers(["CB1: <Metric> < <Threshold>"])[1]), 1)
        self.assertEqual(len(_common.parse_circuit_breakers(["CB1: acc < 1 @nightly"])[1]), 1)

        doc = self.tmp / "doc.md"
        write(doc, "---\nversion: v1\nstatus: draft\n---\n\nBody text.\n")
        digest = _common.content_digest(doc)
        _common.update_frontmatter(doc, {"status": "approved", "supersedes_reason": "x"})
        self.assertEqual(_common.content_digest(doc), digest)
        doc.write_bytes(doc.read_bytes().replace(b"\n", b"\r\n"))
        self.assertEqual(_common.content_digest(doc), digest)
        _common.update_frontmatter(doc, {"version": "v2"})
        self.assertNotEqual(_common.content_digest(doc), digest)

    def test_literature_search_and_bib_verification(self) -> None:
        cfg_file = self.tmp / "user_config.json"
        old_cfg = os.environ.get(_common.USER_CONFIG_ENV)
        old_key = os.environ.pop(_common.OPENALEX_API_KEY_ENV, None)
        os.environ[_common.USER_CONFIG_ENV] = str(cfg_file)
        try:
            # Query builder & normalization checks
            self.assertEqual(
                lit_search._build_arxiv_query('"agent skill" repair', "title", ["cs.SE", "cs.AI"]),
                '(ti:"agent skill" AND ti:repair) AND (cat:cs.SE OR cat:cs.AI)',
            )
            self.assertEqual(lit_search._build_arxiv_query('ti:"skill"', "raw", []), 'ti:"skill"')
            oa_url = lit_search._build_openalex_url(
                "agent skill", "title_and_abstract", 2026, 2026, "ICSE", "citations", 2, 10, "key123"
            )
            self.assertIn("title_and_abstract.search:agent+skill", oa_url)
            self.assertIn("from_publication_date:2026-01-01", oa_url)
            self.assertIn("to_publication_date:2026-12-31", oa_url)
            self.assertIn("primary_location.source.display_name.search:ICSE", oa_url)
            self.assertIn("sort=cited_by_count:desc", oa_url)
            self.assertIn("page=2", oa_url)
            self.assertIn("api_key=key123", oa_url)
            self.assertEqual(lit_search._normalize_arxiv_id("https://arxiv.org/abs/2610.11858v2"), "2610.11858")
            self.assertEqual(lit_search._normalize_doi("https://doi.org/10.1145/12345"), "10.1145/12345")

            # OpenAlex key onboarding: unconfigured -> check -> set -> masked -> precedence
            chk_missing = self.fail("lit_search.py", "--check-openalex", contains="openalex.org/settings/api")
            self.assertTrue(chk_missing.get("needs_api_key"))
            self.assertFalse(chk_missing.get("configured"))

            raw_secret = "oa_test_secret_987654"
            set_res = self.ok("lit_search.py", "--set-openalex-key", raw_secret)
            self.assertEqual(set_res["masked_key"], "oa_t...7654")
            self.assertNotIn(raw_secret, json.dumps(set_res))
            self.assertEqual(_common.resolve_openalex_api_key()[1], "config")
            os.environ[_common.OPENALEX_API_KEY_ENV] = "env_secret_value_1234"
            self.assertEqual(_common.resolve_openalex_api_key()[1], "env")
            self.assertEqual(_common.resolve_openalex_api_key("cli_secret_value_5678"), ("cli_secret_value_5678", "cli"))
            os.environ.pop(_common.OPENALEX_API_KEY_ENV)

            fixture = self.tmp / "fixture.json"
            arxiv_xml_p1 = (
                '<?xml version="1.0"?>'
                '<feed xmlns="http://www.w3.org/2005/Atom" xmlns:arxiv="http://arxiv.org/schemas/atom">'
                "<entry>"
                "<id>http://arxiv.org/abs/2610.12345v2</id>"
                "<published>2026-10-08T00:00:00Z</published>"
                "<title>Neural Patch Filtering</title>"
                "<summary>Filters bad\n  patches quickly.</summary>"
                "<arxiv:comment>Accepted at ICSE 2027</arxiv:comment>"
                "<arxiv:doi>10.1145/999999</arxiv:doi>"
                '<category term="cs.SE"/>'
                "<author><name>Lin Chen</name></author>"
                "</entry>"
                "<entry>"
                "<id>http://arxiv.org/abs/2023.00001v1</id>"
                "<published>2023-05-01T00:00:00Z</published>"
                "<title>Old Paper Outside Filter</title>"
                "<summary>Too old.</summary>"
                "<author><name>Old Author</name></author>"
                "</entry>"
                "</feed>"
            )
            arxiv_id_xml = (
                '<?xml version="1.0"?>'
                '<feed xmlns="http://www.w3.org/2005/Atom" xmlns:arxiv="http://arxiv.org/schemas/atom">'
                "<entry>"
                "<id>http://arxiv.org/abs/2611.26256v1</id>"
                "<published>2026-11-19T00:00:00Z</published>"
                "<title>SkillBridge Repair</title>"
                "<summary>Cross-OS repair.</summary>"
                "<arxiv:comment>Accepted at ICSE 2027</arxiv:comment>"
                "<author><name>Anjie Xu</name></author>"
                "</entry>"
                "</feed>"
            )
            oa_work_1 = {
                "id": "https://openalex.org/W9",
                "display_name": "R&D 100% Cost_Model Study",
                "publication_year": 2026,
                "publication_date": "2026-04-12",
                "doi": "https://doi.org/10.1000/xyz",
                "type": "article",
                "cited_by_count": 42,
                "primary_location": {
                    "source": {"display_name": "IEEE TSE"},
                    "landing_page_url": "https://arxiv.org/abs/2604.00099v1",
                },
                "abstract_inverted_index": {"Fast": [0], "cost": [1], "model.": [2]},
                "authorships": [{"author": {"display_name": "Ana Lee"}}],
            }
            oa_work_doi = {
                "id": "https://openalex.org/W42",
                "display_name": "Conference Tool",
                "publication_year": 2026,
                "publication_date": "2026-06-01",
                "doi": "https://doi.org/10.1145/y",
                "type": "proceedings-article",
                "cited_by_count": 7,
                "primary_location": {"source": {"display_name": "ICSE"}},
                "abstract_inverted_index": {"Tool": [0], "paper.": [1]},
                "authorships": [{"author": {"display_name": "Bob Ray"}}],
            }
            write(fixture, json.dumps({
                "arxiv": [arxiv_xml_p1],
                "arxiv_ids": arxiv_id_xml,
                "openalex": {"results": [oa_work_1]},
                "dois": {"10.1145/y": oa_work_doi},
                "rate_limit": {"daily_budget_usd": 1.0, "daily_remaining_usd": 0.99},
            }))

            chk_ok = self.ok("lit_search.py", "--check-openalex", "--offline-fixture", fixture)
            self.assertTrue(chk_ok["configured"])
            self.assertEqual(chk_ok["masked_key"], "oa_t...7654")
            self.assertEqual(chk_ok["rate_limit"]["daily_remaining_usd"], 0.99)
            self.assertNotIn(raw_secret, json.dumps(chk_ok))

            out = self.tmp / "out.bib"
            res = self.ok(
                "lit_search.py", "--query", "patch", "--sources", "arxiv,openalex",
                "--year-from", "2026", "--offline-fixture", fixture, "--out-bib", out,
            )
            self.assertEqual(res["count"], 2)  # old 2023 arXiv entry filtered out
            self.assertTrue(res["openalex_key_configured"])
            arxiv_rec = next(r for r in res["results"] if r["source"] == "arxiv")
            self.assertEqual(arxiv_rec["comment"], "Accepted at ICSE 2027")
            self.assertEqual(arxiv_rec["summary"], "Filters bad patches quickly.")
            self.assertEqual(arxiv_rec["categories"], ["cs.SE"])
            self.assertEqual(arxiv_rec["published"], "2026-10-08")
            self.assertEqual(arxiv_rec["doi"], "10.1145/999999")
            oa_rec = next(r for r in res["results"] if r["source"] == "openalex")
            self.assertEqual(oa_rec["summary"], "Fast cost model.")
            self.assertEqual(oa_rec["cited_by_count"], 42)
            self.assertEqual(oa_rec["venue"], "IEEE TSE")
            self.assertEqual(oa_rec["eprint"], "2604.00099")
            text = out.read_text(encoding="utf-8")
            self.assertIn(r"title = {R\&D 100\% Cost\_Model Study}", text)
            self.assertIn("@article{lee2026", text)
            self.assertIn("eprint = {2610.12345}", text)
            self.ok("verify_bib.py", "--bib", out, "--require-provenance")

            # Exact arXiv ID and DOI lookup + deduplicated append
            res2 = self.ok(
                "lit_search.py", "--arxiv-ids", "2611.26256", "--dois", "10.1145/y",
                "--offline-fixture", fixture, "--out-bib", out, "--append",
            )
            self.assertEqual(res2["count"], 2)
            self.assertIn("@inproceedings{ray2026conference", out.read_text(encoding="utf-8"))
            res_dup = self.ok(
                "lit_search.py", "--dois", "10.1145/y",
                "--offline-fixture", fixture, "--out-bib", out, "--append",
            )
            self.assertEqual(res_dup["count"], 0)
            self.ok("verify_bib.py", "--bib", out, "--require-provenance")

            # Unconfigured OpenAlex 429 emits structured setup hint
            cfg_file.unlink()
            f429 = self.tmp / "f429.json"
            write(f429, json.dumps({"errors": {"openalex_429": True}}))
            res429 = self.fail("lit_search.py", "--query", "x", "--sources", "openalex", "--offline-fixture", f429)
            self.assertFalse(res429["openalex_key_configured"])
            self.assertEqual(res429["setup_hints"][0]["setup_url"], _common.OPENALEX_SETUP_URL)
            self.assertTrue(res429["setup_hints"][0]["needs_api_key"])

            used: set[str] = set()
            keys = [lit_search._make_key(["Alice Smith"], "2024", "Fault Repair", used) for _ in range(30)]
            self.assertEqual(len(set(keys)), 30)
            self.assertTrue(all(k.isalnum() for k in keys))

            bad_cases = {
                "unverified": ("@article{a1, title={T}, author={A}, year={2024}, doi={1}}\n", "verified_via"),
                "blank_gap": ("% verified_via: openalex\n\n@article{a2, title={T}, author={A}, year={2024}, doi={1}}\n",
                              "adjacent"),
                "duplicate": ("% verified_via: doi\n@article{k, title={A}, author={B}, year={1}, doi={1}}\n"
                              "% verified_via: doi\n@article{k, title={C}, author={D}, year={2}, doi={2}}\n", "Duplicate"),
                "no_locator": ("% verified_via: web_search\n@article{a3, title={T}, author={A}, year={2024}}\n", "locator"),
            }
            for name, (content, needle) in bad_cases.items():
                path = self.tmp / f"{name}.bib"
                write(path, content)
                self.fail("verify_bib.py", "--bib", path, "--require-provenance", contains=needle)

            web_bib = self.tmp / "web.bib"
            write(web_bib, "% verified_via: web_search\n@inproceedings{w1, title={T}, author={A}, year={2026}, url={https://example.org/p}}\n")
            self.ok("verify_bib.py", "--bib", web_bib, "--require-provenance")
            legacy_bib = self.tmp / "legacy.bib"
            write(legacy_bib, "% verified_via: dblp\n@article{d1, title={T}, author={A}, year={2024}, doi={10.1/x}}\n"
                              "% verified_via: crossref\n@article{c1, title={U}, author={B}, year={2024}, doi={10.1/y}}\n")
            self.ok("verify_bib.py", "--bib", legacy_bib, "--require-provenance")
            user_bib = self.tmp / "user.bib"
            write(user_bib, "% verified_via: user_provided\n@book{b1, title={T}, author={A}, year={2020}}\n")
            self.ok("verify_bib.py", "--bib", user_bib, "--require-provenance")

            # _fetch_doi_title prefers OpenAlex and falls back to CrossRef
            calls: list[str] = []
            orig_http = verify_bib.http_get
            try:
                def fake_oa_ok(url: str, timeout: int, accept: str = "application/json", headers: dict | None = None) -> str:
                    calls.append(url)
                    return json.dumps({"display_name": "OA Title"})
                verify_bib.http_get = fake_oa_ok
                self.assertEqual(verify_bib._fetch_doi_title("10.1145/123", 5), "OA Title")
                self.assertIn("api.openalex.org", calls[0])

                calls.clear()
                def fake_oa_fail(url: str, timeout: int, accept: str = "application/json", headers: dict | None = None) -> str:
                    calls.append(url)
                    if "openalex.org" in url:
                        raise OSError("oa down")
                    return json.dumps({"message": {"title": ["CR Fallback Title"]}})
                verify_bib.http_get = fake_oa_fail
                self.assertEqual(verify_bib._fetch_doi_title("10.1145/123", 5), "CR Fallback Title")
                self.assertEqual(len(calls), 2)
                self.assertIn("api.openalex.org", calls[0])
                self.assertIn("api.crossref.org", calls[1])
            finally:
                verify_bib.http_get = orig_http

            good = self.tmp / "good.bib"
            write(good, BIB)
            original = verify_bib._fetch_remote_title
            try:
                verify_bib._fetch_remote_title = lambda fields, timeout: (fields["title"], "doi:x")
                self.assertTrue(verify_bib.verify_bib_file(good, online=True)["ok"])
                verify_bib._fetch_remote_title = lambda fields, timeout: ("A Totally Different Paper", "doi:x")
                res = verify_bib.verify_bib_file(good, online=True)
                self.assertFalse(res["ok"])
                self.assertIn("does not match", res["errors"][0])

                def offline(fields: dict, timeout: int) -> tuple:
                    raise OSError("offline")
                verify_bib._fetch_remote_title = offline
                res = verify_bib.verify_bib_file(good, online=True)
                self.assertTrue(res["ok"])
                self.assertIn("online check failed", res["warnings"][0])
            finally:
                verify_bib._fetch_remote_title = original
        finally:
            if old_cfg is None:
                os.environ.pop(_common.USER_CONFIG_ENV, None)
            else:
                os.environ[_common.USER_CONFIG_ENV] = old_cfg
            if old_key is not None:
                os.environ[_common.OPENALEX_API_KEY_ENV] = old_key

    def test_lit_search_subcommand_pipeline(self) -> None:
        cfg_file = self.tmp / "pipeline_config.json"
        session_dir = self.tmp / "lit_sessions"
        cwd_dir = self.tmp / "clean_cwd"
        cwd_dir.mkdir()
        old_cfg = os.environ.get(_common.USER_CONFIG_ENV)
        old_key = os.environ.pop(_common.OPENALEX_API_KEY_ENV, None)
        old_email = os.environ.pop(_common.CONTACT_EMAIL_ENV, None)
        old_mailto = os.environ.pop(_common.CROSSREF_MAILTO_ENV, None)
        old_sdir = os.environ.get(lit_search._SESSION_DIR_ENV)
        os.environ[_common.USER_CONFIG_ENV] = str(cfg_file)
        os.environ[lit_search._SESSION_DIR_ENV] = str(session_dir)

        def run_stdin(stdin_text: str, *args: object) -> tuple[int, dict, str]:
            proc = subprocess.run(
                [sys.executable, str(SCRIPTS / "lit_search.py"), *map(str, args)],
                input=stdin_text, cwd=str(cwd_dir),
                capture_output=True, text=True, encoding="utf-8", check=False,
            )
            try:
                payload = json.loads(proc.stdout)
            except json.JSONDecodeError:
                payload = {}
            return proc.returncode, payload, proc.stdout + proc.stderr

        try:
            # 1. Venue registry has no dblp_streams and classification state machine works
            raw_venues = json.loads((SCRIPTS.parent / "assets" / "venues.json").read_text(encoding="utf-8"))
            self.assertFalse(any("dblp_streams" in v for v in raw_venues["venues"]))

            catalog = lit_search._load_venue_catalog(["EACL"])
            cases = [
                ("Accepted at ICSE 2027", "ccf_a", "accepted_main", "ICSE 2027"),
                ("Accepted at NIER@ICSE 2027", "ccf_a", "accepted_other_track", "ICSE 2027"),
                ("Accepted at AGENT 2027 (ICSE Workshop). This work has been submitted to the IEEE for possible publication.",
                 "ccf_a", "accepted_workshop", "ICSE 2027"),
                ("Submitted to NeurIPS 2026", "preprint", "under_review", "arXiv preprint"),
                ("Under review in IEEE S&P 2027", "preprint", "under_review", "arXiv preprint"),
                ("Accepted at AAAI-27 main track", "ccf_a", "accepted_main", "AAAI 2027"),
                ("Accepted to Findings of EACL 2027", "custom", "accepted_other_track", "EACL 2027"),
                ("12 pages, 4 figures, preprint.", "preprint", "preprint", "arXiv preprint"),
            ]
            for comment, exp_tier, exp_status, exp_canon in cases:
                rec = lit_search._classify_venue(
                    lit_search._rec("arxiv", "2612.00001", "misc", "Sample Title", ["A B"], "2026",
                                    "arXiv preprint", eprint="2612.00001", comment=comment),
                    catalog,
                )
                self.assertEqual(
                    (rec["venue_tier"], rec["venue_status"], rec["canonical_venue"]),
                    (exp_tier, exp_status, exp_canon),
                    f"Mismatch for comment: {comment!r}",
                )
            # Without extra_venues, EACL must NOT match ACL (ccf_a)
            default_cat = lit_search._load_venue_catalog()
            eacl_rec = lit_search._classify_venue(
                lit_search._rec("arxiv", "2612.00002", "misc", "Sample", ["A B"], "2026",
                                "arXiv preprint", eprint="2612.00002", comment="Accepted to Findings of EACL 2027"),
                default_cat,
            )
            self.assertNotEqual(eacl_rec["venue_tier"], "ccf_a")

            # CrossRef Polite Pool URL helper appends mailto
            cr_url = lit_search._build_crossref_doi_url("10.1145/x", "researcher@university.edu")
            self.assertIn("mailto=researcher%40university.edu", cr_url)

            # 2. Build offline fixture covering arXiv, OpenAlex, CrossRef, and mismatched DOI
            fixture = self.tmp / "pipeline_fixture.json"
            arxiv_xml = (
                '<?xml version="1.0"?>'
                '<feed xmlns="http://www.w3.org/2005/Atom" xmlns:arxiv="http://arxiv.org/schemas/atom">'
                "<entry>"
                "<id>http://arxiv.org/abs/2611.26256v1</id>"
                "<published>2026-11-19T00:00:00Z</published>"
                "<title>SkillBridge: Cost-Aware Diagnosis and Repair of Cross-OS Compatibility Defects in Agent Skills</title>"
                "<summary>Full arXiv abstract for SkillBridge.</summary>"
                "<arxiv:comment>Accepted at ICSE 2027</arxiv:comment>"
                '<category term="cs.SE"/>'
                "<author><name>Anjie Xu</name></author>"
                "</entry>"
                "<entry>"
                "<id>http://arxiv.org/abs/2610.11858v1</id>"
                "<published>2026-10-08T00:00:00Z</published>"
                "<title>Trajectory-Guided Fault Localization for Agent Skill Evolution</title>"
                "<summary>SkillMorph compares failure and success trajectories.</summary>"
                "<arxiv:doi>10.1145/3797113</arxiv:doi>"
                '<category term="cs.SE"/>'
                "<author><name>Yu Ge</name></author>"
                "</entry>"
                "<entry>"
                "<id>http://arxiv.org/abs/2612.11838v1</id>"
                "<published>2026-12-06T00:00:00Z</published>"
                "<title>Right Tool Wrong Task</title>"
                "<summary>Security screening for agent skills.</summary>"
                "<arxiv:comment>Under review in IEEE S&amp;P 2027</arxiv:comment>"
                '<category term="cs.CR"/>'
                "<author><name>Ismail Hossain</name></author>"
                "</entry>"
                "</feed>"
            )
            oa_json = {"results": [
                {
                    "id": "https://openalex.org/W100",
                    "display_name": "SkillBridge: Cost-Aware Diagnosis and Repair of Cross-OS Compatibility Defects in Agent Skills",
                    "publication_year": 2027,
                    "publication_date": "2027-01-10",
                    "doi": "https://doi.org/10.1145/skillbridge",
                    "type": "proceedings-article",
                    "cited_by_count": 19,
                    "primary_location": {"source": {"display_name": "International Conference on Software Engineering"}},
                    "authorships": [{"author": {"display_name": "Anjie Xu"}}],
                },
                {
                    "id": "https://openalex.org/W7166683690",
                    "display_name": "Spectrum-Based Failure Attribution for Multi-agent Systems",
                    "publication_year": 2026,
                    "publication_date": "2026-06-30",
                    "doi": "https://doi.org/10.1145/3797113",
                    "type": "article",
                    "cited_by_count": 67,
                    "primary_location": {"source": {"display_name": "Proceedings of the ACM on Software Engineering"}},
                    "authorships": [{"author": {"display_name": "Yu Ge"}}],
                },
            ]}
            oa_dois = {
                "10.1145/3797113": {
                    "id": "https://openalex.org/W7166683690",
                    "display_name": "Spectrum-Based Failure Attribution for Multi-agent Systems",
                    "publication_year": 2026,
                    "publication_date": "2026-06-30",
                    "doi": "https://doi.org/10.1145/3797113",
                    "type": "article",
                    "cited_by_count": 67,
                    "primary_location": {"source": {"display_name": "Proceedings of the ACM on Software Engineering"}},
                    "authorships": [{"author": {"display_name": "Yu Ge"}}],
                },
            }
            cr_dois = {
                "10.1145/crfallback": {
                    "message": {
                        "DOI": "10.1145/crfallback",
                        "title": ["CrossRef Only Verified Paper"],
                        "author": [{"given": "Ada", "family": "Lovelace"}],
                        "published-print": {"date-parts": [[2026, 5]]},
                        "container-title": ["Proceedings of the ACM on Software Engineering"],
                        "type": "journal-article",
                        "URL": "https://doi.org/10.1145/crfallback",
                        "abstract": "<jats:p>Abstract via CrossRef.</jats:p>",
                    }
                }
            }
            write(fixture, json.dumps({
                "arxiv": [arxiv_xml],
                "openalex": [oa_json],
                "dois": oa_dois,
                "crossref_dois": cr_dois,
                "rate_limit": {"daily_remaining_usd": 1.0},
            }))

            plan_json = json.dumps({
                "topic": "agent skill defect repair",
                "facets": {
                    "target": ["agent skill", "agent skills"],
                    "actions": ["defect", "repair", "fault localization"],
                },
                "extra_queries": ["multi-agent failure attribution"],
                "year_from": 2025,
                "year_to": 2027,
                "arxiv_categories": ["cs.SE", "cs.CR"],
                "venue_tiers": ["ccf_a", "top_ai", "preprint"],
                "per_query_limit": 10,
            })

            # 3. Combined initial gate: neither configured -> check & harvest both block
            chk_none = self.fail("lit_search.py", "check", "--offline-fixture", fixture, contains="contact_email")
            self.assertEqual(chk_none["missing_requirements"], ["openalex_api_key", "contact_email"])
            self.assertEqual(chk_none["openalex_key_source"], "none")
            blocked_none = self.fail("lit_search.py", "harvest", "--plan", "-", "--offline-fixture", fixture,
                                     contains="setup_incomplete")
            self.assertEqual(blocked_none["gate_blocked"], "setup_incomplete")
            self.assertEqual(blocked_none["missing_requirements"], ["openalex_api_key", "contact_email"])
            self.assertFalse(session_dir.exists())

            # Invalid and placeholder contact emails rejected by setup
            self.fail("lit_search.py", "setup", "--contact-email", "not-an-email", contains="Invalid")
            self.fail("lit_search.py", "setup", "--contact-email", "user@example.org", contains="placeholder")

            # Only OpenAlex configured -> check & harvest STILL blocked on contact_email
            setup_oa = self.ok("lit_search.py", "setup", "--openalex-key", "oa_pipe_secret_12345")
            self.assertEqual(setup_oa["masked_key"], "oa_p...2345")
            self.assertFalse(setup_oa["ready_for_harvest"])
            self.assertEqual(setup_oa["missing_requirements"], ["contact_email"])
            chk_half = self.fail("lit_search.py", "check", "--offline-fixture", fixture, contains="contact_email")
            self.assertEqual(chk_half["missing_requirements"], ["contact_email"])
            blocked_half = self.fail("lit_search.py", "harvest", "--plan", "-", "--offline-fixture", fixture,
                                     contains="setup_incomplete")
            self.assertEqual(blocked_half["missing_requirements"], ["contact_email"])

            # 4. Combined setup completes both requirements
            setup_both = self.ok("lit_search.py", "setup", "--openalex-key", "oa_pipe_secret_12345",
                                 "--contact-email", "researcher@university.edu")
            self.assertTrue(setup_both["ready_for_harvest"])
            self.assertTrue(setup_both["contact_email_configured"])
            chk_res = self.ok("lit_search.py", "check", "--offline-fixture", fixture)
            self.assertTrue(chk_res["ready_for_harvest"])
            self.assertEqual(chk_res["contact_email"], "researcher@university.edu")

            # 5. DBLP is removed and rejected cleanly
            dblp_plan = json.dumps({"topic": "dblp test", "sources": ["dblp"], "queries": ["skill"]})
            rc_dblp, _, dblp_out = run_stdin(dblp_plan, "harvest", "--plan", "-", "--offline-fixture", fixture)
            self.assertNotEqual(rc_dblp, 0, dblp_out)
            self.assertIn("Unsupported source", dblp_out)

            # 6. Harvest via stdin plan; verify temp session and compact stdout
            rc, h_res, h_out = run_stdin(plan_json, "harvest", "--plan", "-", "--offline-fixture", fixture, "--top", "10")
            self.assertEqual(rc, 0, h_out)
            sess_path = Path(h_res["session_path"])
            self.assertTrue(sess_path.is_file())
            self.assertTrue(_common.is_under(sess_path, session_dir))
            self.assertEqual(list(cwd_dir.iterdir()), [])  # zero pollution in CWD
            self.assertEqual(set(h_res["stats"]["per_source_hits"].keys()), {"arxiv", "openalex"})

            # 4 distinct papers: SkillBridge (merged from arxiv+openalex), SkillMorph, FAMAS (NOT merged!), Right Tool
            self.assertEqual(h_res["total_candidates"], 4, json.dumps(h_res["candidates"], indent=2))
            for row in h_res["candidates"]:
                self.assertNotIn("summary", row)
                self.assertNotIn("bibtex", row)

            sb = next(r for r in h_res["candidates"] if "SkillBridge" in r["title"])
            self.assertEqual(set(sb["sources"]), {"arxiv", "openalex"})
            self.assertEqual(sb["venue_tier"], "ccf_a")
            self.assertEqual(sb["venue_status"], "accepted_main")
            self.assertEqual(sb["cited_by_count"], 19)

            rt = next(r for r in h_res["candidates"] if "Right Tool" in r["title"])
            self.assertEqual(rt["venue_tier"], "preprint")
            self.assertEqual(rt["venue_status"], "under_review")

            sm = next(r for r in h_res["candidates"] if "Trajectory-Guided" in r["title"])
            famas = next(r for r in h_res["candidates"] if "Spectrum-Based" in r["title"])
            self.assertNotEqual(sm["local_id"], famas["local_id"])

            # 7. Resolve CrossRef fallback DOI + web record + verify DOIs (catches SkillMorph mismatch)
            web_file = self.tmp / "web_records.json"
            write(web_file, json.dumps([{
                "title": "Official Venue Web Paper",
                "authors": ["Grace Hopper"],
                "year": "2026",
                "venue": "ICSE 2026",
                "url": "https://example.org/icse26/paper",
            }]))
            res_out = self.ok(
                "lit_search.py", "resolve", "--session", sess_path,
                "--dois", "10.1145/crfallback",
                "--web-records", web_file,
                "--verify-dois",
                "--offline-fixture", fixture,
            )
            self.assertEqual(res_out["total_candidates"], 6)
            self.assertEqual(len(res_out["added_ids"]), 2)
            sm_check = next(c for c in res_out["doi_checks"] if c["local_id"] == sm["local_id"])
            self.assertEqual(sm_check["status"], "mismatch")

            # 8. Selective inspect returns full abstract and rejected_doi
            ins = self.ok("lit_search.py", "inspect", "--session", sess_path, "--ids", f"{sb['local_id']},{sm['local_id']}")
            self.assertEqual(ins["count"], 2)
            ins_sb = next(it for it in ins["items"] if it["local_id"] == sb["local_id"])
            ins_sm = next(it for it in ins["items"] if it["local_id"] == sm["local_id"])
            self.assertEqual(ins_sb["summary"], "Full arXiv abstract for SkillBridge.")
            self.assertEqual(ins_sm["doi"], "")
            self.assertEqual(ins_sm["rejected_doi"], "10.1145/3797113")

            rc_md, _, md_out = run("lit_search.py", "inspect", "--session", sess_path, "--ids", sb["local_id"], "--format", "markdown")
            self.assertEqual(rc_md, 0, md_out)
            self.assertIn("Full arXiv abstract for SkillBridge.", md_out)

            # 9. Export BibTeX strips mismatched DOI and passes verify_bib.py
            bib_out = self.tmp / "exported.bib"
            export_ids = ",".join([sb["local_id"], sm["local_id"], *res_out["added_ids"]])
            exp = self.ok("lit_search.py", "export-bib", "--session", sess_path, "--ids", export_ids, "--out-bib", bib_out)
            self.assertEqual(exp["exported_count"], 4)
            bib_text = bib_out.read_text(encoding="utf-8")
            self.assertNotIn("10.1145/3797113", bib_text)
            self.assertIn("10.1145/crfallback", bib_text)
            self.assertIn("% verified_via: openalex", bib_text)
            self.assertIn("% verified_via: crossref", bib_text)
            self.assertIn("% verified_via: web_search", bib_text)
            self.ok("verify_bib.py", "--bib", bib_out, "--require-provenance")
            exp_dup = self.ok("lit_search.py", "export-bib", "--session", sess_path, "--ids", sb["local_id"],
                              "--out-bib", bib_out, "--append")
            self.assertEqual((exp_dup["exported_count"], exp_dup["skipped_duplicates"]), (0, 1))
        finally:
            if old_cfg is None:
                os.environ.pop(_common.USER_CONFIG_ENV, None)
            else:
                os.environ[_common.USER_CONFIG_ENV] = old_cfg
            if old_key is not None:
                os.environ[_common.OPENALEX_API_KEY_ENV] = old_key
            if old_email is not None:
                os.environ[_common.CONTACT_EMAIL_ENV] = old_email
            if old_mailto is not None:
                os.environ[_common.CROSSREF_MAILTO_ENV] = old_mailto
            if old_sdir is None:
                os.environ.pop(lit_search._SESSION_DIR_ENV, None)
            else:
                os.environ[lit_search._SESSION_DIR_ENV] = old_sdir

    def test_lit_search_quality_and_efficiency_regressions(self) -> None:
        cfg_file = self.tmp / "reg_config.json"
        session_dir = self.tmp / "reg_sessions"
        old_cfg = os.environ.get(_common.USER_CONFIG_ENV)
        old_key = os.environ.pop(_common.OPENALEX_API_KEY_ENV, None)
        old_email = os.environ.pop(_common.CONTACT_EMAIL_ENV, None)
        old_mailto = os.environ.pop(_common.CROSSREF_MAILTO_ENV, None)
        old_sdir = os.environ.get(lit_search._SESSION_DIR_ENV)
        os.environ[_common.USER_CONFIG_ENV] = str(cfg_file)
        os.environ[lit_search._SESSION_DIR_ENV] = str(session_dir)
        try:
            catalog = lit_search._load_venue_catalog()

            # 1. Preprint/repository and artifact classification
            for repo_venue in ("SSRN Electronic Journal", "Figshare", "Preprints.org", "ChemRxiv"):
                rec = lit_search._classify_venue(
                    lit_search._rec("openalex", "W1", "misc", "Actual Survey Paper", ["Alice Lee"], "2026",
                                    repo_venue, source_type="repository"),
                    catalog,
                )
                self.assertEqual((rec["venue_tier"], rec["venue_status"]), ("preprint", "preprint"), repo_venue)
            art = lit_search._classify_venue(
                lit_search._rec("openalex", "W2", "inproceedings",
                                "Replication package of Skill Maintenance Study",
                                ["Anonymous Authors Anonymous Authors"], "2026",
                                "Zenodo (CERN European Organization for Nuclear Research)",
                                doi="10.5281/zenodo.25584216", work_type="conference-paper", source_type="repository"),
                catalog,
            )
            self.assertEqual(art["authors"], [])
            self.assertEqual((art["venue_tier"], art["venue_status"]), ("preprint", "artifact"))

            # 2. Venue aliases, DOI inference, plural tracks, and SEIS
            acl_rec = lit_search._classify_venue(
                lit_search._rec("openalex", "W3", "inproceedings", "SAGE Skill Library",
                                ["Association for Computational Linguistics 2026", "Lin Lee Cheong"],
                                "2026", "Proceedings of the conference - Association for Computational Linguistics. Meeting",
                                doi="10.18653/v1/2026.acl-long.69", work_type="conference-paper"),
                catalog,
            )
            self.assertEqual((acl_rec["venue_tier"], acl_rec["venue_status"], acl_rec["canonical_venue"], acl_rec["venue_year"]),
                             ("ccf_a", "accepted_main", "ACL 2026", "2026"))
            self.assertEqual(acl_rec["authors"], ["Lin Lee Cheong"])

            mm_rec = lit_search._classify_venue(
                lit_search._rec("openalex", "W4", "inproceedings", "SPyCE", ["Ru Zhang"], "2026",
                                "ACM International Conference on Multimedia (ACM MM)"),
                catalog,
            )
            self.assertEqual((mm_rec["venue_tier"], mm_rec["venue_status"], mm_rec["canonical_venue"]),
                             ("ccf_a", "accepted_main", "ACM MM 2026"))

            for comment, exp_tier, exp_status in (
                ("Accepted to EMNLP 2026 System Demonstrations.", "top_ai", "accepted_other_track"),
                ("Accepted to AgenticAI4HPC 2026 (SC26 Workshops). 10 pages", "other_peer_reviewed", "accepted_workshop"),
                ("Accepted at the ICSE 2027 Software Engineering in Society (SEIS) track.", "ccf_a", "accepted_other_track"),
            ):
                rec = lit_search._classify_venue(
                    lit_search._rec("arxiv", "2612.1", "misc", "Track Test", ["A B"], "2026",
                                    "arXiv preprint", eprint="2612.11111", comment=comment),
                    catalog,
                )
                self.assertEqual((rec["venue_tier"], rec["venue_status"]), (exp_tier, exp_status), comment)

            # 3. Placeholder date never overwrites exact date, and exact date replaces placeholder
            a_rec = {"source": "arxiv", "id": "2605.18401", "sources": ["arxiv"], "source_ids": {"arxiv": "2605.18401"},
                     "venue": "arXiv preprint", "entry_type": "misc", "authors": ["Hongyi Liu"],
                     "summary": "Abs", "comment": "", "categories": ["cs.SE"], "eprint": "2605.18401",
                     "published": "2026-05-18", "year": "2026", "doi": "", "url": "", "warnings": [], "rejected_doi": ""}
            oa_inc = lit_search._rec("openalex", "W99", "inproceedings", "SkillsVote", ["Hongyi Liu"], "2026",
                                     "EMNLP", doi="10.18653/2026.emnlp-main.281", eprint="2605.18401",
                                     published="2026-01-01", work_type="conference-paper", source_type="conference")
            _lit_corpus._merge_two(a_rec, oa_inc)
            self.assertEqual(a_rec["published"], "2026-05-18")
            self.assertEqual(a_rec["entry_type"], "inproceedings")

            oa_first = {"source": "openalex", "id": "W99", "sources": ["openalex"], "source_ids": {"openalex": "W99"},
                        "venue": "EMNLP", "entry_type": "inproceedings", "authors": ["Hongyi Liu"],
                        "summary": "", "comment": "", "categories": [], "eprint": "2605.18401",
                        "published": "2026-01-01", "year": "2026", "doi": "10.18653/2026.emnlp-main.281",
                        "url": "", "warnings": [], "rejected_doi": ""}
            arx_inc = lit_search._rec("arxiv", "2605.18401", "misc", "SkillsVote", ["Hongyi Liu"], "2026",
                                      "arXiv preprint", eprint="2605.18401", published="2026-05-18",
                                      comment="Accepted to EMNLP 2026")
            _lit_corpus._merge_two(oa_first, arx_inc)
            self.assertEqual(oa_first["published"], "2026-05-18")

            # 4. arXiv boolean builder and facet-scoped venue_comment sweep
            self.assertEqual(
                lit_search._build_arxiv_query('"agent skill" (repair OR defect)', "all", ["cs.SE"]),
                '(all:"agent skill" AND (all:repair OR all:defect)) AND (cat:cs.SE)',
            )
            compiled = _lit_corpus._compile_plan_queries({
                "facets": {"target": ["agent skill"], "actions": ["defect", "repair"]},
                "venue_tiers": ["ccf_a"],
            })
            vc = next(s["query"] for s in compiled["arxiv"] if s["tag"] == "venue_comment")
            self.assertIn("(all:defect OR all:repair)", vc)
            self.assertIn("co:SIGIR", vc)
            self.assertIn("co:KDD", vc)

            # 5. One-shot setup --check, artifact filtering, TSV harvest/list, CrossRef venue enrichment,
            #    self-arXiv DOI skip, cross-source enrich, and markdown abstract truncation
            fixture = self.tmp / "reg_fixture.json"
            arxiv_xml = (
                '<?xml version="1.0"?>'
                '<feed xmlns="http://www.w3.org/2005/Atom" xmlns:arxiv="http://arxiv.org/schemas/atom">'
                "<entry>"
                "<id>http://arxiv.org/abs/2611.26256v1</id>"
                "<published>2026-11-19T00:00:00Z</published>"
                "<title>SkillBridge Cross-OS Repair</title>"
                "<summary>One two three four five six seven eight nine ten eleven twelve.</summary>"
                "<arxiv:comment>Accepted at ICSE 2027</arxiv:comment>"
                "<arxiv:doi>10.48550/arxiv.2611.26256</arxiv:doi>"
                '<category term="cs.SE"/>'
                "<author><name>Anjie Xu</name></author>"
                "</entry>"
                "<entry>"
                "<id>http://arxiv.org/abs/2610.99999v1</id>"
                "<published>2026-10-10T00:00:00Z</published>"
                "<title>Mismatched Self-Looking ArXiv DOI Paper</title>"
                "<summary>Bad DOI pointing to a different arXiv paper.</summary>"
                "<arxiv:doi>10.48550/arxiv.9999.99999</arxiv:doi>"
                '<category term="cs.SE"/>'
                "<author><name>Test Author</name></author>"
                "</entry>"
                "</feed>"
            )
            arxiv_ids_xml = (
                '<?xml version="1.0"?>'
                '<feed xmlns="http://www.w3.org/2005/Atom" xmlns:arxiv="http://arxiv.org/schemas/atom">'
                "<entry>"
                "<id>http://arxiv.org/abs/2604.08618v1</id>"
                "<published>2026-04-09T00:00:00Z</published>"
                "<title>SkillForge Cloud Support</title>"
                "<summary>Domain-specific self-evolving skills.</summary>"
                "<arxiv:comment>Accepted at SIGIR 2026</arxiv:comment>"
                '<category term="cs.IR"/>'
                "<author><name>Xingyan Liu</name></author>"
                "</entry>"
                "</feed>"
            )
            oa_results = [
                {
                    "id": "https://openalex.org/W_Z",
                    "display_name": "Replication package of Agent Skill Study",
                    "publication_year": 2026,
                    "publication_date": "2026-12-24",
                    "doi": "https://doi.org/10.5281/zenodo.99999",
                    "type": "conference-paper",
                    "primary_location": {"source": {"display_name": "Zenodo (CERN European Organization for Nuclear Research)", "type": "repository"}},
                    "authorships": [{"author": {"display_name": "Anonymous Authors Anonymous Authors"}}],
                },
                {
                    "id": "https://openalex.org/W_SF",
                    "display_name": "SkillForge Cloud Support",
                    "publication_year": 2026,
                    "publication_date": "2026-01-01",
                    "doi": "https://doi.org/10.1145/3805712",
                    "type": "conference-paper",
                    "cited_by_count": 73,
                    "primary_location": {
                        "source": {"display_name": "SIGIR", "type": "conference"},
                        "landing_page_url": "https://arxiv.org/abs/2604.08618",
                    },
                    "authorships": [{"author": {"display_name": "Xingyan Liu"}}],
                },
                {
                    "id": "https://openalex.org/W_CE",
                    "display_name": "CoEvoSkills Verification",
                    "publication_year": 2026,
                    "publication_date": "2026-01-01",
                    "doi": "https://doi.org/10.52202/087202-0351",
                    "type": "conference-paper",
                    "cited_by_count": 12,
                    "primary_location": {"source": None},
                    "authorships": [{"author": {"display_name": "Hanrong Zhang"}}],
                },
            ]
            write(fixture, json.dumps({
                "arxiv": [arxiv_xml],
                "arxiv_ids": arxiv_ids_xml,
                "openalex": [oa_results and {"results": oa_results}],
                "dois": {
                    "10.48550/arxiv.2611.26256": {
                        "id": "https://openalex.org/W_SB",
                        "display_name": "SkillBridge Cross-OS Repair",
                        "publication_year": 2026,
                        "publication_date": "2026-11-19",
                        "doi": "https://doi.org/10.48550/arxiv.2611.26256",
                        "type": "preprint",
                        "cited_by_count": 5,
                        "primary_location": {"source": {"display_name": "arXiv", "type": "repository"}},
                        "authorships": [{"author": {"display_name": "Anjie Xu"}}],
                    },
                    "10.48550/arxiv.9999.99999": {
                        "id": "https://openalex.org/W_OTHER",
                        "display_name": "Completely Unrelated Quantum Physics Paper",
                        "publication_year": 2026,
                        "publication_date": "2026-02-02",
                        "doi": "https://doi.org/10.48550/arxiv.9999.99999",
                        "type": "preprint",
                        "authorships": [{"author": {"display_name": "Other Person"}}],
                    },
                    "10.52202/087202-0351": oa_results[2],
                },
                "crossref_dois": {
                    "10.52202/087202-0351": {
                        "message": {
                            "DOI": "10.52202/087202-0351",
                            "title": ["CoEvoSkills Verification"],
                            "author": [{"given": "Hanrong", "family": "Zhang"}],
                            "published-print": {"date-parts": [[2026, 10]]},
                            "container-title": ["Third Annual Conference on Language Modeling (COLM 2026)"],
                            "type": "proceedings-article",
                        }
                    }
                },
                "rate_limit": {"daily_remaining_usd": 1.0},
            }))

            s_res = self.ok("lit_search.py", "setup", "--openalex-key", "oa_reg_secret_1234",
                            "--contact-email", "researcher@university.edu", "--check", "--offline-fixture", fixture)
            self.assertTrue(s_res["ready_for_harvest"])
            self.assertEqual(s_res["rate_limit"]["daily_remaining_usd"], 1.0)

            plan_str = json.dumps({
                "topic": "regression-test",
                "facets": {"target": ["skill"], "actions": ["repair"]},
                "year_from": 2026, "year_to": 2026,
                "per_query_limit": 10,
            })
            proc = subprocess.run(
                [sys.executable, str(SCRIPTS / "lit_search.py"), "harvest", "--plan", "-", "--format", "tsv",
                 "--offline-fixture", fixture],
                input=plan_str, capture_output=True, text=True, encoding="utf-8", check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("# session_path: ", proc.stdout)
            self.assertIn("filtered_artifacts: 1", proc.stdout)
            self.assertNotIn("Replication package", proc.stdout)
            sess_path = Path(proc.stdout.splitlines()[0].split(": ", 1)[1].strip())

            # list filters by tier and keyword in TSV mode
            rc_list, _, list_out = run("lit_search.py", "list", "--session", sess_path, "--tier", "ccf_a",
                                       "--keyword", "skillforge", "--format", "tsv")
            self.assertEqual(rc_list, 0, list_out)
            self.assertIn("SkillForge Cloud Support", list_out)
            self.assertNotIn("CoEvoSkills", list_out)

            # resolve --enrich --verify-dois: self-arXiv skips HTTP, wrong arXiv DOI caught,
            # CoEvoSkills gains COLM 2026 from CrossRef, SkillBridge gains citations, SkillForge gets exact date + comment
            res = self.ok("lit_search.py", "resolve", "--session", sess_path, "--enrich", "--verify-dois",
                          "--offline-fixture", fixture)
            by_doi = {c.get("doi"): c for c in res["doi_checks"]}
            self.assertEqual(by_doi["10.48550/arxiv.2611.26256"]["source"], "arxiv_self_doi")
            self.assertEqual(by_doi["10.48550/arxiv.9999.99999"]["status"], "mismatch")

            sess_data = json.loads(sess_path.read_text(encoding="utf-8"))
            by_title = {r["title"]: r for r in sess_data["records"]}
            self.assertEqual(by_title["SkillBridge Cross-OS Repair"]["cited_by_count"], 5)
            self.assertEqual(by_title["SkillForge Cloud Support"]["published"], "2026-04-09")
            self.assertEqual(by_title["SkillForge Cloud Support"]["comment"], "Accepted at SIGIR 2026")
            self.assertEqual(by_title["CoEvoSkills Verification"]["canonical_venue"], "COLM 2026")
            self.assertEqual(by_title["CoEvoSkills Verification"]["venue_tier"], "top_ai")

            sb_id = by_title["SkillBridge Cross-OS Repair"]["local_id"]
            rc_md, _, md_out = run("lit_search.py", "inspect", "--session", sess_path, "--ids", sb_id,
                                   "--format", "markdown", "--max-abstract-chars", "25")
            self.assertEqual(rc_md, 0, md_out)
            self.assertIn("...", md_out)
            self.assertNotIn("eleven twelve", md_out)
        finally:
            if old_cfg is None:
                os.environ.pop(_common.USER_CONFIG_ENV, None)
            else:
                os.environ[_common.USER_CONFIG_ENV] = old_cfg
            if old_key is not None:
                os.environ[_common.OPENALEX_API_KEY_ENV] = old_key
            if old_email is not None:
                os.environ[_common.CONTACT_EMAIL_ENV] = old_email
            if old_mailto is not None:
                os.environ[_common.CROSSREF_MAILTO_ENV] = old_mailto
            if old_sdir is None:
                os.environ.pop(lit_search._SESSION_DIR_ENV, None)
            else:
                os.environ[lit_search._SESSION_DIR_ENV] = old_sdir

    def test_lit_search_efficiency_v2_features(self) -> None:
        cfg_file = self.tmp / "v2_config.json"
        session_dir = self.tmp / "v2_sessions"
        old_cfg = os.environ.get(_common.USER_CONFIG_ENV)
        old_key = os.environ.pop(_common.OPENALEX_API_KEY_ENV, None)
        old_email = os.environ.pop(_common.CONTACT_EMAIL_ENV, None)
        old_mailto = os.environ.pop(_common.CROSSREF_MAILTO_ENV, None)
        old_sdir = os.environ.get(lit_search._SESSION_DIR_ENV)
        os.environ[_common.USER_CONFIG_ENV] = str(cfg_file)
        os.environ[lit_search._SESSION_DIR_ENV] = str(session_dir)
        try:
            # 1. _extract_arxiv_from_openalex extracts eprint from self-arXiv DOI fallback
            eprint = lit_search._lit_sources._extract_arxiv_from_openalex({
                "doi": "https://doi.org/10.48550/arxiv.2606.13317",
                "primary_location": {"landing_page_url": "https://example.edu/paper"},
            }) if hasattr(lit_search, "_lit_sources") else __import__("_lit_sources")._extract_arxiv_from_openalex({
                "doi": "https://doi.org/10.48550/arxiv.2606.13317",
                "primary_location": {"landing_page_url": "https://example.edu/paper"},
            })
            self.assertEqual(eprint, "2606.13317")

            # 2. Configurable core sorts and dropped_queries reporting
            v2_plan = {
                "topic": "v2-efficiency",
                "facets": {"target": ["agent skill"], "actions": ["repair", "fault"]},
                "extra_queries": ["q1", "q2", "q3"],
                "arxiv_core_sorts": ["relevance"],
                "openalex_core_sorts": ["citations"],
                "max_queries_per_source": 3,
                "year_from": 2026,
                "year_to": 2026,
                "per_query_limit": 10,
            }
            compiled = _lit_corpus._compile_plan_queries(v2_plan)
            self.assertEqual([s["tag"] for s in compiled["arxiv"]], ["relevance", "venue_comment", "extra"])
            self.assertEqual([s["tag"] for s in compiled["openalex"]], ["citations", "extra", "extra"])
            uncapped = _lit_corpus._count_uncapped_plan_queries(v2_plan)
            self.assertEqual(uncapped["arxiv"], 5)
            self.assertEqual(uncapped["openalex"], 4)

            fixture = self.tmp / "v2_fixture.json"
            arxiv_search_xml = (
                '<?xml version="1.0"?>'
                '<feed xmlns="http://www.w3.org/2005/Atom" xmlns:arxiv="http://arxiv.org/schemas/atom">'
                "<entry>"
                "<id>http://arxiv.org/abs/2610.55555v1</id>"
                "<published>2026-10-05T00:00:00Z</published>"
                "<title>Fault Localization for Skills</title>"
                "<summary>One two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen.</summary>"
                "<arxiv:doi>10.48550/arxiv.2610.55555</arxiv:doi>"
                '<category term="cs.SE"/>'
                "<author><name>Alice One</name></author>"
                "<author><name>Bob Two</name></author>"
                "<author><name>Carol Three</name></author>"
                "<author><name>Dave Four</name></author>"
                "</entry>"
                "<entry>"
                "<id>http://arxiv.org/abs/2610.77777v1</id>"
                "<published>2026-10-06T00:00:00Z</published>"
                "<title>Mismatched DOI Skill Paper</title>"
                "<summary>Has a bad publisher DOI.</summary>"
                "<arxiv:doi>10.1145/0000bad</arxiv:doi>"
                '<category term="cs.SE"/>'
                "<author><name>Eve Five</name></author>"
                "</entry>"
                "</feed>"
            )
            arxiv_ids_xml = (
                '<?xml version="1.0"?>'
                '<feed xmlns="http://www.w3.org/2005/Atom" xmlns:arxiv="http://arxiv.org/schemas/atom">'
                "<entry>"
                "<id>http://arxiv.org/abs/2606.13317v1</id>"
                "<published>2026-06-11T00:00:00Z</published>"
                "<title>SkillCAT Self-Evolution</title>"
                "<summary>Contrastive evolution for agent skills.</summary>"
                "<arxiv:comment>Accepted at AAAI 2027</arxiv:comment>"
                '<category term="cs.AI"/>'
                "<author><name>Kunfeng Chen</name></author>"
                "</entry>"
                "<entry>"
                "<id>http://arxiv.org/abs/2602.08234v1</id>"
                "<published>2026-02-09T00:00:00Z</published>"
                "<title>SkillRL Recursive Evolution</title>"
                "<summary>Recursive skill-augmented RL.</summary>"
                "<arxiv:comment>Accepted at NeurIPS 2026</arxiv:comment>"
                '<category term="cs.LG"/>'
                "<author><name>Peng Xia</name></author>"
                "</entry>"
                "</feed>"
            )
            oa_results = [
                {
                    "id": "https://openalex.org/W_CAT",
                    "display_name": "SkillCAT Self-Evolution",
                    "publication_year": 2026,
                    "publication_date": "2026-01-01",
                    "doi": "https://doi.org/10.48550/arxiv.2606.13317",
                    "type": "preprint",
                    "cited_by_count": 32,
                    "primary_location": {"source": None},
                    "authorships": [{"author": {"display_name": "Kunfeng Chen"}}],
                },
                {
                    "id": "https://openalex.org/W_PUB",
                    "display_name": "Real Publisher Skill Paper",
                    "publication_year": 2026,
                    "publication_date": "2026-04-09",
                    "doi": "https://doi.org/10.1145/3805712.3808466",
                    "type": "proceedings-article",
                    "cited_by_count": 15,
                    "primary_location": {"source": {"display_name": "SIGIR 2026", "type": "conference"}},
                    "authorships": [{"author": {"display_name": "Xingyan Liu"}}],
                },
                {
                    "id": "https://openalex.org/W_CHEM",
                    "display_name": "Unrelated ChemRxiv Preprint on Drift",
                    "publication_year": 2026,
                    "publication_date": "2026-07-01",
                    "doi": "https://doi.org/10.26434/chemrxiv.123",
                    "type": "preprint",
                    "primary_location": {"source": {"display_name": "ChemRxiv", "type": "repository"}},
                    "authorships": [{"author": {"display_name": "Chem Author"}}],
                },
                {
                    "id": "https://openalex.org/W_ZEN",
                    "display_name": "Zenodo Note on Skill Repair",
                    "publication_year": 2026,
                    "publication_date": "2026-07-02",
                    "doi": "https://doi.org/10.5281/zenodo.77777",
                    "type": "preprint",
                    "primary_location": {"source": {"display_name": "Zenodo (CERN European Organization for Nuclear Research)", "type": "repository"}},
                    "authorships": [{"author": {"display_name": "Zen Author"}}],
                },
            ]
            write(fixture, json.dumps({
                "arxiv": [arxiv_search_xml],
                "arxiv_ids": arxiv_ids_xml,
                "openalex": [{"results": oa_results}],
                "dois": {
                    "10.48550/arxiv.2610.55555": {
                        "id": "https://openalex.org/W_FL",
                        "display_name": "Fault Localization for Skills",
                        "publication_year": 2026,
                        "publication_date": "2026-10-05",
                        "doi": "https://doi.org/10.48550/arxiv.2610.55555",
                        "type": "preprint",
                        "cited_by_count": 99,
                        "primary_location": {"source": {"display_name": "arXiv", "type": "repository"}},
                        "authorships": [{"author": {"display_name": "Alice One"}}],
                    },
                    "10.48550/arxiv.2602.08234": {
                        "id": "https://openalex.org/W_RL",
                        "display_name": "SkillRL Recursive Evolution",
                        "publication_year": 2026,
                        "publication_date": "2026-02-09",
                        "doi": "https://doi.org/10.48550/arxiv.2602.08234",
                        "type": "preprint",
                        "cited_by_count": 450,
                        "primary_location": {"source": {"display_name": "arXiv", "type": "repository"}},
                        "authorships": [{"author": {"display_name": "Peng Xia"}}],
                    },
                    "10.1145/0000bad": {
                        "id": "https://openalex.org/W_WRONG",
                        "display_name": "Totally Different Quantum Chemistry Work",
                        "publication_year": 2026,
                        "publication_date": "2026-01-01",
                        "doi": "https://doi.org/10.1145/0000bad",
                        "type": "article",
                        "authorships": [{"author": {"display_name": "Someone Else"}}],
                    },
                },
                "rate_limit": {"daily_remaining_usd": 1.0},
            }))

            self.ok("lit_search.py", "setup", "--openalex-key", "oa_v2_secret_1234",
                    "--contact-email", "researcher@university.edu", "--check", "--offline-fixture", fixture)

            # 3. harvest auto-enriches both OpenAlex-only and arXiv-only hits concurrently and prints compact TSV
            proc = subprocess.run(
                [sys.executable, str(SCRIPTS / "lit_search.py"), "harvest", "--plan", "-", "--format", "tsv",
                 "--offline-fixture", fixture],
                input=json.dumps(v2_plan), capture_output=True, text=True, encoding="utf-8", check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("auto_enriched_arxiv: 1", proc.stdout)
            self.assertIn("auto_enriched_oa: 1", proc.stdout)
            self.assertIn("dropped_queries:", proc.stdout)
            self.assertIn("ccf_a:main", proc.stdout)
            self.assertIn("AAAI 2027", proc.stdout)
            self.assertIn("10.1145/3805712.3808466", proc.stdout)
            self.assertNotIn("10.48550/arxiv.2610.55555", proc.stdout)
            self.assertNotIn("10.48550/arxiv.2606.13317", proc.stdout)
            self.assertNotIn("arXiv preprint", proc.stdout)
            self.assertNotIn("(CERN European Organization", proc.stdout)
            sess_auto = Path(proc.stdout.splitlines()[0].split(": ", 1)[1].strip())
            self.assertEqual(
                proc.stdout.splitlines()[3],
                "id\tdate\ttier\tvenue\tcites\tscore\teprint\tdoi\ttitle\twarnings",
            )
            auto_data = json.loads(sess_auto.read_text(encoding="utf-8"))
            auto_by_title = {r["title"]: r for r in auto_data["records"]}
            self.assertEqual(auto_by_title["Fault Localization for Skills"]["cited_by_count"], 99)

            # --no-auto-enrich-arxiv --no-auto-enrich-openalex disables automatic enrichment during harvest
            proc_no = subprocess.run(
                [sys.executable, str(SCRIPTS / "lit_search.py"), "harvest", "--plan", "-", "--format", "tsv",
                 "--no-auto-enrich-arxiv", "--no-auto-enrich-openalex", "--offline-fixture", fixture],
                input=json.dumps(v2_plan), capture_output=True, text=True, encoding="utf-8", check=False,
            )
            self.assertEqual(proc_no.returncode, 0, proc_no.stdout + proc_no.stderr)
            self.assertIn("auto_enriched_arxiv: 0", proc_no.stdout)
            self.assertIn("auto_enriched_oa: 0", proc_no.stdout)
            self.assertNotIn("AAAI 2027", proc_no.stdout)
            sess_path = Path(proc_no.stdout.splitlines()[0].split(": ", 1)[1].strip())

            # 4. list filters: --keyword-any, --has-eprint, --exclude-hosts, --exclude-non-arxiv-preprints
            rc_ka, _, out_ka = run("lit_search.py", "list", "--session", sess_path,
                                   "--keyword-any", "localization,publisher", "--format", "tsv")
            self.assertEqual(rc_ka, 0, out_ka)
            self.assertIn("Fault Localization for Skills", out_ka)
            self.assertIn("Real Publisher Skill Paper", out_ka)
            self.assertNotIn("Zenodo Note", out_ka)

            rc_he, _, out_he = run("lit_search.py", "list", "--session", sess_path, "--has-eprint", "--format", "tsv")
            self.assertEqual(rc_he, 0, out_he)
            self.assertIn("SkillCAT Self-Evolution", out_he)
            self.assertNotIn("Real Publisher Skill Paper", out_he)
            self.assertNotIn("ChemRxiv", out_he)

            rc_eh, _, out_eh = run("lit_search.py", "list", "--session", sess_path,
                                   "--exclude-hosts", "chemrxiv,zenodo", "--format", "tsv")
            self.assertEqual(rc_eh, 0, out_eh)
            self.assertNotIn("ChemRxiv", out_eh)
            self.assertNotIn("Zenodo Note", out_eh)
            self.assertIn("Real Publisher Skill Paper", out_eh)

            rc_np, _, out_np = run("lit_search.py", "list", "--session", sess_path,
                                   "--exclude-non-arxiv-preprints", "--format", "tsv")
            self.assertEqual(rc_np, 0, out_np)
            self.assertNotIn("ChemRxiv", out_np)
            self.assertNotIn("Zenodo Note", out_np)
            self.assertIn("Fault Localization for Skills", out_np)
            self.assertIn("Real Publisher Skill Paper", out_np)
            self.assertIn("SkillCAT Self-Evolution", out_np)

            # 5. Scoped resolve --enrich only touches newly added record; --compact hides verified rows
            res_scoped = self.ok(
                "lit_search.py", "resolve", "--session", sess_path,
                "--arxiv-ids", "2602.08234", "--enrich", "--verify-dois", "--compact",
                "--offline-fixture", fixture,
            )
            self.assertEqual(len(res_scoped["added_ids"]), 1)
            new_id = res_scoped["added_ids"][0]
            self.assertEqual(res_scoped["enriched_ids"], [new_id])
            self.assertEqual(res_scoped["enriched_count"], 1)
            self.assertEqual(res_scoped["doi_checks_summary"].get("mismatch"), 1)
            self.assertTrue(all(c.get("status") in ("mismatch", "error") for c in res_scoped["doi_checks"]))
            sess_after = json.loads(sess_path.read_text(encoding="utf-8"))
            by_title = {r["title"]: r for r in sess_after["records"]}
            self.assertEqual(by_title["SkillRL Recursive Evolution"]["cited_by_count"], 450)
            self.assertIsNone(by_title["Fault Localization for Skills"]["cited_by_count"])

            # --enrich-all enriches previously untouched single-source session records too
            res_all = self.ok(
                "lit_search.py", "resolve", "--session", sess_path,
                "--arxiv-ids", "2602.08234", "--enrich-all", "--compact",
                "--offline-fixture", fixture,
            )
            self.assertGreaterEqual(res_all["enriched_count"], 1)
            sess_after_all = json.loads(sess_path.read_text(encoding="utf-8"))
            by_title_all = {r["title"]: r for r in sess_after_all["records"]}
            self.assertEqual(by_title_all["Fault Localization for Skills"]["cited_by_count"], 99)

            # 6. inspect --format brief and inspect --out
            fl_id = by_title_all["Fault Localization for Skills"]["local_id"]
            rc_br, _, br_out = run("lit_search.py", "inspect", "--session", sess_path,
                                   "--ids", fl_id, "--format", "brief", "--max-abstract-chars", "40")
            self.assertEqual(rc_br, 0, br_out)
            br_lines = br_out.strip().splitlines()
            self.assertEqual(len(br_lines), 3, br_out)
            self.assertIn(f"[{fl_id}] Fault Localization for Skills", br_lines[0])
            self.assertIn("et al.", br_lines[1])
            self.assertNotIn("10.48550/arxiv.", br_lines[1])
            self.assertTrue(br_lines[2].startswith("  Abs: "))
            self.assertIn("...", br_lines[2])

            md_file = self.tmp / "out_inspect.md"
            out_meta = self.ok("lit_search.py", "inspect", "--session", sess_path,
                               "--ids", f"{fl_id},{new_id}", "--format", "markdown", "--out", md_file)
            self.assertTrue(out_meta["written"])
            self.assertEqual(out_meta["count"], 2)
            self.assertEqual(out_meta["format"], "markdown")
            self.assertGreater(out_meta["bytes"], 0)
            written_md = md_file.read_text(encoding="utf-8")
            self.assertIn("Fault Localization for Skills", written_md)
            self.assertIn("SkillRL Recursive Evolution", written_md)
        finally:
            if old_cfg is None:
                os.environ.pop(_common.USER_CONFIG_ENV, None)
            else:
                os.environ[_common.USER_CONFIG_ENV] = old_cfg
            if old_key is not None:
                os.environ[_common.OPENALEX_API_KEY_ENV] = old_key
            if old_email is not None:
                os.environ[_common.CONTACT_EMAIL_ENV] = old_email
            if old_mailto is not None:
                os.environ[_common.CROSSREF_MAILTO_ENV] = old_mailto
            if old_sdir is None:
                os.environ.pop(lit_search._SESSION_DIR_ENV, None)
            else:
                os.environ[lit_search._SESSION_DIR_ENV] = old_sdir

    def test_lit_search_v3_optimizations_and_bugfixes(self) -> None:
        cfg_file = self.tmp / "v3_config.json"
        session_dir = self.tmp / "v3_sessions"
        old_cfg = os.environ.get(_common.USER_CONFIG_ENV)
        old_key = os.environ.pop(_common.OPENALEX_API_KEY_ENV, None)
        old_email = os.environ.pop(_common.CONTACT_EMAIL_ENV, None)
        old_mailto = os.environ.pop(_common.CROSSREF_MAILTO_ENV, None)
        old_sdir = os.environ.get(lit_search._SESSION_DIR_ENV)
        os.environ[_common.USER_CONFIG_ENV] = str(cfg_file)
        os.environ[lit_search._SESSION_DIR_ENV] = str(session_dir)
        try:
            # 1. OpenAlex select= projection in both lit_search and verify_bib
            oa_url = lit_search._build_openalex_url(
                "agent skill", "title_and_abstract", 2026, 2026, None, "citations", 1, 10, "k"
            )
            self.assertIn("select=id,doi,ids,title", oa_url)
            self.assertIn("abstract_inverted_index", oa_url)
            seen_urls: list[str] = []
            orig_http = verify_bib.http_get
            try:
                def fake_get(url: str, timeout: int, accept: str = "application/json", headers: dict | None = None) -> str:
                    seen_urls.append(url)
                    return json.dumps({"display_name": "Slim Title"})
                verify_bib.http_get = fake_get
                self.assertEqual(verify_bib._fetch_doi_title("10.1145/slim", 5), "Slim Title")
                self.assertIn("select=display_name,title", seen_urls[0])
            finally:
                verify_bib.http_get = orig_http

            # 2. Compact check and setup --check JSON output (no duplicate nested blobs)
            fixture = self.tmp / "v3_fixture.json"
            write(fixture, json.dumps({
                "rate_limit": {
                    "api_key": "masked",
                    "rate_limit": {
                        "daily_budget_usd": 1,
                        "daily_used_usd": 0.02,
                        "daily_remaining_usd": 0.98,
                        "credits_limit": 10000,
                        "credits_used": 200,
                        "credits_remaining": 9800,
                        "resets_at": "2026-12-27T00:00:00Z",
                        "endpoint_costs_usd": {"search": 0.001},
                    },
                },
                "arxiv": [
                    '<?xml version="1.0"?>'
                    '<feed xmlns="http://www.w3.org/2005/Atom" xmlns:arxiv="http://arxiv.org/schemas/atom">'
                    "<entry>"
                    "<id>http://arxiv.org/abs/2610.11858v1</id>"
                    "<published>2026-10-08T00:00:00Z</published>"
                    "<title>SkillMorph Fault Localization</title>"
                    "<summary>Repair defects via trajectories.</summary>"
                    "<arxiv:doi>10.1145/3797113</arxiv:doi>"
                    "<author><name>Yu Ge</name></author>"
                    "</entry>"
                    "<entry>"
                    "<id>http://arxiv.org/abs/2604.08618v1</id>"
                    "<published>2026-04-09T00:00:00Z</published>"
                    "<title>SkillForge Industry Support</title>"
                    "<summary>Survey-free domain skill repair.</summary>"
                    "<arxiv:comment>Accepted at ACM SIGIR 2026 Industry Track.</arxiv:comment>"
                    "<author><name>Xingyan Liu</name></author>"
                    "</entry>"
                    "<entry>"
                    "<id>http://arxiv.org/abs/2606.00001v1</id>"
                    "<published>2026-06-01T00:00:00Z</published>"
                    "<title>Agent Skill Survey</title>"
                    "<summary>Fault localization mentioned only in survey abstract.</summary>"
                    "<author><name>Sam Survey</name></author>"
                    "</entry>"
                    "</feed>"
                ],
                "openalex": [{"results": [
                    {
                        "id": "https://openalex.org/W_SM",
                        "display_name": "SkillMorph Fault Localization",
                        "publication_year": 2026,
                        "publication_date": "2026-10-08",
                        "doi": "https://doi.org/10.48550/arxiv.2610.11858",
                        "type": "preprint",
                        "cited_by_count": 3,
                        "primary_location": {"source": {"display_name": "arXiv", "type": "repository"}},
                        "authorships": [{"author": {"display_name": "Yu Ge"}}],
                    },
                    {
                        "id": "https://openalex.org/W_SF",
                        "display_name": "SkillForge Industry Support",
                        "publication_year": 2026,
                        "publication_date": "2026-04-09",
                        "doi": "https://doi.org/10.1145/3805712.3808466",
                        "type": "proceedings-article",
                        "cited_by_count": 73,
                        "primary_location": {"source": {"display_name": "SIGIR", "type": "conference"}},
                        "authorships": [{"author": {"display_name": "Xingyan Liu"}}],
                    },
                    {
                        "id": "https://openalex.org/W_EMPTY",
                        "display_name": "Empty Venue Skill Paper",
                        "publication_year": 2026,
                        "publication_date": "2026-05-01",
                        "doi": "https://doi.org/10.52202/empty-venue",
                        "type": "conference-paper",
                        "cited_by_count": 4,
                        "primary_location": {"source": None},
                        "authorships": [{"author": {"display_name": "Eve Empty"}}],
                    },
                ]}],
                "dois": {
                    "10.1145/3797113": {
                        "id": "https://openalex.org/W_FAMAS",
                        "display_name": "Completely Different Multi-Agent Paper",
                        "publication_year": 2026,
                        "publication_date": "2026-06-30",
                        "doi": "https://doi.org/10.1145/3797113",
                        "type": "article",
                        "authorships": [{"author": {"display_name": "Other Author"}}],
                    },
                    "10.52202/empty-venue": {
                        "id": "https://openalex.org/W_EMPTY",
                        "display_name": "Empty Venue Skill Paper",
                        "publication_year": 2026,
                        "publication_date": "2026-05-01",
                        "doi": "https://doi.org/10.52202/empty-venue",
                        "type": "conference-paper",
                        "primary_location": {"source": None},
                        "authorships": [{"author": {"display_name": "Eve Empty"}}],
                    },
                },
                "crossref_dois": {
                    "10.52202/empty-venue": {
                        "message": {
                            "DOI": "10.52202/empty-venue",
                            "title": ["Empty Venue Skill Paper"],
                            "author": [{"given": "Eve", "family": "Empty"}],
                            "published-print": {"date-parts": [[2026, 10]]},
                            "container-title": ["Third Annual Conference on Language Modeling (COLM 2026)"],
                            "type": "proceedings-article",
                        }
                    }
                },
            }))

            s_res = self.ok("lit_search.py", "setup", "--openalex-key", "oa_v3_secret_1234",
                            "--contact-email", "researcher@university.edu", "--check", "--offline-fixture", fixture)
            self.assertNotIn("check_result", s_res)
            self.assertEqual(s_res["rate_limit"]["daily_remaining_usd"], 0.98)
            self.assertNotIn("endpoint_costs_usd", s_res["rate_limit"])

            chk = self.ok("lit_search.py", "check", "--offline-fixture", fixture)
            self.assertNotIn("openalex", chk)
            self.assertEqual(chk["rate_limit"]["credits_remaining"], 9800)

            # 3. _classify_venue refines track from arXiv comment without downgrading journal extensions
            catalog = lit_search._load_venue_catalog()
            ind = lit_search._classify_venue(
                lit_search._rec("openalex", "W1", "inproceedings", "SkillForge", ["A B"], "2026",
                                "SIGIR", comment="Accepted at ACM SIGIR 2026 Industry Track."),
                catalog,
            )
            self.assertEqual((ind["venue_tier"], ind["venue_status"]), ("ccf_a", "accepted_other_track"))
            jext = lit_search._classify_venue(
                lit_search._rec("openalex", "W2", "article", "Robust Repair", ["A B"], "2026",
                                "IEEE TSE", comment="Extended version of our ICSE 2025 workshop paper."),
                catalog,
            )
            self.assertEqual((jext["venue_tier"], jext["venue_status"]), ("ccf_a", "accepted_main"))

            # 4. _merge_two DOI priority: self-arXiv never overwrites publisher DOI, self upgrades cleanly
            pub_first = _lit_corpus._init_merged(
                lit_search._rec("arxiv", "2610.11858", "misc", "SkillMorph", ["Yu Ge"], "2026",
                                "arXiv preprint", eprint="2610.11858", doi="10.1145/3797113")
            )
            _lit_corpus._merge_two(
                pub_first,
                lit_search._rec("openalex", "W_SM", "misc", "SkillMorph", ["Yu Ge"], "2026",
                                "arXiv", eprint="2610.11858", doi="10.48550/arxiv.2610.11858"),
            )
            self.assertEqual(pub_first["doi"], "10.1145/3797113")
            self.assertEqual(pub_first["warnings"], [])

            self_first = _lit_corpus._init_merged(
                lit_search._rec("arxiv", "2604.08618", "misc", "SkillForge", ["Xingyan Liu"], "2026",
                                "arXiv preprint", eprint="2604.08618", doi="10.48550/arxiv.2604.08618")
            )
            _lit_corpus._merge_two(
                self_first,
                lit_search._rec("openalex", "W_SF", "inproceedings", "SkillForge", ["Xingyan Liu"], "2026",
                                "SIGIR", eprint="2604.08618", doi="10.1145/3805712.3808466"),
            )
            self.assertEqual(self_first["doi"], "10.1145/3805712.3808466")
            self.assertEqual(self_first["doi_source"], "openalex")
            self.assertEqual(self_first["warnings"], [])

            # 5. Decoupled caps & automatic single-year arxiv_core_sorts default
            v3_plan = {
                "topic": "v3-plan",
                "facets": {"target": ["agent skill"], "actions": ["repair"]},
                "extra_queries": ["q1", "q2", "q3", "q4"],
                "year_from": 2026,
                "year_to": 2026,
                "per_query_limit": 10,
            }
            compiled = _lit_corpus._compile_plan_queries(v3_plan)
            self.assertEqual([s["tag"] for s in compiled["arxiv"]], ["relevance", "venue_comment", "extra"])
            self.assertEqual([s["tag"] for s in compiled["openalex"]], ["citations", "recent", "extra", "extra", "extra", "extra"])

            # 6. harvest --top 1 emits extra_ccf_a_beyond_top when CCF-A rows fall outside top
            proc = subprocess.run(
                [sys.executable, str(SCRIPTS / "lit_search.py"), "harvest", "--plan", "-",
                 "--format", "tsv", "--top", "1", "--offline-fixture", fixture],
                input=json.dumps(v3_plan), capture_output=True, text=True, encoding="utf-8", check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("extra_ccf_a_beyond_top:", proc.stdout)
            sess_path = Path(proc.stdout.splitlines()[0].split(": ", 1)[1].strip())

            # harvest --out writes atomically and prints compact confirmation
            h_out_file = self.tmp / "harvest.tsv"
            proc_out = subprocess.run(
                [sys.executable, str(SCRIPTS / "lit_search.py"), "harvest", "--plan", "-",
                 "--format", "tsv", "--top", "2", "--out", str(h_out_file), "--offline-fixture", fixture],
                input=json.dumps(v3_plan), capture_output=True, text=True, encoding="utf-8", check=False,
            )
            self.assertEqual(proc_out.returncode, 0, proc_out.stdout + proc_out.stderr)
            h_meta = json.loads(proc_out.stdout)
            self.assertTrue(h_meta["written"])
            self.assertIn("SkillForge Industry Support", h_out_file.read_text(encoding="utf-8"))

            sess_data = json.loads(sess_path.read_text(encoding="utf-8"))
            by_title = {r["title"]: r for r in sess_data["records"]}
            self.assertEqual(by_title["SkillForge Industry Support"]["venue_status"], "accepted_other_track")
            self.assertEqual(by_title["SkillMorph Fault Localization"]["doi"], "10.1145/3797113")

            # 7. list --title-only, --exclude-keyword, and --out
            rc_to, _, out_to = run("lit_search.py", "list", "--session", sess_path,
                                   "--title-only", "--keyword-any", "fault localization", "--format", "tsv")
            self.assertEqual(rc_to, 0, out_to)
            self.assertIn("SkillMorph Fault Localization", out_to)
            self.assertNotIn("Agent Skill Survey", out_to)

            list_file = self.tmp / "filtered.tsv"
            list_meta = self.ok("lit_search.py", "list", "--session", sess_path,
                                "--exclude-keyword", "survey", "--format", "tsv", "--out", list_file)
            self.assertTrue(list_meta["written"])
            self.assertNotIn("Agent Skill Survey", list_file.read_text(encoding="utf-8"))

            # 8. resolve implicit --verify-ids (no --verify-dois), official_trusted skip, empty-venue CrossRef enrich,
            #    and --inspect-out in one shot
            sf_id = by_title["SkillForge Industry Support"]["local_id"]
            sm_id = by_title["SkillMorph Fault Localization"]["local_id"]
            em_id = by_title["Empty Venue Skill Paper"]["local_id"]
            ins_out = self.tmp / "resolved_brief.md"
            res = self.ok(
                "lit_search.py", "resolve", "--session", sess_path,
                "--verify-ids", f"{sf_id},{sm_id},{em_id}",
                "--inspect-out", ins_out, "--inspect-format", "brief",
                "--offline-fixture", fixture,
            )
            by_id = {c["local_id"]: c for c in res["doi_checks"]}
            self.assertEqual(by_id[sf_id]["source"], "official_trusted")
            self.assertEqual(by_id[sm_id]["status"], "mismatch")
            self.assertEqual(by_id[em_id]["status"], "verified")
            self.assertTrue(res["inspect"]["written"])
            self.assertEqual(res["inspect"]["count"], 3)
            self.assertIn("SkillForge Industry Support", ins_out.read_text(encoding="utf-8"))

            sess_after = json.loads(sess_path.read_text(encoding="utf-8"))
            by_title_after = {r["title"]: r for r in sess_after["records"]}
            self.assertEqual(by_title_after["Empty Venue Skill Paper"]["canonical_venue"], "COLM 2026")
            self.assertEqual(by_title_after["SkillMorph Fault Localization"]["doi"], "")

            # 9. _fetch_json_with_429 retries once on per-second OpenAlex 429 without Retry-After header
            import io
            import urllib.error
            import _lit_sources
            orig_ls_http = _lit_sources.http_get
            orig_ls_sleep = _lit_sources.time.sleep
            calls_429: list[str] = []
            sleeps: list[float] = []
            try:
                def fake_429_then_ok(url: str, timeout: int, accept: str = "application/json", headers: dict | None = None) -> str:
                    calls_429.append(url)
                    if len(calls_429) == 1:
                        raise urllib.error.HTTPError(
                            url, 429, "Too Many Requests", {},
                            io.BytesIO(b'{"message": "Please wait 1s and retry, limited to 2 a second"}'),
                        )
                    return json.dumps({"results": []})
                _lit_sources.http_get = fake_429_then_ok
                _lit_sources.time.sleep = lambda s: sleeps.append(s)
                ret = _lit_sources._fetch_json_with_429("https://api.openalex.org/works", 5, source_name="OpenAlex")
                self.assertEqual(ret, {"results": []})
                self.assertEqual(len(calls_429), 2)
                self.assertEqual(sleeps, [1.1])
            finally:
                _lit_sources.http_get = orig_ls_http
                _lit_sources.time.sleep = orig_ls_sleep
        finally:
            if old_cfg is None:
                os.environ.pop(_common.USER_CONFIG_ENV, None)
            else:
                os.environ[_common.USER_CONFIG_ENV] = old_cfg
            if old_key is not None:
                os.environ[_common.OPENALEX_API_KEY_ENV] = old_key
            if old_email is not None:
                os.environ[_common.CONTACT_EMAIL_ENV] = old_email
            if old_mailto is not None:
                os.environ[_common.CROSSREF_MAILTO_ENV] = old_mailto
            if old_sdir is None:
                os.environ.pop(lit_search._SESSION_DIR_ENV, None)
            else:
                os.environ[lit_search._SESSION_DIR_ENV] = old_sdir

    def test_lit_search_v4_broad_search_and_ergonomics(self) -> None:
        import _lit_sources
        cfg_file = self.tmp / "v4_config.json"
        session_dir = self.tmp / "v4_sessions"
        old_cfg = os.environ.get(_common.USER_CONFIG_ENV)
        old_key = os.environ.pop(_common.OPENALEX_API_KEY_ENV, None)
        old_email = os.environ.pop(_common.CONTACT_EMAIL_ENV, None)
        old_mailto = os.environ.pop(_common.CROSSREF_MAILTO_ENV, None)
        old_sdir = os.environ.get(lit_search._SESSION_DIR_ENV)
        os.environ[_common.USER_CONFIG_ENV] = str(cfg_file)
        os.environ[lit_search._SESSION_DIR_ENV] = str(session_dir)
        _common._USER_CONFIG_CACHE = None
        try:
            # 1. load_user_config cache, save invalidation, unlink invalidation, and _contact_headers fix
            self.assertEqual(_common.load_user_config(), {})
            _common.save_user_config({"contact_email": "alice@univ.edu", "openalex_api_key": "oa_v4_secret_1234"})
            orig_load_json = _common.load_json
            load_calls = 0

            def counting_load(path: Path) -> object:
                nonlocal load_calls
                load_calls += 1
                return orig_load_json(path)

            _common.load_json = counting_load
            try:
                self.assertEqual(_common.load_user_config()["contact_email"], "alice@univ.edu")
                self.assertEqual(_common.load_user_config()["contact_email"], "alice@univ.edu")
                self.assertEqual(load_calls, 1)
                _common.save_user_config({"contact_email": "bob@univ.edu", "openalex_api_key": "oa_v4_secret_1234"})
                self.assertEqual(_common.load_user_config()["contact_email"], "bob@univ.edu")
                self.assertEqual(load_calls, 2)
            finally:
                _common.load_json = orig_load_json

            eff_email, headers = _lit_sources._contact_headers()
            self.assertEqual(eff_email, "bob@univ.edu")
            self.assertIsNotNone(headers)
            self.assertIn("mailto:bob@univ.edu", headers["User-Agent"])

            cfg_file.unlink()
            self.assertEqual(_common.load_user_config(), {})
            _common.save_user_config({"contact_email": "researcher@university.edu", "openalex_api_key": "oa_v4_secret_1234"})

            # 2. harvest --append requires --session
            plan1 = json.dumps({
                "topic": "v4-broad",
                "facets": {"target": ["skill"], "actions": ["repair"]},
                "year_from": 2026, "year_to": 2026,
                "per_query_limit": 10,
            })
            rc_err, _, err_out = run("lit_search.py", "harvest", "--plan", "-", "--append")
            self.assertNotEqual(rc_err, 0, err_out)
            proc_missing_sess = subprocess.run(
                [sys.executable, str(SCRIPTS / "lit_search.py"), "harvest", "--plan", "-", "--append"],
                input=plan1, capture_output=True, text=True, encoding="utf-8", check=False,
            )
            self.assertNotEqual(proc_missing_sess.returncode, 0)
            self.assertIn("--append requires --session", proc_missing_sess.stdout)

            # 3. Pass 1 harvest --append on a nonexistent session creates it; Pass 2 merges & preserves local_ids/scores
            fx1 = self.tmp / "v4_fx1.json"
            write(fx1, json.dumps({
                "arxiv": [
                    '<?xml version="1.0"?>'
                    '<feed xmlns="http://www.w3.org/2005/Atom" xmlns:arxiv="http://arxiv.org/schemas/atom">'
                    "<entry>"
                    "<id>http://arxiv.org/abs/2605.00001v1</id>"
                    "<published>2026-05-01T00:00:00Z</published>"
                    "<title>Skill Repair Alpha</title>"
                    "<summary>One two three four five six seven eight nine ten eleven twelve alpha summary.</summary>"
                    "<arxiv:doi>10.1145/bad-alpha</arxiv:doi>"
                    "<author><name>Alice One</name></author>"
                    "</entry>"
                    "<entry>"
                    "<id>http://arxiv.org/abs/2605.00002v1</id>"
                    "<published>2026-05-02T00:00:00Z</published>"
                    "<title>Skill Repair Beta</title>"
                    "<summary>Beta abstract text for testing brief list output.</summary>"
                    "<arxiv:doi>10.1145/bad-beta</arxiv:doi>"
                    "<author><name>Bob Two</name></author>"
                    "</entry>"
                    "</feed>"
                ],
                "openalex": [{"results": []}],
            }))
            sess_path = session_dir / "v4_merged.json"
            proc1 = subprocess.run(
                [sys.executable, str(SCRIPTS / "lit_search.py"), "harvest", "--plan", "-",
                 "--session", str(sess_path), "--append", "--format", "tsv", "--offline-fixture", str(fx1)],
                input=plan1, capture_output=True, text=True, encoding="utf-8", check=False,
            )
            self.assertEqual(proc1.returncode, 0, proc1.stdout + proc1.stderr)
            self.assertIn("total_candidates: 2", proc1.stdout)
            self.assertIn("added: 2 | updated: 0", proc1.stdout)

            data1 = json.loads(sess_path.read_text(encoding="utf-8"))
            ids1 = {r["title"]: (r["local_id"], r["score"]) for r in data1["records"]}
            alpha_id, alpha_score = ids1["Skill Repair Alpha"]
            beta_id, beta_score = ids1["Skill Repair Beta"]
            self.assertEqual({alpha_id, beta_id}, {"P001", "P002"})

            fx2 = self.tmp / "v4_fx2.json"
            write(fx2, json.dumps({
                "arxiv": [
                    '<?xml version="1.0"?>'
                    '<feed xmlns="http://www.w3.org/2005/Atom" xmlns:arxiv="http://arxiv.org/schemas/atom">'
                    "<entry>"
                    "<id>http://arxiv.org/abs/2605.00001v1</id>"
                    "<published>2026-05-01T00:00:00Z</published>"
                    "<title>Skill Repair Alpha</title>"
                    "<summary>One two three four five six seven eight nine ten eleven twelve alpha summary.</summary>"
                    "<arxiv:doi>10.1145/bad-alpha</arxiv:doi>"
                    "<author><name>Alice One</name></author>"
                    "</entry>"
                    "<entry>"
                    "<id>http://arxiv.org/abs/2606.00003v1</id>"
                    "<published>2026-06-03T00:00:00Z</published>"
                    "<title>Agent Evolution Gamma</title>"
                    "<summary>Gamma abstract about continual skill evolution.</summary>"
                    "<author><name>Carol Three</name></author>"
                    "</entry>"
                    "</feed>"
                ],
                "openalex": [{"results": [
                    {
                        "id": "https://openalex.org/W_ART",
                        "display_name": "Replication package of Gamma",
                        "publication_year": 2026,
                        "publication_date": "2026-06-04",
                        "doi": "https://doi.org/10.5281/zenodo.123456",
                        "type": "dataset",
                        "primary_location": {"source": {"display_name": "Zenodo", "type": "repository"}},
                        "authorships": [],
                    },
                ]}],
                "dois": {
                    "10.1145/bad-alpha": {
                        "id": "https://openalex.org/W_WRONG_A",
                        "display_name": "Unrelated Biology Paper Alpha",
                        "publication_year": 2026,
                        "publication_date": "2026-01-01",
                        "doi": "https://doi.org/10.1145/bad-alpha",
                        "type": "article",
                        "authorships": [{"author": {"display_name": "Other A"}}],
                    },
                    "10.1145/bad-beta": {
                        "id": "https://openalex.org/W_WRONG_B",
                        "display_name": "Unrelated Chemistry Paper Beta",
                        "publication_year": 2026,
                        "publication_date": "2026-01-01",
                        "doi": "https://doi.org/10.1145/bad-beta",
                        "type": "article",
                        "authorships": [{"author": {"display_name": "Other B"}}],
                    },
                },
            }))
            plan2 = json.dumps({
                "topic": "v4-pass2",
                "facets": {"target": ["evolution"], "actions": ["gamma"]},
                "year_from": 2026, "year_to": 2026,
                "per_query_limit": 10,
            })
            h2_out = self.tmp / "harvest2.tsv"
            proc2 = subprocess.run(
                [sys.executable, str(SCRIPTS / "lit_search.py"), "harvest", "--plan", "-",
                 "--session", str(sess_path), "--append", "--format", "tsv",
                 "--out", str(h2_out), "--offline-fixture", str(fx2)],
                input=plan2, capture_output=True, text=True, encoding="utf-8", check=False,
            )
            self.assertEqual(proc2.returncode, 0, proc2.stdout + proc2.stderr)
            h2_meta = json.loads(proc2.stdout)
            self.assertEqual((h2_meta["total_candidates"], h2_meta["added_count"], h2_meta["updated_count"]), (3, 1, 0))
            self.assertIn("added: 1 | updated: 0", h2_out.read_text(encoding="utf-8"))

            data2 = json.loads(sess_path.read_text(encoding="utf-8"))
            self.assertEqual(data2["topic"], "v4-broad")
            ids2 = {r["title"]: (r["local_id"], r["score"]) for r in data2["records"]}
            self.assertEqual(ids2["Skill Repair Alpha"], (alpha_id, alpha_score))
            self.assertEqual(ids2["Skill Repair Beta"], (beta_id, beta_score))
            self.assertEqual(ids2["Agent Evolution Gamma"][0], "P003")

            # 4. list --exclude-ids (case-insensitive) and --format brief (stdout and --out)
            rc_br, _, br_out = run(
                "lit_search.py", "list", "--session", sess_path,
                "--exclude-ids", alpha_id.lower(), "--format", "brief", "--max-abstract-chars", "30",
            )
            self.assertEqual(rc_br, 0, br_out)
            self.assertIn("# matched: 2/3 | offset: 0 | returned: 2", br_out)
            self.assertNotIn("Skill Repair Alpha", br_out)
            self.assertIn("Skill Repair Beta", br_out)
            self.assertIn("Agent Evolution Gamma", br_out)
            self.assertIn("...", br_out)

            br_file = self.tmp / "list_brief.md"
            br_meta = self.ok(
                "lit_search.py", "list", "--session", sess_path,
                "--exclude-ids", f"{beta_id},P003", "--format", "brief", "--out", br_file,
            )
            self.assertTrue(br_meta["written"])
            self.assertEqual(br_meta["format"], "brief")
            self.assertEqual(br_meta["returned_count"], 1)
            self.assertIn("Skill Repair Alpha", br_file.read_text(encoding="utf-8"))

            # 5. resolve --compact scopes warnings & reports other_warnings_count + timing_breakdown
            # First trigger mismatch warnings on both alpha and beta
            self.ok("lit_search.py", "resolve", "--session", sess_path,
                    "--verify-ids", f"{alpha_id},{beta_id}", "--offline-fixture", str(fx2))
            # Compact check scoped only to alpha_id hides beta_id warning
            res_compact = self.ok(
                "lit_search.py", "resolve", "--session", sess_path,
                "--enrich-ids", alpha_id, "--verify-ids", alpha_id, "--compact",
                "--offline-fixture", str(fx2),
            )
            self.assertEqual([w["local_id"] for w in res_compact["warnings"]], [alpha_id])
            self.assertEqual(res_compact["other_warnings_count"], 1)
            self.assertIn("enrich", res_compact["timing_breakdown"])
            self.assertIn("verify", res_compact["timing_breakdown"])
            self.assertIn("total", res_compact["timing_breakdown"])
            self.assertEqual(res_compact["timing_seconds"], res_compact["timing_breakdown"]["total"])

            # Non-compact still returns all warnings in session
            res_full = self.ok(
                "lit_search.py", "resolve", "--session", sess_path,
                "--verify-ids", alpha_id, "--offline-fixture", str(fx2),
            )
            self.assertEqual({w["local_id"] for w in res_full["warnings"]}, {alpha_id, beta_id})
            self.assertNotIn("other_warnings_count", res_full)

            # 6. Inclusive local_id range expansion (P001-P002, p1-p2, descending error, inspect, resolve)
            rc_rng, _, rng_out = run(
                "lit_search.py", "list", "--session", sess_path,
                "--exclude-ids", "P001-P002", "--format", "brief",
            )
            self.assertEqual(rc_rng, 0, rng_out)
            self.assertIn("Agent Evolution Gamma", rng_out)
            self.assertNotIn("Skill Repair Alpha", rng_out)
            self.assertNotIn("Skill Repair Beta", rng_out)

            rc_rng_low, _, rng_low_out = run(
                "lit_search.py", "list", "--session", sess_path,
                "--exclude-ids", "p1-p2", "--format", "brief",
            )
            self.assertEqual(rc_rng_low, 0, rng_low_out)
            self.assertIn("# matched: 1/3", rng_low_out)
            self.assertIn("Agent Evolution Gamma", rng_low_out)

            self.fail(
                "lit_search.py", "list", "--session", sess_path,
                "--exclude-ids", "P005-P001", "--format", "brief",
                contains="descending",
            )

            rc_ins_rng, _, ins_rng_out = run(
                "lit_search.py", "inspect", "--session", sess_path,
                "--ids", "P001-P002", "--format", "brief",
            )
            self.assertEqual(rc_ins_rng, 0, ins_rng_out)
            self.assertIn("Skill Repair Alpha", ins_rng_out)
            self.assertIn("Skill Repair Beta", ins_rng_out)
            self.assertNotIn("Agent Evolution Gamma", ins_rng_out)

            res_rng = self.ok(
                "lit_search.py", "resolve", "--session", sess_path,
                "--verify-ids", "P001-P002", "--compact", "--offline-fixture", str(fx2),
            )
            self.assertEqual({w["local_id"] for w in res_rng["warnings"]}, {"P001", "P002"})
        finally:
            _common._USER_CONFIG_CACHE = None
            if old_cfg is None:
                os.environ.pop(_common.USER_CONFIG_ENV, None)
            else:
                os.environ[_common.USER_CONFIG_ENV] = old_cfg
            if old_key is not None:
                os.environ[_common.OPENALEX_API_KEY_ENV] = old_key
            if old_email is not None:
                os.environ[_common.CONTACT_EMAIL_ENV] = old_email
            if old_mailto is not None:
                os.environ[_common.CROSSREF_MAILTO_ENV] = old_mailto
            if old_sdir is None:
                os.environ.pop(lit_search._SESSION_DIR_ENV, None)
            else:
                os.environ[lit_search._SESSION_DIR_ENV] = old_sdir


class TestGatesAndRuns(Base):
    def test_gate_chain_approval_notes_and_locks(self) -> None:
        self.init()
        self.fail("new_version.py", "--root", self.repo, "--stage", "ideation", "--approve-current",
                  contains="--approval-note")
        write(self.repo / "docs/ideation/v1/idea.md", idea(verdict="no-go"))
        write(self.repo / "docs/ideation/v1/literature.bib", BIB)
        self.fail("new_version.py", "--root", self.repo, "--stage", "ideation", "--approve-current", *NOTE,
                  contains="no-go")

        # Gate 1 cannot be bypassed: a bootstrapped draft plan still cannot be approved.
        self.nv("--stage", "plan", "--skip-validation")
        write(self.repo / "docs/plans/v1/plan.md", plan())
        self.fail("new_version.py", "--root", self.repo, "--stage", "plan", "--approve-current", *NOTE,
                  contains="Gate 1 not passed")

        write(self.repo / "docs/ideation/v1/idea.md", idea())
        self.nv("--stage", "ideation", "--approve-current", *NOTE)
        self.assertEqual(self.state()["version_history"]["ideation"][0]["approval_note"], NOTE[1])
        self.fail("new_version.py", "--root", self.repo, "--stage", "ideation", "--approve-current", *NOTE,
                  contains="not 'draft'")
        self.nv("--stage", "plan", "--approve-current", *NOTE)
        self.assertTrue((self.repo / "experiments/plan_v1/analysis.md").is_file())

        # Moving an approved threshold is detected everywhere and blocks gates.
        plan_md = self.repo / "docs/plans/v1/plan.md"
        original = plan_md.read_text(encoding="utf-8")
        write(plan_md, original.replace("0.60", "0.10"))
        self.fail("validate_contract.py", "--root", self.repo, "--stage", "02_plan", "--strict",
                  contains="modified after approval")
        self.assertIn("lock_drift", self.audit_rules())
        self.assertTrue(self.ok("status.py", "--root", self.repo)["recommended_next_action"].startswith("HALT"))
        write(plan_md, original)
        self.ok("validate_contract.py", "--root", self.repo, "--stage", "02_plan", "--strict")

        self.fail("new_version.py", "--root", self.repo, "--stage", "plan", contains="--reason is required")
        self.fail("new_version.py", "--root", self.repo, "--stage", "experiments", contains="--stage plan")

    def test_run_registration_rules(self) -> None:
        self.init()
        self.gate1()
        self.nv("--stage", "plan", "--reason", "Initial plan")
        write(self.repo / "docs/plans/v1/plan.md", plan())
        self.fail("register_run.py", "--root", self.repo, "--run-id", "r0", "--kind", "pilot", "--status", "failed",
                  contains="unapproved draft")
        self.fail("register_run.py", "--root", self.repo, "--plan-version", "v9", "--allow-draft", "--run-id", "r0",
                  "--kind", "pilot", "--status", "failed", contains="not in research_state.json")
        self.nv("--stage", "plan", "--approve-current", *NOTE)
        self.fail("register_run.py", "--root", self.repo, "--run-id", "../x", "--kind", "pilot", "--status", "failed",
                  contains="Invalid run_id")

        counts = [self.reg(rid, kind, st)["engineering_retry_count"]
                  for rid, kind, st in (("f1", "pilot", "failed"), ("f2", "debug", "aborted"), ("f3", "full", "failed"))]
        self.assertEqual(counts, [1, 2, 3])
        self.fail("register_run.py", "--root", self.repo, "--run-id", "f4", "--kind", "debug", "--status", "failed",
                  contains="halt and escalate")
        res = self.reg("f4", "debug", "failed", None, "--retry-override", "User: one more try")
        self.assertEqual((res["engineering_retry_count"], res["retry_limit_exceeded"]), (1, False))

        self.fail("register_run.py", "--root", self.repo, "--run-id", "p0", "--kind", "pilot", "--status", "passed",
                  contains="lack numeric values")
        self.assertEqual(self.reg("d1", "debug", "passed")["status"], "passed")
        self.assertEqual(self.reg("p1", "pilot", "passed", {"top1_acc": 0.8})["engineering_retry_count"], 0)
        self.reg("f1", "pilot", "aborted", None, "--overwrite")
        self.assertEqual(len(self.results("v1")["revisions"]), 1)

        self.reg("bad", "pilot", "falsified", {"top1_acc": 0.3})
        self.fail("register_run.py", "--root", self.repo, "--run-id", "bad", "--kind", "pilot", "--status", "passed",
                  "--metrics-json", '{"top1_acc": 0.9}', "--overwrite", contains="falsified evidence")
        self.fail("register_run.py", "--root", self.repo, "--run-id", "p2", "--kind", "pilot", "--status", "passed",
                  "--metrics-json", '{"top1_acc": 0.9}', contains="open circuit breaker")
        summary = self.results("v1")["summary"]
        self.assertEqual((summary["passed_runs"], summary["failed_runs"], summary["aborted_runs"],
                          summary["falsified_runs"]), (2, 2, 2, 1))

    def test_dirty_working_tree_blocks_full_runs(self) -> None:
        if not self.init("--init-git")["initial_commit"]:
            self.skipTest("git identity not configured; no initial commit")
        self.gate1()
        self.gate2()
        write(self.repo / "src/model.py", "x = 1\n")
        self.fail("register_run.py", "--root", self.repo, "--run-id", "full1", "--kind", "full", "--status", "passed",
                  "--metrics-json", '{"top1_acc": 0.9}', contains="Uncommitted")
        self.assertTrue(self.reg("pilot1", "pilot", "passed", {"top1_acc": 0.9})["git_dirty"])
        self.reg("full1", "full", "passed", {"top1_acc": 0.9}, "--allow-dirty")
        record = self.results("v1")["runs"][-1]
        self.assertTrue(record["allow_dirty"] and record["git_dirty"])


class TestLifecycle(Base):
    def test_falsification_iteration_paper_and_prune(self) -> None:
        self.init()
        self.gate1()
        self.gate2()
        dataset = self.repo / "artifacts/datasets/d4j.bin"
        write(dataset, "DATA")
        trace = self.repo / "artifacts/plan_v1/run_001_pilot/trace.log"
        write(trace, "pilot trace")

        # A self-reported "passed" run that violates CB1 is auto-falsified.
        res = self.reg("run_001_pilot", "pilot", "passed", {"top1_acc": 0.42}, "--scan-artifacts")
        self.assertEqual((res["status"], res["auto_falsified_by"]), ("falsified", ["CB1"]))
        self.assertFalse((self.repo / "experiments/plan_v1/run_001_pilot").exists())
        record = self.results("v1")["runs"][0]
        self.assertEqual(record["reported_status"], "passed")
        self.assertEqual(record["artifact_files"][0]["sha256"], hashlib.sha256(b"pilot trace").hexdigest())

        status = self.ok("status.py", "--root", self.repo)
        self.assertEqual(len(status["open_circuit_breakers"]), 1)
        self.assertTrue(status["recommended_next_action"].startswith("HALT"))
        _, _, human = run("status.py", "--root", self.repo, "--human")
        self.assertIn("Open Circuit Breakers: 1", human)
        write(self.repo / "experiments/plan_v1/analysis.md", analysis("v1"))
        self.fail("new_version.py", "--root", self.repo, "--stage", "experiments", "--approve-current", *NOTE,
                  contains="Open circuit breaker")
        self.fail("new_version.py", "--root", self.repo, "--stage", "paper", contains="Gate 3 not passed")

        # Plan revision auto-resolves the circuit breaker and supersedes plan v1 everywhere.
        bumped = self.nv("--stage", "plan", "--reason", "Switch heuristic after CB1")
        self.assertEqual(bumped["from_circuit_breaker"], "experiments/plan_v1/circuit_breaker.md")
        cb = _common.read_frontmatter(self.repo / "experiments/plan_v1/circuit_breaker.md")
        self.assertEqual((cb["resolution_status"], cb["resolved_to_version"]), ("resolved", "plan_v2"))
        self.assertEqual(_common.version_status(self.state(), "plan", "v1"), "superseded")
        self.assertEqual(self.results("v1")["status"], "superseded")
        self.assertEqual(self.ok("status.py", "--root", self.repo)["open_circuit_breakers"], [])
        self.fail("register_run.py", "--root", self.repo, "--plan-version", "v1", "--run-id", "late", "--kind",
                  "pilot", "--status", "failed", contains="superseded")

        write(self.repo / "docs/plans/v2/plan.md", plan("v2", parent="v1"))
        self.nv("--stage", "plan", "--approve-current", *NOTE)
        self.reg("f1", "full", "failed")
        self.reg("run_full", "full", "passed", {"top1_acc": 0.8234})
        write(self.repo / "experiments/plan_v2/analysis.md", analysis("v2"))
        self.assertEqual(self.nv("--stage", "experiments", "--approve-current", *NOTE)["active_stage"], "04_paper")
        self.fail("register_run.py", "--root", self.repo, "--run-id", "extra", "--kind", "debug", "--status", "failed",
                  contains="frozen")

        results_path = self.repo / "experiments/plan_v2/results.json"
        original = results_path.read_text(encoding="utf-8")
        write(results_path, original.replace("0.8234", "0.9"))
        self.fail("validate_contract.py", "--root", self.repo, "--stage", "03_experiments", contains="after approval")
        write(results_path, original)

        # Paper: flexible layout, cited-only provenance, traceability and macros.
        self.nv("--stage", "paper", "--latex-template", "acm-sigconf")
        paper = self.repo / "paper/v1"
        self.assertTrue((paper / "results_macros.tex").is_file())
        tex = paper / "icse/submission.tex"
        tex.parent.mkdir()
        (paper / "main.tex").rename(tex)
        base_tex = tex.read_text(encoding="utf-8")
        write(paper / "sample-base.bib", "@article{uncited, title={Sample}, author={X}, year={2000}}\n")
        write(paper / "figures/rq1.pdf", "%PDF")

        def trace_with(claims: list, figs: list | None = None) -> None:
            write(paper / "traceability.json", json.dumps({"paper_version": "v1", "idea_version": "v1",
                                                           "plan_version": "v2", "claims": claims,
                                                           "figures_and_tables": figs or []}))

        def check(needle: str) -> None:
            self.fail("validate_contract.py", "--root", self.repo, "--stage", "04_paper", "--strict", contains=needle)

        good_claims = [
            {"claim_id": "C1", "plan_version": "v2", "run_id": "run_full", "metric_key": "top1_acc",
             "value": 82.3, "scale": 100, "decimals": 1, "macro": "TopOneAcc"},
            {"claim_id": "C0", "plan_version": "v1", "run_id": "run_001_pilot", "metric_key": "top1_acc",
             "value": 0.42, "is_historical_comparison": True, "macro": "PilotAcc"},
        ]
        good_fig = {"id": "fig1", "plan_version": "v2", "run_ids": ["run_full"], "path": "figures/rq1.pdf"}

        trace_with([])
        self.fail("new_version.py", "--root", self.repo, "--stage", "paper", "--approve-current", *NOTE,
                  contains="records no claims")
        trace_with([{**good_claims[0], "value": 0.99, "scale": 1}])
        check("value mismatch")
        trace_with([{k: v for k, v in good_claims[1].items() if k != "is_historical_comparison"}])
        check("superseded")
        trace_with([], [{**good_fig, "run_ids": ["f1"]}])
        check("failed run")
        trace_with([], [{**good_fig, "path": "figures/missing.pdf"}])
        check("missing file")
        trace_with(good_claims, [good_fig])
        check("stale")
        self.ok("sync_macros.py", "--root", self.repo)
        self.assertIn(r"\newcommand{\TopOneAcc}{82.3}", (paper / "results_macros.tex").read_text(encoding="utf-8"))
        write(tex, base_tex + "\nWe reach \\TopOneAcc\\% (pilot \\PilotAcc) \\cite[Sec.~2]{smith2024repair, ghost2026}.\n")
        check("ghost2026")
        write(tex, base_tex + "\nWe reach \\TopOneAcc\\% (pilot \\PilotAcc) \\cite{smith2024repair, zhang2025llm}.\n"
                              "% \\cite{commented2026}\n")
        report = self.ok("validate_contract.py", "--root", self.repo, "--stage", "04_paper", "--strict")
        self.assertFalse(any("never used" in w for w in report["warnings"]))
        self.nv("--stage", "paper", "--approve-current", *NOTE)

        approved_tex = tex.read_text(encoding="utf-8")
        write(tex, approved_tex + "% sneaky edit\n")
        self.assertIn("lock_drift", self.audit_rules())
        write(tex, approved_tex)

        # Pruning only touches superseded plans' heavy artifacts.
        self.fail("prune_heavy.py", "--root", self.repo, "--plan-version", "v2", "--execute", contains="superseded")
        dry = self.ok("prune_heavy.py", "--root", self.repo)
        self.assertEqual([t["plan_version"] for t in dry["targets"]], ["v1"])
        self.assertTrue(trace.is_file())
        self.ok("prune_heavy.py", "--root", self.repo, "--execute")
        self.assertFalse((self.repo / "artifacts/plan_v1").exists())
        self.assertTrue(dataset.is_file() and (self.repo / "artifacts/plan_v2/run_full").is_dir())
        self.assertIsNotNone(self.results("v1")["artifacts_pruned_at"])
        self.ok("audit_hygiene.py", "--root", self.repo)

    def test_idea_pivot_resolves_circuit_breaker_and_supersedes_paper(self) -> None:
        self.init()
        self.gate1()
        self.gate2()
        self.reg("run_001_pilot", "pilot", "falsified", {"top1_acc": 0.2})
        self.nv("--stage", "paper", "--skip-validation", "--latex-template", "generic-cs")
        res = self.nv("--stage", "ideation", "--reason", "Pivot to multi-language APR")
        self.assertEqual((res["version"], res["active_stage"]), ("v2", "01_ideation"))
        self.assertEqual(res["resolved_circuit_breaker"], "experiments/plan_v1/circuit_breaker.md")
        cb = _common.read_frontmatter(self.repo / "experiments/plan_v1/circuit_breaker.md")
        self.assertEqual(cb["resolved_to_version"], "ideation_v2")
        state = self.state()
        self.assertEqual(state["active_versions"], {"ideation": "v2", "plan": None, "paper": None})
        for key, ver in (("ideation", "v1"), ("plan", "v1"), ("paper", "v1")):
            self.assertEqual(_common.version_status(state, key, ver), "superseded")
        self.assertIn("smith2024repair", (self.repo / "docs/ideation/v2/literature.bib").read_text(encoding="utf-8"))
        status = self.ok("status.py", "--root", self.repo)
        self.assertEqual((status["open_circuit_breakers"], status["hygiene_ok"]), ([], True))


class TestHygiene(Base):
    def test_hygiene_rules_and_false_positive_guards(self) -> None:
        self.init()
        for d in (".agents", ".github", ".vscode"):
            (self.repo / d).mkdir()
        big = self.repo / "src/node_modules/pkg/big.bin"
        big.parent.mkdir(parents=True)
        with big.open("wb") as fh:
            fh.truncate(11 * 1024 * 1024)
        write(self.repo / "src/__pycache__/x.cpython-312.pyc", "cache")
        self.ok("audit_hygiene.py", "--root", self.repo)

        self.nv("--stage", "plan", "--skip-validation")
        write(self.repo / "tmp.py", "print(1)\n")
        with (self.repo / "experiments/big.bin").open("wb") as fh:
            fh.truncate(11 * 1024 * 1024)
        (self.repo / "experiments/plan_v1/run_001").mkdir(parents=True)
        (self.repo / "experiments/plan_v99").mkdir()
        (self.repo / "docs/random").mkdir()
        write(self.repo / "src/algo.py", "# \u4e2d\u6587\u6ce8\u91ca\nx = 1\n")
        write(self.repo / "docs/ideation/v1/\u7b14\u8bb0.md", "note\n")
        expected = {"root_allowlist", "max_tracked_size", "experiments_layout", "experiments_no_run_dirs",
                    "state_sync", "docs_layout", "english_only_code", "english_only_name"}
        self.assertTrue(expected <= self.audit_rules(), self.audit_rules())

        for rel in ("tmp.py", "experiments/big.bin", "src/algo.py", "docs/ideation/v1/\u7b14\u8bb0.md"):
            (self.repo / rel).unlink()
        for rel in ("experiments/plan_v1/run_001", "experiments/plan_v99", "docs/random"):
            (self.repo / rel).rmdir()
        state = self.state()
        state["hygiene"]["cjk_allowed_globs"] = ["src/fixtures/*"]
        _common.save_json(self.repo / "research_state.json", state)
        write(self.repo / "src/fixtures/zh.json", '{"text": "\u4f60\u597d"}\n')
        self.ok("audit_hygiene.py", "--root", self.repo)

        custom = self.tmp / "custom"
        self.ok("init_repo.py", "--root", custom, "--project-name", "C", "--artifacts-root", "heavy_out")
        _, payload, _ = run("audit_hygiene.py", "--root", custom)
        self.assertIn("gitignore_artifacts", {v["rule"] for v in payload["violations"]})
        with (custom / ".gitignore").open("a", encoding="utf-8") as fh:
            fh.write("heavy_out/\n")
        self.ok("audit_hygiene.py", "--root", custom)


if __name__ == "__main__":
    unittest.main()
