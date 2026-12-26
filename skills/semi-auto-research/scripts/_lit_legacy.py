"""Legacy single-shot CLI compatibility layer for lit_search.py."""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from _common import now_utc_iso, print_json, resolve_openalex_api_key
from _lit_corpus import _bibtex, _load_existing_bib, _make_key, _write_bib_blocks
from _lit_setup import _handle_check_openalex, _handle_set_openalex_key, _openalex_setup_hint
from _lit_sources import (
    _SOURCES,
    _RateLimitError,
    _fetch_arxiv_ids,
    _fetch_arxiv_page,
    _fetch_openalex_page,
    _in_year_range,
    _norm_title,
    _normalize_arxiv_id,
    _normalize_doi,
    _resolve_single_doi,
    _split_csv,
)


def _load_fixture(path_arg: str | None) -> dict[str, Any] | None:
    return json.loads(Path(path_arg).read_text(encoding="utf-8")) if path_arg else None


def search(args: argparse.Namespace) -> dict[str, Any]:
    """Legacy single-shot search API preserved for backward compatibility."""
    fixture = _load_fixture(args.offline_fixture)
    if args.set_openalex_key is not None:
        return _handle_set_openalex_key(args.set_openalex_key)
    if args.check_openalex:
        return _handle_check_openalex(args.openalex_api_key, args.timeout, fixture)

    arxiv_ids = [_normalize_arxiv_id(x) for x in _split_csv(args.arxiv_ids)]
    dois = [_normalize_doi(x) for x in _split_csv(args.dois)]
    if not args.query and not arxiv_ids and not dois:
        raise ValueError("Provide --query, --arxiv-ids, --dois, --set-openalex-key, or --check-openalex")
    sources = [s.strip().lower() for s in _split_csv(args.sources)]
    if args.query and any(s not in _SOURCES for s in sources):
        raise ValueError(f"Unsupported source(s); choose from {', '.join(_SOURCES)}")

    key, key_source = resolve_openalex_api_key(args.openalex_api_key)
    out_path = Path(args.out_bib).expanduser().resolve() if args.out_bib else None
    used, seen = _load_existing_bib(out_path, args.append) if out_path else (set(), set())
    queried_at, records, errors = now_utc_iso(), [], {}
    oa_429: str | None = None
    arxiv_pause = False

    def add_record(rec: dict[str, Any], filter_year: bool) -> None:
        if filter_year and not _in_year_range(rec, args.year_from, args.year_to):
            return
        norm = _norm_title(rec["title"])
        if norm and norm not in seen:
            seen.add(norm)
            rec["bibtex_key"] = _make_key(rec["authors"], rec["year"], rec["title"], used)
            rec["bibtex"] = _bibtex(rec, queried_at)
            records.append(rec)

    if arxiv_ids:
        try:
            for rec in _fetch_arxiv_ids(arxiv_ids, args.timeout, fixture):
                add_record(rec, False)
            arxiv_pause = fixture is None
        except (urllib.error.URLError, TimeoutError, ET.ParseError, OSError, ValueError) as exc:
            errors["arxiv_ids"] = str(exc)

    for doi in dois:
        try:
            resolved, oa_err = _resolve_single_doi(doi, key, args.timeout, fixture)
            if oa_err and "HTTP 429" in oa_err:
                oa_429 = oa_err
            for rec in resolved:
                add_record(rec, False)
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError, ValueError) as exc:
            if "HTTP 429" in str(exc):
                oa_429 = str(exc)
            errors[f"doi:{doi}"] = str(exc)

    categories = _split_csv(args.arxiv_categories)
    if args.query:
        for source in sources:
            try:
                for page_idx in range(args.pages):
                    if source == "arxiv":
                        batch, did_http = _fetch_arxiv_page(
                            args.query, args.arxiv_field, categories, args.sort_by,
                            args.start + page_idx * args.limit, args.limit, args.timeout, fixture,
                            idx=page_idx, pause_needed=arxiv_pause,
                        )
                        arxiv_pause = arxiv_pause or did_http
                    else:
                        batch = _fetch_openalex_page(
                            args.query, args.openalex_field, args.year_from, args.year_to, args.venue,
                            args.sort_by, args.page + page_idx, args.limit, key, args.timeout, fixture, idx=page_idx,
                        )
                    for rec in batch[:args.limit]:
                        add_record(rec, True)
                    if not batch:
                        break
            except _RateLimitError as exc:
                oa_429 = str(exc)
                errors[source] = str(exc)
            except (urllib.error.URLError, TimeoutError, ET.ParseError, json.JSONDecodeError, OSError, ValueError) as exc:
                errors[source] = str(exc)

    oa_used = bool(dois) or (bool(args.query) and "openalex" in sources)
    hints = [_openalex_setup_hint(oa_429 or "not_configured")] if (oa_used and not key) else []
    if out_path:
        _write_bib_blocks(out_path, [r["bibtex"] for r in records], args.append)
    attempted = int(bool(arxiv_ids)) + len(dois) + (len(sources) if args.query else 0)
    return {
        "ok": bool(records) or len(errors) < max(attempted, 1), "query": args.query or "",
        "queried_at": queried_at, "count": len(records), "openalex_key_configured": bool(key),
        "openalex_key_source": key_source, "setup_hints": hints, "errors": errors, "results": records,
    }


def _run_legacy(raw_argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        description=("Search arXiv/OpenAlex APIs (with CrossRef Polite Pool DOI fallback); emit provenance BibTeX. "
                     "Pipeline subcommands: check, setup, harvest, resolve, inspect, export-bib.")
    )
    parser.add_argument("--query", help="Search keywords or raw arXiv expression.")
    parser.add_argument("--sources", default="arxiv,openalex", help=f"Comma list of: {','.join(_SOURCES)}.")
    parser.add_argument("--limit", type=int, default=5)
    parser.add_argument("--sort-by", choices=("relevance", "date", "citations"), default="relevance")
    parser.add_argument("--year-from", type=int)
    parser.add_argument("--year-to", type=int)
    parser.add_argument("--pages", type=int, default=1)
    parser.add_argument("--start", type=int, default=0)
    parser.add_argument("--arxiv-field", choices=("all", "title", "abstract", "raw"), default="all")
    parser.add_argument("--arxiv-categories")
    parser.add_argument("--arxiv-ids")
    parser.add_argument("--page", type=int, default=1)
    parser.add_argument("--openalex-field", choices=("default", "title", "title_and_abstract"), default="default")
    parser.add_argument("--venue")
    parser.add_argument("--dois")
    parser.add_argument("--openalex-api-key")
    parser.add_argument("--set-openalex-key", nargs="?", const="", metavar="KEY")
    parser.add_argument("--check-openalex", action="store_true")
    parser.add_argument("--format", choices=("json", "bibtex"), default="json")
    parser.add_argument("--out-bib")
    parser.add_argument("--append", action="store_true")
    parser.add_argument("--timeout", type=int, default=15)
    parser.add_argument("--offline-fixture")
    args = parser.parse_args(raw_argv)
    if args.pages < 1 or args.limit < 1 or args.page < 1 or args.start < 0:
        print_json({"ok": False, "error": "--pages, --limit, --page must be >= 1 and --start must be >= 0"})
        return 1
    try:
        payload = search(args)
    except Exception as exc:  # noqa: BLE001 - CLI boundary
        print_json({"ok": False, "error": str(exc)})
        return 1
    if args.format == "bibtex" and "results" in payload:
        print("\n\n".join(r["bibtex"] for r in payload["results"]))
        if payload.get("errors"):
            print(f"% source_errors: {json.dumps(payload['errors'])}", file=sys.stderr)
        if payload.get("setup_hints"):
            print(f"% setup_hints: {json.dumps(payload['setup_hints'])}", file=sys.stderr)
    else:
        print_json(payload)
    return 0 if payload["ok"] else 1
