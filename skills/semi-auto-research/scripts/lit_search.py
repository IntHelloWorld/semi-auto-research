"""Zero-dependency literature search (arXiv, OpenAlex) emitting provenance-tagged BibTeX."""

from __future__ import annotations

import argparse
import getpass
import json
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import (  # noqa: E402
    OPENALEX_API_KEY_ENV,
    OPENALEX_SETUP_URL,
    http_get,
    load_user_config,
    mask_secret,
    now_utc_iso,
    print_json,
    resolve_openalex_api_key,
    save_user_config,
    user_config_path,
)
from verify_bib import parse_bib_file  # noqa: E402

_SOURCES = ("arxiv", "openalex")
_STOPWORDS = frozenset({"a", "an", "the", "of", "for", "on", "in", "to", "with", "and", "or", "by"})
_ATOM = "{http://www.w3.org/2005/Atom}"
_ARXIV_NS = "{http://arxiv.org/schemas/atom}"
_ARXIV_ID_RE = re.compile(r"(\d{4}\.\d{4,5}|[a-z\-]+(?:\.[A-Z]{2})?/\d{7})(?:v\d+)?", re.IGNORECASE)
_DOI_PREFIX_RE = re.compile(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", re.IGNORECASE)
_ARXIV_FIELD_PREFIX = {"all": "all", "title": "ti", "abstract": "abs"}
_ARXIV_PAUSE_SECONDS = 3.1


class _RateLimitError(ValueError):
    """Raised on HTTP 429 so callers can attach actionable setup guidance."""


def _ascii(text: str) -> str:
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")


def _norm_title(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", _ascii(title).lower())


def _collapse(text: Any) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _normalize_arxiv_id(raw: str) -> str:
    text = raw.strip()
    m = _ARXIV_ID_RE.search(text)
    if m:
        return m.group(1)
    return re.sub(r"^arxiv:\s*", "", text, flags=re.IGNORECASE).removesuffix(".pdf")


def _normalize_doi(raw: str) -> str:
    return _DOI_PREFIX_RE.sub("", raw.strip())


def _make_key(authors: list[str], year: str, title: str, used: set[str]) -> str:
    surname = (_ascii(authors[0]).split() or ["unknown"])[-1] if authors else "unknown"
    words = [w for w in re.findall(r"[a-zA-Z0-9]+", _ascii(title)) if w.lower() not in _STOPWORDS]
    base = (re.sub(r"[^a-z0-9]", "", surname.lower()) or "anon") + (re.sub(r"\D", "", year)[:4] or "nd") + \
        (words[0].lower() if words else "work")
    key, idx = base, 0
    while key in used:
        key = f"{base}{chr(ord('a') + idx)}" if idx < 26 else f"{base}{idx - 24}"
        idx += 1
    used.add(key)
    return key


def _tex(text: Any) -> str:
    """Collapse whitespace, drop braces, escape LaTeX specials (for title/author/venue)."""
    clean = _collapse(text).replace("{", "").replace("}", "")
    return re.sub(r"(?<!\\)([&%$#_])", r"\\\1", clean)


def _raw(text: Any) -> str:
    return _collapse(text).replace("{", "").replace("}", "")


def _bibtex(rec: dict[str, Any], queried_at: str) -> str:
    etype = rec["entry_type"]
    venue_field = {"article": "journal", "inproceedings": "booktitle"}.get(etype, "howpublished")
    lines = [f"% verified_via: {rec['source']} | queried_at: {queried_at} | id: {rec['id'] or 'unknown'}",
             f"@{etype}{{{rec['bibtex_key']},",
             f"  title = {{{_tex(rec['title'])}}},",
             f"  author = {{{' and '.join(_tex(a) for a in rec['authors']) or 'Unknown'}}},",
             f"  year = {{{_raw(rec['year'])}}},"]
    if rec.get("venue"):
        lines.append(f"  {venue_field} = {{{_tex(rec['venue'])}}},")
    for field in ("eprint", "doi", "url"):
        if rec.get(field):
            lines.append(f"  {field} = {{{_raw(rec[field])}}},")
    if rec.get("eprint"):
        lines.append("  archiveprefix = {arXiv},")
    return "\n".join(lines + ["}"])


def _rec(source: str, rid: Any, etype: str, title: Any, authors: list[str], year: Any, venue: Any,
         doi: Any = "", url: Any = "", eprint: str = "", published: str = "", summary: str = "",
         comment: str = "", categories: list[str] | None = None, cited_by_count: int | None = None) -> dict[str, Any]:
    return {
        "id": str(rid or ""),
        "source": source,
        "entry_type": etype,
        "title": _collapse(title),
        "authors": [a.strip() for a in authors if a and a.strip()],
        "year": str(year or "").strip(),
        "published": published,
        "venue": _collapse(venue),
        "doi": _normalize_doi(str(doi or "")) if doi else "",
        "url": str(url or "").strip(),
        "eprint": eprint,
        "summary": _collapse(summary),
        "comment": _collapse(comment),
        "categories": categories or [],
        "cited_by_count": cited_by_count,
    }


def _openalex_setup_hint(reason: str) -> dict[str, Any]:
    cfg_path = user_config_path().as_posix()
    return {
        "source": "openalex",
        "needs_api_key": True,
        "reason": reason,
        "setup_url": OPENALEX_SETUP_URL,
        "env_var": OPENALEX_API_KEY_ENV,
        "config_path": cfg_path,
        "cli_setup": "python lit_search.py --set-openalex-key <YOUR_KEY>",
        "instructions": (
            f"Create a free OpenAlex API key at {OPENALEX_SETUP_URL} (instant signup, $1/day free budget). "
            f"Then either pass it to `python lit_search.py --set-openalex-key <YOUR_KEY>` "
            f"(stored outside the repo at {cfg_path}) or set the {OPENALEX_API_KEY_ENV} environment variable."
        ),
    }


def _reconstruct_abstract(inverted_index: Any) -> str:
    if not isinstance(inverted_index, dict) or not inverted_index:
        return ""
    words: dict[int, str] = {}
    for token, positions in inverted_index.items():
        if not isinstance(positions, list):
            continue
        for pos in positions:
            if isinstance(pos, int):
                words[pos] = str(token)
    return " ".join(words[pos] for pos in sorted(words))


def _extract_arxiv_from_openalex(item: dict[str, Any]) -> str:
    candidates: list[str] = []
    ids = item.get("ids") or {}
    if isinstance(ids, dict) and ids.get("arxiv"):
        candidates.append(str(ids["arxiv"]))
    primary = item.get("primary_location") or {}
    if isinstance(primary, dict) and primary.get("landing_page_url"):
        candidates.append(str(primary["landing_page_url"]))
    for loc in item.get("locations") or []:
        if isinstance(loc, dict) and loc.get("landing_page_url"):
            candidates.append(str(loc["landing_page_url"]))
    for cand in candidates:
        if "arxiv.org" in cand.lower():
            m = _ARXIV_ID_RE.search(cand)
            if m:
                return m.group(1)
    return ""


def _parse_arxiv(xml_text: str) -> list[dict[str, Any]]:
    out = []
    for entry in ET.fromstring(xml_text).findall(f"{_ATOM}entry"):
        url = (entry.findtext(f"{_ATOM}id") or "").strip()
        arxiv_id = _normalize_arxiv_id(url.rsplit("/abs/", 1)[-1]) if url else ""
        published = (entry.findtext(f"{_ATOM}published") or "")[:10]
        authors = [(a.findtext(f"{_ATOM}name") or "") for a in entry.findall(f"{_ATOM}author")]
        categories = [c.attrib.get("term", "").strip() for c in entry.findall(f"{_ATOM}category")
                      if c.attrib.get("term")]
        doi = (entry.findtext(f"{_ARXIV_NS}doi") or "").strip()
        comment = entry.findtext(f"{_ARXIV_NS}comment") or ""
        summary = entry.findtext(f"{_ATOM}summary") or ""
        out.append(_rec(
            "arxiv", arxiv_id, "misc", entry.findtext(f"{_ATOM}title") or "",
            authors, published[:4], "arXiv preprint",
            doi=doi, url=url, eprint=arxiv_id, published=published,
            summary=summary, comment=comment, categories=categories,
        ))
    return out


def _parse_openalex_item(item: dict[str, Any]) -> dict[str, Any]:
    kind = str(item.get("type") or "").lower()
    etype = {"article": "article", "journal-article": "article", "proceedings-article": "inproceedings"}.get(kind, "misc")
    source = (item.get("primary_location") or {}).get("source") or {}
    authors = [(a.get("author") or {}).get("display_name", "") for a in item.get("authorships") or []]
    doi = _normalize_doi(str(item.get("doi") or "")) if item.get("doi") else ""
    published = str(item.get("publication_date") or "")[:10]
    year = item.get("publication_year") or (published[:4] if published else "")
    cited = item.get("cited_by_count")
    return _rec(
        "openalex", str(item.get("id") or "").rsplit("/", 1)[-1], etype,
        item.get("display_name") or item.get("title") or "",
        authors, year, source.get("display_name") or "",
        doi=doi, url=item.get("doi") or item.get("id") or "",
        eprint=_extract_arxiv_from_openalex(item), published=published,
        summary=_reconstruct_abstract(item.get("abstract_inverted_index")),
        cited_by_count=cited if isinstance(cited, int) else None,
    )


def _parse_openalex(payload: dict[str, Any]) -> list[dict[str, Any]]:
    if isinstance(payload.get("results"), list):
        return [_parse_openalex_item(item) for item in payload["results"] if isinstance(item, dict)]
    if payload.get("id") or payload.get("display_name") or payload.get("title"):
        return [_parse_openalex_item(payload)]
    return []


def _build_arxiv_query(query: str, field: str, categories: list[str]) -> str:
    if field == "raw":
        expr = query.strip()
    else:
        prefix = _ARXIV_FIELD_PREFIX[field]
        tokens = re.findall(r'"[^"]+"|\S+', query.strip())
        expr = " AND ".join(f"{prefix}:{tok}" for tok in tokens) if tokens else query.strip()
    if categories:
        cat_expr = " OR ".join(f"cat:{c}" for c in categories)
        return f"({expr}) AND ({cat_expr})"
    return expr


def _build_arxiv_url(query: str, field: str, categories: list[str], sort_by: str, start: int, limit: int) -> str:
    expr = _build_arxiv_query(query, field, categories)
    api_sort = "submittedDate" if sort_by == "date" else "relevance"
    params = {
        "search_query": expr,
        "sortBy": api_sort,
        "sortOrder": "descending",
        "start": start,
        "max_results": limit,
    }
    return f"https://export.arxiv.org/api/query?{urllib.parse.urlencode(params)}"


def _build_openalex_url(query: str, field: str, year_from: int | None, year_to: int | None,
                        venue: str | None, sort_by: str, page: int, limit: int, api_key: str | None) -> str:
    params: dict[str, Any] = {"per-page": limit, "page": page}
    filters: list[str] = []
    if field == "default":
        params["search"] = query
    elif field == "title":
        filters.append(f"title.search:{query}")
    elif field == "title_and_abstract":
        filters.append(f"title_and_abstract.search:{query}")
    if year_from is not None:
        filters.append(f"from_publication_date:{year_from}-01-01")
    if year_to is not None:
        filters.append(f"to_publication_date:{year_to}-12-31")
    if venue:
        filters.append(f"primary_location.source.display_name.search:{venue.strip()}")
    if filters:
        params["filter"] = ",".join(filters)
    if sort_by == "date":
        params["sort"] = "publication_date:desc"
    elif sort_by == "citations":
        params["sort"] = "cited_by_count:desc"
    if api_key:
        params["api_key"] = api_key
    return f"https://api.openalex.org/works?{urllib.parse.urlencode(params, safe=':,><')}"


def _fetch_json_with_429(url: str, timeout: int, retry_once: bool = True) -> dict[str, Any]:
    try:
        body = http_get(url, timeout)
    except urllib.error.HTTPError as exc:
        raw_body = exc.read().decode("utf-8", errors="replace")
        detail = raw_body[:240]
        retry_after = None
        try:
            err_json = json.loads(raw_body)
            if isinstance(err_json, dict):
                detail = str(err_json.get("message") or err_json.get("error") or detail)
                retry_after = err_json.get("retryAfter")
        except json.JSONDecodeError:
            pass
        if exc.code == 429:
            if retry_once and isinstance(retry_after, (int, float)) and 0 < retry_after <= 3:
                time.sleep(float(retry_after))
                return _fetch_json_with_429(url, timeout, retry_once=False)
            raise _RateLimitError(f"HTTP 429: {detail}") from exc
        raise ValueError(f"HTTP {exc.code}: {detail}") from exc
    try:
        data = json.loads(body)
    except json.JSONDecodeError as exc:
        raise ValueError(f"non-JSON response ({exc.msg}): {_collapse(body)[:120]!r}") from exc
    if not isinstance(data, dict):
        raise ValueError("Expected JSON object from OpenAlex")
    return data


def _in_year_range(rec: dict[str, Any], year_from: int | None, year_to: int | None) -> bool:
    if year_from is None and year_to is None:
        return True
    try:
        year = int(str(rec.get("year") or "")[:4])
    except ValueError:
        return False
    if year_from is not None and year < year_from:
        return False
    if year_to is not None and year > year_to:
        return False
    return True


def _split_csv(raw: str | None) -> list[str]:
    if not raw:
        return []
    return [part.strip() for part in raw.split(",") if part.strip()]


def _handle_set_openalex_key(raw_key: str) -> dict[str, Any]:
    key = raw_key
    if not key:
        key = getpass.getpass("OpenAlex API key: ") if sys.stdin.isatty() else sys.stdin.readline()
    key = key.strip()
    if not key:
        raise ValueError("OpenAlex API key cannot be empty")
    cfg = load_user_config()
    cfg["openalex_api_key"] = key
    path = save_user_config(cfg)
    return {
        "ok": True,
        "action": "set_openalex_key",
        "config_path": path.as_posix(),
        "masked_key": mask_secret(key),
    }


def _handle_check_openalex(args: argparse.Namespace, fixture: dict[str, Any] | None) -> dict[str, Any]:
    key, source = resolve_openalex_api_key(args.openalex_api_key)
    cfg_path = user_config_path().as_posix()
    if source == "none" or not key:
        hint = _openalex_setup_hint("not_configured")
        return {
            "ok": False,
            "configured": False,
            "source": "none",
            "config_path": cfg_path,
            **hint,
        }
    if fixture is not None:
        if (fixture.get("errors") or {}).get("rate_limit"):
            return {
                "ok": False,
                "configured": True,
                "source": source,
                "masked_key": mask_secret(key),
                "config_path": cfg_path,
                "error": str(fixture["errors"]["rate_limit"]),
            }
        rate_limit = fixture.get("rate_limit") or {}
    else:
        url = f"https://api.openalex.org/rate-limit?api_key={urllib.parse.quote(key, safe='')}"
        try:
            rate_limit = _fetch_json_with_429(url, args.timeout, retry_once=False)
        except Exception as exc:  # noqa: BLE001 - report key status cleanly
            return {
                "ok": False,
                "configured": True,
                "source": source,
                "masked_key": mask_secret(key),
                "config_path": cfg_path,
                "error": str(exc),
                "setup_url": OPENALEX_SETUP_URL,
            }
    return {
        "ok": True,
        "configured": True,
        "source": source,
        "masked_key": mask_secret(key),
        "config_path": cfg_path,
        "rate_limit": rate_limit,
    }


def search(args: argparse.Namespace) -> dict[str, Any]:
    fixture = json.loads(Path(args.offline_fixture).read_text(encoding="utf-8")) if args.offline_fixture else None
    if args.set_openalex_key is not None:
        return _handle_set_openalex_key(args.set_openalex_key)
    if args.check_openalex:
        return _handle_check_openalex(args, fixture)

    arxiv_ids = [_normalize_arxiv_id(x) for x in _split_csv(args.arxiv_ids)]
    dois = [_normalize_doi(x) for x in _split_csv(args.dois)]
    if not args.query and not arxiv_ids and not dois:
        raise ValueError("Provide --query, --arxiv-ids, --dois, --set-openalex-key, or --check-openalex")

    sources = [s.strip().lower() for s in _split_csv(args.sources)]
    if args.query and any(s not in _SOURCES for s in sources):
        raise ValueError(f"Unsupported source(s); choose from {', '.join(_SOURCES)}")

    key, key_source = resolve_openalex_api_key(args.openalex_api_key)
    key_configured = bool(key)
    used, seen = set(), set()
    out_path = Path(args.out_bib).expanduser().resolve() if args.out_bib else None
    if out_path and args.append and out_path.is_file():
        for entry in parse_bib_file(out_path)[0]:
            used.add(entry["key"])
            seen.add(_norm_title(entry["fields"].get("title", "")))

    queried_at, records, errors = now_utc_iso(), [], {}
    openalex_used = bool(dois) or (bool(args.query) and "openalex" in sources)
    openalex_429_reason: str | None = None
    sim_errors = (fixture or {}).get("errors") or {}
    arxiv_http_calls = 0

    def add_record(rec: dict[str, Any], apply_year_filter: bool) -> None:
        if apply_year_filter and not _in_year_range(rec, args.year_from, args.year_to):
            return
        norm = _norm_title(rec["title"])
        if norm and norm not in seen:
            seen.add(norm)
            rec["bibtex_key"] = _make_key(rec["authors"], rec["year"], rec["title"], used)
            rec["bibtex"] = _bibtex(rec, queried_at)
            records.append(rec)

    if arxiv_ids:
        try:
            if fixture is not None:
                if sim_errors.get("arxiv_ids"):
                    raise ValueError(str(sim_errors["arxiv_ids"]))
                raw_xml = fixture.get("arxiv_ids") or fixture.get("arxiv") or ""
                if isinstance(raw_xml, list):
                    raw_xml = raw_xml[0] if raw_xml else ""
            else:
                url = (f"https://export.arxiv.org/api/query?id_list={urllib.parse.quote(','.join(arxiv_ids), safe=',')}"
                       f"&max_results={max(len(arxiv_ids), 1)}")
                raw_xml = http_get(url, args.timeout, "application/atom+xml")
                arxiv_http_calls += 1
            for rec in _parse_arxiv(raw_xml) if raw_xml else []:
                add_record(rec, apply_year_filter=False)
        except (urllib.error.URLError, TimeoutError, ET.ParseError, OSError, ValueError) as exc:
            errors["arxiv_ids"] = str(exc)

    if dois:
        for doi in dois:
            try:
                if fixture is not None:
                    if sim_errors.get("openalex_429"):
                        raise _RateLimitError("Simulated HTTP 429 from OpenAlex")
                    doi_map = fixture.get("dois")
                    if isinstance(doi_map, dict):
                        payload = doi_map.get(doi)
                    elif isinstance(doi_map, list):
                        payload = next((w for w in doi_map if isinstance(w, dict) and
                                        _normalize_doi(str(w.get("doi") or "")) == doi), None)
                    else:
                        payload = None
                    if not payload:
                        raise ValueError(f"DOI not found in fixture: {doi}")
                else:
                    url = f"https://api.openalex.org/works/https://doi.org/{urllib.parse.quote(doi, safe='/')}"
                    if key:
                        url += f"?api_key={urllib.parse.quote(key, safe='')}"
                    payload = _fetch_json_with_429(url, args.timeout)
                for rec in _parse_openalex(payload):
                    add_record(rec, apply_year_filter=False)
            except _RateLimitError as exc:
                openalex_429_reason = str(exc)
                errors[f"doi:{doi}"] = str(exc)
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError, ValueError) as exc:
                errors[f"doi:{doi}"] = str(exc)

    categories = _split_csv(args.arxiv_categories)
    if args.query:
        for source in sources:
            if source == "arxiv":
                try:
                    if fixture is not None and sim_errors.get("arxiv"):
                        raise ValueError(str(sim_errors["arxiv"]))
                    pages_data = fixture.get("arxiv") if fixture is not None else None
                    for page_idx in range(args.pages):
                        start = args.start + page_idx * args.limit
                        if fixture is not None:
                            if isinstance(pages_data, list):
                                raw_xml = pages_data[page_idx] if page_idx < len(pages_data) else ""
                            else:
                                raw_xml = pages_data if page_idx == 0 else ""
                        else:
                            if arxiv_http_calls > 0:
                                time.sleep(_ARXIV_PAUSE_SECONDS)
                            url = _build_arxiv_url(args.query, args.arxiv_field, categories, args.sort_by,
                                                   start, args.limit)
                            raw_xml = http_get(url, args.timeout, "application/atom+xml")
                            arxiv_http_calls += 1
                        batch = _parse_arxiv(raw_xml) if raw_xml else []
                        for rec in batch[:args.limit]:
                            add_record(rec, apply_year_filter=True)
                        if not batch:
                            break
                except (urllib.error.URLError, TimeoutError, ET.ParseError, OSError, ValueError) as exc:
                    errors["arxiv"] = str(exc)
            elif source == "openalex":
                try:
                    if fixture is not None:
                        if sim_errors.get("openalex_429"):
                            raise _RateLimitError("Simulated HTTP 429 from OpenAlex")
                        if sim_errors.get("openalex"):
                            raise ValueError(str(sim_errors["openalex"]))
                    pages_data = fixture.get("openalex") if fixture is not None else None
                    for page_idx in range(args.pages):
                        page = args.page + page_idx
                        if fixture is not None:
                            if isinstance(pages_data, list):
                                payload = pages_data[page_idx] if page_idx < len(pages_data) else {}
                            else:
                                payload = pages_data if page_idx == 0 else {}
                        else:
                            url = _build_openalex_url(
                                args.query, args.openalex_field, args.year_from, args.year_to,
                                args.venue, args.sort_by, page, args.limit, key,
                            )
                            payload = _fetch_json_with_429(url, args.timeout)
                        batch = _parse_openalex(payload) if payload else []
                        for rec in batch[:args.limit]:
                            add_record(rec, apply_year_filter=True)
                        if not batch:
                            break
                except _RateLimitError as exc:
                    openalex_429_reason = str(exc)
                    errors["openalex"] = str(exc)
                except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError, ValueError) as exc:
                    errors["openalex"] = str(exc)

    setup_hints: list[dict[str, Any]] = []
    if openalex_used and not key_configured:
        reason = openalex_429_reason or "not_configured"
        setup_hints.append(_openalex_setup_hint(reason))

    if out_path and records:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        prefix = "\n" if args.append and out_path.is_file() and out_path.stat().st_size else ""
        with out_path.open("a" if args.append else "w", encoding="utf-8", newline="\n") as fh:
            fh.write(prefix + "\n\n".join(r["bibtex"] for r in records) + "\n")

    attempted = int(bool(arxiv_ids)) + len(dois) + (len(sources) if args.query else 0)
    return {
        "ok": bool(records) or len(errors) < max(attempted, 1),
        "query": args.query or "",
        "queried_at": queried_at,
        "count": len(records),
        "openalex_key_configured": key_configured,
        "openalex_key_source": key_source,
        "setup_hints": setup_hints,
        "errors": errors,
        "results": records,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Search arXiv/OpenAlex APIs; emit provenance BibTeX.")
    parser.add_argument("--query", help="Search keywords or raw arXiv expression.")
    parser.add_argument("--sources", default="arxiv,openalex", help=f"Comma list of: {','.join(_SOURCES)}.")
    parser.add_argument("--limit", type=int, default=5, help="Max results per source per page.")
    parser.add_argument("--sort-by", choices=("relevance", "date", "citations"), default="relevance")
    parser.add_argument("--year-from", type=int, help="Minimum publication year (inclusive).")
    parser.add_argument("--year-to", type=int, help="Maximum publication year (inclusive).")
    parser.add_argument("--pages", type=int, default=1, help="Number of pages to fetch per source.")
    parser.add_argument("--start", type=int, default=0, help="arXiv starting result offset.")
    parser.add_argument("--arxiv-field", choices=("all", "title", "abstract", "raw"), default="all")
    parser.add_argument("--arxiv-categories", help="Comma-separated arXiv categories (e.g. cs.SE,cs.AI).")
    parser.add_argument("--arxiv-ids", help="Comma-separated arXiv IDs for exact lookup.")
    parser.add_argument("--page", type=int, default=1, help="OpenAlex starting page (1-indexed).")
    parser.add_argument("--openalex-field", choices=("default", "title", "title_and_abstract"), default="default")
    parser.add_argument("--venue", help="OpenAlex venue display name filter.")
    parser.add_argument("--dois", help="Comma-separated DOIs for free OpenAlex single-entity lookup.")
    parser.add_argument("--openalex-api-key", help="Explicit OpenAlex API key override (never logged).")
    parser.add_argument("--set-openalex-key", nargs="?", const="", metavar="KEY",
                        help="Save OpenAlex API key to local user config (outside any repo).")
    parser.add_argument("--check-openalex", action="store_true",
                        help="Verify OpenAlex API key status and remaining daily budget (0 credits).")
    parser.add_argument("--format", choices=("json", "bibtex"), default="json")
    parser.add_argument("--out-bib", help="Write (or --append, deduplicated) BibTeX to this file.")
    parser.add_argument("--append", action="store_true")
    parser.add_argument("--timeout", type=int, default=15)
    parser.add_argument("--offline-fixture", help="JSON file with canned API payloads (testing).")
    args = parser.parse_args(argv)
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


if __name__ == "__main__":
    raise SystemExit(main())
