"""Corpus merging, DOI verification, scoring, sessions, query plans, and BibTeX export for lit_search.py."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import math
import os
import re
import tempfile
import time
import urllib.error
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from _common import load_json, now_utc_iso, write_text_atomic
from _lit_sources import (
    _ascii,
    _batch_fetch_openalex_by_dois,
    _clean_authors,
    _collapse,
    _fetch_arxiv_ids,
    _fetch_crossref_doi,
    _load_json_arg,
    _merge_crossref_venue,
    _norm_title,
    _normalize_arxiv_id,
    _normalize_doi,
    _rec,
    _resolve_single_doi,
    _split_csv,
    _title_ratio,
)
from _lit_venues import _DEFAULT_COMMENT_VENUES, _classify_venue, _is_preprint_venue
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
    ("ccf_a", "accepted_other_track"): 2.5,
    ("ccf_a", "accepted_workshop"): 2.0,
    ("top_ai", "accepted_other_track"): 2.0,
    ("top_ai", "accepted_workshop"): 1.5,
    ("other_peer_reviewed", "accepted_main"): 1.5,
    ("preprint", "preprint"): 0.5,
    ("preprint", "under_review"): 0.5,
}
_ARXIV_SELF_DOI_PREFIX = "10.48550/arxiv."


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
    out["doi_source"] = (rec.get("source") or "") if rec.get("doi") else ""
    out["doi_verified"] = str(rec.get("doi_verified") or "")
    out["rejected_doi"] = str(rec.get("rejected_doi") or "")
    return out


def _snapshot_record(rec: dict[str, Any]) -> dict[str, Any]:
    return {
        k: (list(v) if isinstance(v, list) else dict(v) if isinstance(v, dict) else v)
        for k, v in rec.items()
    }


def _is_placeholder_date(date_str: str) -> bool:
    return bool(date_str) and len(date_str) == 10 and date_str.endswith("-01-01")


def _is_self_arxiv_doi(rec: dict[str, Any], doi: str) -> bool:
    norm_doi = (doi or "").strip().lower()
    eprint = _normalize_arxiv_id(str(rec.get("eprint") or ""))
    if not eprint or not norm_doi.startswith(_ARXIV_SELF_DOI_PREFIX):
        return False
    return _normalize_arxiv_id(norm_doi[len(_ARXIV_SELF_DOI_PREFIX):]) == eprint


def _is_trusted_official_doi(rec: dict[str, Any]) -> bool:
    if rec.get("doi_source") not in _OFFICIAL_SOURCES:
        return False
    if any(str(w).startswith("doi_conflict:") for w in (rec.get("warnings") or [])):
        return False
    return not _is_preprint_venue(_collapse(rec.get("venue") or ""), str(rec.get("source_type") or ""))


def _merge_two(cur: dict[str, Any], inc: dict[str, Any]) -> bool:
    before = _snapshot_record(cur)
    src = inc.get("source") or ""
    if src and src not in cur["sources"]:
        cur["sources"].append(src)
    if src and inc.get("id"):
        cur["source_ids"][src] = inc["id"]

    inc_venue = _collapse(inc.get("venue") or "")
    cur_venue = _collapse(cur.get("venue") or "")
    inc_src_type = str(inc.get("source_type") or "").lower()
    cur_src_type = str(cur.get("source_type") or "").lower()
    inc_is_pre = _is_preprint_venue(inc_venue, inc_src_type)
    cur_is_pre = _is_preprint_venue(cur_venue, cur_src_type)
    if inc_venue and not inc_is_pre and (cur_is_pre or src in _OFFICIAL_SOURCES):
        cur["venue"] = inc_venue
        if inc_src_type:
            cur["source_type"] = inc_src_type
    elif not cur_src_type and inc_src_type:
        cur["source_type"] = inc_src_type
    if inc.get("work_type") and (not cur.get("work_type") or src in _OFFICIAL_SOURCES):
        cur["work_type"] = inc["work_type"]

    if inc.get("entry_type") in ("inproceedings", "article") and (
        cur.get("entry_type") not in ("inproceedings", "article") or (src in _OFFICIAL_SOURCES and not inc_is_pre)
    ):
        cur["entry_type"] = inc["entry_type"]

    cur_authors = _clean_authors(cur.get("authors") or [])
    inc_authors = _clean_authors(inc.get("authors") or [])
    if len(inc_authors) > len(cur_authors):
        cur["authors"] = inc_authors
    else:
        cur["authors"] = cur_authors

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

    inc_pub = str(inc.get("published") or "")
    cur_pub = str(cur.get("published") or "")
    if inc_pub:
        if not cur_pub:
            cur["published"] = inc_pub
        elif _is_placeholder_date(cur_pub) and not _is_placeholder_date(inc_pub) and len(inc_pub) >= 7:
            cur["published"] = inc_pub
        elif _is_placeholder_date(inc_pub) and not _is_placeholder_date(cur_pub):
            pass
        elif len(inc_pub) > len(cur_pub) or (len(inc_pub) == len(cur_pub) and inc_pub < cur_pub):
            cur["published"] = inc_pub

    if inc.get("year") and (not cur.get("year") or src in _OFFICIAL_SOURCES):
        cur["year"] = inc["year"]

    inc_doi = _normalize_doi(inc.get("doi") or "") if inc.get("doi") else ""
    cur_doi = _normalize_doi(cur.get("doi") or "") if cur.get("doi") else ""
    cur_doi_source = str(cur.get("doi_source") or (cur.get("source") if cur_doi else "") or "")
    if inc_doi and inc_doi.lower() != str(cur.get("rejected_doi") or "").lower():
        if not cur_doi:
            cur["doi"] = inc_doi
            cur["doi_source"] = src
            cur["doi_verified"] = ""
        elif inc_doi.lower() == cur_doi.lower():
            if src in _OFFICIAL_SOURCES and cur_doi_source not in _OFFICIAL_SOURCES:
                cur["doi_source"] = src
        else:
            cur_is_self = _is_self_arxiv_doi(cur, cur_doi)
            inc_is_self = _is_self_arxiv_doi(cur, inc_doi) or _is_self_arxiv_doi(inc, inc_doi)
            if cur_is_self and not inc_is_self:
                cur["doi"] = inc_doi
                cur["doi_source"] = src
                cur["doi_verified"] = ""
            elif inc_is_self and not cur_is_self:
                # Never overwrite a publisher DOI with a self-arXiv DOI; let DOI verification validate it.
                pass
            elif src in _OFFICIAL_SOURCES and cur_doi_source not in _OFFICIAL_SOURCES:
                msg = f"doi_conflict: replaced '{cur_doi}' with official '{inc_doi}'"
                cur["doi"] = inc_doi
                cur["doi_source"] = src
                cur["doi_verified"] = ""
                if msg not in cur["warnings"]:
                    cur["warnings"].append(msg)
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
    return cur != before


def _index_record(idx: int, rec: dict[str, Any], by_eprint: dict[str, int],
                  by_norm_title: dict[str, int], by_doi: dict[str, list[int]]) -> None:
    ep = rec.get("eprint") or ""
    if ep and ep not in by_eprint:
        by_eprint[ep] = idx
    norm = _norm_title(rec.get("title") or "")
    if norm and norm not in by_norm_title:
        by_norm_title[norm] = idx
    doi = (rec.get("doi") or "").lower()
    if doi:
        bucket = by_doi.setdefault(doi, [])
        if idx not in bucket:
            bucket.append(idx)


def _merge_into_records(records: list[dict[str, Any]], incoming: list[dict[str, Any]],
                        catalog: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[int], list[int]]:
    by_eprint: dict[str, int] = {}
    by_norm_title: dict[str, int] = {}
    by_doi: dict[str, list[int]] = {}
    for idx, cur in enumerate(records):
        _index_record(idx, cur, by_eprint, by_norm_title, by_doi)

    added, updated = [], []
    for rec in incoming:
        title = rec.get("title") or ""
        if not title:
            continue
        inc_ep = rec.get("eprint") or ""
        inc_doi = (rec.get("doi") or "").lower()
        inc_norm = _norm_title(title)
        target = by_eprint.get(inc_ep) if inc_ep else None
        if target is None and inc_doi:
            for cand in by_doi.get(inc_doi, ()):
                if _title_ratio(records[cand].get("title") or "", title) >= _TITLE_MERGE_THRESHOLD:
                    target = cand
                    break
        if target is None and inc_norm:
            target = by_norm_title.get(inc_norm)
        if target is None:
            merged = _classify_venue(_init_merged(rec), catalog)
            new_idx = len(records)
            records.append(merged)
            _index_record(new_idx, merged, by_eprint, by_norm_title, by_doi)
            added.append(new_idx)
        else:
            changed = _merge_two(records[target], rec)
            _classify_venue(records[target], catalog)
            _index_record(target, records[target], by_eprint, by_norm_title, by_doi)
            if changed and target not in updated and target not in added:
                updated.append(target)
    return records, added, updated


def _apply_doi_check(rec: dict[str, Any], doi: str, remote: dict[str, Any],
                     catalog: list[dict[str, Any]], fallback_note: str | None = None) -> dict[str, Any]:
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
    if fallback_note and remote.get("source") == "crossref":
        res["fallback_note"] = fallback_note
    return res


def _skip_doi_check(rec: dict[str, Any], doi: str, force: bool = False) -> dict[str, Any] | None:
    if force:
        return None
    if rec.get("doi_verified") == "verified":
        return {"local_id": rec.get("local_id"), "doi": doi, "status": "already_verified"}
    sources = set(rec.get("sources") or ([rec["source"]] if rec.get("source") else []))
    if _is_self_arxiv_doi(rec, doi) and bool({"arxiv", "openalex"} & sources):
        rec["doi_verified"] = "verified"
        return {"local_id": rec.get("local_id"), "doi": doi, "status": "verified",
                "similarity": 1.0, "source": "arxiv_self_doi"}
    if _is_trusted_official_doi(rec):
        rec["doi_verified"] = "verified"
        return {"local_id": rec.get("local_id"), "doi": doi, "status": "verified",
                "similarity": 1.0, "source": "official_trusted"}
    return None


def _verify_record_doi(rec: dict[str, Any], key: str | None, timeout: int, fixture: dict[str, Any] | None,
                       catalog: list[dict[str, Any]], contact_email: str | None = None,
                       force: bool = False) -> dict[str, Any]:
    doi = _normalize_doi(rec.get("doi") or "") if rec.get("doi") else ""
    if not doi:
        return {"local_id": rec.get("local_id"), "status": "no_doi"}
    skipped = _skip_doi_check(rec, doi, force=force)
    if skipped is not None:
        return skipped
    try:
        resolved, oa_err = _resolve_single_doi(doi, key, timeout, fixture, contact_email=contact_email)
    except ValueError as exc:
        msg = f"doi_check_failed ({doi}): {exc}"
        if msg not in rec["warnings"]:
            rec["warnings"].append(msg)
        return {"local_id": rec.get("local_id"), "doi": doi, "status": "error", "error": str(exc)}
    return _apply_doi_check(rec, doi, resolved[0], catalog, "resolved_via_crossref" if oa_err else None)


def _resolve_dois_batch(dois: list[str], key: str | None, timeout: int, fixture: dict[str, Any] | None,
                        contact_email: str | None = None) -> tuple[dict[str, dict[str, Any]], dict[str, str], str | None]:
    """Batch-resolve DOIs via OpenAlex, enriching empty venues or misses concurrently via CrossRef."""
    norm_dois = list(dict.fromkeys(_normalize_doi(d) for d in dois if _normalize_doi(d)))
    if not norm_dois:
        return {}, {}, None
    if fixture is not None or len(norm_dois) == 1:
        out: dict[str, dict[str, Any]] = {}
        errs: dict[str, str] = {}
        for nd in norm_dois:
            try:
                resolved, _ = _resolve_single_doi(nd, key, timeout, fixture, contact_email=contact_email)
                out[nd.lower()] = resolved[0]
            except ValueError as exc:
                errs[nd.lower()] = str(exc)
        return out, errs, None

    oa_map, batch_err = _batch_fetch_openalex_by_dois(norm_dois, key, timeout, None, contact_email=contact_email)
    cr_needed = [
        nd for nd in norm_dois
        if nd.lower() not in oa_map
        or (not nd.lower().startswith(_ARXIV_SELF_DOI_PREFIX) and not _collapse(oa_map[nd.lower()].get("venue") or ""))
    ]
    cr_map: dict[str, dict[str, Any]] = {}
    cr_errs: dict[str, str] = {}
    if cr_needed:
        with ThreadPoolExecutor(max_workers=min(6, len(cr_needed))) as pool:
            futs = {
                pool.submit(_fetch_crossref_doi, nd, timeout, None, contact_email): nd
                for nd in cr_needed
            }
            for fut in as_completed(futs):
                nd = futs[fut]
                try:
                    cr_map[nd.lower()] = fut.result()[0]
                except Exception as exc:  # noqa: BLE001 - per-DOI isolation
                    cr_errs[nd.lower()] = str(exc)

    final: dict[str, dict[str, Any]] = {}
    errs = {}
    for nd in norm_dois:
        low = nd.lower()
        oa_rec = oa_map.get(low)
        cr_rec = cr_map.get(low)
        if oa_rec is not None:
            if cr_rec is not None:
                _merge_crossref_venue(oa_rec, cr_rec)
            final[low] = oa_rec
        elif cr_rec is not None:
            final[low] = cr_rec
        else:
            cr_e = cr_errs.get(low, "not found")
            errs[low] = f"OpenAlex: {batch_err}; CrossRef: {cr_e}" if batch_err else f"CrossRef: {cr_e}"
    return final, errs, batch_err


def _verify_records_dois(records: list[dict[str, Any]], key: str | None, timeout: int,
                         fixture: dict[str, Any] | None, catalog: list[dict[str, Any]],
                         contact_email: str | None = None, force: bool = False) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    need_http: list[tuple[dict[str, Any], str]] = []
    for rec in records:
        doi = _normalize_doi(rec.get("doi") or "") if rec.get("doi") else ""
        if not doi:
            results.append({"local_id": rec.get("local_id"), "status": "no_doi"})
            continue
        skipped = _skip_doi_check(rec, doi, force=force)
        if skipped is not None:
            results.append(skipped)
            continue
        need_http.append((rec, doi))

    if not need_http:
        return results
    if fixture is not None or len(need_http) == 1:
        for rec, _ in need_http:
            results.append(_verify_record_doi(rec, key, timeout, fixture, catalog,
                                              contact_email=contact_email, force=force))
        return results

    resolved_map, errs, batch_err = _resolve_dois_batch(
        [d for _, d in need_http], key, timeout, None, contact_email=contact_email,
    )
    fallback_checks: list[tuple[dict[str, Any], str]] = []
    for rec, doi in need_http:
        low = doi.lower()
        remote = resolved_map.get(low)
        if remote is not None:
            results.append(_apply_doi_check(rec, doi, remote, catalog, "resolved_via_crossref" if remote.get("source") == "crossref" else None))
        elif batch_err:
            fallback_checks.append((rec, doi))
        else:
            err_msg = errs.get(low, f"DOI not found: {doi}")
            msg = f"doi_check_failed ({doi}): {err_msg}"
            if msg not in rec["warnings"]:
                rec["warnings"].append(msg)
            results.append({"local_id": rec.get("local_id"), "doi": doi, "status": "error", "error": err_msg})

    for rec, _ in fallback_checks:
        results.append(_verify_record_doi(rec, key, timeout, None, catalog,
                                          contact_email=contact_email, force=force))
    return results


def _apply_cross_enrichment(targets: list[dict[str, Any]], hits: dict[str, dict[str, Any]],
                            key_fn: Any, catalog: list[dict[str, Any]], id_field: str) -> list[str]:
    enriched: list[str] = []
    seen: set[str] = set()
    for rec in targets:
        inc = hits.get(key_fn(rec))
        if inc and _title_ratio(inc.get("title") or "", rec.get("title") or "") >= _TITLE_MERGE_THRESHOLD:
            if _merge_two(rec, inc):
                _classify_venue(rec, catalog)
                ident = rec.get(id_field)
                if ident and ident not in seen:
                    enriched.append(ident)
                    seen.add(ident)
    return enriched


def _fetch_cross_enrichment(need_oa: list[dict[str, Any]], need_arx: list[dict[str, Any]],
                            key: str | None, timeout: int, fixture: dict[str, Any] | None,
                            contact_email: str | None = None,
                            arxiv_pause_remaining: float = 0.0) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], dict[str, str]]:
    oa_dois = [f"{_ARXIV_SELF_DOI_PREFIX}{_normalize_arxiv_id(r['eprint'])}" for r in need_oa]
    arx_ids = [_normalize_arxiv_id(r["eprint"]) for r in need_arx]
    errors: dict[str, str] = {}

    def _run_oa() -> tuple[dict[str, dict[str, Any]], str | None]:
        return _batch_fetch_openalex_by_dois(oa_dois, key, timeout, fixture, contact_email=contact_email)

    def _run_arx() -> tuple[dict[str, dict[str, Any]], str | None]:
        if not arx_ids:
            return {}, None
        if fixture is None and arxiv_pause_remaining > 0:
            time.sleep(arxiv_pause_remaining)
        try:
            items = _fetch_arxiv_ids(arx_ids, timeout, fixture)
            return {_normalize_arxiv_id(it.get("eprint") or ""): it for it in items if it.get("eprint")}, None
        except (urllib.error.URLError, TimeoutError, ET.ParseError, OSError, ValueError) as exc:
            return {}, str(exc)

    if fixture is None and need_oa and need_arx:
        with ThreadPoolExecutor(max_workers=2) as pool:
            foa = pool.submit(_run_oa)
            farx = pool.submit(_run_arx)
            oa_hits, oa_err = foa.result()
            arx_hits, arx_err = farx.result()
    else:
        oa_hits, oa_err = _run_oa()
        arx_hits, arx_err = _run_arx()
    if oa_err:
        errors["enrich_openalex"] = oa_err
    if arx_err:
        errors["enrich_arxiv"] = arx_err
    return oa_hits, arx_hits, errors


def _auto_enrich_harvest(records: list[dict[str, Any]], key: str | None, timeout: int,
                         fixture: dict[str, Any] | None, catalog: list[dict[str, Any]], *,
                         enrich_arxiv: bool = True, arxiv_limit: int = 80,
                         enrich_openalex: bool = True, openalex_limit: int = 80,
                         arxiv_pause_remaining: float = 0.0,
                         contact_email: str | None = None) -> tuple[list[str], list[str], dict[str, str]]:
    """Concurrently enrich OpenAlex-only hits from arXiv and arXiv-only hits from OpenAlex."""
    need_arx: list[dict[str, Any]] = []
    if enrich_arxiv:
        need_arx = [r for r in records if r.get("eprint") and "arxiv" not in (r.get("sources") or [])]
        need_arx.sort(
            key=lambda r: (
                r.get("venue_status") == "preprint",
                _is_placeholder_date(str(r.get("published") or "")),
                r.get("cited_by_count") or 0,
            ),
            reverse=True,
        )
        need_arx = need_arx[:max(1, arxiv_limit)]

    need_oa: list[dict[str, Any]] = []
    if enrich_openalex:
        need_oa = [r for r in records if r.get("eprint") and "openalex" not in (r.get("sources") or [])]
        need_oa.sort(
            key=lambda r: (
                r.get("venue_tier") in ("ccf_a", "top_ai"),
                r.get("published") or "",
            ),
            reverse=True,
        )
        need_oa = need_oa[:max(1, openalex_limit)]

    if not need_arx and not need_oa:
        return [], [], {}
    oa_hits, arx_hits, errors = _fetch_cross_enrichment(
        need_oa, need_arx, key, timeout, fixture,
        contact_email=contact_email, arxiv_pause_remaining=arxiv_pause_remaining,
    )
    enriched_arx = _apply_cross_enrichment(
        need_arx, arx_hits, lambda r: _normalize_arxiv_id(r["eprint"]), catalog, "eprint",
    )
    enriched_oa = _apply_cross_enrichment(
        need_oa, oa_hits, lambda r: f"{_ARXIV_SELF_DOI_PREFIX}{_normalize_arxiv_id(r['eprint'])}".lower(), catalog, "eprint",
    )
    return enriched_arx, enriched_oa, errors


def _enrich_records(records: list[dict[str, Any]], key: str | None, timeout: int,
                    fixture: dict[str, Any] | None, catalog: list[dict[str, Any]],
                    contact_email: str | None = None) -> tuple[list[str], dict[str, str]]:
    """Cross-enrich arXiv-only records from OpenAlex (citations/DOIs) and OpenAlex-only records from arXiv (comments/dates)."""
    need_oa = [r for r in records if r.get("eprint") and "openalex" not in (r.get("sources") or [])]
    need_arx = [r for r in records if r.get("eprint") and "arxiv" not in (r.get("sources") or [])]
    if not need_oa and not need_arx:
        return [], {}
    oa_hits, arx_hits, errors = _fetch_cross_enrichment(
        need_oa, need_arx, key, timeout, fixture, contact_email=contact_email,
    )
    ids_oa = _apply_cross_enrichment(
        need_oa, oa_hits, lambda r: f"{_ARXIV_SELF_DOI_PREFIX}{_normalize_arxiv_id(r['eprint'])}".lower(), catalog, "local_id",
    )
    ids_arx = _apply_cross_enrichment(
        need_arx, arx_hits, lambda r: _normalize_arxiv_id(r["eprint"]), catalog, "local_id",
    )
    return list(dict.fromkeys(ids_oa + ids_arx)), errors


# ---------------------------------------------------------------- scoring, views & sessions

def _score_record(rec: dict[str, Any], facets: dict[str, list[str]]) -> float:
    tier, status = rec.get("venue_tier") or "preprint", rec.get("venue_status") or "preprint"
    if status == "artifact":
        rec["score"] = -1.0
        return -1.0
    title_low = (rec.get("title") or "").lower()
    abs_low = (rec.get("summary") or "").lower()
    score = 0.0
    for terms in facets.values():
        if any(t.lower() in title_low for t in terms if t.strip()):
            score += 2.0
        elif any(t.lower() in abs_low for t in terms if t.strip()):
            score += 1.0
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
    return {k: rec.get(k) for k in ("local_id", "year", "published", "venue_year", "canonical_venue", "venue_tier",
                                    "venue_status", "cited_by_count", "score", "eprint", "doi", "sources",
                                    "title", "warnings")}


def _tsv_cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, list):
        value = "; ".join(str(x) for x in value)
    return re.sub(r"[\t\r\n]+", " ", str(value)).strip()


def _compact_tier_status(tier: str, status: str) -> str:
    t = (tier or "preprint").lower()
    s = (status or "preprint").lower()
    if s in ("artifact", "preprint"):
        return s
    if s == "under_review":
        return "review"
    s_short = {"accepted_main": "main", "accepted_workshop": "ws", "accepted_other_track": "other"}.get(s, s)
    t_short = "other" if t == "other_peer_reviewed" else t
    return f"{t_short}:{s_short}"


def _compact_venue(venue: Any, max_chars: int = 36) -> str:
    clean = _collapse(venue)
    if not clean:
        return ""
    if clean.lower() == "arxiv preprint":
        return "arXiv"
    clean = clean.replace(" (CERN European Organization for Nuclear Research)", "")
    return _truncate_text(clean, max_chars) if max_chars > 0 else clean


def _format_compact_tsv(rows: list[dict[str, Any]], header_lines: list[str] | None = None) -> str:
    out = list(header_lines or [])
    out.append("id\tdate\ttier\tvenue\tcites\tscore\teprint\tdoi\ttitle\twarnings")
    for row in rows:
        eprint = str(row.get("eprint") or "")
        doi = "" if (eprint and _is_self_arxiv_doi(row, str(row.get("doi") or ""))) else row.get("doi")
        cells = (
            row.get("local_id"),
            row.get("published") or row.get("year"),
            _compact_tier_status(str(row.get("venue_tier") or ""), str(row.get("venue_status") or "")),
            _compact_venue(row.get("canonical_venue")),
            row.get("cited_by_count"),
            row.get("score"),
            eprint,
            doi,
            row.get("title"),
            _truncate_text(_tsv_cell(row.get("warnings")), 80),
        )
        out.append("\t".join(_tsv_cell(c) for c in cells))
    return "\n".join(out)


_KEYWORD_FIELD_MAP = {
    "title": "title",
    "abstract": "summary",
    "summary": "summary",
    "comment": "comment",
    "venue": "canonical_venue",
}
_DEFAULT_KEYWORD_KEYS = ("title", "summary", "comment", "canonical_venue")
_ID_RANGE_RE = re.compile(r"^P(\d+)\s*-\s*P?(\d+)$", re.IGNORECASE)
_MAX_ID_RANGE_SPAN = 5000


def _expand_id_specs(raw: str | None) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for token in _split_csv(raw):
        m = _ID_RANGE_RE.match(token)
        if m:
            lo, hi = int(m.group(1)), int(m.group(2))
            if lo > hi:
                raise ValueError(f"Invalid descending ID range: '{token}'")
            if hi - lo > _MAX_ID_RANGE_SPAN:
                raise ValueError(f"ID range '{token}' exceeds maximum span {_MAX_ID_RANGE_SPAN}")
            for n in range(lo, hi + 1):
                lid = f"P{n:03d}"
                if lid not in seen:
                    seen.add(lid)
                    out.append(lid)
        else:
            key = token.upper() if re.match(r"^P\d+$", token, re.IGNORECASE) else token
            if key not in seen:
                seen.add(key)
                out.append(key)
    return out


def _resolve_keyword_keys(keyword_fields: str | None) -> tuple[str, ...]:
    if not keyword_fields or not keyword_fields.strip():
        return _DEFAULT_KEYWORD_KEYS
    keys: list[str] = []
    bad: list[str] = []
    for raw in _split_csv(keyword_fields):
        mapped = _KEYWORD_FIELD_MAP.get(raw.lower())
        if mapped is None:
            bad.append(raw)
        elif mapped not in keys:
            keys.append(mapped)
    if bad:
        raise ValueError(f"Unsupported keyword field(s): {', '.join(bad)} (use title, abstract, comment, venue)")
    return tuple(keys) if keys else _DEFAULT_KEYWORD_KEYS


def _filter_records(records: list[dict[str, Any]], tier: str | None = None, status: str | None = None,
                    min_score: float | None = None, year_from: int | None = None, year_to: int | None = None,
                    venue_year_from: int | None = None, venue_year_to: int | None = None,
                    keyword: str | None = None, keyword_any: str | None = None,
                    keyword_fields: str | None = None, exclude_keyword: str | None = None,
                    exclude_ids: str | None = None,
                    has_eprint: bool = False, exclude_hosts: str | None = None,
                    exclude_non_arxiv_preprints: bool = False,
                    exclude_artifacts: bool = True, sort_by: str = "score") -> list[dict[str, Any]]:
    tiers = {t.strip().lower() for t in _split_csv(tier)}
    statuses = {s.strip().lower() for s in _split_csv(status)}
    kw = (keyword or "").strip().lower()
    kw_any = [k.strip().lower() for k in _split_csv(keyword_any) if k.strip()]
    kw_keys = _resolve_keyword_keys(keyword_fields)
    ex_kw = [k.strip().lower() for k in _split_csv(exclude_keyword) if k.strip()]
    ex_kw_keys = kw_keys if (keyword_fields and keyword_fields.strip()) else ("title", "summary")
    ex_ids = {x.upper() for x in _expand_id_specs(exclude_ids)}
    ex_hosts = [h.strip().lower() for h in _split_csv(exclude_hosts) if h.strip()]
    out: list[dict[str, Any]] = []
    for rec in records:
        r_tier = str(rec.get("venue_tier") or "preprint").lower()
        r_status = str(rec.get("venue_status") or "preprint").lower()
        r_eprint = str(rec.get("eprint") or "").strip()
        if exclude_artifacts and r_status == "artifact":
            continue
        if ex_ids and str(rec.get("local_id") or "").upper() in ex_ids:
            continue
        if has_eprint and not r_eprint:
            continue
        if exclude_non_arxiv_preprints and r_tier == "preprint" and not r_eprint:
            continue
        if tiers and r_tier not in tiers:
            continue
        if statuses and r_status not in statuses:
            continue
        if min_score is not None and float(rec.get("score") or 0.0) < min_score:
            continue
        if year_from is not None or year_to is not None:
            try:
                yr = int(str(rec.get("year") or "")[:4])
            except ValueError:
                continue
            if (year_from is not None and yr < year_from) or (year_to is not None and yr > year_to):
                continue
        if venue_year_from is not None or venue_year_to is not None:
            try:
                vyr = int(str(rec.get("venue_year") or "")[:4])
            except ValueError:
                continue
            if (venue_year_from is not None and vyr < venue_year_from) or (venue_year_to is not None and vyr > venue_year_to):
                continue
        if ex_hosts:
            host_hay = " ".join((str(rec.get("canonical_venue") or ""), str(rec.get("venue") or ""))).lower()
            if not r_eprint:
                host_hay += " " + " ".join((str(rec.get("doi") or ""), str(rec.get("url") or ""))).lower()
            if any(h in host_hay for h in ex_hosts):
                continue
        if kw or kw_any:
            hay = " ".join(str(rec.get(k) or "") for k in kw_keys).lower()
            if kw and kw not in hay:
                continue
            if kw_any and not any(k in hay for k in kw_any):
                continue
        if ex_kw:
            ex_hay = " ".join(str(rec.get(k) or "") for k in ex_kw_keys).lower()
            if any(k in ex_hay for k in ex_kw):
                continue
        out.append(rec)
    if sort_by == "date":
        out.sort(key=lambda r: (r.get("published") or "", r.get("score") or 0.0), reverse=True)
    elif sort_by == "citations":
        out.sort(key=lambda r: (r.get("cited_by_count") or -1, r.get("score") or 0.0), reverse=True)
    else:
        out.sort(key=lambda r: (r.get("score") or 0.0, r.get("published") or "", r.get("cited_by_count") or 0), reverse=True)
    return out


def _select_records(records: list[dict[str, Any]], ids_csv: str | None, top_n: int | None) -> tuple[list[dict[str, Any]], list[str]]:
    if ids_csv:
        wanted = _expand_id_specs(ids_csv)
        by_id = {r.get("local_id"): r for r in records}
        return [by_id[i] for i in wanted if i in by_id], [i for i in wanted if i not in by_id]
    ordered = sorted(records, key=lambda r: (r.get("score", 0.0), r.get("published") or ""), reverse=True)
    return ordered[:max(1, top_n or 10)], []


def _truncate_text(text: str, max_chars: int) -> str:
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    cut = text[:max_chars].rstrip()
    if " " in cut and len(cut) > max_chars // 2:
        cut = cut.rsplit(" ", 1)[0].rstrip(" ,;:")
    return f"{cut}..."


def _format_inspect_brief(items: list[dict[str, Any]], max_abstract_chars: int = 240) -> str:
    eff_chars = max_abstract_chars if max_abstract_chars > 0 else 240
    blocks = []
    for it in items:
        authors = [str(a).strip() for a in (it.get("authors") or []) if str(a).strip()]
        authors_short = f"{', '.join(authors[:3])} et al." if len(authors) > 3 else (", ".join(authors) or "Unknown")
        eprint = str(it.get("eprint") or "")
        doi = str(it.get("doi") or "")
        id_parts = []
        if eprint:
            id_parts.append(f"arXiv:{eprint}")
        if doi and not (eprint and _is_self_arxiv_doi(it, doi)):
            id_parts.append(f"DOI:{doi}")
        if not id_parts and it.get("url"):
            id_parts.append(str(it["url"]))
        tier_status = _compact_tier_status(str(it.get("venue_tier") or ""), str(it.get("venue_status") or ""))
        venue_short = _compact_venue(it.get("canonical_venue"))
        date_str = str(it.get("published") or it.get("year") or "")
        cites = it.get("cited_by_count")
        cites_str = str(cites) if cites is not None else "-"
        lines = [
            f"[{it['local_id']}] {it.get('title') or ''}",
            f"  {venue_short} ({tier_status}) | {date_str} | cites={cites_str} | {' | '.join(id_parts) or 'no-id'} | {authors_short}",
        ]
        if it.get("summary"):
            lines.append(f"  Abs: {_truncate_text(str(it['summary']), eff_chars)}")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def _format_inspect_markdown(items: list[dict[str, Any]], max_abstract_chars: int = 0) -> str:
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
            lines.append(f"- **Abstract**: {_truncate_text(it['summary'], max_abstract_chars)}")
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


def _normalize_sort_list(raw: Any, allowed: tuple[str, ...], default: list[str]) -> list[str]:
    if not isinstance(raw, list):
        return list(default)
    out: list[str] = []
    for item in raw:
        val = str(item).strip().lower()
        if val in allowed and val not in out:
            out.append(val)
    return out or list(default)


def _build_plan_specs(plan: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int, int]:
    raw_facets = plan.get("facets") if isinstance(plan.get("facets"), dict) else {}
    facets = {str(k): [str(x).strip() for x in v if str(x).strip()]
              for k, v in raw_facets.items() if isinstance(v, list) and any(str(x).strip() for x in v)}
    explicit = [str(q).strip() for q in plan.get("queries") or [] if str(q).strip()]
    extras = [str(q).strip() for q in plan.get("extra_queries") or [] if str(q).strip()]
    tiers = [str(t).strip().lower() for t in plan.get("venue_tiers") or ["ccf_a", "top_ai", "preprint"]]
    legacy_max = plan.get("max_queries_per_source")
    base_arxiv = int(legacy_max) if legacy_max is not None else 3
    base_oa = int(legacy_max) if legacy_max is not None else 6
    max_arxiv = max(1, int(plan["max_arxiv_queries"]) if plan.get("max_arxiv_queries") is not None else base_arxiv)
    max_openalex = max(1, int(plan["max_openalex_queries"]) if plan.get("max_openalex_queries") is not None else base_oa)
    facet_lists = list(facets.values())

    arxiv_expr = " AND ".join("(" + " OR ".join(f"all:{_quote_phrase(t)}" for t in grp[:6]) + ")" for grp in facet_lists[:3]) if facet_lists else (explicit[0] if explicit else "")
    oa_expr = " AND ".join("(" + " OR ".join(_quote_phrase(t) for t in grp[:6]) + ")" for grp in facet_lists[:3]) if facet_lists else (explicit[0] if explicit else "")
    tail = extras + (explicit if facet_lists else explicit[1:])

    year_from, year_to = plan.get("year_from"), plan.get("year_to")
    default_arxiv_sorts = (
        ["relevance"]
        if year_from is not None and year_to is not None and str(year_from) == str(year_to)
        else ["date", "relevance"]
    )
    arxiv_sorts = _normalize_sort_list(plan.get("arxiv_core_sorts"), ("date", "relevance"), default_arxiv_sorts)
    arxiv_tag_map = {"date": "recent", "relevance": "relevance"}
    arxiv_specs: list[dict[str, Any]] = []
    if arxiv_expr:
        arxiv_specs += [{"query": arxiv_expr, "field": "raw", "sort_by": s, "tag": arxiv_tag_map[s]} for s in arxiv_sorts]
    if any(t in ("ccf_a", "top_ai") for t in tiers) and facet_lists:
        target = "(" + " OR ".join(f"all:{_quote_phrase(t)}" for t in facet_lists[0][:5]) + ")"
        co = "(" + " OR ".join(f"co:{v}" for v in _DEFAULT_COMMENT_VENUES) + ")"
        if len(facet_lists) >= 2 and not plan.get("broad_venue_sweep"):
            actions = "(" + " OR ".join(f"all:{_quote_phrase(t)}" for t in facet_lists[1][:6]) + ")"
            venue_q = f"{target} AND {actions} AND {co}"
        else:
            venue_q = f"{target} AND {co}"
        arxiv_specs.append({"query": venue_q, "field": "raw", "sort_by": "date", "tag": "venue_comment"})
    arxiv_specs += [{"query": eq, "field": "all", "sort_by": "relevance", "tag": "extra"} for eq in tail]

    oa_sorts = _normalize_sort_list(plan.get("openalex_core_sorts"), ("citations", "date", "relevance"), ["citations", "date"])
    oa_tag_map = {"citations": "citations", "date": "recent", "relevance": "relevance"}
    oa_specs: list[dict[str, Any]] = []
    if oa_expr:
        oa_specs += [{"query": oa_expr, "field": "title_and_abstract", "sort_by": s, "tag": oa_tag_map[s]} for s in oa_sorts]
    oa_specs += [{"query": eq, "field": "title_and_abstract", "sort_by": "relevance", "tag": "extra"} for eq in tail]
    return arxiv_specs, oa_specs, max_arxiv, max_openalex


def _count_uncapped_plan_queries(plan: dict[str, Any]) -> dict[str, int]:
    arxiv_specs, oa_specs, _, _ = _build_plan_specs(plan)
    return {"arxiv": len(arxiv_specs), "openalex": len(oa_specs)}


def _compile_plan_queries(plan: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    arxiv_specs, oa_specs, max_arxiv, max_openalex = _build_plan_specs(plan)

    def _cap(specs: list[dict[str, Any]], max_q: int) -> list[dict[str, Any]]:
        if len(specs) <= max_q:
            return specs
        ext = [s for s in specs if s.get("tag") == "extra"]
        core = [s for s in specs if s.get("tag") != "extra"]
        kept_core = core[:max_q - 1] if (ext and max_q >= 2) else core[:max_q]
        return kept_core + ext[:max(0, max_q - len(kept_core))]

    return {"arxiv": _cap(arxiv_specs, max_arxiv), "openalex": _cap(oa_specs, max_openalex)}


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
