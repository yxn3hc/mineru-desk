#!/usr/bin/env python3
"""MinerU Desk — Lightweight Batch PDF-to-Markdown Queue & Workbench.

Portable FastAPI + SQLite + subprocess queue wrapping the local MinerU CLI
without modifying any MinerU files. Supports Linux, macOS, and Windows.

Features:
- Per-file sequential batch upload & configurable-concurrency conversion queue
- Direct-to-disk standalone .md output (base64 images or text-only with captions)
- Optional source .pdf save-alongside & upload/artifact cache management
- Side-by-side PDF <-> Markdown split-pane comparison with interactive red boxes
- Persistent SQLite history, live SSE updates, log tail inspection & one-click retry
- Optional Admin Directory Lock (MINERU_ADMIN_PASSWORD) & site gate (MINERU_WEB_PASSWORD)
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import io
import json
import mimetypes
import os
import re
import secrets
import shutil
import signal
import sqlite3
import sys
import tempfile
import time
import urllib.parse
import uuid
import zipfile
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import uvicorn
from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel

# ---------------------------------------------------------------------------
# Configuration & Cross-Platform Auto-Discovery (Linux / macOS / Windows)
# ---------------------------------------------------------------------------

APP_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("MINERU_WEB_DATA_DIR", "").strip() or APP_DIR).expanduser().resolve()
STATIC_DIR = APP_DIR / "static"
UPLOADS_DIR = DATA_DIR / "uploads"
ARTIFACTS_DIR = DATA_DIR / "artifacts"
LOGS_DIR = DATA_DIR / "logs"
DB_PATH = DATA_DIR / "jobs.db"
SECRET_KEY_PATH = DATA_DIR / ".secret_key"

HOME_DIR = Path.home().resolve()
IS_WINDOWS = os.name == "nt"

HOST = os.environ.get("MINERU_WEB_HOST", "127.0.0.1")
PORT = int(os.environ.get("MINERU_WEB_PORT", "7860"))
JOB_TIMEOUT_SECONDS = int(os.environ.get("MINERU_JOB_TIMEOUT", "3600"))
MAX_CONCURRENCY = max(1, int(os.environ.get("MINERU_MAX_CONCURRENCY", "1")))
WORKER_SCRIPT_PATH = APP_DIR / "worker.py"
WORKER_IDLE_TTL = max(0, int(os.environ.get("MINERU_WORKER_IDLE_TTL", "120")))
WORKER_MAX_JOBS = max(1, int(os.environ.get("MINERU_WORKER_MAX_JOBS", "50")))
WARM_WORKER_ENABLED = (
    WORKER_IDLE_TTL > 0
    and os.environ.get("MINERU_WARM_WORKER", "1").strip().lower() not in {"0", "false", "no", "off"}
)
MAX_UPLOAD_MB = max(0, int(os.environ.get("MINERU_MAX_UPLOAD_MB", "200")))
MAX_UPLOAD_BYTES = MAX_UPLOAD_MB * 1024 * 1024
MAX_SSE_SUBSCRIBERS = 128
MAX_ZIP_EXTRACT_BYTES = 1024 * 1024 * 1024  # 1 GiB zip-bomb guard
MAX_ZIP_EXTRACT_FILES = 5000
DEFAULT_TIER_ENV = os.environ.get("MINERU_DEFAULT_TIER", "basic").strip().lower()

SAFE_ASSET_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
WIN_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}

AUTH_COOKIE_NAME = "mineru_session"
ADMIN_COOKIE_NAME = "mineru_admin_session"
AUTH_SESSION_TTL = int(os.environ.get("MINERU_AUTH_TTL", str(30 * 24 * 3600)))
AUTH_RATE_WINDOW_SEC = 300
AUTH_RATE_MAX_FAILS = 10
AUTH_PUBLIC_PATHS = {"/", "/api/health", "/api/auth/status", "/api/auth/login", "/api/auth/logout"}

MAX_LOG_TAIL_LINES = 80
MAX_LOG_TAIL_CHARS = 16000
MAX_PREVIEW_BYTES = 512 * 1024

ALLOWED_TIERS = ("basic", "flash", "standard", "advanced")
ALLOWED_OCR_MODES = ("auto", "txt", "ocr")
PDF_EXTENSIONS = frozenset({".pdf"})
IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tiff", ".jp2"})
OFFICE_EXTENSIONS = frozenset({".doc", ".docx", ".ppt", ".pptx", ".xls", ".xlsx", ".rtf", ".odt", ".ods", ".odp"})
WEB_DOC_EXTENSIONS = frozenset({".html", ".htm", ".shtml", ".mhtml", ".mht", ".csv", ".tsv", ".epub", ".ofd"})
TIERED_EXTENSIONS = PDF_EXTENSIONS | IMAGE_EXTENSIONS
FLASH_ONLY_EXTENSIONS = OFFICE_EXTENSIONS | WEB_DOC_EXTENSIONS
SUPPORTED_EXTENSIONS = TIERED_EXTENSIONS | FLASH_ONLY_EXTENSIONS
SUPPORTED_EXTENSIONS_LIST = sorted(SUPPORTED_EXTENSIONS)
ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07")
MD_REL_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\((images/[^)\s]+)\)")
MD_STRIP_IMAGE_LINE_RE = re.compile(
    r"^[ \t]*!\[[^\]]*\]\((?:images/[^)\s]+|data:image/[^)\s]+)\)[ \t]*\r?$",
    re.MULTILINE,
)
MD_STRIP_IMAGE_INLINE_RE = re.compile(
    r"!\[[^\]]*\]\((?:images/[^)\s]+|data:image/[^)\s]+)\)"
)


def _is_subpath(child: Path, parent: Path, *, allow_equal: bool = False) -> bool:
    """Cross-platform safe containment check using resolved paths."""
    try:
        rc = child.resolve()
        rp = parent.resolve()
        if not allow_equal and rc == rp:
            return False
        return rc.is_relative_to(rp)
    except (OSError, ValueError):
        return False


def _is_dir_writable(path: Path) -> bool:
    try:
        if not path.is_dir():
            return False
        if IS_WINDOWS:
            return os.access(path, os.W_OK)
        return os.access(path, os.W_OK | os.X_OK)
    except OSError:
        return False


def _read_xdg_user_dirs() -> dict[str, Path]:
    """Parse ~/.config/user-dirs.dirs on Linux desktops when available."""
    result: dict[str, Path] = {}
    if IS_WINDOWS:
        return result
    cfg = HOME_DIR / ".config" / "user-dirs.dirs"
    if not cfg.is_file():
        return result
    try:
        for line in cfg.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if not val:
                continue
            val = val.replace("$HOME", str(HOME_DIR))
            p = Path(os.path.expandvars(val)).expanduser()
            if p.is_absolute():
                result[key] = p
    except OSError:
        pass
    return result


def resolve_allowed_roots() -> list[Path]:
    """Allowed root directories for output paths (cross-platform separator handling)."""
    roots: list[Path] = [HOME_DIR]
    raw = os.environ.get("MINERU_ALLOWED_ROOTS", "").strip()
    if raw:
        # On Windows avoid splitting on ':' (drive letters like D:\); use ';' or ','
        sep_pattern = r"[,;]" if IS_WINDOWS else r"[,:]"
        for item in re.split(sep_pattern, raw):
            item = item.strip()
            if not item:
                continue
            try:
                p = Path(item).expanduser().resolve()
            except OSError:
                continue
            if p not in roots:
                roots.append(p)
    return roots


ALLOWED_ROOTS = resolve_allowed_roots()


def discover_common_dirs() -> list[Path]:
    """Auto-detect common writable document directories on Linux, macOS, and Windows."""
    xdg = _read_xdg_user_dirs()
    candidates: list[Path] = []

    env_dir = os.environ.get("MINERU_DEFAULT_OUTPUT_DIR", "").strip()
    if env_dir:
        candidates.append(Path(env_dir).expanduser())

    docs_dir = xdg.get("XDG_DOCUMENTS_DIR") or (HOME_DIR / "Documents")
    downloads_dir = xdg.get("XDG_DOWNLOAD_DIR") or (HOME_DIR / "Downloads")
    desktop_dir = xdg.get("XDG_DESKTOP_DIR") or (HOME_DIR / "Desktop")

    candidates.extend(
        [
            HOME_DIR / "Papers",
            docs_dir / "Papers",
            docs_dir,
            downloads_dir,
            desktop_dir,
        ]
    )
    if IS_WINDOWS:
        onedrive = os.environ.get("OneDrive", "").strip()
        if onedrive:
            candidates.append(Path(onedrive) / "Documents")

    found: list[Path] = []
    seen: set[str] = set()
    for p in candidates:
        norm = Path(os.path.normpath(str(p)))
        key = os.path.normcase(str(norm))
        if key in seen:
            continue
        if _is_dir_writable(norm):
            seen.add(key)
            found.append(norm)
    return found


def detect_initial_default_output_dir() -> Path:
    """Choose a sensible default output directory for this machine."""
    env_dir = os.environ.get("MINERU_DEFAULT_OUTPUT_DIR", "").strip()
    if env_dir:
        return Path(os.path.normpath(str(Path(env_dir).expanduser())))
    common = discover_common_dirs()
    if common:
        return common[0]
    return HOME_DIR / "mineru-output"


def resolve_mineru_bin() -> Path | None:
    """Locate local mineru-kit executable across Linux, macOS, and Windows.

    Avoids .cmd/.bat shims on Windows because CreateProcess / create_subprocess_exec
    cannot execute batch files directly without a shell; falls back to `python -m mineru.kit.main`.
    """
    exe_dir = Path(sys.executable).resolve().parent
    bin_names = ("mineru-kit.exe", "mineru-kit") if IS_WINDOWS else ("mineru-kit",)

    candidates: list[str] = []
    env_bin = os.environ.get("MINERU_KIT_BIN", "").strip()
    if env_bin:
        candidates.append(env_bin)

    for name in bin_names:
        candidates.append(str(exe_dir / name))

    which_hit = shutil.which("mineru-kit")
    if which_hit and not (IS_WINDOWS and which_hit.lower().endswith((".cmd", ".bat"))):
        candidates.append(which_hit)

    for rel in (
        ("mineru-venv", "Scripts" if IS_WINDOWS else "bin"),
        (".local", "bin"),
        ("bin",),
    ):
        base = HOME_DIR.joinpath(*rel)
        for name in bin_names:
            candidates.append(str(base / name))

    for raw in candidates:
        if raw:
            p = Path(raw).expanduser()
            if p.is_file() and (IS_WINDOWS or os.access(p, os.X_OK)):
                return p
    return None


def resolve_mineru_cmd_prefix() -> list[str]:
    """Return argv prefix to invoke MinerU CLI reliably on Linux, macOS, and Windows."""
    if MINERU_BIN is not None and MINERU_BIN.is_file():
        return [str(MINERU_BIN)]
    return [sys.executable, "-m", "mineru.kit.main"]


def is_mineru_available() -> bool:
    if MINERU_BIN is not None and MINERU_BIN.is_file():
        return True
    try:
        import importlib.util
        return importlib.util.find_spec("mineru.kit.main") is not None
    except Exception:
        return False


def resolve_worker_python() -> str | None:
    """Locate a Python interpreter capable of running worker.py with mineru.parser."""
    if not WORKER_SCRIPT_PATH.is_file():
        return None
    py_names = ("python.exe", "python") if IS_WINDOWS else ("python", "python3")

    env_bin = os.environ.get("MINERU_KIT_BIN", "").strip()
    if env_bin:
        parent = Path(env_bin).expanduser().parent
        for name in py_names:
            cand = parent / name
            if cand.is_file() and (IS_WINDOWS or os.access(cand, os.X_OK)):
                return str(cand)
        return None

    try:
        import importlib.util
        if importlib.util.find_spec("mineru.parser") is not None:
            return sys.executable
    except Exception:
        pass

    if MINERU_BIN is not None and MINERU_BIN.is_file():
        parent = MINERU_BIN.parent
        for name in py_names:
            cand = parent / name
            if cand.is_file() and (IS_WINDOWS or os.access(cand, os.X_OK)):
                return str(cand)
    return None


def _build_mineru_env() -> dict[str, str]:
    env = os.environ.copy()
    env.update(
        {
            "NO_COLOR": "1",
            "RICH_NO_COLOR": "1",
            "TERM": "dumb",
            "PYTHONUNBUFFERED": "1",
            "PYTHONUTF8": "1",
            "PYTHONIOENCODING": "utf-8",
        }
    )
    return env


def _subproc_group_kwargs() -> dict[str, Any]:
    return {} if IS_WINDOWS else {"start_new_session": True}


def _terminate_proc_tree(proc: asyncio.subprocess.Process, *, force: bool = False) -> None:
    """Terminate or kill a subprocess and its entire process group (POSIX)."""
    if proc.returncode is not None:
        return
    if not IS_WINDOWS:
        sig = signal.SIGKILL if force else signal.SIGTERM
        try:
            os.killpg(proc.pid, sig)
            return
        except (ProcessLookupError, PermissionError, OSError):
            pass
    try:
        if force:
            proc.kill()
        else:
            proc.terminate()
    except ProcessLookupError:
        pass


def _load_password_env(env_key: str, file_env_key: str) -> str:
    """Load an optional secret from an environment variable or file path."""
    pw = os.environ.get(env_key, "").strip()
    if pw:
        return pw
    pw_file = os.environ.get(file_env_key, "").strip()
    if pw_file:
        try:
            p = Path(pw_file).expanduser()
            if p.is_file():
                return p.read_text(encoding="utf-8").strip()
        except OSError:
            pass
    return ""


AUTH_PASSWORD = _load_password_env("MINERU_WEB_PASSWORD", "MINERU_WEB_PASSWORD_FILE")
AUTH_ENABLED = bool(AUTH_PASSWORD)
AUTH_PASSWORD_HASH = hashlib.sha256(AUTH_PASSWORD.encode("utf-8")).hexdigest() if AUTH_ENABLED else ""

ADMIN_PASSWORD = _load_password_env("MINERU_ADMIN_PASSWORD", "MINERU_ADMIN_PASSWORD_FILE")
ADMIN_LOCK_ENABLED = bool(ADMIN_PASSWORD)
ADMIN_PASSWORD_HASH = hashlib.sha256(ADMIN_PASSWORD.encode("utf-8")).hexdigest() if ADMIN_LOCK_ENABLED else ""

_auth_secret_cache: bytes | None = None
_login_failures: dict[str, list[float]] = {}


def get_auth_secret() -> bytes:
    """Return a persistent 32-byte HMAC secret stored in DATA_DIR/.secret_key."""
    global _auth_secret_cache
    if _auth_secret_cache is not None:
        return _auth_secret_cache
    ensure_app_dirs()
    try:
        if SECRET_KEY_PATH.is_file():
            raw = SECRET_KEY_PATH.read_text(encoding="utf-8").strip()
            if len(raw) >= 32:
                _auth_secret_cache = raw.encode("utf-8")
                return _auth_secret_cache
    except OSError:
        pass
    new_key = secrets.token_hex(32)
    try:
        SECRET_KEY_PATH.write_text(new_key, encoding="utf-8")
        if not IS_WINDOWS:
            os.chmod(SECRET_KEY_PATH, 0o600)
    except OSError:
        pass
    _auth_secret_cache = new_key.encode("utf-8")
    return _auth_secret_cache


def create_session_token() -> str:
    exp = int(time.time()) + AUTH_SESSION_TTL
    msg = f"{exp}:{AUTH_PASSWORD_HASH}".encode("utf-8")
    sig = hmac.new(get_auth_secret(), msg, hashlib.sha256).hexdigest()
    return f"{exp}.{sig}"


def verify_session_token(token: str | None) -> bool:
    if not AUTH_ENABLED:
        return True
    if not token or "." not in token:
        return False
    exp_str, sig = token.split(".", 1)
    try:
        exp = int(exp_str)
    except ValueError:
        return False
    if exp < int(time.time()):
        return False
    msg = f"{exp}:{AUTH_PASSWORD_HASH}".encode("utf-8")
    expected = hmac.new(get_auth_secret(), msg, hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, expected)


def create_admin_token() -> str:
    exp = int(time.time()) + AUTH_SESSION_TTL
    msg = f"admin:{exp}:{ADMIN_PASSWORD_HASH}".encode("utf-8")
    sig = hmac.new(get_auth_secret(), msg, hashlib.sha256).hexdigest()
    return f"{exp}.{sig}"


def verify_admin_token(token: str | None) -> bool:
    if not ADMIN_LOCK_ENABLED:
        return True
    if not token or "." not in token:
        return False
    exp_str, sig = token.split(".", 1)
    try:
        exp = int(exp_str)
    except ValueError:
        return False
    if exp < int(time.time()):
        return False
    msg = f"admin:{exp}:{ADMIN_PASSWORD_HASH}".encode("utf-8")
    expected = hmac.new(get_auth_secret(), msg, hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, expected)


def is_admin_request(request: Request) -> bool:
    """Return True when directory admin lock is disabled or request has valid admin cookie."""
    if not ADMIN_LOCK_ENABLED:
        return True
    return verify_admin_token(request.cookies.get(ADMIN_COOKIE_NAME))


def require_admin(request: Request) -> None:
    if not is_admin_request(request):
        raise HTTPException(status_code=403, detail="输出目录已锁定，请先点击「管理员解锁」")


def redact_server_paths(
    text: str,
    *,
    extra_dirs: tuple[str, ...] = (),
    file_renames: dict[str, str] | None = None,
) -> str:
    """Mask local filesystem paths in logs/errors when directory admin lock is active."""
    if not text:
        return text
    pairs: list[tuple[str, str]] = []
    if file_renames:
        for full_p, short_name in file_renames.items():
            if full_p and short_name:
                pairs.append((full_p, short_name))
    if MINERU_BIN is not None:
        pairs.append((str(MINERU_BIN), "mineru-kit"))
    if WORKER_PYTHON:
        wp = Path(WORKER_PYTHON)
        pairs.append((str(wp), "python"))
        pairs.append((str(wp.parent), "<venv>"))
    exe_p = Path(sys.executable)
    for p, tag in (
        (UPLOADS_DIR, "<uploads>"),
        (ARTIFACTS_DIR, "<artifacts>"),
        (LOGS_DIR, "<logs>"),
        (DATA_DIR, "<data>"),
        (APP_DIR, "<app>"),
        (exe_p, "python"),
        (exe_p.resolve(), "python"),
        (exe_p.parent, "<venv>"),
        (exe_p.resolve().parent, "<venv>"),
    ):
        s = str(p)
        if s:
            pairs.append((s, tag))
    for raw_d in extra_dirs:
        if raw_d:
            pairs.append((raw_d, "<output_dir>"))
    for root in ALLOWED_ROOTS:
        pairs.append((str(root), "<server>"))
    pairs.append((str(HOME_DIR), "<server>"))

    # Add slash-normalized variants on Windows & deduplicate longest-first
    expanded: dict[str, str] = {}
    for src, dst in pairs:
        if not src or len(src) <= 1:
            continue
        expanded.setdefault(src, dst)
        if IS_WINDOWS:
            alt = src.replace("\\", "/")
            if alt != src:
                expanded.setdefault(alt, dst)

    out = text
    for src, dst in sorted(expanded.items(), key=lambda kv: len(kv[0]), reverse=True):
        if src in out:
            out = out.replace(src, dst)
    return out


def get_client_ip(request: Request) -> str:
    peer = request.client.host if request.client else "unknown"
    # Only trust proxy forwarding headers when connection arrives from a local reverse proxy
    if peer in {"127.0.0.1", "::1"}:
        for header in ("cf-connecting-ip", "x-forwarded-for", "x-real-ip"):
            val = (request.headers.get(header) or "").strip()
            if val:
                return val.split(",")[0].strip()
    return peer


def _prune_login_failures(now: float) -> None:
    if len(_login_failures) <= 256:
        return
    expired = [
        ip for ip, ts_list in _login_failures.items()
        if not any(now - t < AUTH_RATE_WINDOW_SEC for t in ts_list)
    ]
    for ip in expired:
        _login_failures.pop(ip, None)
    if len(_login_failures) > 1024:
        for ip in list(_login_failures.keys())[: len(_login_failures) - 512]:
            _login_failures.pop(ip, None)


def is_request_https(request: Request) -> bool:
    proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    return proto == "https" or request.url.scheme == "https"


MINERU_BIN = resolve_mineru_bin()
WORKER_PYTHON = resolve_worker_python()
INITIAL_DEFAULT_OUTPUT_DIR = detect_initial_default_output_dir()
INITIAL_DEFAULT_TIER = DEFAULT_TIER_ENV if DEFAULT_TIER_ENV in ALLOWED_TIERS else "basic"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def ensure_app_dirs() -> None:
    UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
    ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    STATIC_DIR.mkdir(parents=True, exist_ok=True)


def display_short_path(path: Path | str) -> str:
    p = Path(path)
    try:
        rel = p.relative_to(HOME_DIR)
        return "~" if str(rel) == "." else f"~{os.sep}{rel}"
    except ValueError:
        return str(p)


# ---------------------------------------------------------------------------
# Database Layer (SQLite WAL + Seamless Column Migrations)
# ---------------------------------------------------------------------------


def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(str(DB_PATH), timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA busy_timeout=5000;")
    return conn


def init_db() -> None:
    ensure_app_dirs()
    with get_db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                filename TEXT NOT NULL,
                stem TEXT NOT NULL,
                file_size INTEGER NOT NULL DEFAULT 0,
                source_path TEXT NOT NULL,
                output_dir TEXT NOT NULL,
                output_path TEXT NOT NULL,
                overwrite INTEGER NOT NULL DEFAULT 0,
                tier TEXT NOT NULL DEFAULT 'basic',
                ocr_mode TEXT NOT NULL DEFAULT 'auto',
                status TEXT NOT NULL DEFAULT 'queued',
                progress_line TEXT NOT NULL DEFAULT '',
                error_message TEXT NOT NULL DEFAULT '',
                log_tail TEXT NOT NULL DEFAULT '',
                log_path TEXT NOT NULL DEFAULT '',
                output_size INTEGER NOT NULL DEFAULT 0,
                retry_count INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                started_at TEXT,
                finished_at TEXT,
                duration_seconds REAL,
                artifact_dir TEXT NOT NULL DEFAULT '',
                save_pdf INTEGER NOT NULL DEFAULT 0,
                output_pdf_path TEXT NOT NULL DEFAULT '',
                omit_images INTEGER NOT NULL DEFAULT 0
            );

            CREATE INDEX IF NOT EXISTS idx_jobs_status_id ON jobs(status, id);
            CREATE INDEX IF NOT EXISTS idx_jobs_created ON jobs(created_at DESC);
            """
        )

        # Safe incremental migration for pre-existing jobs.db
        existing_cols = {
            row["name"] for row in conn.execute("PRAGMA table_info(jobs)").fetchall()
        }
        migrations = [
            ("artifact_dir", "TEXT NOT NULL DEFAULT ''"),
            ("save_pdf", "INTEGER NOT NULL DEFAULT 0"),
            ("output_pdf_path", "TEXT NOT NULL DEFAULT ''"),
            ("omit_images", "INTEGER NOT NULL DEFAULT 0"),
        ]
        for col_name, col_def in migrations:
            if col_name not in existing_cols:
                conn.execute(f"ALTER TABLE jobs ADD COLUMN {col_name} {col_def}")

        defaults = {
            "default_output_dir": str(INITIAL_DEFAULT_OUTPUT_DIR),
            "default_tier": INITIAL_DEFAULT_TIER,
            "default_overwrite": "0",
            "default_ocr_mode": "auto",
            "default_save_pdf": "0",
            "default_omit_images": "0",
            "auto_clean_upload_cache": "0",
            "auto_start_conversion": "1",
        }
        for k, v in defaults.items():
            conn.execute(
                "INSERT OR IGNORE INTO settings(key, value) VALUES (?, ?)",
                (k, v),
            )

        # Recover any job interrupted mid-run by a restart or crash.
        conn.execute(
            """
            UPDATE jobs
            SET status = 'queued',
                started_at = NULL,
                finished_at = NULL,
                duration_seconds = NULL,
                progress_line = '服务重启后自动恢复排队'
            WHERE status = 'running'
            """
        )
        conn.commit()

    # Clean up any leftover temporary zip files or isolated HTML temp dirs from hard crashes.
    try:
        for stale_zip in ARTIFACTS_DIR.glob("job_*.zip"):
            stale_zip.unlink(missing_ok=True)
        for stale_iso in ARTIFACTS_DIR.glob("html_iso_*"):
            if stale_iso.is_dir():
                shutil.rmtree(stale_iso, ignore_errors=True)
    except OSError:
        pass


def get_settings() -> dict[str, Any]:
    with get_db() as conn:
        rows = conn.execute("SELECT key, value FROM settings").fetchall()
    raw = {row["key"]: row["value"] for row in rows}
    tier = raw.get("default_tier", INITIAL_DEFAULT_TIER)
    if tier not in ALLOWED_TIERS:
        tier = INITIAL_DEFAULT_TIER
    ocr_mode = raw.get("default_ocr_mode", "auto")
    if ocr_mode not in ALLOWED_OCR_MODES:
        ocr_mode = "auto"
    saved_dir = raw.get("default_output_dir", "").strip()
    if not saved_dir:
        saved_dir = str(INITIAL_DEFAULT_OUTPUT_DIR)
    return {
        "default_output_dir": saved_dir,
        "default_tier": tier,
        "default_overwrite": raw.get("default_overwrite", "0") == "1",
        "default_ocr_mode": ocr_mode,
        "default_save_pdf": raw.get("default_save_pdf", "0") == "1",
        "default_omit_images": raw.get("default_omit_images", "0") == "1",
        "auto_clean_upload_cache": raw.get("auto_clean_upload_cache", "0") == "1",
        "auto_start_conversion": raw.get("auto_start_conversion", "1") == "1",
    }


def save_settings(
    *,
    default_output_dir: str | None = None,
    default_tier: str | None = None,
    default_overwrite: bool | None = None,
    default_ocr_mode: str | None = None,
    default_save_pdf: bool | None = None,
    default_omit_images: bool | None = None,
    auto_clean_upload_cache: bool | None = None,
    auto_start_conversion: bool | None = None,
    create_dir: bool = False,
) -> dict[str, Any]:
    updates: dict[str, str] = {}
    if default_output_dir is not None:
        validated = validate_output_dir(default_output_dir, create=create_dir)
        updates["default_output_dir"] = str(validated)
    if default_tier is not None:
        if default_tier not in ALLOWED_TIERS:
            raise HTTPException(status_code=400, detail=f"不支持的解析档位：{default_tier}")
        updates["default_tier"] = default_tier
    if default_overwrite is not None:
        updates["default_overwrite"] = "1" if default_overwrite else "0"
    if default_ocr_mode is not None:
        if default_ocr_mode not in ALLOWED_OCR_MODES:
            raise HTTPException(status_code=400, detail=f"不支持的 OCR 模式：{default_ocr_mode}")
        updates["default_ocr_mode"] = default_ocr_mode
    if default_save_pdf is not None:
        updates["default_save_pdf"] = "1" if default_save_pdf else "0"
    if default_omit_images is not None:
        updates["default_omit_images"] = "1" if default_omit_images else "0"
    if auto_clean_upload_cache is not None:
        updates["auto_clean_upload_cache"] = "1" if auto_clean_upload_cache else "0"
    if auto_start_conversion is not None:
        updates["auto_start_conversion"] = "1" if auto_start_conversion else "0"

    if updates:
        with get_db() as conn:
            for k, v in updates.items():
                conn.execute(
                    "INSERT INTO settings(key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (k, v),
                )
            conn.commit()
    return get_settings()


# ---------------------------------------------------------------------------
# Path, Markdown Bundle & Cache Helpers
# ---------------------------------------------------------------------------


def _truncate_utf8(text: str, max_bytes: int) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", errors="ignore").rstrip(" ._-")


def effective_tier_for_ext(tier: str, ext: str) -> str:
    """Office/HTML/CSV/EPUB/OFD only support MinerU 'flash' tier; PDF & images support all tiers."""
    ext_low = ext.lower() if ext.startswith(".") else f".{ext.lower()}"
    if ext_low in FLASH_ONLY_EXTENSIONS:
        return "flash"
    return tier if tier in ALLOWED_TIERS else INITIAL_DEFAULT_TIER


def source_kind_for_ext(ext: str) -> str:
    ext_low = ext.lower() if ext.startswith(".") else f".{ext.lower()}"
    if ext_low in PDF_EXTENSIONS:
        return "pdf"
    if ext_low in IMAGE_EXTENSIONS:
        return "image"
    if ext_low in OFFICE_EXTENSIONS:
        return "office"
    return "document"


def sanitize_upload_filename(raw_name: str | None) -> tuple[str, str, str]:
    """Return (clean_filename, stem, ext_lower) for any supported MinerU input format."""
    if not raw_name:
        raise ValueError("文件名为空")
    name = raw_name.replace("\\", "/").split("/")[-1]
    name = re.sub(r"[\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]", "", name).strip()
    if not name or name in {".", ".."}:
        raise ValueError("非法文件名")
    p = Path(name)
    ext = p.suffix.lower()
    if name.startswith("~$") and ext in OFFICE_EXTENSIONS:
        raise ValueError(f"已忽略 Office 临时锁文件：{name}")
    if ext not in SUPPORTED_EXTENSIONS:
        raise ValueError(f"不支持的文件格式（收到：{name}）")
    stem = p.stem.strip().rstrip(".")
    if not stem or stem in {".", ".."}:
        raise ValueError(f"非法文件名：{name}")
    stem = re.sub(r'[<>:"/\\|?*]', "_", stem) if IS_WINDOWS else stem.replace("/", "_").replace("\\", "_")
    # Keep stem safely under 180 UTF-8 bytes so prefix + filename never hits 255-byte filesystem limits
    stem = _truncate_utf8(stem, 180)
    if not stem:
        stem = "document"
    if IS_WINDOWS and stem.upper() in WIN_RESERVED_NAMES:
        stem = f"_{stem}"
    clean_name = f"{stem}{ext}"
    return clean_name, stem, ext


def sanitize_pdf_filename(raw_name: str | None) -> tuple[str, str]:
    clean_name, stem, _ext = sanitize_upload_filename(raw_name)
    return clean_name, stem


def _is_within_allowed_roots(path: Path) -> bool:
    for root in ALLOWED_ROOTS:
        try:
            if path.is_relative_to(root):
                return True
        except ValueError:
            continue
    return False


def validate_output_dir(raw_dir: str | None, *, create: bool = True) -> Path:
    """Validate that output_dir stays inside allowed roots (default: user's home dir)."""
    text = (raw_dir or "").strip()
    if not text:
        target = detect_initial_default_output_dir()
    else:
        expanded = Path(text).expanduser()
        if not expanded.is_absolute():
            expanded = HOME_DIR / expanded
        target = Path(os.path.normpath(str(expanded)))

    try:
        check = target
        while not check.exists() and check != check.parent:
            check = check.parent
        resolved_parent = check.resolve()
        if not _is_within_allowed_roots(resolved_parent):
            roots_text = ", ".join(str(r) for r in ALLOWED_ROOTS)
            raise HTTPException(
                status_code=400,
                detail=f"输出目录必须位于允许的根目录内（{roots_text}）",
            )
    except HTTPException:
        raise
    except OSError as exc:
        raise HTTPException(status_code=400, detail=f"输出目录路径无效：{exc}")

    if not _is_within_allowed_roots(target):
        roots_text = ", ".join(str(r) for r in ALLOWED_ROOTS)
        raise HTTPException(
            status_code=400,
            detail=f"输出目录必须位于允许的根目录内（{roots_text}）",
        )
    if target.exists() and not target.is_dir():
        raise HTTPException(status_code=400, detail=f"输出路径已存在且不是文件夹：{target}")
    if create:
        try:
            target.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise HTTPException(status_code=400, detail=f"无法创建输出目录 {target}：{exc}")
        if not _is_dir_writable(target):
            raise HTTPException(status_code=400, detail=f"输出目录不可写：{target}")
    return target


def strip_ansi(text: str) -> str:
    return ANSI_ESCAPE_RE.sub("", text)


def strip_markdown_images(markdown_text: str) -> str:
    """Remove Markdown image embeds while preserving figure captions and surrounding text."""
    text = MD_STRIP_IMAGE_LINE_RE.sub("", markdown_text)
    text = MD_STRIP_IMAGE_INLINE_RE.sub("", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip("\n") + ("\n" if text.strip() else "")


def inline_markdown_images(markdown_text: str, artifact_dir: Path) -> str:
    """Inline relative images/xxx references as base64 data URIs for standalone .md files."""

    def repl(match: re.Match[str]) -> str:
        alt = match.group(1)
        rel = match.group(2)
        img_path = (artifact_dir / rel).resolve()
        try:
            if not _is_subpath(img_path, artifact_dir) or not img_path.is_file():
                return match.group(0)
            mime, _ = mimetypes.guess_type(img_path.name)
            mime = mime or "image/jpeg"
            b64 = base64.b64encode(img_path.read_bytes()).decode("ascii")
            return f"![{alt}](data:{mime};base64,{b64})"
        except OSError:
            return match.group(0)

    return MD_REL_IMAGE_RE.sub(repl, markdown_text)


def extract_zip_bundle(zip_path: Path, artifact_dir: Path) -> Path:
    """Safely extract MinerU zip output into artifact_dir and return markdown.md path."""
    if artifact_dir.exists():
        shutil.rmtree(artifact_dir, ignore_errors=True)
    artifact_dir.mkdir(parents=True, exist_ok=True)
    resolved_root = artifact_dir.resolve()

    with zipfile.ZipFile(zip_path, "r") as zf:
        total_written = 0
        file_count = 0
        for info in zf.infolist():
            if info.is_dir():
                continue
            file_count += 1
            if file_count > MAX_ZIP_EXTRACT_FILES:
                raise RuntimeError("MinerU 输出包内文件数量异常，已中止解压")
            rel = Path(info.filename)
            if rel.is_absolute() or ".." in rel.parts:
                continue
            dest = (resolved_root / rel).resolve()
            if not _is_subpath(dest, resolved_root):
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src_fp, dest.open("wb") as dst_fp:
                while True:
                    chunk = src_fp.read(256 * 1024)
                    if not chunk:
                        break
                    total_written += len(chunk)
                    if total_written > MAX_ZIP_EXTRACT_BYTES:
                        raise RuntimeError("MinerU 输出包解压体积超过安全上限，已中止")
                    dst_fp.write(chunk)

    md_file = artifact_dir / "markdown.md"
    if not md_file.is_file():
        raise RuntimeError("MinerU 输出包中未找到 markdown.md")
    return md_file


def resolve_job_pdf_path(job: dict[str, Any]) -> Path | None:
    """Return local readable PDF path for preview/retry (uploads cache first, output PDF fallback)."""
    src = (job.get("source_path") or "").strip()
    if src:
        p = Path(src)
        if p.is_file():
            return p
    out_pdf = (job.get("output_pdf_path") or "").strip()
    if out_pdf:
        p = Path(out_pdf)
        try:
            if p.is_file():
                return p
        except OSError:
            pass
    return None


def format_job_row(
    row: sqlite3.Row,
    *,
    include_log_tail: bool = True,
    redact_paths: bool = False,
) -> dict[str, Any]:
    d = dict(row)
    d["overwrite"] = bool(d["overwrite"])
    d["save_pdf"] = bool(d.get("save_pdf", 0))
    d["omit_images"] = bool(d.get("omit_images", 0))
    file_ext = Path(d.get("filename") or "").suffix.lower() or ".pdf"
    d["file_ext"] = file_ext
    d["source_kind"] = source_kind_for_ext(file_ext)
    source_path = d.get("source_path") or ""
    has_cached_pdf = bool(source_path and Path(source_path).is_file())
    has_output_pdf_record = bool(d.get("output_pdf_path"))
    d["has_cached_pdf"] = has_cached_pdf
    d["can_retry"] = has_cached_pdf or has_output_pdf_record
    artifact_dir = d.get("artifact_dir") or ""
    d["has_compare_blocks"] = bool(
        artifact_dir and (Path(artifact_dir) / "structured_content.json").is_file()
    )
    d["has_log"] = bool(d.get("log_tail") or (d.get("log_path") and Path(d["log_path"]).is_file()))
    if not include_log_tail and d.get("status") != "failed":
        d["log_tail"] = ""

    if redact_paths:
        orig_out = d.get("output_path") or ""
        orig_out_pdf = d.get("output_pdf_path") or ""
        orig_out_dir = d.get("output_dir") or ""
        out_name = Path(orig_out).name if orig_out else ""
        out_pdf_name = Path(orig_out_pdf).name if orig_out_pdf else ""
        file_renames = {k: v for k, v in ((orig_out, out_name), (orig_out_pdf, out_pdf_name)) if k and v}
        extra_dirs = (orig_out_dir,) if orig_out_dir else ()

        d["source_path"] = ""
        d["output_dir"] = ""
        d["artifact_dir"] = ""
        d["log_path"] = ""
        d["output_path"] = out_name
        d["output_pdf_path"] = out_pdf_name
        d["error_message"] = redact_server_paths(
            d.get("error_message") or "", extra_dirs=extra_dirs, file_renames=file_renames
        )
        d["progress_line"] = redact_server_paths(
            d.get("progress_line") or "", extra_dirs=extra_dirs, file_renames=file_renames
        )
        if d.get("log_tail"):
            d["log_tail"] = redact_server_paths(
                d["log_tail"], extra_dirs=extra_dirs, file_renames=file_renames
            )
    return d


def compute_cache_stats() -> dict[str, Any]:
    """Compute local upload cache & compare-artifact cache sizes (fast local disk scan)."""
    upload_bytes = 0
    upload_files = 0
    completed_upload_bytes = 0
    completed_upload_files = 0
    artifact_bytes = 0
    artifact_dirs = 0

    completed_sources: set[str] = set()
    try:
        with get_db() as conn:
            rows = conn.execute(
                "SELECT source_path FROM jobs WHERE status IN ('completed', 'skipped')"
            ).fetchall()
        completed_sources = {r["source_path"] for r in rows if r["source_path"]}
    except Exception:
        pass

    try:
        for p in UPLOADS_DIR.iterdir():
            if not p.is_file():
                continue
            sz = p.stat().st_size
            upload_bytes += sz
            upload_files += 1
            if str(p) in completed_sources:
                completed_upload_bytes += sz
                completed_upload_files += 1
    except OSError:
        pass

    try:
        for sub in ARTIFACTS_DIR.iterdir():
            if not sub.is_dir() or sub.name.startswith("html_iso_"):
                continue
            artifact_dirs += 1
            for f in sub.rglob("*"):
                if f.is_file():
                    try:
                        artifact_bytes += f.stat().st_size
                    except OSError:
                        pass
    except OSError:
        pass

    return {
        "upload_cache_bytes": upload_bytes,
        "upload_cache_files": upload_files,
        "completed_upload_bytes": completed_upload_bytes,
        "completed_upload_files": completed_upload_files,
        "artifact_cache_bytes": artifact_bytes,
        "artifact_cache_dirs": artifact_dirs,
        "total_cache_bytes": upload_bytes + artifact_bytes,
    }


def list_suggested_dirs(default_dir_str: str) -> list[str]:
    """Build portable quick-switch directory list for the current machine."""
    dirs: list[str] = []
    seen: set[str] = set()

    def add_if_valid(p: Path, *, allow_nonexistent: bool = False) -> None:
        norm = Path(os.path.normpath(str(p)))
        key = str(norm)
        if key in seen or not _is_within_allowed_roots(norm):
            return
        try:
            if not allow_nonexistent and not norm.is_dir():
                return
        except OSError:
            return
        seen.add(key)
        dirs.append(key)

    default_path = Path(default_dir_str).expanduser()
    add_if_valid(default_path, allow_nonexistent=True)

    try:
        if default_path.is_dir():
            for child in sorted(default_path.iterdir(), key=lambda p: p.name.lower()):
                if child.name.startswith(".") or child.name == "gradio":
                    continue
                if child.is_dir():
                    add_if_valid(child)
    except OSError:
        pass

    try:
        with get_db() as conn:
            rows = conn.execute(
                "SELECT output_dir FROM jobs GROUP BY output_dir ORDER BY MAX(id) DESC LIMIT 8"
            ).fetchall()
        for r in rows:
            if r["output_dir"]:
                add_if_valid(Path(r["output_dir"]))
    except OSError:
        pass

    for common in discover_common_dirs():
        add_if_valid(common)

    return dirs[:16]


def extract_error_summary(lines: list[str], returncode: int) -> str:
    """Extract the most informative error line from MinerU CLI output."""
    non_empty = [ln.strip() for ln in lines if ln.strip()]
    for ln in reversed(non_empty):
        if ln.startswith("Error:"):
            return ln
    for ln in reversed(non_empty):
        low = ln.lower()
        if any(tok in low for tok in ("error:", "exception:", "failed to", "traceback", "runtimeerror", "valueerror")):
            return ln
    if non_empty:
        return non_empty[-1][:400]
    return f"MinerU 进程异常退出（退出码 {returncode}）"


def normalize_structured_pages(job_id: int, artifact_dir: Path) -> tuple[list[dict[str, Any]], dict[int, tuple[float, float]]]:
    """Load structured_content.json and return (normalized_pages, page_sizes_pt)."""
    sc_path = artifact_dir / "structured_content.json"
    if not sc_path.is_file():
        return [], {}
    try:
        raw = json.loads(sc_path.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return [], {}

    page_sizes: dict[int, tuple[float, float]] = {}
    layout_pages = ((raw.get("extensions") or {}).get("docvortex_layout") or {}).get("pages") or []
    for lp in layout_pages:
        try:
            idx = int(lp["page_idx"])
            w = float(lp["width_pt"])
            h = float(lp["height_pt"])
            if w > 0 and h > 0:
                page_sizes[idx] = (w, h)
        except Exception:
            continue

    pages_out: list[dict[str, Any]] = []
    for p_i, page in enumerate(raw.get("pages") or []):
        page_idx = int(page.get("page_idx", p_i))
        blocks_out: list[dict[str, Any]] = []
        for b_i, blk in enumerate(page.get("blocks") or []):
            bbox = blk.get("bbox")
            if isinstance(bbox, list) and len(bbox) == 4:
                try:
                    bbox = [float(v) for v in bbox]
                except (TypeError, ValueError):
                    bbox = None
            else:
                bbox = None

            img_rel = (blk.get("image_source") or "").strip().lstrip("/")
            image_url = ""
            if img_rel and (artifact_dir / img_rel).is_file():
                image_url = f"/api/jobs/{job_id}/assets/{urllib.parse.quote(img_rel, safe='/')}"

            captions: list[dict[str, Any]] = []
            for cap in blk.get("captions") or []:
                if isinstance(cap, dict):
                    cb = cap.get("bbox")
                    captions.append(
                        {
                            "content": str(cap.get("content") or ""),
                            "bbox": [float(v) for v in cb] if isinstance(cb, list) and len(cb) == 4 else None,
                        }
                    )
                elif isinstance(cap, str):
                    captions.append({"content": cap, "bbox": None})

            footnotes: list[dict[str, Any]] = []
            for fn in blk.get("footnotes") or []:
                if isinstance(fn, dict):
                    fb = fn.get("bbox")
                    footnotes.append(
                        {
                            "content": str(fn.get("content") or ""),
                            "bbox": [float(v) for v in fb] if isinstance(fb, list) and len(fb) == 4 else None,
                        }
                    )
                elif isinstance(fn, str):
                    footnotes.append({"content": fn, "bbox": None})

            content = blk.get("content")
            if isinstance(content, list):
                content = "\n".join(str(x) for x in content)
            elif content is None:
                content = ""
            else:
                content = str(content)

            blocks_out.append(
                {
                    "id": f"p{page_idx}_b{b_i}",
                    "page_idx": page_idx,
                    "block_idx": b_i,
                    "type": str(blk.get("type") or "text"),
                    "level": int(blk["level"]) if isinstance(blk.get("level"), int) else None,
                    "bbox": bbox,
                    "content": content,
                    "captions": captions,
                    "footnotes": footnotes,
                    "image_url": image_url,
                }
            )
        pages_out.append({"page_idx": page_idx, "blocks": blocks_out})
    return pages_out, page_sizes


def read_pdf_page_sizes(pdf_path: Path) -> list[dict[str, Any]]:
    """Inspect PDF page count and per-page dimensions via pypdfium2."""
    import pypdfium2 as pdfium

    doc = pdfium.PdfDocument(str(pdf_path))
    sizes: list[dict[str, Any]] = []
    try:
        for i in range(len(doc)):
            page = doc[i]
            try:
                w, h = page.get_size()
                sizes.append({"page_idx": i, "width_pt": round(float(w), 2), "height_pt": round(float(h), 2)})
            finally:
                page.close()
    finally:
        doc.close()
    return sizes


def render_pdf_page_webp(pdf_path: Path, page_idx: int, cache_file: Path | None = None) -> bytes:
    """Render a single PDF page to crisp WebP using pypdfium2 (matching MinerU's exact layout engine)."""
    if cache_file is not None and cache_file.is_file():
        try:
            return cache_file.read_bytes()
        except OSError:
            pass

    import pypdfium2 as pdfium

    doc = pdfium.PdfDocument(str(pdf_path))
    try:
        if page_idx < 0 or page_idx >= len(doc):
            raise IndexError(f"页码超出范围：{page_idx + 1} / {len(doc)}")
        page = doc[page_idx]
        try:
            w, _h = page.get_size()
            scale = min(2.0, 2000.0 / max(1.0, float(w)))
            bmp = page.render(scale=scale)
            try:
                img = bmp.to_pil()
                buf = io.BytesIO()
                img.save(buf, format="WEBP", quality=88)
                data = buf.getvalue()
            finally:
                bmp.close()
        finally:
            page.close()
    finally:
        doc.close()

    if cache_file is not None:
        try:
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = cache_file.with_suffix(".tmp")
            tmp.write_bytes(data)
            tmp.replace(cache_file)
        except OSError:
            pass
    return data


def read_image_page_sizes(img_path: Path) -> list[dict[str, Any]]:
    """Return single-page dimensions for an uploaded image file (normalized to <= 1000pt)."""
    from PIL import Image, ImageOps

    with Image.open(img_path) as im:
        im = ImageOps.exif_transpose(im)
        w, h = float(im.size[0]), float(im.size[1])
    if max(w, h) > 1000.0:
        scale = 1000.0 / max(w, h)
        w *= scale
        h *= scale
    return [{"page_idx": 0, "width_pt": round(w, 2), "height_pt": round(h, 2)}]


def render_image_page_webp(img_path: Path, cache_file: Path | None = None) -> bytes:
    """Convert any MinerU-supported image format (incl. TIFF/BMP/JP2/GIF/16-bit) to crisp WebP."""
    if cache_file is not None and cache_file.is_file():
        try:
            return cache_file.read_bytes()
        except OSError:
            pass

    from PIL import Image, ImageOps

    with Image.open(img_path) as raw_im:
        im = ImageOps.exif_transpose(raw_im)
        if im.mode.startswith("I") or im.mode == "F":
            lo, hi = im.getextrema()
            scale = 255.0 / float(hi - lo) if hi > lo else 1.0
            im = im.point(lambda v, _lo=lo, _s=scale: (v - _lo) * _s, mode="L").convert("RGB")
        elif im.mode not in ("RGB", "RGBA"):
            im = im.convert("RGBA" if "transparency" in im.info else "RGB")
        max_dim = 2000
        if max(im.size) > max_dim:
            im.thumbnail((max_dim, max_dim))
        buf = io.BytesIO()
        im.save(buf, format="WEBP", quality=88)
        data = buf.getvalue()

    if cache_file is not None:
        try:
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = cache_file.with_suffix(".tmp")
            tmp.write_bytes(data)
            tmp.replace(cache_file)
        except OSError:
            pass
    return data


# ---------------------------------------------------------------------------
# Queue Worker, Warm Worker Pool & SSE Event Hub
# ---------------------------------------------------------------------------


class WarmWorkerSlot:
    """Manages one on-demand warm MinerU worker subprocess for a concurrency slot.

    Starts lazily on first job, reuses loaded ONNX/ML models across consecutive jobs,
    rotates after WORKER_MAX_JOBS, and shuts down automatically after WORKER_IDLE_TTL
    seconds of inactivity so the OS reclaims all model RAM.
    """

    def __init__(self, slot_idx: int) -> None:
        self.slot_idx = slot_idx
        self.proc: asyncio.subprocess.Process | None = None
        self.stderr_task: asyncio.Task[None] | None = None
        self.active_log_sink: Callable[[str], None] | None = None
        self.startup_lines: list[str] = []
        self._last_stderr_line: str = ""
        self.jobs_done: int = 0
        self.last_used: float = 0.0

    @property
    def is_alive(self) -> bool:
        return self.proc is not None and self.proc.returncode is None

    async def _drain_stderr(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stderr is not None
        buf = ""
        try:
            while True:
                chunk = await proc.stderr.read(4096)
                if not chunk:
                    break
                text = chunk.decode("utf-8", errors="replace")
                buf += text
                parts = re.split(r"[\r\n]+", buf)
                buf = parts[-1]
                for part in parts[:-1]:
                    clean = strip_ansi(part).strip()
                    if not clean:
                        continue
                    sink = self.active_log_sink
                    if sink is not None:
                        if clean != self._last_stderr_line:
                            self._last_stderr_line = clean
                            try:
                                sink(clean)
                            except Exception:
                                pass
                    else:
                        self.startup_lines.append(clean)
                        if len(self.startup_lines) > 40:
                            del self.startup_lines[:-40]
            if buf:
                clean = strip_ansi(buf).strip()
                if clean:
                    sink = self.active_log_sink
                    if sink is not None:
                        try:
                            sink(clean)
                        except Exception:
                            pass
                    else:
                        self.startup_lines.append(clean)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

    async def ensure_started(
        self,
        log_sink: Callable[[str], None] | None = None,
    ) -> tuple[bool, bool, str]:
        """Ensure warm worker is alive. Returns (ok, permanent_unavailable, error_msg)."""
        if self.is_alive:
            return True, False, ""
        await self.force_kill()

        if not WORKER_PYTHON or not WORKER_SCRIPT_PATH.is_file():
            return False, True, "warm worker python or script unavailable"

        self.startup_lines.clear()
        try:
            proc = await asyncio.create_subprocess_exec(
                WORKER_PYTHON,
                str(WORKER_SCRIPT_PATH),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=_build_mineru_env(),
                cwd=str(APP_DIR),
                **_subproc_group_kwargs(),
            )
        except Exception as exc:
            return False, False, f"spawn failed: {exc}"

        self.proc = proc
        self._last_stderr_line = ""
        self.active_log_sink = log_sink
        self.stderr_task = asyncio.create_task(
            self._drain_stderr(proc),
            name=f"mineru-warm-stderr-{self.slot_idx}",
        )

        try:
            assert proc.stdout is not None
            raw = await asyncio.wait_for(proc.stdout.readline(), timeout=60.0)
            if not raw:
                await asyncio.sleep(0.05)
                tail = " | ".join(self.startup_lines[-5:])
                await self.force_kill()
                return False, False, tail or "warm worker exited during startup"
            msg = json.loads(raw.decode("utf-8", errors="replace").strip())
            mtype = msg.get("type")
            if mtype == "ready":
                self.jobs_done = 0
                self.last_used = time.monotonic()
                return True, False, ""
            if mtype == "unavailable":
                err = str(msg.get("error") or "unavailable")
                await self.force_kill()
                return False, True, err
            await self.force_kill()
            return False, False, f"unexpected worker message: {msg}"
        except asyncio.CancelledError:
            await self.force_kill()
            raise
        except Exception as exc:
            await self.force_kill()
            return False, False, f"warm worker handshake failed: {exc}"
        finally:
            self.active_log_sink = None

    async def run_job(
        self,
        *,
        job_id: int,
        source_path: Path,
        tmp_zip_path: Path,
        tier: str,
        ocr_mode: str,
        omit_images: bool,
        log_sink: Callable[[str], None],
        timeout_seconds: int,
    ) -> tuple[int, str, bool, bool]:
        """Run one parse job on this warm worker. Returns (returncode, error_msg, timed_out, retry_fresh)."""
        proc = self.proc
        if proc is None or proc.returncode is not None or proc.stdin is None or proc.stdout is None:
            return -1, "热工作进程未就绪", False, True

        req_line = (
            json.dumps(
                {
                    "cmd": "parse",
                    "job_id": job_id,
                    "source_path": str(source_path),
                    "output_zip": str(tmp_zip_path),
                    "tier": tier,
                    "ocr_mode": ocr_mode,
                    "disable_image_analysis": omit_images,
                },
                ensure_ascii=False,
            )
            + "\n"
        )

        self._last_stderr_line = ""
        self.active_log_sink = log_sink
        was_reused = self.jobs_done > 0
        try:
            try:
                proc.stdin.write(req_line.encode("utf-8"))
                await proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError, OSError):
                await self.force_kill()
                return -1, "", False, True

            t_send = time.monotonic()
            raw = await asyncio.wait_for(proc.stdout.readline(), timeout=timeout_seconds)
            if not raw:
                try:
                    rc = await asyncio.wait_for(proc.wait(), timeout=5.0)
                except asyncio.TimeoutError:
                    rc = -9
                await asyncio.sleep(0.05)
                await self.force_kill()
                # If an idle reused worker had already died right as we wrote stdin (<0.3s, no log output), respawn cleanly
                died_before_start = was_reused and (time.monotonic() - t_send < 0.3) and not self._last_stderr_line
                return (rc if rc != 0 else -1), "", False, died_before_start

            msg = json.loads(raw.decode("utf-8", errors="replace").strip())
            await asyncio.sleep(0.05)  # allow final stderr lines to flush into log_sink
            if msg.get("type") != "result" or msg.get("job_id") != job_id:
                await self.force_kill()
                return -1, "热工作进程返回协议异常", False, False

            self.jobs_done += 1
            self.last_used = time.monotonic()
            if msg.get("ok"):
                return 0, "", False, False
            return 1, str(msg.get("error") or ""), False, False
        except asyncio.TimeoutError:
            await self.force_kill()
            return -9, "", True, False
        except asyncio.CancelledError:
            await self.force_kill()
            raise
        except Exception as exc:
            await self.force_kill()
            return -1, f"热工作进程通信失败：{exc}", False, False
        finally:
            self.active_log_sink = None

    async def shutdown(self) -> None:
        """Gracefully exit the warm worker so the OS reclaims all model RAM."""
        proc = self.proc
        self.active_log_sink = None
        if proc is not None and proc.returncode is None:
            try:
                if proc.stdin is not None and not proc.stdin.is_closing():
                    proc.stdin.write(b'{"cmd":"shutdown"}\n')
                    await proc.stdin.drain()
                    proc.stdin.close()
                await asyncio.wait_for(proc.wait(), timeout=3.0)
            except Exception:
                await self.force_kill()
                return
        await self._cleanup_handles()

    async def force_kill(self) -> None:
        """Immediately terminate/kill the warm worker process group and reap it."""
        proc = self.proc
        self.active_log_sink = None
        if proc is not None:
            if proc.stdin is not None and not proc.stdin.is_closing():
                try:
                    proc.stdin.close()
                except Exception:
                    pass
            if proc.returncode is None:
                _terminate_proc_tree(proc, force=False)
                try:
                    await asyncio.wait_for(proc.wait(), timeout=3.0)
                except asyncio.TimeoutError:
                    _terminate_proc_tree(proc, force=True)
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=3.0)
                    except asyncio.TimeoutError:
                        pass
        await self._cleanup_handles()

    async def _cleanup_handles(self) -> None:
        task = self.stderr_task
        self.stderr_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        self.proc = None
        self.jobs_done = 0


class ConversionManager:
    def __init__(self) -> None:
        self.queue_event = asyncio.Event()
        self.claim_lock = asyncio.Lock()
        self.worker_tasks: list[asyncio.Task[None]] = []
        self.warm_slots: dict[int, WarmWorkerSlot] = {}
        self.warm_worker_unavailable = False
        self.stop_requested = False
        self.paused = False
        self.running_procs: dict[int, asyncio.subprocess.Process] = {}
        self.cancelled_job_ids: set[int] = set()
        self.started_batch_ids: set[str] = set()
        self.subscribers: set[asyncio.Queue[dict[str, Any]]] = set()

    @property
    def current_job_id(self) -> int | None:
        return next(iter(self.running_procs.keys()), None)

    @property
    def worker_alive(self) -> bool:
        return any(not t.done() for t in self.worker_tasks)

    @property
    def warm_workers_alive(self) -> int:
        return sum(1 for slot in self.warm_slots.values() if slot.is_alive)

    def start(self) -> None:
        self.stop_requested = False
        self.queue_event.set()
        self.warm_slots = {i: WarmWorkerSlot(i) for i in range(MAX_CONCURRENCY)}
        self.worker_tasks = [
            asyncio.create_task(self._worker_loop(i), name=f"mineru-queue-worker-{i + 1}")
            for i in range(MAX_CONCURRENCY)
        ]

    async def stop(self) -> None:
        self.stop_requested = True
        self.queue_event.set()
        self.broadcast({"type": "shutdown", "ts": time.time()})

        for proc in list(self.running_procs.values()):
            _terminate_proc_tree(proc, force=False)

        if self.warm_slots:
            await asyncio.gather(
                *(slot.force_kill() for slot in self.warm_slots.values()),
                return_exceptions=True,
            )

        for proc in list(self.running_procs.values()):
            if proc.returncode is None:
                try:
                    await asyncio.wait_for(proc.wait(), timeout=3.0)
                except asyncio.TimeoutError:
                    _terminate_proc_tree(proc, force=True)
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=2.0)
                    except asyncio.TimeoutError:
                        pass

        for task in self.worker_tasks:
            task.cancel()
        if self.worker_tasks:
            await asyncio.gather(*self.worker_tasks, return_exceptions=True)
        self.worker_tasks.clear()
        self.warm_slots.clear()

    def notify_queue(self) -> None:
        self.queue_event.set()
        self.broadcast({"type": "update", "ts": time.time()})

    def broadcast(self, payload: dict[str, Any]) -> None:
        dead: list[asyncio.Queue[dict[str, Any]]] = []
        for q in self.subscribers:
            try:
                if q.full():
                    try:
                        q.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                q.put_nowait(payload)
            except Exception:
                dead.append(q)
        for q in dead:
            self.subscribers.discard(q)

    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=32)
        self.subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[dict[str, Any]]) -> None:
        self.subscribers.discard(q)

    async def cancel_running_job(self, job_id: int) -> bool:
        proc = self.running_procs.get(job_id)
        if proc is None:
            return False
        self.cancelled_job_ids.add(job_id)
        if proc.returncode is None:
            _terminate_proc_tree(proc, force=False)

            async def _escalate_kill(target_proc: asyncio.subprocess.Process) -> None:
                try:
                    await asyncio.wait_for(target_proc.wait(), timeout=5.0)
                except asyncio.TimeoutError:
                    if target_proc.returncode is None:
                        _terminate_proc_tree(target_proc, force=True)

            asyncio.create_task(_escalate_kill(proc))
        return True

    def mark_batches_started(self, batch_ids: list[str] | None) -> None:
        if not batch_ids:
            return
        for bid in batch_ids:
            if bid and isinstance(bid, str):
                self.started_batch_ids.add(bid)
        if len(self.started_batch_ids) > 256:
            self.started_batch_ids = set(list(self.started_batch_ids)[-128:])

    def pause(self) -> None:
        self.paused = True
        self.broadcast({"type": "update", "ts": time.time()})

    def resume(self) -> None:
        self.paused = False
        self.queue_event.set()
        self.broadcast({"type": "update", "ts": time.time()})

    async def _claim_next_queued_job(self) -> dict[str, Any] | None:
        if self.paused:
            return None
        async with self.claim_lock:
            if self.paused:
                return None
            with get_db() as conn:
                # Prevent two concurrent workers (when MAX_CONCURRENCY > 1) from racing on the same output_path
                row = conn.execute(
                    """
                    SELECT * FROM jobs
                    WHERE status = 'queued'
                      AND output_path NOT IN (SELECT output_path FROM jobs WHERE status = 'running')
                    ORDER BY id ASC LIMIT 1
                    """
                ).fetchone()
                if row is None:
                    return None
                job_id = int(row["id"])
                started_iso = utc_now_iso()
                conn.execute(
                    """
                    UPDATE jobs
                    SET status = 'running',
                        started_at = ?,
                        finished_at = NULL,
                        duration_seconds = NULL,
                        error_message = '',
                        progress_line = '正在准备任务...'
                    WHERE id = ? AND status = 'queued'
                    """,
                    (started_iso, job_id),
                )
                conn.commit()
                claimed = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            return dict(claimed) if claimed else None

    def _update_job(self, job_id: int, **fields: Any) -> None:
        if not fields:
            return
        cols = ", ".join(f"{k} = ?" for k in fields)
        vals = list(fields.values()) + [job_id]
        with get_db() as conn:
            conn.execute(f"UPDATE jobs SET {cols} WHERE id = ?", vals)
            conn.commit()

    async def _worker_loop(self, slot_idx: int) -> None:
        slot = self.warm_slots.setdefault(slot_idx, WarmWorkerSlot(slot_idx))
        while not self.stop_requested:
            active_job_id: int | None = None
            try:
                job = await self._claim_next_queued_job()
                if job is None:
                    self.queue_event.clear()
                    job = await self._claim_next_queued_job()
                    if job is None:
                        if slot.is_alive:
                            remaining = WORKER_IDLE_TTL - (time.monotonic() - slot.last_used)
                            if remaining <= 0:
                                await slot.shutdown()
                                continue
                            try:
                                await asyncio.wait_for(self.queue_event.wait(), timeout=remaining)
                            except asyncio.TimeoutError:
                                if not self.stop_requested and slot.is_alive:
                                    if time.monotonic() - slot.last_used >= WORKER_IDLE_TTL:
                                        await slot.shutdown()
                        else:
                            await self.queue_event.wait()
                        continue
                active_job_id = int(job["id"])
                await self._process_job(job, slot)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if active_job_id is not None:
                    try:
                        self._update_job(
                            active_job_id,
                            status="failed",
                            error_message=f"队列执行器内部异常：{exc}",
                            finished_at=utc_now_iso(),
                            progress_line="",
                        )
                    except Exception:
                        pass
                    self.running_procs.pop(active_job_id, None)
                    self.broadcast({"type": "update", "ts": time.time()})
                await asyncio.sleep(1.0)

    async def _process_job(self, job: dict[str, Any], slot: WarmWorkerSlot) -> None:
        job_id = int(job["id"])
        source_path = resolve_job_pdf_path(job)
        output_dir = Path(job["output_dir"])
        output_path = Path(job["output_path"])
        overwrite = bool(job["overwrite"])
        save_pdf = bool(job.get("save_pdf", 0))
        omit_images = bool(job.get("omit_images", 0))
        tier = job.get("tier") or INITIAL_DEFAULT_TIER
        if tier not in ALLOWED_TIERS:
            tier = INITIAL_DEFAULT_TIER
        ocr_mode = job.get("ocr_mode") or "auto"
        if ocr_mode not in ALLOWED_OCR_MODES:
            ocr_mode = "auto"

        log_path = LOGS_DIR / f"job_{job_id}.log"
        artifact_dir = ARTIFACTS_DIR / f"job_{job_id}"
        started_iso = job.get("started_at") or utc_now_iso()
        started_mono = time.monotonic()

        # 1. Verify source file exists (either in uploads cache or output dir)
        if source_path is None or not source_path.is_file():
            self._update_job(
                job_id,
                status="failed",
                finished_at=utc_now_iso(),
                duration_seconds=0.0,
                error_message="源文件不存在（可能已清理缓存），请重新上传",
                progress_line="",
            )
            self.broadcast({"type": "update", "ts": time.time()})
            return

        src_ext = (source_path.suffix or Path(job.get("filename") or "").suffix or ".pdf").lower()
        is_pdf = src_ext in PDF_EXTENSIONS
        tier = effective_tier_for_ext(tier, src_ext)
        ocr_mode = ocr_mode if src_ext in TIERED_EXTENSIONS else "auto"

        # 2. Duplicate .md check (skip by default unless overwrite=True)
        try:
            exists_already = output_path.is_file()
        except OSError as exc:
            self._update_job(
                job_id,
                status="failed",
                finished_at=utc_now_iso(),
                duration_seconds=0.0,
                error_message=f"无法访问输出路径 {output_path}：{exc}",
                progress_line="",
            )
            self.broadcast({"type": "update", "ts": time.time()})
            return

        if exists_already and not overwrite:
            existing_size = 0
            try:
                existing_size = output_path.stat().st_size
            except OSError:
                pass
            msg = f"输出目录已存在同名文件 {output_path.name}，已跳过（如需重转请点击「覆盖重转」）"
            self._update_job(
                job_id,
                status="skipped",
                finished_at=utc_now_iso(),
                duration_seconds=0.0,
                output_size=existing_size,
                error_message=msg,
                progress_line="",
            )
            self.broadcast({"type": "update", "ts": time.time()})
            return

        # 3. Verify MinerU CLI exists
        if not is_mineru_available():
            self._update_job(
                job_id,
                status="failed",
                finished_at=utc_now_iso(),
                duration_seconds=0.0,
                error_message=f"未找到 MinerU 命令（请确认已在当前 Python 环境安装 mineru）",
                progress_line="",
            )
            self.broadcast({"type": "update", "ts": time.time()})
            return

        # 4. Prepare output directory
        try:
            output_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self._update_job(
                job_id,
                status="failed",
                finished_at=utc_now_iso(),
                duration_seconds=0.0,
                error_message=f"无法创建输出目录 {output_dir}：{exc}",
                progress_line="",
            )
            self.broadcast({"type": "update", "ts": time.time()})
            return

        # 5. Run MinerU parse (warm worker first to reuse loaded models, automatic CLI fallback)
        self.cancelled_job_ids.discard(job_id)
        was_warm = slot.is_alive
        self._update_job(
            job_id,
            progress_line="正在复用热模型解析..." if was_warm else "正在启动 MinerU...",
            log_path=str(log_path),
            log_tail="",
        )
        self.broadcast({"type": "update", "ts": time.time()})

        tmp_zip_fd, tmp_zip_str = tempfile.mkstemp(prefix=f"job_{job_id}_", suffix=".zip", dir=str(ARTIFACTS_DIR))
        os.close(tmp_zip_fd)
        tmp_zip_path = Path(tmp_zip_str)
        tmp_zip_path.unlink(missing_ok=True)

        tail_lines: list[str] = []
        last_progress_push = 0.0
        timed_out = False
        returncode = -1
        worker_err_msg = ""

        try:
            with log_path.open("w", encoding="utf-8", errors="replace") as log_fp:
                def on_log_line(clean: str) -> None:
                    nonlocal last_progress_push
                    log_fp.write(clean + "\n")
                    log_fp.flush()
                    tail_lines.append(clean)
                    if len(tail_lines) > MAX_LOG_TAIL_LINES:
                        del tail_lines[:-MAX_LOG_TAIL_LINES]
                    now_m = time.monotonic()
                    if now_m - last_progress_push >= 0.8:
                        last_progress_push = now_m
                        tail_str = "\n".join(tail_lines)[-MAX_LOG_TAIL_CHARS:]
                        self._update_job(
                            job_id,
                            progress_line=clean[:240],
                            log_tail=tail_str,
                        )
                        self.broadcast({"type": "update", "ts": time.time()})

                used_warm = False
                if WARM_WORKER_ENABLED and not self.warm_worker_unavailable and WORKER_PYTHON:
                    for attempt in range(2):
                        ok_start, perm_unavail, start_err = await slot.ensure_started(log_sink=on_log_line)
                        if perm_unavail:
                            self.warm_worker_unavailable = True
                        if ok_start and slot.proc is not None:
                            used_warm = True
                            header = (
                                f"[{started_iso}] WARM-WORKER (pid={slot.proc.pid}, reuse=#{slot.jobs_done + 1}): "
                                f"parse {source_path} --tier {tier} --ocr-mode {ocr_mode}"
                                f"{' --disable-image-analysis' if omit_images else ''}\n"
                            )
                            log_fp.write(header)
                            log_fp.flush()
                            tail_lines.append(header.strip())

                            self.running_procs[job_id] = slot.proc
                            returncode, worker_err_msg, timed_out, retry_fresh = await slot.run_job(
                                job_id=job_id,
                                source_path=source_path,
                                tmp_zip_path=tmp_zip_path,
                                tier=tier,
                                ocr_mode=ocr_mode,
                                omit_images=omit_images,
                                log_sink=on_log_line,
                                timeout_seconds=JOB_TIMEOUT_SECONDS,
                            )
                            if retry_fresh and attempt == 0 and not self.stop_requested and job_id not in self.cancelled_job_ids:
                                note_r = f"[{started_iso}] 热工作进程异常中断，正在自动重启并重试当前任务...\n"
                                log_fp.write(note_r)
                                log_fp.flush()
                                tail_lines.append(note_r.strip())
                                used_warm = False
                                continue
                            if timed_out:
                                msg_t = f"Error: 转换超时（超过 {JOB_TIMEOUT_SECONDS} 秒），已终止进程。"
                                log_fp.write(msg_t + "\n")
                                log_fp.flush()
                                tail_lines.append(msg_t)
                            elif slot.is_alive and slot.jobs_done >= WORKER_MAX_JOBS:
                                # Rotate warm worker periodically to keep memory tidy
                                await slot.shutdown()
                        elif start_err:
                            note = f"[{started_iso}] 热工作进程不可用（{start_err}），已自动回退 CLI 模式\n"
                            log_fp.write(note)
                            log_fp.flush()
                            tail_lines.append(note.strip())
                        break

                if not used_warm:
                    cli_iso_dir: Path | None = None
                    cli_input_path = source_path
                    # Isolate HTML files in an empty temp dir so CLI cannot read sibling uploads via relative links
                    if src_ext in {".html", ".htm", ".shtml"}:
                        cli_iso_dir = Path(tempfile.mkdtemp(prefix=f"html_iso_{job_id}_", dir=str(ARTIFACTS_DIR)))
                        cli_input_path = cli_iso_dir / source_path.name
                        await asyncio.to_thread(shutil.copyfile, source_path, cli_input_path)

                    cmd = [
                        *resolve_mineru_cmd_prefix(),
                        "parse",
                        str(cli_input_path),
                        "-o",
                        str(tmp_zip_path),
                        "--tier",
                        tier,
                        "-f",
                        "zip",
                        "-v",
                    ]
                    if is_pdf:
                        cmd.extend(["--pages", "all"])
                    if src_ext in TIERED_EXTENSIONS and ocr_mode in ("txt", "ocr"):
                        cmd.extend(["--ocr-mode", ocr_mode])
                    if omit_images:
                        cmd.append("--disable-image-analysis")

                    header = f"[{started_iso}] CMD: {' '.join(cmd)}\n"
                    log_fp.write(header)
                    log_fp.flush()
                    tail_lines.append(header.strip())

                    try:
                        proc = await asyncio.create_subprocess_exec(
                            *cmd,
                            stdout=asyncio.subprocess.PIPE,
                            stderr=asyncio.subprocess.STDOUT,
                            env=_build_mineru_env(),
                            cwd=str(APP_DIR),
                            **_subproc_group_kwargs(),
                        )
                        self.running_procs[job_id] = proc

                        async def read_stream() -> None:
                            assert proc.stdout is not None
                            buf = ""
                            last_logged = ""
                            while True:
                                chunk = await proc.stdout.read(4096)
                                if not chunk:
                                    break
                                text = chunk.decode("utf-8", errors="replace")
                                buf += text
                                parts = re.split(r"[\r\n]+", buf)
                                buf = parts[-1]
                                for part in parts[:-1]:
                                    clean = strip_ansi(part).strip()
                                    if not clean or clean == last_logged:
                                        continue
                                    last_logged = clean
                                    on_log_line(clean)
                            if buf:
                                clean = strip_ansi(buf).strip()
                                if clean and clean != last_logged:
                                    on_log_line(clean)

                        try:
                            await asyncio.wait_for(read_stream(), timeout=JOB_TIMEOUT_SECONDS)
                            returncode = await asyncio.wait_for(proc.wait(), timeout=30.0)
                        except asyncio.TimeoutError:
                            timed_out = True
                            msg_t = f"Error: 转换超时（超过 {JOB_TIMEOUT_SECONDS} 秒），已终止进程。"
                            log_fp.write(msg_t + "\n")
                            log_fp.flush()
                            tail_lines.append(msg_t)
                            if proc.returncode is None:
                                _terminate_proc_tree(proc, force=False)
                                try:
                                    await asyncio.wait_for(proc.wait(), timeout=5.0)
                                except asyncio.TimeoutError:
                                    _terminate_proc_tree(proc, force=True)
                                    try:
                                        await asyncio.wait_for(proc.wait(), timeout=3.0)
                                    except asyncio.TimeoutError:
                                        pass
                            returncode = proc.returncode if proc.returncode is not None else -9
                    finally:
                        if cli_iso_dir is not None:
                            shutil.rmtree(cli_iso_dir, ignore_errors=True)

        except asyncio.CancelledError:
            tmp_zip_path.unlink(missing_ok=True)
            if not self.stop_requested:
                raise
            self._update_job(
                job_id,
                status="queued",
                started_at=None,
                progress_line="服务重启中，已自动回到队列",
            )
            raise
        except Exception as exc:
            tail_lines.append(f"Error: 启动 MinerU 子进程失败：{exc}")
            returncode = -1
        finally:
            self.running_procs.pop(job_id, None)

        elapsed = round(time.monotonic() - started_mono, 2)
        finished_iso = utc_now_iso()
        log_tail_str = "\n".join(tail_lines[-MAX_LOG_TAIL_LINES:])[-MAX_LOG_TAIL_CHARS:]

        if self.stop_requested:
            tmp_zip_path.unlink(missing_ok=True)
            self._update_job(
                job_id,
                status="queued",
                started_at=None,
                finished_at=None,
                duration_seconds=None,
                progress_line="服务重启后将自动继续",
                log_tail=log_tail_str,
            )
            return

        if job_id in self.cancelled_job_ids:
            tmp_zip_path.unlink(missing_ok=True)
            self.cancelled_job_ids.discard(job_id)
            if slot.is_alive:
                await slot.force_kill()
            self._update_job(
                job_id,
                status="failed",
                finished_at=finished_iso,
                duration_seconds=elapsed,
                error_message="任务已手动终止",
                progress_line="",
                log_tail=log_tail_str,
            )
            self.queue_event.set()
            self.broadcast({"type": "update", "ts": time.time()})
            return

        if timed_out:
            tmp_zip_path.unlink(missing_ok=True)
            self._update_job(
                job_id,
                status="failed",
                finished_at=finished_iso,
                duration_seconds=elapsed,
                error_message=f"转换超时（超过 {JOB_TIMEOUT_SECONDS} 秒）",
                progress_line="",
                log_tail=log_tail_str,
            )
            self.queue_event.set()
            self.broadcast({"type": "update", "ts": time.time()})
            return

        # 6. Extract bundle, write self-contained .md to output_dir, optional output PDF & auto-clean cache
        if returncode == 0 and tmp_zip_path.is_file():
            try:
                md_file = await asyncio.to_thread(extract_zip_bundle, tmp_zip_path, artifact_dir)
                md_raw = md_file.read_text(encoding="utf-8", errors="replace")
                if omit_images:
                    md_final = await asyncio.to_thread(strip_markdown_images, md_raw)
                else:
                    md_final = await asyncio.to_thread(inline_markdown_images, md_raw, artifact_dir)
                await asyncio.to_thread(output_path.write_bytes, md_final.encode("utf-8", errors="replace"))
                output_size = output_path.stat().st_size

                saved_pdf_path_str = job.get("output_pdf_path") or ""
                if save_pdf:
                    orig_ext = Path(job["filename"]).suffix.lower() or src_ext or ".pdf"
                    target_source = output_dir / f"{job['stem']}{orig_ext}"
                    if overwrite or not target_source.is_file():
                        if source_path.resolve() != target_source.resolve():
                            await asyncio.to_thread(shutil.copyfile, source_path, target_source)
                    saved_pdf_path_str = str(target_source)

                # Optionally auto-clean local uploads/ cache after successful completion
                current_settings = get_settings()
                if current_settings.get("auto_clean_upload_cache"):
                    raw_src = Path(job["source_path"])
                    try:
                        if _is_subpath(raw_src, UPLOADS_DIR):
                            raw_src.unlink(missing_ok=True)
                    except OSError:
                        pass

                self._update_job(
                    job_id,
                    status="completed",
                    finished_at=finished_iso,
                    duration_seconds=elapsed,
                    output_size=output_size,
                    artifact_dir=str(artifact_dir),
                    output_pdf_path=saved_pdf_path_str,
                    error_message="",
                    progress_line="",
                    log_tail=log_tail_str,
                )
            except Exception as exc:
                self._update_job(
                    job_id,
                    status="failed",
                    finished_at=finished_iso,
                    duration_seconds=elapsed,
                    error_message=f"写出 Markdown 或整理结果失败：{exc}",
                    progress_line="",
                    log_tail=log_tail_str,
                )
            finally:
                tmp_zip_path.unlink(missing_ok=True)
        else:
            tmp_zip_path.unlink(missing_ok=True)
            err_msg = (
                "MinerU 返回成功，但未生成输出包"
                if returncode == 0
                else (worker_err_msg or extract_error_summary(tail_lines, returncode))
            )
            self._update_job(
                job_id,
                status="failed",
                finished_at=finished_iso,
                duration_seconds=elapsed,
                error_message=err_msg,
                progress_line="",
                log_tail=log_tail_str,
            )

        self.queue_event.set()
        self.broadcast({"type": "update", "ts": time.time()})


manager = ConversionManager()


# ---------------------------------------------------------------------------
# FastAPI App & Models
# ---------------------------------------------------------------------------


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    manager.start()
    try:
        yield
    finally:
        await manager.stop()


app = FastAPI(title="MinerU Desk", lifespan=lifespan)
_pdf_render_locks: dict[int, asyncio.Lock] = {}


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    if AUTH_ENABLED and request.url.path not in AUTH_PUBLIC_PATHS:
        token = request.cookies.get(AUTH_COOKIE_NAME)
        if not verify_session_token(token):
            resp = JSONResponse(status_code=401, content={"detail": "请先输入访问密码登录"})
            resp.headers["X-Content-Type-Options"] = "nosniff"
            resp.headers["Referrer-Policy"] = "same-origin"
            resp.headers["X-Frame-Options"] = "SAMEORIGIN"
            return resp
    resp = await call_next(request)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    return resp


class LoginPayload(BaseModel):
    password: str


class MkdirPayload(BaseModel):
    parent: str
    name: str


class SettingsUpdate(BaseModel):
    default_output_dir: str | None = None
    default_tier: str | None = None
    default_overwrite: bool | None = None
    default_ocr_mode: str | None = None
    default_save_pdf: bool | None = None
    default_omit_images: bool | None = None
    auto_clean_upload_cache: bool | None = None
    auto_start_conversion: bool | None = None
    create_dir: bool = False


class RetryPayload(BaseModel):
    overwrite: bool | None = None
    output_dir: str | None = None
    tier: str | None = None
    ocr_mode: str | None = None
    save_pdf: bool | None = None
    omit_images: bool | None = None


class CleanCachePayload(BaseModel):
    scope: str = "completed_uploads"  # "completed_uploads" | "completed_all"


class QueueStartPayload(BaseModel):
    batch_ids: list[str] | None = None


@app.get("/", response_class=HTMLResponse)
async def index() -> HTMLResponse:
    index_path = STATIC_DIR / "index.html"
    if not index_path.is_file():
        raise HTTPException(status_code=500, detail="缺少前端页面 static/index.html")
    return HTMLResponse(
        content=index_path.read_text(encoding="utf-8"),
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )


@app.get("/api/auth/status")
async def api_auth_status(request: Request) -> dict[str, Any]:
    authenticated = True if not AUTH_ENABLED else verify_session_token(request.cookies.get(AUTH_COOKIE_NAME))
    return {
        "auth_enabled": AUTH_ENABLED,
        "authenticated": authenticated,
        "admin_lock_enabled": ADMIN_LOCK_ENABLED,
        "is_admin": is_admin_request(request) if authenticated else False,
    }


def _check_login_rate_limit(scope: str, request: Request) -> str:
    key = f"{scope}:{get_client_ip(request)}"
    now = time.monotonic()
    _prune_login_failures(now)
    fails = [t for t in _login_failures.get(key, []) if now - t < AUTH_RATE_WINDOW_SEC]
    _login_failures[key] = fails
    if len(fails) >= AUTH_RATE_MAX_FAILS:
        raise HTTPException(status_code=429, detail="密码错误次数过多，请 5 分钟后再试")
    return key


@app.post("/api/auth/login")
async def api_auth_login(payload: LoginPayload, request: Request) -> JSONResponse:
    if not AUTH_ENABLED:
        return JSONResponse({"ok": True, "auth_enabled": False, "authenticated": True})

    key = _check_login_rate_limit("site", request)
    if not hmac.compare_digest(payload.password or "", AUTH_PASSWORD):
        _login_failures.setdefault(key, []).append(time.monotonic())
        raise HTTPException(status_code=401, detail="密码错误")

    _login_failures.pop(key, None)
    token = create_session_token()
    resp = JSONResponse({"ok": True, "auth_enabled": True, "authenticated": True})
    resp.set_cookie(
        key=AUTH_COOKIE_NAME,
        value=token,
        max_age=AUTH_SESSION_TTL,
        httponly=True,
        samesite="lax",
        secure=is_request_https(request),
        path="/",
    )
    return resp


@app.post("/api/auth/logout")
async def api_auth_logout() -> JSONResponse:
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(key=AUTH_COOKIE_NAME, path="/")
    resp.delete_cookie(key=ADMIN_COOKIE_NAME, path="/")
    return resp


@app.post("/api/auth/admin/login")
async def api_admin_login(payload: LoginPayload, request: Request) -> JSONResponse:
    if not ADMIN_LOCK_ENABLED:
        return JSONResponse({"ok": True, "admin_lock_enabled": False, "is_admin": True})

    key = _check_login_rate_limit("admin", request)
    if not hmac.compare_digest(payload.password or "", ADMIN_PASSWORD):
        _login_failures.setdefault(key, []).append(time.monotonic())
        raise HTTPException(status_code=401, detail="管理员密码错误")

    _login_failures.pop(key, None)
    token = create_admin_token()
    resp = JSONResponse({"ok": True, "admin_lock_enabled": True, "is_admin": True})
    resp.set_cookie(
        key=ADMIN_COOKIE_NAME,
        value=token,
        max_age=AUTH_SESSION_TTL,
        httponly=True,
        samesite="lax",
        secure=is_request_https(request),
        path="/",
    )
    return resp


@app.post("/api/auth/admin/logout")
async def api_admin_logout() -> JSONResponse:
    resp = JSONResponse({"ok": True, "admin_lock_enabled": ADMIN_LOCK_ENABLED, "is_admin": not ADMIN_LOCK_ENABLED})
    resp.delete_cookie(key=ADMIN_COOKIE_NAME, path="/")
    return resp


@app.get("/api/dirs")
async def api_browse_dirs(
    request: Request,
    path: str | None = Query(default=None),
    fallback: bool = Query(default=False),
) -> dict[str, Any]:
    """List non-hidden subdirectories inside ALLOWED_ROOTS for the server folder picker."""
    require_admin(request)
    if path and path.strip():
        try:
            target = validate_output_dir(path, create=False)
        except HTTPException:
            if not fallback:
                raise
            settings = get_settings()
            cand = Path(settings["default_output_dir"]).expanduser()
            target = cand if cand.is_dir() and _is_within_allowed_roots(cand) else HOME_DIR
    else:
        settings = get_settings()
        cand = Path(settings["default_output_dir"]).expanduser()
        target = cand if cand.is_dir() and _is_within_allowed_roots(cand) else HOME_DIR

    if not target.is_dir():
        cur = target
        while not cur.is_dir() and cur != cur.parent and _is_within_allowed_roots(cur.parent):
            cur = cur.parent
        target = cur if cur.is_dir() and _is_within_allowed_roots(cur) else HOME_DIR

    subdirs: list[dict[str, str]] = []
    try:
        for child in sorted(target.iterdir(), key=lambda p: p.name.lower()):
            if child.name.startswith("."):
                continue
            try:
                if child.is_dir() and _is_within_allowed_roots(child.resolve()):
                    subdirs.append({"name": child.name, "path": str(child)})
            except OSError:
                continue
    except OSError as exc:
        raise HTTPException(status_code=400, detail=f"无法读取目录 {target}：{exc}")

    parent_path = target.parent
    can_go_up = parent_path != target and _is_within_allowed_roots(parent_path)
    return {
        "current": str(target),
        "current_short": display_short_path(target),
        "parent": str(parent_path) if can_go_up else "",
        "can_go_up": can_go_up,
        "roots": [{"label": display_short_path(r), "path": str(r)} for r in ALLOWED_ROOTS],
        "subdirs": subdirs,
    }


@app.post("/api/dirs/mkdir")
async def api_mkdir(payload: MkdirPayload, request: Request) -> dict[str, Any]:
    """Create a new subdirectory inside an allowed parent directory."""
    require_admin(request)
    parent = validate_output_dir(payload.parent, create=False)
    if not parent.is_dir():
        raise HTTPException(status_code=400, detail=f"父目录不存在：{parent}")
    name = (payload.name or "").strip()
    if not name or name in {".", ".."} or name.startswith(".") or any(sep in name for sep in ("/", "\\", "\x00")):
        raise HTTPException(status_code=400, detail="文件夹名称不合法（不可为空、以点开头或包含路径分隔符）")
    if IS_WINDOWS and (any(ch in name for ch in '<>:"|?*') or name.rstrip(". ").upper() in WIN_RESERVED_NAMES or name.endswith(".")):
        raise HTTPException(status_code=400, detail="文件夹名称包含 Windows 非法字符或保留名称")
    new_dir = validate_output_dir(str(parent / name), create=True)
    return {"ok": True, "path": str(new_dir), "name": new_dir.name}


@app.get("/api/health")
async def health(request: Request) -> dict[str, Any]:
    if AUTH_ENABLED and not verify_session_token(request.cookies.get(AUTH_COOKIE_NAME)):
        return {"ok": True, "auth_enabled": True, "admin_lock_enabled": ADMIN_LOCK_ENABLED}
    is_admin = is_admin_request(request)
    with get_db() as conn:
        queued = conn.execute("SELECT COUNT(*) FROM jobs WHERE status = 'queued'").fetchone()[0]
    mineru_label = (
        (str(MINERU_BIN) if MINERU_BIN else f"{sys.executable} -m mineru.kit.main")
        if is_admin
        else "mineru-kit"
    )
    return {
        "ok": True,
        "worker_alive": manager.worker_alive,
        "warm_worker_enabled": WARM_WORKER_ENABLED and not manager.warm_worker_unavailable and bool(WORKER_PYTHON),
        "warm_workers_alive": manager.warm_workers_alive,
        "worker_idle_ttl": WORKER_IDLE_TTL,
        "worker_max_jobs": WORKER_MAX_JOBS,
        "running_job_id": manager.current_job_id,
        "queued_count": queued,
        "concurrency": MAX_CONCURRENCY,
        "mineru_bin": mineru_label,
        "mineru_available": is_mineru_available(),
        "auth_enabled": AUTH_ENABLED,
        "admin_lock_enabled": ADMIN_LOCK_ENABLED,
    }


@app.get("/api/config")
async def api_config(request: Request) -> dict[str, Any]:
    settings = get_settings()
    is_admin = is_admin_request(request)
    if not is_admin:
        return {
            **settings,
            "default_output_dir": "",
            "home_dir": "",
            "path_sep": os.sep,
            "db_path": "jobs.db",
            "mineru_bin": "mineru-kit",
            "mineru_available": is_mineru_available(),
            "auth_enabled": AUTH_ENABLED,
            "admin_lock_enabled": ADMIN_LOCK_ENABLED,
            "is_admin": False,
            "available_tiers": list(ALLOWED_TIERS),
            "available_ocr_modes": list(ALLOWED_OCR_MODES),
            "supported_extensions": SUPPORTED_EXTENSIONS_LIST,
            "tiered_extensions": sorted(TIERED_EXTENSIONS),
            "flash_only_extensions": sorted(FLASH_ONLY_EXTENSIONS),
            "suggested_dirs": [],
            "concurrency": MAX_CONCURRENCY,
            "cache": None,
        }
    return {
        **settings,
        "home_dir": str(HOME_DIR),
        "path_sep": os.sep,
        "db_path": display_short_path(DB_PATH),
        "mineru_bin": str(MINERU_BIN) if MINERU_BIN else f"{sys.executable} -m mineru.kit.main",
        "mineru_available": is_mineru_available(),
        "auth_enabled": AUTH_ENABLED,
        "admin_lock_enabled": ADMIN_LOCK_ENABLED,
        "is_admin": True,
        "available_tiers": list(ALLOWED_TIERS),
        "available_ocr_modes": list(ALLOWED_OCR_MODES),
        "supported_extensions": SUPPORTED_EXTENSIONS_LIST,
        "tiered_extensions": sorted(TIERED_EXTENSIONS),
        "flash_only_extensions": sorted(FLASH_ONLY_EXTENSIONS),
        "suggested_dirs": list_suggested_dirs(settings["default_output_dir"]),
        "concurrency": MAX_CONCURRENCY,
        "cache": compute_cache_stats(),
    }


@app.put("/api/settings")
async def api_update_settings(payload: SettingsUpdate, request: Request) -> dict[str, Any]:
    require_admin(request)
    updated = save_settings(
        default_output_dir=payload.default_output_dir,
        default_tier=payload.default_tier,
        default_overwrite=payload.default_overwrite,
        default_ocr_mode=payload.default_ocr_mode,
        default_save_pdf=payload.default_save_pdf,
        default_omit_images=payload.default_omit_images,
        auto_clean_upload_cache=payload.auto_clean_upload_cache,
        auto_start_conversion=payload.auto_start_conversion,
        create_dir=payload.create_dir,
    )
    return {
        **updated,
        "suggested_dirs": list_suggested_dirs(updated["default_output_dir"]),
    }


@app.post("/api/queue/start")
async def api_queue_start(payload: QueueStartPayload | None = None) -> dict[str, Any]:
    """Promote all staged jobs to queued, register active upload batches as started, and resume worker."""
    if payload and payload.batch_ids:
        manager.mark_batches_started(payload.batch_ids)
    with get_db() as conn:
        cur = conn.execute(
            """
            UPDATE jobs
            SET status = 'queued',
                progress_line = '排队等待中'
            WHERE status = 'staged'
            """
        )
        promoted = cur.rowcount
        conn.commit()
    manager.resume()
    return {"ok": True, "promoted": promoted, "queue_paused": manager.paused}


@app.post("/api/queue/pause")
async def api_queue_pause() -> dict[str, Any]:
    """Pause picking up new queued jobs (currently running job finishes cleanly)."""
    manager.pause()
    return {"ok": True, "queue_paused": manager.paused}


@app.get("/api/cache/stats")
async def api_cache_stats(request: Request) -> dict[str, Any]:
    require_admin(request)
    return compute_cache_stats()


@app.post("/api/cache/clean")
async def api_cache_clean(payload: CleanCachePayload, request: Request) -> dict[str, Any]:
    require_admin(request)
    scope = payload.scope
    if scope not in {"completed_uploads", "completed_all"}:
        raise HTTPException(status_code=400, detail=f"不支持的清理范围：{scope}")

    freed_bytes = 0
    removed_pdfs = 0
    removed_artifacts = 0

    with get_db() as conn:
        rows = conn.execute(
            "SELECT id, source_path, artifact_dir FROM jobs WHERE status IN ('completed', 'skipped')"
        ).fetchall()

        for r in rows:
            src_str = r["source_path"] or ""
            if src_str:
                src_p = Path(src_str)
                try:
                    if _is_subpath(src_p, UPLOADS_DIR) and src_p.is_file():
                        freed_bytes += src_p.stat().st_size
                        src_p.unlink(missing_ok=True)
                        removed_pdfs += 1
                except OSError:
                    pass

            if scope == "completed_all":
                art_str = r["artifact_dir"] or ""
                if art_str:
                    art_p = Path(art_str)
                    try:
                        if _is_subpath(art_p, ARTIFACTS_DIR) and art_p.is_dir():
                            for f in art_p.rglob("*"):
                                if f.is_file():
                                    try:
                                        freed_bytes += f.stat().st_size
                                    except OSError:
                                        pass
                            shutil.rmtree(art_p, ignore_errors=True)
                            removed_artifacts += 1
                            conn.execute("UPDATE jobs SET artifact_dir = '' WHERE id = ?", (r["id"],))
                    except OSError:
                        pass

        # Also prune any orphaned files in uploads/ not referenced by any job row
        active_sources = {
            row["source_path"] for row in conn.execute("SELECT source_path FROM jobs").fetchall() if row["source_path"]
        }
        try:
            for p in UPLOADS_DIR.iterdir():
                if p.is_file() and str(p) not in active_sources:
                    freed_bytes += p.stat().st_size
                    p.unlink(missing_ok=True)
                    removed_pdfs += 1
        except OSError:
            pass

        if scope == "completed_all":
            active_arts = {
                row["artifact_dir"]
                for row in conn.execute("SELECT artifact_dir FROM jobs").fetchall()
                if row["artifact_dir"]
            }
            try:
                for sub in ARTIFACTS_DIR.iterdir():
                    if sub.is_dir() and str(sub) not in active_arts:
                        for f in sub.rglob("*"):
                            if f.is_file():
                                try:
                                    freed_bytes += f.stat().st_size
                                except OSError:
                                    pass
                        shutil.rmtree(sub, ignore_errors=True)
                        removed_artifacts += 1
            except OSError:
                pass

        conn.commit()

    manager.broadcast({"type": "update", "ts": time.time()})
    return {
        "ok": True,
        "scope": scope,
        "removed_pdfs": removed_pdfs,
        "removed_artifacts": removed_artifacts,
        "freed_bytes": freed_bytes,
        "cache": compute_cache_stats(),
    }


@app.get("/api/jobs")
async def api_list_jobs(
    request: Request,
    status: str | None = Query(default=None),
    q: str | None = Query(default=None),
    limit: int = Query(default=300, ge=1, le=2000),
) -> dict[str, Any]:
    is_admin = is_admin_request(request)
    with get_db() as conn:
        counts_rows = conn.execute(
            "SELECT status, COUNT(*) AS cnt FROM jobs GROUP BY status"
        ).fetchall()
        counts = {"staged": 0, "queued": 0, "running": 0, "completed": 0, "skipped": 0, "failed": 0}
        for r in counts_rows:
            if r["status"] in counts:
                counts[r["status"]] = int(r["cnt"])
        counts["total"] = sum(counts.values())

        where_clauses: list[str] = []
        params: list[Any] = []
        if status and status != "all":
            where_clauses.append("status = ?")
            params.append(status)
        if q and q.strip():
            escaped_q = q.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            like = f"%{escaped_q}%"
            if is_admin:
                where_clauses.append("(filename LIKE ? ESCAPE '\\' OR output_path LIKE ? ESCAPE '\\')")
                params.extend([like, like])
            else:
                where_clauses.append("filename LIKE ? ESCAPE '\\'")
                params.append(like)

        where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""
        rows = conn.execute(
            f"""
            SELECT * FROM jobs
            {where_sql}
            ORDER BY
                CASE status
                    WHEN 'running' THEN 0
                    WHEN 'queued' THEN 1
                    WHEN 'staged' THEN 2
                    ELSE 3
                END ASC,
                CASE WHEN status IN ('running', 'queued', 'staged') THEN id ELSE -id END ASC
            LIMIT ?
            """,
            (*params, limit),
        ).fetchall()

    return {
        "jobs": [format_job_row(r, include_log_tail=False, redact_paths=not is_admin) for r in rows],
        "counts": counts,
        "running_job_id": manager.current_job_id,
        "queue_paused": manager.paused,
        "cache": compute_cache_stats() if is_admin else None,
        "server_time": utc_now_iso(),
    }


@app.post("/api/jobs/upload")
async def api_upload_jobs(
    request: Request,
    files: list[UploadFile] = File(...),
    output_dir: str = Form(default=""),
    overwrite: bool = Form(default=False),
    save_pdf: bool = Form(default=False),
    omit_images: bool = Form(default=False),
    auto_start: bool = Form(default=True),
    batch_id: str = Form(default=""),
    tier: str = Form(default="basic"),
    ocr_mode: str = Form(default="auto"),
) -> JSONResponse:
    if not files:
        raise HTTPException(status_code=400, detail="请至少选择一个支持的文件")

    if tier not in ALLOWED_TIERS:
        raise HTTPException(status_code=400, detail=f"不支持的解析档位：{tier}")
    if ocr_mode not in ALLOWED_OCR_MODES:
        raise HTTPException(status_code=400, detail=f"不支持的 OCR 模式：{ocr_mode}")

    is_admin = is_admin_request(request)
    settings = get_settings()
    if is_admin:
        target_dir_str = output_dir.strip() or settings["default_output_dir"]
        effective_save_pdf = save_pdf
        resolved_output_dir = validate_output_dir(target_dir_str, create=True)
    else:
        target_dir_str = settings["default_output_dir"]
        effective_save_pdf = bool(settings["default_save_pdf"])
        try:
            resolved_output_dir = validate_output_dir(target_dir_str, create=True)
        except HTTPException:
            raise HTTPException(status_code=500, detail="服务端默认输出目录不可用，请联系管理员检查")

    created_jobs: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    staged_files: list[tuple[str, str, str, int, Path, Path]] = []

    for upload in files:
        raw_name = upload.filename or ""
        try:
            clean_name, stem, ext = sanitize_upload_filename(raw_name)
        except ValueError as exc:
            rejected.append({"filename": raw_name or "(未命名)", "reason": str(exc)})
            await upload.close()
            continue

        unique_prefix = uuid.uuid4().hex[:12]
        staged_path = UPLOADS_DIR / f"{unique_prefix}_{clean_name}"
        output_path = resolved_output_dir / f"{stem}.md"

        total_bytes = 0
        too_large = False
        try:
            with staged_path.open("wb") as out_fp:
                while True:
                    chunk = await upload.read(1024 * 1024)
                    if not chunk:
                        break
                    total_bytes += len(chunk)
                    if MAX_UPLOAD_BYTES > 0 and total_bytes > MAX_UPLOAD_BYTES:
                        too_large = True
                        break
                    out_fp.write(chunk)
        except Exception as exc:
            try:
                staged_path.unlink(missing_ok=True)
            except OSError:
                pass
            rejected.append({"filename": clean_name, "reason": f"保存上传文件失败：{exc}", "code": 400})
            await upload.close()
            continue
        finally:
            await upload.close()

        if too_large:
            try:
                staged_path.unlink(missing_ok=True)
            except OSError:
                pass
            rejected.append({
                "filename": clean_name,
                "reason": f"文件大小超过单文件上限（最大 {MAX_UPLOAD_MB} MB）",
                "code": 413,
            })
            continue

        staged_files.append((clean_name, stem, ext, total_bytes, staged_path, output_path))

    if not staged_files:
        status_code = 413 if rejected and all(r.get("code") == 413 for r in rejected) else 400
        raise HTTPException(
            status_code=status_code,
            detail=rejected[0]["reason"] if rejected else "没有有效的支持格式文件可加入队列",
        )

    now_iso = utc_now_iso()
    effective_auto_start = auto_start or (bool(batch_id) and batch_id in manager.started_batch_ids)
    initial_status = "queued" if effective_auto_start else "staged"
    initial_progress = "排队等待中" if effective_auto_start else "已上传，等待点击「开始转换」"
    with get_db() as conn:
        for clean_name, stem, ext, total_bytes, staged_path, output_path in staged_files:
            eff_tier = effective_tier_for_ext(tier, ext)
            eff_ocr = ocr_mode if ext in TIERED_EXTENSIONS else "auto"
            cur = conn.execute(
                """
                INSERT INTO jobs (
                    filename, stem, file_size, source_path, output_dir, output_path,
                    overwrite, save_pdf, omit_images, tier, ocr_mode, status, progress_line, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    clean_name,
                    stem,
                    total_bytes,
                    str(staged_path),
                    str(resolved_output_dir),
                    str(output_path),
                    1 if overwrite else 0,
                    1 if effective_save_pdf else 0,
                    1 if omit_images else 0,
                    eff_tier,
                    eff_ocr,
                    initial_status,
                    initial_progress,
                    now_iso,
                ),
            )
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (cur.lastrowid,)).fetchone()
            if row is not None:
                created_jobs.append(format_job_row(row, redact_paths=not is_admin))
        conn.commit()

    if effective_auto_start:
        manager.notify_queue()
    else:
        manager.broadcast({"type": "update", "ts": time.time()})
    return JSONResponse(
        status_code=201,
        content={
            "created": created_jobs,
            "rejected": rejected,
            "output_dir": str(resolved_output_dir) if is_admin else "",
            "suggested_dirs": list_suggested_dirs(str(resolved_output_dir)) if is_admin else [],
        },
    )


@app.post("/api/jobs/{job_id}/retry")
async def api_retry_job(
    job_id: int,
    request: Request,
    payload: RetryPayload | None = None,
) -> dict[str, Any]:
    is_admin = is_admin_request(request)
    with get_db() as conn:
        row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="任务不存在")
        job = dict(row)

    if job["status"] in ("staged", "queued", "running"):
        raise HTTPException(status_code=409, detail="任务已在队列或转换中")

    pdf_path = resolve_job_pdf_path(job)
    if pdf_path is None:
        raise HTTPException(status_code=400, detail="该任务的源文件已清理，请重新上传")

    job_ext = Path(job["filename"]).suffix.lower() or ".pdf"
    new_overwrite = bool(job["overwrite"])
    new_save_pdf = bool(job.get("save_pdf", 0))
    new_omit_images = bool(job.get("omit_images", 0))
    new_output_dir = Path(job["output_dir"])
    new_tier = effective_tier_for_ext(job["tier"], job_ext)
    new_ocr_mode = job["ocr_mode"] if job_ext in TIERED_EXTENSIONS else "auto"

    if payload is not None:
        if payload.overwrite is not None:
            new_overwrite = payload.overwrite
        if payload.save_pdf is not None and is_admin:
            new_save_pdf = payload.save_pdf
        if payload.omit_images is not None:
            new_omit_images = payload.omit_images
        if payload.output_dir is not None and payload.output_dir.strip():
            if not is_admin:
                raise HTTPException(status_code=403, detail="输出目录已锁定，无法修改输出目录")
            new_output_dir = validate_output_dir(payload.output_dir, create=True)
        if payload.tier is not None:
            if payload.tier not in ALLOWED_TIERS:
                raise HTTPException(status_code=400, detail=f"不支持的解析档位：{payload.tier}")
            new_tier = effective_tier_for_ext(payload.tier, job_ext)
        if payload.ocr_mode is not None:
            if payload.ocr_mode not in ALLOWED_OCR_MODES:
                raise HTTPException(status_code=400, detail=f"不支持的 OCR 模式：{payload.ocr_mode}")
            new_ocr_mode = payload.ocr_mode if job_ext in TIERED_EXTENSIONS else "auto"

    new_output_path = new_output_dir / f"{job['stem']}.md"

    with get_db() as conn:
        conn.execute(
            """
            UPDATE jobs
            SET status = 'queued',
                overwrite = ?,
                save_pdf = ?,
                omit_images = ?,
                output_dir = ?,
                output_path = ?,
                tier = ?,
                ocr_mode = ?,
                retry_count = retry_count + 1,
                error_message = '',
                progress_line = '已重新加入队列',
                started_at = NULL,
                finished_at = NULL,
                duration_seconds = NULL
            WHERE id = ?
            """,
            (
                1 if new_overwrite else 0,
                1 if new_save_pdf else 0,
                1 if new_omit_images else 0,
                str(new_output_dir),
                str(new_output_path),
                new_tier,
                new_ocr_mode,
                job_id,
            ),
        )
        updated = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        conn.commit()

    manager.notify_queue()
    return format_job_row(updated, redact_paths=not is_admin)


@app.post("/api/jobs/retry-failed")
async def api_retry_all_failed() -> dict[str, Any]:
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM jobs WHERE status = 'failed' ORDER BY id ASC"
        ).fetchall()
        retried_ids: list[int] = []
        for r in rows:
            if resolve_job_pdf_path(dict(r)) is not None:
                conn.execute(
                    """
                    UPDATE jobs
                    SET status = 'queued',
                        retry_count = retry_count + 1,
                        error_message = '',
                        progress_line = '已批量重新加入队列',
                        started_at = NULL,
                        finished_at = NULL,
                        duration_seconds = NULL
                    WHERE id = ?
                    """,
                    (r["id"],),
                )
                retried_ids.append(int(r["id"]))
        conn.commit()

    if retried_ids:
        manager.notify_queue()
    return {"retried_count": len(retried_ids), "retried_ids": retried_ids}


@app.post("/api/jobs/{job_id}/cancel")
async def api_cancel_job(job_id: int) -> dict[str, Any]:
    with get_db() as conn:
        row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="任务不存在")
        status = row["status"]

    if status in ("queued", "staged"):
        with get_db() as conn:
            conn.execute(
                """
                UPDATE jobs
                SET status = 'failed',
                    error_message = '任务已从队列取消',
                    progress_line = '',
                    finished_at = ?
                WHERE id = ? AND status IN ('queued', 'staged')
                """,
                (utc_now_iso(), job_id),
            )
            conn.commit()
        manager.broadcast({"type": "update", "ts": time.time()})
        return {"ok": True, "action": "cancelled_queued"}

    if status == "running":
        ok = await manager.cancel_running_job(job_id)
        if not ok:
            raise HTTPException(status_code=409, detail="任务状态已变更")
        return {"ok": True, "action": "terminating_running"}

    raise HTTPException(status_code=409, detail="仅等待中或转换中的任务可取消")


@app.delete("/api/jobs/{job_id}")
async def api_delete_job(
    job_id: int,
    request: Request,
    delete_md: bool = Query(default=False),
    delete_output_pdf: bool = Query(default=False),
) -> dict[str, Any]:
    if (delete_md or delete_output_pdf) and not is_admin_request(request):
        raise HTTPException(status_code=403, detail="输出目录已锁定，仅管理员可删除服务端输出文件")
    with get_db() as conn:
        row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="任务不存在")
        job = dict(row)
        if job["status"] == "running":
            raise HTTPException(status_code=409, detail="正在转换中的任务不可删除，请先取消")
        conn.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
        conn.commit()

    # Always clean internal cache/logs
    for path_key in ("source_path", "log_path"):
        raw_p = job.get(path_key)
        if raw_p:
            p = Path(raw_p)
            try:
                if _is_subpath(p, UPLOADS_DIR) or _is_subpath(p, LOGS_DIR):
                    p.unlink(missing_ok=True)
            except OSError:
                pass

    art_dir_str = job.get("artifact_dir") or ""
    if art_dir_str:
        art_p = Path(art_dir_str)
        try:
            if _is_subpath(art_p, ARTIFACTS_DIR) and art_p.is_dir():
                shutil.rmtree(art_p, ignore_errors=True)
        except OSError:
            pass

    deleted_md = False
    deleted_output_pdf = False

    if delete_md and job.get("output_path"):
        md_p = Path(os.path.normpath(job["output_path"]))
        try:
            if (
                not md_p.is_symlink()
                and md_p.suffix.lower() == ".md"
                and md_p.is_file()
                and _is_within_allowed_roots(md_p.resolve())
            ):
                md_p.unlink()
                deleted_md = True
        except OSError as exc:
            raise HTTPException(status_code=500, detail=f"记录已删，但删除 .md 失败：{exc}")

    if delete_output_pdf and job.get("output_pdf_path"):
        pdf_p = Path(os.path.normpath(job["output_pdf_path"]))
        try:
            if (
                not pdf_p.is_symlink()
                and pdf_p.suffix.lower() in SUPPORTED_EXTENSIONS
                and pdf_p.is_file()
                and _is_within_allowed_roots(pdf_p.resolve())
            ):
                pdf_p.unlink()
                deleted_output_pdf = True
        except OSError as exc:
            raise HTTPException(status_code=500, detail=f"记录已删，但删除输出目录原文件失败：{exc}")

    _pdf_render_locks.pop(job_id, None)
    manager.broadcast({"type": "update", "ts": time.time()})
    return {
        "ok": True,
        "deleted_id": job_id,
        "deleted_md": deleted_md,
        "deleted_output_pdf": deleted_output_pdf,
    }


@app.get("/api/jobs/{job_id}/log")
async def api_job_log(job_id: int, request: Request) -> dict[str, Any]:
    is_admin = is_admin_request(request)
    with get_db() as conn:
        row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="任务不存在")
        job = dict(row)

    content = ""
    log_path_str = job.get("log_path") or ""
    if log_path_str:
        lp = Path(log_path_str)
        if lp.is_file():
            try:
                raw = lp.read_bytes()
                if len(raw) > 256 * 1024:
                    content = "...[日志较长，仅展示末尾 256KB]...\n" + raw[-256 * 1024 :].decode(
                        "utf-8", errors="replace"
                    )
                else:
                    content = raw.decode("utf-8", errors="replace")
            except OSError:
                content = job.get("log_tail") or ""
    if not content:
        content = job.get("log_tail") or ""
    err_msg = job["error_message"]
    if not is_admin:
        orig_out = job.get("output_path") or ""
        orig_out_pdf = job.get("output_pdf_path") or ""
        extra_dirs = (job.get("output_dir") or "",)
        file_renames = {
            k: Path(k).name for k in (orig_out, orig_out_pdf) if k
        }
        content = redact_server_paths(content, extra_dirs=extra_dirs, file_renames=file_renames)
        err_msg = redact_server_paths(err_msg, extra_dirs=extra_dirs, file_renames=file_renames)
    return {
        "id": job_id,
        "filename": job["filename"],
        "status": job["status"],
        "error_message": err_msg,
        "log": content,
    }


@app.get("/api/jobs/{job_id}/download")
async def api_download_md(job_id: int, request: Request) -> FileResponse:
    is_admin = is_admin_request(request)
    with get_db() as conn:
        row = conn.execute("SELECT filename, output_path FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="任务不存在")
        out_path = Path(row["output_path"])

    if not out_path.is_file():
        shown = str(out_path) if is_admin else out_path.name
        raise HTTPException(status_code=404, detail=f"目标 Markdown 文件不存在：{shown}")

    encoded_name = urllib.parse.quote(out_path.name)
    return FileResponse(
        path=str(out_path),
        media_type="text/markdown; charset=utf-8",
        headers={
            "Content-Disposition": f"attachment; filename=\"output.md\"; filename*=UTF-8''{encoded_name}",
            "Content-Security-Policy": "default-src 'none'; sandbox",
        },
    )


@app.get("/api/jobs/{job_id}/pdf")
async def api_job_pdf(job_id: int) -> FileResponse:
    with get_db() as conn:
        row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="任务不存在")
        job = dict(row)

    src_path = resolve_job_pdf_path(job)
    if src_path is None:
        raise HTTPException(status_code=404, detail="源文件不存在或已清理")

    ext = src_path.suffix.lower()
    headers = {
        "Cache-Control": "private, max-age=300",
        "Content-Security-Policy": "default-src 'none'; sandbox",
    }
    if ext == ".pdf":
        media_type = "application/pdf"
    elif ext in SAFE_ASSET_EXTS:
        media_type = mimetypes.guess_type(src_path.name)[0] or "application/octet-stream"
    else:
        # Never serve uploaded HTML/MHTML/Office inline on app origin (prevents same-origin XSS)
        media_type = "application/octet-stream"
        encoded_name = urllib.parse.quote(job.get("filename") or src_path.name)
        headers["Content-Disposition"] = f"attachment; filename=\"source{ext}\"; filename*=UTF-8''{encoded_name}"

    return FileResponse(path=str(src_path), media_type=media_type, headers=headers)


@app.get("/api/jobs/{job_id}/assets/{asset_path:path}")
async def api_job_asset(job_id: int, asset_path: str) -> FileResponse:
    with get_db() as conn:
        row = conn.execute("SELECT artifact_dir FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="任务不存在")
        art_dir_str = row["artifact_dir"] or ""

    if not art_dir_str:
        raise HTTPException(status_code=404, detail="该任务无对照素材")
    art_root = Path(art_dir_str).resolve()
    target = (art_root / asset_path).resolve()
    if (
        not _is_subpath(target, art_root)
        or not target.is_file()
        or target.suffix.lower() not in SAFE_ASSET_EXTS
    ):
        raise HTTPException(status_code=404, detail="素材不存在")
    mime, _ = mimetypes.guess_type(target.name)
    return FileResponse(
        path=str(target),
        media_type=mime or "application/octet-stream",
        headers={"Content-Security-Policy": "default-src 'none'; sandbox"},
    )


@app.get("/api/jobs/{job_id}/pdf-page/{page_idx}")
async def api_job_pdf_page(job_id: int, page_idx: int) -> Response:
    if page_idx < 0:
        raise HTTPException(status_code=400, detail="页码无效")
    with get_db() as conn:
        row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="任务不存在")
        job = dict(row)

    art_dir_str = (job.get("artifact_dir") or "").strip()
    derived_pdf = (
        Path(art_dir_str) / "_derived.pdf"
        if art_dir_str and (Path(art_dir_str) / "_derived.pdf").is_file()
        else None
    )

    src_path = resolve_job_pdf_path(job)
    if derived_pdf is None and src_path is None:
        raise HTTPException(status_code=404, detail="源文件不存在或已清理")

    ext = (src_path.suffix if src_path else Path(job.get("filename") or "").suffix).lower()
    if derived_pdf is None:
        if ext not in TIERED_EXTENSIONS:
            raise HTTPException(status_code=400, detail="该文档格式无原页图片预览")
        if ext in IMAGE_EXTENSIONS and page_idx != 0:
            raise HTTPException(status_code=404, detail="图片文件仅包含第 1 页")

    cache_file = (
        Path(art_dir_str) / "pdf_pages" / f"page_{page_idx}.webp"
        if art_dir_str and Path(art_dir_str).is_dir()
        else None
    )

    lock = _pdf_render_locks.setdefault(job_id, asyncio.Lock())
    try:
        async with lock:
            if derived_pdf is not None:
                data = await asyncio.to_thread(render_pdf_page_webp, derived_pdf, page_idx, cache_file)
            elif ext in IMAGE_EXTENSIONS and src_path is not None:
                data = await asyncio.to_thread(render_image_page_webp, src_path, cache_file)
            else:
                assert src_path is not None
                data = await asyncio.to_thread(render_pdf_page_webp, src_path, page_idx, cache_file)
    except IndexError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"渲染页面失败：{exc}")

    return Response(
        content=data,
        media_type="image/webp",
        headers={
            "Cache-Control": "private, max-age=3600",
            "Content-Security-Policy": "default-src 'none'; sandbox",
        },
    )


@app.get("/api/jobs/{job_id}/compare")
async def api_compare_job(job_id: int, request: Request) -> dict[str, Any]:
    is_admin = is_admin_request(request)
    with get_db() as conn:
        row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="任务不存在")
        job = dict(row)

    src_path = resolve_job_pdf_path(job)
    art_dir_str = job.get("artifact_dir") or ""
    derived_pdf = (
        Path(art_dir_str) / "_derived.pdf"
        if art_dir_str and (Path(art_dir_str) / "_derived.pdf").is_file()
        else None
    )
    file_ext = Path(job["filename"]).suffix.lower() or (src_path.suffix.lower() if src_path else ".pdf")
    source_kind = source_kind_for_ext(file_ext)
    is_visual = source_kind in ("pdf", "image")
    has_source = src_path is not None
    has_visual_pages = bool((is_visual and has_source) or derived_pdf is not None)

    pages: list[dict[str, Any]] = []
    layout_sizes: dict[int, tuple[float, float]] = {}
    if art_dir_str:
        pages, layout_sizes = normalize_structured_pages(job_id, Path(art_dir_str))

    pdf_pages: list[dict[str, Any]] = []
    if has_visual_pages:
        if layout_sizes and len(layout_sizes) >= len(pages):
            for idx in sorted(layout_sizes.keys()):
                w, h = layout_sizes[idx]
                pdf_pages.append({"page_idx": idx, "width_pt": w, "height_pt": h})
        elif derived_pdf is not None:
            try:
                pdf_pages = await asyncio.to_thread(read_pdf_page_sizes, derived_pdf)
            except Exception:
                pdf_pages = [
                    {"page_idx": p["page_idx"], "width_pt": 612.0, "height_pt": 792.0}
                    for p in pages
                ]
        elif source_kind == "image" and src_path is not None:
            try:
                pdf_pages = await asyncio.to_thread(read_image_page_sizes, src_path)
            except Exception:
                pdf_pages = [{"page_idx": 0, "width_pt": 600.0, "height_pt": 800.0}]
        elif src_path is not None:
            try:
                pdf_pages = await asyncio.to_thread(read_pdf_page_sizes, src_path)
            except Exception:
                pdf_pages = [
                    {"page_idx": p["page_idx"], "width_pt": 612.0, "height_pt": 792.0}
                    for p in pages
                ]

    md_content = ""
    md_size = 0
    md_truncated = False
    md_exists = False
    out_path = Path(job["output_path"])
    if out_path.is_file():
        md_exists = True
        md_size = out_path.stat().st_size
        md_truncated = md_size > MAX_PREVIEW_BYTES
        with out_path.open("rb") as fp:
            md_content = fp.read(MAX_PREVIEW_BYTES).decode("utf-8", errors="replace")

    out_pdf_raw = job.get("output_pdf_path") or ""
    return {
        "id": job_id,
        "filename": job["filename"],
        "file_ext": file_ext,
        "source_kind": source_kind,
        "output_path": str(out_path) if is_admin else out_path.name,
        "output_pdf_path": out_pdf_raw if is_admin else (Path(out_pdf_raw).name if out_pdf_raw else ""),
        "output_size": md_size,
        "md_exists": md_exists,
        "finished_at": job.get("finished_at") or "",
        "has_pdf": has_visual_pages,
        "has_visual_pages": has_visual_pages,
        "pdf_url": f"/api/jobs/{job_id}/pdf" if has_source else "",
        "pdf_pages": pdf_pages,
        "has_blocks": len(pages) > 0,
        "pages": pages,
        "markdown": md_content,
        "markdown_truncated": md_truncated,
    }


@app.get("/api/jobs/{job_id}/preview")
async def api_preview_md(job_id: int, request: Request) -> dict[str, Any]:
    is_admin = is_admin_request(request)
    with get_db() as conn:
        row = conn.execute("SELECT filename, output_path FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="任务不存在")
        out_path = Path(row["output_path"])

    if not out_path.is_file():
        shown = str(out_path) if is_admin else out_path.name
        raise HTTPException(status_code=404, detail=f"目标 Markdown 文件不存在：{shown}")

    size = out_path.stat().st_size
    truncated = size > MAX_PREVIEW_BYTES
    with out_path.open("rb") as fp:
        raw = fp.read(MAX_PREVIEW_BYTES)
    content = raw.decode("utf-8", errors="replace")
    return {
        "id": job_id,
        "filename": out_path.name,
        "output_path": str(out_path) if is_admin else out_path.name,
        "size": size,
        "truncated": truncated,
        "content": content,
    }


@app.get("/api/events")
async def api_events(request: Request) -> StreamingResponse:
    if len(manager.subscribers) >= MAX_SSE_SUBSCRIBERS:
        raise HTTPException(status_code=503, detail="实时连接数已达上限，请稍后重试")
    q = manager.subscribe()

    async def event_stream():
        try:
            yield f"data: {json.dumps({'type': 'connected', 'ts': time.time()})}\n\n"
            while not manager.stop_requested:
                if await request.is_disconnected():
                    break
                try:
                    payload = await asyncio.wait_for(q.get(), timeout=15.0)
                    if payload.get("type") == "shutdown":
                        break
                    yield f"data: {json.dumps(payload)}\n\n"
                except asyncio.TimeoutError:
                    if manager.stop_requested:
                        break
                    yield ": ping\n\n"
        finally:
            manager.unsubscribe(q)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


def main() -> None:
    is_loopback = HOST in {"127.0.0.1", "localhost", "::1"}
    allow_no_auth = os.environ.get("MINERU_ALLOW_NO_AUTH", "").strip() in {"1", "true", "yes"}
    if not is_loopback and not AUTH_ENABLED and not ADMIN_LOCK_ENABLED and not allow_no_auth:
        raise RuntimeError(
            f"安全限制：监听非本机地址 ({HOST}) 时必须设置 MINERU_ADMIN_PASSWORD（锁定服务端目录）或 MINERU_WEB_PASSWORD（整站访问密码）。"
        )
    uvicorn.run(
        app,
        host=HOST,
        port=PORT,
        log_level="info",
        access_log=True,
        timeout_graceful_shutdown=2,
    )


if __name__ == "__main__":
    main()
