"""Venue registry loading and acceptance-status classification for lit_search.py."""

from __future__ import annotations

import re
from typing import Any

from _common import load_json, skill_root
from _lit_sources import _collapse

_PREPRINT_VENUES = frozenset({
    "", "arxiv", "arxiv preprint", "corr", "biorxiv", "medrxiv", "chemrxiv", "techrxiv",
    "engrxiv", "psyarxiv", "socarxiv", "ssrn", "research square", "zenodo", "figshare",
    "preprints.org", "osf preprints", "authorea",
})
_PREPRINT_VENUE_RE = re.compile(
    r"\b(?:arxiv|corr|biorxiv|medrxiv|chemrxiv|techrxiv|engrxiv|psyarxiv|socarxiv|"
    r"ssrn(?:\s+electronic\s+journal)?|research\s+square|zenodo|figshare|preprints\.org|"
    r"osf\s+preprints|authorea|hal\s+open\s+science|open\s+science\s+framework)\b",
    re.IGNORECASE,
)
_ARTIFACT_WORK_TYPES = frozenset({
    "dataset", "software", "paratext", "erratum", "editorial", "letter", "libguides",
})
_ARTIFACT_REPO_DOI_PREFIXES = ("10.5281/zenodo.", "10.6084/m9.figshare.")
_ARTIFACT_REPO_VENUE_RE = re.compile(r"\b(?:zenodo|figshare)\b", re.IGNORECASE)
_ARTIFACT_TITLE_RE = re.compile(
    r"^(?:replication\s+(?:package|materials?|data|artifacts?)|artifacts?\s+(?:for|of)|"
    r"supplementary\s+(?:material|data)|dataset\s+(?:for|of))|"
    r"\b(?:replication\s+package|reproducibility\s+artifacts?|mining,\s*audit,\s*and\s*analysis\s+code)\b",
    re.IGNORECASE,
)
_ACL_DOI_RE = re.compile(
    r"^10\.18653/(?:v1/)?(20[2-3]\d)\.(acl|emnlp|naacl|eacl|findings-acl|findings-emnlp|findings-naacl|findings-eacl)-([a-z0-9_-]+)\.",
    re.IGNORECASE,
)
_ACL_MAIN_TRACKS = frozenset({"main", "long"})
_ACL_OTHER_TRACKS = frozenset({"short", "demo", "demos", "industry", "srw", "findings", "tutorial"})
_ACCEPT_CUE_RE = re.compile(
    r"\b(?:accepted|published|to appear|appears in|camera[- ]ready|proceedings of|proc\.\s*of|"
    r"oral|spotlight|presented at)\b",
    re.IGNORECASE,
)
_UNDER_REVIEW_CUE_RE = re.compile(r"\b(?:under review|submitted to|in submission)\b", re.IGNORECASE)
_REVIEW_CUE_RE = re.compile(r"\b(?:under review|submitted to|in submission|preprint)\b", re.IGNORECASE)
_EXTENDED_VERSION_CUE_RE = re.compile(
    r"\b(?:extended|expanded|preliminary|earlier|previous|journal)\s+version\b",
    re.IGNORECASE,
)
_WORKSHOP_CUE_RE = re.compile(r"\bworkshops?\b", re.IGNORECASE)
_OTHER_TRACK_CUE_RE = re.compile(
    r"\b(?:findings|nier|demos?|demonstrations?|industry\s+track|companion|vision\s+paper|doctoral|"
    r"short\s+paper|seis|software\s+engineering\s+in\s+(?:society|practice)|seip|"
    r"tool\s+(?:demo|track)|poster|extended\s+abstract|artifacts?\s+track)\b",
    re.IGNORECASE,
)
_YEAR_4_RE = re.compile(r"\b(20[2-3]\d)\b")
_YEAR_2_RE = re.compile(r"(?<=[A-Za-z])['\u2019-]?([2-3]\d)\b")
_ABBREV_DOT_RE = re.compile(r"\b(Proc|e\.g|i\.e|et al|Dr|Prof|Vol|No|pp|cf|vs|Fig|Tab)\.\s+", re.IGNORECASE)
_CLAUSE_SPLIT_RE = re.compile(r"\.\s+|;\s+|\n+")
_DEFAULT_COMMENT_VENUES = (
    "ICSE", "FSE", "ASE", "ISSTA", "OOPSLA", "PLDI", "POPL",
    "NeurIPS", "ICML", "ACL", "AAAI", "IJCAI", "CCS", "USENIX", "ICLR", "EMNLP",
    "SIGIR", "KDD", "NDSS", "TOSEM", "TSE", "CHI", "SIGMOD", "VLDB", "COLM",
)


def _is_preprint_venue(raw_venue: str, source_type: str = "") -> bool:
    clean = _collapse(raw_venue)
    if not clean or clean.lower() in _PREPRINT_VENUES:
        return True
    if source_type.lower() == "repository":
        return True
    return bool(_PREPRINT_VENUE_RE.search(clean))


def _is_artifact_record(rec: dict[str, Any]) -> bool:
    if str(rec.get("work_type") or "").lower() in _ARTIFACT_WORK_TYPES:
        return True
    doi = str(rec.get("doi") or "").lower()
    venue = _collapse(rec.get("venue") or "")
    is_data_repo = doi.startswith(_ARTIFACT_REPO_DOI_PREFIXES) or bool(_ARTIFACT_REPO_VENUE_RE.search(venue))
    if not is_data_repo:
        return False
    title = _collapse(rec.get("title") or "")
    return bool(_ARTIFACT_TITLE_RE.search(title)) or not rec.get("authors")


def _infer_venue_from_doi(doi: str, catalog: list[dict[str, Any]]) -> tuple[dict[str, Any], str, str] | None:
    m = _ACL_DOI_RE.match((doi or "").strip())
    if not m:
        return None
    year, raw_venue, raw_track = m.group(1), m.group(2).lower(), m.group(3).lower()
    is_findings = raw_venue.startswith("findings-")
    base_name = (raw_venue.removeprefix("findings-") if is_findings else raw_venue).upper()
    entry = _match_venue_in_text(base_name, catalog)
    if entry is None:
        return None
    if is_findings or raw_track in _ACL_OTHER_TRACKS or any(raw_track.startswith(f"{t}") for t in ("demo", "short", "industry", "srw", "findings", "tutorial")):
        status = "accepted_other_track"
    elif raw_track in _ACL_MAIN_TRACKS:
        status = "accepted_main"
    else:
        status = "accepted_other_track"
    return entry, year, status


def _compile_venue_entry(raw: dict[str, Any]) -> dict[str, Any]:
    canonical = str(raw.get("canonical") or "").strip()
    tier = str(raw.get("tier") or "custom").strip()
    ci_aliases = [str(a).strip() for a in raw.get("aliases") or [] if str(a).strip()]
    cs_aliases = [str(a).strip() for a in raw.get("case_sensitive_aliases") or [] if str(a).strip()]
    if canonical and canonical not in ci_aliases and canonical not in cs_aliases:
        (cs_aliases if canonical.isupper() and len(canonical) <= 5 else ci_aliases).append(canonical)
    patterns = [
        re.compile(rf"(?<![A-Za-z0-9]){re.escape(alias)}(?![A-Za-z0-9])", re.IGNORECASE)
        for alias in sorted(ci_aliases, key=len, reverse=True)
    ] + [
        re.compile(rf"(?<![A-Za-z0-9]){re.escape(alias)}(?![A-Za-z0-9])")
        for alias in sorted(cs_aliases, key=len, reverse=True)
    ]
    return {"canonical": canonical, "tier": tier, "patterns": patterns}


def _load_venue_catalog(extra_venues: list[Any] | None = None) -> list[dict[str, Any]]:
    catalog_path = skill_root() / "assets" / "venues.json"
    entries: list[dict[str, Any]] = []
    if catalog_path.is_file():
        for item in load_json(catalog_path).get("venues") or []:
            if isinstance(item, dict) and item.get("canonical"):
                entries.append(_compile_venue_entry(item))
    for item in extra_venues or []:
        if isinstance(item, str) and item.strip():
            s = item.strip()
            entries.append(_compile_venue_entry({"canonical": s, "tier": "custom", "aliases": [s]}))
        elif isinstance(item, dict) and item.get("canonical"):
            entries.append(_compile_venue_entry(item))
    return entries


def _match_venue_in_text(text: str, catalog: list[dict[str, Any]]) -> dict[str, Any] | None:
    for entry in catalog:
        if any(pat.search(text) for pat in entry["patterns"]):
            return entry
    return None


def _extract_clause_year(clause: str, fallback: str = "") -> str:
    m4 = _YEAR_4_RE.search(clause)
    if m4:
        return m4.group(1)
    m2 = _YEAR_2_RE.search(clause)
    return f"20{m2.group(1)}" if m2 else (fallback[:4] if fallback else "")


def _split_comment_clauses(comment: str) -> list[str]:
    sentinel = "\x00"
    protected = _ABBREV_DOT_RE.sub(lambda m: m.group(0).replace(". ", f".{sentinel}"), comment)
    return [_collapse(c.replace(sentinel, " ")) for c in _CLAUSE_SPLIT_RE.split(protected) if _collapse(c.replace(sentinel, " "))]


def _classify_track(text: str, is_comment: bool = False) -> str:
    if _WORKSHOP_CUE_RE.search(text):
        return "accepted_workshop"
    if _OTHER_TRACK_CUE_RE.search(text) and (is_comment or not re.search(r"\bvision paper\b", text, re.IGNORECASE)):
        return "accepted_other_track"
    return "accepted_main"


def _classify_venue(rec: dict[str, Any], catalog: list[dict[str, Any]]) -> dict[str, Any]:
    raw_venue = _collapse(rec.get("venue") or "")
    source_type = str(rec.get("source_type") or "")
    doi_usable = (
        bool(rec.get("doi"))
        and rec.get("doi_verified") != "mismatch"
        and rec.get("doi") != rec.get("rejected_doi")
    )
    doi_match = _infer_venue_from_doi(str(rec.get("doi") or ""), catalog) if doi_usable else None

    if not _is_preprint_venue(raw_venue, source_type):
        matched = _match_venue_in_text(raw_venue, catalog)
        evidence = next((s for s in ("openalex", "crossref") if s in (rec.get("sources") or [rec.get("source")])),
                        rec.get("source") or "none")
        year = _extract_clause_year(raw_venue, str(rec.get("year") or ""))
        status = _classify_track(raw_venue, is_comment=False)
        if matched is None and doi_match is not None:
            matched, year, status = doi_match
            evidence = "doi"
        elif matched is not None and doi_match is not None and doi_match[0]["canonical"] == matched["canonical"]:
            year = doi_match[1] or year
            if doi_match[2] == "accepted_other_track":
                status = "accepted_other_track"
        comment = _collapse(rec.get("comment") or "")
        if status == "accepted_main" and comment:
            for clause in _split_comment_clauses(comment):
                if _REVIEW_CUE_RE.search(clause) or _EXTENDED_VERSION_CUE_RE.search(clause):
                    continue
                clause_venue = _match_venue_in_text(clause, catalog)
                same_venue = (
                    matched is not None
                    and clause_venue is not None
                    and clause_venue["canonical"] == matched["canonical"]
                )
                if same_venue or (clause_venue is None and _ACCEPT_CUE_RE.search(clause)):
                    c_status = _classify_track(clause, is_comment=True)
                    if c_status in ("accepted_workshop", "accepted_other_track"):
                        status = c_status
                        break
        rec["canonical_venue"] = f"{matched['canonical']} {year}".strip() if matched else raw_venue
        rec["venue_tier"] = matched["tier"] if matched else "other_peer_reviewed"
        rec["venue_status"] = status
        rec["venue_evidence"] = evidence
        rec["venue_year"] = year
        return rec

    if _is_artifact_record(rec):
        rec["canonical_venue"] = raw_venue or "repository artifact"
        rec["venue_tier"] = "preprint"
        rec["venue_status"] = "artifact"
        rec["venue_evidence"] = rec.get("source") or "none"
        rec["venue_year"] = ""
        return rec

    comment = _collapse(rec.get("comment") or "")
    saw_review = False
    if comment:
        for clause in _split_comment_clauses(comment):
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
                elif has_accept:
                    year_out = year or str(rec.get("year") or "")[:4]
                    rec["canonical_venue"] = clause[:80]
                    rec["venue_tier"] = "other_peer_reviewed"
                else:
                    continue
                rec["venue_status"] = _classify_track(clause, is_comment=True)
                rec["venue_evidence"] = "arxiv_comment"
                rec["venue_year"] = year_out
                return rec

    if doi_match is not None:
        matched, year, status = doi_match
        rec["canonical_venue"] = f"{matched['canonical']} {year}".strip()
        rec["venue_tier"] = matched["tier"]
        rec["venue_status"] = status
        rec["venue_evidence"] = "doi"
        rec["venue_year"] = year
        return rec

    if saw_review:
        rec["canonical_venue"] = "arXiv preprint"
        rec["venue_tier"] = "preprint"
        rec["venue_status"] = "under_review"
        rec["venue_evidence"] = "arxiv_comment"
        rec["venue_year"] = ""
        return rec

    rec["canonical_venue"] = "arXiv preprint" if rec.get("eprint") else (raw_venue or "unknown")
    rec["venue_tier"] = "preprint"
    rec["venue_status"] = "preprint"
    rec["venue_evidence"] = "none"
    rec["venue_year"] = ""
    return rec
