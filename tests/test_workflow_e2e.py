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
        fixture = self.tmp / "fixture.json"
        write(fixture, json.dumps({
            "dblp": {"result": {"hits": {"hit": [
                {"@id": "d1", "info": {"title": "R&D 100% Cost_Model Study.", "type": "Journal Articles",
                                       "authors": {"author": [{"text": "Ana Lee"}]}, "year": "2024",
                                       "venue": "IEEE TSE", "doi": "10.1109/x"}},
                {"@id": "d2", "info": {"title": "Conference Tool", "type": "Conference and Workshop Papers",
                                       "authors": {"author": {"text": "Bob Ray"}}, "year": "2024", "venue": "ICSE",
                                       "ee": "https://doi.org/10.1145/y"}},
                {"@id": "d3", "info": {"title": "Informal Note", "type": "Informal Publications",
                                       "authors": {"author": [{"text": "Jörg Müller"}]}, "year": "2023",
                                       "venue": "CoRR", "ee": "https://arxiv.org/abs/2301.1"}},
            ]}}},
            "arxiv": ('<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"><entry>'
                      "<id>http://arxiv.org/abs/2502.12345v2</id><published>2025-02-01T00:00:00Z</published>"
                      "<title>Neural Patch Filtering</title><author><name>Lin Chen</name></author></entry></feed>"),
            "openalex": {"results": [{"id": "https://openalex.org/W9", "display_name": "Dynamic Slicing Revisited",
                                      "publication_year": 2023, "doi": "https://doi.org/10.1000/xyz",
                                      "type": "article", "authorships": [{"author": {"display_name": "Mark Kim"}}]}]},
            "crossref": {"message": {"items": [
                {"DOI": "10.1109/x", "type": "journal-article", "title": ["R&D 100% Cost_Model Study"],
                 "author": [{"given": "Ana", "family": "Lee"}], "issued": {"date-parts": [[2024]]}},
                {"DOI": "10.1145/z", "type": "proceedings-article", "title": ["Fresh Workshop Paper"],
                 "author": [{"given": "Eve", "family": "Wu"}], "issued": {"date-parts": [[2025]]},
                 "container-title": ["ASE"]},
            ]}},
        }))
        out = self.tmp / "out.bib"
        res = self.ok("lit_search.py", "--query", "x", "--sources", "dblp,arxiv,openalex",
                      "--offline-fixture", fixture, "--out-bib", out)
        self.assertEqual(res["count"], 5)
        text = out.read_text(encoding="utf-8")
        self.assertIn(r"title = {R\&D 100\% Cost\_Model Study}", text)
        self.assertIn("@article{lee2024", text)
        self.assertIn("@inproceedings{ray2024conference", text)
        self.assertIn("@misc{muller2023informal", text)
        self.assertIn("eprint = {2502.12345}", text)
        self.ok("verify_bib.py", "--bib", out, "--require-provenance")

        res = self.ok("lit_search.py", "--query", "x", "--sources", "crossref", "--offline-fixture", fixture,
                      "--out-bib", out, "--append")
        self.assertEqual(res["count"], 1)  # duplicate title skipped
        text = out.read_text(encoding="utf-8")
        self.assertEqual(text.count("Cost\\_Model"), 1)
        self.assertIn("@inproceedings{wu2025fresh", text)
        self.ok("verify_bib.py", "--bib", out, "--require-provenance")

        used: set[str] = set()
        keys = [lit_search._make_key(["Alice Smith"], "2024", "Fault Repair", used) for _ in range(30)]
        self.assertEqual(len(set(keys)), 30)
        self.assertTrue(all(k.isalnum() for k in keys))

        bad_cases = {
            "unverified": ("@article{a1, title={T}, author={A}, year={2024}, doi={1}}\n", "verified_via"),
            "blank_gap": ("% verified_via: dblp\n\n@article{a2, title={T}, author={A}, year={2024}, doi={1}}\n",
                          "adjacent"),
            "duplicate": ("% verified_via: doi\n@article{k, title={A}, author={B}, year={1}, doi={1}}\n"
                          "% verified_via: doi\n@article{k, title={C}, author={D}, year={2}, doi={2}}\n", "Duplicate"),
            "no_locator": ("% verified_via: dblp\n@article{a3, title={T}, author={A}, year={2024}}\n", "locator"),
        }
        for name, (content, needle) in bad_cases.items():
            path = self.tmp / f"{name}.bib"
            write(path, content)
            self.fail("verify_bib.py", "--bib", path, "--require-provenance", contains=needle)
        user_bib = self.tmp / "user.bib"
        write(user_bib, "% verified_via: user_provided\n@book{b1, title={T}, author={A}, year={2020}}\n")
        self.ok("verify_bib.py", "--bib", user_bib, "--require-provenance")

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
