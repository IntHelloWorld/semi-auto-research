"""Zero-dependency literature search pipeline (arXiv, DBLP, OpenAlex, CrossRef) with provenance BibTeX."""

from __future__ import annotations

import argparse
import difflib
import getpass
import json
import math
import os
import re
import sys
import tempfile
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
    load_json,
    load_user_config,
    mask_secret,
    now_utc_iso,
    print_json,
    resolve_openalex_api_key,
    save_user_config,
    skill_root,
    user_config_path,
    write_text_atomic,
)
from verify_bib import parse_bib_file  # noqa: E402

_SOURCES = ("arxiv", "openalex", "dblp")
_SUBCOMMANDS = frozenset({"check", "setup", "harvest", "resolve", "inspect", "export-bib"})
_PROVENANCE_PRIORITY = ("openalex", "dblp", "crossref", "arxiv", "web_search", "doi", "user_provided")
_OFFICIAL_SOURCES = frozenset({"openalex", "dblp", "crossref"})
_STOPWORDS = frozenset({"a", "an", "the", "of", "for", "on", "in", "to", "with", "and", "or", "by"})
_ATOM = "{http://www.w3.org/2005/Atom}"
_ARXIV_NS = "{http://arxiv.org/schemas/atom}"
_ARXIV_ID_RE = re.compile(r"(\d{4}\.\d{4,5}|[a-z\-]+(?:\.[A-Z]{2})?/\d{7})(?:v\d+)?", re.IGNORECASE)
_DOI_PREFIX_RE = re.compile(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", re.IGNORECASE)
_ARXIV_FIELD_PREFIX = {"all": "all", "title": "ti", "abstract": "abs"}
_ARXIV_PAUSE_SECONDS = 3.1
_DBLP_PAUSE_SECONDS = 1.0
_SESSION_DIR_ENV = "SEMI_AUTO_RESEARCH_LIT_SESSION_DIR"
_TITLE_MERGE_THRESHOLD = 0.60
_DOI_VERIFY_THRESHOLD = 0.90

_PREPRINT_VENUES = frozenset({
    "", "arxiv", "arxiv preprint", "corr", "biorxiv", "medrxiv", "ssrn", "research square", "zenodo",
})
_ACCEPT_CUE_RE = re.compile(
    r"\b(?:accepted|published|to appear|appears in|camera[- ]ready|proceedings of|proc\.\s*of|"
    r"oral|spotlight|presented at)\b",
    re.IGNORECASE,
)
_UNDER_REVIEW_CUE_RE = re.compile(
    r"\b(?:under review|submitted to|in submission)\b",
    re.IGNORECASE,
)
_REVIEW_CUE_RE = re.compile(
    r"\b(?:under review|submitted to|in submission|preprint)\b",
    re.IGNORECASE,
)
_WORKSHOP_CUE_RE = re.compile(r"\bworkshop\b", re.IGNORECASE)
_OTHER_TRACK_CUE_RE = re.compile(
    r"\b(?:findings|nier|demo|demonstration|industry track|companion|vision paper|doctoral|short paper)\b",
    re.IGNORECASE,
)
_YEAR_4_RE = re.compile(r"\b(20[2-3]\d)\b")
_YEAR_2_RE = re.compile(r"(?<=[A-Za-z])['\u2019-]?([2-3]\d)\b")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_DBLP_AUTHOR_SUFFIX_RE = re.compile(r"\s+\d{4}$")
_ABBREV_DOT_RE = re.compile(r"\b(Proc|e\.g|i\.e|et al|Dr|Prof|Vol|No|pp|cf|vs|Fig|Tab)\.\s+", re.IGNORECASE)
_CLAUSE_SPLIT_RE = re.compile(r"\.\s+|;\s+|\n+")
_DEFAULT_COMMENT_VENUES = (
    "ICSE", "FSE", "ASE", "ISSTA", "OOPSLA", "PLDI", "POPL",
    "NeurIPS", "ICML", "ACL", "AAAI", "IJCAI", "CCS", "USENIX", "ICLR", "EMNLP",
)
_TIER_SCORE = {
    ("ccf_a", "accepted_main"): 4.0,
    ("top_ai", "accepted_main"): 3.5,
    ("custom", "accepted_main"): 3.0,
    ("other_peer_reviewed", "accepted_main"): 1.5,
}


class _RateLimitError(ValueError):
    """Raised on HTTP 429 so callers can attach actionable setup guidance."""


class _BotChallengeError(ValueError):
    """Raised when an API endpoint returns an HTML anti-bot challenge instead of JSON."""


def _ascii(text: str) -> str:
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")


def _norm_title(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", _ascii(title).lower())


def _title_ratio(a: str, b: str) -> float:
    na, nb = _norm_title(a), _norm_title(b)
    if not na or not nb:
        return 0.0
    return difflib.SequenceMatcher(None, na, nb).ratio()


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


def _split_csv(raw: str | None) -> list[str]:
    if not raw:
        return []
    return [part.strip() for part in raw.split(",") if part.strip()]


def _bibtex(rec: dict[str, Any], queried_at: str) -> str:
    etype = rec["entry_type"]
    venue_field = {"article": "journal", "inproceedings": "booktitle"}.get(etype, "howpublished")
    prov_source = rec.get("provenance_source") or rec["source"]
    prov_id = rec.get("provenance_id") or rec["id"] or "unknown"
    lines = [
        f"% verified_via: {prov_source} | queried_at: {queried_at} | id: {prov_id}",
        f"@{etype}{{{rec['bibtex_key']},",
        f"  title = {{{_tex(rec['title'])}}},",
        f"  author = {{{' and '.join(_tex(a) for a in rec['authors']) or 'Unknown'}}},",
        f"  year = {{{_raw(rec['year'])}}},",
    ]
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
         comment: str = "", categories: list[str] | None = None, cited_by_count: int | None = None,
         dblp_stream: str = "") -> dict[str, Any]:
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
        "eprint": _normalize_arxiv_id(eprint) if eprint else "",
        "summary": _collapse(summary),
        "comment": _collapse(comment),
        "categories": categories or [],
        "cited_by_count": cited_by_count,
        "dblp_stream": dblp_stream,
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
        "cli_setup": "python lit_search.py setup --openalex-key <YOUR_KEY>",
        "instructions": (
            f"Create a free OpenAlex API key at {OPENALEX_SETUP_URL} (instant signup, $1/day free budget). "
            f"Then either pass it to `python lit_search.py setup --openalex-key <YOUR_KEY>` "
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


def _extract_arxiv_from_urls(candidates: list[str]) -> str:
    for cand in candidates:
        if cand and "arxiv.org" in cand.lower():
            m = _ARXIV_ID_RE.search(cand)
            if m:
                return m.group(1)
    return ""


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
    return _extract_arxiv_from_urls(candidates)


def _strip_html(text: str) -> str:
    return _collapse(_HTML_TAG_RE.sub(" ", text or ""))


# ---------------------------------------------------------------- source parsers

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


def _extract_dblp_authors(info: dict[str, Any]) -> list[str]:
    raw_authors = (info.get("authors") or {}).get("author")
    if raw_authors is None:
        return []
    items = raw_authors if isinstance(raw_authors, list) else [raw_authors]
    out: list[str] = []
    for item in items:
        if isinstance(item, dict):
            name = str(item.get("text") or item.get("@text") or "")
        else:
            name = str(item or "")
        cleaned = _DBLP_AUTHOR_SUFFIX_RE.sub("", _collapse(name)).strip()
        if cleaned:
            out.append(cleaned)
    return out


def _parse_dblp(payload: dict[str, Any]) -> list[dict[str, Any]]:
    hits_obj = (payload.get("result") or {}).get("hits") or {}
    raw_hits = hits_obj.get("hit")
    if not raw_hits:
        return []
    hits = raw_hits if isinstance(raw_hits, list) else [raw_hits]
    out: list[dict[str, Any]] = []
    for hit in hits:
        if not isinstance(hit, dict):
            continue
        info = hit.get("info") or {}
        if not isinstance(info, dict):
            continue
        title = _collapse(info.get("title") or "").rstrip(".")
        if not title:
            continue
        key = str(info.get("key") or hit.get("@id") or "")
        stream_parts = key.split("/")
        dblp_stream = "/".join(stream_parts[:2]) if len(stream_parts) >= 2 and stream_parts[0] in ("conf", "journals") else ""
        raw_venue = info.get("venue")
        if isinstance(raw_venue, list):
            venue = _collapse(" ".join(str(v) for v in raw_venue if v))
        else:
            venue = _collapse(raw_venue or "")
        year = str(info.get("year") or "").strip()
        raw_type = str(info.get("type") or "").lower()
        is_corr = venue.lower() == "corr" or dblp_stream.lower() == "journals/corr"
        if is_corr:
            venue = "arXiv preprint"
            etype = "misc"
        elif "conference" in raw_type or "workshop" in raw_type:
            etype = "inproceedings"
        elif "journal" in raw_type:
            etype = "article"
        else:
            etype = "misc"
        ee_raw = info.get("ee")
        ee_list = [str(x) for x in ee_raw] if isinstance(ee_raw, list) else ([str(ee_raw)] if ee_raw else [])
        eprint = _extract_arxiv_from_urls(ee_list)
        doi = _normalize_doi(str(info.get("doi") or "")) if info.get("doi") else ""
        url = str(info.get("url") or (ee_list[0] if ee_list else "")).strip()
        out.append(_rec(
            "dblp", key, etype, title, _extract_dblp_authors(info), year, venue,
            doi=doi, url=url, eprint=eprint, published=year, dblp_stream=dblp_stream,
        ))
    return out


def _parse_crossref_item(payload: dict[str, Any]) -> list[dict[str, Any]]:
    msg = payload.get("message") if isinstance(payload.get("message"), dict) else payload
    if not isinstance(msg, dict):
        return []
    titles = msg.get("title") or []
    title = titles[0] if isinstance(titles, list) and titles else (titles if isinstance(titles, str) else "")
    if not title:
        return []
    authors: list[str] = []
    for a in msg.get("author") or []:
        if isinstance(a, dict):
            full = _collapse(f"{a.get('given', '')} {a.get('family', '')}")
            if full:
                authors.append(full)
    year, published = "", ""
    for date_key in ("published-print", "published-online", "issued", "created"):
        parts = ((msg.get(date_key) or {}).get("date-parts") or [])
        if parts and isinstance(parts[0], list) and parts[0]:
            nums = [int(p) for p in parts[0] if isinstance(p, int)]
            if nums:
                year = str(nums[0])
                published = "-".join(f"{n:04d}" if i == 0 else f"{n:02d}" for i, n in enumerate(nums[:3]))
                break
    containers = msg.get("container-title") or []
    venue = containers[0] if isinstance(containers, list) and containers else (containers if isinstance(containers, str) else "")
    kind = str(msg.get("type") or "").lower()
    etype = {"journal-article": "article", "proceedings-article": "inproceedings"}.get(kind, "misc")
    doi = _normalize_doi(str(msg.get("DOI") or msg.get("doi") or ""))
    url = str(msg.get("URL") or msg.get("url") or (f"https://doi.org/{doi}" if doi else "")).strip()
    abstract = _strip_html(str(msg.get("abstract") or ""))
    return [_rec("crossref", doi, etype, title, authors, year, venue, doi=doi, url=url,
                 published=published, summary=abstract)]


# ---------------------------------------------------------------- URL builders & HTTP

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


def _build_dblp_url(query: str, limit: int, offset: int = 0) -> str:
    params = {"q": query, "format": "json", "h": limit, "f": offset}
    return f"https://dblp.org/search/publ/api?{urllib.parse.urlencode(params)}"


def _fetch_json_with_429(url: str, timeout: int, retry_once: bool = True, source_name: str = "API") -> dict[str, Any]:
    try:
        body = http_get(url, timeout)
    except urllib.error.HTTPError as exc:
        raw_body = exc.read().decode("utf-8", errors="replace")
        detail = raw_body[:240].strip() or str(getattr(exc, "reason", "") or ("Too Many Requests" if exc.code == 429 else ""))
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
                return _fetch_json_with_429(url, timeout, retry_once=False, source_name=source_name)
            raise _RateLimitError(f"HTTP 429: {detail}") from exc
        raise ValueError(f"HTTP {exc.code}: {detail}") from exc
    return _decode_json_object(body, source_name)


def _decode_json_object(body: str, source_name: str = "API") -> dict[str, Any]:
    try:
        data = json.loads(body)
    except json.JSONDecodeError as exc:
        head = body[:600].lstrip().lower()
        if (
            head.startswith("<!doctype html")
            or head.startswith("<html")
            or any(tok in head for tok in ("not a bot", "anubis", "captcha", "verify you are human"))
        ):
            raise _BotChallengeError(
                f"{source_name} returned an anti-bot HTML challenge instead of JSON"
            ) from exc
        raise ValueError(f"non-JSON response ({exc.msg}) from {source_name}: {_collapse(body)[:120]!r}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object from {source_name}")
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


def _load_json_arg(spec: str) -> Any:
    if spec == "-":
        return json.loads(sys.stdin.read())
    path = Path(spec[1:] if spec.startswith("@") else spec).expanduser()
    return load_json(path)


def _resolve_single_doi(doi: str, key: str | None, timeout: int,
                        fixture: dict[str, Any] | None) -> tuple[list[dict[str, Any]], str | None]:
    """Lookup one DOI via OpenAlex (0-credit single entity), falling back to CrossRef."""
    norm_doi = _normalize_doi(doi)
    sim_errors = (fixture or {}).get("errors") or {}
    oa_error: str | None = None
    try:
        if fixture is not None:
            if sim_errors.get("openalex_429"):
                raise _RateLimitError("Simulated HTTP 429 from OpenAlex")
            doi_map = fixture.get("dois")
            if isinstance(doi_map, dict):
                payload = doi_map.get(norm_doi)
            elif isinstance(doi_map, list):
                payload = next((w for w in doi_map if isinstance(w, dict) and
                                _normalize_doi(str(w.get("doi") or "")) == norm_doi), None)
            else:
                payload = None
            if not payload:
                raise ValueError(f"DOI not found in OpenAlex fixture: {norm_doi}")
        else:
            url = f"https://api.openalex.org/works/https://doi.org/{urllib.parse.quote(norm_doi, safe='/')}"
            if key:
                url += f"?api_key={urllib.parse.quote(key, safe='')}"
            payload = _fetch_json_with_429(url, timeout, source_name="OpenAlex")
        parsed = _parse_openalex(payload)
        if parsed:
            return parsed, None
    except _RateLimitError as exc:
        oa_error = str(exc)
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError, ValueError) as exc:
        oa_error = str(exc)

    try:
        if fixture is not None:
            cr_map = fixture.get("crossref_dois")
            payload = cr_map.get(norm_doi) if isinstance(cr_map, dict) else None
            if not payload:
                raise ValueError(f"DOI not found in CrossRef fixture: {norm_doi}")
        else:
            cr_url = f"https://api.crossref.org/works/{urllib.parse.quote(norm_doi, safe='')}"
            payload = _fetch_json_with_429(cr_url, timeout, source_name="CrossRef")
        parsed = _parse_crossref_item(payload)
        if parsed:
            return parsed, oa_error
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError, ValueError) as cr_exc:
        detail = f"OpenAlex: {oa_error}; CrossRef: {cr_exc}" if oa_error else str(cr_exc)
        raise ValueError(detail) from cr_exc
    raise ValueError(oa_error or f"DOI lookup returned empty result: {norm_doi}")


# ---------------------------------------------------------------- venue registry & classification

def _compile_venue_entry(raw: dict[str, Any]) -> dict[str, Any]:
    canonical = str(raw.get("canonical") or "").strip()
    tier = str(raw.get("tier") or "custom").strip()
    streams = [str(s).strip().lower() for s in raw.get("dblp_streams") or [] if str(s).strip()]
    ci_aliases = [str(a).strip() for a in raw.get("aliases") or [] if str(a).strip()]
    cs_aliases = [str(a).strip() for a in raw.get("case_sensitive_aliases") or [] if str(a).strip()]
    if canonical and canonical not in ci_aliases and canonical not in cs_aliases:
        cs_aliases.append(canonical) if canonical.isupper() and len(canonical) <= 5 else ci_aliases.append(canonical)
    patterns: list[re.Pattern[str]] = []
    for alias in sorted(ci_aliases, key=len, reverse=True):
        patterns.append(re.compile(rf"(?<![A-Za-z0-9]){re.escape(alias)}(?![A-Za-z0-9])", re.IGNORECASE))
    for alias in sorted(cs_aliases, key=len, reverse=True):
        patterns.append(re.compile(rf"(?<![A-Za-z0-9]){re.escape(alias)}(?![A-Za-z0-9])"))
    return {"canonical": canonical, "tier": tier, "dblp_streams": streams, "patterns": patterns}


def _load_venue_catalog(extra_venues: list[Any] | None = None) -> list[dict[str, Any]]:
    catalog_path = skill_root() / "assets" / "venues.json"
    entries: list[dict[str, Any]] = []
    if catalog_path.is_file():
        data = load_json(catalog_path)
        for item in data.get("venues") or []:
            if isinstance(item, dict) and item.get("canonical"):
                entries.append(_compile_venue_entry(item))
    for item in extra_venues or []:
        if isinstance(item, str) and item.strip():
            s = item.strip()
            entries.append(_compile_venue_entry({"canonical": s, "tier": "custom", "aliases": [s]}))
        elif isinstance(item, dict) and item.get("canonical"):
            entries.append(_compile_venue_entry(item))
    return entries


def _match_venue_in_text(text: str, catalog: list[dict[str, Any]], dblp_stream: str = "") -> dict[str, Any] | None:
    if dblp_stream:
        stream_low = dblp_stream.lower()
        for entry in catalog:
            if stream_low in entry["dblp_streams"]:
                return entry
    for entry in catalog:
        for pat in entry["patterns"]:
            if pat.search(text):
                return entry
    return None


def _extract_clause_year(clause: str, fallback: str = "") -> str:
    m4 = _YEAR_4_RE.search(clause)
    if m4:
        return m4.group(1)
    m2 = _YEAR_2_RE.search(clause)
    if m2:
        return f"20{m2.group(1)}"
    return fallback[:4] if fallback else ""


def _split_comment_clauses(comment: str) -> list[str]:
    sentinel = "\x00"
    protected = _ABBREV_DOT_RE.sub(lambda m: m.group(0).replace(". ", f".{sentinel}"), comment)
    clauses = _CLAUSE_SPLIT_RE.split(protected)
    return [_collapse(c.replace(sentinel, " ")) for c in clauses if _collapse(c.replace(sentinel, " "))]


def _classify_track(text: str, is_comment: bool = False) -> str:
    if _WORKSHOP_CUE_RE.search(text):
        return "accepted_workshop"
    if _OTHER_TRACK_CUE_RE.search(text):
        if is_comment or not re.search(r"\bvision paper\b", text, re.IGNORECASE):
            return "accepted_other_track"
    return "accepted_main"


def _classify_venue(rec: dict[str, Any], catalog: list[dict[str, Any]]) -> dict[str, Any]:
    raw_venue = _collapse(rec.get("venue") or "")
    dblp_stream = str(rec.get("dblp_stream") or "").strip()
    is_official_venue = bool(raw_venue) and raw_venue.lower() not in _PREPRINT_VENUES

    if is_official_venue or (dblp_stream and dblp_stream.lower() != "journals/corr"):
        matched = _match_venue_in_text(raw_venue, catalog, dblp_stream=dblp_stream)
        evidence = next((s for s in ("dblp", "openalex", "crossref") if s in (rec.get("sources") or [rec.get("source")])),
                        rec.get("source") or "none")
        year = _extract_clause_year(raw_venue, str(rec.get("year") or ""))
        status = _classify_track(raw_venue, is_comment=False)
        if matched:
            rec["canonical_venue"] = f"{matched['canonical']} {year}".strip()
            rec["venue_tier"] = matched["tier"]
        else:
            rec["canonical_venue"] = raw_venue
            rec["venue_tier"] = "other_peer_reviewed"
        rec["venue_status"] = status
        rec["venue_evidence"] = evidence
        return rec

    comment = _collapse(rec.get("comment") or "")
    if comment:
        clauses = _split_comment_clauses(comment)
        saw_review = False
        for clause in clauses:
            has_review = bool(_REVIEW_CUE_RE.search(clause))
            has_accept = bool(_ACCEPT_CUE_RE.search(clause))
            matched = _match_venue_in_text(clause, catalog)
            year = _extract_clause_year(clause, "")
            if _UNDER_REVIEW_CUE_RE.search(clause):
                saw_review = True
            if (has_accept or (matched and year)) and not has_review:
                if matched:
                    year_out = year or str(rec.get("year") or "")[:4]
                    rec["canonical_venue"] = f"{matched['canonical']} {year_out}".strip()
                    rec["venue_tier"] = matched["tier"]
                    rec["venue_status"] = _classify_track(clause, is_comment=True)
                    rec["venue_evidence"] = "arxiv_comment"
                    return rec
                if has_accept:
                    rec["canonical_venue"] = clause[:80]
                    rec["venue_tier"] = "other_peer_reviewed"
                    rec["venue_status"] = _classify_track(clause, is_comment=True)
                    rec["venue_evidence"] = "arxiv_comment"
                    return rec
        if saw_review:
            rec["canonical_venue"] = "arXiv preprint"
            rec["venue_tier"] = "preprint"
            rec["venue_status"] = "under_review"
            rec["venue_evidence"] = "arxiv_comment"
            return rec

    rec["canonical_venue"] = "arXiv preprint" if rec.get("eprint") else (raw_venue or "unknown")
    rec["venue_tier"] = "preprint"
    rec["venue_status"] = "preprint"
    rec["venue_evidence"] = "none"
    return rec


# ---------------------------------------------------------------- merging, scoring, DOI verification

def _init_merged(rec: dict[str, Any]) -> dict[str, Any]:
    out = dict(rec)
    out["sources"] = [rec["source"]] if rec.get("source") else []
    out["source_ids"] = {rec["source"]: rec["id"]} if rec.get("source") and rec.get("id") else {}
    out["warnings"] = list(rec.get("warnings") or [])
    out["doi_verified"] = str(rec.get("doi_verified") or "")
    out["rejected_doi"] = str(rec.get("rejected_doi") or "")
    return out


def _find_merge_target(incoming: dict[str, Any], records: list[dict[str, Any]]) -> int | None:
    inc_ep = incoming.get("eprint") or ""
    inc_doi = (incoming.get("doi") or "").lower()
    inc_norm = _norm_title(incoming.get("title") or "")
    for idx, cur in enumerate(records):
        if inc_ep and cur.get("eprint") == inc_ep:
            return idx
    if inc_doi:
        for idx, cur in enumerate(records):
            cur_doi = (cur.get("doi") or "").lower()
            if cur_doi == inc_doi and _title_ratio(cur.get("title") or "", incoming.get("title") or "") >= _TITLE_MERGE_THRESHOLD:
                return idx
    if inc_norm:
        for idx, cur in enumerate(records):
            if _norm_title(cur.get("title") or "") == inc_norm:
                return idx
    return None


def _merge_two(cur: dict[str, Any], inc: dict[str, Any]) -> bool:
    """Merge `inc` into `cur` in place; return True if any field changed."""
    before = json.dumps(cur, sort_keys=True, ensure_ascii=False)
    src = inc.get("source") or ""
    if src and src not in cur["sources"]:
        cur["sources"].append(src)
    if src and inc.get("id"):
        cur["source_ids"][src] = inc["id"]

    # Official venue/type wins over preprint placeholder
    inc_venue = _collapse(inc.get("venue") or "")
    cur_venue = _collapse(cur.get("venue") or "")
    if inc_venue and inc_venue.lower() not in _PREPRINT_VENUES:
        if cur_venue.lower() in _PREPRINT_VENUES or src in _OFFICIAL_SOURCES:
            cur["venue"] = inc_venue
    if inc.get("entry_type") in ("inproceedings", "article") and (
        cur.get("entry_type") not in ("inproceedings", "article") or src in _OFFICIAL_SOURCES
    ):
        cur["entry_type"] = inc["entry_type"]
    if inc.get("dblp_stream") and not cur.get("dblp_stream"):
        cur["dblp_stream"] = inc["dblp_stream"]

    # Authors, summary, metadata
    if len(inc.get("authors") or []) > len(cur.get("authors") or []):
        cur["authors"] = list(inc["authors"])
    if len(inc.get("summary") or "") > len(cur.get("summary") or ""):
        cur["summary"] = inc["summary"]
    if len(inc.get("comment") or "") > len(cur.get("comment") or ""):
        cur["comment"] = inc["comment"]
    if inc.get("categories"):
        seen_cats = set(cur.get("categories") or [])
        cur["categories"] = list(cur.get("categories") or []) + [c for c in inc["categories"] if c not in seen_cats]
    if not cur.get("eprint") and inc.get("eprint"):
        cur["eprint"] = inc["eprint"]
    if isinstance(inc.get("cited_by_count"), int):
        cur_cites = cur.get("cited_by_count")
        cur["cited_by_count"] = max(cur_cites, inc["cited_by_count"]) if isinstance(cur_cites, int) else inc["cited_by_count"]
    if inc.get("published") and (not cur.get("published") or len(inc["published"]) > len(cur["published"]) or
                                 (len(inc["published"]) == len(cur["published"]) and inc["published"] < cur["published"])):
        cur["published"] = inc["published"]
    if inc.get("year") and (not cur.get("year") or src in _OFFICIAL_SOURCES):
        cur["year"] = inc["year"]

    # DOI conflict policy: prefer official source; record conflict warning if distinct
    inc_doi = _normalize_doi(inc.get("doi") or "") if inc.get("doi") else ""
    cur_doi = _normalize_doi(cur.get("doi") or "") if cur.get("doi") else ""
    if inc_doi and inc_doi != cur.get("rejected_doi"):
        if not cur_doi:
            cur["doi"] = inc_doi
        elif inc_doi.lower() != cur_doi.lower():
            if src in _OFFICIAL_SOURCES and cur.get("source") not in _OFFICIAL_SOURCES:
                msg = f"doi_conflict: replaced '{cur_doi}' with official '{inc_doi}'"
                cur["doi"] = inc_doi
            else:
                msg = f"doi_conflict: kept '{cur_doi}', ignored '{inc_doi}'"
            if msg not in cur["warnings"]:
                cur["warnings"].append(msg)
    if inc.get("url") and (not cur.get("url") or (src in _OFFICIAL_SOURCES and cur.get("doi") == inc_doi)):
        cur["url"] = inc["url"]

    # Keep highest-priority canonical provenance source
    if src in _PROVENANCE_PRIORITY:
        cur_prov = cur.get("source") or ""
        if cur_prov not in _PROVENANCE_PRIORITY or _PROVENANCE_PRIORITY.index(src) < _PROVENANCE_PRIORITY.index(cur_prov):
            cur["source"] = src
            cur["id"] = inc.get("id") or cur.get("id") or ""

    return json.dumps(cur, sort_keys=True, ensure_ascii=False) != before


def _merge_into_records(records: list[dict[str, Any]], incoming: list[dict[str, Any]],
                        catalog: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[int], list[int]]:
    added_idxs: list[int] = []
    updated_idxs: list[int] = []
    for rec in incoming:
        if not rec.get("title"):
            continue
        target = _find_merge_target(rec, records)
        if target is None:
            merged = _init_merged(rec)
            _classify_venue(merged, catalog)
            records.append(merged)
            added_idxs.append(len(records) - 1)
        else:
            changed = _merge_two(records[target], rec)
            _classify_venue(records[target], catalog)
            if changed and target not in updated_idxs and target not in added_idxs:
                updated_idxs.append(target)
    return records, added_idxs, updated_idxs


def _verify_record_doi(rec: dict[str, Any], key: str | None, timeout: int,
                       fixture: dict[str, Any] | None, catalog: list[dict[str, Any]]) -> dict[str, Any]:
    doi = _normalize_doi(rec.get("doi") or "") if rec.get("doi") else ""
    if not doi:
        return {"local_id": rec.get("local_id"), "status": "no_doi"}
    if rec.get("doi_verified") == "verified":
        return {"local_id": rec.get("local_id"), "doi": doi, "status": "already_verified"}
    try:
        resolved_list, oa_err = _resolve_single_doi(doi, key, timeout, fixture)
    except ValueError as exc:
        msg = f"doi_check_failed ({doi}): {exc}"
        if msg not in rec["warnings"]:
            rec["warnings"].append(msg)
        return {"local_id": rec.get("local_id"), "doi": doi, "status": "error", "error": str(exc)}

    remote = resolved_list[0]
    ratio = _title_ratio(remote.get("title") or "", rec.get("title") or "")
    if ratio < _DOI_VERIFY_THRESHOLD:
        rec["rejected_doi"] = doi
        rec["doi"] = ""
        rec["doi_verified"] = "mismatch"
        if rec.get("eprint") and (not rec.get("url") or doi.lower() in rec.get("url", "").lower()):
            rec["url"] = f"https://arxiv.org/abs/{rec['eprint']}"
        msg = f"doi_mismatch: rejected '{doi}' (resolves to '{remote.get('title')}', similarity={ratio:.2f})"
        if msg not in rec["warnings"]:
            rec["warnings"].append(msg)
        _classify_venue(rec, catalog)
        return {
            "local_id": rec.get("local_id"), "doi": doi, "status": "mismatch",
            "remote_title": remote.get("title"), "similarity": round(ratio, 3),
        }

    rec["doi_verified"] = "verified"
    _merge_two(rec, remote)
    _classify_venue(rec, catalog)
    result: dict[str, Any] = {
        "local_id": rec.get("local_id"), "doi": doi, "status": "verified",
        "similarity": round(ratio, 3), "source": remote.get("source"),
    }
    if oa_err and remote.get("source") == "crossref":
        result["fallback_note"] = "resolved_via_crossref"
    return result


def _score_record(rec: dict[str, Any], facets: dict[str, list[str]]) -> float:
    title_low = (rec.get("title") or "").lower()
    abs_low = (rec.get("summary") or "").lower()
    score = 0.0
    for terms in facets.values():
        matched_title = any(t.lower() in title_low for t in terms if t.strip())
        matched_abs = any(t.lower() in abs_low for t in terms if t.strip())
        if matched_title:
            score += 2.0
        elif matched_abs:
            score += 1.0
    tier = rec.get("venue_tier") or "preprint"
    status = rec.get("venue_status") or "preprint"
    if (tier, status) in _TIER_SCORE:
        score += _TIER_SCORE[(tier, status)]
    elif status in ("accepted_workshop", "accepted_other_track"):
        score += 2.0
    else:
        score += 0.5
    cites = rec.get("cited_by_count")
    if isinstance(cites, int) and cites > 0:
        score += min(2.5, 0.5 * math.log1p(cites))
    rec["score"] = round(score, 2)
    return rec["score"]


def _assign_local_ids(records: list[dict[str, Any]], start_idx: int = 1) -> None:
    used_nums = [
        int(m.group(1))
        for r in records
        for m in [re.match(r"^P(\d+)$", str(r.get("local_id") or ""))]
        if m
    ]
    nxt = max(used_nums, default=start_idx - 1) + 1
    for r in records:
        if not r.get("local_id"):
            r["local_id"] = f"P{nxt:03d}"
            nxt += 1


def _compact_row(rec: dict[str, Any]) -> dict[str, Any]:
    return {
        "local_id": rec.get("local_id"),
        "year": rec.get("year"),
        "published": rec.get("published"),
        "canonical_venue": rec.get("canonical_venue"),
        "venue_tier": rec.get("venue_tier"),
        "venue_status": rec.get("venue_status"),
        "cited_by_count": rec.get("cited_by_count"),
        "score": rec.get("score", 0.0),
        "eprint": rec.get("eprint"),
        "doi": rec.get("doi"),
        "sources": rec.get("sources"),
        "title": rec.get("title"),
        "warnings": rec.get("warnings") or [],
    }


def _session_dir() -> Path:
    raw = os.environ.get(_SESSION_DIR_ENV)
    if raw:
        return Path(raw).expanduser().resolve()
    return (Path(tempfile.gettempdir()) / "semi-auto-research" / "lit_sessions").resolve()


def _default_session_path(topic: str) -> Path:
    ts = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    slug = re.sub(r"[^a-z0-9]+", "-", _ascii(topic).lower()).strip("-")[:36] or "search"
    return _session_dir() / f"{ts}_{slug}.json"


def _save_session(path: Path, session: dict[str, Any]) -> None:
    session["updated_at"] = now_utc_iso()
    write_text_atomic(path, json.dumps(session, indent=2, ensure_ascii=False) + "\n")


def _select_provenance(rec: dict[str, Any]) -> tuple[str, str]:
    sources = rec.get("sources") or ([rec["source"]] if rec.get("source") else [])
    source_ids = rec.get("source_ids") or {}
    for src in _PROVENANCE_PRIORITY:
        if src in sources:
            return src, str(source_ids.get(src) or rec.get("doi") or rec.get("eprint") or rec.get("id") or "unknown")
    return str(rec.get("source") or "web_search"), str(rec.get("id") or "unknown")


# ---------------------------------------------------------------- plan compilation

def _quote_phrase(term: str) -> str:
    t = term.strip()
    return f'"{t}"' if " " in t and not (t.startswith('"') and t.endswith('"')) else t


def _compile_plan_queries(plan: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    raw_facets = plan.get("facets") if isinstance(plan.get("facets"), dict) else {}
    facets: dict[str, list[str]] = {
        str(k): [str(x).strip() for x in v if str(x).strip()]
        for k, v in raw_facets.items()
        if isinstance(v, list) and any(str(x).strip() for x in v)
    }
    explicit_queries = [str(q).strip() for q in plan.get("queries") or [] if str(q).strip()]
    extra_queries = [str(q).strip() for q in plan.get("extra_queries") or [] if str(q).strip()]
    venue_tiers = [str(t).strip().lower() for t in plan.get("venue_tiers") or ["ccf_a", "top_ai", "preprint"]]
    max_q = max(1, int(plan.get("max_queries_per_source") or 4))

    facet_lists = list(facets.values())
    arxiv_expr = ""
    oa_expr = ""
    if facet_lists:
        arxiv_groups = [
            "(" + " OR ".join(f"all:{_quote_phrase(t)}" for t in grp[:6]) + ")"
            for grp in facet_lists[:3]
        ]
        arxiv_expr = " AND ".join(arxiv_groups)
        oa_groups = [
            "(" + " OR ".join(_quote_phrase(t) for t in grp[:6]) + ")"
            for grp in facet_lists[:3]
        ]
        oa_expr = " AND ".join(oa_groups)
    elif explicit_queries:
        arxiv_expr = explicit_queries[0]
        oa_expr = explicit_queries[0]

    arxiv_specs: list[dict[str, Any]] = []
    if arxiv_expr:
        arxiv_specs.append({"query": arxiv_expr, "field": "raw", "sort_by": "date", "tag": "recent"})
        arxiv_specs.append({"query": arxiv_expr, "field": "raw", "sort_by": "relevance", "tag": "relevance"})
    if any(t in ("ccf_a", "top_ai") for t in venue_tiers) and facet_lists:
        target_clause = "(" + " OR ".join(f"all:{_quote_phrase(t)}" for t in facet_lists[0][:5]) + ")"
        co_clause = "(" + " OR ".join(f"co:{v}" for v in _DEFAULT_COMMENT_VENUES) + ")"
        arxiv_specs.append({"query": f"{target_clause} AND {co_clause}", "field": "raw", "sort_by": "date", "tag": "venue_comment"})
    for eq in extra_queries + (explicit_queries[1:] if not facet_lists else explicit_queries):
        arxiv_specs.append({"query": eq, "field": "all", "sort_by": "relevance", "tag": "extra"})

    oa_specs: list[dict[str, Any]] = []
    if oa_expr:
        oa_specs.append({"query": oa_expr, "field": "title_and_abstract", "sort_by": "citations", "tag": "citations"})
        oa_specs.append({"query": oa_expr, "field": "title_and_abstract", "sort_by": "date", "tag": "recent"})
    for eq in extra_queries + (explicit_queries[1:] if not facet_lists else explicit_queries):
        oa_specs.append({"query": eq, "field": "title_and_abstract", "sort_by": "relevance", "tag": "extra"})

    dblp_queries: list[str] = []
    if len(facet_lists) >= 2:
        for t0 in facet_lists[0][:2]:
            for t1 in facet_lists[1][:2]:
                dblp_queries.append(f"{t0} {t1}")
    elif facet_lists:
        dblp_queries.extend(facet_lists[0][:max_q])
    for eq in extra_queries + explicit_queries:
        if eq not in dblp_queries:
            dblp_queries.append(eq)
    dblp_specs = [{"query": q, "tag": "keyword"} for q in dblp_queries]

    # Preserve extra query diversity when capping
    def _cap(specs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if len(specs) <= max_q:
            return specs
        extras = [s for s in specs if s.get("tag") == "extra"]
        core = [s for s in specs if s.get("tag") != "extra"]
        if extras and max_q >= 2:
            keep_extra = min(len(extras), 1)
            return core[:max_q - keep_extra] + extras[:keep_extra]
        return specs[:max_q]

    return {"arxiv": _cap(arxiv_specs), "openalex": _cap(oa_specs), "dblp": dblp_specs[:max_q]}


# ---------------------------------------------------------------- subcommand handlers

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


def _handle_check_openalex(explicit_key: str | None, timeout: int, fixture: dict[str, Any] | None) -> dict[str, Any]:
    key, source = resolve_openalex_api_key(explicit_key)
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
            rate_limit = _fetch_json_with_429(url, timeout, retry_once=False, source_name="OpenAlex")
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


def _fixture_slice(data: Any, idx: int, default: Any) -> Any:
    if isinstance(data, list):
        return data[idx] if idx < len(data) else default
    return data if idx == 0 else default


def _cmd_harvest(args: argparse.Namespace) -> dict[str, Any]:
    # Hard unbypassable OpenAlex gate: block before reading fixtures or querying any source.
    key, key_source = resolve_openalex_api_key(args.openalex_api_key)
    if not key:
        return {
            "ok": False,
            "gate_blocked": "openalex_not_configured",
            "action_required": "prompt_user_for_openalex_key",
            "openalex_key_configured": False,
            "openalex_key_source": key_source,
            "setup_hints": [_openalex_setup_hint("not_configured")],
        }

    plan = _load_json_arg(args.plan)
    if not isinstance(plan, dict):
        raise ValueError("Search plan must be a JSON object")
    fixture = json.loads(Path(args.offline_fixture).read_text(encoding="utf-8")) if args.offline_fixture else None
    sim_errors = (fixture or {}).get("errors") or {}

    topic = str(plan.get("topic") or "literature-search").strip()
    year_from = int(plan["year_from"]) if plan.get("year_from") is not None else None
    year_to = int(plan["year_to"]) if plan.get("year_to") is not None else None
    categories = [str(c).strip() for c in plan.get("arxiv_categories") or [] if str(c).strip()]
    sources = [str(s).strip().lower() for s in plan.get("sources") or ["arxiv", "openalex"] if str(s).strip()]
    bad_sources = [s for s in sources if s not in _SOURCES]
    if bad_sources:
        raise ValueError(f"Unsupported source(s) in plan: {', '.join(bad_sources)}")
    per_query_limit = max(1, int(plan.get("per_query_limit") or 25))
    extra_venues = plan.get("extra_venues") if isinstance(plan.get("extra_venues"), list) else []
    catalog = _load_venue_catalog(extra_venues)
    raw_facets = plan.get("facets") if isinstance(plan.get("facets"), dict) else {}
    facets = {str(k): [str(x) for x in v if str(x).strip()] for k, v in raw_facets.items() if isinstance(v, list)}
    compiled = _compile_plan_queries(plan)

    records: list[dict[str, Any]] = []
    errors: dict[str, str] = {}
    per_source_hits: dict[str, int] = {s: 0 for s in sources}
    queries_run: dict[str, list[str]] = {s: [] for s in sources}
    arxiv_calls = 0
    dblp_calls = 0

    if "arxiv" in sources:
        for idx, spec in enumerate(compiled["arxiv"]):
            queries_run["arxiv"].append(f"[{spec['tag']}:{spec['sort_by']}] {spec['query']}")
            try:
                if fixture is not None:
                    if sim_errors.get("arxiv"):
                        raise ValueError(str(sim_errors["arxiv"]))
                    raw_xml = _fixture_slice(fixture.get("arxiv"), idx, "")
                else:
                    if arxiv_calls > 0:
                        time.sleep(_ARXIV_PAUSE_SECONDS)
                    url = _build_arxiv_url(spec["query"], spec["field"], categories, spec["sort_by"], 0, per_query_limit)
                    raw_xml = http_get(url, args.timeout, "application/atom+xml")
                    arxiv_calls += 1
                batch = _parse_arxiv(raw_xml) if raw_xml else []
                filtered = [r for r in batch if _in_year_range(r, year_from, year_to)]
                per_source_hits["arxiv"] += len(filtered)
                _merge_into_records(records, filtered, catalog)
            except (urllib.error.URLError, TimeoutError, ET.ParseError, OSError, ValueError) as exc:
                errors[f"arxiv:{spec['tag']}"] = str(exc)

    if "dblp" in sources:
        for idx, spec in enumerate(compiled["dblp"]):
            queries_run["dblp"].append(spec["query"])
            try:
                if fixture is not None:
                    if sim_errors.get("dblp_bot_challenge"):
                        raise _BotChallengeError("DBLP returned an anti-bot HTML challenge instead of JSON")
                    if sim_errors.get("dblp"):
                        raise ValueError(str(sim_errors["dblp"]))
                    raw_payload = _fixture_slice(fixture.get("dblp"), idx, {})
                    payload = _decode_json_object(raw_payload, source_name="DBLP") if isinstance(raw_payload, str) else raw_payload
                else:
                    if dblp_calls > 0:
                        time.sleep(_DBLP_PAUSE_SECONDS)
                    payload = _fetch_json_with_429(_build_dblp_url(spec["query"], per_query_limit), args.timeout, source_name="DBLP")
                    dblp_calls += 1
                batch = _parse_dblp(payload) if payload else []
                filtered = [r for r in batch if _in_year_range(r, year_from, year_to)]
                per_source_hits["dblp"] += len(filtered)
                _merge_into_records(records, filtered, catalog)
            except _BotChallengeError as exc:
                errors["dblp"] = f"{exc}; skipping remaining DBLP queries"
                break
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError, ValueError) as exc:
                errors[f"dblp:{idx}"] = str(exc)

    if "openalex" in sources:
        for idx, spec in enumerate(compiled["openalex"]):
            queries_run["openalex"].append(f"[{spec['tag']}:{spec['sort_by']}] {spec['query']}")
            try:
                if fixture is not None:
                    if sim_errors.get("openalex_429"):
                        raise _RateLimitError("Simulated HTTP 429 from OpenAlex")
                    if sim_errors.get("openalex"):
                        raise ValueError(str(sim_errors["openalex"]))
                    payload = _fixture_slice(fixture.get("openalex"), idx, {})
                else:
                    url = _build_openalex_url(
                        spec["query"], spec["field"], year_from, year_to,
                        None, spec["sort_by"], 1, per_query_limit, key,
                    )
                    payload = _fetch_json_with_429(url, args.timeout, source_name="OpenAlex")
                batch = _parse_openalex(payload) if payload else []
                filtered = [r for r in batch if _in_year_range(r, year_from, year_to)]
                per_source_hits["openalex"] += len(filtered)
                _merge_into_records(records, filtered, catalog)
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError, ValueError) as exc:
                errors[f"openalex:{spec['tag']}"] = str(exc)

    for rec in records:
        _score_record(rec, facets)
    records.sort(key=lambda r: (r.get("score", 0.0), r.get("published") or "", r.get("cited_by_count") or 0), reverse=True)
    _assign_local_ids(records, start_idx=1)

    session_path = Path(args.session).expanduser().resolve() if args.session else _default_session_path(topic)
    queried_at = now_utc_iso()
    session = {
        "schema_version": "1.0",
        "topic": topic,
        "created_at": queried_at,
        "updated_at": queried_at,
        "plan": plan,
        "extra_venues": extra_venues,
        "stats": {"per_source_hits": per_source_hits, "queries_run": queries_run, "errors": errors},
        "records": records,
    }
    _save_session(session_path, session)

    tier_counts: dict[str, int] = {}
    status_counts: dict[str, int] = {}
    for rec in records:
        tier_counts[rec.get("venue_tier", "preprint")] = tier_counts.get(rec.get("venue_tier", "preprint"), 0) + 1
        status_counts[rec.get("venue_status", "preprint")] = status_counts.get(rec.get("venue_status", "preprint"), 0) + 1

    top_n = max(1, int(args.top))
    return {
        "ok": bool(records) or len(errors) < max(sum(len(v) for v in queries_run.values()), 1),
        "session_path": session_path.as_posix(),
        "total_candidates": len(records),
        "returned_count": min(len(records), top_n),
        "stats": {
            "per_source_hits": per_source_hits,
            "queries_run": queries_run,
            "venue_tier_counts": tier_counts,
            "venue_status_counts": status_counts,
            "errors": errors,
        },
        "candidates": [_compact_row(r) for r in records[:top_n]],
    }


def _parse_web_records(spec: str) -> list[dict[str, Any]]:
    raw = _load_json_arg(spec)
    if isinstance(raw, dict) and isinstance(raw.get("records"), list):
        items = raw["records"]
    elif isinstance(raw, dict):
        items = [raw]
    elif isinstance(raw, list):
        items = raw
    else:
        raise ValueError("--web-records must be a JSON object, list, or {records: [...]}")
    out: list[dict[str, Any]] = []
    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            raise ValueError(f"web record #{idx} must be an object")
        title = _collapse(item.get("title") or "")
        year = str(item.get("year") or "").strip()
        raw_authors = item.get("authors") or []
        authors = [str(a).strip() for a in raw_authors if str(a).strip()] if isinstance(raw_authors, list) else (
            [p.strip() for p in re.split(r"\s+and\s+|,\s*", str(raw_authors)) if p.strip()]
        )
        doi = _normalize_doi(str(item.get("doi") or "")) if item.get("doi") else ""
        url = str(item.get("url") or "").strip()
        if not title or not authors or not year or not (doi or url):
            raise ValueError(f"web record #{idx} requires title, authors, year, and url or doi")
        venue = _collapse(item.get("venue") or "")
        etype = str(item.get("entry_type") or ("inproceedings" if venue else "misc")).lower()
        out.append(_rec(
            "web_search", str(item.get("id") or url or doi), etype, title, authors, year, venue,
            doi=doi, url=url, eprint=str(item.get("eprint") or ""), published=str(item.get("published") or year),
            summary=str(item.get("summary") or ""), comment=str(item.get("comment") or ""),
        ))
    return out


def _cmd_resolve(args: argparse.Namespace) -> dict[str, Any]:
    fixture = json.loads(Path(args.offline_fixture).read_text(encoding="utf-8")) if args.offline_fixture else None
    key, _ = resolve_openalex_api_key(args.openalex_api_key)
    session_path = Path(args.session).expanduser().resolve() if args.session else _default_session_path("resolved")
    if args.session and session_path.is_file():
        session = load_json(session_path)
    else:
        session = {
            "schema_version": "1.0",
            "topic": "resolved",
            "created_at": now_utc_iso(),
            "updated_at": now_utc_iso(),
            "plan": {},
            "extra_venues": [],
            "stats": {},
            "records": [],
        }

    catalog = _load_venue_catalog(session.get("extra_venues") or [])
    raw_facets = (session.get("plan") or {}).get("facets")
    facets = raw_facets if isinstance(raw_facets, dict) else {}
    records: list[dict[str, Any]] = list(session.get("records") or [])
    incoming: list[dict[str, Any]] = []
    errors: dict[str, str] = {}
    sim_errors = (fixture or {}).get("errors") or {}

    arxiv_ids = [_normalize_arxiv_id(x) for x in _split_csv(args.arxiv_ids)]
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
            incoming.extend(_parse_arxiv(raw_xml) if raw_xml else [])
        except (urllib.error.URLError, TimeoutError, ET.ParseError, OSError, ValueError) as exc:
            errors["arxiv_ids"] = str(exc)

    for doi in [_normalize_doi(x) for x in _split_csv(args.dois)]:
        try:
            resolved, _ = _resolve_single_doi(doi, key, args.timeout, fixture)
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
        verify_targets = set(_split_csv(args.verify_ids)) if args.verify_ids else None
        for rec in records:
            lid = rec.get("local_id")
            if verify_targets is not None:
                should_check = lid in verify_targets and bool(rec.get("doi"))
            else:
                should_check = bool(rec.get("doi")) and rec.get("doi_verified") != "verified" and (
                    lid in added_ids or lid in updated_ids
                    or "arxiv" in (rec.get("sources") or []) or bool(rec.get("eprint"))
                )
            if should_check:
                doi_checks.append(_verify_record_doi(rec, key, args.timeout, fixture, catalog))

    for rec in records:
        _score_record(rec, facets)

    session["records"] = records
    _save_session(session_path, session)
    warnings = [
        {"local_id": r["local_id"], "title": r["title"], "warnings": r["warnings"]}
        for r in records if r.get("warnings")
    ]
    return {
        "ok": not errors or bool(added_ids or updated_ids or doi_checks),
        "session_path": session_path.as_posix(),
        "total_candidates": len(records),
        "added_ids": added_ids,
        "updated_ids": updated_ids,
        "doi_checks": doi_checks,
        "warnings": warnings,
        "errors": errors,
    }


def _select_records(records: list[dict[str, Any]], ids_csv: str | None, top_n: int | None) -> tuple[list[dict[str, Any]], list[str]]:
    if ids_csv:
        wanted = _split_csv(ids_csv)
        by_id = {r.get("local_id"): r for r in records}
        selected = [by_id[i] for i in wanted if i in by_id]
        missing = [i for i in wanted if i not in by_id]
        return selected, missing
    ordered = sorted(records, key=lambda r: (r.get("score", 0.0), r.get("published") or ""), reverse=True)
    return ordered[:max(1, top_n or 10)], []


def _cmd_inspect(args: argparse.Namespace) -> dict[str, Any]:
    session_path = Path(args.session).expanduser().resolve()
    session = load_json(session_path)
    selected, missing = _select_records(session.get("records") or [], args.ids, args.top)
    fields = (
        "local_id", "title", "authors", "year", "published", "canonical_venue", "venue",
        "venue_tier", "venue_status", "venue_evidence", "cited_by_count", "score",
        "eprint", "doi", "doi_verified", "rejected_doi", "url", "sources", "comment",
        "categories", "warnings", "summary",
    )
    items = [{k: r.get(k) for k in fields} for r in selected]
    if args.format == "markdown":
        blocks = []
        for it in items:
            authors = ", ".join(it.get("authors") or [])
            lines = [
                f"### [{it['local_id']}] {it['title']}",
                f"- **Authors**: {authors or 'Unknown'}",
                f"- **Venue**: {it.get('canonical_venue')} ({it.get('venue_tier')} / {it.get('venue_status')}, evidence: {it.get('venue_evidence')})",
                f"- **Date / Citations / Sources**: {it.get('published') or it.get('year')} | cites={it.get('cited_by_count')} | {','.join(it.get('sources') or [])}",
            ]
            ids_line = " | ".join(x for x in (
                f"arXiv:{it['eprint']}" if it.get("eprint") else "",
                f"DOI:{it['doi']}" if it.get("doi") else "",
                f"URL:{it['url']}" if it.get("url") else "",
            ) if x)
            if ids_line:
                lines.append(f"- **Identifiers**: {ids_line}")
            if it.get("comment"):
                lines.append(f"- **Comment**: {it['comment']}")
            if it.get("warnings"):
                lines.append(f"- **Warnings**: {'; '.join(it['warnings'])}")
            if it.get("summary"):
                lines.append(f"- **Abstract**: {it['summary']}")
            blocks.append("\n".join(lines))
        return {"ok": True, "format": "markdown", "markdown": "\n\n".join(blocks), "missing_ids": missing}
    return {"ok": True, "session_path": session_path.as_posix(), "count": len(items), "missing_ids": missing, "items": items}


def _cmd_export_bib(args: argparse.Namespace) -> dict[str, Any]:
    session_path = Path(args.session).expanduser().resolve()
    session = load_json(session_path)
    records: list[dict[str, Any]] = list(session.get("records") or [])
    selected, missing = _select_records(records, args.ids, None)
    if not selected:
        raise ValueError("No matching local_id records found to export")

    fixture = json.loads(Path(args.offline_fixture).read_text(encoding="utf-8")) if args.offline_fixture else None
    key, _ = resolve_openalex_api_key(args.openalex_api_key)
    catalog = _load_venue_catalog(session.get("extra_venues") or [])
    warnings: list[str] = []
    if args.verify_dois:
        changed = False
        for rec in selected:
            if rec.get("doi") and rec.get("doi_verified") != "verified":
                res = _verify_record_doi(rec, key, args.timeout, fixture, catalog)
                changed = True
                if res["status"] == "mismatch":
                    warnings.append(f"{rec['local_id']}: rejected mismatched DOI '{res['doi']}'")
        if changed:
            session["records"] = records
            _save_session(session_path, session)

    out_path = Path(args.out_bib).expanduser().resolve()
    used: set[str] = set()
    seen: set[str] = set()
    if args.append and out_path.is_file():
        for entry in parse_bib_file(out_path)[0]:
            used.add(entry["key"])
            seen.add(_norm_title(entry["fields"].get("title", "")))

    queried_at = now_utc_iso()
    blocks: list[str] = []
    exported_keys: list[str] = []
    skipped_duplicates = 0
    for rec in selected:
        norm = _norm_title(rec.get("title") or "")
        if not norm or norm in seen:
            skipped_duplicates += 1
            continue
        seen.add(norm)
        prov_source, prov_id = _select_provenance(rec)
        emit = dict(rec)
        emit["provenance_source"] = prov_source
        emit["provenance_id"] = prov_id
        emit["bibtex_key"] = _make_key(rec.get("authors") or [], str(rec.get("year") or ""), rec.get("title") or "", used)
        # Never leak a rejected DOI
        if emit.get("rejected_doi") and emit.get("doi") == emit.get("rejected_doi"):
            emit["doi"] = ""
        blocks.append(_bibtex(emit, queried_at))
        exported_keys.append(emit["bibtex_key"])
        for w in rec.get("warnings") or []:
            warnings.append(f"{rec['local_id']}: {w}")

    if blocks:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        prefix = "\n" if args.append and out_path.is_file() and out_path.stat().st_size else ""
        with out_path.open("a" if args.append else "w", encoding="utf-8", newline="\n") as fh:
            fh.write(prefix + "\n\n".join(blocks) + "\n")

    return {
        "ok": True,
        "out_bib": out_path.as_posix(),
        "exported_count": len(blocks),
        "skipped_duplicates": skipped_duplicates,
        "exported_keys": exported_keys,
        "missing_ids": missing,
        "warnings": warnings,
    }


# ---------------------------------------------------------------- legacy search interface

def search(args: argparse.Namespace) -> dict[str, Any]:
    fixture = json.loads(Path(args.offline_fixture).read_text(encoding="utf-8")) if args.offline_fixture else None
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
    dblp_http_calls = 0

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
                resolved, oa_err = _resolve_single_doi(doi, key, args.timeout, fixture)
                if oa_err and "HTTP 429" in oa_err:
                    openalex_429_reason = oa_err
                for rec in resolved:
                    add_record(rec, apply_year_filter=False)
            except _RateLimitError as exc:
                openalex_429_reason = str(exc)
                errors[f"doi:{doi}"] = str(exc)
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError, ValueError) as exc:
                if "HTTP 429" in str(exc):
                    openalex_429_reason = str(exc)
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
                            raw_xml = _fixture_slice(pages_data, page_idx, "")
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
                            payload = _fixture_slice(pages_data, page_idx, {})
                        else:
                            url = _build_openalex_url(
                                args.query, args.openalex_field, args.year_from, args.year_to,
                                args.venue, args.sort_by, page, args.limit, key,
                            )
                            payload = _fetch_json_with_429(url, args.timeout, source_name="OpenAlex")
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
            elif source == "dblp":
                try:
                    if fixture is not None and sim_errors.get("dblp"):
                        raise ValueError(str(sim_errors["dblp"]))
                    pages_data = fixture.get("dblp") if fixture is not None else None
                    for page_idx in range(args.pages):
                        offset = args.start + page_idx * args.limit
                        if fixture is not None:
                            payload = _fixture_slice(pages_data, page_idx, {})
                        else:
                            if dblp_http_calls > 0:
                                time.sleep(_DBLP_PAUSE_SECONDS)
                            payload = _fetch_json_with_429(
                                _build_dblp_url(args.query, args.limit, offset), args.timeout, source_name="DBLP",
                            )
                            dblp_http_calls += 1
                        batch = _parse_dblp(payload) if payload else []
                        for rec in batch[:args.limit]:
                            add_record(rec, apply_year_filter=True)
                        if not batch:
                            break
                except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError, ValueError) as exc:
                    errors["dblp"] = str(exc)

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


# ---------------------------------------------------------------- CLI entry point

def _run_subcommand(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="lit_search.py", description="Script-first literature search pipeline.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_check = sub.add_parser("check", help="Check OpenAlex API key status and remaining daily budget.")
    p_check.add_argument("--openalex-api-key", help="Explicit OpenAlex API key override (never logged).")
    p_check.add_argument("--timeout", type=int, default=15)
    p_check.add_argument("--offline-fixture", help="JSON file with canned API payloads (testing).")

    p_setup = sub.add_parser("setup", help="Save OpenAlex API key to local user config outside any repo.")
    p_setup.add_argument("--openalex-key", nargs="?", const="", default="", metavar="KEY",
                         help="OpenAlex API key (reads interactively/stdin if omitted).")

    p_harvest = sub.add_parser("harvest", help="Run multi-source search from a plan JSON (requires OpenAlex key).")
    p_harvest.add_argument("--plan", required=True, help="Path to plan JSON, @path, or '-' for stdin.")
    p_harvest.add_argument("--session", help="Explicit session JSON path (defaults to temp dir).")
    p_harvest.add_argument("--top", type=int, default=60, help="Number of compact candidates to print.")
    p_harvest.add_argument("--openalex-api-key", help="Explicit OpenAlex API key override (never logged).")
    p_harvest.add_argument("--timeout", type=int, default=20)
    p_harvest.add_argument("--offline-fixture", help="JSON file with canned API payloads (testing).")

    p_resolve = sub.add_parser("resolve", help="Resolve IDs/DOIs/web records into a session and cross-check DOIs.")
    p_resolve.add_argument("--session", help="Session JSON path (creates a new temp session if omitted).")
    p_resolve.add_argument("--arxiv-ids", help="Comma-separated arXiv IDs.")
    p_resolve.add_argument("--dois", help="Comma-separated DOIs (OpenAlex then CrossRef fallback).")
    p_resolve.add_argument("--web-records", help="JSON file, @path, or '-' with verified web records.")
    p_resolve.add_argument("--verify-dois", action="store_true", help="Check DOI titles against record titles.")
    p_resolve.add_argument("--verify-ids", help="Optional CSV of local_ids to restrict --verify-dois.")
    p_resolve.add_argument("--openalex-api-key", help="Explicit OpenAlex API key override (never logged).")
    p_resolve.add_argument("--timeout", type=int, default=20)
    p_resolve.add_argument("--offline-fixture", help="JSON file with canned API payloads (testing).")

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
    p_export.add_argument("--openalex-api-key", help="Explicit OpenAlex API key override (never logged).")
    p_export.add_argument("--timeout", type=int, default=20)
    p_export.add_argument("--offline-fixture", help="JSON file with canned API payloads (testing).")

    args = parser.parse_args(argv)
    try:
        if args.command == "check":
            fixture = json.loads(Path(args.offline_fixture).read_text(encoding="utf-8")) if args.offline_fixture else None
            payload = _handle_check_openalex(args.openalex_api_key, args.timeout, fixture)
        elif args.command == "setup":
            payload = _handle_set_openalex_key(args.openalex_key)
        elif args.command == "harvest":
            payload = _cmd_harvest(args)
        elif args.command == "resolve":
            payload = _cmd_resolve(args)
        elif args.command == "inspect":
            payload = _cmd_inspect(args)
        elif args.command == "export-bib":
            payload = _cmd_export_bib(args)
        else:
            raise ValueError(f"Unknown subcommand: {args.command}")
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
    if raw_argv and raw_argv[0] in _SUBCOMMANDS:
        return _run_subcommand(raw_argv)

    parser = argparse.ArgumentParser(
        description=(
            "Search arXiv/OpenAlex/DBLP APIs; emit provenance BibTeX. "
            "Pipeline subcommands: check, setup, harvest, resolve, inspect, export-bib."
        )
    )
    parser.add_argument("--query", help="Search keywords or raw arXiv expression.")
    parser.add_argument("--sources", default="arxiv,openalex", help=f"Comma list of: {','.join(_SOURCES)}.")
    parser.add_argument("--limit", type=int, default=5, help="Max results per source per page.")
    parser.add_argument("--sort-by", choices=("relevance", "date", "citations"), default="relevance")
    parser.add_argument("--year-from", type=int, help="Minimum publication year (inclusive).")
    parser.add_argument("--year-to", type=int, help="Maximum publication year (inclusive).")
    parser.add_argument("--pages", type=int, default=1, help="Number of pages to fetch per source.")
    parser.add_argument("--start", type=int, default=0, help="arXiv/DBLP starting result offset.")
    parser.add_argument("--arxiv-field", choices=("all", "title", "abstract", "raw"), default="all")
    parser.add_argument("--arxiv-categories", help="Comma-separated arXiv categories (e.g. cs.SE,cs.AI).")
    parser.add_argument("--arxiv-ids", help="Comma-separated arXiv IDs for exact lookup.")
    parser.add_argument("--page", type=int, default=1, help="OpenAlex starting page (1-indexed).")
    parser.add_argument("--openalex-field", choices=("default", "title", "title_and_abstract"), default="default")
    parser.add_argument("--venue", help="OpenAlex venue display name filter.")
    parser.add_argument("--dois", help="Comma-separated DOIs for OpenAlex/CrossRef lookup.")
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


if __name__ == "__main__":
    raise SystemExit(main())
