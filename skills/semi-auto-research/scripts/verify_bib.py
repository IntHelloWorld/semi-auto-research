"""Pure-stdlib BibTeX parser and provenance validator (optional online title check)."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import difflib
import json
import re
import sys
import urllib.parse
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import (  # noqa: E402
    LOCATOR_FIELDS,
    VALID_PROVENANCE_SOURCES,
    http_get,
    read_text,
    resolve_contact_email,
    resolve_openalex_api_key,
    run_cli,
)

_ENTRY_RE = re.compile(r"@([a-zA-Z]+)\s*\{\s*([^,\s]+)\s*,")
_PROVENANCE_RE = re.compile(r"verified_via\s*:\s*([a-zA-Z0-9_-]+)", re.IGNORECASE)
_FIELD_RE = re.compile(r"\s*([a-zA-Z][a-zA-Z0-9_-]*)\s*=\s*")
_ARXIV_ID_RE = re.compile(r"(\d{4}\.\d{4,5}|[a-z\-]+(?:\.[A-Z]{2})?/\d{7})(?:v\d+)?", re.IGNORECASE)
_NON_CITABLE = frozenset({"comment", "preamble", "string"})
_REQUIRED_FIELDS = ("title", "author", "year")


def _brace_block(text: str, open_idx: int) -> tuple[str, int] | None:
    depth, escaped = 0, False
    for idx in range(open_idx, len(text)):
        ch = text[idx]
        if escaped:
            escaped = False
        elif ch == "\\":
            escaped = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[open_idx + 1:idx], idx
    return None


def _parse_fields(body: str) -> dict[str, str]:
    fields, i, n = {}, 0, len(body)
    while i < n:
        m = _FIELD_RE.match(body, i)
        if not m:
            nxt = body.find(",", i)
            if nxt == -1:
                break
            i = nxt + 1
            continue
        name, i = m.group(1).lower(), m.end()
        if i < n and body[i] == "{":
            block = _brace_block(body, i)
            if block is None:
                break
            fields[name], i = block[0].strip(), block[1] + 1
        elif i < n and body[i] == '"':
            end = body.find('"', i + 1)
            while end != -1 and body[end - 1] == "\\":
                end = body.find('"', end + 1)
            if end == -1:
                break
            fields[name], i = body[i + 1:end].strip(), end + 1
        else:
            end = i
            while end < n and body[end] not in ",\n":
                end += 1
            fields[name], i = body[i:end].strip(), end
    return fields


def _adjacent_provenance(prefix: str) -> str | None:
    """`% verified_via:` must sit directly above the entry; a blank line breaks adjacency."""
    lines = prefix.split("\n")
    if lines and not lines[-1].strip():
        lines.pop()
    for line in reversed(lines):
        stripped = line.strip()
        if not stripped.startswith("%"):
            return None
        m = _PROVENANCE_RE.search(stripped)
        if m:
            return m.group(1).lower()
    return None


def parse_bib_text(text: str) -> tuple[list[dict[str, Any]], list[str]]:
    text = text.replace("\r\n", "\n")
    entries, errors, pos = [], [], 0
    while (at := text.find("@", pos)) != -1:
        line_start = text.rfind("\n", 0, at) + 1
        if text[line_start:at].lstrip().startswith("%"):
            nl = text.find("\n", at)
            pos = len(text) if nl == -1 else nl + 1
            continue
        m = _ENTRY_RE.match(text, at)
        open_idx = text.find("{", at)
        kind = re.match(r"@([a-zA-Z]+)", text[at:])
        if m is None and not (kind and kind.group(1).lower() in _NON_CITABLE and open_idx != -1):
            errors.append(f"Malformed entry header near offset {at}: {text[at:at + 40]!r}")
            pos = at + 1
            continue
        block = _brace_block(text, open_idx)
        if block is None:
            errors.append(f"Unbalanced braces near offset {at}")
            break
        if m is not None:
            inner = block[0]
            body = inner[inner.find(",") + 1:] if "," in inner else ""
            entries.append({"type": m.group(1).lower(), "key": m.group(2).strip(),
                            "provenance": _adjacent_provenance(text[pos:at]), "fields": _parse_fields(body)})
        pos = block[1] + 1
    return entries, errors


def parse_bib_file(path: Path) -> tuple[list[dict[str, Any]], list[str]]:
    return parse_bib_text(read_text(path)) if path.is_file() else ([], [f"BibTeX file not found: {path}"])


def _norm_title(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", re.sub(r"\\[a-zA-Z]+|[{}]", "", title).lower())


def _fetch_doi_title(doi: str, timeout: int) -> str | None:
    """Resolve a DOI title via OpenAlex (free single-entity lookup), falling back to CrossRef."""
    api_key, _ = resolve_openalex_api_key()
    q_params: dict[str, str] = {"select": "display_name,title"}
    if api_key:
        q_params["api_key"] = api_key
    oa_url = (
        f"https://api.openalex.org/works/https://doi.org/{urllib.parse.quote(doi, safe='/')}"
        f"?{urllib.parse.urlencode(q_params, safe=',')}"
    )
    try:
        oa = json.loads(http_get(oa_url, timeout))
        title = oa.get("display_name") or oa.get("title")
        if isinstance(title, str) and title.strip():
            return title.strip()
    except Exception:  # noqa: BLE001 - fall back to CrossRef
        pass
    cr_url = f"https://api.crossref.org/works/{urllib.parse.quote(doi)}"
    email, _ = resolve_contact_email()
    if email:
        cr_url += f"?mailto={urllib.parse.quote(email, safe='')}"
    data = json.loads(http_get(cr_url, timeout))
    titles = data.get("message", {}).get("title") or []
    return titles[0] if titles else None


def _fetch_remote_title(fields: dict[str, str], timeout: int) -> tuple[str | None, str]:
    """Resolve the canonical title via DOI (OpenAlex then CrossRef) or arXiv id; (None, reason) when unverifiable."""
    doi = re.sub(r"^https?://(dx\.)?doi\.org/", "", fields.get("doi", "").strip(), flags=re.IGNORECASE)
    if doi:
        return _fetch_doi_title(doi, timeout), f"doi:{doi}"
    source = fields.get("eprint", "") or (fields.get("url", "") if "arxiv.org" in fields.get("url", "") else "")
    m = _ARXIV_ID_RE.search(source)
    if not m:
        return None, "no DOI or arXiv identifier"
    xml = http_get(f"https://export.arxiv.org/api/query?id_list={m.group(1)}", timeout, "application/atom+xml")
    entry = ET.fromstring(xml).find("{http://www.w3.org/2005/Atom}entry")
    title = entry.findtext("{http://www.w3.org/2005/Atom}title") if entry is not None else None
    return (re.sub(r"\s+", " ", title).strip() if title else None), f"arxiv:{m.group(1)}"


def verify_bib_file(path: Path, require_provenance: bool = True, allow_empty: bool = False,
                    only_keys: set[str] | None = None, online: bool = False, timeout: int = 15) -> dict[str, Any]:
    entries, errors = parse_bib_file(path)
    warnings: list[str] = []
    keys: list[str] = [e["key"] for e in entries if e["type"] not in _NON_CITABLE]
    errors += [f"Duplicate citation key '{k}'" for k in sorted({k for k in keys if keys.count(k) > 1})]
    checked = 0
    online_jobs: list[tuple[str, dict[str, str]]] = []
    for entry in entries:
        key, fields, prov = entry["key"], entry["fields"], entry["provenance"]
        if entry["type"] in _NON_CITABLE or (only_keys is not None and key not in only_keys):
            continue
        checked += 1
        missing = [f for f in _REQUIRED_FIELDS if not fields.get(f)]
        if missing:
            errors.append(f"Entry '{key}' missing field(s): {', '.join(missing)}")
        sink = errors if require_provenance else warnings
        if prov is None:
            sink.append(f"Entry '{key}' lacks an adjacent '% verified_via: <source>' comment")
        elif prov not in VALID_PROVENANCE_SOURCES:
            sink.append(f"Entry '{key}' has unknown verified_via '{prov}'")
        elif prov != "user_provided" and not any(fields.get(f) for f in LOCATOR_FIELDS):
            sink.append(f"Entry '{key}' (verified_via: {prov}) needs a locator field: {', '.join(LOCATOR_FIELDS)}")
        if online and prov != "user_provided":
            online_jobs.append((key, fields))

    def _check_one(job: tuple[str, dict[str, str]]) -> tuple[str, dict[str, str], str | None, str | None, Exception | None]:
        jkey, jfields = job
        try:
            remote, ref = _fetch_remote_title(jfields, timeout)
            return jkey, jfields, remote, ref, None
        except Exception as exc:  # noqa: BLE001 - network is best-effort
            return jkey, jfields, None, None, exc

    if len(online_jobs) > 1:
        with ThreadPoolExecutor(max_workers=4) as pool:
            outcomes = list(pool.map(_check_one, online_jobs))
    else:
        outcomes = [_check_one(job) for job in online_jobs]
    for key, fields, remote, ref, exc in outcomes:
        if exc is not None:
            warnings.append(f"Entry '{key}': online check failed ({exc})")
        elif remote is None:
            warnings.append(f"Entry '{key}': cannot verify online ({ref})")
        elif difflib.SequenceMatcher(None, _norm_title(remote), _norm_title(fields.get("title", ""))).ratio() < 0.9:
            errors.append(f"Entry '{key}': title does not match {ref} ('{remote}')")
    if checked == 0 and not allow_empty and only_keys is None:
        errors.append(f"No BibTeX entries found in {path.name}")
    return {"ok": not errors, "bib_path": path.as_posix(), "entry_count": len(keys),
            "keys": sorted(set(keys)), "errors": errors, "warnings": warnings}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate BibTeX syntax, keys, provenance and locators.")
    parser.add_argument("--bib", required=True)
    parser.add_argument("--require-provenance", action="store_true", help="Missing provenance/locator is an error.")
    parser.add_argument("--allow-empty", action="store_true")
    parser.add_argument("--online", action="store_true", help="Re-resolve DOI/arXiv ids and compare titles.")
    parser.add_argument("--timeout", type=int, default=15)
    args = parser.parse_args(argv)
    return run_cli(lambda: verify_bib_file(Path(args.bib).expanduser().resolve(), args.require_provenance,
                                           args.allow_empty, online=args.online, timeout=args.timeout))


if __name__ == "__main__":
    raise SystemExit(main())
