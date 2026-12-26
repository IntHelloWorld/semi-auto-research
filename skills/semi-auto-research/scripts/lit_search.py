"""Zero-dependency literature search (DBLP, arXiv, OpenAlex, CrossRef) emitting provenance-tagged BibTeX."""

from __future__ import annotations

import argparse
import json
import re
import sys
import unicodedata
import urllib.error
import urllib.parse
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import http_get, now_utc_iso, print_json  # noqa: E402
from verify_bib import parse_bib_file  # noqa: E402

_SOURCES = ("dblp", "arxiv", "openalex", "crossref")
_STOPWORDS = frozenset({"a", "an", "the", "of", "for", "on", "in", "to", "with", "and", "or", "by"})
_ATOM = "{http://www.w3.org/2005/Atom}"


def _ascii(text: str) -> str:
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")


def _norm_title(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", _ascii(title).lower())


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
    clean = re.sub(r"\s+", " ", str(text or "")).strip().replace("{", "").replace("}", "")
    return re.sub(r"(?<!\\)([&%$#_])", r"\\\1", clean)


def _raw(text: Any) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip().replace("{", "").replace("}", "")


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
         doi: Any = "", url: Any = "", eprint: str = "") -> dict[str, Any]:
    return {"id": str(rid or ""), "source": source, "entry_type": etype, "title": str(title or "").strip(),
            "authors": [a.strip() for a in authors if a and a.strip()], "year": str(year or "").strip(),
            "venue": str(venue or "").strip(), "doi": str(doi or "").strip(), "url": str(url or "").strip(),
            "eprint": eprint}


def _parse_dblp(payload: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    for hit in payload.get("result", {}).get("hits", {}).get("hit", []) or []:
        info = hit.get("info", {})
        raw = info.get("authors", {}).get("author", [])
        raw = [raw] if isinstance(raw, (dict, str)) else raw
        authors = [a.get("text", "") if isinstance(a, dict) else str(a) for a in raw]
        kind = str(info.get("type", "")).lower()
        etype = "article" if "journal" in kind else "inproceedings" if "conference" in kind else "misc"
        out.append(_rec("dblp", hit.get("@id") or info.get("key"), etype, str(info.get("title", "")).rstrip("."),
                        authors, info.get("year"), info.get("venue"), info.get("doi"), info.get("ee") or info.get("url")))
    return out


def _parse_arxiv(xml_text: str) -> list[dict[str, Any]]:
    out = []
    for entry in ET.fromstring(xml_text).findall(f"{_ATOM}entry"):
        url = (entry.findtext(f"{_ATOM}id") or "").strip()
        arxiv_id = re.sub(r"v\d+$", "", url.rsplit("/abs/", 1)[-1]) if url else ""
        authors = [(a.findtext(f"{_ATOM}name") or "") for a in entry.findall(f"{_ATOM}author")]
        out.append(_rec("arxiv", arxiv_id, "misc", re.sub(r"\s+", " ", entry.findtext(f"{_ATOM}title") or ""),
                        authors, (entry.findtext(f"{_ATOM}published") or "")[:4], "arXiv preprint",
                        url=url, eprint=arxiv_id))
    return out


def _parse_openalex(payload: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    for item in payload.get("results", []) or []:
        kind = str(item.get("type", "")).lower()
        etype = {"article": "article", "journal-article": "article", "proceedings-article": "inproceedings"}.get(kind, "misc")
        source = (item.get("primary_location") or {}).get("source") or {}
        authors = [(a.get("author") or {}).get("display_name", "") for a in item.get("authorships", []) or []]
        out.append(_rec("openalex", str(item.get("id") or "").rsplit("/", 1)[-1], etype,
                        item.get("display_name") or item.get("title"), authors, item.get("publication_year"),
                        source.get("display_name"), str(item.get("doi") or "").replace("https://doi.org/", ""),
                        item.get("doi") or item.get("id")))
    return out


def _parse_crossref(payload: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    for item in payload.get("message", {}).get("items", []) or []:
        kind = str(item.get("type", "")).lower()
        etype = {"journal-article": "article", "proceedings-article": "inproceedings"}.get(kind, "misc")
        authors = [f"{a.get('given', '')} {a.get('family', '')}" for a in item.get("author") or []]
        parts = (item.get("issued", {}).get("date-parts") or [[""]])[0]
        doi = str(item.get("DOI") or "")
        out.append(_rec("crossref", doi, etype, (item.get("title") or [""])[0], authors, parts[0] if parts else "",
                        (item.get("container-title") or [""])[0], doi,
                        item.get("URL") or (f"https://doi.org/{doi}" if doi else "")))
    return out


_PARSERS = {"dblp": _parse_dblp, "arxiv": _parse_arxiv, "openalex": _parse_openalex, "crossref": _parse_crossref}


def _fetch(source: str, query: str, limit: int, timeout: int) -> Any:
    q = urllib.parse.quote_plus(query)
    if source == "arxiv":
        return http_get(f"https://export.arxiv.org/api/query?search_query=all:{q}&start=0&max_results={limit}",
                        timeout, "application/atom+xml")
    url = {"dblp": f"https://dblp.org/search/publ/api?q={q}&format=json&h={limit}",
           "openalex": f"https://api.openalex.org/works?search={q}&per-page={limit}",
           "crossref": f"https://api.crossref.org/works?query={q}&rows={limit}"}[source]
    body = http_get(url, timeout)
    try:
        return json.loads(body)
    except json.JSONDecodeError as exc:
        raise ValueError(f"non-JSON response ({exc.msg}): {re.sub(chr(10), ' ', body[:120])!r}") from exc


def search(args: argparse.Namespace) -> dict[str, Any]:
    sources = [s.strip().lower() for s in args.sources.split(",") if s.strip()]
    if any(s not in _SOURCES for s in sources):
        raise ValueError(f"Unsupported source(s); choose from {', '.join(_SOURCES)}")
    fixture = json.loads(Path(args.offline_fixture).read_text(encoding="utf-8")) if args.offline_fixture else None

    used, seen = set(), set()
    out_path = Path(args.out_bib).expanduser().resolve() if args.out_bib else None
    if out_path and args.append and out_path.is_file():
        for entry in parse_bib_file(out_path)[0]:  # dedupe against what is already there
            used.add(entry["key"])
            seen.add(_norm_title(entry["fields"].get("title", "")))

    queried_at, records, errors = now_utc_iso(), [], {}
    for source in sources:
        try:
            raw = fixture.get(source) if fixture is not None else _fetch(source, args.query, args.limit, args.timeout)
            recs = _PARSERS[source](raw)[: args.limit] if raw else []
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, ET.ParseError, OSError, ValueError) as exc:
            errors[source] = str(exc)
            continue
        for rec in recs:
            norm = _norm_title(rec["title"])
            if norm and norm not in seen:
                seen.add(norm)
                rec["bibtex_key"] = _make_key(rec["authors"], rec["year"], rec["title"], used)
                rec["bibtex"] = _bibtex(rec, queried_at)
                records.append(rec)

    if out_path and records:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        prefix = "\n" if args.append and out_path.is_file() and out_path.stat().st_size else ""
        with out_path.open("a" if args.append else "w", encoding="utf-8", newline="\n") as fh:
            fh.write(prefix + "\n\n".join(r["bibtex"] for r in records) + "\n")
    return {"ok": bool(records) or len(errors) < len(sources), "query": args.query, "queried_at": queried_at,
            "count": len(records), "errors": errors, "results": records}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Search DBLP/arXiv/OpenAlex/CrossRef; emit provenance BibTeX.")
    parser.add_argument("--query", required=True)
    parser.add_argument("--sources", default="dblp,arxiv", help=f"Comma list of: {','.join(_SOURCES)}.")
    parser.add_argument("--limit", type=int, default=5, help="Max results per source.")
    parser.add_argument("--format", choices=("json", "bibtex"), default="json")
    parser.add_argument("--out-bib", help="Write (or --append, deduplicated) BibTeX to this file.")
    parser.add_argument("--append", action="store_true")
    parser.add_argument("--timeout", type=int, default=15)
    parser.add_argument("--offline-fixture", help="JSON file with canned API payloads (testing).")
    args = parser.parse_args(argv)
    try:
        payload = search(args)
    except Exception as exc:  # noqa: BLE001 - CLI boundary
        print_json({"ok": False, "error": str(exc)})
        return 1
    if args.format == "bibtex":
        print("\n\n".join(r["bibtex"] for r in payload["results"]))
        if payload["errors"]:
            print(f"% source_errors: {json.dumps(payload['errors'])}", file=sys.stderr)
    else:
        print_json(payload)
    return 0 if payload["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
