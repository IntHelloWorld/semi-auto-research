"""Initial setup, OpenAlex API key, CrossRef Polite Pool email, and gate checks for lit_search.py."""

from __future__ import annotations

import getpass
import sys
import urllib.parse
from typing import Any

from _common import (
    CONTACT_EMAIL_ENV,
    CROSSREF_MAILTO_ENV,
    OPENALEX_API_KEY_ENV,
    OPENALEX_SETUP_URL,
    is_valid_contact_email,
    load_user_config,
    mask_secret,
    resolve_contact_email,
    resolve_openalex_api_key,
    save_user_config,
    user_config_path,
)
from _lit_sources import _fetch_json_with_429


_RATE_LIMIT_KEYS = (
    "daily_budget_usd", "daily_used_usd", "daily_remaining_usd",
    "credits_limit", "credits_used", "credits_remaining",
    "resets_at", "resets_in_seconds",
)


def _compact_rate_limit(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    inner = raw.get("rate_limit") if isinstance(raw.get("rate_limit"), dict) else raw
    compact = {k: inner[k] for k in _RATE_LIMIT_KEYS if k in inner}
    return compact if compact else inner


def _openalex_setup_hint(reason: str) -> dict[str, Any]:
    cfg_path = user_config_path().as_posix()
    return {
        "source": "openalex", "needs_api_key": True, "reason": reason,
        "setup_url": OPENALEX_SETUP_URL, "env_var": OPENALEX_API_KEY_ENV, "config_path": cfg_path,
        "cli_setup": "python lit_search.py setup --openalex-key <YOUR_KEY> --contact-email <YOUR_EMAIL>",
        "instructions": (
            f"Create a free OpenAlex API key at {OPENALEX_SETUP_URL} (instant signup, $1/day free budget). "
            f"Then run `python lit_search.py setup --openalex-key <YOUR_KEY> --contact-email <YOUR_EMAIL>` "
            f"(stored outside the repo at {cfg_path}) or set {OPENALEX_API_KEY_ENV}."
        ),
    }


def _crossref_setup_hint(reason: str) -> dict[str, Any]:
    cfg_path = user_config_path().as_posix()
    return {
        "source": "crossref", "needs_contact_email": True, "reason": reason,
        "env_var": CONTACT_EMAIL_ENV, "fallback_env_var": CROSSREF_MAILTO_ENV, "config_path": cfg_path,
        "cli_setup": "python lit_search.py setup --contact-email <YOUR_EMAIL>",
        "instructions": (
            f"Provide a real contact email (not a placeholder like example.org) for CrossRef's Polite Pool. "
            f"Save it via `python lit_search.py setup --contact-email <YOUR_EMAIL>` "
            f"(stored outside the repo at {cfg_path}) or set {CONTACT_EMAIL_ENV}."
        ),
    }


def _check_initial_gate(explicit_key: str | None = None, explicit_email: str | None = None) -> dict[str, Any]:
    key, key_source = resolve_openalex_api_key(explicit_key)
    email, email_source = resolve_contact_email(explicit_email)
    email_ok = bool(email and is_valid_contact_email(email))
    missing: list[str] = []
    hints: list[dict[str, Any]] = []
    if not key:
        missing.append("openalex_api_key")
        hints.append(_openalex_setup_hint("not_configured"))
    if not email_ok:
        missing.append("contact_email")
        hints.append(_crossref_setup_hint("not_configured" if not email else "invalid_email"))
    return {
        "key": key, "key_source": key_source, "email": email, "email_source": email_source,
        "email_ok": email_ok, "missing": missing, "hints": hints,
    }


def _handle_set_openalex_key(raw_key: str) -> dict[str, Any]:
    key = (raw_key or (getpass.getpass("OpenAlex API key: ") if sys.stdin.isatty() else sys.stdin.readline())).strip()
    if not key:
        raise ValueError("OpenAlex API key cannot be empty")
    cfg = load_user_config()
    cfg["openalex_api_key"] = key
    path = save_user_config(cfg)
    return {"ok": True, "action": "set_openalex_key", "config_path": path.as_posix(), "masked_key": mask_secret(key)}


def _handle_setup(raw_key: str | None, raw_email: str | None, check: bool = False,
                  timeout: int = 15, fixture: dict[str, Any] | None = None) -> dict[str, Any]:
    if raw_key is None and raw_email is None and not check:
        raise ValueError("Provide --openalex-key and/or --contact-email")
    cfg = load_user_config()
    changed = False
    if raw_key is not None:
        key = (raw_key or (getpass.getpass("OpenAlex API key: ") if sys.stdin.isatty() else sys.stdin.readline())).strip()
        if not key:
            raise ValueError("OpenAlex API key cannot be empty")
        cfg["openalex_api_key"] = key
        changed = True
    if raw_email is not None:
        email = (raw_email or (input("Contact email (CrossRef Polite Pool): ") if sys.stdin.isatty() else sys.stdin.readline())).strip()
        if not is_valid_contact_email(email):
            raise ValueError(f"Invalid or placeholder contact email '{email}'. Provide a real email address (not example.org).")
        cfg["contact_email"] = email
        changed = True
    path = save_user_config(cfg) if changed else user_config_path()
    gate = _check_initial_gate()
    result: dict[str, Any] = {
        "ok": True, "action": "setup", "config_path": path.as_posix(),
        "openalex_key_configured": bool(gate["key"]),
        "masked_key": mask_secret(gate["key"]) if gate["key"] else "",
        "contact_email_configured": gate["email_ok"],
        "contact_email": gate["email"] or "",
        "ready_for_harvest": not gate["missing"],
        "missing_requirements": gate["missing"],
    }
    if check:
        chk = _handle_check_pipeline(None, None, timeout, fixture)
        result["ok"] = bool(chk.get("ok"))
        result["ready_for_harvest"] = bool(chk.get("ready_for_harvest"))
        result["missing_requirements"] = chk.get("missing_requirements", [])
        result["rate_limit"] = chk.get("rate_limit")
        if chk.get("openalex_error"):
            result["openalex_error"] = chk["openalex_error"]
    return result


def _handle_check_openalex(explicit_key: str | None, timeout: int, fixture: dict[str, Any] | None,
                           resolved_key: tuple[str | None, str] | None = None) -> dict[str, Any]:
    key, key_source = resolved_key if resolved_key is not None else resolve_openalex_api_key(explicit_key)
    cfg_path = user_config_path().as_posix()
    if key_source == "none" or not key:
        hint = _openalex_setup_hint("not_configured")
        return {"ok": False, "configured": False, "key_source": "none", "config_path": cfg_path, **hint}
    if fixture is not None:
        if (fixture.get("errors") or {}).get("rate_limit"):
            return {"ok": False, "configured": True, "source": key_source, "key_source": key_source,
                    "masked_key": mask_secret(key), "config_path": cfg_path, "error": str(fixture["errors"]["rate_limit"])}
        rate_limit = fixture.get("rate_limit") or {}
    else:
        url = f"https://api.openalex.org/rate-limit?api_key={urllib.parse.quote(key, safe='')}"
        try:
            rate_limit = _fetch_json_with_429(url, timeout, retry_once=False, source_name="OpenAlex")
        except Exception as exc:  # noqa: BLE001 - report key status cleanly
            return {"ok": False, "configured": True, "source": key_source, "key_source": key_source,
                    "masked_key": mask_secret(key), "config_path": cfg_path, "error": str(exc),
                    "setup_url": OPENALEX_SETUP_URL}
    return {"ok": True, "configured": True, "source": key_source, "key_source": key_source,
            "masked_key": mask_secret(key), "config_path": cfg_path, "rate_limit": _compact_rate_limit(rate_limit)}


def _handle_check_pipeline(explicit_key: str | None, explicit_email: str | None,
                           timeout: int, fixture: dict[str, Any] | None) -> dict[str, Any]:
    gate = _check_initial_gate(explicit_key, explicit_email)
    oa_res = _handle_check_openalex(
        explicit_key, timeout, fixture,
        resolved_key=(gate["key"], gate["key_source"]),
    )
    ready = bool(oa_res.get("ok") and gate["email_ok"])
    out: dict[str, Any] = {
        "ok": ready, "ready_for_harvest": ready, "configured": bool(oa_res.get("configured")),
        "openalex_key_configured": bool(oa_res.get("configured")),
        "openalex_key_source": oa_res.get("key_source", "none"),
        "masked_key": oa_res.get("masked_key", ""),
        "contact_email_configured": gate["email_ok"], "contact_email": gate["email"] or "",
        "contact_email_source": gate["email_source"],
        "config_path": oa_res.get("config_path", user_config_path().as_posix()),
        "rate_limit": oa_res.get("rate_limit"),
        "missing_requirements": gate["missing"], "setup_hints": gate["hints"],
    }
    if oa_res.get("error"):
        out["openalex_error"] = oa_res["error"]
    return out
