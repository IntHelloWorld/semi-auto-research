"""Zero-dependency literature search pipeline (arXiv, OpenAlex, CrossRef) with provenance BibTeX."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import argparse
import json
import sys
import time
import urllib.error
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import load_json, now_utc_iso, print_json, resolve_openalex_api_key, write_text_atomic  # noqa: E402
from _lit_corpus import (  # noqa: E402
    _SESSION_DIR_ENV,  # noqa: F401 - re-exported for tests
    _assign_local_ids,
    _auto_enrich_harvest,
    _bibtex,
    _compact_row,
    _compile_plan_queries,
    _count_uncapped_plan_queries,
    _default_session_path,
    _enrich_records,
    _expand_id_specs,
    _filter_records,
    _format_compact_tsv,
    _format_inspect_brief,
    _format_inspect_markdown,
    _load_existing_bib,
    _load_or_init_session,
    _make_key,  # noqa: F401 - re-exported for tests
    _merge_into_records,
    _parse_web_records,
    _resolve_dois_batch,
    _save_session,
    _score_record,
    _select_provenance,
    _select_records,
    _verify_records_dois,
    _write_bib_blocks,
)
from _lit_legacy import _run_legacy, search  # noqa: E402,F401 - re-exported for legacy API
from _lit_setup import _check_initial_gate, _handle_check_pipeline, _handle_setup  # noqa: E402
from _lit_sources import (  # noqa: E402
    _ARXIV_PAUSE_SECONDS,
    _SOURCES,
    _build_arxiv_query,  # noqa: F401 - re-exported for tests
    _build_crossref_doi_url,  # noqa: F401 - re-exported for tests
    _build_openalex_url,  # noqa: F401 - re-exported for tests
    _fetch_arxiv_ids,
    _fetch_arxiv_page,
    _fetch_openalex_page,
    _in_year_range,
    _load_fixture,
    _load_json_arg,
    _norm_title,
    _normalize_arxiv_id,
    _normalize_doi,
    _rec,  # noqa: F401 - re-exported for tests
    _split_csv,
)
from _lit_venues import _classify_venue, _load_venue_catalog  # noqa: E402,F401 - re-exported for tests

_SUBCOMMANDS = frozenset({"check", "setup", "harvest", "list", "resolve", "inspect", "export-bib"})
_INSPECT_FIELDS = (
    "local_id", "title", "authors", "year", "published", "venue_year", "canonical_venue", "venue",
    "venue_tier", "venue_status", "venue_evidence", "cited_by_count", "score",
    "eprint", "doi", "doi_verified", "rejected_doi", "url", "sources", "comment",
    "categories", "warnings", "summary",
)


def _run_arxiv_harvest(specs: list[dict[str, Any]], categories: list[str], limit: int, timeout: int,
                       fixture: dict[str, Any] | None) -> tuple[dict[int, list[dict[str, Any]]], dict[str, str], float, bool, float]:
    t0 = time.monotonic()
    batches: dict[int, list[dict[str, Any]]] = {}
    errors: dict[str, str] = {}
    pause_needed = False
    for idx, spec in enumerate(specs):
        try:
            batch, did_http = _fetch_arxiv_page(spec["query"], spec["field"], categories, spec["sort_by"],
                                                0, limit, timeout, fixture, idx=idx, pause_needed=pause_needed)
            pause_needed = pause_needed or did_http
            batches[idx] = batch
        except (urllib.error.URLError, TimeoutError, ET.ParseError, OSError, ValueError) as exc:
            errors[f"arxiv:{spec['tag']}"] = str(exc)
    done_at = time.monotonic()
    return batches, errors, round(done_at - t0, 2), pause_needed, done_at


def _run_openalex_harvest(specs: list[dict[str, Any]], year_from: int | None, year_to: int | None,
                          limit: int, key: str | None, timeout: int,
                          fixture: dict[str, Any] | None) -> tuple[dict[int, list[dict[str, Any]]], dict[str, str], float]:
    t0 = time.monotonic()
    batches: dict[int, list[dict[str, Any]]] = {}
    errors: dict[str, str] = {}

    def _one(idx: int, spec: dict[str, Any]) -> tuple[int, str, list[dict[str, Any]] | None, str | None]:
        try:
            return idx, spec["tag"], _fetch_openalex_page(
                spec["query"], spec["field"], year_from, year_to, None,
                spec["sort_by"], 1, limit, key, timeout, fixture, idx=idx,
            ), None
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError, ValueError) as exc:
            return idx, spec["tag"], None, str(exc)

    if fixture is not None or len(specs) <= 1:
        for idx, spec in enumerate(specs):
            i, tag, batch, err = _one(idx, spec)
            if err is not None:
                errors[f"openalex:{tag}"] = err
            elif batch is not None:
                batches[i] = batch
    else:
        with ThreadPoolExecutor(max_workers=min(4, len(specs))) as pool:
            for i, tag, batch, err in pool.map(lambda item: _one(item[0], item[1]), enumerate(specs)):
                if err is not None:
                    errors[f"openalex:{tag}"] = err
                elif batch is not None:
                    batches[i] = batch
    return batches, errors, round(time.monotonic() - t0, 2)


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

    if args.append and not args.session:
        raise ValueError("--append requires --session <path>")

    t0 = time.monotonic()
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
    exclude_artifacts = bool(plan.get("exclude_artifacts", True))
    extra_venues = plan.get("extra_venues") if isinstance(plan.get("extra_venues"), list) else []
    existing_created_at: str | None = None
    session_topic = topic
    records: list[dict[str, Any]] = []
    if args.append:
        session_path, existing_session = _load_or_init_session(args.session)
        records = list(existing_session.get("records") or [])
        merged_venues: list[Any] = []
        seen_venues: set[str] = set()
        for v in list(existing_session.get("extra_venues") or []) + list(extra_venues):
            vk = json.dumps(v, sort_keys=True, ensure_ascii=False)
            if vk not in seen_venues:
                seen_venues.add(vk)
                merged_venues.append(v)
        extra_venues = merged_venues
        existing_created_at = existing_session.get("created_at") or None
        if records and existing_session.get("topic"):
            session_topic = str(existing_session["topic"])
    else:
        session_path = Path(args.session).expanduser().resolve() if args.session else _default_session_path(topic)
    existing_obj_ids = {id(r) for r in records}
    prev_scores = {id(r): float(r.get("score") or 0.0) for r in records}
    catalog = _load_venue_catalog(extra_venues)
    raw_facets = plan.get("facets") if isinstance(plan.get("facets"), dict) else {}
    facets = {str(k): [str(x) for x in v if str(x).strip()] for k, v in raw_facets.items() if isinstance(v, list)}
    compiled = _compile_plan_queries(plan)
    uncapped = _count_uncapped_plan_queries(plan)
    dropped_queries = {s: uncapped[s] - len(compiled[s]) for s in sources if uncapped.get(s, 0) > len(compiled.get(s, []))}

    errors: dict[str, str] = {}
    hits: dict[str, int] = {s: 0 for s in sources}
    queries_run: dict[str, list[str]] = {
        s: [f"[{sp['tag']}:{sp['sort_by']}] {sp['query']}" for sp in compiled[s]] for s in sources
    }
    timings: dict[str, float] = {}
    arx_batches: dict[int, list[dict[str, Any]]] = {}
    oa_batches: dict[int, list[dict[str, Any]]] = {}
    arxiv_did_http = False
    arxiv_done_at = 0.0

    if fixture is None and "arxiv" in sources and "openalex" in sources:
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_arx = pool.submit(_run_arxiv_harvest, compiled["arxiv"], categories, limit, args.timeout, None)
            f_oa = pool.submit(_run_openalex_harvest, compiled["openalex"], year_from, year_to, limit, gate["key"], args.timeout, None)
            arx_batches, arx_err, timings["arxiv"], arxiv_did_http, arxiv_done_at = f_arx.result()
            oa_batches, oa_err, timings["openalex"] = f_oa.result()
            errors.update(arx_err)
            errors.update(oa_err)
    else:
        if "arxiv" in sources:
            arx_batches, arx_err, timings["arxiv"], arxiv_did_http, arxiv_done_at = _run_arxiv_harvest(compiled["arxiv"], categories, limit, args.timeout, fixture)
            errors.update(arx_err)
        if "openalex" in sources:
            oa_batches, oa_err, timings["openalex"] = _run_openalex_harvest(compiled["openalex"], year_from, year_to, limit, gate["key"], args.timeout, fixture)
            errors.update(oa_err)

    pass_added_objs: set[int] = set()
    pass_updated_objs: set[int] = set()
    for src, batches in (("arxiv", arx_batches), ("openalex", oa_batches)):
        if src not in sources:
            continue
        for idx in sorted(batches):
            filtered = [r for r in batches[idx] if _in_year_range(r, year_from, year_to)]
            hits[src] += len(filtered)
            _, added_idxs, updated_idxs = _merge_into_records(records, filtered, catalog)
            for ai in added_idxs:
                pass_added_objs.add(id(records[ai]))
            for ui in updated_idxs:
                obj_id = id(records[ui])
                if obj_id not in pass_added_objs:
                    pass_updated_objs.add(obj_id)

    filtered_artifacts = 0
    if exclude_artifacts:
        kept = [r for r in records if r.get("venue_status") != "artifact"]
        filtered_artifacts = len(records) - len(kept)
        records = kept
    surviving_ids = {id(r) for r in records}
    kept_added = pass_added_objs & surviving_ids
    kept_updated = pass_updated_objs & surviving_ids

    auto_enriched_arxiv: list[str] = []
    auto_enriched_oa: list[str] = []
    both_sources = "arxiv" in sources and "openalex" in sources
    enrich_arx_on = bool(plan.get("auto_enrich_arxiv", both_sources)) and not args.no_auto_enrich_arxiv
    enrich_oa_on = bool(plan.get("auto_enrich_openalex", both_sources)) and not args.no_auto_enrich_openalex
    if enrich_arx_on or enrich_oa_on:
        t_enr = time.monotonic()
        pause_rem = max(0.0, _ARXIV_PAUSE_SECONDS - (time.monotonic() - arxiv_done_at)) if (fixture is None and arxiv_did_http) else 0.0
        enrich_pool = (
            [r for r in records if id(r) in (kept_added | kept_updated)]
            if (args.append and existing_obj_ids) else records
        )
        auto_enriched_arxiv, auto_enriched_oa, enr_errs = _auto_enrich_harvest(
            enrich_pool, gate["key"], args.timeout, fixture, catalog,
            enrich_arxiv=enrich_arx_on,
            arxiv_limit=max(1, int(plan.get("auto_enrich_arxiv_limit") or 80)),
            enrich_openalex=enrich_oa_on,
            openalex_limit=max(1, int(plan.get("auto_enrich_openalex_limit") or 80)),
            arxiv_pause_remaining=pause_rem,
            contact_email=args.contact_email,
        )
        timings["auto_enrich"] = round(time.monotonic() - t_enr, 2)
        errors.update(enr_errs)

    for rec in records:
        new_score = _score_record(rec, facets)
        if args.append and id(rec) in prev_scores and new_score >= 0.0:
            rec["score"] = max(prev_scores[id(rec)], new_score)
    records.sort(key=lambda r: (r.get("score", 0.0), r.get("published") or "", r.get("cited_by_count") or 0), reverse=True)
    _assign_local_ids(records, start_idx=1)

    now = now_utc_iso()
    stats_obj: dict[str, Any] = {
        "per_source_hits": hits, "queries_run": queries_run, "filtered_artifacts": filtered_artifacts,
        "auto_enriched_arxiv": len(auto_enriched_arxiv),
        "auto_enriched_openalex": len(auto_enriched_oa),
        "errors": errors,
    }
    if args.append:
        stats_obj["added_count"] = len(kept_added)
        stats_obj["updated_count"] = len(kept_updated)
    if dropped_queries:
        stats_obj["dropped_queries"] = dropped_queries
    _save_session(session_path, {
        "schema_version": "1.0", "topic": session_topic, "created_at": existing_created_at or now,
        "updated_at": now, "plan": plan,
        "extra_venues": extra_venues,
        "stats": stats_obj,
        "records": records,
    })

    tier_counts: dict[str, int] = {}
    status_counts: dict[str, int] = {}
    for rec in records:
        tier_counts[rec.get("venue_tier", "preprint")] = tier_counts.get(rec.get("venue_tier", "preprint"), 0) + 1
        status_counts[rec.get("venue_status", "preprint")] = status_counts.get(rec.get("venue_status", "preprint"), 0) + 1
    timings["total"] = round(time.monotonic() - t0, 2)

    top_n = max(1, int(args.top))
    extra_ccf_a = [
        str(r["local_id"]) for r in records[top_n:]
        if r.get("venue_tier") == "ccf_a" and r.get("local_id")
    ]
    out_stats: dict[str, Any] = {
        "per_source_hits": hits, "queries_run": queries_run, "venue_tier_counts": tier_counts,
        "venue_status_counts": status_counts, "filtered_artifacts": filtered_artifacts,
        "auto_enriched_arxiv": len(auto_enriched_arxiv),
        "auto_enriched_openalex": len(auto_enriched_oa),
        "errors": errors,
    }
    if args.append:
        out_stats["added_count"] = len(kept_added)
        out_stats["updated_count"] = len(kept_updated)
    if dropped_queries:
        out_stats["dropped_queries"] = dropped_queries
    if extra_ccf_a:
        out_stats["extra_ccf_a_beyond_top"] = extra_ccf_a
    return {
        "ok": bool(records) or len(errors) < max(sum(len(v) for v in queries_run.values()), 1),
        "session_path": session_path.as_posix(), "total_candidates": len(records),
        "returned_count": min(len(records), top_n),
        "timing_seconds": timings,
        "stats": out_stats,
        "candidates": [_compact_row(r) for r in records[:top_n]],
    }


def _cmd_list(args: argparse.Namespace) -> dict[str, Any]:
    session_path = Path(args.session).expanduser().resolve()
    records = list(load_json(session_path).get("records") or [])
    kw_fields = "title" if args.title_only else args.keyword_fields
    filtered = _filter_records(
        records, tier=args.tier, status=args.status, min_score=args.min_score,
        year_from=args.year_from, year_to=args.year_to,
        venue_year_from=args.venue_year_from, venue_year_to=args.venue_year_to,
        keyword=args.keyword, keyword_any=args.keyword_any,
        keyword_fields=kw_fields, exclude_keyword=args.exclude_keyword,
        exclude_ids=args.exclude_ids,
        has_eprint=args.has_eprint, exclude_hosts=args.exclude_hosts,
        exclude_non_arxiv_preprints=args.exclude_non_arxiv_preprints,
        exclude_artifacts=not args.include_artifacts, sort_by=args.sort_by,
    )
    offset = max(0, int(args.offset))
    limit = max(1, int(args.limit))
    sliced = filtered[offset:offset + limit]
    payload: dict[str, Any] = {
        "ok": True, "session_path": session_path.as_posix(),
        "total_in_session": len(records), "matched_count": len(filtered),
        "offset": offset, "returned_count": len(sliced),
        "candidates": [_compact_row(r) for r in sliced],
    }
    if args.format == "brief":
        payload["rendered"] = _format_inspect_brief(sliced, max_abstract_chars=max(0, int(args.max_abstract_chars)))
    return payload


def _cmd_resolve(args: argparse.Namespace) -> dict[str, Any]:
    t0 = time.monotonic()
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

    dois = [_normalize_doi(x) for x in _split_csv(args.dois)]
    if dois:
        resolved_map, doi_errs, _ = _resolve_dois_batch(dois, key, args.timeout, fixture, contact_email=args.contact_email)
        for nd in dois:
            rec = resolved_map.get(nd.lower())
            if rec is not None:
                incoming.append(rec)
            else:
                errors[f"doi:{nd}"] = doi_errs.get(nd.lower(), "not found")

    if args.web_records:
        incoming.extend(_parse_web_records(args.web_records))

    _, added_idxs, updated_idxs = _merge_into_records(records, incoming, catalog)
    _assign_local_ids(records)
    added_ids = [records[i]["local_id"] for i in added_idxs]
    updated_ids = [records[i]["local_id"] for i in updated_idxs]

    timings: dict[str, float] = {}
    enriched_ids: list[str] = []
    has_incoming = bool(arxiv_ids or dois or args.web_records)
    do_enrich = bool(args.enrich or args.enrich_all or args.enrich_ids)
    if do_enrich:
        t_enr = time.monotonic()
        if args.enrich_ids:
            enrich_targets: set[str] | None = set(_expand_id_specs(args.enrich_ids))
        elif args.enrich_all or not has_incoming:
            enrich_targets = None
        else:
            enrich_targets = set(added_ids) | set(updated_ids)
        pool_recs = [r for r in records if enrich_targets is None or r.get("local_id") in enrich_targets]
        enriched_ids, enrich_errs = _enrich_records(pool_recs, key, args.timeout, fixture, catalog,
                                                    contact_email=args.contact_email)
        timings["enrich"] = round(time.monotonic() - t_enr, 2)
        errors.update(enrich_errs)

    doi_checks: list[dict[str, Any]] = []
    do_verify = bool(args.verify_dois or args.verify_ids or args.force_verify)
    if do_verify:
        t_ver = time.monotonic()
        targets = set(_expand_id_specs(args.verify_ids)) if args.verify_ids else None
        to_verify = []
        for rec in records:
            if not rec.get("doi"):
                continue
            lid = rec.get("local_id")
            if targets is not None:
                if lid in targets:
                    to_verify.append(rec)
            elif (args.force_verify or rec.get("doi_verified") != "verified") and (
                lid in added_ids or lid in updated_ids or "arxiv" in (rec.get("sources") or [])
                or bool(rec.get("eprint"))
                or (not str(rec.get("doi")).lower().startswith("10.48550/arxiv.") and not rec.get("venue"))
            ):
                to_verify.append(rec)
        doi_checks = _verify_records_dois(to_verify, key, args.timeout, fixture, catalog,
                                          contact_email=args.contact_email, force=bool(args.force_verify))
        timings["verify"] = round(time.monotonic() - t_ver, 2)

    doi_checks_summary: dict[str, int] = {}
    for chk in doi_checks:
        st = str(chk.get("status") or "unknown")
        doi_checks_summary[st] = doi_checks_summary.get(st, 0) + 1
    doi_checks_out = (
        [c for c in doi_checks if c.get("status") in ("mismatch", "error")]
        if args.compact else doi_checks
    )

    for rec in records:
        _score_record(rec, facets)
    session["records"] = records
    _save_session(session_path, session)
    all_warnings = [{"local_id": r["local_id"], "title": r["title"], "warnings": r["warnings"]} for r in records if r.get("warnings")]
    if args.verify_ids or args.enrich_ids or args.inspect_ids:
        scope_ids: set[str] | None = (
            set(_expand_id_specs(args.verify_ids)) | set(_expand_id_specs(args.enrich_ids))
            | set(_expand_id_specs(args.inspect_ids)) | set(added_ids) | set(updated_ids)
        )
    elif has_incoming and not args.enrich_all:
        scope_ids = set(added_ids) | set(updated_ids)
    else:
        scope_ids = None
    if args.compact and scope_ids is not None:
        warnings = [w for w in all_warnings if w["local_id"] in scope_ids]
        other_warnings_count = len(all_warnings) - len(warnings)
    else:
        warnings = all_warnings
        other_warnings_count = 0
    timings["total"] = round(time.monotonic() - t0, 2)
    result: dict[str, Any] = {
        "ok": not errors or bool(added_ids or updated_ids or enriched_ids or doi_checks),
        "session_path": session_path.as_posix(), "total_candidates": len(records),
        "added_ids": added_ids, "updated_ids": updated_ids,
        "enriched_count": len(enriched_ids),
        "doi_checks_summary": doi_checks_summary,
        "doi_checks": doi_checks_out, "warnings": warnings, "errors": errors,
        "timing_seconds": timings["total"],
        "timing_breakdown": timings,
    }
    if args.compact and other_warnings_count > 0:
        result["other_warnings_count"] = other_warnings_count
    if not (args.compact and len(enriched_ids) > 20):
        result["enriched_ids"] = enriched_ids
    if args.inspect_out:
        inspect_ids_csv = (
            args.inspect_ids or args.verify_ids or args.enrich_ids
            or ",".join(dict.fromkeys(added_ids + updated_ids))
        )
        out_path = Path(args.inspect_out).expanduser().resolve()
        if inspect_ids_csv:
            _, rendered, ins_count, missing = _render_inspect(
                records, inspect_ids_csv, None, args.inspect_format, None,
                args.max_abstract_chars, session_path,
            )
            text_out = rendered if rendered.endswith("\n") else rendered + "\n"
            write_text_atomic(out_path, text_out)
            result["inspect"] = {
                "format": args.inspect_format,
                "count": ins_count,
                "out_path": out_path.as_posix(),
                "bytes": len(rendered.encode("utf-8")),
                "missing_ids": missing,
                "written": True,
            }
        else:
            result["inspect"] = {
                "format": args.inspect_format, "count": 0, "out_path": out_path.as_posix(),
                "bytes": 0, "missing_ids": [], "written": False,
            }
    return result


def _render_inspect(records: list[dict[str, Any]], ids_csv: str | None, top_n: int | None,
                    fmt: str, fields_csv: str | None, max_abstract_chars: int,
                    session_path: Path) -> tuple[dict[str, Any], str, int, list[str]]:
    selected, missing = _select_records(records, ids_csv, top_n)
    fields = tuple(f for f in _split_csv(fields_csv) if f in _INSPECT_FIELDS) if fields_csv else _INSPECT_FIELDS
    items = [{k: r.get(k) for k in fields} for r in selected]
    max_abs = max(0, int(max_abstract_chars))
    if fmt == "brief":
        rendered = _format_inspect_brief(items, max_abstract_chars=max_abs)
        payload: dict[str, Any] = {"ok": True, "format": "brief", "rendered": rendered, "missing_ids": missing}
    elif fmt == "markdown":
        rendered = _format_inspect_markdown(items, max_abstract_chars=max_abs)
        payload = {"ok": True, "format": "markdown", "markdown": rendered, "missing_ids": missing}
    else:
        payload = {"ok": True, "session_path": session_path.as_posix(), "count": len(items), "missing_ids": missing, "items": items}
        rendered = json.dumps(payload, indent=2, ensure_ascii=False)
    return payload, rendered, len(items), missing


def _cmd_inspect(args: argparse.Namespace) -> dict[str, Any]:
    session_path = Path(args.session).expanduser().resolve()
    payload, rendered, count, missing = _render_inspect(
        load_json(session_path).get("records") or [], args.ids, args.top,
        args.format, args.fields, args.max_abstract_chars, session_path,
    )
    if args.out:
        out_path = Path(args.out).expanduser().resolve()
        text_out = rendered if rendered.endswith("\n") else rendered + "\n"
        write_text_atomic(out_path, text_out)
        return {
            "ok": True, "format": args.format, "count": count,
            "out_path": out_path.as_posix(), "bytes": len(rendered.encode("utf-8")),
            "missing_ids": missing, "written": True,
        }
    return payload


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
    if args.verify_dois or args.force_verify:
        to_verify = [
            rec for rec in selected
            if rec.get("doi") and (args.force_verify or rec.get("doi_verified") != "verified")
        ]
        if to_verify:
            checks = _verify_records_dois(to_verify, key, args.timeout, fixture, catalog,
                                          contact_email=args.contact_email, force=bool(args.force_verify))
            for res in checks:
                if res.get("status") == "mismatch":
                    warnings.append(f"{res['local_id']}: rejected mismatched DOI '{res['doi']}'")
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
    p_setup.add_argument("--check", action="store_true", help="Verify saved credentials immediately after setup.")
    p_setup.add_argument("--timeout", type=int, default=15)
    p_setup.add_argument("--offline-fixture", help="JSON file with canned API payloads (testing).")

    p_harvest = sub.add_parser("harvest", help="Run arXiv+OpenAlex search from a plan JSON (requires setup gate).")
    p_harvest.add_argument("--plan", required=True, help="Path to plan JSON, @path, or '-' for stdin.")
    p_harvest.add_argument("--session", help="Explicit session JSON path (defaults to temp dir).")
    p_harvest.add_argument("--append", action="store_true",
                           help="Merge new hits into an existing --session file, preserving existing local_ids.")
    p_harvest.add_argument("--top", type=int, default=50, help="Number of compact candidates to print.")
    p_harvest.add_argument("--format", choices=("json", "tsv"), default="json")
    p_harvest.add_argument("--out", help="Write formatted output to a file path and print a compact JSON confirmation.")
    p_harvest.add_argument("--no-auto-enrich-arxiv", action="store_true",
                           help="Disable automatic batched arXiv id_list enrichment for OpenAlex-only hits.")
    p_harvest.add_argument("--no-auto-enrich-openalex", action="store_true",
                           help="Disable automatic batched OpenAlex DOI enrichment for arXiv-only hits.")
    _add_api_args(p_harvest)

    p_list = sub.add_parser("list", help="Filter and view candidates inside an existing session.")
    p_list.add_argument("--session", required=True, help="Session JSON path.")
    p_list.add_argument("--tier", help="Comma-separated venue tiers (e.g. ccf_a,top_ai,preprint).")
    p_list.add_argument("--status", help="Comma-separated venue statuses (e.g. accepted_main,preprint).")
    p_list.add_argument("--min-score", type=float)
    p_list.add_argument("--year-from", type=int)
    p_list.add_argument("--year-to", type=int)
    p_list.add_argument("--venue-year-from", type=int)
    p_list.add_argument("--venue-year-to", type=int)
    p_list.add_argument("--keyword", help="Case-insensitive substring match over keyword fields.")
    p_list.add_argument("--keyword-any", help="Comma-separated case-insensitive OR substrings over keyword fields.")
    p_list.add_argument("--keyword-fields", help="Comma-separated fields for keyword matching (title,abstract,comment,venue).")
    p_list.add_argument("--title-only", action="store_true", help="Shorthand for --keyword-fields title.")
    p_list.add_argument("--exclude-keyword", help="Comma-separated case-insensitive substrings to exclude.")
    p_list.add_argument("--exclude-ids", help="Comma-separated local_ids or ranges to exclude (e.g. P001-P080,P087).")
    p_list.add_argument("--has-eprint", action="store_true", help="Keep only records that have an arXiv eprint ID.")
    p_list.add_argument("--exclude-hosts", help="Comma-separated substrings to exclude by venue/canonical_venue (or doi/url if no arXiv ID).")
    p_list.add_argument("--exclude-non-arxiv-preprints", action="store_true", help="Exclude preprint records without an arXiv eprint ID.")
    p_list.add_argument("--include-artifacts", action="store_true", help="Include repository dataset/artifact rows.")
    p_list.add_argument("--sort-by", choices=("score", "date", "citations"), default="score")
    p_list.add_argument("--offset", type=int, default=0)
    p_list.add_argument("--limit", type=int, default=50)
    p_list.add_argument("--max-abstract-chars", type=int, default=0,
                        help="Truncate abstracts in brief format (0 = default 240 chars).")
    p_list.add_argument("--format", choices=("json", "tsv", "brief"), default="json")
    p_list.add_argument("--out", help="Write formatted output to a file path and print a compact JSON confirmation.")

    p_resolve = sub.add_parser("resolve", help="Resolve IDs/DOIs/web records into a session and cross-check DOIs.")
    p_resolve.add_argument("--session", help="Session JSON path (creates a new temp session if omitted).")
    p_resolve.add_argument("--arxiv-ids", help="Comma-separated arXiv IDs.")
    p_resolve.add_argument("--dois", help="Comma-separated DOIs (OpenAlex batch with CrossRef Polite Pool fallback).")
    p_resolve.add_argument("--web-records", help="JSON file, @path, or '-' with verified web records.")
    p_resolve.add_argument("--enrich", action="store_true",
                           help="Cross-enrich newly added/updated records (or all single-source records when no new inputs are passed).")
    p_resolve.add_argument("--enrich-all", action="store_true",
                           help="Force cross-enriching all single-source records in the session.")
    p_resolve.add_argument("--enrich-ids", help="Optional CSV of local_ids to enrich (implies --enrich).")
    p_resolve.add_argument("--verify-dois", action="store_true", help="Check DOI titles against record titles.")
    p_resolve.add_argument("--verify-ids", help="Optional CSV of local_ids to verify (implies --verify-dois).")
    p_resolve.add_argument("--force-verify", action="store_true", help="Re-verify DOIs even if already verified or source-trusted.")
    p_resolve.add_argument("--compact", action="store_true",
                           help="Emit compact summary counts, showing only mismatch/error entries in doi_checks.")
    p_resolve.add_argument("--inspect-ids", help="Optional CSV of local_ids for --inspect-out.")
    p_resolve.add_argument("--inspect-format", choices=("json", "markdown", "brief"), default="markdown")
    p_resolve.add_argument("--inspect-out", help="Write formatted inspection output atomically after resolve.")
    p_resolve.add_argument("--max-abstract-chars", type=int, default=0, help="Truncate abstracts for --inspect-out.")
    _add_api_args(p_resolve)

    p_inspect = sub.add_parser("inspect", help="Print full metadata and abstracts for selected papers.")
    p_inspect.add_argument("--session", required=True, help="Session JSON path.")
    p_inspect.add_argument("--ids", help="Comma-separated local_ids (e.g. P001,P004).")
    p_inspect.add_argument("--top", type=int, help="Inspect top-N papers by score when --ids is omitted.")
    p_inspect.add_argument("--fields", help="Optional CSV of fields to include (JSON output).")
    p_inspect.add_argument("--max-abstract-chars", type=int, default=0, help="Truncate abstracts in markdown/brief views (0 = full in markdown, 240 in brief).")
    p_inspect.add_argument("--format", choices=("json", "markdown", "brief"), default="json")
    p_inspect.add_argument("--out", help="Write formatted output to a file path and print a compact JSON confirmation.")

    p_export = sub.add_parser("export-bib", help="Export provenance-tagged BibTeX for selected local_ids.")
    p_export.add_argument("--session", required=True, help="Session JSON path.")
    p_export.add_argument("--ids", required=True, help="Comma-separated local_ids to export.")
    p_export.add_argument("--out-bib", required=True, help="Destination BibTeX path.")
    p_export.add_argument("--append", action="store_true")
    p_export.add_argument("--verify-dois", action="store_true", help="Cross-check unverified DOIs before exporting.")
    p_export.add_argument("--force-verify", action="store_true", help="Re-verify all DOIs before exporting.")
    _add_api_args(p_export)

    args = parser.parse_args(argv)
    try:
        dispatch = {
            "check": lambda: _handle_check_pipeline(args.openalex_api_key, args.contact_email, args.timeout,
                                                    _load_fixture(args.offline_fixture)),
            "setup": lambda: _handle_setup(args.openalex_key, args.contact_email, check=args.check,
                                           timeout=args.timeout, fixture=_load_fixture(args.offline_fixture)),
            "harvest": lambda: _cmd_harvest(args),
            "list": lambda: _cmd_list(args),
            "resolve": lambda: _cmd_resolve(args),
            "inspect": lambda: _cmd_inspect(args),
            "export-bib": lambda: _cmd_export_bib(args),
        }
        payload = dispatch[args.command]()
    except Exception as exc:  # noqa: BLE001 - CLI boundary
        print_json({"ok": False, "error": str(exc)})
        return 1
    if args.command == "harvest" and payload.get("ok"):
        st = payload.get("stats") or {}
        if args.format == "tsv":
            dropped_note = f" | dropped_queries: {json.dumps(st['dropped_queries'])}" if st.get("dropped_queries") else ""
            append_note = f" | added: {st['added_count']} | updated: {st['updated_count']}" if "added_count" in st else ""
            extra_ccf_note = (
                f" | extra_ccf_a_beyond_top: {','.join(st['extra_ccf_a_beyond_top'])}"
                if st.get("extra_ccf_a_beyond_top") else ""
            )
            headers = [
                f"# session_path: {payload['session_path']}",
                f"# total_candidates: {payload['total_candidates']} | returned: {payload['returned_count']}{append_note} | filtered_artifacts: {st.get('filtered_artifacts', 0)} | auto_enriched_arxiv: {st.get('auto_enriched_arxiv', 0)} | auto_enriched_oa: {st.get('auto_enriched_openalex', 0)}{dropped_note}{extra_ccf_note} | timing_s: {json.dumps(payload.get('timing_seconds') or {})}",
                f"# tiers: {json.dumps(st.get('venue_tier_counts') or {})} | statuses: {json.dumps(st.get('venue_status_counts') or {})} | errors: {json.dumps(st.get('errors') or {})}",
            ]
            rendered = _format_compact_tsv(payload.get("candidates") or [], headers)
        else:
            rendered = json.dumps(payload, indent=2, ensure_ascii=False)
        if args.out:
            out_path = Path(args.out).expanduser().resolve()
            write_text_atomic(out_path, rendered if rendered.endswith("\n") else rendered + "\n")
            confirm: dict[str, Any] = {
                "ok": True, "format": args.format, "session_path": payload["session_path"],
                "total_candidates": payload["total_candidates"], "returned_count": payload["returned_count"],
                "out_path": out_path.as_posix(), "bytes": len(rendered.encode("utf-8")), "written": True,
            }
            if "added_count" in st:
                confirm["added_count"] = st["added_count"]
                confirm["updated_count"] = st["updated_count"]
            print_json(confirm)
            return 0
        print(rendered)
        return 0
    if args.command == "list" and payload.get("ok"):
        if args.format == "tsv":
            headers = [
                f"# matched: {payload['matched_count']}/{payload['total_in_session']} | offset: {payload['offset']} | returned: {payload['returned_count']}",
            ]
            rendered = _format_compact_tsv(payload.get("candidates") or [], headers)
        elif args.format == "brief":
            header = f"# matched: {payload['matched_count']}/{payload['total_in_session']} | offset: {payload['offset']} | returned: {payload['returned_count']}"
            body = str(payload.get("rendered") or "")
            rendered = f"{header}\n\n{body}" if body else header
        else:
            rendered = json.dumps(payload, indent=2, ensure_ascii=False)
        if args.out:
            out_path = Path(args.out).expanduser().resolve()
            write_text_atomic(out_path, rendered if rendered.endswith("\n") else rendered + "\n")
            print_json({
                "ok": True, "format": args.format, "matched_count": payload["matched_count"],
                "returned_count": payload["returned_count"],
                "out_path": out_path.as_posix(), "bytes": len(rendered.encode("utf-8")), "written": True,
            })
            return 0
        print(rendered)
        return 0
    if args.command == "inspect" and args.format in ("markdown", "brief") and not args.out:
        print(payload.get("markdown", "") if args.format == "markdown" else payload.get("rendered", ""))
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
