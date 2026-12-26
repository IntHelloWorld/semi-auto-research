"""Corpus merging, DOI verification, scoring, sessions, query plans, and BibTeX export for lit_search.py."""

from __future__ import annotations

import json
import math
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Any

from _common import load_json, now_utc_iso, write_text_atomic
from _lit_sources import (
    _ascii,
    _collapse,
    _load_json_arg,
    _norm_title,
    _normalize_doi,
    _rec,
    _resolve_single_doi,
    _split_csv,
    _title_ratio,
)
from _lit_venues import _DEFAULT_COMMENT_VENUES, _PREPRINT_VENUES, _classify_venue
from verify_bib import parse_bib_file

_PROVENANCE_PRIORITY = ("openalex", "crossref", "arxiv", "web_search", "doi", "user_provided")
_OFFICIAL_SOURCES = frozenset({"openalex", "crossref"})
_STOPWORDS = frozenset({"a", "an", "the", "of", "for", "on", "in", "to", "with", "and", "or", "by"})
_SESSION_DIR_ENV = "SEMI_AUTO_RESEARCH_LIT_SESSION_DIR"
_TITLE_MERGE_THRESHOLD = 0.60
_DOI_VERIFY_THRESHOLD = 0.90
_TIER_SCORE = {
    ("ccf_a", "accepted_main"): 4.0,
    ("top_ai", "accepted_main"): 3.5,
    ("custom", "accepted_main"): 3.0,
    ("other_peer_reviewed", "accepted_main"): 1.5,
}


# ---------------------------------------------------------------- BibTeX helpers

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
    clean = _collapse(text).replace("{", "").replace("}", "")
    return re.sub(r"(?<!\\)([&%$#_])", r"\\\1", clean)


def _raw(text: Any) -> str:
    return _collapse(text).replace("{", "").replace("}", "")


def _select_provenance(rec: dict[str, Any]) -> tuple[str, str]:
    sources = rec.get("sources") or ([rec["source"]] if rec.get("source") else [])
    source_ids = rec.get("source_ids") or {}
    for src in _PROVENANCE_PRIORITY:
        if src in sources:
            return src, str(source_ids.get(src) or rec.get("doi") or rec.get("eprint") or rec.get("id") or "unknown")
    return str(rec.get("source") or "web_search"), str(rec.get("id") or "unknown")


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


def _load_existing_bib(out_path: Path, append: bool) -> tuple[set[str], set[str]]:
    used: set[str] = set()
    seen: set[str] = set()
    if append and out_path.is_file():
        for entry in parse_bib_file(out_path)[0]:
            used.add(entry["key"])
            seen.add(_norm_title(entry["fields"].get("title", "")))
    return used, seen


def _write_bib_blocks(out_path: Path, blocks: list[str], append: bool) -> None:
    if not blocks:
        return
    out_path.parent.mkdir(parents=True, exist_ok=True)
    prefix = "\n" if append and out_path.is_file() and out_path.stat().st_size else ""
    with out_path.open("a" if append else "w", encoding="utf-8", newline="\n") as fh:
        fh.write(prefix + "\n\n".join(blocks) + "\n")


# ---------------------------------------------------------------- merge & DOI verification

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
            if (cur.get("doi") or "").lower() == inc_doi and _title_ratio(cur.get("title") or "", incoming.get("title") or "") >= _TITLE_MERGE_THRESHOLD:
                return idx
    return next((idx for idx, cur in enumerate(records) if inc_norm and _norm_title(cur.get("title") or "") == inc_norm), None)


def _merge_two(cur: dict[str, Any], inc: dict[str, Any]) -> bool:
    before = json.dumps(cur, sort_keys=True, ensure_ascii=False)
    src = inc.get("source") or ""
    if src and src not in cur["sources"]:
        cur["sources"].append(src)
    if src and inc.get("id"):
        cur["source_ids"][src] = inc["id"]

    inc_venue = _collapse(inc.get("venue") or "")
    if inc_venue and inc_venue.lower() not in _PREPRINT_VENUES and (
        _collapse(cur.get("venue") or "").lower() in _PREPRINT_VENUES or src in _OFFICIAL_SOURCES
    ):
        cur["venue"] = inc_venue
    if inc.get("entry_type") in ("inproceedings", "article") and (
        cur.get("entry_type") not in ("inproceedings", "article") or src in _OFFICIAL_SOURCES
    ):
        cur["entry_type"] = inc["entry_type"]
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
    if src in _PROVENANCE_PRIORITY:
        cur_prov = cur.get("source") or ""
        if cur_prov not in _PROVENANCE_PRIORITY or _PROVENANCE_PRIORITY.index(src) < _PROVENANCE_PRIORITY.index(cur_prov):
            cur["source"], cur["id"] = src, inc.get("id") or cur.get("id") or ""
    return json.dumps(cur, sort_keys=True, ensure_ascii=False) != before


def _merge_into_records(records: list[dict[str, Any]], incoming: list[dict[str, Any]],
                        catalog: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[int], list[int]]:
    added, updated = [], []
    for rec in incoming:
        if not rec.get("title"):
            continue
        target = _find_merge_target(rec, records)
        if target is None:
            merged = _classify_venue(_init_merged(rec), catalog)
            records.append(merged)
            added.append(len(records) - 1)
        else:
            changed = _merge_two(records[target], rec)
            _classify_venue(records[target], catalog)
            if changed and target not in updated and target not in added:
                updated.append(target)
    return records, added, updated


def _verify_record_doi(rec: dict[str, Any], key: str | None, timeout: int, fixture: dict[str, Any] | None,
                       catalog: list[dict[str, Any]], contact_email: str | None = None) -> dict[str, Any]:
    doi = _normalize_doi(rec.get("doi") or "") if rec.get("doi") else ""
    if not doi:
        return {"local_id": rec.get("local_id"), "status": "no_doi"}
    if rec.get("doi_verified") == "verified":
        return {"local_id": rec.get("local_id"), "doi": doi, "status": "already_verified"}
    try:
        resolved, oa_err = _resolve_single_doi(doi, key, timeout, fixture, contact_email=contact_email)
    except ValueError as exc:
        msg = f"doi_check_failed ({doi}): {exc}"
        if msg not in rec["warnings"]:
            rec["warnings"].append(msg)
        return {"local_id": rec.get("local_id"), "doi": doi, "status": "error", "error": str(exc)}

    remote = resolved[0]
    ratio = _title_ratio(remote.get("title") or "", rec.get("title") or "")
    if ratio < _DOI_VERIFY_THRESHOLD:
        rec["rejected_doi"], rec["doi"], rec["doi_verified"] = doi, "", "mismatch"
        if rec.get("eprint") and (not rec.get("url") or doi.lower() in rec.get("url", "").lower()):
            rec["url"] = f"https://arxiv.org/abs/{rec['eprint']}"
        msg = f"doi_mismatch: rejected '{doi}' (resolves to '{remote.get('title')}', similarity={ratio:.2f})"
        if msg not in rec["warnings"]:
            rec["warnings"].append(msg)
        _classify_venue(rec, catalog)
        return {"local_id": rec.get("local_id"), "doi": doi, "status": "mismatch",
                "remote_title": remote.get("title"), "similarity": round(ratio, 3)}

    rec["doi_verified"] = "verified"
    _merge_two(rec, remote)
    _classify_venue(rec, catalog)
    res: dict[str, Any] = {"local_id": rec.get("local_id"), "doi": doi, "status": "verified",
                           "similarity": round(ratio, 3), "source": remote.get("source")}
    if oa_err and remote.get("source") == "crossref":
        res["fallback_note"] = "resolved_via_crossref"
    return res


# ---------------------------------------------------------------- scoring, views & sessions

def _score_record(rec: dict[str, Any], facets: dict[str, list[str]]) -> float:
    title_low = (rec.get("title") or "").lower()
    abs_low = (rec.get("summary") or "").lower()
    score = 0.0
    for terms in facets.values():
        if any(t.lower() in title_low for t in terms if t.strip()):
            score += 2.0
        elif any(t.lower() in abs_low for t in terms if t.strip()):
            score += 1.0
    tier, status = rec.get("venue_tier") or "preprint", rec.get("venue_status") or "preprint"
    score += _TIER_SCORE.get((tier, status), 2.0 if status in ("accepted_workshop", "accepted_other_track") else 0.5)
    cites = rec.get("cited_by_count")
    if isinstance(cites, int) and cites > 0:
        score += min(2.5, 0.5 * math.log1p(cites))
    rec["score"] = round(score, 2)
    return rec["score"]


def _assign_local_ids(records: list[dict[str, Any]], start_idx: int = 1) -> None:
    used = [int(m.group(1)) for r in records for m in [re.match(r"^P(\d+)$", str(r.get("local_id") or ""))] if m]
    nxt = max(used, default=start_idx - 1) + 1
    for r in records:
        if not r.get("local_id"):
            r["local_id"] = f"P{nxt:03d}"
            nxt += 1


def _compact_row(rec: dict[str, Any]) -> dict[str, Any]:
    return {k: rec.get(k) for k in ("local_id", "year", "published", "canonical_venue", "venue_tier",
                                    "venue_status", "cited_by_count", "score", "eprint", "doi", "sources",
                                    "title", "warnings")}


def _select_records(records: list[dict[str, Any]], ids_csv: str | None, top_n: int | None) -> tuple[list[dict[str, Any]], list[str]]:
    if ids_csv:
        wanted = _split_csv(ids_csv)
        by_id = {r.get("local_id"): r for r in records}
        return [by_id[i] for i in wanted if i in by_id], [i for i in wanted if i not in by_id]
    ordered = sorted(records, key=lambda r: (r.get("score", 0.0), r.get("published") or ""), reverse=True)
    return ordered[:max(1, top_n or 10)], []


def _format_inspect_markdown(items: list[dict[str, Any]]) -> str:
    blocks = []
    for it in items:
        lines = [
            f"### [{it['local_id']}] {it['title']}",
            f"- **Authors**: {', '.join(it.get('authors') or []) or 'Unknown'}",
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
    return "\n\n".join(blocks)


def _session_dir() -> Path:
    raw = os.environ.get(_SESSION_DIR_ENV)
    return Path(raw).expanduser().resolve() if raw else (Path(tempfile.gettempdir()) / "semi-auto-research" / "lit_sessions").resolve()


def _default_session_path(topic: str) -> Path:
    ts = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    slug = re.sub(r"[^a-z0-9]+", "-", _ascii(topic).lower()).strip("-")[:36] or "search"
    return _session_dir() / f"{ts}_{slug}.json"


def _load_or_init_session(session_arg: str | None) -> tuple[Path, dict[str, Any]]:
    path = Path(session_arg).expanduser().resolve() if session_arg else _default_session_path("resolved")
    if session_arg and path.is_file():
        return path, load_json(path)
    now = now_utc_iso()
    return path, {"schema_version": "1.0", "topic": "resolved", "created_at": now, "updated_at": now,
                  "plan": {}, "extra_venues": [], "stats": {}, "records": []}


def _save_session(path: Path, session: dict[str, Any]) -> None:
    session["updated_at"] = now_utc_iso()
    write_text_atomic(path, json.dumps(session, indent=2, ensure_ascii=False) + "\n")


# ---------------------------------------------------------------- plan compilation & web records

def _quote_phrase(term: str) -> str:
    t = term.strip()
    return f'"{t}"' if " " in t and not (t.startswith('"') and t.endswith('"')) else t


def _compile_plan_queries(plan: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    raw_facets = plan.get("facets") if isinstance(plan.get("facets"), dict) else {}
    facets = {str(k): [str(x).strip() for x in v if str(x).strip()]
              for k, v in raw_facets.items() if isinstance(v, list) and any(str(x).strip() for x in v)}
    explicit = [str(q).strip() for q in plan.get("queries") or [] if str(q).strip()]
    extras = [str(q).strip() for q in plan.get("extra_queries") or [] if str(q).strip()]
    tiers = [str(t).strip().lower() for t in plan.get("venue_tiers") or ["ccf_a", "top_ai", "preprint"]]
    max_q = max(1, int(plan.get("max_queries_per_source") or 4))
    facet_lists = list(facets.values())

    arxiv_expr = " AND ".join("(" + " OR ".join(f"all:{_quote_phrase(t)}" for t in grp[:6]) + ")" for grp in facet_lists[:3]) if facet_lists else (explicit[0] if explicit else "")
    oa_expr = " AND ".join("(" + " OR ".join(_quote_phrase(t) for t in grp[:6]) + ")" for grp in facet_lists[:3]) if facet_lists else (explicit[0] if explicit else "")
    tail = extras + (explicit if facet_lists else explicit[1:])

    arxiv_specs: list[dict[str, Any]] = []
    if arxiv_expr:
        arxiv_specs += [{"query": arxiv_expr, "field": "raw", "sort_by": "date", "tag": "recent"},
                        {"query": arxiv_expr, "field": "raw", "sort_by": "relevance", "tag": "relevance"}]
    if any(t in ("ccf_a", "top_ai") for t in tiers) and facet_lists:
        target = "(" + " OR ".join(f"all:{_quote_phrase(t)}" for t in facet_lists[0][:5]) + ")"
        co = "(" + " OR ".join(f"co:{v}" for v in _DEFAULT_COMMENT_VENUES) + ")"
        arxiv_specs.append({"query": f"{target} AND {co}", "field": "raw", "sort_by": "date", "tag": "venue_comment"})
    arxiv_specs += [{"query": eq, "field": "all", "sort_by": "relevance", "tag": "extra"} for eq in tail]

    oa_specs: list[dict[str, Any]] = []
    if oa_expr:
        oa_specs += [{"query": oa_expr, "field": "title_and_abstract", "sort_by": "citations", "tag": "citations"},
                     {"query": oa_expr, "field": "title_and_abstract", "sort_by": "date", "tag": "recent"}]
    oa_specs += [{"query": eq, "field": "title_and_abstract", "sort_by": "relevance", "tag": "extra"} for eq in tail]

    def _cap(specs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if len(specs) <= max_q:
            return specs
        ext, core = [s for s in specs if s.get("tag") == "extra"], [s for s in specs if s.get("tag") != "extra"]
        return core[:max_q - 1] + ext[:1] if ext and max_q >= 2 else specs[:max_q]

    return {"arxiv": _cap(arxiv_specs), "openalex": _cap(oa_specs)}


def _parse_web_records(spec: str) -> list[dict[str, Any]]:
    raw = _load_json_arg(spec)
    items = raw["records"] if isinstance(raw, dict) and isinstance(raw.get("records"), list) else (
        [raw] if isinstance(raw, dict) else (raw if isinstance(raw, list) else None)
    )
    if items is None:
        raise ValueError("--web-records must be a JSON object, list, or {records: [...]}")
    out = []
    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            raise ValueError(f"web record #{idx} must be an object")
        title, year = _collapse(item.get("title") or ""), str(item.get("year") or "").strip()
        ra = item.get("authors") or []
        authors = [str(a).strip() for a in ra if str(a).strip()] if isinstance(ra, list) else [p.strip() for p in re.split(r"\s+and\s+|,\s*", str(ra)) if p.strip()]
        doi = _normalize_doi(str(item.get("doi") or "")) if item.get("doi") else ""
        url = str(item.get("url") or "").strip()
        if not title or not authors or not year or not (doi or url):
            raise ValueError(f"web record #{idx} requires title, authors, year, and url or doi")
        venue = _collapse(item.get("venue") or "")
        out.append(_rec("web_search", str(item.get("id") or url or doi),
                        str(item.get("entry_type") or ("inproceedings" if venue else "misc")).lower(),
                        title, authors, year, venue, doi=doi, url=url, eprint=str(item.get("eprint") or ""),
                        published=str(item.get("published") or year), summary=str(item.get("summary") or ""),
                        comment=str(item.get("comment") or "")))
    return out
