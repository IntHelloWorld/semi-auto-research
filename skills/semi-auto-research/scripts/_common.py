"""Shared zero-dependency helpers for the semi-auto-research skill scripts."""

from __future__ import annotations

import hashlib
import http.client
import json
import math
import operator
import os
import re
import ssl
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

SCHEMA_VERSION = "1.0"
STAGE_ORDER = ("01_ideation", "02_plan", "03_experiments", "04_paper")
ARTIFACTS_ENV = "SEMI_AUTO_RESEARCH_ARTIFACTS_ROOT"
RETRY_LIMIT = 3
DEFAULT_MAX_TRACKED_MB = 10.0

DEFAULT_ALLOWED_ROOT_DIRS = frozenset({
    "docs", "src", "third_party", "experiments", "paper", "artifacts",
    ".git", ".venv", "venv", ".github", ".gitlab", ".devcontainer", ".vscode", ".idea",
    ".agents", ".agent", "_agents", "_agent", ".claude", ".cursor", ".codex", ".gemini",
})
DEFAULT_ALLOWED_ROOT_FILES = frozenset({
    "research_state.json", "README.md", ".gitignore", ".gitattributes", ".gitmodules", ".editorconfig",
    ".pre-commit-config.yaml", ".python-version", "LICENSE", "LICENSE.md", "LICENSE.txt", "CITATION.cff",
    "CONTRIBUTING.md", "CHANGELOG.md", "AGENTS.md", "GEMINI.md", "CLAUDE.md",
    "pyproject.toml", "setup.py", "setup.cfg", "requirements.txt", "requirements-dev.txt", "environment.yml",
    "uv.lock", "poetry.lock", "Pipfile", "Pipfile.lock", "tox.ini", "noxfile.py",
    "package.json", "package-lock.json", "pnpm-lock.yaml", "yarn.lock", "tsconfig.json",
    "Cargo.toml", "Cargo.lock", "go.mod", "go.sum", "pom.xml", "build.gradle", "build.gradle.kts",
    "settings.gradle", "settings.gradle.kts", "Makefile", "CMakeLists.txt", "Dockerfile", "docker-compose.yml",
})
# Used only when the repo is not a Git repository (otherwise `git ls-files` is the source of truth).
WALK_IGNORED_DIRS = frozenset({
    ".git", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox",
    "node_modules", "target", "build", "dist", ".gradle", ".venv", "venv",
})
CODE_EXTENSIONS = frozenset({
    ".py", ".pyi", ".sh", ".bash", ".zsh", ".ps1", ".bat", ".cmd",
    ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs",
    ".c", ".h", ".cc", ".cpp", ".cxx", ".hpp", ".hxx",
    ".java", ".kt", ".kts", ".scala", ".go", ".rs", ".rb", ".php",
    ".cs", ".fs", ".swift", ".r", ".jl", ".lua", ".sql",
    ".json", ".toml", ".yaml", ".yml", ".cfg", ".ini", ".cmake", ".mk",
})

USER_CONFIG_ENV = "SEMI_AUTO_RESEARCH_CONFIG"
OPENALEX_API_KEY_ENV = "OPENALEX_API_KEY"
OPENALEX_SETUP_URL = "https://openalex.org/settings/api"
CONTACT_EMAIL_ENV = "SEMI_AUTO_RESEARCH_CONTACT_EMAIL"
CROSSREF_MAILTO_ENV = "CROSSREF_MAILTO"
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_PLACEHOLDER_EMAIL_DOMAINS = frozenset({"example.org", "example.com", "example.net", "test.com", "localhost"})
VALID_PROVENANCE_SOURCES = frozenset({
    "arxiv", "openalex", "web_search", "doi", "user_provided", "dblp", "crossref",
})
LOCATOR_FIELDS = ("doi", "eprint", "url")
VALID_FEASIBILITY_VERDICTS = frozenset({"go", "conditional", "no-go", "feasible", "infeasible"})
BLOCKING_FEASIBILITY_VERDICTS = frozenset({"no-go", "infeasible"})
VALID_HYPOTHESIS_VERDICTS = frozenset({"supported", "mixed", "inconclusive", "falsified"})
VALID_RUN_KINDS = frozenset({"pilot", "full", "ablation", "debug"})
VALID_RUN_STATUSES = frozenset({"passed", "failed", "falsified", "aborted"})
# Frontmatter keys that legitimately change after approval; excluded from content locks.
LIFECYCLE_KEYS = frozenset({"status", "supersedes_reason", "updated_at", "resolution_status", "resolved_to_version"})

RUN_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]*$")
VERSION_RE = re.compile(r"^v([1-9][0-9]*)$")
PLAN_DIR_RE = re.compile(r"^plan_v([1-9][0-9]*)$")
MACRO_RE = re.compile(r"^[A-Za-z]+$")
CB_RE = re.compile(
    r"^\s*(?P<id>[A-Za-z][\w-]*)\s*:\s*(?P<metric>[A-Za-z_][\w.-]*)\s*(?P<op><=|>=|==|!=|<|>)\s*"
    r"(?P<threshold>[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)\s*(?:@\s*(?P<kinds>[a-z,\s]+))?\s*$"
)
_CB_OPS = {"<": operator.lt, "<=": operator.le, ">": operator.gt, ">=": operator.ge,
           "==": operator.eq, "!=": operator.ne}

_CJK_RE = re.compile(
    r"[\u2e80-\u2eff\u3000-\u303f\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uff00-\uffef]"
)
_FENCED_CODE_RE = re.compile(r"```.*?```", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`[^`\n]*`")
_PLACEHOLDER_TOKEN_RE = re.compile(r"\bTBD\b|\bTODO:")
# Template prompts like `<Describe ...>`; the lookbehind skips generics such as `Map<String>`.
_ANGLE_PLACEHOLDER_RE = re.compile(r"(?<![\w])<([A-Z][A-Za-z0-9 ,./&|():'\-`]{2,140}|e\.g\.,[^>\n]{2,120})>")


# ---------------------------------------------------------------- paths & I/O

def skill_root() -> Path:
    return Path(__file__).resolve().parent.parent


def templates_dir() -> Path:
    return skill_root() / "assets" / "templates"


def latex_templates_dir() -> Path:
    return skill_root() / "assets" / "latex_templates"


def now_utc_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8").replace("\r\n", "\n")


def write_text_atomic(path: Path, text: str) -> None:
    """Write via temp file + os.replace so a crash never leaves a truncated file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def load_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def save_json(path: Path, data: Any) -> None:
    write_text_atomic(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def print_json(obj: Any) -> None:
    print(json.dumps(obj, indent=2, ensure_ascii=False))


def parse_json_or_file(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    data = load_json(Path(raw[1:]).expanduser()) if raw.startswith("@") else json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON object")
    return data


def normalize_relpath(path: Path, base: Path) -> str:
    """POSIX relative path when under `base`, else POSIX absolute path."""
    try:
        return path.resolve().relative_to(base.resolve()).as_posix()
    except ValueError:
        return path.resolve().as_posix()


def is_under(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def is_valid_contact_email(value: str) -> bool:
    email = value.strip().lower()
    if not _EMAIL_RE.match(email):
        return False
    domain = email.rsplit("@", 1)[1]
    return domain not in _PLACEHOLDER_EMAIL_DOMAINS


def resolve_contact_email(explicit: str | None = None) -> tuple[str | None, str]:
    if explicit and explicit.strip():
        return explicit.strip(), "cli"
    for env_name in (CONTACT_EMAIL_ENV, CROSSREF_MAILTO_ENV):
        env_val = os.environ.get(env_name)
        if env_val and env_val.strip():
            return env_val.strip(), "env"
    cfg_val = load_user_config().get("contact_email")
    if isinstance(cfg_val, str) and cfg_val.strip():
        return cfg_val.strip(), "config"
    return None, "none"


_TRANSIENT_HTTP_CODES = frozenset({500, 502, 503, 504})


def http_get(url: str, timeout: int, accept: str = "application/json",
             headers: dict[str, str] | None = None, retries: int = 1) -> str:
    email, _ = resolve_contact_email()
    user_agent = f"SemiAutoResearch/1.0 (mailto:{email})" if email else "SemiAutoResearch/1.0"
    req_headers = {"User-Agent": user_agent, "Accept": accept}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers)
    attempts = max(1, retries + 1)
    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read().decode(resp.headers.get_content_charset() or "utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            if exc.code not in _TRANSIENT_HTTP_CODES or attempt + 1 >= attempts:
                raise
            time.sleep(0.6)
        except (http.client.HTTPException, TimeoutError, ssl.SSLError, urllib.error.URLError):
            if attempt + 1 >= attempts:
                raise
            time.sleep(0.6)
    raise RuntimeError("http_get exhausted attempts unexpectedly")


def user_config_path() -> Path:
    raw = os.environ.get(USER_CONFIG_ENV)
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".config" / "semi-auto-research" / "config.json"


_USER_CONFIG_CACHE: tuple[str, int, int, dict[str, Any]] | None = None


def load_user_config() -> dict[str, Any]:
    global _USER_CONFIG_CACHE
    path = user_config_path()
    try:
        st = path.stat()
    except OSError:
        _USER_CONFIG_CACHE = None
        return {}
    cache_key = (str(path), st.st_mtime_ns, st.st_size)
    if _USER_CONFIG_CACHE is not None and _USER_CONFIG_CACHE[:3] == cache_key:
        return dict(_USER_CONFIG_CACHE[3])
    try:
        data = load_json(path)
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    _USER_CONFIG_CACHE = (*cache_key, dict(data))
    return dict(data)


def save_user_config(data: dict[str, Any]) -> Path:
    global _USER_CONFIG_CACHE
    path = user_config_path()
    _USER_CONFIG_CACHE = None
    write_text_atomic(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    _USER_CONFIG_CACHE = None
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return path


def resolve_openalex_api_key(explicit: str | None = None) -> tuple[str | None, str]:
    if explicit and explicit.strip():
        return explicit.strip(), "cli"
    env_val = os.environ.get(OPENALEX_API_KEY_ENV)
    if env_val and env_val.strip():
        return env_val.strip(), "env"
    cfg_val = load_user_config().get("openalex_api_key")
    if isinstance(cfg_val, str) and cfg_val.strip():
        return cfg_val.strip(), "config"
    return None, "none"


def mask_secret(value: str) -> str:
    return f"{value[:4]}...{value[-4:]}" if len(value) >= 10 else "***"


def run_cli(handler: Callable[[], dict[str, Any]]) -> int:
    """Run a script body, printing JSON and mapping failures to exit code 1."""
    try:
        result = handler()
    except Exception as exc:  # noqa: BLE001 - CLI boundary
        print_json({"ok": False, "error": str(exc)})
        return 1
    print_json(result)
    return 0 if result.get("ok", True) else 1


# ---------------------------------------------------------------- state

def load_state(repo_root: Path) -> dict[str, Any]:
    state_path = repo_root / "research_state.json"
    if not state_path.is_file():
        raise FileNotFoundError(f"Missing research_state.json at {state_path}")
    data = load_json(state_path)
    if not isinstance(data, dict):
        raise ValueError("research_state.json must be a JSON object")
    return data


def save_state(repo_root: Path, state: dict[str, Any]) -> None:
    state["updated_at"] = now_utc_iso()
    save_json(repo_root / "research_state.json", state)


@contextmanager
def state_lock(repo_root: Path, timeout: float = 60.0, stale_after: float = 900.0) -> Iterator[None]:
    """Cross-process mutex (outside the repo) guarding read-modify-write of state and ledgers."""
    key = hashlib.sha1(str(repo_root.resolve()).lower().encode("utf-8")).hexdigest()[:16]
    lock_path = Path(tempfile.gettempdir()) / f"semi-auto-research-{key}.lock"
    deadline = time.monotonic() + timeout
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except FileExistsError:
            try:
                if time.time() - lock_path.stat().st_mtime > stale_after:
                    lock_path.unlink()
                    continue
            except FileNotFoundError:
                continue
            if time.monotonic() > deadline:
                raise TimeoutError(f"Timed out waiting for lock {lock_path}")
            time.sleep(0.1)
    try:
        os.write(fd, str(os.getpid()).encode("ascii"))
        yield
    finally:
        os.close(fd)
        try:
            lock_path.unlink()
        except FileNotFoundError:
            pass


def history_entry(state: dict[str, Any], key: str, version: str | None) -> dict[str, Any] | None:
    for item in state.get("version_history", {}).get(key, []):
        if version and item.get("version") == version:
            return item
    return None


def version_status(state: dict[str, Any], key: str, version: str | None) -> str | None:
    entry = history_entry(state, key, version)
    return str(entry.get("status", "")).lower() if entry else None


def next_version_label(existing: list[str]) -> str:
    nums = [int(m.group(1)) for m in (VERSION_RE.match(str(v).strip()) for v in existing) if m]
    return f"v{max(nums, default=0) + 1}"


def exp_dir(repo_root: Path, plan_version: str) -> Path:
    return repo_root / "experiments" / f"plan_{plan_version}"


def resolve_artifacts_root(repo_root: Path, state: dict[str, Any]) -> Path:
    """Env var override keeps machine-specific external disks out of the committed state."""
    raw = os.environ.get(ARTIFACTS_ENV) or state.get("storage", {}).get("artifacts_root", "artifacts")
    p = Path(raw).expanduser()
    return p.resolve() if p.is_absolute() else (repo_root / p).resolve()


def format_artifacts_root_for_state(repo_root: Path, artifacts_root: str) -> str:
    p = Path(artifacts_root).expanduser()
    return normalize_relpath(p if p.is_absolute() else repo_root / p, repo_root)


# ---------------------------------------------------------------- frontmatter

def _strip_quotes(value: str) -> str:
    v = value.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
        inner = v[1:-1]
        return inner.replace('\\"', '"').replace("\\\\", "\\") if v[0] == '"' else inner.replace("''", "'")
    return v


def _split_outside_quotes(text: str, sep: str) -> list[str]:
    parts, buf, quote = [], [], None
    for ch in text:
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
            buf.append(ch)
        elif ch == sep:
            parts.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    parts.append("".join(buf).strip())
    return [p for p in parts if p]


def _strip_inline_comment(value: str) -> str:
    quote = None
    for idx, ch in enumerate(value):
        if quote:
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
        elif ch == "#" and (idx == 0 or value[idx - 1].isspace()):
            return value[:idx].rstrip()
    return value


def _parse_scalar(raw: str) -> Any:
    v = raw.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
        return _strip_quotes(v)
    low = v.lower()
    if low in ("true", "false"):
        return low == "true"
    if low in ("null", "~"):
        return None
    if v.startswith("[") and v.endswith("]"):
        return [_strip_quotes(p) for p in _split_outside_quotes(v[1:-1], ",")]
    return v


def _split_key_value(line: str) -> tuple[str, str] | None:
    quote = None
    for idx, ch in enumerate(line):
        if quote:
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
        elif ch == ":" and (idx + 1 == len(line) or line[idx + 1].isspace()):
            key = line[:idx].strip()
            return (key, line[idx + 1:].strip()) if key else None
    return None


def parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """Minimal stdlib YAML subset: scalars, quoted strings, inline/block lists, comments; BOM/CRLF safe."""
    normalized = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    if not normalized.startswith("---\n"):
        return {}, normalized
    end = normalized.find("\n---\n", 3)
    if end == -1:
        if not normalized.endswith("\n---"):
            return {}, normalized
        fm_text, body = normalized[4:-4], ""
    else:
        fm_text, body = normalized[4:end], normalized[end + 5:]

    meta: dict[str, Any] = {}
    lines = fm_text.split("\n")
    i = 0
    while i < len(lines):
        stripped = lines[i].strip()
        kv = _split_key_value(stripped) if stripped and not stripped.startswith("#") else None
        i += 1
        if kv is None:
            continue
        key, raw_val = kv
        value = _strip_inline_comment(raw_val)
        if value:
            meta[key] = _parse_scalar(value)
            continue
        items = []
        while i < len(lines):
            sub = lines[i].strip()
            if not sub or sub.startswith("#"):
                i += 1
            elif sub.startswith("- "):
                items.append(_strip_quotes(_strip_inline_comment(sub[2:].strip())))
                i += 1
            else:
                break
        meta[key] = items if items else ""
    return meta, body


def _format_yaml_value(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    text = str(value)
    needs_quote = (
        text == "" or text != text.strip()
        or any(tok in text for tok in (": ", "#", "\n", "[", "]", "{", "}", '"', "'"))
        or text[0] in "-?*&!|>%@`" or text.endswith(":")
    )
    if needs_quote:
        return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return text


def render_frontmatter(meta: dict[str, Any]) -> str:
    lines = ["---"]
    for key, val in meta.items():
        if isinstance(val, list):
            lines.append(f"{key}: []" if not val else f"{key}:")
            lines.extend(f"  - {_format_yaml_value(item)}" for item in val)
        else:
            lines.append(f"{key}: {_format_yaml_value(val)}")
    return "\n".join(lines + ["---"]) + "\n"


def read_frontmatter(path: Path) -> dict[str, Any]:
    return parse_frontmatter(read_text(path))[0] if path.is_file() else {}


def update_frontmatter(path: Path, updates: dict[str, Any]) -> dict[str, Any]:
    meta, body = parse_frontmatter(read_text(path))
    meta.update(updates)
    write_text_atomic(path, render_frontmatter(meta) + (body if body.startswith("\n") else "\n" + body))
    return meta


def extract_headings(body: str) -> list[str]:
    headings, in_fence = [], False
    for line in body.split("\n"):
        stripped = line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
        elif not in_fence:
            m = re.match(r"^#{1,6}\s+(.+?)\s*$", stripped)
            if m:
                headings.append(m.group(1))
    return headings


def has_placeholder_text(text: str) -> list[str]:
    """Unresolved template prompts (ignores code spans, comparisons, and generics)."""
    cleaned = _INLINE_CODE_RE.sub("", _FENCED_CODE_RE.sub("", text))
    hits = [m.group(0) for m in _PLACEHOLDER_TOKEN_RE.finditer(cleaned)]
    hits += [m.group(0) for m in _ANGLE_PLACEHOLDER_RE.finditer(cleaned) if m.group(0) not in hits]
    return hits


def has_cjk(text: str) -> bool:
    return _CJK_RE.search(text) is not None


# ---------------------------------------------------------------- circuit breakers & evidence

def circuit_breaker_status(repo_root: Path, plan_version: str) -> str | None:
    cb = exp_dir(repo_root, plan_version) / "circuit_breaker.md"
    return str(read_frontmatter(cb).get("resolution_status", "")).lower() if cb.is_file() else None


def hypothesis_verdict(repo_root: Path, plan_version: str) -> str:
    return str(read_frontmatter(exp_dir(repo_root, plan_version) / "analysis.md").get("hypothesis_verdict", "")).lower()


def parse_circuit_breakers(items: Any) -> tuple[list[dict[str, Any]], list[str]]:
    """Parse `"CB1: metric < 0.6 @pilot,full"` rules (falsified when the comparison is true)."""
    if items in ("", None):
        items = []
    elif not isinstance(items, list):
        items = [items]
    rules, errors = [], []
    for raw in items:
        m = CB_RE.match(str(raw))
        if not m:
            errors.append(f"Unparseable circuit breaker '{raw}' (expected e.g. 'CB1: top1_acc < 0.60 @pilot,full')")
            continue
        kinds = [k.strip() for k in (m.group("kinds") or "").split(",") if k.strip()] or ["pilot", "full", "ablation"]
        bad = [k for k in kinds if k not in VALID_RUN_KINDS]
        if bad:
            errors.append(f"Circuit breaker '{raw}' uses unknown run kind(s): {', '.join(bad)}")
            continue
        rules.append({"id": m.group("id"), "metric": m.group("metric"), "op": m.group("op"),
                      "threshold": float(m.group("threshold")), "kinds": kinds})
    return rules, errors


def evaluate_circuit_breakers(
    rules: list[dict[str, Any]], kind: str, metrics: dict[str, Any]
) -> tuple[list[str], list[str]]:
    """Return (triggered rule ids, rule ids whose metric is missing or non-numeric)."""
    triggered, missing = [], []
    for rule in rules:
        if kind not in rule["kinds"]:
            continue
        value = metrics.get(rule["metric"])
        if isinstance(value, bool) or not isinstance(value, (int, float)) or math.isnan(float(value)):
            missing.append(f"{rule['id']} ({rule['metric']})")
        elif _CB_OPS[rule["op"]](float(value), rule["threshold"]):
            triggered.append(rule["id"])
    return triggered, missing


# ---------------------------------------------------------------- approval locks

def content_digest(path: Path) -> str:
    """Semantic digest: ignores lifecycle frontmatter, line endings, and ledger bookkeeping fields."""
    if path.suffix == ".md":
        meta, body = parse_frontmatter(read_text(path))
        stable = {k: v for k, v in meta.items() if k not in LIFECYCLE_KEYS}
        payload = json.dumps(stable, sort_keys=True, ensure_ascii=False) + "\n" + body.strip()
    elif path.name == "results.json":
        payload = json.dumps(load_json(path).get("runs", []), sort_keys=True, ensure_ascii=False)
    else:
        payload = read_text(path)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def compute_locks(repo_root: Path, paths: list[Path]) -> dict[str, str]:
    return {p.relative_to(repo_root).as_posix(): content_digest(p) for p in sorted(paths) if p.is_file()}


def verify_locks(repo_root: Path, state: dict[str, Any]) -> list[str]:
    problems = []
    for key, entries in state.get("version_history", {}).items():
        for entry in entries:
            for rel, digest in (entry.get("locks") or {}).items():
                target = repo_root / rel
                if not target.is_file():
                    problems.append(f"{key} {entry.get('version')}: locked file '{rel}' is missing")
                elif content_digest(target) != digest:
                    problems.append(
                        f"{key} {entry.get('version')}: locked file '{rel}' was modified after approval "
                        "(revert it or create a new version)"
                    )
    return problems


# ---------------------------------------------------------------- git

def _git(repo_root: Path, *args: str) -> subprocess.CompletedProcess[bytes] | None:
    try:
        proc = subprocess.run(["git", *args], cwd=str(repo_root), capture_output=True, timeout=60, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return proc if proc.returncode == 0 else None


def is_git_repo(repo_root: Path) -> bool:
    return (repo_root / ".git").exists()


def git_head_sha(repo_root: Path) -> str | None:
    proc = _git(repo_root, "rev-parse", "HEAD") if is_git_repo(repo_root) else None
    return proc.stdout.decode().strip() or None if proc else None


def git_is_dirty(repo_root: Path, pathspecs: tuple[str, ...] = ("src", "third_party")) -> bool | None:
    """True if code paths have uncommitted changes; None when not a Git repo."""
    if not is_git_repo(repo_root):
        return None
    proc = _git(repo_root, "status", "--porcelain", "--", *pathspecs)
    return None if proc is None else bool(proc.stdout.strip())


def git_listed_files(repo_root: Path) -> list[str] | None:
    """Tracked + untracked-but-not-ignored files (honors .gitignore); None when unavailable."""
    if not is_git_repo(repo_root):
        return None
    proc = _git(repo_root, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
    if proc is None:
        return None
    return [p for p in proc.stdout.decode("utf-8", errors="replace").split("\0") if p]
