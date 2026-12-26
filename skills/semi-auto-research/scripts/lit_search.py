"""Zero-dependency literature search pipeline (arXiv, OpenAlex, CrossRef) with provenance BibTeX."""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import load_json, now_utc_iso, print_json, resolve_openalex_api_key  # noqa: E402
from _lit_corpus import (  # noqa: E402
    _SESSION_DIR_ENV,  # noqa: F401 - re-exported for tests
    _assign_local_ids,
    _bibtex,
    _compact_row,
    _compile_plan_queries,
    _default_session_path,
    _format_inspect_markdown,
    _load_existing_bib,
    _load_or_init_session,
    _make_key,  # noqa: F401 - re-exported for tests
    _merge_into_records,
    _parse_web_records,
    _save_session,
    _score_record,
    _select_provenance,
    _select_records,
    _verify_record_doi,
    _write_bib_blocks,
)
from _lit_legacy import _run_legacy, search  # noqa: E402,F401 - re-exported for legacy API
from _lit_setup import _check_initial_gate, _handle_check_pipeline, _handle_setup  # noqa: E402
from _lit_sources import (  # noqa: E402
    _SOURCES,
    _build_arxiv_query,  # noqa: F401 - re-exported for tests
    _build_crossref_doi_url,  # noqa: F401 - re-exported for tests
    _build_openalex_url,  # noqa: F401 - re-exported for tests
    _fetch_arxiv_ids,
    _fetch_arxiv_page,
    _fetch_openalex_page,
    _in_year_range,
    _load_json_arg,
    _norm_title,
    _normalize_arxiv_id,
    _normalize_doi,
    _rec,  # noqa: F401 - re-exported for tests
    _resolve_single_doi,
    _split_csv,
)
from _lit_venues import _classify_venue, _load_venue_catalog  # noqa: E402,F401 - re-exported for tests

_SUBCOMMANDS = frozenset({"check", "setup", "harvest", "resolve", "inspect", "export-bib"})
_INSPECT_FIELDS = (
    "local_id", "title", "authors", "year", "published", "canonical_venue", "venue",
    "venue_tier", "venue_status", "venue_evidence", "cited_by_count", "score",
    "eprint", "doi", "doi_verified", "rejected_doi", "url", "sources", "comment",
    "categories", "warnings", "summary",
)


def _load_fixture(path_arg: str | None) -> dict[str, Any] | None:
    return json.loads(Path(path_arg).read_text(encoding="utf-8")) if path_arg else None


def _cmd_harvest(args: argparse.Namespace) -> dict[str, Any]:
    # Combined unbypassable initial gate: require both OpenAlex API key and valid CrossRef contact email.
    gate = _check_initial_gate(args.openalex_api_key, args.contact_email)
    if gate["missing"]:
        return {
            "ok": False, "gate_blocked": "setup_incomplete", "missing_requirements": gate["missing"],
            "action_required": "prompt_user_for_initial_setup",
            "openalex_key_configured": bool(gate["key"]), "openalex_key_source": gate["key_source"],
            "contact_email_configured": gate["email_ok"], "contact_email_source": gate["email_source"],
            "setup_hints": gate["hints"],
        }

    plan = _load_json_arg(args.plan)
    if not isinstance(plan, dict):
        raise ValueError("Search plan must be a JSON object")
    fixture = _load_fixture(args.offline_fixture)
    topic = str(plan.get("topic") or "literature-search").strip()
    year_from = int(plan["year_from"]) if plan.get("year_from") is not None else None
    year_to = int(plan["year_to"]) if plan.get("year_to") is not None else None
    categories = [str(c).strip() for c in plan.get("arxiv_categories") or [] if str(c).strip()]
    sources = [str(s).strip().lower() for s in plan.get("sources") or ["arxiv", "openalex"] if str(s).strip()]
    bad = [s for s in sources if s not in _SOURCES]
    if bad:
        raise ValueError(f"Unsupported source(s) in plan: {', '.join(bad)}")
    limit = max(1, int(plan.get("per_query_limit") or 25))
    extra_venues = plan.get("extra_venues") if isinstance(plan.get("extra_venues"), list) else []
    catalog = _load_venue_catalog(extra_venues)
    raw_facets = plan.get("facets") if isinstance(plan.get("facets"), dict) else {}
    facets = {str(k): [str(x) for x in v if str(x).strip()] for k, v in raw_facets.items() if isinstance(v, list)}
    compiled = _compile_plan_queries(plan)

    records: list[dict[str, Any]] = []
    errors: dict[str, str] = {}
    hits: dict[str, int] = {s: 0 for s in sources}
    queries_run: dict[str, list[str]] = {s: [] for s in sources}
    arxiv_pause = False

    if "arxiv" in sources:
        for idx, spec in enumerate(compiled["arxiv"]):
            queries_run["arxiv"].append(f"[{spec['tag']}:{spec['sort_by']}] {spec['query']}")
            try:
                batch, did_http = _fetch_arxiv_page(spec["query"], spec["field"], categories, spec["sort_by"],
                                                    0, limit, args.timeout, fixture, idx=idx, pause_needed=arxiv_pause)
                arxiv_pause = arxiv_pause or did_http
                filtered = [r for r in batch if _in_year_range(r, year_from, year_to)]
                hits["arxiv"] += len(filtered)
                _merge_into_records(records, filtered, catalog)
            except (urllib.error.URLError, TimeoutError, ET.ParseError, OSError, ValueError) as exc:
                errors[f"arxiv:{spec['tag']}"] = str(exc)

    if "openalex" in sources:
        for idx, spec in enumerate(compiled["openalex"]):
            queries_run["openalex"].append(f"[{spec['tag']}:{spec['sort_by']}] {spec['query']}")
            try:
                batch = _fetch_openalex_page(spec["query"], spec["field"], year_from, year_to, None,
                                             spec["sort_by"], 1, limit, gate["key"], args.timeout, fixture, idx=idx)
                filtered = [r for r in batch if _in_year_range(r, year_from, year_to)]
                hits["openalex"] += len(filtered)
                _merge_into_records(records, filtered, catalog)
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError, ValueError) as exc:
                errors[f"openalex:{spec['tag']}"] = str(exc)

    for rec in records:
        _score_record(rec, facets)
    records.sort(key=lambda r: (r.get("score", 0.0), r.get("published") or "", r.get("cited_by_count") or 0), reverse=True)
    _assign_local_ids(records, start_idx=1)

    session_path = Path(args.session).expanduser().resolve() if args.session else _default_session_path(topic)
    now = now_utc_iso()
    _save_session(session_path, {
        "schema_version": "1.0", "topic": topic, "created_at": now, "updated_at": now, "plan": plan,
        "extra_venues": extra_venues, "stats": {"per_source_hits": hits, "queries_run": queries_run, "errors": errors},
        "records": records,
    })

    tier_counts: dict[str, int] = {}
    status_counts: dict[str, int] = {}
    for rec in records:
        tier_counts[rec.get("venue_tier", "preprint")] = tier_counts.get(rec.get("venue_tier", "preprint"), 0) + 1
        status_counts[rec.get("venue_status", "preprint")] = status_counts.get(rec.get("venue_status", "preprint"), 0) + 1

    top_n = max(1, int(args.top))
    return {
        "ok": bool(records) or len(errors) < max(sum(len(v) for v in queries_run.values()), 1),
        "session_path": session_path.as_posix(), "total_candidates": len(records),
        "returned_count": min(len(records), top_n),
        "stats": {"per_source_hits": hits, "queries_run": queries_run, "venue_tier_counts": tier_counts,
                  "venue_status_counts": status_counts, "errors": errors},
        "candidates": [_compact_row(r) for r in records[:top_n]],
    }


def _cmd_resolve(args: argparse.Namespace) -> dict[str, Any]:
    fixture = _load_fixture(args.offline_fixture)
    key, _ = resolve_openalex_api_key(args.openalex_api_key)
    session_path, session = _load_or_init_session(args.session)
    catalog = _load_venue_catalog(session.get("extra_venues") or [])
    raw_facets = (session.get("plan") or {}).get("facets")
    facets = raw_facets if isinstance(raw_facets, dict) else {}
    records: list[dict[str, Any]] = list(session.get("records") or [])
    incoming: list[dict[str, Any]] = []
    errors: dict[str, str] = {}

    arxiv_ids = [_normalize_arxiv_id(x) for x in _split_csv(args.arxiv_ids)]
    if arxiv_ids:
        try:
            incoming.extend(_fetch_arxiv_ids(arxiv_ids, args.timeout, fixture))
        except (urllib.error.URLError, TimeoutError, ET.ParseError, OSError, ValueError) as exc:
            errors["arxiv_ids"] = str(exc)

    for doi in [_normalize_doi(x) for x in _split_csv(args.dois)]:
        try:
            resolved, _ = _resolve_single_doi(doi, key, args.timeout, fixture, contact_email=args.contact_email)
            incoming.extend(resolved)
        except ValueError as exc:
            errors[f"doi:{doi}"] = str(exc)

    if args.web_records:
        incoming.extend(_parse_web_records(args.web_records))

    _, added_idxs, updated_idxs = _merge_into_records(records, incoming, catalog)
    _assign_local_ids(records)
    added_ids = [records[i]["local_id"] for i in added_idxs]
    updated_ids = [records[i]["local_id"] for i in updated_idxs]

    doi_checks: list[dict[str, Any]] = []
    if args.verify_dois:
        targets = set(_split_csv(args.verify_ids)) if args.verify_ids else None
        for rec in records:
            lid = rec.get("local_id")
            should = (bool(rec.get("doi")) and lid in targets) if targets is not None else (
                bool(rec.get("doi")) and rec.get("doi_verified") != "verified" and (
                    lid in added_ids or lid in updated_ids or "arxiv" in (rec.get("sources") or []) or bool(rec.get("eprint"))
                )
            )
            if should:
                doi_checks.append(_verify_record_doi(rec, key, args.timeout, fixture, catalog,
                                                     contact_email=args.contact_email))

    for rec in records:
        _score_record(rec, facets)
    session["records"] = records
    _save_session(session_path, session)
    warnings = [{"local_id": r["local_id"], "title": r["title"], "warnings": r["warnings"]} for r in records if r.get("warnings")]
    return {
        "ok": not errors or bool(added_ids or updated_ids or doi_checks),
        "session_path": session_path.as_posix(), "total_candidates": len(records),
        "added_ids": added_ids, "updated_ids": updated_ids, "doi_checks": doi_checks,
        "warnings": warnings, "errors": errors,
    }


def _cmd_inspect(args: argparse.Namespace) -> dict[str, Any]:
    session_path = Path(args.session).expanduser().resolve()
    selected, missing = _select_records(load_json(session_path).get("records") or [], args.ids, args.top)
    items = [{k: r.get(k) for k in _INSPECT_FIELDS} for r in selected]
    if args.format == "markdown":
        return {"ok": True, "format": "markdown", "markdown": _format_inspect_markdown(items), "missing_ids": missing}
    return {"ok": True, "session_path": session_path.as_posix(), "count": len(items), "missing_ids": missing, "items": items}


def _cmd_export_bib(args: argparse.Namespace) -> dict[str, Any]:
    session_path = Path(args.session).expanduser().resolve()
    session = load_json(session_path)
    records: list[dict[str, Any]] = list(session.get("records") or [])
    selected, missing = _select_records(records, args.ids, None)
    if not selected:
        raise ValueError("No matching local_id records found to export")

    fixture = _load_fixture(args.offline_fixture)
    key, _ = resolve_openalex_api_key(args.openalex_api_key)
    catalog = _load_venue_catalog(session.get("extra_venues") or [])
    warnings: list[str] = []
    if args.verify_dois:
        changed = False
        for rec in selected:
            if rec.get("doi") and rec.get("doi_verified") != "verified":
                res = _verify_record_doi(rec, key, args.timeout, fixture, catalog, contact_email=args.contact_email)
                changed = True
                if res["status"] == "mismatch":
                    warnings.append(f"{rec['local_id']}: rejected mismatched DOI '{res['doi']}'")
        if changed:
            session["records"] = records
            _save_session(session_path, session)

    out_path = Path(args.out_bib).expanduser().resolve()
    used, seen = _load_existing_bib(out_path, args.append)
    queried_at = now_utc_iso()
    blocks: list[str] = []
    exported_keys: list[str] = []
    skipped = 0
    for rec in selected:
        norm = _norm_title(rec.get("title") or "")
        if not norm or norm in seen:
            skipped += 1
            continue
        seen.add(norm)
        prov_source, prov_id = _select_provenance(rec)
        emit = {**rec, "provenance_source": prov_source, "provenance_id": prov_id,
                "bibtex_key": _make_key(rec.get("authors") or [], str(rec.get("year") or ""), rec.get("title") or "", used)}
        if emit.get("rejected_doi") and emit.get("doi") == emit.get("rejected_doi"):
            emit["doi"] = ""
        blocks.append(_bibtex(emit, queried_at))
        exported_keys.append(emit["bibtex_key"])
        warnings.extend(f"{rec['local_id']}: {w}" for w in rec.get("warnings") or [])

    _write_bib_blocks(out_path, blocks, args.append)
    return {
        "ok": True, "out_bib": out_path.as_posix(), "exported_count": len(blocks),
        "skipped_duplicates": skipped, "exported_keys": exported_keys, "missing_ids": missing, "warnings": warnings,
    }


def _add_api_args(parser: argparse.ArgumentParser, default_timeout: int = 20) -> None:
    parser.add_argument("--openalex-api-key", help="Explicit OpenAlex API key override (never logged).")
    parser.add_argument("--contact-email", help="Explicit CrossRef Polite Pool contact email override.")
    parser.add_argument("--timeout", type=int, default=default_timeout)
    parser.add_argument("--offline-fixture", help="JSON file with canned API payloads (testing).")


def _run_subcommand(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="lit_search.py", description="Script-first literature search pipeline.")
    sub = parser.add_subparsers(dest="command", required=True)

    _add_api_args(sub.add_parser("check", help="Check OpenAlex API key and CrossRef contact email setup."), 15)

    p_setup = sub.add_parser("setup", help="Save OpenAlex API key and/or CrossRef contact email outside any repo.")
    p_setup.add_argument("--openalex-key", nargs="?", const="", default=None, metavar="KEY")
    p_setup.add_argument("--contact-email", nargs="?", const="", default=None, metavar="EMAIL")

    p_harvest = sub.add_parser("harvest", help="Run arXiv+OpenAlex search from a plan JSON (requires setup gate).")
    p_harvest.add_argument("--plan", required=True, help="Path to plan JSON, @path, or '-' for stdin.")
    p_harvest.add_argument("--session", help="Explicit session JSON path (defaults to temp dir).")
    p_harvest.add_argument("--top", type=int, default=60, help="Number of compact candidates to print.")
    _add_api_args(p_harvest)

    p_resolve = sub.add_parser("resolve", help="Resolve IDs/DOIs/web records into a session and cross-check DOIs.")
    p_resolve.add_argument("--session", help="Session JSON path (creates a new temp session if omitted).")
    p_resolve.add_argument("--arxiv-ids", help="Comma-separated arXiv IDs.")
    p_resolve.add_argument("--dois", help="Comma-separated DOIs (OpenAlex then CrossRef Polite Pool fallback).")
    p_resolve.add_argument("--web-records", help="JSON file, @path, or '-' with verified web records.")
    p_resolve.add_argument("--verify-dois", action="store_true", help="Check DOI titles against record titles.")
    p_resolve.add_argument("--verify-ids", help="Optional CSV of local_ids to restrict --verify-dois.")
    _add_api_args(p_resolve)

    p_inspect = sub.add_parser("inspect", help="Print full metadata and abstracts for selected papers.")
    p_inspect.add_argument("--session", required=True, help="Session JSON path.")
    p_inspect.add_argument("--ids", help="Comma-separated local_ids (e.g. P001,P004).")
    p_inspect.add_argument("--top", type=int, help="Inspect top-N papers by score when --ids is omitted.")
    p_inspect.add_argument("--format", choices=("json", "markdown"), default="json")

    p_export = sub.add_parser("export-bib", help="Export provenance-tagged BibTeX for selected local_ids.")
    p_export.add_argument("--session", required=True, help="Session JSON path.")
    p_export.add_argument("--ids", required=True, help="Comma-separated local_ids to export.")
    p_export.add_argument("--out-bib", required=True, help="Destination BibTeX path.")
    p_export.add_argument("--append", action="store_true")
    p_export.add_argument("--verify-dois", action="store_true", help="Cross-check unverified DOIs before exporting.")
    _add_api_args(p_export)

    args = parser.parse_args(argv)
    try:
        dispatch = {
            "check": lambda: _handle_check_pipeline(args.openalex_api_key, args.contact_email, args.timeout,
                                                    _load_fixture(args.offline_fixture)),
            "setup": lambda: _handle_setup(args.openalex_key, args.contact_email),
            "harvest": lambda: _cmd_harvest(args),
            "resolve": lambda: _cmd_resolve(args),
            "inspect": lambda: _cmd_inspect(args),
            "export-bib": lambda: _cmd_export_bib(args),
        }
        payload = dispatch[args.command]()
    except Exception as exc:  # noqa: BLE001 - CLI boundary
        print_json({"ok": False, "error": str(exc)})
        return 1
    if args.command == "inspect" and args.format == "markdown":
        print(payload.get("markdown", ""))
        if payload.get("missing_ids"):
            print(f"\n<!-- missing_ids: {','.join(payload['missing_ids'])} -->", file=sys.stderr)
        return 0
    print_json(payload)
    return 0 if payload.get("ok") else 1


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    return _run_subcommand(raw_argv) if (raw_argv and raw_argv[0] in _SUBCOMMANDS) else _run_legacy(raw_argv)


if __name__ == "__main__":
    raise SystemExit(main())
