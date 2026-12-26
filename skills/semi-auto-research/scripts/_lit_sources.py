"""External source clients, normalization primitives, and parsers for lit_search.py."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import difflib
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

from _common import http_get, load_json, resolve_contact_email

_SOURCES = ("arxiv", "openalex")
_ARXIV_PAUSE_SECONDS = 3.1
_ARXIV_FIELD_PREFIX = {"all": "all", "title": "ti", "abstract": "abs"}
_ATOM = "{http://www.w3.org/2005/Atom}"
_ARXIV_NS = "{http://arxiv.org/schemas/atom}"
_ARXIV_ID_RE = re.compile(r"(\d{4}\.\d{4,5}|[a-z\-]+(?:\.[A-Z]{2})?/\d{7})(?:v\d+)?", re.IGNORECASE)
_DOI_PREFIX_RE = re.compile(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", re.IGNORECASE)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_ARXIV_TOKEN_RE = re.compile(r'"[^"]+"|\(|\)|[^\s()]+')
_ARXIV_BOOL_OPS = frozenset({"AND", "OR", "ANDNOT"})
_ANON_AUTHOR_RE = re.compile(
    r"^(?:anonymous(?:\s+authors?)?(?:\s+anonymous(?:\s+authors?)?)*|unknown|et\s+al\.?)$",
    re.IGNORECASE,
)
_ORG_AUTHOR_RE = re.compile(
    r"\b(?:association\s+for|proceedings\s+of|conference\s+on|symposium\s+on|"
    r"international\s+conference|workshop\s+on|transactions\s+on)\b",
    re.IGNORECASE,
)
_OPENALEX_DOI_BATCH_SIZE = 50
_ARXIV_ID_BATCH_SIZE = 80
_CROSSREF_VENUE_TITLE_THRESHOLD = 0.85
_OPENALEX_SELECT_FIELDS = (
    "id,doi,ids,title,display_name,publication_year,publication_date,type,"
    "cited_by_count,primary_location,locations,authorships,abstract_inverted_index"
)


class _RateLimitError(ValueError):
    """Raised on HTTP 429 so callers can attach actionable setup guidance."""


# ---------------------------------------------------------------- normalization & record helpers

def _ascii(text: str) -> str:
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")


def _norm_title(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", _ascii(title).lower())


def _title_ratio(a: str, b: str) -> float:
    na, nb = _norm_title(a), _norm_title(b)
    return difflib.SequenceMatcher(None, na, nb).ratio() if na and nb else 0.0


def _collapse(text: Any) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _normalize_arxiv_id(raw: str) -> str:
    text = raw.strip()
    m = _ARXIV_ID_RE.search(text)
    return m.group(1) if m else re.sub(r"^arxiv:\s*", "", text, flags=re.IGNORECASE).removesuffix(".pdf")


def _normalize_doi(raw: str) -> str:
    return _DOI_PREFIX_RE.sub("", raw.strip())


def _split_csv(raw: str | None) -> list[str]:
    return [part.strip() for part in raw.split(",") if part.strip()] if raw else []


def _in_year_range(rec: dict[str, Any], year_from: int | None, year_to: int | None) -> bool:
    if year_from is None and year_to is None:
        return True
    try:
        year = int(str(rec.get("year") or "")[:4])
    except ValueError:
        return False
    return (year_from is None or year >= year_from) and (year_to is None or year <= year_to)


def _fixture_slice(data: Any, idx: int, default: Any) -> Any:
    if isinstance(data, list):
        return data[idx] if idx < len(data) else default
    return data if idx == 0 else default


def _load_json_arg(spec: str) -> Any:
    if spec == "-":
        return json.loads(sys.stdin.read())
    return load_json(Path(spec[1:] if spec.startswith("@") else spec).expanduser())


def _load_fixture(path_arg: str | None) -> dict[str, Any] | None:
    return json.loads(Path(path_arg).read_text(encoding="utf-8")) if path_arg else None


def _contact_headers(contact_email: str | None = None) -> tuple[str | None, dict[str, str] | None]:
    effective_email, _ = resolve_contact_email(contact_email)
    headers = {"User-Agent": f"SemiAutoResearch/1.0 (mailto:{effective_email})"} if effective_email else None
    return effective_email, headers


def _merge_crossref_venue(oa_rec: dict[str, Any], cr_rec: dict[str, Any]) -> bool:
    if (
        not _collapse(oa_rec.get("venue") or "")
        and _collapse(cr_rec.get("venue") or "")
        and _title_ratio(cr_rec.get("title") or "", oa_rec.get("title") or "") >= _CROSSREF_VENUE_TITLE_THRESHOLD
    ):
        oa_rec["venue"] = cr_rec["venue"]
        if cr_rec.get("entry_type") in ("inproceedings", "article"):
            oa_rec["entry_type"] = cr_rec["entry_type"]
        return True
    return False


def _clean_authors(authors: list[str]) -> list[str]:
    out: list[str] = []
    for raw in authors or []:
        name = _collapse(raw)
        if not name or _ANON_AUTHOR_RE.match(name) or _ORG_AUTHOR_RE.search(name):
            continue
        out.append(name)
    return out


def _rec(source: str, rid: Any, etype: str, title: Any, authors: list[str], year: Any, venue: Any,
         doi: Any = "", url: Any = "", eprint: str = "", published: str = "", summary: str = "",
         comment: str = "", categories: list[str] | None = None, cited_by_count: int | None = None,
         work_type: str = "", source_type: str = "") -> dict[str, Any]:
    return {
        "id": str(rid or ""), "source": source, "entry_type": etype, "title": _collapse(title),
        "authors": _clean_authors(authors), "year": str(year or "").strip(),
        "published": published, "venue": _collapse(venue),
        "doi": _normalize_doi(str(doi or "")) if doi else "", "url": str(url or "").strip(),
        "eprint": _normalize_arxiv_id(eprint) if eprint else "", "summary": _collapse(summary),
        "comment": _collapse(comment), "categories": categories or [], "cited_by_count": cited_by_count,
        "work_type": str(work_type or "").lower(), "source_type": str(source_type or "").lower(),
    }


def _reconstruct_abstract(inverted_index: Any) -> str:
    if not isinstance(inverted_index, dict) or not inverted_index:
        return ""
    words: dict[int, str] = {}
    for token, positions in inverted_index.items():
        if isinstance(positions, list):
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
    cands: list[str] = []
    ids = item.get("ids") or {}
    if isinstance(ids, dict) and ids.get("arxiv"):
        cands.append(str(ids["arxiv"]))
    primary = item.get("primary_location") or {}
    if isinstance(primary, dict) and primary.get("landing_page_url"):
        cands.append(str(primary["landing_page_url"]))
    for loc in item.get("locations") or []:
        if isinstance(loc, dict) and loc.get("landing_page_url"):
            cands.append(str(loc["landing_page_url"]))
    found = _extract_arxiv_from_urls(cands)
    if found:
        return found
    doi = _normalize_doi(str(item.get("doi") or ""))
    if doi.lower().startswith("10.48550/arxiv."):
        return _normalize_arxiv_id(doi[len("10.48550/arxiv."):])
    return ""


def _strip_html(text: str) -> str:
    return _collapse(_HTML_TAG_RE.sub(" ", text or ""))


# ---------------------------------------------------------------- URL builders & HTTP

def _build_arxiv_query(query: str, field: str, categories: list[str]) -> str:
    if field == "raw":
        expr = query.strip()
    else:
        prefix = _ARXIV_FIELD_PREFIX[field]
        tokens = _ARXIV_TOKEN_RE.findall(query.strip())
        has_bool = any(tok in _ARXIV_BOOL_OPS or tok in ("(", ")") for tok in tokens)
        if not has_bool:
            plain = re.findall(r'"[^"]+"|\S+', query.strip())
            expr = " AND ".join(f"{prefix}:{tok}" for tok in plain) if plain else query.strip()
        else:
            parts: list[str] = []
            prev_kind = "start"
            for tok in tokens:
                if tok in _ARXIV_BOOL_OPS:
                    if prev_kind == "term":
                        parts.append(tok)
                        prev_kind = "op"
                elif tok == "(":
                    if prev_kind == "term":
                        parts.append("AND")
                    parts.append("(")
                    prev_kind = "open"
                elif tok == ")":
                    parts.append(")")
                    prev_kind = "term"
                else:
                    if prev_kind == "term":
                        parts.append("AND")
                    parts.append(f"{prefix}:{tok}")
                    prev_kind = "term"
            expr = " ".join(parts).replace("( ", "(").replace(" )", ")")
    return f"({expr}) AND ({' OR '.join(f'cat:{c}' for c in categories)})" if categories else expr


def _build_arxiv_url(query: str, field: str, categories: list[str], sort_by: str, start: int, limit: int) -> str:
    params = {"search_query": _build_arxiv_query(query, field, categories),
              "sortBy": "submittedDate" if sort_by == "date" else "relevance",
              "sortOrder": "descending", "start": start, "max_results": limit}
    return f"https://export.arxiv.org/api/query?{urllib.parse.urlencode(params)}"


def _build_openalex_url(query: str, field: str, year_from: int | None, year_to: int | None,
                        venue: str | None, sort_by: str, page: int, limit: int, api_key: str | None) -> str:
    params: dict[str, Any] = {"per-page": limit, "page": page, "select": _OPENALEX_SELECT_FIELDS}
    filters: list[str] = []
    if field == "default":
        params["search"] = query
    elif field in ("title", "title_and_abstract"):
        filters.append(f"{field}.search:{query}")
    if year_from is not None:
        filters.append(f"from_publication_date:{year_from}-01-01")
    if year_to is not None:
        filters.append(f"to_publication_date:{year_to}-12-31")
    if venue:
        filters.append(f"primary_location.source.display_name.search:{venue.strip()}")
    if filters:
        params["filter"] = ",".join(filters)
    if sort_by in ("date", "citations"):
        params["sort"] = "publication_date:desc" if sort_by == "date" else "cited_by_count:desc"
    if api_key:
        params["api_key"] = api_key
    return f"https://api.openalex.org/works?{urllib.parse.urlencode(params, safe=':,><')}"


def _build_crossref_doi_url(doi: str, contact_email: str | None = None) -> str:
    url = f"https://api.crossref.org/works/{urllib.parse.quote(_normalize_doi(doi), safe='')}"
    return f"{url}?mailto={urllib.parse.quote(contact_email, safe='')}" if contact_email else url


def _decode_json_object(body: str, source_name: str = "API") -> dict[str, Any]:
    try:
        data = json.loads(body)
    except json.JSONDecodeError as exc:
        raise ValueError(f"non-JSON response ({exc.msg}) from {source_name}: {_collapse(body)[:120]!r}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object from {source_name}")
    return data


def _fetch_json_with_429(url: str, timeout: int, retry_once: bool = True, source_name: str = "API",
                         headers: dict[str, str] | None = None) -> dict[str, Any]:
    try:
        body = http_get(url, timeout, headers=headers)
    except urllib.error.HTTPError as exc:
        raw_body = exc.read().decode("utf-8", errors="replace")
        detail = raw_body[:240].strip() or str(getattr(exc, "reason", "") or ("Too Many Requests" if exc.code == 429 else ""))
        retry_after: float | None = None
        try:
            err_json = json.loads(raw_body)
            if isinstance(err_json, dict):
                detail = str(err_json.get("message") or err_json.get("error") or detail)
                if isinstance(err_json.get("retryAfter"), (int, float)):
                    retry_after = float(err_json["retryAfter"])
        except json.JSONDecodeError:
            pass
        if retry_after is None and exc.headers and exc.headers.get("Retry-After"):
            try:
                retry_after = float(exc.headers["Retry-After"].strip())
            except ValueError:
                retry_after = None
        if exc.code == 429:
            if retry_after is None:
                low_detail = detail.lower()
                if any(tok in low_detail for tok in ("please wait", "a second", "per second")):
                    retry_after = 1.1
            if retry_once and retry_after is not None and 0 < retry_after <= 3:
                time.sleep(retry_after)
                return _fetch_json_with_429(url, timeout, retry_once=False, source_name=source_name, headers=headers)
            raise _RateLimitError(f"HTTP 429: {detail}") from exc
        raise ValueError(f"HTTP {exc.code}: {detail}") from exc
    return _decode_json_object(body, source_name)


# ---------------------------------------------------------------- parsers & unified fetchers

def _parse_arxiv(xml_text: str) -> list[dict[str, Any]]:
    out = []
    for entry in ET.fromstring(xml_text).findall(f"{_ATOM}entry"):
        url = (entry.findtext(f"{_ATOM}id") or "").strip()
        aid = _normalize_arxiv_id(url.rsplit("/abs/", 1)[-1]) if url else ""
        published = (entry.findtext(f"{_ATOM}published") or "")[:10]
        authors = [(a.findtext(f"{_ATOM}name") or "") for a in entry.findall(f"{_ATOM}author")]
        cats = [c.attrib.get("term", "").strip() for c in entry.findall(f"{_ATOM}category") if c.attrib.get("term")]
        out.append(_rec(
            "arxiv", aid, "misc", entry.findtext(f"{_ATOM}title") or "", authors, published[:4],
            "arXiv preprint", doi=(entry.findtext(f"{_ARXIV_NS}doi") or "").strip(), url=url, eprint=aid,
            published=published, summary=entry.findtext(f"{_ATOM}summary") or "",
            comment=entry.findtext(f"{_ARXIV_NS}comment") or "", categories=cats,
        ))
    return out


def _parse_openalex_item(item: dict[str, Any]) -> dict[str, Any]:
    raw_type = str(item.get("type") or "").lower()
    etype = {
        "article": "article",
        "journal-article": "article",
        "proceedings-article": "inproceedings",
        "conference-paper": "inproceedings",
    }.get(raw_type, "misc")
    source = (item.get("primary_location") or {}).get("source") or {}
    authors = [(a.get("author") or {}).get("display_name", "") for a in item.get("authorships") or []]
    published = str(item.get("publication_date") or "")[:10]
    cited = item.get("cited_by_count")
    return _rec(
        "openalex", str(item.get("id") or "").rsplit("/", 1)[-1], etype,
        item.get("display_name") or item.get("title") or "", authors,
        item.get("publication_year") or (published[:4] if published else ""), source.get("display_name") or "",
        doi=_normalize_doi(str(item.get("doi") or "")) if item.get("doi") else "",
        url=item.get("doi") or item.get("id") or "", eprint=_extract_arxiv_from_openalex(item),
        published=published, summary=_reconstruct_abstract(item.get("abstract_inverted_index")),
        cited_by_count=cited if isinstance(cited, int) else None,
        work_type=raw_type, source_type=str(source.get("type") or "").lower(),
    )


def _parse_openalex(payload: dict[str, Any]) -> list[dict[str, Any]]:
    if isinstance(payload.get("results"), list):
        return [_parse_openalex_item(it) for it in payload["results"] if isinstance(it, dict)]
    if payload.get("id") or payload.get("display_name") or payload.get("title"):
        return [_parse_openalex_item(payload)]
    return []


def _parse_crossref_item(payload: dict[str, Any]) -> list[dict[str, Any]]:
    msg = payload.get("message") if isinstance(payload.get("message"), dict) else payload
    if not isinstance(msg, dict):
        return []
    titles = msg.get("title") or []
    title = titles[0] if isinstance(titles, list) and titles else (titles if isinstance(titles, str) else "")
    if not title:
        return []
    authors = [_collapse(f"{a.get('given', '')} {a.get('family', '')}") for a in msg.get("author") or []
               if isinstance(a, dict) and _collapse(f"{a.get('given', '')} {a.get('family', '')}")]
    year, published = "", ""
    for dk in ("published-print", "published-online", "issued", "created"):
        parts = (msg.get(dk) or {}).get("date-parts") or []
        if parts and isinstance(parts[0], list):
            nums = [int(p) for p in parts[0] if isinstance(p, int)]
            if nums:
                year = str(nums[0])
                published = "-".join(f"{n:04d}" if i == 0 else f"{n:02d}" for i, n in enumerate(nums[:3]))
                break
    ct = msg.get("container-title") or []
    venue = ct[0] if isinstance(ct, list) and ct else (ct if isinstance(ct, str) else "")
    if not _collapse(venue):
        event = msg.get("event")
        venue = str(event.get("name") or "") if isinstance(event, dict) else ""
    etype = {"journal-article": "article", "proceedings-article": "inproceedings"}.get(str(msg.get("type") or "").lower(), "misc")
    doi = _normalize_doi(str(msg.get("DOI") or msg.get("doi") or ""))
    url = str(msg.get("URL") or msg.get("url") or (f"https://doi.org/{doi}" if doi else "")).strip()
    return [_rec("crossref", doi, etype, title, authors, year, venue, doi=doi, url=url,
                 published=published, summary=_strip_html(str(msg.get("abstract") or "")),
                 work_type=str(msg.get("type") or "").lower())]


def _fetch_arxiv_ids(arxiv_ids: list[str], timeout: int, fixture: dict[str, Any] | None) -> list[dict[str, Any]]:
    sim_errors = (fixture or {}).get("errors") or {}
    if fixture is not None:
        if sim_errors.get("arxiv_ids"):
            raise ValueError(str(sim_errors["arxiv_ids"]))
        raw_xml = fixture.get("arxiv_ids") or fixture.get("arxiv") or ""
        raw_xml = (raw_xml[0] if raw_xml else "") if isinstance(raw_xml, list) else raw_xml
        return _parse_arxiv(raw_xml) if raw_xml else []
    out: list[dict[str, Any]] = []
    unique_ids = list(dict.fromkeys(aid for aid in arxiv_ids if aid))
    for i in range(0, len(unique_ids), _ARXIV_ID_BATCH_SIZE):
        if i > 0:
            time.sleep(_ARXIV_PAUSE_SECONDS)
        chunk = unique_ids[i:i + _ARXIV_ID_BATCH_SIZE]
        url = (
            f"https://export.arxiv.org/api/query?id_list={urllib.parse.quote(','.join(chunk), safe=',')}"
            f"&max_results={max(len(chunk), 1)}"
        )
        raw_xml = http_get(url, timeout, "application/atom+xml")
        if raw_xml:
            out.extend(_parse_arxiv(raw_xml))
    return out


def _fetch_arxiv_page(query: str, field: str, categories: list[str], sort_by: str, start: int, limit: int,
                      timeout: int, fixture: dict[str, Any] | None, idx: int = 0,
                      pause_needed: bool = False) -> tuple[list[dict[str, Any]], bool]:
    if fixture is not None:
        if ((fixture.get("errors") or {}).get("arxiv")):
            raise ValueError(str(fixture["errors"]["arxiv"]))
        raw_xml = _fixture_slice(fixture.get("arxiv"), idx, "")
        return (_parse_arxiv(raw_xml) if raw_xml else []), False
    if pause_needed:
        time.sleep(_ARXIV_PAUSE_SECONDS)
    raw_xml = http_get(_build_arxiv_url(query, field, categories, sort_by, start, limit), timeout, "application/atom+xml")
    return (_parse_arxiv(raw_xml) if raw_xml else []), True


def _fetch_openalex_page(query: str, field: str, year_from: int | None, year_to: int | None,
                         venue: str | None, sort_by: str, page: int, limit: int, key: str | None,
                         timeout: int, fixture: dict[str, Any] | None, idx: int = 0) -> list[dict[str, Any]]:
    if fixture is not None:
        sim_errors = fixture.get("errors") or {}
        if sim_errors.get("openalex_429"):
            raise _RateLimitError("Simulated HTTP 429 from OpenAlex")
        if sim_errors.get("openalex"):
            raise ValueError(str(sim_errors["openalex"]))
        payload = _fixture_slice(fixture.get("openalex"), idx, {})
    else:
        url = _build_openalex_url(query, field, year_from, year_to, venue, sort_by, page, limit, key)
        payload = _fetch_json_with_429(url, timeout, source_name="OpenAlex")
    return _parse_openalex(payload) if payload else []


def _fetch_crossref_doi(doi: str, timeout: int, fixture: dict[str, Any] | None,
                        contact_email: str | None = None) -> list[dict[str, Any]]:
    norm_doi = _normalize_doi(doi)
    effective_email, req_headers = _contact_headers(contact_email)
    if fixture is not None:
        cr_map = fixture.get("crossref_dois")
        payload = cr_map.get(norm_doi) if isinstance(cr_map, dict) else None
        if not payload:
            raise ValueError(f"DOI not found in CrossRef fixture: {norm_doi}")
    else:
        payload = _fetch_json_with_429(_build_crossref_doi_url(norm_doi, effective_email), timeout,
                                       source_name="CrossRef", headers=req_headers)
    parsed = _parse_crossref_item(payload)
    if not parsed:
        raise ValueError(f"CrossRef returned empty result: {norm_doi}")
    return parsed


def _enrich_openalex_with_crossref(oa_rec: dict[str, Any], norm_doi: str, timeout: int,
                                   fixture: dict[str, Any] | None,
                                   contact_email: str | None = None) -> dict[str, Any]:
    if norm_doi.lower().startswith("10.48550/arxiv.") or _collapse(oa_rec.get("venue") or ""):
        return oa_rec
    if fixture is not None and norm_doi not in (fixture.get("crossref_dois") or {}):
        return oa_rec
    try:
        cr_list = _fetch_crossref_doi(norm_doi, timeout, fixture, contact_email=contact_email)
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError, ValueError):
        return oa_rec
    _merge_crossref_venue(oa_rec, cr_list[0])
    return oa_rec


def _batch_fetch_openalex_by_dois(dois: list[str], key: str | None, timeout: int,
                                  fixture: dict[str, Any] | None,
                                  contact_email: str | None = None) -> tuple[dict[str, dict[str, Any]], str | None]:
    norm_dois = list(dict.fromkeys(_normalize_doi(d) for d in dois if _normalize_doi(d)))
    if not norm_dois:
        return {}, None
    found: dict[str, dict[str, Any]] = {}
    if fixture is not None:
        if (fixture.get("errors") or {}).get("openalex_429"):
            return {}, "Simulated HTTP 429 from OpenAlex"
        doi_map = fixture.get("dois")
        for nd in norm_dois:
            payload = (doi_map.get(nd) if isinstance(doi_map, dict) else
                       next((w for w in (doi_map or []) if isinstance(w, dict) and _normalize_doi(str(w.get("doi") or "")).lower() == nd.lower()), None))
            if payload:
                parsed = _parse_openalex(payload)
                if parsed:
                    found[nd.lower()] = parsed[0]
        return found, None

    _, req_headers = _contact_headers(contact_email)
    chunks = [norm_dois[i:i + _OPENALEX_DOI_BATCH_SIZE] for i in range(0, len(norm_dois), _OPENALEX_DOI_BATCH_SIZE)]

    def _fetch_chunk(chunk: list[str]) -> tuple[list[dict[str, Any]], str | None]:
        flt = "|".join(f"https://doi.org/{d}" for d in chunk)
        params: dict[str, Any] = {"filter": f"doi:{flt}", "per-page": 50, "select": _OPENALEX_SELECT_FIELDS}
        if key:
            params["api_key"] = key
        url = f"https://api.openalex.org/works?{urllib.parse.urlencode(params, safe=':,><|/')}"
        try:
            payload = _fetch_json_with_429(url, timeout, source_name="OpenAlex", headers=req_headers)
            return _parse_openalex(payload), None
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError, ValueError) as exc:
            return [], str(exc)

    if len(chunks) > 1:
        with ThreadPoolExecutor(max_workers=min(3, len(chunks))) as pool:
            chunk_results = list(pool.map(_fetch_chunk, chunks))
    else:
        chunk_results = [_fetch_chunk(chunks[0])]
    last_err: str | None = None
    for recs, err in chunk_results:
        if err is not None:
            last_err = err
        for rec in recs:
            rd = _normalize_doi(rec.get("doi") or "").lower()
            if rd:
                found[rd] = rec
    return found, last_err


def _resolve_single_doi(doi: str, key: str | None, timeout: int, fixture: dict[str, Any] | None,
                        contact_email: str | None = None) -> tuple[list[dict[str, Any]], str | None]:
    """Lookup one DOI via OpenAlex (0-credit single entity), enriching empty venues or falling back via CrossRef."""
    norm_doi = _normalize_doi(doi)
    _, req_headers = _contact_headers(contact_email)
    oa_error: str | None = None
    try:
        if fixture is not None:
            if ((fixture.get("errors") or {}).get("openalex_429")):
                raise _RateLimitError("Simulated HTTP 429 from OpenAlex")
            doi_map = fixture.get("dois")
            payload = (doi_map.get(norm_doi) if isinstance(doi_map, dict) else
                       next((w for w in (doi_map or []) if isinstance(w, dict) and _normalize_doi(str(w.get("doi") or "")) == norm_doi), None))
            if not payload:
                raise ValueError(f"DOI not found in OpenAlex fixture: {norm_doi}")
        else:
            q_params: dict[str, str] = {"select": _OPENALEX_SELECT_FIELDS}
            if key:
                q_params["api_key"] = key
            url = (
                f"https://api.openalex.org/works/https://doi.org/{urllib.parse.quote(norm_doi, safe='/')}"
                f"?{urllib.parse.urlencode(q_params, safe=',')}"
            )
            payload = _fetch_json_with_429(url, timeout, source_name="OpenAlex", headers=req_headers)
        parsed = _parse_openalex(payload)
        if parsed:
            _enrich_openalex_with_crossref(parsed[0], norm_doi, timeout, fixture, contact_email=contact_email)
            return parsed, None
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError, ValueError) as exc:
        oa_error = str(exc)

    try:
        parsed = _fetch_crossref_doi(norm_doi, timeout, fixture, contact_email=contact_email)
        if parsed:
            return parsed, oa_error
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError, ValueError) as cr_exc:
        raise ValueError(f"OpenAlex: {oa_error}; CrossRef: {cr_exc}" if oa_error else str(cr_exc)) from cr_exc
    raise ValueError(oa_error or f"DOI lookup returned empty result: {norm_doi}")
