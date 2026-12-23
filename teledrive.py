from __future__ import annotations

import argparse
import asyncio
import binascii
import concurrent.futures
import contextlib
import copy
import errno
import hashlib
import hmac
import json
import logging
import mimetypes
import os
import re
import secrets
import shutil
import signal
import struct
import sys
import tempfile
import threading
import time
import traceback
import uuid
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as pkg_version
from collections import deque
from datetime import datetime, timezone
from http.cookiejar import CookieJar
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPCookieProcessor, Request, build_opener

try:
    import fcntl
except ImportError:
    fcntl = None

from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Tuple

APP_NAME = "TeleDrive"
APP_VERSION = "1.5.1"
BUILD_STAMP = "2026-12-15T19:20+05:30"

try:
    from flask import (
        Flask,
        Response,
        jsonify,
        redirect,
        render_template_string,
        request,
        session,
        stream_with_context,
    )
except ModuleNotFoundError:
    sys.stderr.write("Flask is missing. Run: pip install flask telethon cryptography\n")
    raise

try:
    from telethon import TelegramClient, errors, functions, types
    from telethon.sessions import StringSession
except ModuleNotFoundError:
    sys.stderr.write("Telethon is missing. Run: pip install flask telethon cryptography\n")
    raise

try:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.exceptions import InvalidTag
    CRYPTO_AVAILABLE = True
except ModuleNotFoundError:
    AESGCM = None
    InvalidTag = Exception
    CRYPTO_AVAILABLE = False

log = logging.getLogger("teledrive")

def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        sys.stderr.write(f"[config] {name}={raw!r} is not an integer, using {default}\n")
        return default

def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")

class Config:
    app_name = APP_NAME
    version = APP_VERSION
    build_stamp = BUILD_STAMP

    tg_api_id_raw = ""
    tg_api_hash = ""
    telegram_source = "none"
    telegram_env_locked = False
    _instance: Dict[str, Any] = {}

    data_dir = os.path.abspath(os.environ.get("TELEDRIVE_DATA", "data"))
    host = os.environ.get("TELEDRIVE_HOST", "127.0.0.1")
    port = _env_int("TELEDRIVE_PORT", 5000)
    debug = _env_bool("TELEDRIVE_DEBUG", False)
    cookie_secure = _env_bool("TELEDRIVE_COOKIE_SECURE", False)

    max_upload_bytes = _env_int("TELEDRIVE_MAX_UPLOAD", 4 * 1024 * 1024 * 1024)

    upload_part_kb = _env_int("TELEDRIVE_PART_KB", 512)
    upload_concurrency = max(1, _env_int("TELEDRIVE_UPLOAD_CONCURRENCY", 2))
    download_request_size = 512 * 1024
    crypto_chunk_size = 4 * 1024 * 1024

    flood_max_wait = _env_int("TELEDRIVE_FLOOD_MAX_WAIT", 120)

    session_lifetime = _env_int("TELEDRIVE_SESSION_HOURS", 24 * 7) * 3600
    login_rate_limit = 10
    login_rate_window = 300
    api_rate_limit = 600
    api_rate_window = 60

    telegram_configured = False

    @classmethod
    def instance_path(cls) -> str:
        return os.path.join(cls.data_dir, "instance.json")

    @classmethod
    def load_instance(cls) -> None:
        try:
            with open(cls.instance_path(), "r", encoding="utf-8") as fh:
                data = json.load(fh)
            cls._instance = data if isinstance(data, dict) else {}
        except (FileNotFoundError, json.JSONDecodeError, OSError, UnicodeDecodeError):
            cls._instance = {}
        cls.refresh()

    @classmethod
    def refresh(cls) -> None:
        env_id = os.environ.get("TG_API_ID", "").strip()
        env_hash = os.environ.get("TG_API_HASH", "").strip()
        stored_id = str(cls._instance.get("api_id") or "").strip()
        stored_hash = str(cls._instance.get("api_hash") or "").strip()
        cls.tg_api_id_raw = env_id or stored_id
        cls.tg_api_hash = env_hash or stored_hash
        cls.telegram_env_locked = bool(env_id or env_hash)
        cls.telegram_configured = bool(cls.tg_api_id_raw and cls.tg_api_hash)
        cls.telegram_source = (
            "env" if cls.telegram_env_locked
            else ("web" if (stored_id or stored_hash) else "none")
        )

    @classmethod
    def save_credentials(cls, api_id: Any, api_hash: str) -> None:
        if cls.telegram_env_locked:
            raise AppError(
                "This server takes the API credentials from environment variables; "
                "the web form is read-only. Unset TG_API_ID and TG_API_HASH to edit them here.",
                409, "config",
            )
        raw_id = re.sub(r"\D", "", str(api_id or ""))
        if not raw_id:
            raise AppError("API ID is required and must be numeric.")
        if not raw_id.isdigit() or not (1 <= int(raw_id) <= 2_147_483_647):
            raise AppError("API ID must be a positive integer (the value from my.telegram.org).")
        api_hash = (api_hash or "").strip()
        if not api_hash:
            raise AppError("API Hash is required.")
        if not re.fullmatch(r"[0-9a-fA-F]{32}", api_hash):
            raise AppError("API Hash must be exactly 32 hexadecimal characters.")
        cls._instance["api_id"] = int(raw_id)
        cls._instance["api_hash"] = api_hash.lower()
        cls._instance["updated"] = now_ts()
        ensure_dir(cls.data_dir, 0o700)
        write_private(cls.instance_path(), json.dumps(cls._instance, indent=1, sort_keys=True))
        cls.refresh()

    @classmethod
    def clear_credentials(cls) -> None:
        if cls.telegram_env_locked:
            raise AppError("Credentials come from environment variables and cannot be cleared here.", 409, "config")
        cls._instance.pop("api_id", None)
        cls._instance.pop("api_hash", None)
        cls._instance["updated"] = now_ts()
        write_private(cls.instance_path(), json.dumps(cls._instance, indent=1, sort_keys=True))
        cls.refresh()

    @classmethod
    def tg_api_id(cls) -> Optional[int]:
        try:
            return int(cls.tg_api_id_raw)
        except (TypeError, ValueError):
            return None

    @classmethod
    def hash_hint(cls) -> str:
        value = cls.tg_api_hash or ""
        if not value:
            return ""
        if len(value) <= 8:
            return "set"
        return f"{value[:4]}\u2026{value[-4:]}"

    @classmethod
    def telegram_error(cls) -> Optional[str]:
        if not cls.tg_api_id_raw and not cls.tg_api_hash:
            return ("Telegram API credentials are missing. Enter your API ID and API Hash in "
                    "Settings \u2192 Telegram API, or set TG_API_ID and TG_API_HASH.")
        if not cls.tg_api_id_raw:
            return "The Telegram API ID is missing."
        if not cls.tg_api_hash:
            return "The Telegram API Hash is missing."
        if cls.tg_api_id() is None:
            return "The Telegram API ID is not an integer."
        return None

CFG = Config()
CFG.load_instance()

def now_ts() -> int:
    return int(time.time())

def iso(ts: Optional[int] = None) -> str:
    dt = datetime.fromtimestamp(ts if ts is not None else now_ts(), tz=timezone.utc)
    return dt.isoformat().replace("+00:00", "Z")

def human_bytes(n: Any) -> str:
    try:
        n = float(n)
    except (TypeError, ValueError):
        return "0 B"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.2f} {unit}"
        n /= 1024
    return f"{n:.2f} TB"

def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex}"

def clamp_int(value: Any, low: int, high: int, default: int) -> int:
    try:
        v = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, v))

def ensure_dir(path: str, mode: int = 0o700) -> str:
    os.makedirs(path, exist_ok=True)
    try:
        os.chmod(path, mode)
    except OSError:
        pass
    return path

def safe_fsync(fh) -> None:
    global _FSYNC_WARNED
    try:
        os.fsync(fh.fileno())
    except OSError as exc:
        if not _FSYNC_WARNED:
            _FSYNC_WARNED = True
            log.warning("fsync is not supported here (%s); writes are not forced to disk", exc)

_FSYNC_WARNED = False

def write_private(path: str, data: str) -> None:
    tmp = f"{path}.tmp-{os.getpid()}-{threading.get_ident()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(data)
            fh.flush()
            safe_fsync(fh)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    os.replace(tmp, path)

def read_private(path: str) -> Optional[str]:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return fh.read()
    except (FileNotFoundError, OSError, UnicodeDecodeError):
        return None

class AppError(Exception):
    def __init__(self, message: str, status: int = 400, code: str = "error"):
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code

class WebAppFetcher:
    """
    Unofficial automation of my.telegram.org, the same flow the public
    "Apis-Telegram" script uses: log in to the web portal with the account's
    phone number and the code Telegram sends to the app, then read the
    api_id / api_hash that the portal shows. If the account has no application
    yet, the creation form is submitted once and the pair is read afterwards.

    Nothing is generated here. Telegram owns the pair; this only fetches what
    my.telegram.org already has, so it fails for accounts Telegram refuses
    (too many tries, portal changes) and the manual steps stay as fallback.
    """

    BASE = "https://my.telegram.org"
    UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
    TTL = 600
    RE_API_ID = re.compile(r"App\s+api_id.{0,400}?(\d{4,12})(?![0-9])", re.I | re.S)
    RE_API_HASH = re.compile(r"App\s+api_hash.{0,400}?([0-9a-fA-F]{32})(?![0-9a-fA-F])", re.I | re.S)
    RE_HIDDEN_HASH = re.compile(r'name="hash"[^>]*value="([^"]+)"', re.I)
    RE_CREATE_FORM = re.compile(r'name="app_title"', re.I)

    COOLDOWN = 5 * 60

    def __init__(self):
        self._sessions: Dict[str, Dict[str, Any]] = {}
        self._cooldowns: Dict[str, float] = {}
        self._lock = threading.Lock()

    def _check_cooldown(self, phone: str) -> None:
        with self._lock:
            until = self._cooldowns.get(phone, 0.0)
        if until > time.monotonic():
            minutes = max(1, int((until - time.monotonic()) / 60) + 1)
            raise AppError(
                f"Please wait about {minutes} minute(s) before trying again, "
                "or use \u201cEnter manually\u201d.",
                429, "web",
            )

    def _mark_blocked(self, phone: str) -> None:
        with self._lock:
            self._cooldowns[phone] = time.monotonic() + self.COOLDOWN

    def _session(self, uid: str) -> Dict[str, Any]:
        with self._lock:
            entry = self._sessions.get(uid)
            if not entry:
                raise AppError("Start again with your phone number.", 409, "web")
            if time.monotonic() > entry["expires"]:
                self._sessions.pop(uid, None)
                raise AppError("This setup attempt expired. Start again with your phone number.", 409, "web")
            return entry

    def drop(self, uid: str) -> None:
        with self._lock:
            self._sessions.pop(uid, None)

    def _open(self, opener, path: str, data: Optional[Dict[str, str]] = None,
              referer: Optional[str] = None, ajax: bool = False) -> str:
        headers = {
            "User-Agent": self.UA,
            "Accept-Language": "en-US,en;q=0.9",
            "Referer": referer or (self.BASE + "/auth"),
        }
        if ajax:
            headers["X-Requested-With"] = "XMLHttpRequest"
            headers["Accept"] = "application/json, text/javascript, */*; q=0.01"
        else:
            headers["Accept"] = "text/html,application/xhtml+xml,*/*;q=0.8"
        payload = None
        if data is not None:
            payload = urlencode(data).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded; charset=UTF-8"
        request = Request(self.BASE + path, data=payload, headers=headers)
        try:
            with opener.open(request, timeout=30) as response:
                return response.read().decode("utf-8", "replace")
        except HTTPError as exc:
            body = ""
            try:
                body = exc.read().decode("utf-8", "replace")
            except Exception:
                pass
            text = self.error_text(body)
            low = text.lower()
            if "too many tries" in low:
                raise AppError(
                    "Telegram is blocking new login attempts from this address for a while. "
                    "Try a different network (Wi-Fi or mobile data), or open my.telegram.org on "
                    "another device and paste the pair under \u201cEnter manually\u201d.", 429, "web"
                )
            if "flood" in low:
                raise AppError("Telegram is rate-limiting this address. Try again later.", 429, "web")
            if exc.code in (401, 403):
                raise AppError(
                    "my.telegram.org refused the login. Check the phone number and the code, "
                    "or use the manual path below.", 403, "web"
                )
            raise AppError(
                "my.telegram.org refused the request" + (f": {text}" if text else f" (HTTP {exc.code})"),
                502, "web"
            )
        except URLError as exc:
            raise AppError(
                f"Cannot reach my.telegram.org from this server ({exc.reason}). "
                "Use the manual steps below.", 502, "web"
            )
        except OSError as exc:
            raise AppError(f"Network error talking to my.telegram.org: {exc}", 502, "web")

    @staticmethod
    def error_text(body: str) -> str:
        body = (body or "").strip()
        if not body:
            return ""
        try:
            payload = json.loads(body)
        except ValueError:
            return re.sub(r"<[^>]+>", " ", body)[:200].strip()
        if isinstance(payload, dict):
            for key in ("text", "error", "message", "description"):
                value = payload.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()[:200]
        return ""

    def start(self, uid: str, phone: str) -> Dict[str, Any]:
        phone = (phone or "").strip().replace(" ", "")
        if not re.fullmatch(r"\+[1-9]\d{6,15}", phone):
            raise AppError("Use the international format, e.g. +919812345678.")
        self._check_cooldown(phone)
        opener = build_opener(HTTPCookieProcessor(CookieJar()))
        try:
            body = self._open(opener, "/auth/send_password", {"phone": phone}, ajax=True)
        except AppError as exc:
            if exc.status == 429:
                self._mark_blocked(phone)
            raise
        if "too many tries" in body.lower():
            raise AppError("Telegram says: too many tries. Wait a few hours and try again.", 429, "web")
        try:
            payload = json.loads(body)
        except ValueError:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        random_hash = payload.get("random_hash")
        if not random_hash:
            text = self.error_text(body)
            if "too many tries" in text.lower():
                self._mark_blocked(phone)
                raise AppError(
                    "Telegram is blocking new login attempts from this address for a while. "
                    "Try a different network (Wi-Fi or mobile data), or open my.telegram.org on "
                    "another device and paste the pair under \u201cEnter manually\u201d.", 429, "web"
                )
            raise AppError(
                "my.telegram.org did not accept that number"
                + (f": {text}" if text else ". Check the country code and try again."),
                502, "web"
            )
        with self._lock:
            self._sessions[uid] = {
                "opener": opener,
                "phone": phone,
                "random_hash": random_hash,
                "step": "code",
                "expires": time.monotonic() + self.TTL,
            }
        masked = phone[:3] + "\u2022" * max(0, len(phone) - 5) + phone[-2:]
        return {"step": "code", "phone": masked}

    def verify(self, uid: str, code: str) -> Dict[str, Any]:
        entry = self._session(uid)
        code = re.sub(r"\s+", "", code or "")
        if not code:
            raise AppError("Enter the code Telegram sent you.")
        try:
            body = self._open(
                entry["opener"], "/auth/login",
                {"phone": entry["phone"], "random_hash": entry["random_hash"], "password": code},
                ajax=True,
            )
        except AppError as exc:
            if exc.status == 429:
                self._mark_blocked(entry["phone"])
            raise
        if "too many tries" in body.lower():
            self._mark_blocked(entry["phone"])
            self.drop(uid)
            raise AppError(
                "Telegram is blocking new attempts from this address. Wait a few hours and try again.",
                429, "web",
            )
        page = self._open(entry["opener"], "/apps", referer=self.BASE + "/apps")
        pair = self.parse_credentials(page)
        created = False
        if pair is None:
            form = self.parse_create_form(page)
            if form is None:
                self.drop(uid)
                raise AppError(
                    "That code was not accepted, or the page changed. Check the code and try again, "
                    "or use the manual steps below.", 403, "web"
                )
            self._open(entry["opener"], "/apps", form, referer=self.BASE + "/apps")
            page = self._open(entry["opener"], "/apps", referer=self.BASE + "/apps")
            pair = self.parse_credentials(page)
            created = True
            if pair is None:
                self.drop(uid)
                raise AppError(
                    "Telegram did not show the new application. Open my.telegram.org yourself and copy "
                    "the pair into the manual fields below.", 502, "web"
                )
        self.drop(uid)
        api_id, api_hash = pair
        CFG.save_credentials(api_id, api_hash)
        TG.drop_clients()
        return {"configured": True, "api_id": int(api_id), "created": created}

    @classmethod
    def parse_credentials(cls, html: str) -> Optional[Tuple[str, str]]:
        if not html:
            return None
        api_id = cls.RE_API_ID.search(html)
        api_hash = cls.RE_API_HASH.search(html)
        if not api_id or not api_hash:
            return None
        value = api_id.group(1)
        if not value.isdigit():
            return None
        return value, api_hash.group(1).lower()

    @classmethod
    def parse_create_form(cls, html: str) -> Optional[Dict[str, str]]:
        if not html or not cls.RE_CREATE_FORM.search(html):
            return None
        form = {
            "app_title": "TeleDrive",
            "app_shortname": "teledrive",
            "app_url": "",
            "app_platform": "other",
            "app_desc": "Personal cloud drive",
        }
        hidden = cls.RE_HIDDEN_HASH.search(html)
        if hidden:
            form["hash"] = hidden.group(1)
        return form


WEBFETCH = WebAppFetcher()


class ErrorLog:
    def __init__(self, size: int = 40):
        self._items: deque = deque(maxlen=size)
        self._lock = threading.Lock()
        self._seq = 0

    def add(self, path: str, method: str, exc: BaseException, trace: str,
            uid: Optional[str] = None) -> str:
        with self._lock:
            self._seq += 1
            error_id = f"E{self._seq:04d}"
            self._items.appendleft({
                "id": error_id,
                "ts": now_ts(),
                "method": method,
                "path": path,
                "type": type(exc).__name__,
                "message": str(exc)[:500],
                "traceback": trace[-4000:],
                "uid": uid,
            })
            return error_id

    def snapshot(self, limit: int = 20) -> List[Dict[str, Any]]:
        with self._lock:
            return list(self._items)[:limit]

    def clear(self) -> None:
        with self._lock:
            self._items.clear()


ERRORS = ErrorLog()


class JSONStorageManager:
    def __init__(self, root: str):
        self.root = ensure_dir(os.path.abspath(root), 0o700)
        self.lock_dir = ensure_dir(os.path.join(self.root, ".locks"), 0o700)
        self.temp_dir = ensure_dir(os.path.join(self.root, "temp"), 0o700)
        self.backup_dir = ensure_dir(os.path.join(self.root, "backups"), 0o700)
        self.cache_dir = ensure_dir(os.path.join(self.root, "cache"), 0o700)
        self.user_root = ensure_dir(os.path.join(self.root, "users"), 0o700)
        self._thread_locks: Dict[str, threading.RLock] = {}
        self._thread_locks_guard = threading.Lock()
        self._flock_ok = fcntl is not None
        self._flock_warned = False

    def user_dir(self, uid: str) -> str:
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", uid)
        return ensure_dir(os.path.join(self.user_root, safe), 0o700)

    def user_path(self, uid: str, name: str) -> str:
        return os.path.join(self.user_dir(uid), name)

    def session_path(self, uid: str) -> str:
        return self.user_path(uid, "telegram.session")

    def _thread_lock(self, path: str) -> threading.RLock:
        with self._thread_locks_guard:
            lk = self._thread_locks.get(path)
            if lk is None:
                lk = threading.RLock()
                self._thread_locks[path] = lk
            return lk

    def _flock_path(self, path: str) -> str:
        digest = hashlib.sha1(path.encode("utf-8")).hexdigest()[:20]
        return os.path.join(self.lock_dir, digest + ".lock")

    FLOCK_UNSUPPORTED = frozenset({
        errno.ENOSYS, errno.EOPNOTSUPP, getattr(errno, "ENOTSUP", errno.EOPNOTSUPP),
        errno.EINVAL, errno.ENOLCK,
    })

    @contextlib.contextmanager
    def _locked(self, path: str, exclusive: bool):
        fd = None
        if self._flock_ok:
            try:
                fd = os.open(self._flock_path(path), os.O_RDWR | os.O_CREAT, 0o600)
                fcntl.flock(fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
            except OSError as exc:
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                    fd = None
                if exc.errno in self.FLOCK_UNSUPPORTED:
                    self._flock_ok = False
                    if not self._flock_warned:
                        self._flock_warned = True
                        log.warning(
                            "flock is not available on this filesystem (%s); "
                            "falling back to in-process locking only", exc
                        )
                else:
                    raise
        try:
            yield
        finally:
            if fd is not None:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
                try:
                    os.close(fd)
                except OSError:
                    pass

    def _quarantine(self, path: str) -> None:
        try:
            target = f"{path}.corrupt-{now_ts()}"
            os.replace(path, target)
            log.error("quarantined corrupt json %s -> %s", path, target)
        except OSError:
            pass

    def _load_raw(self, path: str) -> Any:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)

    def _load_ex(self, path: str, default: Any) -> Tuple[Any, bool]:
        """(document, healthy). healthy is False when nothing could be read."""
        for candidate in (path, path + ".bak"):
            if not os.path.exists(candidate):
                continue
            try:
                return self._load_raw(candidate), True
            except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
                if candidate == path:
                    self._quarantine(path)
                else:
                    log.error("backup json %s is unreadable too", candidate)
            except OSError as exc:
                log.error("cannot read %s: %s", candidate, exc)
                break
        return copy.deepcopy(default), False

    def _load(self, path: str, default: Any) -> Any:
        return self._load_ex(path, default)[0]

    def _save(self, path: str, data: Any, keep_backup: bool = True) -> None:
        ensure_dir(os.path.dirname(path) or ".", 0o700)
        tmp = f"{path}.tmp-{os.getpid()}-{threading.get_ident()}"
        payload = json.dumps(data, ensure_ascii=False, indent=1, sort_keys=False)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                safe_fsync(fh)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        if keep_backup and os.path.exists(path):
            try:
                shutil.copyfile(path, path + ".bak")
            except OSError:
                pass
        os.replace(tmp, path)

    def snapshot(self, path: str, label: str = "") -> Optional[str]:
        if not os.path.exists(path):
            return None
        stamp = datetime.now(tz=timezone.utc).strftime("%Y%m%d-%H%M%S")
        base = os.path.basename(path).replace(".json", "")
        target = os.path.join(self.backup_dir, f"{base}-{label or 'snap'}-{stamp}.json")
        try:
            shutil.copyfile(path, target)
            os.chmod(target, 0o600)
            return target
        except OSError:
            return None

    def read(self, path: str, default: Any) -> Any:
        return self.read_checked(path, default)[0]

    def read_checked(self, path: str, default: Any) -> Tuple[Any, bool]:
        with self._thread_lock(path):
            with self._locked(path, exclusive=False):
                return self._load_ex(path, default)

    def update(self, path: str, default: Any, mutator: Callable[[Any], None],
               backup_label: str = "") -> Any:
        with self._thread_lock(path):
            with self._locked(path, exclusive=True):
                data = self._load(path, default)
                mutator(data)
                if backup_label:
                    self.snapshot(path, backup_label)
                self._save(path, data)
                return data

    def write(self, path: str, data: Any) -> None:
        with self._thread_lock(path):
            with self._locked(path, exclusive=True):
                self._save(path, data)

STORAGE = JSONStorageManager(CFG.data_dir)
tempfile.tempdir = STORAGE.temp_dir

DOC_USERS = os.path.join(STORAGE.root, "users.json")

USER_DOCS = {
    "profile": ("profile.json", dict),
    "files": ("files.json", dict),
    "folders": ("folders.json", dict),
    "settings": ("settings.json", dict),
    "trash": ("trash.json", dict),
    "favorites": ("favorites.json", dict),
    "activity": ("activity.json", dict),
    "uploads": ("uploads.json", dict),
}

def user_doc_default(kind: str) -> Dict[str, Any]:
    return {
        "profile": {},
        "files": {"files": {}},
        "folders": {"folders": {}},
        "settings": {},
        "trash": {"files": {}, "folders": {}},
        "favorites": {"files": []},
        "activity": {"events": []},
        "uploads": {"jobs": {}},
    }[kind]

class UserStore:
    def __init__(self, uid: str):
        self.uid = uid

    def path(self, kind: str) -> str:
        return STORAGE.user_path(self.uid, USER_DOCS[kind][0])

    def read(self, kind: str) -> Dict[str, Any]:
        return STORAGE.read(self.path(kind), user_doc_default(kind))

    def update(self, kind: str, mutator: Callable[[Dict[str, Any]], None],
               backup_label: str = "") -> Dict[str, Any]:
        return STORAGE.update(self.path(kind), user_doc_default(kind), mutator, backup_label)

    def settings(self) -> Dict[str, Any]:
        return self.read("settings")

    def patch_settings(self, patch: Dict[str, Any]) -> Dict[str, Any]:
        def mutator(doc: Dict[str, Any]) -> None:
            doc.update(patch)

        return self.update("settings", mutator)

    def files(self) -> Dict[str, Dict[str, Any]]:
        return self.read("files").get("files", {}) or {}

    def folders(self) -> Dict[str, Dict[str, Any]]:
        return self.read("folders").get("folders", {}) or {}

    def trash(self) -> Dict[str, Any]:
        doc = self.read("trash")
        doc.setdefault("files", {})
        doc.setdefault("folders", {})
        return doc

    def favorites(self) -> List[str]:
        return list(self.read("favorites").get("files", []) or [])

    def log_event(self, kind: str, message: str, extra: Optional[Dict[str, Any]] = None) -> None:
        event = {"ts": now_ts(), "type": kind, "message": message}
        if extra:
            event.update(extra)

        def mutator(doc: Dict[str, Any]) -> None:
            events = doc.setdefault("events", [])
            events.insert(0, event)
            del events[600:]

        try:
            self.update("activity", mutator)
        except OSError:
            log.warning("activity log write failed for %s", self.uid)

class SecurityManager:
    PBKDF2_ROUNDS = 240_000

    def __init__(self) -> None:
        self._hits: Dict[str, deque] = {}
        self._hits_lock = threading.Lock()

    def hash_password(self, password: str) -> str:
        salt = secrets.token_bytes(16)
        digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, self.PBKDF2_ROUNDS)
        return "pbkdf2_sha256${}${}${}".format(
            self.PBKDF2_ROUNDS, salt.hex(), digest.hex()
        )

    def verify_password(self, stored: str, password: str) -> bool:
        try:
            algo, rounds, salt_hex, digest_hex = stored.split("$", 3)
            if algo != "pbkdf2_sha256":
                return False
            rounds_i = int(rounds)
            salt = binascii.unhexlify(salt_hex)
            expected = binascii.unhexlify(digest_hex)
        except (ValueError, binascii.Error):
            return False
        candidate = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, rounds_i)
        return hmac.compare_digest(candidate, expected)

    def allow(self, key: str, limit: int, window: int) -> bool:
        now = time.monotonic()
        with self._hits_lock:
            bucket = self._hits.get(key)
            if bucket is None:
                bucket = deque()
                self._hits[key] = bucket
            cutoff = now - window
            while bucket and bucket[0] < cutoff:
                bucket.popleft()
            if len(bucket) >= limit:
                return False
            bucket.append(now)
            if len(self._hits) > 4096:
                for k in [k for k, v in self._hits.items() if not v][:1024]:
                    self._hits.pop(k, None)
            return True

    _BAD_NAME = re.compile(r"[\x00-\x1f\x7f/\\]")

    def safe_name(self, name: str, fallback: str = "untitled") -> str:
        name = self._BAD_NAME.sub("_", (name or "").strip())
        name = name.replace("\u202e", "")
        name = re.sub(r"\.{2,}", ".", name)
        name = re.sub(r"\s+", " ", name).strip(" .")
        if not name:
            name = fallback
        if len(name) > 200:
            stem, dot, ext = name.rpartition(".")
            if dot and len(ext) <= 12:
                name = stem[: 200 - len(ext) - 1] + "." + ext
            else:
                name = name[:200]
        return name

    @staticmethod
    def within(base: str, candidate: str) -> bool:
        base_abs = os.path.abspath(base)
        cand_abs = os.path.abspath(candidate)
        return cand_abs == base_abs or cand_abs.startswith(base_abs + os.sep)

    @staticmethod
    def new_token() -> str:
        return secrets.token_urlsafe(32)

    @staticmethod
    def same(a: str, b: str) -> bool:
        return hmac.compare_digest(a or "", b or "")

SECURITY = SecurityManager()

def load_secret_key() -> str:
    env = os.environ.get("TELEDRIVE_SECRET", "").strip()
    if env:
        return env
    path = os.path.join(STORAGE.root, "secret.key")
    existing = read_private(path)
    if existing and len(existing.strip()) >= 32:
        return existing.strip()
    key = secrets.token_hex(32)
    write_private(path, key)
    log.warning("generated a new Flask secret key at %s (set TELEDRIVE_SECRET to pin it)", path)
    return key

class AuthManager:
    def __init__(self, storage: JSONStorageManager, security: SecurityManager):
        self.storage = storage
        self.security = security

    def _read(self) -> Dict[str, Any]:
        doc = self.storage.read(DOC_USERS, {"users": {}})
        doc.setdefault("users", {})
        return doc

    def _update(self, mutator: Callable[[Dict[str, Any]], None]) -> Dict[str, Any]:
        doc = self.storage.update(DOC_USERS, {"users": {}}, mutator, backup_label="users")
        doc.setdefault("users", {})
        return doc

    def get(self, uid: str) -> Optional[Dict[str, Any]]:
        return self.get_checked(uid)[0]

    def get_checked(self, uid: str) -> Tuple[Optional[Dict[str, Any]], bool]:
        doc, healthy = self.storage.read_checked(DOC_USERS, {"users": {}})
        return (doc.get("users") or {}).get(uid), healthy

    def find_by_username(self, username: str) -> Optional[Dict[str, Any]]:
        needle = (username or "").strip().lower()
        for user in self._read()["users"].values():
            if user.get("username", "").lower() == needle:
                return user
        return None

    def count(self) -> int:
        return len(self._read()["users"])

    def register(self, username: str, password: str) -> Dict[str, Any]:
        username = (username or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_.-]{3,32}", username):
            raise AppError("Username must be 3-32 characters: letters, digits, dot, dash, underscore.")
        if len(password or "") < 8:
            raise AppError("Password must be at least 8 characters.")
        if self.find_by_username(username):
            raise AppError("That username is already taken.", 409)
        uid = new_id("u")
        is_first = self.count() == 0
        record = {
            "id": uid,
            "username": username,
            "password": self.security.hash_password(password),
            "created": now_ts(),
            "role": "owner" if is_first else "member",
        }

        def mutator(doc: Dict[str, Any]) -> None:
            doc.setdefault("users", {})[uid] = record

        self._update(mutator)
        created = self.get(uid)
        if not created or not self.security.verify_password(created.get("password", ""), password):
            raise AppError(
                "The account could not be saved. Check that the data directory is writable and try again.",
                500, "storage",
            )
        store = UserStore(uid)
        store.update("profile", lambda d: d.update({
            "id": uid,
            "username": username,
            "created": now_ts(),
            "role": record["role"],
        }))
        store.patch_settings({
            "encrypt_uploads": False,
            "sort": "name",
            "view": "grid",
            "chunk_kb": CFG.upload_part_kb,
            "concurrency": CFG.upload_concurrency,
        })
        store.log_event("account", f"Account created for {username}")
        return record

    def authenticate(self, username: str, password: str) -> Optional[Dict[str, Any]]:
        user = self.find_by_username(username)
        if not user:
            self.security.hash_password(password or "")
            return None
        if not self.security.verify_password(user.get("password", ""), password or ""):
            return None
        return user

    def change_password(self, uid: str, old: str, new: str) -> None:
        user = self.get(uid)
        if not user:
            raise AppError("Account not found.", 404)
        if not self.security.verify_password(user.get("password", ""), old or ""):
            raise AppError("Current password is incorrect.", 403)
        if len(new or "") < 8:
            raise AppError("New password must be at least 8 characters.")
        hashed = self.security.hash_password(new)

        def mutator(doc: Dict[str, Any]) -> None:
            doc.setdefault("users", {}).get(uid, {}).update({"password": hashed})

        self._update(mutator)

AUTH = AuthManager(STORAGE, SECURITY)

class CryptoBox:
    MAGIC = b"TDRV1"
    VERSION = 1
    HEADER = struct.Struct(">5sBBIQ")
    HEADER_SIZE = HEADER.size
    NONCE_SIZE = 12
    TAG_SIZE = 16
    KDF_ROUNDS = 200_000

    def __init__(self, chunk_size: int):
        self.chunk_size = max(64 * 1024, int(chunk_size))

    @classmethod
    def derive_key(cls, passphrase: str, salt: bytes) -> bytes:
        return hashlib.pbkdf2_hmac("sha256", passphrase.encode("utf-8"), salt, cls.KDF_ROUNDS, dklen=32)

    @classmethod
    def verifier(cls, key: bytes) -> str:
        return hashlib.sha256(b"teledrive-verifier:" + key).hexdigest()

    def record_size(self, index: int, plain_size: int) -> int:
        plain_len = min(self.chunk_size, plain_size - index * self.chunk_size)
        return self.NONCE_SIZE + plain_len + self.TAG_SIZE

    def record_offset(self, index: int) -> int:
        return self.HEADER_SIZE + index * (self.NONCE_SIZE + self.chunk_size + self.TAG_SIZE)

    def for_chunk(self, chunk_size: int) -> "CryptoBox":
        if int(chunk_size) == self.chunk_size:
            return self
        return CryptoBox(int(chunk_size))

    def records(self, plain_size: int) -> int:
        return (plain_size + self.chunk_size - 1) // self.chunk_size

    def blob_size(self, plain_size: int) -> int:
        n = self.records(plain_size)
        if n == 0:
            return self.HEADER_SIZE
        return self.record_offset(n - 1) + self.record_size(n - 1, plain_size)

    def pack_header(self, plain_size: int) -> bytes:
        return self.HEADER.pack(self.MAGIC, self.VERSION, 0, self.chunk_size, plain_size)

    def parse_header(self, raw: bytes) -> Tuple[int, int]:
        if len(raw) < self.HEADER_SIZE:
            raise AppError("Encrypted header is truncated.", 502, "crypto")
        magic, version, _flags, chunk, plain_size = self.HEADER.unpack(raw[: self.HEADER_SIZE])
        if magic != self.MAGIC:
            raise AppError("This file is not a TeleDrive encrypted blob.", 502, "crypto")
        if version != self.VERSION:
            raise AppError(f"Unsupported encrypted blob version {version}.", 502, "crypto")
        if chunk < 64 * 1024 or chunk > 64 * 1024 * 1024:
            raise AppError("Encrypted blob has an implausible chunk size.", 502, "crypto")
        return int(chunk), int(plain_size)

    def encrypt_file(self, src_path: str, dst_path: str, key: bytes,
                     progress: Optional[Callable[[int, int], None]] = None) -> Dict[str, Any]:
        if not CRYPTO_AVAILABLE:
            raise AppError("The cryptography package is not installed.", 500, "crypto")
        plain_size = os.path.getsize(src_path)
        total = self.records(plain_size)
        aes = AESGCM(key)
        written = 0
        with open(src_path, "rb") as fin, open(dst_path, "wb") as fout:
            fout.write(self.pack_header(plain_size))
            for index in range(total):
                data = fin.read(self.chunk_size)
                if not data:
                    raise AppError("Source file ended before its declared size.", 500, "crypto")
                nonce = secrets.token_bytes(self.NONCE_SIZE)
                ct = aes.encrypt(nonce, data, index.to_bytes(8, "big"))
                fout.write(nonce)
                fout.write(ct)
                written += len(data)
                if progress:
                    progress(written, plain_size)
        blob_size = os.path.getsize(dst_path)
        expected = self.blob_size(plain_size)
        if blob_size != expected:
            raise AppError(
                f"Encrypted blob size mismatch ({blob_size} != {expected}).", 500, "crypto"
            )
        return {
            "chunk_size": self.chunk_size,
            "plain_size": plain_size,
            "records": total,
            "blob_size": blob_size,
            "algo": "AES-256-GCM",
            "kdf": f"PBKDF2-HMAC-SHA256/{self.KDF_ROUNDS}",
        }

    def decrypt_record(self, blob: bytes, key: bytes, index: int, plain_size: int) -> bytes:
        if not CRYPTO_AVAILABLE:
            raise AppError("The cryptography package is not installed.", 500, "crypto")
        expected = self.record_size(index, plain_size)
        if len(blob) != expected:
            raise AppError(
                f"Encrypted record {index} has {len(blob)} bytes, expected {expected}.", 502, "crypto"
            )
        nonce = blob[: self.NONCE_SIZE]
        ct = blob[self.NONCE_SIZE:]
        try:
            return AESGCM(key).decrypt(nonce, ct, index.to_bytes(8, "big"))
        except InvalidTag:
            raise AppError(
                "Decryption failed: wrong passphrase or corrupted record.", 403, "crypto"
            )

CRYPTO = CryptoBox(CFG.crypto_chunk_size)

class KeyVault:
    def __init__(self, ttl: int = 12 * 3600):
        self.ttl = ttl
        self._keys: Dict[str, Tuple[bytes, float]] = {}
        self._lock = threading.Lock()

    def put(self, uid: str, key: bytes) -> None:
        with self._lock:
            self._keys[uid] = (key, time.monotonic() + self.ttl)

    def get(self, uid: str) -> Optional[bytes]:
        with self._lock:
            entry = self._keys.get(uid)
            if not entry:
                return None
            key, expiry = entry
            if time.monotonic() > expiry:
                self._keys.pop(uid, None)
                return None
            return key

    def drop(self, uid: str) -> None:
        with self._lock:
            self._keys.pop(uid, None)

VAULT = KeyVault()

class TelegramError(AppError):
    def __init__(self, message: str, status: int = 502):
        super().__init__(message, status, "telegram")

def friendly_tg_error(exc: BaseException) -> str:
    if isinstance(exc, errors.FloodWaitError):
        return f"Telegram asked us to slow down: wait {exc.seconds} seconds and retry."
    if isinstance(exc, errors.SessionPasswordNeededError):
        return "This account has two-step verification enabled; the password is required."
    if isinstance(exc, errors.PhoneCodeInvalidError):
        return "That login code is not valid."
    if isinstance(exc, errors.PhoneCodeExpiredError):
        return "That login code expired; request a new one."
    if isinstance(exc, errors.PasswordHashInvalidError):
        return "The two-step verification password is wrong."
    if isinstance(exc, errors.PhoneNumberInvalidError):
        return "Telegram rejected that phone number. Use the international format, e.g. +919812345678."
    if isinstance(exc, errors.AuthKeyUnregisteredError):
        return "This Telegram session was revoked. Log in again."
    if isinstance(exc, errors.AuthKeyDuplicatedError):
        return "Telegram rejected the session key (duplicated). Log in again."
    if isinstance(exc, errors.UserDeactivatedBanError):
        return "This Telegram account is banned or deactivated."
    if isinstance(exc, errors.ChatAdminRequiredError):
        return "The Telegram account lacks the permission required for this action."
    if isinstance(exc, errors.ChannelPrivateError):
        return "The storage channel is no longer accessible from this account."
    if isinstance(exc, errors.TakeoutInitDelayError):
        return "Telegram requires a takeout delay before this action."
    if isinstance(exc, errors.RPCError):
        name = type(exc).__name__
        text = getattr(exc, "message", "") or str(exc)
        return f"Telegram error {name}: {text[:300]}"
    if isinstance(exc, (ConnectionError, asyncio.TimeoutError, concurrent.futures.TimeoutError)):
        return "Lost the connection to Telegram. Check the network and retry."
    if isinstance(exc, AppError):
        return exc.message
    return f"{type(exc).__name__}: {str(exc)[:300]}"

class TelegramManager:
    def __init__(self, cfg: Config, storage: JSONStorageManager, security: SecurityManager):
        self.cfg = cfg
        self.storage = storage
        self.security = security
        self.loop = asyncio.new_event_loop()
        self._clients: Dict[str, TelegramClient] = {}
        self._states: Dict[str, Dict[str, Any]] = {}
        self._user_locks: Dict[str, asyncio.Lock] = {}
        self._upload_sems: Dict[str, asyncio.Semaphore] = {}
        self._guard = threading.Lock()
        self._closed = False
        self._thread = threading.Thread(target=self._loop_main, name="telethon-loop", daemon=True)
        self._thread.start()

    def _loop_main(self) -> None:
        asyncio.set_event_loop(self.loop)
        try:
            self.loop.run_forever()
        except Exception:
            log.exception("telethon loop crashed")

    def call(self, coro, timeout: float = 90.0):
        if self._closed:
            coro.close()
            raise TelegramError("The Telegram subsystem is shutting down.", 503)
        future = asyncio.run_coroutine_threadsafe(coro, self.loop)
        try:
            return future.result(timeout)
        except concurrent.futures.TimeoutError:
            future.cancel()
            raise TelegramError("Telegram did not answer in time. Retry in a moment.", 504)

    def shutdown(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self.call(self._close_all(), timeout=20)
        except Exception:
            pass
        self.loop.call_soon_threadsafe(self.loop.stop)

    async def _close_all(self) -> None:
        for uid, client in list(self._clients.items()):
            try:
                self._save_session(uid, client)
                await client.disconnect()
            except Exception:
                pass
        self._clients.clear()

    def drop_clients(self) -> None:
        try:
            self.call(self._drop_clients(), timeout=30)
        except Exception:
            pass

    async def _drop_clients(self) -> None:
        for uid, client in list(self._clients.items()):
            try:
                await client.disconnect()
            except Exception:
                pass
        self._clients.clear()

    def _session_string(self, uid: str) -> Optional[str]:
        raw = read_private(self.storage.session_path(uid))
        if not raw:
            return None
        raw = raw.strip()
        return raw or None

    def _save_session(self, uid: str, client: TelegramClient) -> None:
        try:
            data = client.session.save()
        except Exception:
            log.warning("could not serialise the session for %s", uid)
            return
        if not data:
            return
        write_private(self.storage.session_path(uid), data)

    def has_session(self, uid: str) -> bool:
        return self._session_string(uid) is not None

    def _drop_session(self, uid: str) -> None:
        path = self.storage.session_path(uid)
        try:
            os.unlink(path)
        except OSError:
            pass
        for leftover in (path + ".bak",):
            try:
                os.unlink(leftover)
            except OSError:
                pass

    def _new_client(self, uid: str) -> TelegramClient:
        api_id = self.cfg.tg_api_id()
        api_hash = self.cfg.tg_api_hash
        if api_id is None or not api_hash:
            raise TelegramError("Telegram API credentials are not configured on the server.", 503)
        session = StringSession(self._session_string(uid) or "")
        client = TelegramClient(
            session,
            api_id,
            api_hash,
            device_model="TeleDrive",
            system_version=f"{sys.platform}-{os.uname().machine}" if hasattr(os, "uname") else sys.platform,
            app_version=f"TeleDrive {self.cfg.version}",
            connection_retries=5,
            retry_delay=2,
            timeout=30,
            request_retries=3,
            auto_reconnect=True,
            flood_sleep_threshold=self.cfg.flood_max_wait,
            sequential_updates=False,
        )
        return client

    async def _client(self, uid: str) -> TelegramClient:
        client = self._clients.get(uid)
        if client is None:
            client = self._new_client(uid)
            self._clients[uid] = client
        if not client.is_connected():
            await client.connect()
        return client

    async def _user_lock(self, uid: str) -> asyncio.Lock:
        lock = self._user_locks.get(uid)
        if lock is None:
            lock = asyncio.Lock()
            self._user_locks[uid] = lock
        return lock

    async def _upload_sem(self, uid: str, concurrency: int) -> asyncio.Semaphore:
        sem = self._upload_sems.get(uid)
        if sem is None:
            sem = asyncio.Semaphore(max(1, concurrency))
            self._upload_sems[uid] = sem
        return sem

    async def _rpc(self, factory: Callable, attempts: int = 3):
        last: Optional[BaseException] = None
        for attempt in range(attempts):
            try:
                return await factory()
            except errors.FloodWaitError as exc:
                last = exc
                if exc.seconds > self.cfg.flood_max_wait or attempt == attempts - 1:
                    raise
                log.info("flood wait %ss (attempt %s)", exc.seconds, attempt + 1)
                await asyncio.sleep(exc.seconds + 1)
        raise last

    def status(self, uid: str) -> Dict[str, Any]:
        try:
            return self.call(self._status(uid), timeout=40)
        except Exception as exc:
            return {
                "configured": self.cfg.telegram_configured,
                "connected": False,
                "authorized": False,
                "step": self._states.get(uid, {}).get("step", "idle"),
                "me": None,
                "channel": None,
                "error": friendly_tg_error(exc),
            }

    async def _status(self, uid: str) -> Dict[str, Any]:
        state = self._states.get(uid, {})
        out: Dict[str, Any] = {
            "configured": self.cfg.telegram_configured,
            "connected": False,
            "authorized": False,
            "step": state.get("step", "idle"),
            "me": None,
            "channel": None,
            "error": self.cfg.telegram_error(),
        }
        if not self.cfg.telegram_configured:
            return out
        if not self._session_string(uid) and not state:
            return out
        client = await self._client(uid)
        out["connected"] = bool(client.is_connected())
        if not await client.is_user_authorized():
            return out
        out["authorized"] = True
        me = await self._rpc(lambda: client.get_me())
        if me is not None:
            out["me"] = {
                "id": me.id,
                "username": me.username,
                "first_name": me.first_name,
                "last_name": me.last_name,
                "phone": me.phone,
                "premium": bool(getattr(me, "premium", False)),
            }
        settings = UserStore(uid).settings()
        channel_id = settings.get("storage_channel_id")
        if channel_id:
            try:
                entity = await self._rpc(
                    lambda: client.get_entity(types.PeerChannel(int(channel_id)))
                )
                out["channel"] = {"id": entity.id, "title": getattr(entity, "title", "")}
            except Exception as exc:
                out["error"] = f"Storage channel unreachable: {friendly_tg_error(exc)}"
        return out

    def start_login(self, uid: str, phone: str) -> Dict[str, Any]:
        return self.call(self._start_login(uid, phone), timeout=90)

    async def _start_login(self, uid: str, phone: str) -> Dict[str, Any]:
        if not self.cfg.telegram_configured:
            raise TelegramError(self.cfg.telegram_error() or "Telegram is not configured.", 503)
        phone = (phone or "").strip().replace(" ", "")
        if not re.fullmatch(r"\+[1-9]\d{6,15}", phone):
            raise AppError("Use the international format, e.g. +919812345678.", 400)
        client = await self._client(uid)
        if await client.is_user_authorized():
            await self._ensure_storage_channel(uid, client)
            return {"step": "authorized"}
        sent = await self._rpc(lambda: client.send_code_request(phone))
        self._states[uid] = {
            "step": "code",
            "phone": phone,
            "phone_code_hash": sent.phone_code_hash,
            "sent_at": now_ts(),
            "delivery": type(sent.type).__name__,
        }
        return {"step": "code", "delivery": type(sent.type).__name__, "phone": phone}

    def submit_code(self, uid: str, code: str) -> Dict[str, Any]:
        return self.call(self._submit_code(uid, code), timeout=90)

    async def _submit_code(self, uid: str, code: str) -> Dict[str, Any]:
        state = self._states.get(uid)
        if not state or state.get("step") != "code":
            raise AppError("No login in progress. Start again with your phone number.", 409)
        code = re.sub(r"\D", "", code or "")
        if not code:
            raise AppError("Enter the code Telegram sent you.", 400)
        client = await self._client(uid)
        try:
            await self._rpc(lambda: client.sign_in(
                phone=state["phone"], code=code, phone_code_hash=state["phone_code_hash"]
            ))
        except errors.SessionPasswordNeededError:
            state["step"] = "password"
            self._states[uid] = state
            return {"step": "password"}
        self._states.pop(uid, None)
        await self._finish_login(uid, client)
        return {"step": "authorized"}

    def submit_password(self, uid: str, password: str) -> Dict[str, Any]:
        return self.call(self._submit_password(uid, password), timeout=90)

    async def _submit_password(self, uid: str, password: str) -> Dict[str, Any]:
        state = self._states.get(uid)
        if not state or state.get("step") != "password":
            raise AppError("No two-step verification step in progress.", 409)
        if not password:
            raise AppError("Enter your two-step verification password.", 400)
        client = await self._client(uid)
        await self._rpc(lambda: client.sign_in(password=password))
        self._states.pop(uid, None)
        await self._finish_login(uid, client)
        return {"step": "authorized"}

    async def _finish_login(self, uid: str, client: TelegramClient) -> None:
        self._save_session(uid, client)
        store = UserStore(uid)
        me = await self._rpc(lambda: client.get_me())
        if me is not None:
            store.update("profile", lambda d: d.update({
                "telegram": {
                    "id": me.id,
                    "username": me.username,
                    "phone": me.phone,
                    "first_name": me.first_name,
                    "last_name": me.last_name,
                },
                "telegram_linked_at": now_ts(),
            }))
        await self._ensure_storage_channel(uid, client)
        store.log_event("telegram", "Telegram account linked")

    def cancel_login(self, uid: str) -> Dict[str, Any]:
        self._states.pop(uid, None)
        return {"step": "idle"}

    def disconnect(self, uid: str, revoke: bool = False) -> Dict[str, Any]:
        return self.call(self._disconnect(uid, revoke), timeout=60)

    async def _disconnect(self, uid: str, revoke: bool) -> Dict[str, Any]:
        client = self._clients.pop(uid, None)
        if client is None and not self._session_string(uid):
            raise AppError("No Telegram account is connected.", 409)
        if client is None:
            client = self._new_client(uid)
            await client.connect()
        try:
            if revoke and await client.is_user_authorized():
                await client.log_out()
                self._drop_session(uid)
                UserStore(uid).log_event("telegram", "Telegram session revoked")
            else:
                self._save_session(uid, client)
                UserStore(uid).log_event("telegram", "Telegram client disconnected (session kept)")
        finally:
            try:
                await client.disconnect()
            except Exception:
                pass
        if revoke:
            def mutator(doc: Dict[str, Any]) -> None:
                doc.pop("storage_channel_id", None)
                doc.pop("storage_channel_title", None)
            UserStore(uid).update("settings", mutator)
        return {"revoked": revoke}

    def reconnect(self, uid: str) -> Dict[str, Any]:
        return self.call(self._reconnect(uid), timeout=60)

    async def _reconnect(self, uid: str) -> Dict[str, Any]:
        client = await self._client(uid)
        if not await client.is_user_authorized():
            raise AppError("No authorised Telegram session. Log in first.", 409)
        await self._ensure_storage_channel(uid, client)
        return {"connected": client.is_connected()}

    async def _ensure_storage_channel(self, uid: str, client: TelegramClient):
        store = UserStore(uid)
        settings = store.settings()
        channel_id = settings.get("storage_channel_id")
        title = settings.get("storage_channel_title") or self._channel_title(uid)

        if channel_id:
            try:
                entity = await self._rpc(
                    lambda: client.get_entity(types.PeerChannel(int(channel_id)))
                )
                if entity is not None:
                    return entity
            except Exception as exc:
                log.warning("stored channel %s unusable for %s: %s", channel_id, uid, exc)

        try:
            async for dialog in client.iter_dialogs(limit=None):
                if dialog.is_channel and not dialog.is_group and dialog.name == title:
                    entity = dialog.entity
                    self._remember_channel(uid, entity)
                    return entity
        except Exception as exc:
            log.info("dialog scan failed for %s: %s", uid, exc)

        try:
            result = await self._rpc(lambda: client(functions.channels.CreateChannelRequest(
                title=title,
                about="TeleDrive private storage. Every file you upload through TeleDrive is a message here. Do not delete messages manually.",
                megagroup=False,
                broadcast=True,
            )))
        except Exception as exc:
            raise TelegramError(
                "Could not create the Telegram storage channel: " + friendly_tg_error(exc)
            )
        chats = getattr(result, "chats", None) or []
        if not chats:
            raise TelegramError("Telegram did not return the created storage channel.", 502)
        entity = chats[0]
        self._remember_channel(uid, entity)
        store.log_event("telegram", f"Created storage channel {getattr(entity, 'title', '')}")
        return entity

    def _channel_title(self, uid: str) -> str:
        user = AUTH.get(uid) or {}
        name = user.get("username") or uid[-6:]
        return f"TeleDrive Storage · {name}"

    def _remember_channel(self, uid: str, entity) -> None:
        def mutator(doc: Dict[str, Any]) -> None:
            doc["storage_channel_id"] = int(entity.id)
            doc["storage_channel_title"] = getattr(entity, "title", "")

        UserStore(uid).update("settings", mutator)

    async def _channel(self, uid: str, client: TelegramClient):
        store = UserStore(uid)
        channel_id = store.settings().get("storage_channel_id")
        if not channel_id:
            return await self._ensure_storage_channel(uid, client)
        try:
            return await self._rpc(lambda: client.get_entity(types.PeerChannel(int(channel_id))))
        except Exception:
            return await self._ensure_storage_channel(uid, client)

    def upload(self, uid: str, path: str, name: str, mime: str, size: int,
               progress: Optional[Callable[[int, int], None]] = None,
               cancel: Optional[Callable[[], bool]] = None,
               concurrency: int = 1) -> Dict[str, Any]:
        return self.call(
            self._upload(uid, path, name, mime, size, progress, cancel, concurrency),
            timeout=3600,
        )

    async def _upload(self, uid: str, path: str, name: str, mime: str, size: int,
                      progress, cancel, concurrency: int) -> Dict[str, Any]:
        sem = await self._upload_sem(uid, concurrency)
        async with sem:
            client = await self._client(uid)
            if not await client.is_user_authorized():
                raise TelegramError("The Telegram session is not authorised. Reconnect the account.", 409)
            channel = await self._channel(uid, client)

            def _cb(sent: int, total: int) -> None:
                if cancel and cancel():
                    raise _UploadCancelled()
                if progress:
                    progress(sent, total)

            input_file = await self._rpc(lambda: client.upload_file(
                path,
                part_size_kb=self.cfg.upload_part_kb,
                file_size=size,
                file_name=name,
                progress_callback=_cb,
            ), attempts=2)
            if cancel and cancel():
                raise _UploadCancelled()

            message = await self._rpc(lambda: client.send_file(
                channel,
                input_file,
                caption=name[:1000],
                force_document=True,
                mime_type=mime or "application/octet-stream",
                attributes=[types.DocumentAttributeFilename(file_name=name)],
                supports_streaming=True,
                progress_callback=None,
            ), attempts=2)

            document = getattr(message, "document", None)
            if document is None:
                raise TelegramError(
                    "Telegram accepted the upload but returned no document; the file is not stored.", 502
                )
            if int(document.size) != int(size):
                raise TelegramError(
                    f"Telegram stored {document.size} bytes but {size} were uploaded; refusing to index it.",
                    502,
                )
            return {
                "channel_id": int(getattr(channel, "id", 0)),
                "message_id": int(message.id),
                "document_id": int(document.id),
                "document_access_hash": int(document.access_hash),
                "dc_id": int(getattr(document, "dc_id", 0) or 0),
                "size": int(document.size),
            }

    def delete_message(self, uid: str, channel_id: int, message_id: int) -> bool:
        return self.call(self._delete_message(uid, channel_id, message_id), timeout=120)

    async def _delete_message(self, uid: str, channel_id: int, message_id: int) -> bool:
        client = await self._client(uid)
        if not await client.is_user_authorized():
            raise TelegramError("The Telegram session is not authorised. Reconnect the account.", 409)
        try:
            entity = await self._rpc(lambda: client.get_entity(types.PeerChannel(int(channel_id))))
        except Exception as exc:
            raise TelegramError("Storage channel not reachable: " + friendly_tg_error(exc))
        await self._rpc(lambda: client.delete_messages(entity, [int(message_id)]), attempts=2)
        return True

    def verify_message(self, uid: str, channel_id: int, message_id: int) -> Dict[str, Any]:
        return self.call(self._verify_message(uid, channel_id, message_id), timeout=120)

    async def _verify_message(self, uid: str, channel_id: int, message_id: int) -> Dict[str, Any]:
        client = await self._client(uid)
        entity = await self._rpc(lambda: client.get_entity(types.PeerChannel(int(channel_id))))
        message = await self._rpc(lambda: client.get_messages(entity, ids=int(message_id)))
        if message is None:
            return {"exists": False}
        document = getattr(message, "document", None)
        return {
            "exists": True,
            "size": int(getattr(document, "size", 0) or 0),
            "document_id": int(getattr(document, "id", 0) or 0),
        }

    def fetch_file_bytes(self, uid: str, channel_id: int, message_id: int) -> bytes:
        return self.call(self._fetch_file_bytes(uid, channel_id, message_id), timeout=600)

    async def _fetch_file_bytes(self, uid: str, channel_id: int, message_id: int) -> bytes:
        client = await self._client(uid)
        if not await client.is_user_authorized():
            raise TelegramError("The Telegram session is not authorised. Open Connect and log in again.", 409)
        try:
            entity = await self._rpc(lambda: client.get_entity(types.PeerChannel(int(channel_id))))
        except Exception as exc:
            raise TelegramError("The storage channel is not reachable: " + friendly_tg_error(exc), 502)
        message = await self._rpc(lambda: client.get_messages(entity, ids=int(message_id)))
        if message is None or getattr(message, "document", None) is None:
            raise TelegramError("The Telegram message holding this file no longer exists.", 410)
        data = await self._rpc(lambda: client.download_media(message, bytes))
        if not isinstance(data, (bytes, bytearray)):
            raise TelegramError("Telegram returned no data for this file.", 502)
        return bytes(data)

    def open_stream(self, uid: str, channel_id: int, message_id: int,
                    offset: int, length: int, file_size: int):
        client = self.call(self._client(uid), timeout=60)
        return _TelegramBlobIter(self, client, uid, channel_id, message_id, offset, length, file_size)

    async def fetch_blob_range(self, uid: str, channel_id: int, message_id: int,
                               offset: int, length: int, file_size: int) -> bytes:
        client = await self._client(uid)
        iterator = _TelegramBlobIter(
            self, client, uid, channel_id, message_id, offset, length, file_size
        )
        chunks: List[bytes] = []
        try:
            async for chunk in iterator:
                chunks.append(chunk)
        finally:
            await iterator.close()
        return b"".join(chunks)

    async def _download_once(self, client, uid: str, channel_id: int, message_id: int,
                             offset: int, length: int, file_size: int):
        entity = await self._rpc(lambda: client.get_entity(types.PeerChannel(int(channel_id))))
        message = await self._rpc(lambda: client.get_messages(entity, ids=int(message_id)))
        if message is None or getattr(message, "document", None) is None:
            raise TelegramError("The Telegram message holding this file no longer exists.", 410)
        chunk = self.cfg.download_request_size
        chunk -= chunk % 4096
        if length < chunk:
            chunk = max(4096, length - (length % 4096) or 4096)
        limit = (length + chunk - 1) // chunk
        return client.iter_download(
            message,
            offset=offset,
            limit=limit,
            chunk_size=chunk,
            request_size=chunk,
            file_size=file_size,
        )

class _UploadCancelled(Exception):
    pass

class _TelegramBlobIter:
    MAX_REFETCH = 3

    def __init__(self, manager: TelegramManager, client, uid: str, channel_id: int,
                 message_id: int, offset: int, length: int, file_size: int):
        self.manager = manager
        self.client = client
        self.uid = uid
        self.channel_id = channel_id
        self.message_id = message_id
        self.offset = max(0, offset)
        self.length = max(0, length)
        self.file_size = file_size
        self._inner = None
        self._closed = False

    def __aiter__(self):
        return self

    async def __anext__(self) -> bytes:
        if self._closed:
            raise StopAsyncIteration
        while self.length > 0:
            if self._inner is None:
                self._inner = await self.manager._download_once(
                    self.client, self.uid, self.channel_id, self.message_id,
                    self.offset, self.length, self.file_size,
                )
            try:
                chunk = await self._inner.__anext__()
            except StopAsyncIteration:
                self._inner = None
                break
            except (errors.FileReferenceExpiredError, errors.FilerefUpgradeNeededError):
                await self._close_inner()
                self.MAX_REFETCH -= 1
                if self.MAX_REFETCH < 0:
                    raise TelegramError("Telegram kept expiring the file reference; retry the download.", 502)
                continue
            except errors.FloodWaitError as exc:
                if exc.seconds > self.manager.cfg.flood_max_wait:
                    raise TelegramError(friendly_tg_error(exc), 429)
                await asyncio.sleep(exc.seconds + 1)
                await self._close_inner()
                continue
            if not chunk:
                self._inner = None
                break
            if len(chunk) > self.length:
                chunk = chunk[: self.length]
            self.length -= len(chunk)
            self.offset += len(chunk)
            return bytes(chunk)
        raise StopAsyncIteration

    async def _close_inner(self) -> None:
        inner, self._inner = self._inner, None
        if inner is None:
            return
        closer = getattr(inner, "close", None) or getattr(inner, "aclose", None)
        if closer is not None:
            try:
                await closer()
            except Exception:
                pass

    async def close(self) -> None:
        self._closed = True
        await self._close_inner()

TG = TelegramManager(CFG, STORAGE, SECURITY)

ROOT_ID = "root"

CATEGORY_MAP = {
    "image": {"jpg", "jpeg", "png", "gif", "webp", "bmp", "svg", "heic", "avif", "tiff"},
    "video": {"mp4", "mkv", "mov", "avi", "webm", "flv", "m4v", "wmv", "mpeg", "mpg", "3gp"},
    "audio": {"mp3", "wav", "flac", "ogg", "m4a", "aac", "opus", "wma", "aiff"},
    "pdf": {"pdf"},
    "archive": {"zip", "rar", "7z", "tar", "gz", "bz2", "xz", "iso", "apk", "dmg"},
    "doc": {"doc", "docx", "odt", "rtf", "txt", "md", "epub", "xls", "xlsx", "ods", "csv", "ppt", "pptx", "odp"},
    "code": {"py", "js", "ts", "c", "h", "cpp", "hpp", "cs", "rs", "go", "java", "kt", "rb", "php", "sh",
             "json", "yaml", "yml", "toml", "ini", "xml", "html", "css", "lua", "sql"},
}

def file_extension(name: str) -> str:
    _, dot, ext = (name or "").rpartition(".")
    return ext.lower() if dot and 0 < len(ext) <= 12 else ""

TEXT_EXTENSIONS = {
    "txt", "md", "markdown", "rst", "log", "csv", "tsv", "json", "jsonl", "yaml", "yml",
    "toml", "ini", "cfg", "conf", "env", "sql", "py", "js", "mjs", "ts", "jsx", "tsx",
    "c", "h", "cpp", "hpp", "cc", "cs", "rs", "go", "java", "kt", "rb", "php", "sh",
    "bash", "zsh", "lua", "html", "htm", "css", "scss", "xml", "svg", "srt", "vtt", "diff", "patch",
}

TEXT_MIMES = {
    "application/json", "application/xml", "application/javascript", "application/x-sh",
    "application/x-yaml", "application/sql", "application/ld+json", "application/x-httpd-php",
}


def is_textual(mime: str, name: str) -> bool:
    mime = (mime or "").lower()
    if mime.startswith("text/"):
        return True
    if mime in TEXT_MIMES:
        return True
    return file_extension(name) in TEXT_EXTENSIONS


def file_category(name: str, mime: str = "") -> str:
    ext = file_extension(name)
    for category, extensions in CATEGORY_MAP.items():
        if ext in extensions:
            return category
    if mime:
        major = mime.split("/", 1)[0]
        if major in ("image", "video", "audio"):
            return major
        if mime == "application/pdf":
            return "pdf"
    return "other"

class FileManager:
    def __init__(self, storage: JSONStorageManager, security: SecurityManager):
        self.storage = storage
        self.security = security

    def store(self, uid: str) -> UserStore:
        return UserStore(uid)

    def folder_exists(self, uid: str, folder_id: str) -> bool:
        if folder_id == ROOT_ID:
            return True
        return folder_id in self.store(uid).folders()

    def resolve_folder(self, uid: str, folder_id: Optional[str]) -> str:
        folder_id = (folder_id or ROOT_ID).strip()
        if folder_id == ROOT_ID:
            return ROOT_ID
        if not self.folder_exists(uid, folder_id):
            raise AppError("That folder does not exist.", 404)
        return folder_id

    def folder_children(self, uid: str, parent: str) -> List[Dict[str, Any]]:
        folders = self.store(uid).folders()
        return [f for f in folders.values() if (f.get("parent") or ROOT_ID) == parent]

    def folder_descendants(self, uid: str, folder_id: str) -> List[str]:
        folders = self.store(uid).folders()
        out: List[str] = []
        stack = [folder_id]
        seen = set()
        while stack:
            current = stack.pop()
            for fid, folder in folders.items():
                if (folder.get("parent") or ROOT_ID) == current and fid not in seen:
                    seen.add(fid)
                    out.append(fid)
                    stack.append(fid)
        return out

    def breadcrumb(self, uid: str, folder_id: str) -> List[Dict[str, str]]:
        folders = self.store(uid).folders()
        trail: List[Dict[str, str]] = [{"id": ROOT_ID, "name": "My Drive"}]
        chain: List[Dict[str, str]] = []
        current = folder_id
        guard = 0
        while current and current != ROOT_ID and guard < 256:
            guard += 1
            folder = folders.get(current)
            if not folder:
                break
            chain.append({"id": current, "name": folder.get("name", "?")})
            current = folder.get("parent") or ROOT_ID
        trail.extend(reversed(chain))
        return trail

    def folder_tree(self, uid: str) -> List[Dict[str, Any]]:
        folders = self.store(uid).folders()
        children: Dict[str, List[Dict[str, Any]]] = {}
        for folder in folders.values():
            parent = folder.get("parent") or ROOT_ID
            children.setdefault(parent, []).append(folder)
        for bucket in children.values():
            bucket.sort(key=lambda f: f.get("name", "").lower())

        def build(parent: str, depth: int) -> List[Dict[str, Any]]:
            if depth > 32:
                return []
            out = []
            for folder in children.get(parent, []):
                out.append({
                    "id": folder["id"],
                    "name": folder.get("name", "?"),
                    "depth": depth,
                    "children": build(folder["id"], depth + 1),
                })
            return out

        return build(ROOT_ID, 0)

    def create_folder(self, uid: str, name: str, parent: str) -> Dict[str, Any]:
        parent = self.resolve_folder(uid, parent)
        clean = self.security.safe_name(name, "New folder")
        if not clean:
            raise AppError("Folder name cannot be empty.")
        store = self.store(uid)
        existing = {f.get("name", "").lower() for f in self.folder_children(uid, parent)}
        if clean.lower() in existing:
            raise AppError("A folder with that name already exists here.", 409)
        folder = {
            "id": new_id("d"),
            "name": clean,
            "parent": parent,
            "created": now_ts(),
            "updated": now_ts(),
        }

        def mutator(doc: Dict[str, Any]) -> None:
            doc.setdefault("folders", {})[folder["id"]] = folder

        store.update("folders", mutator, backup_label="mkdir")
        store.log_event("folder", f"Created folder {clean}")
        return folder

    def _folder_entry(self, folder: Dict[str, Any], counts: Dict[str, int]) -> Dict[str, Any]:
        fid = folder["id"]
        return {
            "type": "folder",
            "id": fid,
            "name": folder.get("name", "?"),
            "parent": folder.get("parent") or ROOT_ID,
            "created": folder.get("created", 0),
            "updated": folder.get("updated", 0),
            "count": counts.get(fid, 0),
        }

    def _file_entry(self, record: Dict[str, Any], favorites: set) -> Dict[str, Any]:
        return {
            "type": "file",
            "id": record["id"],
            "name": record.get("name", "?"),
            "mime": record.get("mime", "application/octet-stream"),
            "size": record.get("size", 0),
            "tg_size": record.get("tg_size", record.get("size", 0)),
            "folder": record.get("folder") or ROOT_ID,
            "created": record.get("created", 0),
            "updated": record.get("updated", 0),
            "encrypted": bool(record.get("encrypted")),
            "category": file_category(record.get("name", ""), record.get("mime", "")),
            "favorite": record["id"] in favorites,
            "message_id": record.get("message_id"),
        }

    def _sort_items(self, items: List[Dict[str, Any]], sort: str, direction: str) -> List[Dict[str, Any]]:
        reverse = direction == "desc"
        if sort == "size":
            key = lambda i: (i.get("size", 0) or 0)
        elif sort == "date":
            key = lambda i: (i.get("created", 0) or 0)
        elif sort == "type":
            key = lambda i: (i.get("category") or "folder", (i.get("name") or "").lower())
        else:
            key = lambda i: (i.get("name") or "").lower()
        folders = [i for i in items if i["type"] == "folder"]
        files = [i for i in items if i["type"] == "file"]
        folders.sort(key=key, reverse=reverse)
        files.sort(key=key, reverse=reverse)
        return folders + files

    def list_view(self, uid: str, view: str = "files", folder: str = ROOT_ID,
                  query: str = "", sort: str = "name", direction: str = "asc") -> Dict[str, Any]:
        store = self.store(uid)
        files = store.files()
        folders = store.folders()
        favorites = set(store.favorites())
        counts: Dict[str, int] = {}
        for record in files.values():
            key = record.get("folder") or ROOT_ID
            counts[key] = counts.get(key, 0) + 1
        for f in folders.values():
            key = f.get("parent") or ROOT_ID
            counts[key] = counts.get(key, 0) + 1

        items: List[Dict[str, Any]] = []
        trail: List[Dict[str, str]] = []

        if view == "trash":
            trash = store.trash()
            for folder in trash.get("folders", {}).values():
                items.append(self._folder_entry(folder, {}))
            for record in trash.get("files", {}).values():
                entry = self._file_entry(record, favorites)
                entry["trashed_at"] = record.get("trashed_at", 0)
                items.append(entry)
            trail = [{"id": ROOT_ID, "name": "Trash"}]
        elif view == "search":
            needle = (query or "").strip().lower()
            if not needle:
                raise AppError("Type something to search for.")
            for folder in folders.values():
                if needle in folder.get("name", "").lower():
                    items.append(self._folder_entry(folder, counts))
            for record in files.values():
                if needle in record.get("name", "").lower():
                    items.append(self._file_entry(record, favorites))
            trail = [{"id": ROOT_ID, "name": f"Search · {query}"}]
        elif view == "recent":
            recent = sorted(files.values(), key=lambda r: r.get("created", 0), reverse=True)[:200]
            items = [self._file_entry(r, favorites) for r in recent]
            trail = [{"id": ROOT_ID, "name": "Recent"}]
        elif view == "favorites":
            for record in files.values():
                if record["id"] in favorites:
                    items.append(self._file_entry(record, favorites))
            trail = [{"id": ROOT_ID, "name": "Favorites"}]
        else:
            folder = self.resolve_folder(uid, folder)
            for child in folders.values():
                if (child.get("parent") or ROOT_ID) == folder:
                    items.append(self._folder_entry(child, counts))
            for record in files.values():
                if (record.get("folder") or ROOT_ID) == folder:
                    items.append(self._file_entry(record, favorites))
            trail = self.breadcrumb(uid, folder)

        items = self._sort_items(items, sort, direction)
        return {
            "view": view,
            "folder": folder,
            "query": query,
            "sort": sort,
            "direction": direction,
            "breadcrumb": trail,
            "items": items,
            "total_size": sum(i.get("size", 0) for i in items if i["type"] == "file"),
        }

    def _split_ids(self, ids: Iterable[str]) -> Tuple[List[str], List[str]]:
        file_ids, folder_ids = [], []
        for raw in ids or []:
            item = str(raw)
            if item.startswith("d_"):
                folder_ids.append(item)
            elif item.startswith("f_"):
                file_ids.append(item)
            else:
                raise AppError(f"Unknown item id {item!r}.")
        return file_ids, folder_ids

    def rename(self, uid: str, item_id: str, name: str) -> Dict[str, Any]:
        clean = self.security.safe_name(name, "")
        if not clean:
            raise AppError("Name cannot be empty.")
        store = self.store(uid)
        if item_id.startswith("d_"):
            if item_id not in store.folders():
                raise AppError("Folder not found.", 404)

            def mutator(doc: Dict[str, Any]) -> None:
                doc.setdefault("folders", {})[item_id].update({"name": clean, "updated": now_ts()})

            store.update("folders", mutator, backup_label="rename")
            store.log_event("rename", f"Renamed folder to {clean}")
            return {"id": item_id, "name": clean}
        if item_id.startswith("f_"):
            if item_id not in store.files():
                raise AppError("File not found.", 404)

            def mutator(doc: Dict[str, Any]) -> None:
                doc.setdefault("files", {})[item_id].update({"name": clean, "updated": now_ts()})

            store.update("files", mutator, backup_label="rename")
            store.log_event("rename", f"Renamed file to {clean}")
            return {"id": item_id, "name": clean}
        raise AppError("Unknown item id.")

    def _assert_valid_target(self, uid: str, moved_folders: List[str], target: str) -> None:
        for folder_id in moved_folders:
            if folder_id == target:
                raise AppError("Cannot move a folder into itself.")
            if target in self.folder_descendants(uid, folder_id):
                raise AppError("Cannot move a folder into one of its own subfolders.")

    def move(self, uid: str, ids: Iterable[str], target: str) -> Dict[str, Any]:
        target = self.resolve_folder(uid, target)
        file_ids, folder_ids = self._split_ids(ids)
        store = self.store(uid)
        existing_folders = store.folders()
        for folder_id in folder_ids:
            if folder_id not in existing_folders:
                raise AppError("Folder not found.", 404)
        self._assert_valid_target(uid, folder_ids, target)
        existing_files = store.files()
        for file_id in file_ids:
            if file_id not in existing_files:
                raise AppError("File not found.", 404)
        moved = 0
        if folder_ids:
            def folder_mutator(doc: Dict[str, Any]) -> None:
                nonlocal moved
                for folder_id in folder_ids:
                    if folder_id in doc.setdefault("folders", {}):
                        doc["folders"][folder_id].update({"parent": target, "updated": now_ts()})
                        moved += 1
            store.update("folders", folder_mutator, backup_label="move")
        if file_ids:
            def file_mutator(doc: Dict[str, Any]) -> None:
                nonlocal moved
                for file_id in file_ids:
                    if file_id in doc.setdefault("files", {}):
                        doc["files"][file_id].update({"folder": target, "updated": now_ts()})
                        moved += 1
            store.update("files", file_mutator, backup_label="move")
        store.log_event("move", f"Moved {moved} item(s)")
        return {"moved": moved, "target": target}

    def copy(self, uid: str, ids: Iterable[str], target: str) -> Dict[str, Any]:
        target = self.resolve_folder(uid, target)
        file_ids, folder_ids = self._split_ids(ids)
        store = self.store(uid)
        files = store.files()
        folders = store.folders()
        created = 0
        new_file_records: Dict[str, Any] = {}
        new_folder_records: Dict[str, Any] = {}

        for file_id in file_ids:
            record = files.get(file_id)
            if not record:
                raise AppError("File not found.", 404)
            clone = copy.deepcopy(record)
            clone["id"] = new_id("f")
            clone["folder"] = target
            clone["created"] = now_ts()
            clone["updated"] = now_ts()
            clone["name"] = self._copy_name(record.get("name", "file"))
            new_file_records[clone["id"]] = clone
            created += 1

        for folder_id in folder_ids:
            folder = folders.get(folder_id)
            if not folder:
                raise AppError("Folder not found.", 404)
            for new_folder, new_files in self._clone_subtree(uid, folder_id, target):
                new_folder_records[new_folder["id"]] = new_folder
                new_file_records.update(new_files)
                created += 1

        if new_folder_records:
            def folder_mutator(doc: Dict[str, Any]) -> None:
                doc.setdefault("folders", {}).update(new_folder_records)
            store.update("folders", folder_mutator, backup_label="copy")
        if new_file_records:
            def file_mutator(doc: Dict[str, Any]) -> None:
                doc.setdefault("files", {}).update(new_file_records)
            store.update("files", file_mutator, backup_label="copy")
        store.log_event("copy", f"Copied {created} item(s)")
        return {"copied": created, "target": target}

    def _copy_name(self, name: str) -> str:
        stem, dot, ext = name.rpartition(".")
        if dot and 0 < len(ext) <= 12:
            return f"{stem} (copy).{ext}"
        return f"{name} (copy)"

    def _clone_subtree(self, uid: str, folder_id: str, target: str):
        store = self.store(uid)
        folders = store.folders()
        files = store.files()
        root = folders.get(folder_id)
        if not root:
            return
        mapping: Dict[str, str] = {}
        queue = [(folder_id, target, True)]
        while queue:
            source_id, parent_id, is_root = queue.pop(0)
            source = folders.get(source_id)
            if not source:
                continue
            clone = {
                "id": new_id("d"),
                "name": self._copy_name(source.get("name", "folder")) if is_root else source.get("name", "folder"),
                "parent": parent_id,
                "created": now_ts(),
                "updated": now_ts(),
            }
            mapping[source_id] = clone["id"]
            clone_files: Dict[str, Any] = {}
            for record in files.values():
                if (record.get("folder") or ROOT_ID) == source_id:
                    item = copy.deepcopy(record)
                    item["id"] = new_id("f")
                    item["folder"] = clone["id"]
                    item["created"] = now_ts()
                    item["updated"] = now_ts()
                    clone_files[item["id"]] = item
            yield clone, clone_files
            for child in folders.values():
                if (child.get("parent") or ROOT_ID) == source_id:
                    queue.append((child["id"], clone["id"], False))

    def _trash_closure(self, uid: str, file_ids: List[str], folder_ids: List[str]):
        store = self.store(uid)
        files = store.files()
        folders = store.folders()
        all_folders = set(folder_ids)
        for folder_id in folder_ids:
            all_folders.update(self.folder_descendants(uid, folder_id))
        all_files = set(f for f in file_ids if f in files)
        for record in files.values():
            if (record.get("folder") or ROOT_ID) in all_folders:
                all_files.add(record["id"])
        return all_files, all_folders, files, folders

    def trash_items(self, uid: str, ids: Iterable[str]) -> Dict[str, Any]:
        file_ids, folder_ids = self._split_ids(ids)
        store = self.store(uid)
        all_files, all_folders, files, folders = self._trash_closure(uid, file_ids, folder_ids)
        if not all_files and not all_folders:
            raise AppError("Nothing to move to trash.", 404)
        batch = uuid.uuid4().hex
        stamp = now_ts()
        moved_files: Dict[str, Any] = {}
        moved_folders: Dict[str, Any] = {}
        for file_id in all_files:
            record = copy.deepcopy(files[file_id])
            record["trashed_at"] = stamp
            record["trash_batch"] = batch
            moved_files[file_id] = record
        for folder_id in all_folders:
            folder = copy.deepcopy(folders[folder_id])
            folder["trashed_at"] = stamp
            folder["trash_batch"] = batch
            moved_folders[folder_id] = folder

        def file_mutator(doc: Dict[str, Any]) -> None:
            for file_id in moved_files:
                doc.setdefault("files", {}).pop(file_id, None)

        def folder_mutator(doc: Dict[str, Any]) -> None:
            for folder_id in moved_folders:
                doc.setdefault("folders", {}).pop(folder_id, None)

        def trash_mutator(doc: Dict[str, Any]) -> None:
            doc.setdefault("files", {}).update(moved_files)
            doc.setdefault("folders", {}).update(moved_folders)

        store.update("files", file_mutator, backup_label="trash")
        store.update("folders", folder_mutator, backup_label="trash")
        store.update("trash", trash_mutator, backup_label="trash")
        store.log_event("trash", f"Moved {len(moved_files) + len(moved_folders)} item(s) to trash")
        return {"trashed": len(moved_files) + len(moved_folders), "batch": batch}

    def restore_items(self, uid: str, ids: Iterable[str]) -> Dict[str, Any]:
        file_ids, folder_ids = self._split_ids(ids)
        store = self.store(uid)
        trash = store.trash()
        batches = set()
        for item_id in list(file_ids) + list(folder_ids):
            record = trash["files"].get(item_id) or trash["folders"].get(item_id)
            if not record:
                raise AppError("Item is not in the trash.", 404)
            batches.add(record.get("trash_batch") or "")
        restore_files = {k: v for k, v in trash["files"].items()
                         if (v.get("trash_batch") or "") in batches or k in file_ids}
        restore_folders = {k: v for k, v in trash["folders"].items()
                           if (v.get("trash_batch") or "") in batches or k in folder_ids}
        live_folders = store.folders()

        for folder in restore_folders.values():
            parent = folder.get("parent") or ROOT_ID
            if parent != ROOT_ID and parent not in live_folders and parent not in restore_folders:
                folder["parent"] = ROOT_ID
        for record in restore_files.values():
            parent = record.get("folder") or ROOT_ID
            if parent != ROOT_ID and parent not in live_folders and parent not in restore_folders:
                record["folder"] = ROOT_ID
            record.pop("trashed_at", None)
            record.pop("trash_batch", None)
        for folder in restore_folders.values():
            folder.pop("trashed_at", None)
            folder.pop("trash_batch", None)

        def folder_mutator(doc: Dict[str, Any]) -> None:
            doc.setdefault("folders", {}).update(restore_folders)

        def file_mutator(doc: Dict[str, Any]) -> None:
            doc.setdefault("files", {}).update(restore_files)

        def trash_mutator(doc: Dict[str, Any]) -> None:
            for key in restore_files:
                doc.setdefault("files", {}).pop(key, None)
            for key in restore_folders:
                doc.setdefault("folders", {}).pop(key, None)

        store.update("folders", folder_mutator, backup_label="restore")
        store.update("files", file_mutator, backup_label="restore")
        store.update("trash", trash_mutator, backup_label="restore")
        store.log_event("restore", f"Restored {len(restore_files) + len(restore_folders)} item(s)")
        return {"restored": len(restore_files) + len(restore_folders)}

    TEXT_MAX_BYTES = 2 * 1024 * 1024

    def read_text(self, uid: str, file_id: str, limit: int = 1_000_000) -> Dict[str, Any]:
        record = self.store(uid).files().get(file_id)
        if not record:
            raise AppError("File not found.", 404)
        if not is_textual(record.get("mime", ""), record.get("name", "")):
            raise AppError("This file is not text.", 400)
        size = int(record.get("size") or 0)
        if size <= 0:
            raise AppError("This file has no content indexed.", 409)
        raw = b""
        iterator = DOWNLOADS.iter_range(uid, record, 0, min(size, limit) - 1)
        try:
            for chunk in iterator:
                raw += chunk
                if len(raw) >= limit:
                    break
        finally:
            close = getattr(iterator, "close", None)
            if close:
                close()
        text = raw.decode("utf-8", "replace")
        return {"text": text, "truncated": size > limit, "size": size, "name": record.get("name", "")}

    def save_text(self, uid: str, file_id: str, text: str) -> Dict[str, Any]:
        store = self.store(uid)
        record = store.files().get(file_id)
        if not record:
            raise AppError("File not found.", 404)
        if not is_textual(record.get("mime", ""), record.get("name", "")):
            raise AppError("This file is not text.", 400)
        payload = (text or "").encode("utf-8")
        if len(payload) > self.TEXT_MAX_BYTES:
            raise AppError("That text is too large to save from here (2 MB limit).", 413)
        encrypted = bool(record.get("encrypted"))
        key = VAULT.get(uid) if encrypted else None
        if encrypted and key is None:
            raise AppError("This file is encrypted and the vault is locked.", 423, "crypto")
        ensure_dir(STORAGE.temp_dir, 0o700)
        job = new_id("j")
        raw_path = os.path.join(STORAGE.temp_dir, f"{job}.txt")
        enc_path = raw_path + ".enc"
        with open(raw_path, "wb") as handle:
            handle.write(payload)
        upload_path = raw_path
        upload_size = len(payload)
        enc_meta = None
        try:
            if encrypted:
                enc_meta = CRYPTO.encrypt_file(raw_path, enc_path, key)
                upload_path = enc_path
                upload_size = int(enc_meta["blob_size"])
            info = TG.upload(
                uid, upload_path, record.get("name", "note.txt"),
                record.get("mime") or "text/plain", upload_size,
            )
        finally:
            for path in (raw_path, enc_path):
                try:
                    if os.path.exists(path):
                        os.unlink(path)
                except OSError:
                    pass
        old_channel = int(record.get("channel_id", 0) or 0)
        old_message = int(record.get("message_id", 0) or 0)

        def mutator(doc: Dict[str, Any]) -> None:
            item = doc.setdefault("files", {}).get(file_id)
            if not item:
                return
            item.update({
                "channel_id": int(info["channel_id"]),
                "message_id": int(info["message_id"]),
                "document_id": int(info["document_id"]),
                "dc_id": int(info["dc_id"]),
                "size": len(payload),
                "tg_size": int(info["size"]),
                "updated": now_ts(),
                "enc": enc_meta if encrypted else None,
            })

        store.update("files", mutator, backup_label="save-text")
        if old_message and (old_channel != int(info["channel_id"]) or old_message != int(info["message_id"])):
            if self.message_refcount(uid, old_channel, old_message) == 0:
                try:
                    TG.delete_message(uid, old_channel, old_message)
                except Exception:
                    pass
        store.log_event("edit", f"Saved changes to {record.get('name', 'file')}")
        return store.files().get(file_id) or {}

    def message_refcount(self, uid: str, channel_id: int, message_id: int,
                         excluding: Optional[str] = None) -> int:
        store = self.store(uid)
        trash = store.trash()
        count = 0
        for source in (store.files(), trash.get("files", {})):
            for item_id, record in source.items():
                if item_id == excluding:
                    continue
                if (int(record.get("channel_id", 0) or 0) == int(channel_id)
                        and int(record.get("message_id", 0) or 0) == int(message_id)):
                    count += 1
        return count

    def delete_items(self, uid: str, ids: Iterable[str]) -> Dict[str, Any]:
        file_ids, folder_ids = self._split_ids(ids)
        store = self.store(uid)
        trash = store.trash()
        live_files, live_folders = store.files(), store.folders()

        doomed_files: Dict[str, Any] = {}
        doomed_folders: Dict[str, Any] = {}
        for item_id in file_ids:
            record = trash["files"].get(item_id) or live_files.get(item_id)
            if not record:
                raise AppError("File not found.", 404)
            doomed_files[item_id] = record
        for item_id in folder_ids:
            folder = trash["folders"].get(item_id) or live_folders.get(item_id)
            if not folder:
                raise AppError("Folder not found.", 404)
            doomed_folders[item_id] = folder
            for descendant in self.folder_descendants(uid, item_id):
                doomed_folders.setdefault(descendant, live_folders.get(descendant) or trash["folders"].get(descendant, {}))
            for source in (live_files, trash["files"]):
                for record in source.values():
                    if (record.get("folder") or ROOT_ID) in doomed_folders:
                        doomed_files[record["id"]] = record

        purged = 0
        failed: List[Dict[str, Any]] = []
        failed_ids: set = set()
        for item_id, record in doomed_files.items():
            channel_id = int(record.get("channel_id", 0) or 0)
            message_id = int(record.get("message_id", 0) or 0)
            if not channel_id or not message_id:
                continue
            if self.message_refcount(uid, channel_id, message_id, excluding=item_id) > 0:
                continue
            try:
                TG.delete_message(uid, channel_id, message_id)
                purged += 1
            except Exception as exc:
                failed_ids.add(item_id)
                failed.append({"id": item_id, "error": friendly_tg_error(exc)})

        deleted_files = {k: v for k, v in doomed_files.items() if k not in failed_ids}
        all_folders: Dict[str, Any] = {}
        all_folders.update(live_folders)
        all_folders.update(trash.get("folders", {}))
        protected: set = set()
        for item_id in failed_ids:
            parent = (doomed_files.get(item_id) or {}).get("folder") or ROOT_ID
            guard = 0
            while parent and parent != ROOT_ID and guard < 256:
                protected.add(parent)
                parent = (all_folders.get(parent) or {}).get("parent") or ROOT_ID
                guard += 1
        deleted_folders = {k: v for k, v in doomed_folders.items() if k not in protected}

        def file_mutator(doc: Dict[str, Any]) -> None:
            for item_id in deleted_files:
                doc.setdefault("files", {}).pop(item_id, None)

        def folder_mutator(doc: Dict[str, Any]) -> None:
            for item_id in deleted_folders:
                doc.setdefault("folders", {}).pop(item_id, None)

        def trash_mutator(doc: Dict[str, Any]) -> None:
            for item_id in deleted_files:
                doc.setdefault("files", {}).pop(item_id, None)
            for item_id in deleted_folders:
                doc.setdefault("folders", {}).pop(item_id, None)

        def favorites_mutator(doc: Dict[str, Any]) -> None:
            kept = [f for f in doc.get("files", []) if f not in deleted_files]
            doc["files"] = kept

        store.update("files", file_mutator, backup_label="delete")
        store.update("folders", folder_mutator, backup_label="delete")
        store.update("trash", trash_mutator, backup_label="delete")
        store.update("favorites", favorites_mutator)
        store.log_event(
            "delete",
            f"Permanently deleted {len(deleted_files) + len(deleted_folders)} item(s), "
            f"{purged} Telegram message(s) purged"
            + (f", {len(failed)} kept because Telegram refused the purge" if failed else ""),
        )
        return {
            "deleted": len(deleted_files) + len(deleted_folders),
            "purged": purged,
            "failed": failed,
        }

    def set_favorite(self, uid: str, ids: Iterable[str], value: bool) -> Dict[str, Any]:
        file_ids, _ = self._split_ids(ids)
        store = self.store(uid)
        live = store.files()
        for file_id in file_ids:
            if file_id not in live:
                raise AppError("File not found.", 404)

        def mutator(doc: Dict[str, Any]) -> None:
            current = set(doc.get("files", []))
            for file_id in file_ids:
                if value:
                    current.add(file_id)
                else:
                    current.discard(file_id)
            doc["files"] = sorted(current)

        store.update("favorites", mutator)
        return {"favorites": len(file_ids), "value": bool(value)}

    def stats(self, uid: str) -> Dict[str, Any]:
        store = self.store(uid)
        files = store.files()
        folders = store.folders()
        trash = store.trash()
        favorites = store.favorites()
        total_size = sum(int(r.get("size", 0) or 0) for r in files.values())
        stored_size = sum(int(r.get("tg_size", r.get("size", 0)) or 0) for r in files.values())
        distribution: Dict[str, Dict[str, Any]] = {}
        for record in files.values():
            category = file_category(record.get("name", ""), record.get("mime", ""))
            bucket = distribution.setdefault(category, {"category": category, "count": 0, "size": 0})
            bucket["count"] += 1
            bucket["size"] += int(record.get("size", 0) or 0)
        recent = sorted(files.values(), key=lambda r: r.get("created", 0), reverse=True)[:8]
        return {
            "files": len(files),
            "folders": len(folders),
            "total_size": total_size,
            "stored_size": stored_size,
            "trash": len(trash.get("files", {})) + len(trash.get("folders", {})),
            "favorites": len(favorites),
            "distribution": sorted(distribution.values(), key=lambda b: b["size"], reverse=True),
            "recent": [self._file_entry(r, set(favorites)) for r in recent],
        }

FILES = FileManager(STORAGE, SECURITY)

class UploadManager:
    def __init__(self, cfg: Config, storage: JSONStorageManager, files: FileManager):
        self.cfg = cfg
        self.storage = storage
        self.files = files
        self.jobs: Dict[str, Dict[str, Any]] = {}
        self.lock = threading.RLock()
        self._loaded: set = set()
        self._threads: Dict[str, threading.Thread] = {}

    def _path(self, uid: str) -> str:
        return self.storage.user_path(uid, "uploads.json")

    def ensure_loaded(self, uid: str) -> None:
        with self.lock:
            if uid in self._loaded:
                return
            self._loaded.add(uid)
            doc = self.storage.read(self._path(uid), {"jobs": {}})
            for job_id, job in (doc.get("jobs") or {}).items():
                if job.get("uid") != uid:
                    continue
                if job.get("status") in ("queued", "running"):
                    job["status"] = "interrupted"
                    job["error"] = "Server restarted while this upload was running."
                    job["phase"] = "interrupted"
                job["speed"] = 0
                self.jobs[job_id] = job

    def _persist(self, uid: str, job: Dict[str, Any]) -> None:
        snapshot = {k: v for k, v in job.items() if k != "speed"}

        def mutator(doc: Dict[str, Any]) -> None:
            jobs = doc.setdefault("jobs", {})
            jobs[job["id"]] = snapshot
            if len(jobs) > 100:
                ordered = sorted(jobs.items(), key=lambda kv: kv[1].get("created", 0), reverse=True)
                doc["jobs"] = dict(ordered[:100])

        try:
            self.storage.update(self._path(uid), {"jobs": {}}, mutator)
        except OSError:
            log.warning("could not persist upload job %s", job.get("id"))

    def _set(self, job: Dict[str, Any], **fields) -> None:
        with self.lock:
            job.update(fields)
            job["updated"] = now_ts()

    def _progress(self, job: Dict[str, Any], sent: int, total: int, phase: str = "uploading") -> None:
        with self.lock:
            now = time.monotonic()
            previous_sent = job.get("sent", 0) or 0
            previous_time = job.get("_t", now)
            elapsed = max(1e-6, now - previous_time)
            instant = max(0.0, (sent - previous_sent) / elapsed)
            smoothed = job.get("_speed", 0.0) * 0.7 + instant * 0.3
            job.update({
                "sent": int(sent),
                "total": int(total) or job.get("total", 0),
                "speed": smoothed,
                "phase": phase,
                "status": "running",
                "updated": now_ts(),
                "_t": now,
                "_speed": smoothed,
            })

    def create(self, uid: str, temp_path: str, name: str, mime: str, size: int,
               folder: str, encrypt: bool) -> Dict[str, Any]:
        self.ensure_loaded(uid)
        job = {
            "id": new_id("j"),
            "uid": uid,
            "name": name,
            "mime": mime,
            "size": int(size),
            "folder": folder,
            "encrypt": bool(encrypt),
            "temp": temp_path,
            "status": "queued",
            "phase": "queued",
            "sent": 0,
            "total": int(size),
            "speed": 0,
            "error": None,
            "file_id": None,
            "cancel": False,
            "created": now_ts(),
            "updated": now_ts(),
        }
        with self.lock:
            self.jobs[job["id"]] = job
        self._persist(uid, job)
        return job

    def start(self, job: Dict[str, Any]) -> None:
        thread = threading.Thread(target=self._run, args=(job,), name=f"upload-{job['id'][-6:]}", daemon=True)
        with self.lock:
            self._threads[job["id"]] = thread
        thread.start()

    def _cleanup(self, job: Dict[str, Any]) -> None:
        for path in {job.get("temp"), job.get("temp", "") + ".enc"}:
            if not path:
                continue
            try:
                if os.path.exists(path):
                    os.unlink(path)
            except OSError:
                pass

    def _run(self, job: Dict[str, Any]) -> None:
        uid = job["uid"]
        store = UserStore(uid)
        settings = store.settings()
        upload_path = job["temp"]
        enc_meta: Optional[Dict[str, Any]] = None
        upload_size = int(job["size"])
        try:
            if not os.path.exists(upload_path):
                raise AppError("The temporary upload file disappeared. Upload the file again.", 410)
            if job["encrypt"]:
                key = VAULT.get(uid)
                if key is None:
                    raise AppError("Your vault is locked. Unlock it in Settings before uploading encrypted files.", 423)
                self._set(job, phase="encrypting", status="running")
                enc_path = upload_path + ".enc"
                enc_meta = CRYPTO.encrypt_file(
                    upload_path, enc_path, key,
                    progress=lambda done, total: self._progress(job, done, total, phase="encrypting"),
                )
                if job.get("cancel"):
                    raise _UploadCancelled()
                upload_path = enc_path
                upload_size = int(enc_meta["blob_size"])

            self._set(job, phase="uploading", status="running", total=upload_size, sent=0)
            info = TG.upload(
                uid,
                upload_path,
                job["name"],
                job["mime"],
                upload_size,
                progress=lambda sent, total: self._progress(job, sent, total, phase="uploading"),
                cancel=lambda: bool(job.get("cancel")),
                concurrency=clamp_int(settings.get("concurrency"), 1, 8, self.cfg.upload_concurrency),
            )

            self._set(job, phase="indexing")
            file_id = new_id("f")
            record = {
                "id": file_id,
                "name": job["name"],
                "mime": job["mime"] or "application/octet-stream",
                "size": int(job["size"]),
                "tg_size": int(info["size"]),
                "channel_id": int(info["channel_id"]),
                "message_id": int(info["message_id"]),
                "document_id": int(info["document_id"]),
                "dc_id": int(info["dc_id"]),
                "folder": job["folder"] or ROOT_ID,
                "created": now_ts(),
                "updated": now_ts(),
                "encrypted": bool(enc_meta),
                "enc": enc_meta,
            }

            def mutator(doc: Dict[str, Any]) -> None:
                doc.setdefault("files", {})[file_id] = record

            store.update("files", mutator, backup_label="upload")
            store.log_event("upload", f"Uploaded {job['name']}", {"file_id": file_id})

            self._set(job, status="done", phase="done", sent=upload_size, total=upload_size,
                      file_id=file_id, error=None, speed=0)
            self._cleanup(job)
        except _UploadCancelled:
            self._set(job, status="cancelled", phase="cancelled", error="Cancelled by you.", speed=0)
            self._cleanup(job)
        except AppError as exc:
            self._set(job, status="error", phase="error", error=exc.message, speed=0)
        except Exception as exc:
            log.exception("upload job %s failed", job["id"])
            self._set(job, status="error", phase="error", error=friendly_tg_error(exc), speed=0)
        finally:
            self._persist(uid, job)
            with self.lock:
                self._threads.pop(job["id"], None)

    def cancel(self, uid: str, job_id: str) -> Dict[str, Any]:
        self.ensure_loaded(uid)
        with self.lock:
            job = self.jobs.get(job_id)
            if not job or job.get("uid") != uid:
                raise AppError("Upload job not found.", 404)
            job["cancel"] = True
            if job.get("status") in ("queued", "error", "interrupted", "cancelled"):
                job["status"] = "cancelled"
                job["phase"] = "cancelled"
                job["error"] = "Cancelled by you."
        self._persist(uid, job)
        self._cleanup(job)
        return {"cancelled": job_id}

    def retry(self, uid: str, job_id: str) -> Dict[str, Any]:
        self.ensure_loaded(uid)
        with self.lock:
            job = self.jobs.get(job_id)
            if not job or job.get("uid") != uid:
                raise AppError("Upload job not found.", 404)
            if job.get("status") == "running":
                raise AppError("This upload is still running.", 409)
            if not os.path.exists(job.get("temp") or ""):
                raise AppError("The temporary file is gone; upload the file again.", 410)
            job.update({
                "status": "queued", "phase": "queued", "sent": 0, "total": job.get("size", 0),
                "error": None, "cancel": False, "speed": 0, "file_id": None,
            })
        self._persist(uid, job)
        self.start(job)
        return {"job": self.serialise(job)}

    def clear(self, uid: str, job_id: str) -> Dict[str, Any]:
        self.ensure_loaded(uid)
        with self.lock:
            job = self.jobs.get(job_id)
            if not job or job.get("uid") != uid:
                raise AppError("Upload job not found.", 404)
            if job.get("status") == "running":
                raise AppError("Cancel the upload before clearing it.", 409)
            self.jobs.pop(job_id, None)
        self._cleanup(job)

        def mutator(doc: Dict[str, Any]) -> None:
            doc.setdefault("jobs", {}).pop(job_id, None)

        self.storage.update(self._path(uid), {"jobs": {}}, mutator)
        return {"cleared": job_id}

    @staticmethod
    def serialise(job: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "id": job.get("id"),
            "name": job.get("name"),
            "size": job.get("size", 0),
            "folder": job.get("folder"),
            "encrypt": bool(job.get("encrypt")),
            "status": job.get("status"),
            "phase": job.get("phase"),
            "sent": job.get("sent", 0),
            "total": job.get("total", 0),
            "speed": round(float(job.get("speed") or 0), 1),
            "error": job.get("error"),
            "file_id": job.get("file_id"),
            "created": job.get("created"),
            "updated": job.get("updated"),
        }

    def queue(self, uid: str) -> List[Dict[str, Any]]:
        self.ensure_loaded(uid)
        with self.lock:
            jobs = [j for j in self.jobs.values() if j.get("uid") == uid]
        jobs.sort(key=lambda j: j.get("created", 0), reverse=True)
        return [self.serialise(j) for j in jobs]

    def active_count(self, uid: str) -> int:
        with self.lock:
            return sum(1 for j in self.jobs.values()
                       if j.get("uid") == uid and j.get("status") in ("queued", "running"))

UPLOADS = UploadManager(CFG, STORAGE, FILES)

def parse_range_header(raw: Optional[str], size: int) -> Optional[Tuple[int, int]]:
    if not raw or size <= 0:
        return None
    raw = raw.strip()
    if not raw.lower().startswith("bytes="):
        return None
    spec = raw[6:].strip()
    if "," in spec:
        return None
    if "-" not in spec:
        return None
    first, _, last = spec.partition("-")
    first, last = first.strip(), last.strip()
    try:
        if first == "" and last == "":
            return None
        if first == "":
            suffix = int(last)
            if suffix <= 0:
                raise AppError("Range is not satisfiable.", 416)
            start = max(0, size - suffix)
            end = size - 1
        elif last == "":
            start = int(first)
            end = size - 1
        else:
            start = int(first)
            end = int(last)
    except ValueError:
        return None
    if start < 0 or end < start:
        raise AppError("Range is not satisfiable.", 416)
    if start >= size:
        raise AppError("Range is not satisfiable.", 416)
    end = min(end, size - 1)
    return start, end

class AsyncBridge:
    def __init__(self, loop: asyncio.AbstractEventLoop, iterator, timeout: float = 120.0):
        self.loop = loop
        self.iterator = iterator
        self.timeout = timeout
        self.done = False

    def __iter__(self):
        return self

    def __next__(self) -> bytes:
        if self.done:
            raise StopIteration
        future = asyncio.run_coroutine_threadsafe(self.iterator.__anext__(), self.loop)
        try:
            return future.result(self.timeout)
        except StopAsyncIteration:
            self.done = True
            raise StopIteration
        except concurrent.futures.TimeoutError:
            future.cancel()
            self.done = True
            raise AppError("The Telegram download stalled.", 504)
        except BaseException:
            self.done = True
            raise

    def close(self) -> None:
        if self.done:
            return
        self.done = True
        try:
            asyncio.run_coroutine_threadsafe(self.iterator.close(), self.loop).result(15)
        except Exception:
            pass

class DownloadManager:
    def __init__(self, cfg: Config, tg: TelegramManager, crypto: CryptoBox, vault: KeyVault):
        self.cfg = cfg
        self.tg = tg
        self.crypto = crypto
        self.vault = vault

    def iter_range(self, uid: str, record: Dict[str, Any], start: int, end: int) -> Iterator[bytes]:
        if record.get("encrypted"):
            return self._iter_encrypted(uid, record, start, end)
        return self._iter_plain(uid, record, start, end)

    def _iter_plain(self, uid: str, record: Dict[str, Any], start: int, end: int) -> Iterator[bytes]:
        length = end - start + 1
        blob_size = int(record.get("tg_size") or record.get("size") or 0)
        if length <= 0:
            return
        iterator = self.tg.open_stream(
            uid,
            int(record["channel_id"]),
            int(record["message_id"]),
            start,
            length,
            blob_size,
        )
        bridge = AsyncBridge(self.tg.loop, iterator)
        try:
            for chunk in bridge:
                yield chunk
        finally:
            bridge.close()

    def _iter_encrypted(self, uid: str, record: Dict[str, Any], start: int, end: int) -> Iterator[bytes]:
        key = self.vault.get(uid)
        if key is None:
            raise AppError("This file is encrypted and your vault is locked.", 423, "crypto")
        meta = record.get("enc") or {}
        plain_size = int(meta.get("plain_size") or record.get("size") or 0)
        chunk_size = int(meta.get("chunk_size") or self.cfg.crypto_chunk_size)
        blob_size = int(record.get("tg_size") or 0)
        box = self.crypto.for_chunk(chunk_size)
        if end >= plain_size:
            end = plain_size - 1
        if end < start:
            return
        first = start // chunk_size
        last = end // chunk_size
        for index in range(first, last + 1):
            offset = box.record_offset(index)
            length = box.record_size(index, plain_size)
            blob = self.tg.call(
                self.tg.fetch_blob_range(
                    uid,
                    int(record["channel_id"]),
                    int(record["message_id"]),
                    offset,
                    length,
                    blob_size,
                ),
                timeout=600,
            )
            plain = box.decrypt_record(blob, key, index, plain_size)
            record_start = index * chunk_size
            low = max(start, record_start) - record_start
            high = min(end + 1, record_start + len(plain)) - record_start
            if high > low:
                yield plain[low:high]

    def read_head(self, uid: str, record: Dict[str, Any], length: int = 512) -> bytes:
        size = int(record.get("tg_size") or record.get("size") or 0)
        if size <= 0:
            return b""
        length = min(length, size)
        return self.tg.call(
            self.tg.fetch_blob_range(
                uid,
                int(record["channel_id"]),
                int(record["message_id"]),
                0,
                length,
                size,
            ),
            timeout=120,
        )

DOWNLOADS = DownloadManager(CFG, TG, CRYPTO, VAULT)

from urllib.parse import quote as urlquote

UPTIME_START = time.time()


def _package_version(name: str) -> str:
    try:
        return pkg_version(name)
    except (PackageNotFoundError, ValueError):
        return "?"


def probe_write(path: str, payload: bytes) -> Tuple[bool, str]:
    try:
        with open(path, "wb") as fh:
            fh.write(payload)
        size = os.path.getsize(path)
        with open(path, "rb") as fh:
            back = fh.read()
        os.unlink(path)
        if size != len(payload) or back != payload:
            return (False, f"short write: {size} of {len(payload)} bytes")
        return (True, f"wrote and read back {size} bytes")
    except OSError as exc:
        return (False, f"{type(exc).__name__}: {exc.strerror or exc} ({os.path.basename(path)})")


def run_selftest(uid: str) -> List[Dict[str, Any]]:
    checks: List[Dict[str, Any]] = []
    blob = os.urandom(1_500_000)
    ok_flag, detail = probe_write(os.path.join(STORAGE.temp_dir, f"selftest-{uuid.uuid4().hex}.bin"), blob)
    checks.append({"name": "temp dir: 1.5 MB write, read back, delete", "ok": ok_flag, "detail": detail})

    ok_flag, detail = probe_write(os.path.join(STORAGE.user_dir(uid), f"selftest-{uuid.uuid4().hex}.bin"), blob[:200_000])
    checks.append({"name": "user dir: 200 KB write, read back, delete", "ok": ok_flag, "detail": detail})

    try:
        UserStore(uid).update("settings", lambda d: d.__setitem__("selftest_at", now_ts()))
        checks.append({"name": "JSON write (settings.json)", "ok": True, "detail": "ok"})
    except Exception as exc:
        checks.append({"name": "JSON write (settings.json)", "ok": False,
                       "detail": f"{type(exc).__name__}: {exc}"})

    has_session = TG.has_session(uid)
    checks.append({"name": "Telegram session file", "ok": has_session,
                   "detail": "present" if has_session else "missing - log in again"})

    status = TG.status(uid)
    checks.append({
        "name": "Telegram client",
        "ok": bool(status.get("authorized")),
        "detail": status.get("error") or ("authorized" if status.get("authorized") else "not authorized"),
    })

    try:
        usage = shutil.disk_usage(STORAGE.root)
        checks.append({"name": "free disk space", "ok": usage.free > 200 * 1024 * 1024,
                       "detail": f"{human_bytes(usage.free)} free"})
    except OSError as exc:
        checks.append({"name": "free disk space", "ok": False, "detail": str(exc)})

    sample = next(iter(UserStore(uid).files().values()), None)
    if sample:
        name = sample.get("name", "file")
        try:
            total = int(sample.get("size") or 1)
            stream = DOWNLOADS.iter_range(uid, sample, 0, min(4095, max(0, total - 1)))
            head = b""
            for piece in stream:
                head = piece
                break
            closer = getattr(stream, "close", None)
            if closer:
                closer()
            checks.append({"name": f"download probe ({name})", "ok": len(head) > 0,
                           "detail": f"read {len(head)} bytes from Telegram"})
        except Exception as exc:
            checks.append({"name": f"download probe ({name})", "ok": False,
                           "detail": friendly_tg_error(exc)})

    return checks


def self_diagnostics(uid: str, max_content_length: Optional[int]) -> Dict[str, Any]:
    def writable(path: str) -> bool:
        probe = os.path.join(path, f".probe-{uuid.uuid4().hex[:8]}")
        try:
            with open(probe, "w", encoding="utf-8") as fh:
                fh.write("x")
            os.unlink(probe)
            return True
        except OSError:
            return False

    return {
        "app": {
            "version": CFG.version,
            "build": CFG.build_stamp,
            "debug": CFG.debug,
            "uptime_seconds": int(time.time() - UPTIME_START),
        },
        "runtime": {
            "python": sys.version.split()[0],
            "platform": sys.platform,
            "flask": _package_version("flask"),
            "werkzeug": _package_version("werkzeug"),
            "telethon": _package_version("telethon"),
            "cryptography": _package_version("cryptography"),
        },
        "storage": {
            "data_dir": os.path.basename(STORAGE.root) or ".",
            "temp_dir": os.path.relpath(STORAGE.temp_dir, STORAGE.root),
            "data_writable": writable(STORAGE.root),
            "temp_writable": writable(STORAGE.temp_dir),
            "max_upload_bytes": CFG.max_upload_bytes,
            "max_content_length": max_content_length,
            "flock": bool(STORAGE._flock_ok),
        },
        "telegram": {
            "configured": CFG.telegram_configured,
            "source": CFG.telegram_source,
            "session_present": TG.has_session(uid),
        },
        "errors": ERRORS.snapshot(20),
    }

def create_app() -> Flask:
    app = Flask(__name__)
    app.config.update(
        SECRET_KEY=load_secret_key(),
        SESSION_COOKIE_NAME="teledrive_session",
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=CFG.cookie_secure,
        PERMANENT_SESSION_LIFETIME=CFG.session_lifetime,
        MAX_CONTENT_LENGTH=CFG.max_upload_bytes + (8 * 1024 * 1024),
        MAX_FORM_MEMORY_SIZE=64 * 1024 * 1024,
        JSON_SORT_KEYS=False,
        TEMPLATES_AUTO_RELOAD=False,
    )

    def wants_json() -> bool:
        if request.path.startswith("/api/"):
            return True
        accept = request.headers.get("Accept", "")
        return "application/json" in accept and "text/html" not in accept

    def ok(payload: Optional[Dict[str, Any]] = None, status: int = 200):
        body = {"ok": True}
        if payload:
            body.update(payload)
        return jsonify(body), status

    def fail(message: str, status: int = 400, code: str = "error"):
        return jsonify({"ok": False, "error": message, "code": code}), status

    def current_uid() -> Optional[str]:
        uid = session.get("uid")
        if not uid:
            return None
        user, healthy = AUTH.get_checked(uid)
        if user:
            return uid
        if not healthy:
            log.warning("users.json could not be read; keeping the session for %s", uid)
            return uid
        session.clear()
        return None

    def require_uid() -> str:
        uid = current_uid()
        if not uid:
            raise AppError("Your session expired. Sign in again.", 401, "auth")
        return uid

    def is_owner(uid: str) -> bool:
        user = AUTH.get(uid) or {}
        return user.get("role") == "owner"

    def require_owner() -> str:
        uid = require_uid()
        if not is_owner(uid):
            raise AppError(
                "Only the account that set up this server can change the Telegram API credentials.",
                403, "owner",
            )
        return uid

    def body_json() -> Dict[str, Any]:
        if request.is_json:
            data = request.get_json(silent=True)
            return data if isinstance(data, dict) else {}
        return request.form.to_dict()

    def client_ip() -> str:
        forwarded = request.headers.get("X-Forwarded-For", "")
        if forwarded:
            return forwarded.split(",")[0].strip()
        return request.remote_addr or "unknown"

    def render_page(template: str, **context):
        context.setdefault("app_name", CFG.app_name)
        context.setdefault("version", CFG.version)
        context.setdefault("build", CFG.build_stamp)
        return render_template_string(template, **context)

    def render_shell(view: str, folder: str = ROOT_ID, query: str = ""):
        uid = current_uid()
        if not uid:
            return redirect("/login")
        settings = UserStore(uid).settings()
        bootstrap = {
            "view": view,
            "folder": folder,
            "query": query,
            "csrf": session.get("csrf", ""),
            "user": {"id": uid, "username": (AUTH.get(uid) or {}).get("username", "")},
            "settings": {
                "encrypt_uploads": bool(settings.get("encrypt_uploads")),
                "chunk_kb": int(settings.get("chunk_kb") or CFG.upload_part_kb),
                "concurrency": int(settings.get("concurrency") or CFG.upload_concurrency),
                "sort": settings.get("sort") or "name",
                "view_mode": settings.get("view") or "grid",
            },
            "limits": {
                "max_upload_bytes": CFG.max_upload_bytes,
                "part_kb": CFG.upload_part_kb,
                "download_request_size": CFG.download_request_size,
            },
            "telegram_configured": CFG.telegram_configured,
            "telegram_source": CFG.telegram_source,
            "version": CFG.version,
            "build": CFG.build_stamp,
        }
        return render_page(
            TPL_SHELL,
            css=CSS_APP,
            js=JS_APP,
            bootstrap=json.dumps(bootstrap),
            csrf=session.get("csrf", ""),
            active=view,
            username=bootstrap["user"]["username"],
        )

    @app.before_request
    def _before():
        session.permanent = True
        if "csrf" not in session:
            session["csrf"] = SECURITY.new_token()

        if request.path.startswith("/api/"):
            if not SECURITY.allow(f"api:{client_ip()}", CFG.api_rate_limit, CFG.api_rate_window):
                return fail("Too many requests. Slow down.", 429, "rate")

        if request.method in ("POST", "PUT", "PATCH", "DELETE"):
            if not SECURITY.allow(f"post:{client_ip()}", CFG.api_rate_limit, CFG.api_rate_window):
                return fail("Too many requests. Slow down.", 429, "rate")
            token = request.headers.get("X-CSRF-Token") or request.form.get("_csrf") or ""
            if not SECURITY.same(token, session.get("csrf", "")):
                if wants_json():
                    return fail("Invalid or missing CSRF token. Reload the page and retry.", 400, "csrf")
                return render_page(
                    TPL_AUTH, css=CSS_AUTH, mode="login",
                    error="That form was stale. Your details are filled in — press Sign in again.",
                    csrf=session.get("csrf", ""), first_user=False,
                    username=request.form.get("username", ""),
                ), 400
        return None

    @app.after_request
    def _after(response):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        if request.path.startswith(("/api/", "/d/", "/s/")):
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    @app.errorhandler(AppError)
    def _app_error(exc: AppError):
        if wants_json():
            return fail(exc.message, exc.status, exc.code)
        return render_page(TPL_ERROR, css=CSS_AUTH, title="Request failed",
                           message=exc.message, status=exc.status), exc.status

    @app.errorhandler(413)
    def _too_large(_exc):
        message = f"That upload is larger than the {human_bytes(CFG.max_upload_bytes)} limit."
        if wants_json():
            return fail(message, 413, "size")
        return render_page(TPL_ERROR, css=CSS_AUTH, title="Upload too large",
                           message=message, status=413), 413

    @app.errorhandler(404)
    def _not_found(_exc):
        if wants_json():
            return fail("Not found.", 404, "not_found")
        return render_page(TPL_ERROR, css=CSS_AUTH, title="Not found",
                           message="That page does not exist.", status=404), 404

    @app.errorhandler(Exception)
    def _unhandled(exc: Exception):
        trace = traceback.format_exc()
        error_id = ERRORS.add(request.path, request.method, exc, trace, session.get("uid"))
        log.error("%s on %s %s\n%s", error_id, request.method, request.path, trace)
        uid_now = current_uid()
        message = (
            f"Server error {error_id}: {type(exc).__name__}: {str(exc)[:200]}"
            if (CFG.debug or (uid_now and is_owner(uid_now)))
            else f"Something went wrong (reference {error_id})."
        )
        if wants_json():
            payload = {"ok": False, "error": message, "code": "internal", "error_id": error_id}
            uid_now = current_uid()
            if CFG.debug or (uid_now and is_owner(uid_now)):
                payload["detail"] = f"{type(exc).__name__}: {str(exc)[:400]}"
            return jsonify(payload), 500
        return render_page(TPL_ERROR, css=CSS_AUTH, title=f"Server error {error_id}",
                           message=message, status=500), 500

    @app.get("/")
    def landing():
        if current_uid():
            return redirect("/dashboard")
        return render_page(TPL_LANDING, css=CSS_AUTH, version=CFG.version, build=CFG.build_stamp)

    @app.get("/login")
    def login_page():
        if current_uid():
            return redirect("/dashboard")
        return render_page(TPL_AUTH, css=CSS_AUTH, mode="login", error=None,
                           csrf=session.get("csrf", ""), first_user=AUTH.count() == 0, username="")

    @app.get("/register")
    def register_page():
        if current_uid():
            return redirect("/dashboard")
        return render_page(TPL_AUTH, css=CSS_AUTH, mode="register", error=None,
                           csrf=session.get("csrf", ""), first_user=AUTH.count() == 0, username="")

    @app.post("/login")
    def login_submit():
        if not SECURITY.allow(f"login:{client_ip()}", CFG.login_rate_limit, CFG.login_rate_window):
            return render_page(TPL_AUTH, css=CSS_AUTH, mode="login",
                               error="Too many attempts. Wait a few minutes.",
                               csrf=session.get("csrf", ""), first_user=AUTH.count() == 0,
                               username=request.form.get("username", "")), 429
        username = (request.form.get("username") or "").strip()
        password = request.form.get("password") or ""
        user = AUTH.authenticate(username, password)
        if not user:
            return render_page(TPL_AUTH, css=CSS_AUTH, mode="login",
                               error="Wrong username or password.",
                               csrf=session.get("csrf", ""), first_user=AUTH.count() == 0,
                               username=username), 401
        session.clear()
        session["uid"] = user["id"]
        session["csrf"] = SECURITY.new_token()
        session.permanent = True
        UserStore(user["id"]).log_event("auth", "Signed in")
        return redirect("/dashboard")

    @app.post("/register")
    def register_submit():
        if not SECURITY.allow(f"login:{client_ip()}", CFG.login_rate_limit, CFG.login_rate_window):
            return render_page(TPL_AUTH, css=CSS_AUTH, mode="register",
                               error="Too many attempts. Wait a few minutes.",
                               csrf=session.get("csrf", ""), first_user=AUTH.count() == 0,
                               username=request.form.get("username", "")), 429
        username = (request.form.get("username") or "").strip()
        password = request.form.get("password") or ""
        confirm = request.form.get("confirm") or ""
        if password != confirm:
            return render_page(TPL_AUTH, css=CSS_AUTH, mode="register",
                               error="The two passwords do not match.",
                               csrf=session.get("csrf", ""), first_user=AUTH.count() == 0,
                               username=username), 400
        try:
            user = AUTH.register(username, password)
        except AppError as exc:
            return render_page(TPL_AUTH, css=CSS_AUTH, mode="register", error=exc.message,
                               csrf=session.get("csrf", ""), first_user=AUTH.count() == 0,
                               username=username), exc.status
        session.clear()
        session["uid"] = user["id"]
        session["csrf"] = SECURITY.new_token()
        session.permanent = True
        if user.get("role") == "owner" and not CFG.telegram_configured:
            return redirect("/setup")
        return redirect("/connect")

    @app.post("/logout")
    def logout():
        uid = current_uid()
        if uid:
            VAULT.drop(uid)
            UserStore(uid).log_event("auth", "Signed out")
        session.clear()
        return redirect("/login")

    @app.get("/setup")
    def setup_page():
        uid = current_uid()
        if not uid:
            return redirect("/login")
        if not is_owner(uid):
            return redirect("/connect")
        return render_page(
            TPL_SETUP, css=CSS_CONNECT,
            js=JS_SETUP.replace("__CSRF__", session.get("csrf", "")),
            telegram_configured=CFG.telegram_configured,
            telegram_source=CFG.telegram_source,
            telegram_env_locked=CFG.telegram_env_locked,
            api_id=CFG.tg_api_id() or "",
            api_hash_hint=CFG.hash_hint(),
            owner=is_owner(uid),
            username=(AUTH.get(uid) or {}).get("username", ""),
            version=CFG.version, build=CFG.build_stamp,
        )

    @app.get("/connect")
    def connect_page():
        uid = current_uid()
        if not uid:
            return redirect("/login")
        return render_page(
            TPL_CONNECT, css=CSS_CONNECT,
            js=JS_CONNECT.replace("__CSRF__", session.get("csrf", "")),
            csrf=session.get("csrf", ""),
            telegram_configured=CFG.telegram_configured,
            telegram_error=CFG.telegram_error(),
            owner=is_owner(uid),
            username=(AUTH.get(uid) or {}).get("username", ""),
            version=CFG.version, build=CFG.build_stamp,
        )

    @app.get("/dashboard")
    def page_dashboard():
        return render_shell("dashboard")

    @app.get("/files")
    @app.get("/files/<folder_id>")
    def page_files(folder_id: str = ROOT_ID):
        uid = current_uid()
        if not uid:
            return redirect("/login")
        try:
            folder = FILES.resolve_folder(uid, folder_id)
        except AppError:
            folder = ROOT_ID
        return render_shell("files", folder=folder)

    @app.get("/recent")
    def page_recent():
        return render_shell("recent")

    @app.get("/favorites")
    def page_favorites():
        return render_shell("favorites")

    @app.get("/trash")
    def page_trash():
        return render_shell("trash")

    @app.get("/uploads")
    def page_uploads():
        return render_shell("uploads")

    @app.get("/settings")
    def page_settings():
        return render_shell("settings")

    @app.get("/api/tg/status")
    def api_tg_status():
        uid = require_uid()
        status = TG.status(uid)
        return ok({"status": status, "has_session": TG.has_session(uid)})

    @app.post("/api/tg/phone")
    def api_tg_phone():
        uid = require_uid()
        phone = (body_json().get("phone") or "").strip()
        result = TG.start_login(uid, phone)
        return ok({"step": result})

    @app.post("/api/tg/code")
    def api_tg_code():
        uid = require_uid()
        code = (body_json().get("code") or "").strip()
        result = TG.submit_code(uid, code)
        return ok({"step": result})

    @app.post("/api/tg/password")
    def api_tg_password():
        uid = require_uid()
        password = body_json().get("password") or ""
        result = TG.submit_password(uid, password)
        return ok({"step": result})

    @app.post("/api/tg/cancel")
    def api_tg_cancel():
        uid = require_uid()
        return ok({"step": TG.cancel_login(uid)})

    @app.post("/api/tg/disconnect")
    def api_tg_disconnect():
        uid = require_uid()
        revoke = bool(body_json().get("revoke"))
        result = TG.disconnect(uid, revoke)
        return ok(result)

    @app.post("/api/tg/reconnect")
    def api_tg_reconnect():
        uid = require_uid()
        return ok(TG.reconnect(uid))

    @app.get("/api/tg/verify")
    def api_tg_verify():
        uid = require_uid()
        file_id = request.args.get("file_id", "")
        record = FILES.store(uid).files().get(file_id)
        if not record:
            raise AppError("File not found.", 404)
        result = TG.verify_message(uid, int(record["channel_id"]), int(record["message_id"]))
        return ok({"telegram": result, "recorded_size": record.get("tg_size", record.get("size"))})

    def instance_payload() -> Dict[str, Any]:
        return {
            "configured": CFG.telegram_configured,
            "source": CFG.telegram_source,
            "env_locked": CFG.telegram_env_locked,
            "api_id": CFG.tg_api_id(),
            "api_hash_set": bool(CFG.tg_api_hash),
            "api_hash_hint": CFG.hash_hint(),
            "error": CFG.telegram_error(),
            "can_edit": is_owner(require_uid()),
        }

    @app.get("/api/instance")
    def api_instance_get():
        require_uid()
        return ok({"instance": instance_payload()})

    @app.post("/api/setup/web/start")
    def api_setup_web_start():
        uid = require_owner()
        if not SECURITY.allow(f"weblogin:{uid}", 6, 900):
            raise AppError("Too many attempts. Wait 15 minutes and try again.", 429, "rate")
        data = body_json()
        return ok({"web": WEBFETCH.start(uid, data.get("phone") or "")})

    @app.post("/api/setup/web/verify")
    def api_setup_web_verify():
        uid = require_owner()
        if not SECURITY.allow(f"webcode:{uid}", 6, 900):
            raise AppError("Too many attempts. Wait 15 minutes and try again.", 429, "rate")
        data = body_json()
        result = WEBFETCH.verify(uid, data.get("code") or "")
        UserStore(uid).log_event("server", "Telegram API pair fetched from my.telegram.org")
        result["instance"] = instance_payload()
        return ok(result)

    @app.post("/api/setup/web/cancel")
    def api_setup_web_cancel():
        uid = require_owner()
        WEBFETCH.drop(uid)
        return ok({"cancelled": True})

    @app.post("/api/instance/credentials")
    def api_instance_set():
        uid = require_owner()
        if not SECURITY.allow(f"creds:{client_ip()}", 20, 300):
            raise AppError("Too many attempts. Wait a few minutes.", 429, "rate")
        data = body_json()
        api_id = data.get("api_id")
        api_hash = data.get("api_hash")
        if api_hash is None or (isinstance(api_hash, str) and not api_hash.strip()):
            api_hash = CFG.tg_api_hash
        CFG.save_credentials(api_id, api_hash or "")
        TG.drop_clients()
        UserStore(uid).log_event("server", "Telegram API credentials updated from the web UI")
        return ok({"instance": instance_payload()})

    @app.post("/api/instance/clear")
    def api_instance_clear():
        uid = require_owner()
        CFG.clear_credentials()
        TG.drop_clients()
        UserStore(uid).log_event("server", "Telegram API credentials cleared")
        return ok({"instance": instance_payload()})

    @app.get("/api/diagnostics")
    def api_diagnostics():
        uid = require_owner()
        return ok({"diagnostics": self_diagnostics(uid, app.config.get("MAX_CONTENT_LENGTH"))})

    @app.post("/api/diagnostics/clear")
    def api_diagnostics_clear():
        require_owner()
        ERRORS.clear()
        return ok({"cleared": True})

    @app.post("/api/selftest")
    def api_selftest():
        uid = require_owner()
        return ok({"checks": run_selftest(uid), "errors": ERRORS.snapshot(10)})

    @app.get("/api/list")
    def api_list():
        uid = require_uid()
        view = (request.args.get("view") or "files").strip()
        if view not in ("files", "recent", "favorites", "trash", "search"):
            view = "files"
        folder = request.args.get("folder") or ROOT_ID
        result = FILES.list_view(
            uid,
            view=view,
            folder=folder,
            query=request.args.get("q", ""),
            sort=request.args.get("sort", "name"),
            direction=request.args.get("dir", "asc"),
        )
        return ok(result)

    @app.get("/api/folders")
    def api_folders():
        uid = require_uid()
        return ok({"tree": FILES.folder_tree(uid), "root": ROOT_ID})

    @app.post("/api/folders/create")
    def api_create_folder():
        uid = require_uid()
        data = body_json()
        folder = FILES.create_folder(uid, data.get("name", ""), data.get("parent") or ROOT_ID)
        return ok({"folder": folder})

    @app.get("/api/file/ready")
    def api_file_ready():
        uid = require_uid()
        record = FILES.store(uid).files().get(request.args.get("id", ""))
        if not record:
            raise AppError("File not found.", 404)
        size = int(record.get("size") or 0)
        if size <= 0:
            raise AppError("This file has no content indexed.", 409)
        if not TG.has_session(uid):
            raise AppError("The Telegram session for this account is missing. Open Connect and log in again.", 409)
        stream = None
        try:
            stream = DOWNLOADS.iter_range(uid, record, 0, min(4095, size - 1))
            next(stream)
        except StopIteration:
            raise AppError("This file is empty on the Telegram side.", 502)
        except AppError:
            raise
        except Exception as exc:
            raise AppError("Telegram could not serve this file: " + friendly_tg_error(exc), 502, "telegram")
        finally:
            close = getattr(stream, "close", None) if stream is not None else None
            if close:
                try:
                    close()
                except Exception:
                    pass
        return ok({"ready": True, "size": size, "encrypted": bool(record.get("encrypted"))})

    @app.get("/api/file/text")
    def api_file_text():
        uid = require_uid()
        file_id = request.args.get("id", "")
        return ok({"file": FILES.read_text(uid, file_id)})

    @app.post("/api/file/content")
    def api_file_content():
        uid = require_uid()
        data = body_json()
        text = data.get("text")
        if not isinstance(text, str):
            raise AppError("Nothing to save.")
        record = FILES.save_text(uid, str(data.get("id", "")), text)
        return ok({"file": FILES._file_entry(record, set(UserStore(uid).favorites()))})

    @app.post("/api/rename")
    def api_rename():
        uid = require_uid()
        data = body_json()
        result = FILES.rename(uid, str(data.get("id", "")), data.get("name", ""))
        return ok(result)

    @app.post("/api/move")
    def api_move():
        uid = require_uid()
        data = body_json()
        result = FILES.move(uid, data.get("ids") or [], data.get("target") or ROOT_ID)
        return ok(result)

    @app.post("/api/copy")
    def api_copy():
        uid = require_uid()
        data = body_json()
        result = FILES.copy(uid, data.get("ids") or [], data.get("target") or ROOT_ID)
        return ok(result)

    @app.post("/api/trash")
    def api_trash():
        uid = require_uid()
        data = body_json()
        return ok(FILES.trash_items(uid, data.get("ids") or []))

    @app.post("/api/restore")
    def api_restore():
        uid = require_uid()
        data = body_json()
        return ok(FILES.restore_items(uid, data.get("ids") or []))

    @app.post("/api/delete")
    def api_delete():
        uid = require_uid()
        data = body_json()
        return ok(FILES.delete_items(uid, data.get("ids") or []))

    @app.post("/api/favorite")
    def api_favorite():
        uid = require_uid()
        data = body_json()
        return ok(FILES.set_favorite(uid, data.get("ids") or [], bool(data.get("value", True))))

    @app.get("/api/stats")
    def api_stats():
        uid = require_uid()
        stats = FILES.stats(uid)
        stats["queue"] = UPLOADS.queue(uid)[:6]
        stats["active_uploads"] = UPLOADS.active_count(uid)
        stats["has_session"] = TG.has_session(uid)
        stats["vault_unlocked"] = VAULT.get(uid) is not None
        stats["limits"] = {"max_upload_bytes": CFG.max_upload_bytes}
        return ok({"stats": stats})

    @app.get("/api/activity")
    def api_activity():
        uid = require_uid()
        limit = clamp_int(request.args.get("limit"), 1, 200, 30)
        events = UserStore(uid).read("activity").get("events", [])[:limit]
        return ok({"events": events})

    @app.get("/api/settings")
    def api_settings_get():
        uid = require_uid()
        store = UserStore(uid)
        settings = store.settings()
        return ok({
            "settings": {
                "encrypt_uploads": bool(settings.get("encrypt_uploads")),
                "chunk_kb": int(settings.get("chunk_kb") or CFG.upload_part_kb),
                "concurrency": int(settings.get("concurrency") or CFG.upload_concurrency),
                "sort": settings.get("sort") or "name",
                "view_mode": settings.get("view") or "grid",
                "storage_channel_id": settings.get("storage_channel_id"),
                "storage_channel_title": settings.get("storage_channel_title"),
            },
            "crypto": {
                "available": CRYPTO_AVAILABLE,
                "unlocked": VAULT.get(uid) is not None,
                "configured": bool(settings.get("enc_salt")),
                "chunk_size": CRYPTO.chunk_size,
            },
            "server": {
                "version": CFG.version,
                "build": CFG.build_stamp,
                "max_upload_bytes": CFG.max_upload_bytes,
                "part_kb": CFG.upload_part_kb,
            },
            "telegram_configured": CFG.telegram_configured,
            "instance": instance_payload(),
        })

    @app.post("/api/settings")
    def api_settings_post():
        uid = require_uid()
        data = body_json()
        patch: Dict[str, Any] = {}
        if "encrypt_uploads" in data:
            enabled = bool(data.get("encrypt_uploads"))
            if enabled and not CRYPTO_AVAILABLE:
                raise AppError("The cryptography package is not installed on the server.", 400)
            if enabled and VAULT.get(uid) is None:
                raise AppError("Unlock the encryption vault first, then enable encryption.", 409)
            patch["encrypt_uploads"] = enabled
        if "chunk_kb" in data:
            patch["chunk_kb"] = clamp_int(data.get("chunk_kb"), 32, 512, CFG.upload_part_kb)
        if "concurrency" in data:
            patch["concurrency"] = clamp_int(data.get("concurrency"), 1, 8, CFG.upload_concurrency)
        if "sort" in data:
            patch["sort"] = str(data.get("sort")) if data.get("sort") in ("name", "size", "date", "type") else "name"
        if "view_mode" in data:
            patch["view_mode"] = str(data.get("view_mode")) if data.get("view_mode") in ("grid", "list") else "grid"
        if not patch:
            raise AppError("Nothing to update.")
        UserStore(uid).patch_settings(patch)
        return ok({"settings": patch})

    @app.post("/api/password")
    def api_password():
        uid = require_uid()
        data = body_json()
        AUTH.change_password(uid, data.get("current") or "", data.get("new") or "")
        UserStore(uid).log_event("auth", "Password changed")
        return ok({"changed": True})

    @app.get("/api/crypto/status")
    def api_crypto_status():
        uid = require_uid()
        settings = UserStore(uid).settings()
        return ok({"crypto": {
            "available": CRYPTO_AVAILABLE,
            "unlocked": VAULT.get(uid) is not None,
            "configured": bool(settings.get("enc_salt")),
            "encrypt_uploads": bool(settings.get("encrypt_uploads")),
            "chunk_size": CRYPTO.chunk_size,
        }})

    @app.post("/api/crypto/unlock")
    def api_crypto_unlock():
        uid = require_uid()
        if not CRYPTO_AVAILABLE:
            raise AppError("The cryptography package is not installed on the server.", 400)
        passphrase = body_json().get("passphrase") or ""
        if len(passphrase) < 8:
            raise AppError("Use a passphrase of at least 8 characters.")
        store = UserStore(uid)
        settings = store.settings()
        salt_hex = settings.get("enc_salt")
        if not salt_hex:
            salt = secrets.token_bytes(32)
            key = CryptoBox.derive_key(passphrase, salt)
            store.patch_settings({
                "enc_salt": salt.hex(),
                "enc_verifier": CryptoBox.verifier(key),
                "enc_created": now_ts(),
            })
            VAULT.put(uid, key)
            store.log_event("crypto", "Encryption vault created")
            return ok({"unlocked": True, "created": True})
        try:
            salt = binascii.unhexlify(salt_hex)
        except binascii.Error:
            raise AppError("The stored encryption salt is corrupt.", 500, "crypto")
        key = CryptoBox.derive_key(passphrase, salt)
        if not SECURITY.same(CryptoBox.verifier(key), settings.get("enc_verifier", "")):
            raise AppError("Wrong passphrase.", 403, "crypto")
        VAULT.put(uid, key)
        return ok({"unlocked": True, "created": False})

    @app.post("/api/crypto/lock")
    def api_crypto_lock():
        uid = require_uid()
        VAULT.drop(uid)
        return ok({"unlocked": False})

    @app.post("/api/upload")
    def api_upload():
        uid = require_uid()
        if not CFG.telegram_configured:
            raise AppError(CFG.telegram_error() or "Telegram is not configured.", 503)
        if not TG.has_session(uid):
            raise AppError("Connect your Telegram account before uploading.", 409, "telegram")
        upload = request.files.get("file")
        if upload is None:
            raise AppError("No file was sent.")
        folder = FILES.resolve_folder(uid, request.form.get("folder") or ROOT_ID)
        name = SECURITY.safe_name(upload.filename or "upload.bin")
        mime = (upload.mimetype or mimetypes.guess_type(name)[0] or "application/octet-stream")
        settings = UserStore(uid).settings()
        encrypt = bool(settings.get("encrypt_uploads"))
        if encrypt and VAULT.get(uid) is None:
            raise AppError("Encryption is enabled but the vault is locked. Unlock it in Settings.", 423, "crypto")
        job_id = new_id("j")
        try:
            ensure_dir(STORAGE.temp_dir, 0o700)
        except OSError as exc:
            raise AppError(
                f"The upload directory is not writable ({exc.strerror or exc}).", 507, "storage"
            )
        temp_path = os.path.join(STORAGE.temp_dir, f"{job_id}.part")
        if not SECURITY.within(STORAGE.temp_dir, temp_path):
            raise AppError("Invalid temporary path.", 400)
        try:
            upload.save(temp_path)
        except OSError as exc:
            raise AppError(
                f"Could not write the upload to disk ({exc.strerror or exc}). "
                "Check free space on the server.", 507, "storage"
            )
        try:
            size = os.path.getsize(temp_path)
            if size <= 0:
                raise AppError("The uploaded file is empty.")
            if size > CFG.max_upload_bytes:
                raise AppError(
                    f"That file is {human_bytes(size)}; the limit is {human_bytes(CFG.max_upload_bytes)}.", 413
                )
            job = UPLOADS.create(uid, temp_path, name, mime, size, folder, encrypt)
            UPLOADS.start(job)
            return ok({"job": UPLOADS.serialise(job)})
        except BaseException:
            try:
                os.unlink(temp_path)
            except OSError:
                pass
            raise

    @app.get("/api/upload/queue")
    def api_upload_queue():
        uid = require_uid()
        return ok({"jobs": UPLOADS.queue(uid)})

    @app.post("/api/upload/cancel")
    def api_upload_cancel():
        uid = require_uid()
        return ok(UPLOADS.cancel(uid, str(body_json().get("job", ""))))

    @app.post("/api/upload/retry")
    def api_upload_retry():
        uid = require_uid()
        return ok(UPLOADS.retry(uid, str(body_json().get("job", ""))))

    @app.post("/api/upload/clear")
    def api_upload_clear():
        uid = require_uid()
        return ok(UPLOADS.clear(uid, str(body_json().get("job", ""))))

    INLINE_TYPES = {
        "image/jpeg", "image/png", "image/gif", "image/webp", "image/bmp",
        "image/avif", "image/svg+xml", "video/mp4", "video/webm", "video/quicktime",
        "video/x-matroska", "audio/mpeg", "audio/ogg", "audio/wav", "audio/flac",
        "audio/mp4", "audio/webm", "application/pdf", "text/plain",
    }

    def _serve_file(file_id: str, inline: bool):
        uid = require_uid()
        record = FILES.store(uid).files().get(file_id)
        if not record:
            raise AppError("File not found.", 404)
        name = record.get("name", "download")
        mime = record.get("mime") or "application/octet-stream"
        size = int(record.get("size") or 0)
        if size <= 0:
            raise AppError("This file has no content indexed.", 409)

        if inline and mime not in INLINE_TYPES and not is_textual(mime, name):
            inline = False
        if inline and record.get("encrypted") and VAULT.get(uid) is None:
            raise AppError("This file is encrypted and the vault is locked.", 423, "crypto")

        try:
            span = parse_range_header(request.headers.get("Range"), size)
        except AppError:
            return Response(status=416, headers={"Content-Range": f"bytes */{size}"})

        if span:
            start, end = span
            status = 206
            content_length = end - start + 1
        else:
            start, end = 0, size - 1
            status = 200
            content_length = size

        disposition = "inline" if inline else "attachment"
        ascii_name = re.sub(r"[^A-Za-z0-9._-]", "_", name) or "download"
        if inline and is_textual(mime, name):
            mime = "text/plain; charset=utf-8"
        headers = {
            "Content-Type": mime,
            "Content-Length": str(content_length),
            "Accept-Ranges": "bytes",
            "Content-Disposition": f"{disposition}; filename=\"{ascii_name}\"; filename*=UTF-8''{urlquote(name)}",
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        }
        if inline:
            headers["Content-Security-Policy"] = "sandbox; default-src 'none'; img-src 'self' data:; media-src 'self'"
        if status == 206:
            headers["Content-Range"] = f"bytes {start}-{end}/{size}"

        if not TG.has_session(uid):
            raise AppError(
                "The Telegram session for this account is missing. Open Connect and log in again.", 409, "telegram"
            )

        generator = None
        try:
            generator = DOWNLOADS.iter_range(uid, record, start, end)
            first = next(generator)
        except StopIteration:
            raise AppError("This file is empty on the Telegram side.", 502)
        except AppError:
            raise
        except Exception as exc:
            log.warning("streamed download failed for %s: %s", file_id, exc)
            close = getattr(generator, "close", None) if generator is not None else None
            if close:
                try:
                    close()
                except Exception:
                    pass
            blob_size = int(record.get("tg_size") or size or 0)
            if not record.get("encrypted") and blob_size <= 32 * 1024 * 1024:
                try:
                    blob = TG.fetch_file_bytes(uid, int(record["channel_id"]), int(record["message_id"]))
                except Exception as exc2:
                    raise AppError(
                        "Telegram could not serve this file: " + friendly_tg_error(exc2), 502, "telegram"
                    )
                body = blob[start:end + 1]
                headers["Content-Length"] = str(len(body))
                return Response(body, status=status, headers=headers)
            raise AppError("Telegram could not serve this file: " + friendly_tg_error(exc), 502, "telegram")

        def stream():
            try:
                yield first
                for chunk in generator:
                    yield chunk
            except (GeneratorExit, BrokenPipeError, ConnectionResetError):
                raise
            finally:
                close = getattr(generator, "close", None)
                if close:
                    try:
                        close()
                    except Exception:
                        pass

        return Response(stream_with_context(stream()), status=status, headers=headers)

    @app.get("/d/<file_id>")
    def download_file(file_id: str):
        return _serve_file(file_id, inline=False)

    @app.get("/s/<file_id>")
    def stream_file(file_id: str):
        return _serve_file(file_id, inline=True)

    @app.get("/api/health")
    def api_health():
        return ok({
            "app": CFG.app_name,
            "version": CFG.version,
            "build": CFG.build_stamp,
            "uptime": int(time.time() - UPTIME_START),
            "telegram_configured": CFG.telegram_configured,
            "crypto_available": CRYPTO_AVAILABLE,
            "debug": CFG.debug,
            "accounts": AUTH.count(),
        })

    return app

CSS_AUTH = r"""
:root{
  --bg:#090B10; --panel:rgba(255,255,255,.042); --line:rgba(255,255,255,.072);
  --text:#E8ECF4; --muted:#8B93A5; --accent:#8B6BFF; --accent2:#35D6E8;
  --danger:#FF7A85; --radius:18px;
}
*{box-sizing:border-box}
html,body{margin:0;padding:0;min-height:100%}
body{
  font-family:"Inter","Segoe UI",system-ui,-apple-system,"Helvetica Neue",Arial,sans-serif;
  background:var(--bg); color:var(--text); -webkit-font-smoothing:antialiased;
  display:flex; align-items:safe center; justify-content:center; min-height:100vh; padding:32px 18px;
  position:relative; overflow-x:hidden;
}
.wrap{margin:auto 0}
body::before,body::after{
  content:""; position:fixed; border-radius:50%; filter:blur(90px); z-index:0; pointer-events:none;
}
body::before{width:520px;height:520px;background:rgba(124,92,255,.28);top:-160px;left:-120px}
body::after{width:460px;height:460px;background:rgba(34,211,238,.16);bottom:-180px;right:-120px}
.wrap{position:relative;z-index:1;width:100%;max-width:440px}
.wrap.wide{max-width:960px}
.card{
  background:linear-gradient(180deg,rgba(255,255,255,.07),rgba(255,255,255,.028));
  border:1px solid var(--line); border-radius:var(--radius); padding:34px 30px;
  box-shadow:0 30px 80px -30px rgba(0,0,0,.9), inset 0 1px 0 rgba(255,255,255,.06);
  backdrop-filter:blur(18px);
}
.brand{display:flex;align-items:center;gap:11px;margin-bottom:22px}
.mark{
  width:38px;height:38px;border-radius:12px;display:grid;place-items:center;font-weight:800;font-size:17px;
  background:linear-gradient(135deg,var(--accent),var(--accent2)); color:#08090c;
}
.brand h1{font-size:17px;margin:0;letter-spacing:.2px}
.brand span{display:block;font-size:11px;color:var(--muted);font-weight:500;letter-spacing:.8px;text-transform:uppercase}
h2.title{font-size:24px;margin:0 0 6px;letter-spacing:-.3px}
p.sub{margin:0 0 24px;color:var(--muted);font-size:13.5px;line-height:1.55}
label{display:block;font-size:12px;font-weight:600;color:var(--muted);margin:0 0 7px;letter-spacing:.3px}
input[type=text],input[type=password],input[type=tel],input[type=email]{
  width:100%;padding:12px 14px;border-radius:11px;border:1px solid var(--line);
  background:rgba(0,0,0,.35);color:var(--text);font-size:14px;outline:none;transition:.18s;
  font-family:inherit;
}
input:focus{border-color:rgba(124,92,255,.75);box-shadow:0 0 0 3px rgba(124,92,255,.16)}
.field{margin-bottom:16px}
button{font-family:inherit}
.btn{
  width:100%;padding:12px 16px;border-radius:11px;border:1px solid transparent;cursor:pointer;
  font-size:14px;font-weight:650;letter-spacing:.2px;transition:.18s;
  background:linear-gradient(135deg,var(--accent),#5b8bff); color:#fff;
}
.btn:hover{transform:translateY(-1px);box-shadow:0 12px 28px -14px rgba(124,92,255,.9)}
.btn:disabled{opacity:.55;cursor:not-allowed;transform:none;box-shadow:none}
.btn.ghost{background:transparent;border-color:var(--line);color:var(--text)}
.btn.ghost:hover{background:rgba(255,255,255,.05);box-shadow:none}
.alert{
  border-radius:11px;padding:11px 13px;font-size:13px;margin-bottom:16px;line-height:1.45;
  background:rgba(248,113,113,.12);border:1px solid rgba(248,113,113,.32);color:#ffc9c9;
}
.alert.info{background:rgba(34,211,238,.10);border-color:rgba(34,211,238,.28);color:#b6f0fb}
.alert.ok{background:rgba(52,211,153,.10);border-color:rgba(52,211,153,.28);color:#b7f7dc}
.foot{margin-top:18px;text-align:center;font-size:12.5px;color:var(--muted)}
.foot a{color:#b9aaff;text-decoration:none}
.foot a:hover{text-decoration:underline}
.stamp{margin-top:22px;text-align:center;font-size:11px;color:#4d5666;letter-spacing:.4px}
.hero{text-align:center}
.hero h2{font-size:34px;line-height:1.15;margin:0 0 14px;letter-spacing:-.8px}
.hero h2 em{font-style:normal;background:linear-gradient(135deg,#a78bfa,#22d3ee);-webkit-background-clip:text;background-clip:text;color:transparent}
.hero p{color:var(--muted);font-size:14.5px;line-height:1.65;margin:0 auto 26px;max-width:520px}
.hero .actions{display:flex;gap:12px;justify-content:center;flex-wrap:wrap}
.hero .actions .btn{width:auto;padding:12px 22px;text-decoration:none;display:inline-block}
.grid3{display:grid;grid-template-columns:repeat(3,1fr);gap:14px;margin-top:30px}
.grid3 .tile{border:1px solid var(--line);border-radius:14px;padding:16px;background:rgba(255,255,255,.03)}
.grid3 h3{margin:0 0 6px;font-size:13.5px}
.grid3 p{margin:0;font-size:12.5px;color:var(--muted);line-height:1.5}
@media(max-width:640px){.grid3{grid-template-columns:1fr}.card{padding:26px 20px}.hero h2{font-size:26px}}
"""

CSS_CONNECT = r"""
:root{
  --bg:#090B10; --line:rgba(255,255,255,.072); --text:#E8ECF4; --muted:#8B93A5;
  --accent:#8B6BFF; --accent2:#35D6E8; --ok:#3DDC97; --danger:#FF7A85;
}
*{box-sizing:border-box}
body{
  margin:0;min-height:100vh;background:var(--bg);color:var(--text);
  font-family:"Inter","Segoe UI",system-ui,-apple-system,Arial,sans-serif;
  display:flex;align-items:safe center;justify-content:center;padding:30px 16px;
  position:relative;overflow-x:hidden;
}
body::before{content:"";position:fixed;width:560px;height:560px;border-radius:50%;filter:blur(100px);
  background:rgba(124,92,255,.25);top:-200px;left:-140px;pointer-events:none}
.wrap{position:relative;z-index:1;width:100%;max-width:560px;margin:auto 0}
.card{background:linear-gradient(180deg,rgba(255,255,255,.07),rgba(255,255,255,.028));
  border:1px solid var(--line);border-radius:18px;padding:30px;
  box-shadow:0 30px 80px -30px rgba(0,0,0,.9);backdrop-filter:blur(18px)}
.brand{display:flex;align-items:center;gap:11px;margin-bottom:20px}
.mark{width:38px;height:38px;border-radius:12px;display:grid;place-items:center;font-weight:800;
  background:linear-gradient(135deg,var(--accent),var(--accent2));color:#08090c}
.brand h1{font-size:16px;margin:0}
.brand span{display:block;font-size:11px;color:var(--muted);text-transform:uppercase;letter-spacing:.8px}
h2{font-size:21px;margin:0 0 8px;letter-spacing:-.2px}
p.sub{margin:0 0 22px;color:var(--muted);font-size:13.5px;line-height:1.6}
.steps{display:flex;gap:8px;margin:0 0 24px}
.step{flex:1;height:4px;border-radius:99px;background:rgba(255,255,255,.09)}
.step.on{background:linear-gradient(90deg,var(--accent),var(--accent2))}
.step.done{background:rgba(52,211,153,.75)}
label{display:block;font-size:12px;font-weight:600;color:var(--muted);margin-bottom:7px}
input{width:100%;padding:12px 14px;border-radius:11px;border:1px solid var(--line);
  background:rgba(0,0,0,.35);color:var(--text);font-size:14px;outline:none;font-family:inherit}
input:focus{border-color:rgba(124,92,255,.75);box-shadow:0 0 0 3px rgba(124,92,255,.16)}
.field{margin-bottom:16px}
.btn{width:100%;padding:12px 16px;border-radius:11px;border:1px solid transparent;cursor:pointer;
  font-size:14px;font-weight:650;background:linear-gradient(135deg,var(--accent),#5b8bff);color:#fff;
  transition:.18s;font-family:inherit}
.btn:hover{transform:translateY(-1px)}
.btn:disabled{opacity:.5;cursor:not-allowed;transform:none}
.btn.ghost{background:transparent;border-color:var(--line);color:var(--text)}
.btn.danger{background:rgba(248,113,113,.14);border-color:rgba(248,113,113,.4);color:#ffc9c9}
.row{display:flex;gap:10px}
.alert{border-radius:11px;padding:11px 13px;font-size:13px;margin-bottom:16px;line-height:1.45;
  background:rgba(248,113,113,.12);border:1px solid rgba(248,113,113,.32);color:#ffc9c9}
.alert.info{background:rgba(34,211,238,.10);border-color:rgba(34,211,238,.28);color:#b6f0fb}
.alert.ok{background:rgba(52,211,153,.10);border-color:rgba(52,211,153,.28);color:#b7f7dc}
.meta{margin-top:20px;padding-top:18px;border-top:1px solid var(--line);font-size:12.5px;color:var(--muted);line-height:1.9}
.meta:empty{display:none;margin:0;padding:0;border:none}
.meta b{color:var(--text);font-weight:600}
.hidden{display:none !important}
a.link{color:#b9aaff;text-decoration:none;font-size:12.5px}
a.link:hover{text-decoration:underline}
.stamp{margin-top:18px;text-align:center;font-size:11px;color:#4d5666}
.auto-card{border:1px solid rgba(139,107,255,.28);border-radius:16px;padding:18px;
  background:linear-gradient(160deg,rgba(139,107,255,.10),rgba(53,214,232,.04));margin-bottom:18px}
.auto-card h3{margin:0 0 6px;font-size:14.5px;letter-spacing:-.1px}
.adv{margin-top:14px;border-top:1px solid var(--line);padding-top:12px}
.adv summary{cursor:pointer;font-size:12.5px;color:#A5AEC0;list-style:none;padding:2px 0}
.adv summary::-webkit-details-marker{display:none}
.adv summary::before{content:"+";display:inline-block;width:14px;color:#8B6BFF;font-weight:700}
.adv[open] summary::before{content:"\2212"}
.adv summary:hover{color:#fff}
.adv .field{margin-top:12px}
@media(max-width:700px){
  body{align-items:flex-start;padding-top:18px}
  .wrap{margin:0}
}
.guide{margin:0 0 20px;padding-left:20px;color:#C7CEDC;font-size:13px;line-height:1.75}
.guide li{margin-bottom:9px}
.guide li::marker{color:#8B6BFF;font-weight:700}
.guide b{color:#fff}
.guide code{background:rgba(255,255,255,.08);border:1px solid var(--line);border-radius:6px;
  padding:1px 6px;font-size:12px;font-family:ui-monospace,monospace}
.alert a{color:#9BE7FF}
"""

TPL_ERROR = r"""
<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{{ title }} · {{ app_name }}</title><style>{{ css|safe }}</style></head>
<body><div class="wrap"><div class="card">
  <div class="brand"><div class="mark">T</div><div><h1>{{ app_name }}</h1><span>{{ title }}</span></div></div>
  <h2 class="title">{{ status }} · {{ title }}</h2>
  <p class="sub">{{ message }}</p>
  <a class="btn ghost" href="/dashboard" style="display:block;text-align:center;text-decoration:none">Back to dashboard</a>
  <div class="stamp">v{{ version }} · {{ build }}</div>
</div></div></body></html>
"""

TPL_LANDING = r"""
<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{{ app_name }} · your Telegram is the disk</title><style>{{ css|safe }}</style></head>
<body><div class="wrap wide"><div class="card hero">
  <div class="brand" style="justify-content:center"><div class="mark">T</div>
    <div style="text-align:left"><h1>{{ app_name }}</h1><span>Telegram cloud drive</span></div></div>
  <h2>Your Telegram account,<br><em>turned into a drive.</em></h2>
  <p>Files are stored as documents in a private channel of your own Telegram account. The index,
     folders, favourites and trash are JSON files on this server. No database, no third party storage.</p>
  <div class="actions">
    <a class="btn" href="/login">Sign in</a>
    <a class="btn ghost" href="/register">Create an account</a>
  </div>
  <div class="grid3">
    <div class="tile"><h3>Your account, your channel</h3><p>One private Telegram channel per user. Files never touch a shared account.</p></div>
    <div class="tile"><h3>Streaming with ranges</h3><p>Video and audio stream straight from Telegram with HTTP Range support.</p></div>
    <div class="tile"><h3>Optional encryption</h3><p>AES-256-GCM at rest in front of Telegram, keyed by a passphrase you hold.</p></div>
  </div>
  <div class="stamp">v{{ version }} · {{ build }}</div>
</div></div></body></html>
"""

TPL_AUTH = r"""
<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{{ 'Sign in' if mode == 'login' else 'Create account' }} · {{ app_name }}</title>
<style>{{ css|safe }}</style></head>
<body><div class="wrap"><div class="card">
  <div class="brand"><div class="mark">T</div>
    <div><h1>{{ app_name }}</h1><span>Telegram cloud drive</span></div></div>
  <h2 class="title">{{ 'Welcome back' if mode == 'login' else 'Create your account' }}</h2>
  <p class="sub">{{ 'Sign in to reach your Telegram-backed files.' if mode == 'login' else 'This account only guards the dashboard. Your files live in your own Telegram account.' }}</p>
  {% if error %}<div class="alert">{{ error }}</div>{% endif %}
  {% if first_user and mode == 'login' %}
    <div class="alert info">No accounts exist yet. <a href="/register" style="color:#9be7ff">Create the first one</a>.</div>
  {% endif %}
  <form method="post" action="{{ '/login' if mode == 'login' else '/register' }}">
    <input type="hidden" name="_csrf" value="{{ csrf }}">
    <div class="field"><label>Username</label>
      <input type="text" name="username" autocomplete="username" required minlength="3" maxlength="32"
             value="{{ username or '' }}" autofocus></div>
    <div class="field"><label>Password</label>
      <input type="password" name="password" autocomplete="{{ 'current-password' if mode == 'login' else 'new-password' }}" required minlength="8"></div>
    {% if mode == 'register' %}
    <div class="field"><label>Confirm password</label>
      <input type="password" name="confirm" autocomplete="new-password" required minlength="8"></div>
    {% endif %}
    <button class="btn" type="submit">{{ 'Sign in' if mode == 'login' else 'Create account' }}</button>
  </form>
  <div class="foot">
    {% if mode == 'login' %}
      New here? <a href="/register">Create an account</a>
    {% else %}
      Already have one? <a href="/login">Sign in</a>
    {% endif %}
  </div>
  <div class="stamp">v{{ version }} · {{ build }}</div>
</div></div></body></html>
"""

TPL_CONNECT = r"""
<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Connect Telegram · {{ app_name }}</title><style>{{ css|safe }}</style></head>
<body><div class="wrap"><div class="card">
  <div class="brand"><div class="mark">T</div>
    <div><h1>{{ app_name }}</h1><span>{{ username }}</span></div></div>
  <h2>Connect Telegram</h2>
  <p class="sub">Sign in with your account. A private storage channel is created automatically.</p>

  <div id="config-warning" class="alert info {% if telegram_configured %}hidden{% endif %}">
    {% if owner %}
      This server has no Telegram API credentials yet.
      <a href="/setup">Open the one-time setup</a> &mdash; it takes two minutes and is needed only once.
    {% else %}
      The account that runs this server has not finished the Telegram setup yet.
      Ask them to open <b>Settings &rarr; Telegram API</b>, then come back here.
    {% endif %}
  </div>

  <div id="msg"></div>

  {% if telegram_configured %}
  <div class="steps"><div class="step" id="s1"></div><div class="step" id="s2"></div><div class="step" id="s3"></div></div>
  {% endif %}

  {% if telegram_configured %}
  <div id="step-phone">
    <div class="field"><label>Phone number (international format)</label>
      <input id="phone" type="tel" placeholder="+919812345678" autocomplete="tel"></div>
    <button class="btn" id="btn-phone">Send login code</button>
  </div>

  <div id="step-code" class="hidden">
    <div class="field"><label>Login code from Telegram</label>
      <input id="code" type="text" inputmode="numeric" placeholder="12345" autocomplete="one-time-code"></div>
    <div class="row">
      <button class="btn" id="btn-code">Verify code</button>
      <button class="btn ghost" id="btn-restart" style="max-width:130px">Start over</button>
    </div>
  </div>

  <div id="step-password" class="hidden">
    <div class="alert info">This account has two-step verification enabled.</div>
    <div class="field"><label>Two-step verification password</label>
      <input id="password" type="password" autocomplete="current-password"></div>
    <button class="btn" id="btn-password">Finish sign-in</button>
  </div>

  {% endif %}
  <div id="step-done" class="hidden">
    <div class="alert ok">Telegram is connected and the storage channel is ready.</div>
    <a class="btn" href="/dashboard" style="display:block;text-align:center;text-decoration:none">Open the dashboard</a>
  </div>

  <div class="meta" id="meta"></div>
  <div class="stamp">v{{ version }} · {{ build }}</div>
</div></div>
<script>{{ js|safe }}</script>
</body></html>
"""

JS_CONNECT = r"""
(function(){
  const CSRF = "__CSRF__";
  const $ = (id) => document.getElementById(id);
  const msg = $('msg');
  const steps = [$('s1'), $('s2'), $('s3')].filter(Boolean);

  function show(html, kind){
    msg.innerHTML = html ? '<div class="alert ' + (kind || '') + '">' + html + '</div>' : '';
  }
  function setStep(active){
    steps.forEach((s, i) => {
      s.className = 'step' + (i < active ? ' done' : (i === active ? ' on' : ''));
    });
  }
  function panel(name){
    ['phone','code','password','done'].forEach(p => {
      const node = $('step-' + p);
      if (node) node.classList.toggle('hidden', p !== name);
    });
    setStep(name === 'phone' ? 0 : name === 'code' ? 1 : 2);
  }
  async function api(path, body){
    const res = await fetch(path, {
      method: 'POST',
      headers: {'Content-Type':'application/json','X-CSRF-Token':CSRF,'Accept':'application/json'},
      body: JSON.stringify(body || {})
    });
    let data = {};
    try { data = await res.json(); } catch(e){}
    if (!res.ok || !data.ok) throw new Error((data && data.error) || ('HTTP ' + res.status));
    return data;
  }
  function busy(btn, on, label){
    if (!btn) return;
    btn.disabled = on;
    if (on) { btn.dataset.label = btn.textContent; btn.textContent = label || 'Working…'; }
    else if (btn.dataset.label) { btn.textContent = btn.dataset.label; }
  }
  async function refresh(){
    try {
      const res = await fetch('/api/tg/status', {headers:{'Accept':'application/json'}});
      const data = await res.json();
      const st = (data && data.status) || {};
      if (st.authorized){
        panel('done');
        const me = st.me || {};
        const ch = st.channel || {};
        $('meta').innerHTML =
          '<div>Signed in as <b>' + (me.first_name || me.username || me.id || 'Telegram user') + '</b>' +
          (me.username ? ' (@' + me.username + ')' : '') + '</div>' +
          '<div>Storage channel: <b>' + (ch.title || 'not created yet') + '</b></div>' +
          '<div>Client: <b>' + (st.connected ? 'connected' : 'disconnected') + '</b></div>';
        if (st.error && st.configured) show(st.error);
      } else if (st.step === 'password'){
        panel('password');
        show('Enter your two-step verification password.', 'info');
      } else if (st.step === 'code'){
        panel('code');
        show('A login code was sent to your Telegram app.', 'info');
      } else {
        panel('phone');
        if (st.error && st.configured) show(st.error);
      }
    } catch (err) {
      show('Could not read Telegram status: ' + err.message);
    }
  }

  const bind = (id, fn) => { const el = $(id); if (el) el.addEventListener('click', fn); };

  bind('btn-phone', async () => {
    const phone = ($('phone').value || '').trim();
    if (!/^\+[1-9]\d{6,15}$/.test(phone)) { show('Use the international format, e.g. +919812345678.'); return; }
    busy($('btn-phone'), true, 'Sending…');
    try {
      await api('/api/tg/phone', {phone});
      show('Code sent. Check your Telegram app.', 'ok');
      panel('code');
    } catch (err) { show(err.message); }
    finally { busy($('btn-phone'), false); }
  });

  bind('btn-code', async () => {
    const code = ($('code').value || '').trim();
    if (!code) { show('Enter the code first.'); return; }
    busy($('btn-code'), true, 'Verifying…');
    try {
      const data = await api('/api/tg/code', {code});
      if (data.step && data.step.step === 'password'){
        panel('password'); show('Two-step verification password required.', 'info');
      } else {
        show('Signed in. Preparing your storage channel…', 'ok');
        setTimeout(refresh, 600);
      }
    } catch (err) { show(err.message); }
    finally { busy($('btn-code'), false); }
  });

  bind('btn-password', async () => {
    const password = $('password').value || '';
    if (!password) { show('Enter your password.'); return; }
    busy($('btn-password'), true, 'Signing in…');
    try {
      await api('/api/tg/password', {password});
      show('Signed in. Preparing your storage channel…', 'ok');
      setTimeout(refresh, 600);
    } catch (err) { show(err.message); }
    finally { busy($('btn-password'), false); }
  });

  bind('btn-restart', async () => {
    try { await api('/api/tg/cancel', {}); } catch(e){}
    $('code').value = ''; $('password').value = '';
    panel('phone'); show('');
  });

  refresh();
})();
"""

TPL_SETUP = r"""
<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="dark">
<title>Setup · {{ app_name }}</title><style>{{ css|safe }}</style></head>
<body><div class="wrap"><div class="card">
  <div class="brand"><div class="mark">T</div>
    <div><h1>{{ app_name }}</h1><span>{{ username }}</span></div></div>

  <h2>Server setup</h2>
  <p class="sub">Connect this server to Telegram. It happens once.</p>

  {% if telegram_configured %}
    <div class="alert ok">Ready.</div>
    <a class="btn" href="/connect" style="display:block;text-align:center;text-decoration:none">Continue</a>
  {% elif telegram_env_locked %}
    <div class="alert info">Configured by the server environment.</div>
    <a class="btn" href="/connect" style="display:block;text-align:center;text-decoration:none">Continue</a>
  {% else %}
    <div class="auto-card">
      <h3>Automatic</h3>
      <div id="auto-step-phone">
        <div class="field"><label>Phone number</label>
          <input id="auto-phone" type="tel" inputmode="tel" placeholder="+919812345678" autocomplete="tel"></div>
        <button class="btn" id="btn-auto-start">Send code</button>
      </div>
      <div id="auto-step-code" class="hidden">
        <div class="field"><label>Code from Telegram</label>
          <input id="auto-code" type="text" inputmode="numeric" placeholder="12345" autocomplete="one-time-code"></div>
        <div class="row">
          <button class="btn" id="btn-auto-verify">Continue</button>
          <button class="btn ghost" id="btn-auto-cancel" style="max-width:110px">Cancel</button>
        </div>
      </div>
      <div id="auto-msg"></div>
    </div>

    <details class="adv">
      <summary>Enter manually</summary>
      <p class="small muted">my.telegram.org &rarr; API development tools &rarr; copy <b>api_id</b> and <b>api_hash</b>.
         Works from any device.</p>
      <div class="field"><label>API ID</label>
        <input id="api-id" type="text" inputmode="numeric" value="{{ api_id }}" placeholder="1234567"></div>
      <div class="field"><label>API Hash</label>
        <input id="api-hash" type="password" autocomplete="off" placeholder="32 characters"></div>
      <button class="btn ghost" id="btn-creds">Save</button>
    </details>
  {% endif %}

  <div class="stamp">v{{ version }}</div>
</div></div>
<script>{{ js|safe }}</script>
</body></html>
"""

JS_SETUP = r"""
(function () {
  const CSRF = "__CSRF__";
  const $ = (id) => document.getElementById(id);
  const msg = $('msg');
  const btn = $('btn-creds');

  function show(html, kind) {
    if (!msg) return;
    msg.innerHTML = html ? '<div class="alert ' + (kind || '') + '">' + html + '</div>' : '';
  }

  async function api(path, body) {
    const res = await fetch(path, {
      method: 'POST',
      headers: {'Content-Type': 'application/json', 'X-CSRF-Token': CSRF, 'Accept': 'application/json'},
      body: JSON.stringify(body || {})
    });
    let data = {};
    try { data = await res.json(); } catch (e) {}
    if (!res.ok || !data.ok) throw new Error((data && data.error) || ('HTTP ' + res.status));
    return data;
  }

  const autoStart = $('btn-auto-start');
  const autoVerify = $('btn-auto-verify');
  const autoCancel = $('btn-auto-cancel');
  const autoMsg = $('auto-msg');

  function autoShow(html, kind) {
    if (!autoMsg) return;
    autoMsg.innerHTML = html ? '<div class="alert ' + (kind || '') + '">' + html + '</div>' : '';
  }
  function autoStep(name) {
    const phone = $('auto-step-phone');
    const code = $('auto-step-code');
    if (phone) phone.classList.toggle('hidden', name !== 'phone');
    if (code) code.classList.toggle('hidden', name !== 'code');
  }

  if (autoStart) autoStart.addEventListener('click', async function () {
    const phone = ($('auto-phone').value || '').trim().replace(/\s+/g, '');
    if (!/^\+[1-9]\d{6,15}$/.test(phone)) { autoShow('Use the international format, e.g. +919812345678.'); return; }
    autoStart.disabled = true;
    const label = autoStart.textContent;
    autoStart.textContent = 'Sending…';
    try {
      const res = await api('/api/setup/web/start', {phone: phone});
      autoShow('Code sent to ' + (res.web && res.web.phone ? res.web.phone : 'your Telegram app') + '.', 'ok');
      autoStep('code');
    } catch (err) {
      autoShow(err.message);
    } finally {
      autoStart.disabled = false;
      autoStart.textContent = label;
    }
  });

  if (autoVerify) autoVerify.addEventListener('click', async function () {
    const code = ($('auto-code').value || '').trim();
    if (!code) { autoShow('Enter the code first.'); return; }
    autoVerify.disabled = true;
    const label = autoVerify.textContent;
    autoVerify.textContent = 'Working…';
    try {
      const res = await api('/api/setup/web/verify', {code: code});
      autoShow('Saved' + (res.created ? ' (application created)' : '') + '. Opening the login…', 'ok');
      setTimeout(function () { window.location.href = '/connect'; }, 700);
    } catch (err) {
      autoShow(err.message);
      autoVerify.disabled = false;
      autoVerify.textContent = label;
    }
  });

  if (autoCancel) autoCancel.addEventListener('click', async function () {
    try { await api('/api/setup/web/cancel', {}); } catch (e) {}
    $('auto-code').value = '';
    autoStep('phone');
    autoShow('');
  });

  if (btn) btn.addEventListener('click', async function () {
    const apiId = ($('api-id').value || '').trim();
    const apiHash = ($('api-hash').value || '').trim();
    if (!apiId) { show('API ID is required.'); return; }
    if (!apiHash) { show('API Hash is required.'); return; }
    btn.disabled = true;
    const label = btn.textContent;
    btn.textContent = 'Saving…';
    try {
      await api('/api/instance/credentials', {api_id: apiId, api_hash: apiHash});
      show('Saved. Opening the Telegram login…', 'ok');
      setTimeout(function () { window.location.href = '/connect'; }, 700);
    } catch (err) {
      show(err.message);
      btn.disabled = false;
      btn.textContent = label;
    }
  });
})();
"""

CSS_APP = r"""
:root{
  --bg:#090B10;
  --surface:#11151D;
  --surface-2:#151A24;
  --glass:rgba(255,255,255,.042);
  --glass-2:rgba(255,255,255,.066);
  --line:rgba(255,255,255,.072);
  --line-2:rgba(255,255,255,.13);
  --text:#E8ECF4;
  --muted:#8B93A5;
  --faint:#5A6273;
  --violet:#8B6BFF;
  --cyan:#35D6E8;
  --grad:linear-gradient(135deg,#8B6BFF,#35D6E8);
  --ok:#3DDC97;
  --warn:#F5C451;
  --danger:#FF7A85;
  --r-sm:10px;
  --r:14px;
  --r-lg:20px;
  --t:200ms cubic-bezier(.2,.7,.3,1);
  --sidebar:256px;
  --rail:76px;
  --shadow:0 1px 0 rgba(255,255,255,.035) inset,0 20px 44px -30px rgba(0,0,0,.95);
  --shadow-lift:0 1px 0 rgba(255,255,255,.05) inset,0 26px 52px -26px rgba(0,0,0,1);
}
*{box-sizing:border-box}
html,body{margin:0;padding:0;height:100%}
html{-webkit-text-size-adjust:100%}
body{
  background:var(--bg);color:var(--text);
  font-family:"Inter",-apple-system,BlinkMacSystemFont,"Segoe UI",system-ui,"Helvetica Neue",Arial,sans-serif;
  font-size:13.5px;line-height:1.55;letter-spacing:.1px;
  -webkit-font-smoothing:antialiased;text-rendering:optimizeLegibility;
  overflow-x:hidden;
}
body::before{
  content:"";position:fixed;inset:0;z-index:0;pointer-events:none;
  background:
    radial-gradient(760px 480px at 8% -12%,rgba(139,107,255,.16),transparent 68%),
    radial-gradient(640px 420px at 98% 2%,rgba(53,214,232,.085),transparent 70%);
}
a{color:inherit;text-decoration:none}
button{font-family:inherit;font-size:13px;color:var(--text);cursor:pointer;background:none;border:none;padding:0}
input,select,textarea{font-family:inherit;font-size:13.5px;color:var(--text)}
:focus-visible{outline:2px solid rgba(139,107,255,.75);outline-offset:2px;border-radius:8px}
::selection{background:rgba(139,107,255,.32)}
::-webkit-scrollbar{width:10px;height:10px}
::-webkit-scrollbar-thumb{background:rgba(255,255,255,.1);border-radius:99px;border:3px solid transparent;background-clip:content-box}
::-webkit-scrollbar-thumb:hover{background:rgba(255,255,255,.18);background-clip:content-box}
::-webkit-scrollbar-track{background:transparent}

.app{position:relative;z-index:1;display:grid;grid-template-columns:var(--sidebar) minmax(0,1fr);min-height:100vh;transition:grid-template-columns var(--t)}
.app.rail{grid-template-columns:var(--rail) minmax(0,1fr)}

.sidebar{
  position:sticky;top:0;height:100vh;display:flex;flex-direction:column;gap:16px;
  padding:16px 12px;border-right:1px solid var(--line);
  background:linear-gradient(180deg,rgba(255,255,255,.032),rgba(255,255,255,.008));
  backdrop-filter:blur(12px);-webkit-backdrop-filter:blur(12px);
  overflow:hidden;transition:padding var(--t);
}
.side-top{display:flex;align-items:center;gap:10px;padding:2px 4px 0}
.side-brand{display:flex;align-items:center;gap:10px;min-width:0}
.mark{width:34px;height:34px;border-radius:11px;display:grid;place-items:center;flex:none;
  font-weight:800;font-size:15px;color:#08090C;background:var(--grad);
  box-shadow:0 8px 22px -12px rgba(139,107,255,.9)}
.side-brand .who{min-width:0}
.side-brand strong{display:block;font-size:14px;letter-spacing:.1px;white-space:nowrap}
.side-brand small{display:block;font-size:11px;color:var(--muted);white-space:nowrap}
.rail-btn{margin-left:auto;width:28px;height:28px;border-radius:9px;display:grid;place-items:center;
  color:var(--muted);border:1px solid transparent;transition:var(--t);flex:none}
.rail-btn:hover{color:var(--text);background:var(--glass);border-color:var(--line)}
.rail-btn svg{width:15px;height:15px;transition:transform var(--t)}
.app.rail .rail-btn svg{transform:rotate(180deg)}
.app.rail .side-top{flex-direction:column;align-items:center;gap:8px;padding:2px 0 0}
.app.rail .rail-btn{margin-left:0}

nav{display:flex;flex-direction:column;gap:2px;overflow-y:auto;overflow-x:hidden}
nav a{position:relative;display:flex;align-items:center;gap:11px;padding:9px 11px;border-radius:11px;
  font-size:13.5px;color:#B9C1D0;border:1px solid transparent;transition:var(--t);white-space:nowrap}
nav a svg{width:17px;height:17px;flex:none;opacity:.9;transition:var(--t)}
nav a:hover{background:var(--glass);color:var(--text)}
nav a.active{color:#fff;font-weight:600;background:linear-gradient(90deg,rgba(139,107,255,.18),rgba(53,214,232,.05));
  border-color:rgba(139,107,255,.28)}
nav a.active::before{content:"";position:absolute;left:-12px;top:50%;transform:translateY(-50%);
  width:3px;height:18px;border-radius:0 3px 3px 0;background:var(--grad)}
.nav-badge{margin-left:auto;min-width:18px;text-align:center;font-size:10.5px;font-weight:600;
  padding:1px 6px;border-radius:99px;color:#D8CEFF;background:rgba(139,107,255,.22);
  border:1px solid rgba(139,107,255,.34)}
.nav-badge:empty{display:none}
.nav-label{transition:opacity var(--t)}
.app.rail .nav-label,.app.rail .side-brand .who{opacity:0;pointer-events:none;width:0}
.app.rail nav a{justify-content:center;padding:10px}
.app.rail .nav-badge{position:absolute;top:4px;right:4px;margin:0;min-width:15px;padding:0 4px;font-size:9.5px}
.app.rail .side-link .nav-label{display:none}

.side-bottom{margin-top:auto;display:flex;flex-direction:column;gap:8px;
  padding-top:12px;border-top:1px solid var(--line)}
.side-link{position:relative;display:flex;align-items:center;gap:11px;padding:9px 11px;border-radius:11px;
  font-size:13.5px;color:#B9C1D0;border:1px solid transparent;transition:var(--t);white-space:nowrap}
.side-link svg{width:17px;height:17px;flex:none;opacity:.9}
.side-link:hover{background:var(--glass);color:var(--text)}
.side-link.active{color:#fff;font-weight:600;
  background:linear-gradient(90deg,rgba(139,107,255,.18),rgba(53,214,232,.05));
  border-color:rgba(139,107,255,.28)}
.side-link.active::before{content:"";position:absolute;left:-12px;top:50%;transform:translateY(-50%);
  width:3px;height:18px;border-radius:0 3px 3px 0;background:var(--grad)}
.side-account{position:relative;display:flex;align-items:center;gap:10px;padding:8px 9px;
  border-radius:13px;border:1px solid var(--line);overflow:hidden;
  background:linear-gradient(155deg,rgba(255,255,255,.075),rgba(255,255,255,.02) 55%,rgba(139,107,255,.06));
  transition:var(--t)}
.side-account:hover{border-color:var(--line-2)}
.side-account::after{content:"";position:absolute;inset:0;pointer-events:none;border-radius:inherit;
  background:linear-gradient(180deg,rgba(255,255,255,.09),transparent 42%)}
.side-account form{margin:0;display:flex}
.side-account .who{min-width:0;flex:1;position:relative;z-index:1}
.side-account strong{display:block;font-size:12.5px;line-height:1.3;white-space:nowrap;
  overflow:hidden;text-overflow:ellipsis}
.side-account small{display:block;font-size:10.5px;color:var(--muted);white-space:nowrap}
.avatar{position:relative;z-index:1;width:30px;height:30px;border-radius:10px;flex:none;display:grid;
  place-items:center;font-weight:700;font-size:13px;color:#08090C;background:var(--grad);
  box-shadow:0 6px 16px -10px rgba(139,107,255,.9)}
.signout{position:relative;z-index:1;width:28px;height:28px;border-radius:9px;display:grid;place-items:center;
  color:var(--muted);border:1px solid transparent;transition:var(--t);flex:none}
.signout svg{width:15px;height:15px}
.signout:hover{color:#FFC9CE;background:rgba(255,122,133,.13);border-color:rgba(255,122,133,.3)}
.app.rail .side-bottom{align-items:center}
.app.rail .side-link{justify-content:center;padding:10px;width:100%}
.app.rail .side-account{flex-direction:column;gap:7px;padding:7px 6px;width:100%}
.app.rail .side-account .who{display:none}
.app.rail .side-account form{width:100%;justify-content:center}

.main{display:flex;flex-direction:column;min-width:0;min-height:100vh}
.topbar{position:sticky;top:0;z-index:20;display:flex;align-items:center;gap:10px;
  padding:12px 20px;border-bottom:1px solid var(--line);
  background:rgba(9,11,16,.78);backdrop-filter:blur(16px);-webkit-backdrop-filter:blur(16px)}
.search{position:relative;flex:1;max-width:520px;min-width:0}
.search input{width:100%;padding:9px 13px 9px 36px;border-radius:11px;border:1px solid var(--line);
  background:rgba(0,0,0,.34);outline:none;transition:var(--t);font-size:13px}
.search input::placeholder{color:var(--faint)}
.search input:focus{border-color:rgba(139,107,255,.55);background:rgba(0,0,0,.5);
  box-shadow:0 0 0 3px rgba(139,107,255,.12)}
.search svg{position:absolute;left:11px;top:50%;transform:translateY(-50%);width:15px;height:15px;color:var(--faint)}
.chip{display:inline-flex;align-items:center;gap:7px;padding:6px 11px;border-radius:99px;font-size:12px;
  border:1px solid var(--line);background:var(--glass);color:#C2CAD9;white-space:nowrap;transition:var(--t)}
.chip .dot{width:6px;height:6px;border-radius:50%;background:var(--faint);flex:none}
.chip.ok .dot{background:var(--ok);box-shadow:0 0 9px rgba(61,220,151,.9)}
.chip.warn .dot{background:var(--warn)}
.chip.bad .dot{background:var(--danger)}
.chip a{color:#B7A8FF;text-decoration:underline;text-underline-offset:2px}

.btn{display:inline-flex;align-items:center;justify-content:center;gap:7px;padding:9px 15px;border-radius:11px;
  font-weight:600;font-size:12.5px;letter-spacing:.15px;border:1px solid var(--line);
  background:var(--glass);transition:var(--t)}
.btn:hover{background:var(--glass-2);border-color:var(--line-2)}
.btn:active{transform:scale(.985)}
.btn.primary{background:var(--grad);border-color:transparent;color:#fff;
  box-shadow:0 14px 30px -18px rgba(139,107,255,.95)}
.btn.primary:hover{transform:translateY(-1px);box-shadow:0 18px 34px -16px rgba(139,107,255,1)}
.btn.danger{background:rgba(255,122,133,.1);border-color:rgba(255,122,133,.32);color:#FFC9CE}
.btn.danger:hover{background:rgba(255,122,133,.16)}
.btn.ghost{background:transparent}
.btn.sm{padding:6px 10px;font-size:12px;border-radius:9px}
.btn[disabled]{opacity:.45;cursor:not-allowed;transform:none;box-shadow:none}
.icon-btn{display:none;width:36px;height:36px;border-radius:10px;border:1px solid var(--line);
  background:var(--glass);place-items:center;color:var(--text)}
.icon-btn svg{width:17px;height:17px}

.content{padding:20px;flex:1;min-width:0;max-width:1600px;width:100%;margin:0 auto}
.app-foot{padding:16px 20px 26px;color:#464E5E;font-size:11px;letter-spacing:.3px;text-align:center}

.card,.panel{background:linear-gradient(180deg,var(--glass),rgba(255,255,255,.014));
  border:1px solid var(--line);border-radius:var(--r);box-shadow:var(--shadow);min-width:0}
.panel-head{display:flex;align-items:center;justify-content:space-between;gap:10px;
  padding:14px 16px;border-bottom:1px solid var(--line)}
.panel-head h3{margin:0;font-size:12.5px;font-weight:600;letter-spacing:.4px;text-transform:uppercase;color:#AEB7C7}
.panel-body{padding:14px 16px}
.muted{color:var(--muted)}
.small{font-size:12px}
h1.page-title{font-size:21px;margin:0 0 2px;letter-spacing:-.4px;font-weight:650}
.page-sub{margin:0 0 18px;color:var(--muted);font-size:12.5px}

.bento{display:grid;grid-template-columns:repeat(12,minmax(0,1fr));gap:13px}
.b-3{grid-column:span 3}
.b-4{grid-column:span 4}
.b-5{grid-column:span 5}
.b-6{grid-column:span 6}
.b-7{grid-column:span 7}
.b-8{grid-column:span 8}
.b-12{grid-column:span 12}
@media(max-width:1180px){
  .b-3{grid-column:span 6}
  .b-5,.b-7{grid-column:span 12}
}
@media(max-width:900px){
  .b-4,.b-6,.b-8{grid-column:span 12}
}
@media(max-width:560px){.b-3{grid-column:span 12}}

.stat{position:relative;overflow:hidden;padding:15px 16px;border-radius:var(--r);
  border:1px solid var(--line);background:linear-gradient(180deg,var(--glass),rgba(255,255,255,.012));
  box-shadow:var(--shadow);transition:var(--t)}
.stat:hover{border-color:var(--line-2);transform:translateY(-1px)}
.stat::after{content:"";position:absolute;left:16px;right:16px;top:0;height:1px;
  background:linear-gradient(90deg,rgba(139,107,255,.7),rgba(53,214,232,.35),transparent)}
.stat .k{font-size:10.5px;letter-spacing:1px;text-transform:uppercase;color:var(--muted)}
.stat .v{font-size:22px;font-weight:700;margin-top:7px;letter-spacing:-.7px;font-variant-numeric:tabular-nums}
.stat .s{font-size:11.5px;color:var(--faint);margin-top:2px}

.bars{display:flex;flex-direction:column;gap:10px}
.bar-row{display:grid;grid-template-columns:72px minmax(0,1fr) 74px;gap:10px;align-items:center;font-size:12px}
.bar-row .lbl{color:#AEB7C7;text-transform:capitalize;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.bar{height:6px;border-radius:99px;background:rgba(255,255,255,.06);overflow:hidden}
.bar span{display:block;height:100%;border-radius:99px;background:var(--grad);transition:width 400ms cubic-bezier(.2,.7,.3,1)}
.bar-row .val{text-align:right;color:var(--muted);font-variant-numeric:tabular-nums}

.feed{display:flex;flex-direction:column}
.feed-item{display:flex;align-items:baseline;gap:10px;padding:9px 0;font-size:12.5px;
  border-bottom:1px solid rgba(255,255,255,.045)}
.feed-item:last-child{border-bottom:none}
.feed-item .txt{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.feed-item .t{color:var(--faint);font-size:11px;white-space:nowrap}
.feed-dot{width:5px;height:5px;border-radius:50%;background:var(--violet);flex:none;margin-top:6px}

.toolbar{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:12px}
.crumbs{display:flex;align-items:center;gap:2px;flex-wrap:wrap;font-size:12.5px;min-width:0}
.crumbs a,.crumbs .here{padding:4px 8px;border-radius:8px;white-space:nowrap;max-width:46vw;
  overflow:hidden;text-overflow:ellipsis}
.crumbs a{color:#A5AEC0;transition:var(--t)}
.crumbs a:hover{background:var(--glass);color:#fff}
.crumbs .sep{color:var(--faint);font-size:11px}
.crumbs .here{color:#fff;font-weight:600}
.spacer{flex:1}
select.sel{padding:7px 10px;border-radius:9px;border:1px solid var(--line);background:rgba(0,0,0,.34);
  outline:none;font-size:12px;transition:var(--t)}
select.sel:hover{border-color:var(--line-2)}
.seg{display:inline-flex;border:1px solid var(--line);border-radius:9px;overflow:hidden;background:rgba(0,0,0,.28)}
.seg button{padding:7px 11px;font-size:12px;color:var(--muted);transition:var(--t)}
.seg button:hover{color:var(--text)}
.seg button.on{color:#fff;background:rgba(139,107,255,.2)}
.chips{display:flex;gap:6px;flex-wrap:wrap;margin-bottom:12px}
.chips button{padding:5px 11px;border-radius:99px;font-size:11.5px;color:var(--muted);
  border:1px solid var(--line);background:rgba(255,255,255,.02);transition:var(--t);white-space:nowrap}
.chips button:hover{color:var(--text);border-color:var(--line-2)}
.chips button.on{color:#fff;border-color:rgba(139,107,255,.4);background:rgba(139,107,255,.16)}

.items{display:grid;grid-template-columns:repeat(auto-fill,minmax(172px,1fr));gap:11px}
.items.list-view{display:flex;flex-direction:column;gap:5px}
.item{position:relative;border:1px solid var(--line);border-radius:var(--r);padding:12px;
  background:linear-gradient(180deg,var(--glass),rgba(255,255,255,.012));
  transition:transform var(--t),border-color var(--t),background var(--t),box-shadow var(--t);
  cursor:pointer;overflow:hidden;min-width:0}
.item:hover{border-color:var(--line-2);background:var(--glass-2);transform:translateY(-2px);
  box-shadow:var(--shadow-lift)}
.item:active{transform:scale(.99)}
.item.selected{border-color:rgba(139,107,255,.6);
  background:linear-gradient(180deg,rgba(139,107,255,.14),rgba(139,107,255,.04));
  box-shadow:0 0 0 1px rgba(139,107,255,.35) inset}
.item .thumb{position:relative;height:72px;border-radius:10px;display:grid;place-items:center;
  margin-bottom:10px;background:radial-gradient(120% 100% at 50% 0%,rgba(255,255,255,.055),rgba(0,0,0,.28));
  border:1px solid rgba(255,255,255,.045);overflow:hidden;transition:var(--t)}
@supports (background:color-mix(in srgb,red 10%,transparent)){
  .item .thumb{background:radial-gradient(130% 110% at 50% 0%,
    color-mix(in srgb,var(--tint,#8B6BFF) 24%,transparent),rgba(0,0,0,.26) 74%)}
}
.item:hover .thumb{border-color:rgba(255,255,255,.1)}
.item .thumb svg{width:30px;height:30px}
.item .name{font-size:12.5px;font-weight:600;line-height:1.35;word-break:break-word;
  display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.item .meta{font-size:11px;color:var(--faint);margin-top:4px;white-space:nowrap;overflow:hidden;
  text-overflow:ellipsis;font-variant-numeric:tabular-nums}
.item .check{position:absolute;top:8px;left:8px;width:18px;height:18px;border-radius:6px;
  border:1px solid var(--line-2);background:rgba(0,0,0,.55);display:grid;place-items:center;
  font-size:10px;color:transparent;opacity:0;transition:var(--t);z-index:2}
.item:hover .check,.item.selected .check,.items.list-view .item .check{opacity:1}
.item.selected .check{background:var(--violet);border-color:var(--violet);color:#fff}
.item .star{position:absolute;top:6px;right:6px;padding:3px 5px;font-size:13px;line-height:1;
  color:var(--faint);opacity:0;transition:var(--t);z-index:2;border-radius:7px}
.item:hover .star,.item .star.on{opacity:1}
.item .star.on{color:var(--warn)}
.item .star:hover{background:rgba(0,0,0,.35);color:var(--warn)}
.item .kebab{position:absolute;bottom:8px;right:8px;width:24px;height:24px;border-radius:8px;
  display:grid;place-items:center;font-size:14px;line-height:1;color:var(--muted);opacity:0;
  transition:var(--t);z-index:2}
.item:hover .kebab,.item.selected .kebab{opacity:1}
.item .kebab:hover{background:rgba(255,255,255,.09);color:#fff}
.items.list-view .item{display:grid;grid-template-columns:28px 32px minmax(0,1fr) 132px 22px 30px;
  align-items:center;gap:10px;padding:7px 10px}
.items.list-view .item .thumb{height:32px;width:32px;margin:0;border-radius:9px}
.items.list-view .item .thumb svg{width:16px;height:16px}
.items.list-view .item .name{-webkit-line-clamp:1;overflow:hidden}
.items.list-view .item .meta{margin:0;overflow:hidden}
.items.list-view .item .check,.items.list-view .item .star,.items.list-view .item .kebab{position:static;opacity:1}
.items.list-view .item .kebab{width:24px}
.empty{border:1px dashed rgba(255,255,255,.12);border-radius:var(--r-lg);padding:44px 20px;text-align:center;
  color:var(--muted);background:radial-gradient(120% 100% at 50% 0%,rgba(255,255,255,.03),transparent)}
.empty svg{width:34px;height:34px;opacity:.5;margin-bottom:10px}
.empty h3{margin:0 0 5px;font-size:14px;color:var(--text);font-weight:600}
.empty p{margin:0;font-size:12.5px}

.bulkbar{position:sticky;bottom:14px;margin-top:14px;display:none;align-items:center;gap:7px;
  padding:9px 12px;border-radius:13px;border:1px solid rgba(139,107,255,.3);
  background:rgba(20,18,32,.94);backdrop-filter:blur(14px);-webkit-backdrop-filter:blur(14px);
  box-shadow:var(--shadow-lift);z-index:15;flex-wrap:wrap}
.bulkbar.show{display:flex;animation:rise 200ms cubic-bezier(.2,.7,.3,1)}
.bulkbar .count{font-size:12px;color:#CFC5FF;margin-right:2px;font-weight:600}
@keyframes rise{from{opacity:0;transform:translateY(8px)}to{opacity:1;transform:none}}

.menu{position:fixed;z-index:120;min-width:186px;padding:6px;border-radius:13px;
  border:1px solid var(--line-2);background:rgba(19,22,30,.98);
  backdrop-filter:blur(18px);-webkit-backdrop-filter:blur(18px);
  box-shadow:0 26px 60px -24px #000;animation:pop 160ms cubic-bezier(.2,.7,.3,1)}
@keyframes pop{from{opacity:0;transform:scale(.96) translateY(-4px)}to{opacity:1;transform:none}}
.menu button{display:flex;align-items:center;gap:9px;width:100%;padding:8px 10px;border-radius:9px;
  font-size:12.5px;color:#C7CEDC;text-align:left;transition:var(--t)}
.menu button:hover{background:var(--glass-2);color:#fff}
.menu button.danger{color:#FFC9CE}
.menu button.danger:hover{background:rgba(255,122,133,.14)}
.menu .sep{height:1px;margin:5px 8px;background:var(--line)}

.job{border:1px solid var(--line);border-radius:12px;padding:11px 12px;margin-bottom:8px;
  background:rgba(255,255,255,.026);transition:var(--t)}
.job .top{display:flex;align-items:center;gap:9px;font-size:12.5px}
.job .top .n{font-weight:600;flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.job .bar{margin-top:8px;height:6px}
.job .bar span{background:var(--grad);box-shadow:0 0 12px rgba(139,107,255,.55)}
.job .pct{font-variant-numeric:tabular-nums;color:#C7CEDC;font-size:11px;min-width:34px;text-align:right}
.job .foot{display:flex;gap:8px;align-items:center;margin-top:7px;font-size:11px;color:var(--faint);flex-wrap:wrap}
.job .foot .sp{flex:1}
.job.err{border-color:rgba(255,122,133,.3);background:rgba(255,122,133,.05)}
.job.done{border-color:rgba(61,220,151,.24);background:rgba(61,220,151,.04)}
.tray{position:fixed;right:16px;bottom:16px;width:326px;max-width:calc(100vw - 32px);z-index:60;
  border-radius:14px;border:1px solid var(--line-2);background:rgba(15,18,25,.97);
  backdrop-filter:blur(18px);-webkit-backdrop-filter:blur(18px);
  box-shadow:var(--shadow-lift);padding:11px 12px;display:none}
.tray.show{display:block;animation:rise 200ms cubic-bezier(.2,.7,.3,1)}
.tray h4{margin:0 0 9px;font-size:11.5px;letter-spacing:.5px;text-transform:uppercase;color:#AEB7C7;
  display:flex;align-items:center;gap:8px}
.tray h4 button{margin-left:auto;font-size:16px;line-height:1;color:var(--muted);padding:0 4px}
.tray h4 button:hover{color:#fff}
.tray .job{padding:8px 9px;margin-bottom:6px}
.tray .job:last-child{margin-bottom:0}
.tray .job .foot{gap:6px}
.tray .job .foot > span:first-child{min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.tray .job .foot button{padding:4px 8px;font-size:11px;border-radius:8px}
.tray .job .pct{min-width:30px}
#toasts{max-height:calc(100vh - 120px);overflow:hidden}

.modal-root{position:fixed;inset:0;z-index:110;display:none;align-items:center;justify-content:center;padding:16px}
.modal-root.show{display:flex}
.modal-bg{position:absolute;inset:0;background:rgba(4,5,8,.66);
  backdrop-filter:blur(6px);-webkit-backdrop-filter:blur(6px);animation:fade 180ms ease-out}
@keyframes fade{from{opacity:0}to{opacity:1}}
.modal{position:relative;width:100%;max-width:430px;border-radius:var(--r-lg);
  border:1px solid var(--line-2);background:linear-gradient(180deg,#141821,#0F1218);
  box-shadow:0 40px 90px -30px #000;padding:20px;animation:modalIn 200ms cubic-bezier(.2,.7,.3,1)}
@keyframes modalIn{from{opacity:0;transform:translateY(10px) scale(.99)}to{opacity:1;transform:none}}
.modal.wide{max-width:740px}
.modal h3{margin:0 0 4px;font-size:15px;letter-spacing:-.2px}
.modal p.hint{margin:0 0 14px;font-size:12px;color:var(--muted);line-height:1.55}
.modal label{display:block;font-size:11px;font-weight:600;color:var(--muted);margin-bottom:6px;letter-spacing:.3px}
.modal input[type=text],.modal input[type=password],.modal input[type=tel],.modal select{
  width:100%;padding:10px 12px;border-radius:10px;border:1px solid var(--line);
  background:rgba(0,0,0,.42);outline:none;transition:var(--t)}
.modal input:focus,.modal select:focus{border-color:rgba(139,107,255,.6);
  box-shadow:0 0 0 3px rgba(139,107,255,.12)}
.modal .field{margin-bottom:12px}
.modal .actions{display:flex;gap:8px;justify-content:flex-end;margin-top:16px}
.modal .preview{max-height:68vh;overflow:auto;border-radius:12px;background:#000;display:grid;place-items:center}
.modal .preview img,.modal .preview video{max-width:100%;max-height:68vh;display:block}
.modal .preview iframe{width:100%;height:66vh;border:none;background:#fff}
.textwrap{display:flex;flex-direction:column;gap:10px}
.textbar{display:flex;gap:8px;flex-wrap:wrap}
.textview{background:rgba(0,0,0,.42);border:1px solid var(--line);border-radius:12px;
  max-height:56vh;overflow:auto;padding:14px}
.textview .pre{margin:0;font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12.5px;
  line-height:1.6;white-space:pre-wrap;word-break:break-word;color:#DCE3EE}
.textedit{width:100%;min-height:300px;max-height:56vh;resize:vertical;padding:14px;border-radius:12px;
  border:1px solid var(--line-2);background:rgba(0,0,0,.45);color:#DCE3EE;outline:none;
  font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12.5px;line-height:1.6;
  transition:border-color var(--t)}
.textedit:focus{border-color:rgba(139,107,255,.6);box-shadow:0 0 0 3px rgba(139,107,255,.12)}

#toasts{position:fixed;top:14px;right:14px;z-index:130;display:flex;flex-direction:column;gap:7px;
  max-width:min(340px,calc(100vw - 28px))}
.toast{padding:10px 13px;border-radius:11px;font-size:12.5px;border:1px solid var(--line-2);
  background:rgba(19,22,30,.98);box-shadow:var(--shadow-lift);animation:toastIn 200ms cubic-bezier(.2,.7,.3,1);
  transition:opacity 200ms,transform 200ms;word-break:break-word}
.toast.err{border-color:rgba(255,122,133,.35);background:rgba(42,17,21,.98);color:#FFD5D9}
.toast.ok{border-color:rgba(61,220,151,.32);background:rgba(13,36,29,.98);color:#C4F5E1}
@keyframes toastIn{from{opacity:0;transform:translateY(-6px)}to{opacity:1;transform:none}}

.dropzone{position:fixed;inset:0;z-index:100;display:none;align-items:center;justify-content:center;
  background:rgba(7,8,12,.8);backdrop-filter:blur(3px);-webkit-backdrop-filter:blur(3px)}
.dropzone.show{display:flex}
.dropzone div{border:1.5px dashed rgba(139,107,255,.55);border-radius:22px;padding:52px 64px;
  font-size:15px;font-weight:600;color:#D6CDFF;background:rgba(139,107,255,.06);
  animation:pop 180ms cubic-bezier(.2,.7,.3,1)}

.settings-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(320px,1fr));gap:13px;align-items:start}
.form-row{display:flex;gap:9px;align-items:flex-end;flex-wrap:wrap}
.form-row .field{margin:0;flex:1;min-width:130px}
.field label{display:block;font-size:11px;font-weight:600;color:var(--muted);margin-bottom:6px;letter-spacing:.3px}
.field input,.field select{width:100%;padding:9px 11px;border-radius:10px;border:1px solid var(--line);
  background:rgba(0,0,0,.36);outline:none;transition:var(--t)}
.field input:focus,.field select:focus{border-color:rgba(139,107,255,.6);
  box-shadow:0 0 0 3px rgba(139,107,255,.1)}
.kv{display:flex;justify-content:space-between;gap:12px;padding:6px 0;font-size:12px;
  border-bottom:1px solid rgba(255,255,255,.045)}
.kv:last-child{border:none}
.kv span:first-child{color:var(--muted);flex:none}
.kv span:last-child{text-align:right;word-break:break-word;min-width:0}
.switch{display:flex;align-items:center;gap:9px;font-size:12.5px;cursor:pointer;user-select:none}
.switch input{width:15px;height:15px;accent-color:#8B6BFF}
.skel,.skel-card,.skel-tile{background-size:220% 100%;background-image:
  linear-gradient(90deg,rgba(255,255,255,.04),rgba(255,255,255,.09),rgba(255,255,255,.04));
  animation:shimmer 1.4s linear infinite;border-radius:10px}
@keyframes shimmer{from{background-position:220% 0}to{background-position:-220% 0}}
.skel{height:12px}
.skels{display:grid;grid-template-columns:repeat(auto-fill,minmax(172px,1fr));gap:11px}
.skel-card{height:148px;border-radius:var(--r)}
.skel-tile{height:92px;border-radius:var(--r)}
.view-enter{animation:viewIn 240ms cubic-bezier(.2,.7,.3,1)}
@keyframes viewIn{from{opacity:0;transform:translateY(7px)}to{opacity:1;transform:none}}

.tabbar{display:none}
.fab{display:none}

@media(max-width:900px){
  .app,.app.rail{grid-template-columns:minmax(0,1fr)}
  .sidebar{position:fixed;inset:0 auto 0 0;width:256px;z-index:75;transform:translateX(-100%);
    transition:transform var(--t);background:#0B0E14;backdrop-filter:blur(18px);
    height:auto;max-height:100vh;max-height:100dvh;overflow-y:auto;
    padding:14px 12px calc(86px + env(safe-area-inset-bottom));overscroll-behavior:contain}
  .app.nav-open .sidebar{transform:none;box-shadow:0 0 0 100vmax rgba(0,0,0,.5)}
  .rail-btn{display:none}
  .icon-btn{display:grid}
  .topbar{padding:10px 12px;gap:8px}
  .content{padding:14px 12px 108px}
  .search{max-width:none}
  .chip.hide-mobile{display:none}
  .upload-top{display:none}
  .items{grid-template-columns:repeat(auto-fill,minmax(146px,1fr));gap:9px}
  .items.list-view .item{grid-template-columns:24px 30px minmax(0,1fr) 96px 26px}
  .items.list-view .item .star{display:none}
  .tabbar{display:grid;grid-template-columns:repeat(5,1fr);position:fixed;left:0;right:0;bottom:0;z-index:70;
    padding:6px 6px calc(6px + env(safe-area-inset-bottom));border-top:1px solid var(--line);
    background:rgba(10,12,17,.95);backdrop-filter:blur(20px);-webkit-backdrop-filter:blur(20px)}
  .tabbar a{display:flex;flex-direction:column;align-items:center;gap:3px;padding:7px 2px 5px;
    font-size:9.5px;letter-spacing:.2px;color:var(--muted);border-radius:12px;transition:var(--t);
    -webkit-tap-highlight-color:transparent}
  .tabbar a svg{width:20px;height:20px}
  .tabbar a.active{color:#fff;background:rgba(139,107,255,.13)}
  .tabbar a.active svg{color:#B3A6FF}
  .fab{display:grid;position:fixed;right:14px;bottom:calc(76px + env(safe-area-inset-bottom));z-index:71;
    width:52px;height:52px;border-radius:18px;place-items:center;color:#fff;background:var(--grad);
    box-shadow:0 18px 36px -14px rgba(139,107,255,.95);transition:var(--t)}
  .fab:active{transform:scale(.95)}
  .fab svg{width:22px;height:22px}
  .modal-root{padding:14px}
  .modal,.modal.wide{max-width:min(430px,100%);max-height:88vh;overflow:auto;
    border-radius:var(--r-lg);animation:modalIn 200ms cubic-bezier(.2,.7,.3,1)}
  .modal.wide{max-width:min(740px,100%)}
  .tray{left:12px;right:12px;bottom:calc(82px + env(safe-area-inset-bottom));width:auto}
  .menu{min-width:172px}
  .item .kebab{opacity:1}
}
@media(max-width:560px){
  .items{grid-template-columns:repeat(auto-fill,minmax(132px,1fr))}
  .item{padding:10px}
  .item .thumb{height:62px}
  h1.page-title{font-size:19px}
  .content{padding:12px 10px 104px}
  .stat .v{font-size:20px}
  .settings-grid{grid-template-columns:minmax(0,1fr)}
  .toolbar{gap:6px}
  .crumbs a,.crumbs .here{max-width:38vw}
}
/* liquid glass */
.panel,.stat,.item,.modal,.job,.side-account,.card{position:relative}
.panel::before,.stat::before,.item::before,.menu::before,.modal::before,.job::before,
.tray::before,.side-account::before{
  content:"";position:absolute;inset:0;border-radius:inherit;padding:1px;pointer-events:none;
  background:linear-gradient(150deg,rgba(255,255,255,.26),rgba(255,255,255,.05) 36%,
    rgba(139,107,255,.18) 68%,rgba(53,214,232,.16));
  -webkit-mask:linear-gradient(#000 0 0) content-box,linear-gradient(#000 0 0);
  mask:linear-gradient(#000 0 0) content-box,linear-gradient(#000 0 0);
  -webkit-mask-composite:xor;mask-composite:exclude;
  opacity:.62;transition:opacity var(--t);z-index:3}
.panel:hover::before,.stat:hover::before,.item:hover::before,.item.selected::before{opacity:1}
.stat::before{opacity:.8}
.item > *{position:relative;z-index:1}
.item::after{
  content:"";position:absolute;inset:0;border-radius:inherit;pointer-events:none;opacity:0;
  transition:opacity 220ms ease;
  background:radial-gradient(190px circle at var(--mx,50%) var(--my,50%),
    rgba(139,107,255,.20),rgba(53,214,232,.07) 45%,transparent 72%);z-index:0}
.item:hover::after{opacity:1}
.btn.primary{position:relative;overflow:hidden}
.btn.primary::after{content:"";position:absolute;top:0;bottom:0;width:46%;left:-70%;pointer-events:none;
  background:linear-gradient(90deg,transparent,rgba(255,255,255,.34),transparent);
  transform:skewX(-18deg);transition:left 620ms cubic-bezier(.2,.7,.3,1)}
.btn.primary:hover::after{left:130%}
.sidebar{background:linear-gradient(180deg,rgba(255,255,255,.055),rgba(255,255,255,.012) 46%,rgba(139,107,255,.045));
  backdrop-filter:blur(18px) saturate(135%);-webkit-backdrop-filter:blur(18px) saturate(135%)}
.sidebar::after{content:"";position:absolute;top:0;bottom:0;right:0;width:1px;pointer-events:none;
  background:linear-gradient(180deg,transparent,rgba(139,107,255,.4),rgba(53,214,232,.28),transparent);opacity:.45}
.topbar{backdrop-filter:blur(18px) saturate(135%);-webkit-backdrop-filter:blur(18px) saturate(135%)}
.nav-scrim{position:fixed;inset:0;z-index:74;display:none;opacity:0;pointer-events:none;
  background:rgba(5,6,9,.58);backdrop-filter:blur(3px);-webkit-backdrop-filter:blur(3px);
  transition:opacity var(--t)}
.nav-scrim.show{opacity:1;pointer-events:auto}
@media(max-width:900px){.nav-scrim{display:block}}
@media(hover:none){
  .item .check,.item .star,.item .kebab{opacity:1}
  .item::after{display:none}
}
@media(max-width:560px){
  .toolbar .crumbs{flex:1 0 100%}
  .toolbar .refresh-btn{display:none}
  .chips{flex-wrap:nowrap;overflow-x:auto;padding-bottom:2px;scrollbar-width:none;-ms-overflow-style:none}
  .chips::-webkit-scrollbar{display:none}
}
@media(prefers-reduced-motion:reduce){
  *{animation-duration:1ms !important;transition-duration:1ms !important}
}
"""
TPL_SHELL = r"""
<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="color-scheme" content="dark">
<meta name="theme-color" content="#090B10">
<title>{{ app_name }} · {{ active }}</title>
<style>{{ css|safe }}</style>
</head>
<body>
<script id="bootstrap" type="application/json">{{ bootstrap|safe }}</script>
<div class="app" id="app">
  <div class="nav-scrim" id="nav-scrim"></div>
  <aside class="sidebar" id="sidebar">
    <div class="side-top">
      <div class="side-brand">
        <div class="mark">T</div>
        <div class="who"><strong>{{ app_name }}</strong><small>Personal drive</small></div>
      </div>
      <button class="rail-btn" id="rail-btn" type="button" aria-label="Collapse sidebar" title="Collapse sidebar">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M15 6l-6 6 6 6"/></svg>
      </button>
    </div>
    <nav aria-label="Drive">
      <a href="/dashboard" class="{{ 'active' if active == 'dashboard' else '' }}"{{ ' aria-current=page' if active == 'dashboard' else '' }}>
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7"><rect x="3" y="3" width="7" height="7" rx="2"/><rect x="14" y="3" width="7" height="7" rx="2"/><rect x="3" y="14" width="7" height="7" rx="2"/><rect x="14" y="14" width="7" height="7" rx="2"/></svg>
        <span class="nav-label">Dashboard</span></a>
      <a href="/files" class="{{ 'active' if active == 'files' else '' }}"{{ ' aria-current=page' if active == 'files' else '' }}>
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7"><path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/></svg>
        <span class="nav-label">All files</span></a>
      <a href="/recent" class="{{ 'active' if active == 'recent' else '' }}"{{ ' aria-current=page' if active == 'recent' else '' }}>
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/></svg>
        <span class="nav-label">Recent</span></a>
      <a href="/favorites" class="{{ 'active' if active == 'favorites' else '' }}"{{ ' aria-current=page' if active == 'favorites' else '' }}>
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7"><path d="m12 3 2.6 5.6 6.1.8-4.5 4.2 1.1 6-5.3-3-5.3 3 1.1-6L3.3 9.4l6.1-.8z"/></svg>
        <span class="nav-label">Favorites</span></a>
      <a href="/uploads" class="{{ 'active' if active == 'uploads' else '' }}"{{ ' aria-current=page' if active == 'uploads' else '' }}>
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7"><path d="M12 16V4m0 0 4 4m-4-4L8 8"/><path d="M4 15v3a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-3"/></svg>
        <span class="nav-label">Uploads</span> <span class="nav-badge" id="nav-uploads"></span></a>
      <a href="/trash" class="{{ 'active' if active == 'trash' else '' }}"{{ ' aria-current=page' if active == 'trash' else '' }}>
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7"><path d="M4 7h16M9 7V5h6v2M6 7l1 12h10l1-12"/></svg>
        <span class="nav-label">Trash</span></a>
    </nav>
    <div class="side-bottom">
      <a class="side-link {{ 'active' if active == 'settings' else '' }}" href="/settings"{{ ' aria-current=page' if active == 'settings' else '' }}>
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7"><circle cx="12" cy="12" r="3"/><path d="M4 12h2m12 0h2M12 4v2m0 12v2M6.3 6.3l1.4 1.4m8.6 8.6 1.4 1.4m0-11.4-1.4 1.4M7.7 16.3l-1.4 1.4"/></svg>
        <span class="nav-label">Settings</span></a>
      <div class="side-account">
        <div class="avatar">{{ (username or 'U')[0]|upper }}</div>
        <div class="who"><strong>{{ username }}</strong><small>Telegram drive</small></div>
        <form method="post" action="/logout">
          <input type="hidden" name="_csrf" value="{{ csrf }}">
          <button class="signout" type="submit" aria-label="Sign out" title="Sign out">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4"/><path d="M16 17l5-5-5-5M21 12H9"/></svg>
          </button>
        </form>
      </div>
    </div>
  </aside>

  <div class="main">
    <header class="topbar">
      <button class="icon-btn" id="menu-toggle" type="button" aria-label="Open navigation">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M4 7h16M4 12h16M4 17h16"/></svg>
      </button>
      <div class="search">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/></svg>
        <input id="search" type="text" placeholder="Search files and folders…" autocomplete="off" aria-label="Search">
      </div>
      <div class="chip hide-mobile" id="tg-chip"><span class="dot"></span><span>Checking…</span></div>
      <button class="btn primary upload-top" id="upload-btn" type="button">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" style="width:14px;height:14px"><path d="M12 16V4m0 0 4 4m-4-4L8 8"/><path d="M4 15v3a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-3"/></svg>
        Upload</button>
      <input type="file" id="file-input" multiple hidden>
    </header>
    <main class="content" id="view" role="main"></main>
    <footer class="app-foot">{{ app_name }} v{{ version }} · build {{ build }}</footer>
  </div>
</div>

<nav class="tabbar" aria-label="Sections">
  <a href="/dashboard" class="{{ 'active' if active == 'dashboard' else '' }}">
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7"><path d="M4 11 12 4l8 7v8a1 1 0 0 1-1 1h-5v-6H10v6H5a1 1 0 0 1-1-1z"/></svg>Home</a>
  <a href="/files" class="{{ 'active' if active == 'files' else '' }}">
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7"><path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/></svg>Files</a>
  <a href="/uploads" class="{{ 'active' if active == 'uploads' else '' }}">
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7"><path d="M12 16V4m0 0 4 4m-4-4L8 8"/><path d="M4 15v3a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-3"/></svg>Uploads</a>
  <a href="/favorites" class="{{ 'active' if active == 'favorites' else '' }}">
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7"><path d="m12 3 2.6 5.6 6.1.8-4.5 4.2 1.1 6-5.3-3-5.3 3 1.1-6L3.3 9.4l6.1-.8z"/></svg>Saved</a>
  <a href="/settings" class="{{ 'active' if active == 'settings' else '' }}">
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7"><circle cx="12" cy="12" r="3"/><path d="M4 12h2m12 0h2M12 4v2m0 12v2M6.3 6.3l1.4 1.4m8.6 8.6 1.4 1.4m0-11.4-1.4 1.4M7.7 16.3l-1.4 1.4"/></svg>Settings</a>
</nav>
<button class="fab" id="fab-upload" type="button" aria-label="Upload files">
  <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 5v14M5 12h14"/></svg>
</button>
<div class="dropzone" id="dropzone"><div>Drop files to upload here</div></div>
<div id="toasts" aria-live="polite"></div>
<div class="modal-root" id="modal-root"><div class="modal-bg" data-close="1"></div><div id="modal-slot"></div></div>
<div class="tray" id="tray"></div>
<div id="menu-root"></div>
<script>{{ js|safe }}</script>
</body>
</html>
"""
JS_APP = r"""
(function () {
  'use strict';

  var B = {};
  try { B = JSON.parse(document.getElementById('bootstrap').textContent || '{}'); } catch (e) { B = {}; }
  var CSRF = B.csrf || '';
  var ROOT = 'root';

  var state = {
    view: B.view || 'files',
    folder: B.folder || ROOT,
    query: '',
    sort: (B.settings && B.settings.sort) || 'name',
    dir: 'asc',
    filter: 'all',
    mode: (B.settings && B.settings.view_mode) === 'list' ? 'list' : 'grid',
    items: [],
    breadcrumb: [],
    selection: new Set(),
    tree: [],
    tg: null,
    openFile: null,
    jobs: [],
    local: [],
    seenDone: new Set(),
    poll: null,
    busy: false
  };

  function $(sel, root) { return (root || document).querySelector(sel); }
  function $$(sel, root) { return Array.prototype.slice.call((root || document).querySelectorAll(sel)); }
  function esc(value) {
    return String(value == null ? '' : value).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }
  function fmtSize(n) {
    n = Number(n) || 0;
    if (n < 1024) return n + ' B';
    var units = ['KB', 'MB', 'GB', 'TB'], i = -1;
    do { n /= 1024; i++; } while (n >= 1024 && i < units.length - 1);
    return n.toFixed(n < 10 ? 2 : 1) + ' ' + units[i];
  }
  function fmtSpeed(bps) {
    if (!bps || bps < 1) return '';
    return fmtSize(bps) + '/s';
  }
  function fmtDate(ts) {
    if (!ts) return '';
    var d = new Date(ts * 1000);
    return d.toLocaleDateString(undefined, { day: '2-digit', month: 'short', year: 'numeric' });
  }
  function ago(ts) {
    if (!ts) return '';
    var s = Math.max(0, Math.floor(Date.now() / 1000 - ts));
    if (s < 60) return 'just now';
    if (s < 3600) return Math.floor(s / 60) + 'm ago';
    if (s < 86400) return Math.floor(s / 3600) + 'h ago';
    if (s < 604800) return Math.floor(s / 86400) + 'd ago';
    return fmtDate(ts);
  }

  async function api(path, opts) {
    opts = opts || {};
    var init = {
      method: opts.method || 'GET',
      headers: { 'Accept': 'application/json' },
      credentials: 'same-origin'
    };
    if (opts.body !== undefined) {
      init.headers['Content-Type'] = 'application/json';
      init.body = JSON.stringify(opts.body);
    }
    if (init.method !== 'GET') init.headers['X-CSRF-Token'] = CSRF;
    var res = await fetch(path, init);
    var data = null;
    try { data = await res.json(); } catch (e) { data = null; }
    if (res.status === 401) { window.location.href = '/login'; throw new Error('Session expired'); }
    if (!res.ok || !data || data.ok === false) {
      throw new Error((data && data.error) || ('HTTP ' + res.status));
    }
    return data;
  }

  function toast(message, kind) {
    var root = $('#toasts');
    if (!root) return;
    var now = Date.now();
    if (root.dataset.last === message && now - Number(root.dataset.lastAt || 0) < 4000) return;
    root.dataset.last = message;
    root.dataset.lastAt = String(now);
    var node = document.createElement('div');
    node.className = 'toast' + (kind ? ' ' + kind : '');
    node.textContent = message;
    root.appendChild(node);
    while (root.children.length > 3) root.removeChild(root.firstChild);
    setTimeout(function () {
      node.style.opacity = '0';
      node.style.transform = 'translateY(-6px)';
      node.style.transition = '.2s';
      setTimeout(function () { node.remove(); }, 220);
    }, kind === 'err' ? 5000 : 3000);
  }

  function enterView(node) {
    if (!node) return;
    node.classList.remove('view-enter');
    void node.offsetWidth;
    node.classList.add('view-enter');
  }
  function errorListHtml(errors) {
    if (!errors || !errors.length) {
      return '<p class="small muted" style="margin-top:14px">No server errors recorded.</p>';
    }
    return '<p class="small" style="margin:16px 0 8px"><b>Last server errors</b></p>' +
      errors.map(function (e) {
        return '<details style="margin-bottom:8px">' +
          '<summary class="small" style="cursor:pointer">' + esc(e.id) + ' · ' + esc(e.method) + ' ' +
            esc(e.path) + ' · ' + esc(e.type) + ' · ' + esc(new Date(e.ts * 1000).toLocaleString()) + '</summary>' +
          '<div class="small muted" style="margin:8px 0 0;white-space:pre-wrap;word-break:break-word;font-family:ui-monospace,monospace">' +
            esc(e.message) + '\n\n' + esc(e.traceback || '') + '</div></details>';
      }).join('');
  }

  function skeletonGrid(count) {
    var out = '';
    for (var i = 0; i < (count || 8); i++) out += '<div class="skel-card"></div>';
    return '<div class="skels">' + out + '</div>';
  }

  var COLORS = {
    image: '#22d3ee', video: '#a78bfa', audio: '#f472b6', pdf: '#f87171',
    archive: '#fbbf24', doc: '#60a5fa', code: '#34d399', folder: '#8b9cff', other: '#94a3b8'
  };
  var PATHS = {
    folder: 'M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z',
    image: 'M4 5h16v14H4zM8 11a1.6 1.6 0 1 0 0-3.2A1.6 1.6 0 0 0 8 11zm-3 7 5-6 3 3.5 2-2.2L20 18',
    video: 'M4 6h11v12H4zM15 10l5-3v10l-5-3',
    audio: 'M9 18V6l10-2v12M9 18a2.5 2.5 0 1 1-5 0 2.5 2.5 0 0 1 5 0zm10-2a2.5 2.5 0 1 1-5 0 2.5 2.5 0 0 1 5 0z',
    pdf: 'M7 3h7l5 5v13H7zM14 3v5h5M10 13h6M10 17h4',
    archive: 'M4 4h16v5H4zM6 9v11h12V9M10 13h4',
    doc: 'M7 3h7l5 5v13H7zM14 3v5h5M10 12h6M10 16h6',
    code: 'm9 8-4 4 4 4m6-8 4 4-4 4',
    other: 'M7 3h7l5 5v13H7zM14 3v5h5',
    lock: 'M6 11h12v9H6zM9 11V8a3 3 0 0 1 6 0v3'
  };
  function icon(category, encrypted) {
    var color = COLORS[category] || COLORS.other;
    var path = PATHS[category] || PATHS.other;
    var svg = '<svg viewBox="0 0 24 24" fill="none" stroke="' + color + '" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="' + path + '"/></svg>';
    if (encrypted) {
      svg += '<svg viewBox="0 0 24 24" fill="none" stroke="#fbbf24" stroke-width="1.8" style="width:12px;height:12px;position:absolute;right:12px;bottom:12px"><path d="' + PATHS.lock + '"/></svg>';
    }
    return svg;
  }

  function renderChip() {
    var chip = $('#tg-chip');
    if (!chip) return;
    var st = state.tg || {};
    chip.className = 'chip hide-mobile';
    if (st.authorized && st.connected) {
      var me = st.me || {};
      chip.classList.add('ok');
      chip.innerHTML = '<span class="dot"></span><span>' + esc(me.username ? '@' + me.username : (me.first_name || 'Telegram')) + '</span>';
    } else if (st.authorized) {
      chip.classList.add('warn');
      chip.innerHTML = '<span class="dot"></span><span>Reconnecting…</span>';
    } else if (!B.telegram_configured) {
      chip.classList.add('bad');
      chip.innerHTML = '<span class="dot"></span><span>Telegram not configured</span>';
    } else {
      chip.classList.add('bad');
      chip.innerHTML = '<span class="dot"></span><span>Not connected</span> <a href="/connect">Connect</a>';
    }
  }

  async function refreshTg() {
    try {
      var data = await api('/api/tg/status');
      state.tg = data.status || {};
    } catch (err) {
      state.tg = { error: err.message };
    }
    renderChip();
    return state.tg;
  }

  var modalRoot = null;
  function closeModal() {
    if (!modalRoot) return;
    modalRoot.classList.remove('show');
    $('#modal-slot').innerHTML = '';
    state.openFile = null;
  }
  function openModal(opts) {
    modalRoot = $('#modal-root');
    var slot = $('#modal-slot');
    slot.innerHTML =
      '<div class="modal' + (opts.wide ? ' wide' : '') + '" role="dialog" aria-modal="true">' +
        '<h3>' + esc(opts.title) + '</h3>' +
        (opts.hint ? '<p class="hint">' + esc(opts.hint) + '</p>' : '') +
        '<div id="modal-body">' + (opts.body || '') + '</div>' +
        (opts.footer === false ? '' :
        '<div class="actions">' +
          '<button class="btn ghost" data-close="1">' + esc(opts.cancelLabel || 'Cancel') + '</button>' +
          '<button class="btn ' + (opts.danger ? 'danger' : 'primary') + '" id="modal-ok">' + esc(opts.okLabel || 'Save') + '</button>' +
        '</div>') +
      '</div>';
    modalRoot.classList.add('show');
    var ok = $('#modal-ok');
    if (ok) {
      ok.addEventListener('click', async function () {
        ok.disabled = true;
        try {
          var keep = await opts.onSubmit();
          if (keep !== false) closeModal();
        } catch (err) {
          toast(err.message, 'err');
        } finally {
          ok.disabled = false;
        }
      });
    }
    var first = slot.querySelector('input, select');
    if (first) setTimeout(function () { first.focus(); }, 40);
    if (opts.onMount) opts.onMount(slot);
  }

  function flattenTree(nodes, out) {
    out = out || [];
    (nodes || []).forEach(function (node) {
      out.push(node);
      flattenTree(node.children, out);
    });
    return out;
  }

  async function folderOptionsHtml(exclude) {
    var data = await api('/api/folders');
    state.tree = data.tree || [];
    var flat = flattenTree(state.tree);
    var excludeSet = new Set(exclude || []);
    var html = '<option value="' + ROOT + '">My Drive (root)</option>';
    flat.forEach(function (node) {
      if (excludeSet.has(node.id)) return;
      html += '<option value="' + esc(node.id) + '">' + '— '.repeat(node.depth + 1) + esc(node.name) + '</option>';
    });
    return html;
  }

  function selectedIds() { return Array.from(state.selection); }

  function itemHtml(item) {
    var isFolder = item.type === 'folder';
    var category = isFolder ? 'folder' : (item.category || 'other');
    var meta = isFolder
      ? (item.count || 0) + ' item' + ((item.count === 1) ? '' : 's')
      : fmtSize(item.size) + ' · ' + fmtDate(item.created);
    var star = isFolder
      ? '<span class="star empty" aria-hidden="true"></span>'
      : '<button class="star' + (item.favorite ? ' on' : '') + '" data-act="fav" data-id="' + esc(item.id) + '" title="Favorite" aria-label="Favorite">\u2605</button>';
    return '<div class="item' + (state.selection.has(item.id) ? ' selected' : '') + '"' +
      ' data-id="' + esc(item.id) + '" data-type="' + (isFolder ? 'folder' : 'file') + '" tabindex="0" role="button">' +
      '<div class="check" data-act="select" data-id="' + esc(item.id) + '" role="checkbox" aria-label="Select">\u2713</div>' +
      '<div class="thumb" style="--tint:' + (COLORS[category] || COLORS.other) + '">' +
        icon(category, item.encrypted) + '</div>' +
      '<div class="name">' + esc(item.name) + '</div>' +
      '<div class="meta">' + esc(meta) + '</div>' +
      star +
      '<button class="kebab" data-act="menu" data-id="' + esc(item.id) + '" data-type="' +
        (isFolder ? 'folder' : 'file') + '" aria-label="Actions" aria-haspopup="true">\u22ef</button>' +
      '</div>';
  }

  var FILTERS = [
    ['all', 'All'],
    ['image', 'Images'],
    ['video', 'Video'],
    ['audio', 'Audio'],
    ['doc', 'Docs'],
    ['archive', 'Archives'],
    ['other', 'Other']
  ];

  function matchesFilter(item) {
    if (state.filter === 'all') return true;
    if (item.type === 'folder') return true;
    var cat = item.category || 'other';
    if (state.filter === 'doc') return cat === 'doc' || cat === 'pdf';
    if (state.filter === 'other') return cat === 'code' || cat === 'other';
    return cat === state.filter;
  }

  function chipsHtml() {
    return '<div class="chips" role="tablist">' + FILTERS.map(function (pair) {
      return '<button role="tab" aria-selected="' + (state.filter === pair[0] ? 'true' : 'false') +
        '" data-act="filter" data-filter="' + pair[0] + '" class="' + (state.filter === pair[0] ? 'on' : '') + '">' +
        pair[1] + '</button>';
    }).join('') + '</div>';
  }

  var textCache = {};

  function closeMenu() {
    var root = document.getElementById('menu-root');
    if (root) root.innerHTML = '';
  }

  function openItemMenu(anchor, id, type) {
    closeMenu();
    var root = document.getElementById('menu-root');
    if (!root || !anchor) return;
    var item = state.items.filter(function (i) { return i.id === id; })[0] || {};
    var entries;
    if (state.view === 'trash') {
      entries = [['restore-one', 'Restore'], ['delete-one', 'Delete forever', 'danger']];
    } else if (type === 'folder') {
      entries = [['open-one', 'Open'], ['rename', 'Rename'], ['move-one', 'Move'],
                 ['copy-one', 'Copy'], ['trash-one', 'Trash', 'danger']];
    } else {
      entries = [['preview-one', 'Preview'], ['download', 'Download'], ['copy-link', 'Copy link'],
                 ['rename', 'Rename'], ['move-one', 'Move'], ['copy-one', 'Copy'],
                 ['fav-toggle', item.favorite ? 'Remove favorite' : 'Add to favorites'],
                 ['trash-one', 'Trash', 'danger']];
    }
    var menu = document.createElement('div');
    menu.className = 'menu';
    menu.setAttribute('role', 'menu');
    menu.innerHTML = entries.map(function (e) {
      return '<button role="menuitem" data-act="' + e[0] + '" data-id="' + esc(id) +
        '" data-type="' + esc(type) + '"' + (e[2] ? ' class="' + e[2] + '"' : '') + '>' + esc(e[1]) + '</button>';
    }).join('');
    root.appendChild(menu);
    var r = anchor.getBoundingClientRect();
    var w = menu.offsetWidth;
    var h = menu.offsetHeight;
    var left = Math.min(Math.max(8, r.right - w), window.innerWidth - w - 8);
    var top = r.bottom + 6;
    if (top + h > window.innerHeight - 8) top = Math.max(8, r.top - h - 6);
    menu.style.left = left + 'px';
    menu.style.top = top + 'px';
  }

  function bulkbarHtml(trashView) {
    if (!state.selection.size) return '';
    var n = state.selection.size;
    var buttons = trashView
      ? '<button class="btn sm" data-act="bulk-restore">Restore</button>' +
        '<button class="btn sm danger" data-act="bulk-delete">Delete forever</button>'
      : '<button class="btn sm" data-act="bulk-move">Move</button>' +
        '<button class="btn sm" data-act="bulk-copy">Copy</button>' +
        '<button class="btn sm" data-act="bulk-fav">Favorite</button>' +
        '<button class="btn sm danger" data-act="bulk-trash">Trash</button>';
    return '<div class="bulkbar show"><span class="count">' + n + ' selected</span>' + buttons +
      '<button class="btn sm ghost" data-act="clear-sel">Clear</button></div>';
  }

  function toolbarHtml(opts) {
    opts = opts || {};
    var crumbs = '';
    if (state.breadcrumb.length) {
      crumbs = state.breadcrumb.map(function (node, index) {
        var last = index === state.breadcrumb.length - 1;
        var label = esc(node.name);
        var piece = last
          ? '<span class="here">' + label + '</span>'
          : '<a href="/files/' + esc(node.id) + '">' + label + '</a>';
        return piece;
      }).join('<span class="sep">/</span>');
    }
    var sortSel = '<select class="sel" id="sort-select">' +
      ['name', 'date', 'size', 'type'].map(function (key) {
        return '<option value="' + key + '"' + (state.sort === key ? ' selected' : '') + '>' +
          key.charAt(0).toUpperCase() + key.slice(1) + '</option>';
      }).join('') + '</select>';
    return '<div class="toolbar">' +
      '<div class="crumbs">' + crumbs + '</div>' +
      '<div class="spacer"></div>' +
      (opts.noSort ? '' : sortSel) +
      '<div class="seg">' +
        '<button data-act="mode" data-mode="grid" class="' + (state.mode === 'grid' ? 'on' : '') + '">Grid</button>' +
        '<button data-act="mode" data-mode="list" class="' + (state.mode === 'list' ? 'on' : '') + '">List</button>' +
      '</div>' +
      (opts.noNew ? '' : '<button class="btn sm" data-act="new-folder">New folder</button>') +
      '<button class="btn sm ghost refresh-btn" data-act="refresh">Refresh</button>' +
      '</div>';
  }

  function renderItems(opts) {
    opts = opts || {};
    var view = $('#view');
    var trashView = state.view === 'trash';
    var visible = state.items.filter(matchesFilter);
    var body;
    if (!state.items.length) {
      body = '<div class="empty">' +
        '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.4"><path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/></svg>' +
        '<h3>' + esc(opts.emptyTitle || 'Nothing here yet') + '</h3><p>' +
        esc(opts.emptyText || 'Upload a file or create a folder to get started.') + '</p></div>';
    } else if (!visible.length) {
      body = '<div class="empty"><h3>No files match this filter</h3><p>Pick “All” to see everything in this view.</p></div>';
    } else {
      body = '<div class="items' + (state.mode === 'list' ? ' list-view' : '') + '">' +
        visible.map(itemHtml).join('') + '</div>';
    }
    view.innerHTML =
      (opts.title ? '<h1 class="page-title">' + esc(opts.title) + '</h1>' +
        '<p class="page-sub">' + esc(opts.subtitle || '') + '</p>' : '') +
      toolbarHtml(opts) + (trashView ? '' : chipsHtml()) + body + bulkbarHtml(trashView);
    enterView(view);
    var sortSelect = $('#sort-select');
    if (sortSelect) {
      sortSelect.addEventListener('change', function () {
        state.sort = sortSelect.value;
        loadItems();
      });
    }
  }

  async function loadItems() {
    var params = new URLSearchParams({
      view: state.view === 'search' ? 'search' : state.view,
      folder: state.folder,
      sort: state.sort,
      dir: state.dir,
      q: state.query
    });
    try {
      var data = await api('/api/list?' + params.toString());
      state.items = data.items || [];
      state.breadcrumb = data.breadcrumb || [];
      state.selection.forEach(function (id) {
        if (!state.items.some(function (i) { return i.id === id; })) state.selection.delete(id);
      });
      renderItems(viewMeta());
    } catch (err) {
      $('#view').innerHTML = '<div class="empty"><h3>Could not load this view</h3><p>' + esc(err.message) + '</p></div>';
    }
  }

  function viewMeta() {
    switch (state.view) {
      case 'recent': return { title: 'Recent files', subtitle: 'The newest 200 files in your drive.', noNew: true };
      case 'favorites': return { title: 'Favorites', subtitle: 'Files you starred.', noNew: true, emptyTitle: 'No favorites yet', emptyText: 'Star a file to pin it here.' };
      case 'trash': return { title: 'Trash', subtitle: 'Restore items, or delete them permanently.', noNew: true, noSort: false, emptyTitle: 'Trash is empty', emptyText: 'Deleted items appear here before they are purged from Telegram.' };
      case 'search': return { title: 'Search results', subtitle: state.query ? ('Matches for “' + state.query + '”') : '', emptyTitle: 'No matches', emptyText: 'Try a different word.' };
      default: return {};
    }
  }

  async function renderDashboard() {
    var view = $('#view');
    view.innerHTML = skeletonGrid(4);
    var stats, events;
    try {
      var results = await Promise.all([api('/api/stats'), api('/api/activity?limit=12')]);
      stats = results[0].stats;
      events = results[1].events || [];
    } catch (err) {
      view.innerHTML = '<div class="empty"><h3>Could not load the dashboard</h3><p>' + esc(err.message) + '</p></div>';
      return;
    }
    var tg = await refreshTg();
    var dist = stats.distribution || [];
    var maxSize = dist.reduce(function (m, d) { return Math.max(m, d.size); }, 1);
    var bars = dist.length ? dist.map(function (d) {
      var pct = Math.max(3, Math.round((d.size / maxSize) * 100));
      return '<div class="bar-row"><span class="lbl">' + esc(d.category) + '</span>' +
        '<div class="bar"><span style="width:' + pct + '%"></span></div>' +
        '<span class="val">' + fmtSize(d.size) + '</span></div>';
    }).join('') : '<p class="muted small">No files indexed yet.</p>';

    var recent = (stats.recent || []).map(function (f) {
      return '<div class="feed-item"><span class="feed-dot"></span><span class="txt">' + esc(f.name) +
        ' <span class="muted small">· ' + fmtSize(f.size) + '</span></span>' +
        '<span class="t">' + esc(ago(f.created)) + '</span></div>';
    }).join('') || '<p class="muted small">No uploads yet.</p>';

    var feed = events.map(function (e) {
      return '<div class="feed-item"><span class="feed-dot"></span><span class="txt">' + esc(e.message) +
        '</span><span class="t">' + esc(ago(e.ts)) + '</span></div>';
    }).join('') || '<p class="muted small">No activity recorded yet.</p>';

    var queue = (stats.queue || []).slice(0, 4).map(jobHtml).join('');
    var banner = '';
    if (tg && tg.authorized === false) {
      banner = '<div class="panel" style="margin-bottom:16px;padding:14px 16px;border-color:rgba(248,113,113,.35)">' +
        '<strong>Telegram is not connected.</strong> <span class="muted small">Files cannot be uploaded or downloaded until you link your account.</span> ' +
        '<a class="btn sm" href="/connect" style="margin-left:10px">Connect Telegram</a></div>';
    }

    view.innerHTML =
      banner +
      '<h1 class="page-title">Dashboard</h1>' +
      '<p class="page-sub">Everything indexed for this account, and what Telegram is holding for you.</p>' +
      '<div class="bento">' +
        '<div class="stat b-3"><div class="k">Indexed storage</div><div class="v">' + fmtSize(stats.total_size) +
          '</div><div class="s">' + fmtSize(stats.stored_size) + ' in Telegram</div></div>' +
        '<div class="stat b-3"><div class="k">Files</div><div class="v">' + stats.files +
          '</div><div class="s">' + stats.folders + ' folders</div></div>' +
        '<div class="stat b-3"><div class="k">Favorites</div><div class="v">' + stats.favorites +
          '</div><div class="s">' + stats.trash + ' in trash</div></div>' +
        '<div class="stat b-3"><div class="k">Uploads</div><div class="v">' + (stats.active_uploads || 0) +
          '</div><div class="s">active in the queue</div></div>' +
        '<div class="panel b-7"><div class="panel-head"><h3>Recent uploads</h3>' +
          '<a class="small muted" href="/recent">View all</a></div><div class="panel-body">' + recent + '</div></div>' +
        '<div class="panel b-5"><div class="panel-head"><h3>Storage by type</h3></div>' +
          '<div class="panel-body"><div class="bars">' + bars + '</div></div></div>' +
        '<div class="panel b-6"><div class="panel-head"><h3>Activity</h3></div>' +
          '<div class="panel-body"><div class="feed">' + feed + '</div></div></div>' +
        '<div class="panel b-6"><div class="panel-head"><h3>Upload queue</h3>' +
          '<a class="small muted" href="/uploads">Open</a></div><div class="panel-body">' +
          (queue || '<p class="muted small">The queue is empty.</p>') + '</div></div>' +
      '</div>';
    enterView(view);
  }

  function jobHtml(job) {
    var pct = job.total ? Math.min(100, Math.round((job.sent / job.total) * 100)) : 0;
    var cls = job.status === 'error' ? ' err' : (job.status === 'done' ? ' done' : '');
    var label = job.status === 'done' ? 100 : pct;
    var detail = job.status === 'error'
      ? esc(job.error || 'Failed')
      : job.status === 'done'
        ? 'Stored in Telegram'
        : (job.phase === 'encrypting' ? 'Encrypting ' : 'Uploading ') + fmtSize(job.sent) + ' / ' + fmtSize(job.total) +
          (job.speed ? ' · ' + fmtSpeed(job.speed) : '');
    var actions = '';
    if (job.status === 'running' || job.status === 'queued') {
      actions = '<button class="btn sm ghost" data-act="upload-cancel" data-id="' + esc(job.id) + '">Cancel</button>';
    } else if (job.status === 'error' || job.status === 'interrupted') {
      actions = '<button class="btn sm" data-act="upload-retry" data-id="' + esc(job.id) + '">Retry</button>' +
        '<button class="btn sm ghost" data-act="upload-clear" data-id="' + esc(job.id) + '">Clear</button>';
    } else {
      actions = '<button class="btn sm ghost" data-act="upload-clear" data-id="' + esc(job.id) + '">Clear</button>';
    }
    return '<div class="job' + cls + '">' +
      '<div class="top"><span class="n">' + esc(job.name) + '</span>' +
      '<span class="muted small">' + fmtSize(job.size) + '</span></div>' +
      '<div class="bar" role="progressbar" aria-valuenow="' + label + '" aria-valuemin="0" aria-valuemax="100">' +
        '<span style="width:' + label + '%"></span></div>' +
      '<div class="foot"><span>' + detail + '</span><span class="sp"></span>' +
        (job.status === 'error' ? '' : '<span class="pct">' + label + '%</span>') + actions + '</div>' +
      '</div>';
  }

  function localHtml(row) {
    var pct = row.size ? Math.min(100, Math.round((row.loaded / row.size) * 100)) : 0;
    var cls = row.status === 'error' ? ' err' : '';
    var detail = row.status === 'error'
      ? esc(row.error || 'Failed')
      : (row.jobId ? 'Queued…' : 'Sending ' + fmtSize(row.loaded) + ' / ' + fmtSize(row.size));
    var actions = (row.status === 'error' && row.file)
      ? '<button class="btn sm" data-act="upload-resend" data-local="' + esc(row.id) + '">Retry</button>' +
        '<button class="btn sm ghost" data-act="upload-dismiss" data-local="' + esc(row.id) + '">Dismiss</button>'
      : '';
    return '<div class="job' + cls + '">' +
      '<div class="top"><span class="n">' + esc(row.name) + '</span><span class="muted small">' + fmtSize(row.size) + '</span></div>' +
      '<div class="bar" role="progressbar" aria-valuenow="' + pct + '" aria-valuemin="0" aria-valuemax="100">' +
        '<span style="width:' + pct + '%"></span></div>' +
      '<div class="foot"><span>' + detail + '</span><span class="sp"></span>' +
        '<span class="pct">' + pct + '%</span>' + actions + '</div></div>';
  }

  function renderTray() {
    var tray = $('#tray');
    if (!tray) return;
    var rows = state.local.filter(function (r) { return r.status === 'sending' || r.status === 'error'; }).map(localHtml);
    var jobs = state.jobs.filter(function (j) {
      return j.status === 'running' || j.status === 'queued' || j.status === 'error';
    }).slice(0, 4).map(jobHtml);
    var all = rows.concat(jobs);
    if (!all.length) { tray.classList.remove('show'); tray.innerHTML = ''; return; }
    tray.classList.add('show');
    tray.innerHTML = '<h4>Transfers <button data-act="tray-close" title="Hide">×</button></h4>' + all.join('');
  }

  function activeCount() {
    var localActive = state.local.filter(function (r) { return r.status === 'sending'; }).length;
    var serverActive = state.jobs.filter(function (j) { return j.status === 'running' || j.status === 'queued'; }).length;
    return localActive + serverActive;
  }

  function updateNavBadge() {
    var badge = $('#nav-uploads');
    if (!badge) return;
    var n = activeCount();
    badge.textContent = n ? String(n) : '';
  }

  async function pollJobs() {
    try {
      var data = await api('/api/upload/queue');
      var jobs = data.jobs || [];
      var changed = false;
      jobs.forEach(function (job) {
        if (job.status === 'done' && !state.seenDone.has(job.id)) {
          state.seenDone.add(job.id);
          toast('Uploaded ' + job.name, 'ok');
          changed = true;
        }
        if (job.status === 'error' && !state.seenDone.has(job.id + ':err')) {
          state.seenDone.add(job.id + ':err');
          toast(job.name + ': ' + (job.error || 'upload failed'), 'err');
        }
      });
      state.jobs = jobs;
      var liveIds = {};
      jobs.forEach(function (j) { liveIds[j.id] = true; });
      state.local = state.local.filter(function (r) {
        if (r.jobId && liveIds[r.jobId]) return false;
        return r.status === 'sending' || r.status === 'error';
      });
      renderTray();
      updateNavBadge();
      if (state.view === 'uploads') renderUploadsPage();
      if (changed && (state.view === 'files' || state.view === 'recent' || state.view === 'favorites' || state.view === 'dashboard')) {
        if (state.view === 'dashboard') renderDashboard(); else loadItems();
      }
      if (activeCount() === 0) stopPolling();
    } catch (err) {  }
  }

  function startPolling() {
    if (state.poll) return;
    state.poll = setInterval(pollJobs, 600);
    pollJobs();
  }
  function stopPolling() {
    if (state.poll) { clearInterval(state.poll); state.poll = null; }
  }

  function renderUploadsPage() {
    var view = $('#view');
    var jobs = state.jobs.length ? state.jobs : [];
    var body = jobs.length ? jobs.map(jobHtml).join('') : '<div class="empty"><h3>The queue is empty</h3><p>Drop files anywhere in the window, or use the Upload button.</p></div>';
    view.innerHTML = '<h1 class="page-title">Uploads</h1>' +
      '<p class="page-sub">Transfers are handled by the server: browser → temp file → Telegram. Nothing is indexed until Telegram confirms the document.</p>' +
      '<div class="panel"><div class="panel-head"><h3>Queue</h3><button class="btn sm ghost" data-act="refresh">Refresh</button></div>' +
      '<div class="panel-body">' + body + '</div></div>';
    enterView(view);
  }

  function uploadFiles(files) {
    if (!files || !files.length) return;
    if (!B.telegram_configured) {
      toast('The server has no Telegram API pair yet.', 'err');
      return;
    }
    Array.prototype.forEach.call(files, sendOne);
  }

  function sendOne(file) {
    if (file.size > (B.limits.max_upload_bytes || Infinity)) {
      toast(file.name + ' is larger than the limit (' + fmtSize(B.limits.max_upload_bytes) + ').', 'err');
      return;
    }
    var row = {
      id: 'L' + Math.random().toString(36).slice(2),
      file: file,
      name: file.name,
      size: file.size,
      loaded: 0,
      status: 'sending',
      error: null
    };
    state.local.push(row);
    renderTray();
    updateNavBadge();

    var form = new FormData();
    form.append('file', file);
    form.append('folder', state.folder);
    var xhr = new XMLHttpRequest();
    xhr.open('POST', '/api/upload', true);
    xhr.setRequestHeader('X-CSRF-Token', CSRF);
    xhr.setRequestHeader('Accept', 'application/json');
    xhr.upload.onprogress = function (evt) {
      if (evt.lengthComputable) { row.loaded = evt.loaded; renderTray(); }
    };
    xhr.onload = function () {
      var data = null;
      try { data = JSON.parse(xhr.responseText); } catch (e) { data = null; }
      if (xhr.status >= 200 && xhr.status < 300 && data && data.ok) {
        row.jobId = data.job && data.job.id;
        row.loaded = row.size;
        startPolling();
      } else {
        row.status = 'error';
        row.error = (data && data.error) || ('HTTP ' + xhr.status);
        toast(file.name + ': ' + row.error, 'err');
      }
      renderTray();
      updateNavBadge();
    };
    xhr.onerror = function () {
      row.status = 'error';
      row.error = 'Network error while sending to the server.';
      renderTray();
      updateNavBadge();
    };
    xhr.send(form);
  }

  async function renderSettings() {
    var view = $('#view');
    view.innerHTML = '<div class="skels" style="grid-template-columns:repeat(auto-fit,minmax(320px,1fr))">' +
      '<div class="skel-tile"></div><div class="skel-tile"></div></div>';
    var data, tg;
    try {
      data = await api('/api/settings');
      tg = await refreshTg();
    } catch (err) {
      view.innerHTML = '<div class="empty"><h3>Could not load settings</h3><p>' + esc(err.message) + '</p></div>';
      return;
    }
    var s = data.settings || {};
    var crypto = data.crypto || {};
    var server = data.server || {};
    var inst = data.instance || {};
    var me = (tg && tg.me) || {};
    var channel = (tg && tg.channel) || {};

    var credsBody =
      '<div class="kv"><span>Status</span><span>' + (inst.configured ? 'configured' : 'missing') + '</span></div>' +
      '<div class="kv"><span>Source</span><span>' +
        (inst.source === 'env' ? 'environment variables' : (inst.source === 'web' ? 'entered in this panel' : 'not set')) +
      '</span></div>' +
      (inst.api_id ? '<div class="kv"><span>API ID</span><span>' + esc(inst.api_id) + '</span></div>' : '') +
      (inst.api_hash_set ? '<div class="kv"><span>API Hash</span><span>' + esc(inst.api_hash_hint) + '</span></div>' : '') +
      ((inst.env_locked || !inst.can_edit)
        ? '<p class="small muted" style="margin:12px 0 0">' +
            (inst.env_locked
              ? 'This server takes the credentials from TG_API_ID / TG_API_HASH, so the form is read-only.'
              : 'Only the account that set up this server can change these. Nothing else here needs them.') +
          '</p>'
        : '<div class="form-row" style="margin-top:14px">' +
            '<div class="field" style="flex:1"><label>API ID</label>' +
              '<input type="text" id="cred-id" inputmode="numeric" value="' + esc(inst.api_id || '') + '" placeholder="1234567"></div>' +
            '<div class="field" style="flex:2"><label>API Hash</label>' +
              '<input type="password" id="cred-hash" autocomplete="off" placeholder="' +
                (inst.api_hash_set ? 'stored: ' + esc(inst.api_hash_hint) : '32 hex characters') + '"></div>' +
          '</div>' +
          '<div class="form-row" style="margin-top:10px">' +
            '<button class="btn sm" data-act="save-creds">Save</button>' +
            (inst.source === 'web' ? '<button class="btn sm ghost" data-act="clear-creds">Remove</button>' : '') +
          '</div>') +
      '<p class="small muted" style="margin:12px 0 0">Server-wide. Entered once; every account then needs only its phone number.</p>';

    var tgBody = tg && tg.authorized
      ? '<div class="kv"><span>Account</span><span>' + esc(me.username ? '@' + me.username : (me.first_name || String(me.id))) + '</span></div>' +
        '<div class="kv"><span>Session</span><span>' + (tg.connected ? 'connected' : 'disconnected') + '</span></div>' +
        '<div class="kv"><span>Storage channel</span><span>' + esc(channel.title || 'not created') + '</span></div>' +
        '<div class="kv"><span>Premium</span><span>' + (me.premium ? 'yes (4 GB files)' : 'no (2 GB files)') + '</span></div>' +
        '<div class="form-row" style="margin-top:14px">' +
          '<button class="btn sm" data-act="tg-reconnect">Reconnect</button>' +
          '<button class="btn sm ghost" data-act="tg-disconnect">Disconnect</button>' +
          '<button class="btn sm danger" data-act="tg-revoke">Revoke session</button>' +
        '</div>'
      : '<div class="kv"><span>Status</span><span>' + (data.telegram_configured ? 'not connected' : 'server not configured') + '</span></div>' +
        '<a class="btn sm" href="/connect" style="margin-top:12px;display:inline-flex">Connect Telegram</a>';

    var cryptoBody =
      '<div class="kv"><span>Package available</span><span>' + (crypto.available ? 'yes' : 'no') + '</span></div>' +
      '<div class="kv"><span>Vault</span><span>' + (crypto.unlocked ? 'unlocked' : (crypto.configured ? 'locked' : 'not created')) + '</span></div>' +
      '<div class="kv"><span>Encrypt new uploads</span><span>' + (s.encrypt_uploads ? 'on' : 'off') + '</span></div>' +
      '<div class="kv"><span>Record size</span><span>' + fmtSize(crypto.chunk_size) + '</span></div>' +
      '<p class="small muted" style="margin:12px 0 0">AES-256-GCM at rest. The key lives in server memory while unlocked, so this is not end-to-end encryption. Losing the passphrase loses the files.</p>' +
      '<div class="form-row" style="margin-top:14px">' +
        '<div class="field" style="flex:2"><label>Passphrase</label><input type="password" id="passphrase" placeholder="' + (crypto.configured ? 'Vault passphrase' : 'Choose a vault passphrase') + '" autocomplete="new-password"></div>' +
        '<button class="btn sm" data-act="crypto-unlock">' + (crypto.unlocked ? 'Re-unlock' : 'Unlock') + '</button>' +
        '<button class="btn sm ghost" data-act="crypto-lock"' + (crypto.unlocked ? '' : ' disabled') + '>Lock</button>' +
      '</div>' +
      '<label class="switch" style="margin-top:10px"><input type="checkbox" id="enc-toggle"' + (s.encrypt_uploads ? ' checked' : '') + '> Encrypt new uploads</label>';

    var transferBody =
      '<div class="form-row">' +
        '<div class="field"><label>Upload part size</label><select id="chunk-kb">' +
          [32, 64, 128, 256, 512].map(function (v) {
            return '<option value="' + v + '"' + (Number(s.chunk_kb) === v ? ' selected' : '') + '>' + v + ' KB</option>';
          }).join('') + '</select></div>' +
        '<div class="field"><label>Concurrent uploads</label><select id="concurrency">' +
          [1, 2, 3, 4, 6, 8].map(function (v) {
            return '<option value="' + v + '"' + (Number(s.concurrency) === v ? ' selected' : '') + '>' + v + '</option>';
          }).join('') + '</select></div>' +
        '<button class="btn sm" data-act="save-transfer">Save</button>' +
      '</div>' +
      '<div class="kv" style="margin-top:12px"><span>Maximum file size</span><span>' + fmtSize(server.max_upload_bytes) + '</span></div>' +
      '<div class="kv"><span>Download request size</span><span>' + fmtSize(B.limits.download_request_size) + '</span></div>';

    var appearanceBody =
      '<div class="form-row">' +
        '<div class="field"><label>Default sort</label><select id="sort-pref">' +
          ['name', 'date', 'size', 'type'].map(function (v) {
            return '<option value="' + v + '"' + (s.sort === v ? ' selected' : '') + '>' + v + '</option>';
          }).join('') + '</select></div>' +
        '<div class="field"><label>Layout</label><select id="view-pref">' +
          ['grid', 'list'].map(function (v) {
            return '<option value="' + v + '"' + (s.view_mode === v ? ' selected' : '') + '>' + v + '</option>';
          }).join('') + '</select></div>' +
        '<button class="btn sm" data-act="save-appearance">Save</button>' +
      '</div>';

    var accountBody =
      '<div class="field"><label>Current password</label><input type="password" id="pw-current" autocomplete="current-password"></div>' +
      '<div class="field"><label>New password</label><input type="password" id="pw-new" autocomplete="new-password"></div>' +
      '<button class="btn sm" data-act="change-password">Change password</button>';

    var diagBody =
      '<div id="diag-body" class="small muted">Checks disk writes, the JSON index, the Telegram session and free space on this device.</div>' +
      '<div class="form-row" style="margin-top:12px">' +
        '<button class="btn sm" data-act="run-selftest">Run self-test</button>' +
        '<button class="btn sm ghost" data-act="load-diag">Environment &amp; errors</button>' +
      '</div>';

    var serverBody =
      '<div class="kv"><span>Version</span><span>' + esc(server.version) + '</span></div>' +
      '<div class="kv"><span>Build</span><span>' + esc(server.build) + '</span></div>' +
      '<div class="kv"><span>Telegram API</span><span>' + (data.telegram_configured ? 'configured' : 'missing') + '</span></div>';

    view.innerHTML =
      '<h1 class="page-title">Settings</h1><p class="page-sub">Connection, encryption and transfer behaviour.</p>' +
      '<div class="settings-grid">' +
        '<div class="panel"><div class="panel-head"><h3>Telegram API</h3></div><div class="panel-body">' + credsBody + '</div></div>' +
        '<div class="panel"><div class="panel-head"><h3>Telegram account</h3></div><div class="panel-body">' + tgBody + '</div></div>' +
        '<div class="panel"><div class="panel-head"><h3>Encryption</h3></div><div class="panel-body">' + cryptoBody + '</div></div>' +
        '<div class="panel"><div class="panel-head"><h3>Transfers</h3></div><div class="panel-body">' + transferBody + '</div></div>' +
        '<div class="panel"><div class="panel-head"><h3>Appearance</h3></div><div class="panel-body">' + appearanceBody + '</div></div>' +
        '<div class="panel"><div class="panel-head"><h3>Account</h3></div><div class="panel-body">' + accountBody + '</div></div>' +
        '<div class="panel"><div class="panel-head"><h3>Server</h3></div><div class="panel-body">' + serverBody + '</div></div>' +
        (inst.can_edit
          ? '<div class="panel"><div class="panel-head"><h3>Diagnostics</h3></div><div class="panel-body">' + diagBody + '</div></div>'
          : '') +
      '</div>';
    enterView(view);
  }

  var TEXT_EXT = {
    txt: 1, md: 1, markdown: 1, rst: 1, log: 1, csv: 1, tsv: 1, json: 1, jsonl: 1,
    yaml: 1, yml: 1, toml: 1, ini: 1, cfg: 1, conf: 1, env: 1, sql: 1, py: 1, js: 1,
    mjs: 1, ts: 1, jsx: 1, tsx: 1, c: 1, h: 1, cpp: 1, hpp: 1, cc: 1, cs: 1, rs: 1,
    go: 1, java: 1, kt: 1, rb: 1, php: 1, sh: 1, bash: 1, zsh: 1, lua: 1, html: 1,
    htm: 1, css: 1, scss: 1, xml: 1, svg: 1, srt: 1, vtt: 1, diff: 1, patch: 1
  };

  function isTextItem(item) {
    if (!item || item.type !== 'file') return false;
    var mime = (item.mime || '').toLowerCase();
    if (mime.indexOf('text/') === 0) return true;
    if (mime === 'application/json' || mime === 'application/xml' ||
        mime === 'application/javascript' || mime === 'application/x-yaml') return true;
    var name = item.name || '';
    var ext = name.indexOf('.') >= 0 ? name.split('.').pop().toLowerCase() : '';
    return !!TEXT_EXT[ext];
  }

  function copyText(value) {
    function done() { toast('Link copied', 'ok'); }
    function fallback() {
      var area = document.createElement('textarea');
      area.value = value;
      area.setAttribute('readonly', '');
      area.style.position = 'fixed';
      area.style.top = '-1000px';
      document.body.appendChild(area);
      area.select();
      var copied = false;
      try { copied = document.execCommand('copy'); } catch (e) { copied = false; }
      document.body.removeChild(area);
      if (copied) done();
      else toast('Copy not allowed here — long-press the download button instead.', 'err');
    }
    if (navigator.clipboard && window.isSecureContext) {
      navigator.clipboard.writeText(value).then(done).catch(fallback);
    } else {
      fallback();
    }
  }

  function fileLink(id) {
    return window.location.origin + '/s/' + encodeURIComponent(id);
  }

  function textToolbar(id) {
    return '<div class="textbar">' +
      '<button class="btn sm" data-act="text-edit">Edit</button>' +
      '<button class="btn sm ghost" data-act="copy-link" data-id="' + esc(id) + '">Copy link</button>' +
      '<button class="btn sm ghost" data-act="open-raw" data-id="' + esc(id) + '">Open in tab</button>' +
      '</div>';
  }

  async function loadText(id) {
    var box = $('#text-view');
    if (!box) return;
    try {
      var res = await api('/api/file/text?id=' + encodeURIComponent(id));
      var file = res.file || {};
      textCache[id] = file.text || '';
      box.innerHTML = '<pre class="pre">' + esc(file.text || '') + '</pre>' +
        (file.truncated ? '<p class="small muted" style="margin:8px 0 0">Showing the first 1 MB.</p>' : '');
    } catch (err) {
      box.innerHTML = '<div class="empty"><h3>Could not read this file</h3><p>' + esc(err.message) + '</p></div>';
    }
  }

  async function openItem(id, type) {
    if (type === 'folder') {
      window.location.href = '/files/' + encodeURIComponent(id);
      return;
    }
    var item = state.items.filter(function (i) { return i.id === id; })[0];
    if (!item) return;
    state.openFile = item;
    var src = '/s/' + encodeURIComponent(id);
    var body;
    var mediaError = null;
    var needsStream = item.category === 'image' || item.category === 'video' ||
      item.category === 'audio' || item.category === 'pdf';
    if (item.encrypted && !(await vaultUnlocked())) {
      body = '<div class="empty"><h3>Vault locked</h3><p>Unlock the encryption vault in Settings to view this file.</p></div>';
      needsStream = false;
    } else if (needsStream) {
      try {
        await api('/api/file/ready?id=' + encodeURIComponent(id));
      } catch (err) {
        mediaError = err.message;
      }
    }
    if (mediaError) {
      body = '<div class="empty"><h3>Cannot open this file</h3><p>' + esc(mediaError) + '</p></div>';
    } else if (item.category === 'image') {
      body = '<div class="preview"><img src="' + src + '" alt=""></div>';
    } else if (item.category === 'video') {
      body = '<div class="preview"><video src="' + src + '" controls playsinline preload="metadata"></video></div>';
    } else if (item.category === 'audio') {
      body = '<div class="preview" style="padding:22px;width:100%"><audio src="' + src + '" controls style="width:100%"></audio></div>';
    } else if (item.category === 'pdf') {
      body = '<div class="preview"><iframe src="' + src + '" title="PDF"></iframe></div>' +
        '<p class="small muted" style="margin:8px 0 0">If the PDF does not open, use Download.</p>';
    } else if (item.encrypted && !vaultCache) {
      body = '<div class="empty"><h3>Vault locked</h3><p>Unlock the encryption vault in Settings to view this file.</p></div>';
    } else if (isTextItem(item)) {
      body = '<div class="textwrap">' + textToolbar(id) +
        '<div id="text-view" class="textview"><span class="muted">Loading…</span></div></div>';
    } else {
      body = '<div class="empty"><h3>No preview for this type</h3><p>' + esc(item.mime) + ' · ' + fmtSize(item.size) + '</p></div>';
    }
    body += '<div class="form-row" style="margin-top:14px">' +
      '<a class="btn sm" href="/d/' + encodeURIComponent(id) + '">Download</a>' +
      (isTextItem(item) ? '' : '<button class="btn sm ghost" data-act="copy-link" data-id="' + esc(id) + '">Copy link</button>') +
      '<button class="btn sm ghost" data-act="rename" data-id="' + esc(id) + '" data-type="file">Rename</button>' +
      '<button class="btn sm ghost" data-act="move-one" data-id="' + esc(id) + '">Move</button>' +
      '<button class="btn sm danger" data-act="trash-one" data-id="' + esc(id) + '">Trash</button>' +
      '</div>';
    openModal({ title: item.name, hint: fmtSize(item.size) + ' · ' + esc(item.mime), body: body, footer: false, wide: true });
    if (isTextItem(item) && !(item.encrypted && !vaultCache)) loadText(id);
  }

  var vaultCache = null;
  async function vaultUnlocked() {
    if (vaultCache !== null) return vaultCache;
    try {
      var data = await api('/api/crypto/status');
      vaultCache = !!(data.crypto && data.crypto.unlocked);
    } catch (e) { vaultCache = false; }
    return vaultCache;
  }

  async function handleAction(act, data, el) {
    try {
      switch (act) {
        case 'menu':
          openItemMenu(el, data.id, data.type);
          break;
        case 'filter':
          state.filter = data.filter || 'all';
          state.selection.clear();
          renderItems(viewMeta());
          break;
        case 'open-one':
          openItem(data.id, 'folder');
          break;
        case 'preview-one':
          openItem(data.id, 'file');
          break;
        case 'copy-link':
          copyText(fileLink(data.id));
          break;
        case 'open-raw':
          window.open('/s/' + encodeURIComponent(data.id), '_blank');
          break;
        case 'text-edit': {
          var openItemRef = state.openFile;
          var box = $('#text-view');
          if (!openItemRef || !box) break;
          box.innerHTML = '<textarea id="text-area" class="textedit" spellcheck="false"></textarea>';
          $('#text-area').value = textCache[openItemRef.id] != null ? textCache[openItemRef.id] : '';
          var bar = document.querySelector('.textbar');
          if (bar) {
            bar.innerHTML = '<button class="btn sm" data-act="text-save">Save</button>' +
              '<button class="btn sm ghost" data-act="text-cancel">Cancel</button>';
          }
          $('#text-area').focus();
          break;
        }
        case 'text-save': {
          var target = state.openFile;
          var area = $('#text-area');
          if (!target || !area) break;
          var saveBtn = document.querySelector('[data-act="text-save"]');
          if (saveBtn) { saveBtn.disabled = true; saveBtn.textContent = 'Saving…'; }
          try {
            await api('/api/file/content', { method: 'POST', body: { id: target.id, text: area.value } });
            toast('Saved', 'ok');
            closeModal();
            loadItems();
          } catch (err) {
            toast(err.message, 'err');
            if (saveBtn) { saveBtn.disabled = false; saveBtn.textContent = 'Save'; }
          }
          break;
        }
        case 'text-cancel': {
          var shown = state.openFile;
          if (!shown) break;
          var barBack = document.querySelector('.textbar');
          if (barBack) {
            barBack.innerHTML = '<button class="btn sm" data-act="text-edit">Edit</button>' +
              '<button class="btn sm ghost" data-act="copy-link" data-id="' + esc(shown.id) + '">Copy link</button>' +
              '<button class="btn sm ghost" data-act="open-raw" data-id="' + esc(shown.id) + '">Open in tab</button>';
          }
          loadText(shown.id);
          break;
        }
        case 'fav-toggle': {
          var favItem = state.items.filter(function (i) { return i.id === data.id; })[0] || {};
          await api('/api/favorite', { method: 'POST', body: { ids: [data.id], value: !favItem.favorite } });
          if (state.view === 'favorites') loadItems();
          else { favItem.favorite = !favItem.favorite; renderItems(viewMeta()); }
          break;
        }
        case 'restore-one':
          await api('/api/restore', { method: 'POST', body: { ids: [data.id] } });
          toast('Restored', 'ok');
          state.selection.clear();
          loadItems();
          break;
        case 'delete-one':
          openModal({
            title: 'Delete forever', danger: true, okLabel: 'Delete',
            hint: 'The index entry is removed and the Telegram message is purged when nothing else references it. This cannot be undone.',
            body: '',
            onSubmit: async function () {
              var one = await api('/api/delete', { method: 'POST', body: { ids: [data.id] } });
              toast('Deleted ' + one.deleted + ' item(s), purged ' + one.purged + ' message(s)', 'ok');
              if (one.failed && one.failed.length) {
                toast('Kept: Telegram refused to purge (' + one.failed[0].error + ')', 'err');
              }
              state.selection.clear();
              loadItems();
            }
          });
          break;
        case 'select': {
          var id = data.id;
          if (state.selection.has(id)) state.selection.delete(id); else state.selection.add(id);
          var node = document.querySelector('.item[data-id="' + id + '"]');
          if (node) node.classList.toggle('selected', state.selection.has(id));
          var bar = document.querySelector('.bulkbar');
          var fresh = bulkbarHtml(state.view === 'trash');
          if (bar) bar.outerHTML = fresh; else if (fresh) $('#view').insertAdjacentHTML('beforeend', fresh);
          break;
        }
        case 'clear-sel':
          state.selection.clear();
          $$('.item.selected').forEach(function (n) { n.classList.remove('selected'); });
          var b = document.querySelector('.bulkbar');
          if (b) b.classList.remove('show');
          break;
        case 'mode':
          state.mode = data.mode === 'list' ? 'list' : 'grid';
          renderItems(viewMeta());
          break;
        case 'refresh':
          if (state.view === 'dashboard') renderDashboard();
          else if (state.view === 'settings') renderSettings();
          else if (state.view === 'uploads') pollJobs();
          else loadItems();
          break;
        case 'new-folder': {
          var parentOptions = await folderOptionsHtml();
          openModal({
            title: 'New folder', hint: 'Created inside the folder you are viewing.',
            body: '<div class="field"><label>Name</label><input type="text" id="folder-name" placeholder="Documents"></div>' +
                  '<div class="field"><label>Parent</label><select id="folder-parent">' + parentOptions + '</select></div>',
            okLabel: 'Create',
            onMount: function () { var sel = $('#folder-parent'); if (sel) sel.value = state.folder; },
            onSubmit: async function () {
              var name = ($('#folder-name').value || '').trim();
              var parent = $('#folder-parent').value;
              if (!name) { toast('Name is required.', 'err'); return false; }
              await api('/api/folders/create', { method: 'POST', body: { name: name, parent: parent } });
              toast('Folder created', 'ok');
              if (state.view === 'files' || state.view === 'search') loadItems(); else window.location.href = '/files/' + parent;
            }
          });
          break;
        }
        case 'rename': {
          var itemId = data.id;
          var current = (state.items.filter(function (i) { return i.id === itemId; })[0] || {}).name || '';
          openModal({
            title: 'Rename', hint: 'Metadata only — nothing is re-uploaded to Telegram.',
            body: '<div class="field"><label>New name</label><input type="text" id="new-name" value="' + esc(current) + '"></div>',
            okLabel: 'Rename',
            onSubmit: async function () {
              var name = ($('#new-name').value || '').trim();
              if (!name) { toast('Name is required.', 'err'); return false; }
              await api('/api/rename', { method: 'POST', body: { id: itemId, name: name } });
              toast('Renamed', 'ok');
              closeModal();
              loadItems();
            }
          });
          break;
        }
        case 'fav': {
          var favId = data.id;
          var isFav = !!(state.items.filter(function (i) { return i.id === favId; })[0] || {}).favorite;
          await api('/api/favorite', { method: 'POST', body: { ids: [favId], value: !isFav } });
          if (state.view === 'favorites') loadItems();
          else {
            state.items.forEach(function (i) { if (i.id === favId) i.favorite = !isFav; });
            renderItems(viewMeta());
          }
          break;
        }
        case 'download':
          window.location.href = '/d/' + encodeURIComponent(data.id);
          break;
        case 'trash-one':
          await api('/api/trash', { method: 'POST', body: { ids: [data.id] } });
          toast('Moved to trash', 'ok');
          state.selection.clear();
          loadItems();
          break;
        case 'bulk-trash':
          await api('/api/trash', { method: 'POST', body: { ids: selectedIds() } });
          toast('Moved to trash', 'ok');
          state.selection.clear();
          loadItems();
          break;
        case 'bulk-restore':
          await api('/api/restore', { method: 'POST', body: { ids: selectedIds() } });
          toast('Restored', 'ok');
          state.selection.clear();
          loadItems();
          break;
        case 'bulk-delete':
          openModal({
            title: 'Delete forever', danger: true, okLabel: 'Delete',
            hint: 'These items are removed from the index and their Telegram messages are purged when nothing else references them. This cannot be undone.',
            body: '<p class="small muted">' + state.selection.size + ' item(s) selected.</p>',
            onSubmit: async function () {
              var res = await api('/api/delete', { method: 'POST', body: { ids: selectedIds() } });
              toast('Deleted ' + res.deleted + ' item(s), purged ' + res.purged + ' message(s)', 'ok');
              if (res.failed && res.failed.length) {
                toast(res.failed.length + ' item(s) kept: Telegram refused to purge them (' + res.failed[0].error + ')', 'err');
              }
              state.selection.clear();
              loadItems();
            }
          });
          break;
        case 'bulk-fav':
          await api('/api/favorite', { method: 'POST', body: { ids: selectedIds(), value: true } });
          toast('Added to favorites', 'ok');
          state.selection.clear();
          loadItems();
          break;
        case 'bulk-move':
        case 'bulk-copy':
        case 'move-one':
        case 'copy-one': {
          var single = (act === 'move-one' || act === 'copy-one');
          var ids = single ? [data.id] : selectedIds();
          var copy = (act === 'bulk-copy' || act === 'copy-one');
          var options = await folderOptionsHtml(single ? [] : ids.filter(function (x) { return x.indexOf('d_') === 0; }));
          openModal({
            title: copy ? 'Copy to folder' : 'Move to folder',
            hint: copy ? 'Copies are new index entries pointing at the same Telegram message; nothing is re-uploaded.' : 'Updates the index only.',
            body: '<div class="field"><label>Destination</label><select id="target-folder">' + options + '</select></div>',
            okLabel: copy ? 'Copy' : 'Move',
            onSubmit: async function () {
              var target = $('#target-folder').value;
              await api(copy ? '/api/copy' : '/api/move', { method: 'POST', body: { ids: ids, target: target } });
              toast(copy ? 'Copied' : 'Moved', 'ok');
              state.selection.clear();
              closeModal();
              loadItems();
            }
          });
          break;
        }
        case 'upload-cancel':
          await api('/api/upload/cancel', { method: 'POST', body: { job: data.id } });
          pollJobs();
          break;
        case 'upload-retry':
          await api('/api/upload/retry', { method: 'POST', body: { job: data.id } });
          startPolling();
          break;
        case 'upload-clear':
          await api('/api/upload/clear', { method: 'POST', body: { job: data.id } });
          pollJobs();
          break;
        case 'tray-close':
          $('#tray').classList.remove('show');
          break;
        case 'crypto-unlock': {
          var pass = ($('#passphrase') || {}).value || '';
          if (pass.length < 8) { toast('Use at least 8 characters.', 'err'); break; }
          var res = await api('/api/crypto/unlock', { method: 'POST', body: { passphrase: pass } });
          vaultCache = true;
          toast(res.created ? 'Vault created and unlocked' : 'Vault unlocked', 'ok');
          renderSettings();
          break;
        }
        case 'crypto-lock':
          await api('/api/crypto/lock', { method: 'POST', body: {} });
          vaultCache = false;
          toast('Vault locked', 'ok');
          renderSettings();
          break;
        case 'save-transfer': {
          var chunk = Number($('#chunk-kb').value);
          var conc = Number($('#concurrency').value);
          await api('/api/settings', { method: 'POST', body: { chunk_kb: chunk, concurrency: conc } });
          toast('Transfer settings saved', 'ok');
          break;
        }
        case 'save-appearance':
          await api('/api/settings', { method: 'POST', body: { sort: $('#sort-pref').value, view_mode: $('#view-pref').value } });
          toast('Appearance saved', 'ok');
          break;
        case 'change-password': {
          var cur = $('#pw-current').value, next = $('#pw-new').value;
          if (!cur || !next) { toast('Fill both password fields.', 'err'); break; }
          await api('/api/password', { method: 'POST', body: { current: cur, new: next } });
          toast('Password changed', 'ok');
          $('#pw-current').value = ''; $('#pw-new').value = '';
          break;
        }
        case 'upload-resend': {
          var resend = state.local.filter(function (r) { return r.id === data.local; })[0];
          if (!resend || !resend.file) { toast('That file is no longer in memory; pick it again.', 'err'); break; }
          state.local = state.local.filter(function (r) { return r !== resend; });
          sendOne(resend.file);
          break;
        }
        case 'upload-dismiss':
          state.local = state.local.filter(function (r) { return r.id !== data.local; });
          renderTray();
          break;
        case 'run-selftest': {
          var diagBox = $('#diag-body');
          diagBox.innerHTML = '<span class="muted">Running…</span>';
          var testRes = await api('/api/selftest', { method: 'POST', body: {} });
          diagBox.innerHTML = (testRes.checks || []).map(function (c) {
            return '<div class="kv"><span>' + (c.ok ? '\u2713 ' : '\u2717 ') + esc(c.name) + '</span>' +
              '<span style="max-width:56%;text-align:right;word-break:break-word">' + esc(c.detail) + '</span></div>';
          }).join('') + errorListHtml(testRes.errors);
          break;
        }
        case 'load-diag': {
          var diagBox2 = $('#diag-body');
          diagBox2.innerHTML = '<span class="muted">Loading…</span>';
          var diagRes = await api('/api/diagnostics');
          var d = diagRes.diagnostics || {};
          var rt = d.runtime || {}, st2 = d.storage || {}, tg2 = d.telegram || {};
          var rows = function (obj) {
            return Object.keys(obj).map(function (k) {
              return '<div class="kv"><span>' + esc(k) + '</span><span style="max-width:58%;text-align:right;word-break:break-all">' +
                esc(String(obj[k])) + '</span></div>';
            }).join('');
          };
          diagBox2.innerHTML =
            '<p class="small" style="margin:0 0 6px"><b>Runtime</b></p>' + rows(rt) +
            '<p class="small" style="margin:14px 0 6px"><b>Storage</b></p>' + rows(st2) +
            '<p class="small" style="margin:14px 0 6px"><b>Telegram</b></p>' + rows(tg2) +
            errorListHtml(d.errors);
          break;
        }
        case 'save-creds': {
          var credId = ($('#cred-id').value || '').trim();
          var credHash = ($('#cred-hash').value || '').trim();
          if (!credId) { toast('API ID is required.', 'err'); break; }
          var credRes = await api('/api/instance/credentials', { method: 'POST', body: { api_id: credId, api_hash: credHash } });
          toast('Telegram API credentials saved', 'ok');
          B.telegram_configured = !!(credRes.instance && credRes.instance.configured);
          await refreshTg();
          renderSettings();
          break;
        }
        case 'clear-creds':
          openModal({
            title: 'Remove API credentials', danger: true, okLabel: 'Remove',
            hint: 'The stored API ID and API Hash are deleted from data/instance.json. Existing Telegram sessions stop working until you enter them again.',
            body: '',
            onSubmit: async function () {
              await api('/api/instance/clear', { method: 'POST', body: {} });
              toast('Credentials removed', 'ok');
              B.telegram_configured = false;
              await refreshTg();
              renderSettings();
            }
          });
          break;
        case 'tg-reconnect':
          await api('/api/tg/reconnect', { method: 'POST', body: {} });
          toast('Reconnected', 'ok');
          renderSettings();
          break;
        case 'tg-disconnect':
          await api('/api/tg/disconnect', { method: 'POST', body: { revoke: false } });
          toast('Client disconnected (session kept)', 'ok');
          renderSettings();
          break;
        case 'tg-revoke':
          openModal({
            title: 'Revoke the Telegram session', danger: true, okLabel: 'Revoke',
            hint: 'This logs the session out on Telegram. Existing files stay in the channel; you will need to log in again to reach them.',
            body: '',
            onSubmit: async function () {
              await api('/api/tg/disconnect', { method: 'POST', body: { revoke: true } });
              toast('Session revoked', 'ok');
              renderSettings();
            }
          });
          break;
        default:
          break;
      }
    } catch (err) {
      toast(err.message, 'err');
    }
  }

  document.addEventListener('click', function (ev) {
    var actEl = ev.target.closest ? ev.target.closest('[data-act]') : null;
    if (actEl) {
      ev.preventDefault();
      ev.stopPropagation();
      handleAction(actEl.dataset.act, actEl.dataset, actEl);
      if (actEl.closest('.menu')) closeMenu();
      return;
    }
    closeMenu();
    if (ev.target.closest('[data-close]')) { closeModal(); return; }
    var item = ev.target.closest ? ev.target.closest('.item') : null;
    if (item) {
      if (ev.shiftKey) { handleAction('select', { id: item.dataset.id }); return; }
      openItem(item.dataset.id, item.dataset.type);
    }
  });

  document.addEventListener('keydown', function (ev) {
    if (ev.key === 'Escape') {
      closeModal();
      closeMenu();
      $('#app').classList.remove('nav-open');
      var sc = document.getElementById('nav-scrim');
      if (sc) sc.classList.remove('show');
    }
    if ((ev.key === 'Enter' || ev.key === ' ') && ev.target.classList && ev.target.classList.contains('item')) {
      ev.preventDefault();
      openItem(ev.target.dataset.id, ev.target.dataset.type);
    }
    if (ev.key === 'Delete' && state.selection.size && document.activeElement === document.body) {
      handleAction(state.view === 'trash' ? 'bulk-delete' : 'bulk-trash', {});
    }
  });

  var searchTimer = null;
  document.addEventListener('input', function (ev) {
    if (ev.target.id !== 'search') return;
    var value = ev.target.value.trim();
    clearTimeout(searchTimer);
    searchTimer = setTimeout(function () {
      state.query = value;
      if (value) {
        state.view = 'search';
        loadItems();
      } else {
        state.view = B.view || 'files';
        state.query = '';
        loadItems();
      }
    }, 280);
  });

  function boot() {
    var uploadBtn = $('#upload-btn');
    var fileInput = $('#file-input');
    if (uploadBtn && fileInput) {
      uploadBtn.addEventListener('click', function () { fileInput.click(); });
      fileInput.addEventListener('change', function () {
        uploadFiles(fileInput.files);
        fileInput.value = '';
      });
    }
    var fab = $('#fab-upload');
    if (fab && fileInput) fab.addEventListener('click', function () { fileInput.click(); });
    var scrim = $('#nav-scrim');
    function setNav(open) {
      $('#app').classList.toggle('nav-open', open);
      if (scrim) scrim.classList.toggle('show', open);
    }
    if (scrim) scrim.addEventListener('click', function () { setNav(false); });
    var menu = $('#menu-toggle');
    if (menu) menu.addEventListener('click', function (ev) {
      ev.stopPropagation();
      setNav(!$('#app').classList.contains('nav-open'));
    });

    document.addEventListener('pointerdown', function (ev) {
      var target = ev.target;
      if (!target || !target.closest) return;
      if (!target.closest('.menu') && !target.closest('[data-act="menu"]')) closeMenu();
      if ($('#app').classList.contains('nav-open')
          && !target.closest('.sidebar') && !target.closest('#menu-toggle')) {
        setNav(false);
      }
    }, true);

    var glowFrame = null;
    var glowCard = null;
    document.addEventListener('pointermove', function (ev) {
      var card = ev.target && ev.target.closest ? ev.target.closest('.item') : null;
      if (!card) { glowCard = null; return; }
      glowCard = card;
      if (glowFrame) return;
      glowFrame = requestAnimationFrame(function () {
        glowFrame = null;
        if (!glowCard) return;
        var r = glowCard.getBoundingClientRect();
        glowCard.style.setProperty('--mx', (ev.clientX - r.left) + 'px');
        glowCard.style.setProperty('--my', (ev.clientY - r.top) + 'px');
      });
    }, { passive: true });

    var railBtn = $('#rail-btn');
    if (railBtn) {
      railBtn.addEventListener('click', function () {
        var collapsed = $('#app').classList.toggle('rail');
        railBtn.setAttribute('aria-label', collapsed ? 'Expand sidebar' : 'Collapse sidebar');
        railBtn.setAttribute('title', collapsed ? 'Expand sidebar' : 'Collapse sidebar');
        try { localStorage.setItem('td-rail', collapsed ? '1' : '0'); } catch (e) {}
      });
      try {
        if (localStorage.getItem('td-rail') === '1' && window.innerWidth > 900) {
          $('#app').classList.add('rail');
          railBtn.setAttribute('aria-label', 'Expand sidebar');
        }
      } catch (e) {}
    }
    window.addEventListener('resize', closeMenu);

    var dropzone = $('#dropzone');
    var dragDepth = 0;
    window.addEventListener('dragenter', function (ev) {
      if (!ev.dataTransfer || Array.prototype.indexOf.call(ev.dataTransfer.types, 'Files') < 0) return;
      dragDepth++;
      dropzone.classList.add('show');
    });
    window.addEventListener('dragover', function (ev) { ev.preventDefault(); });
    window.addEventListener('dragleave', function () {
      dragDepth = Math.max(0, dragDepth - 1);
      if (!dragDepth) dropzone.classList.remove('show');
    });
    window.addEventListener('drop', function (ev) {
      ev.preventDefault();
      dragDepth = 0;
      dropzone.classList.remove('show');
      if (ev.dataTransfer && ev.dataTransfer.files.length) uploadFiles(ev.dataTransfer.files);
    });

    refreshTg().then(function (st) {
      if (st && st.authorized === false && B.telegram_configured && state.view !== 'settings') {
        toast('Telegram is not connected — open Connect to link your account.', 'err');
      }
    });

    startPolling();
    switch (state.view) {
      case 'dashboard': renderDashboard(); break;
      case 'uploads': pollJobs(); renderUploadsPage(); break;
      case 'settings': renderSettings(); break;
      default: loadItems(); break;
    }
  }

  boot();
})();
"""

APP = create_app()

def _pid_is_this_app(pid: int) -> bool:
    """A recycled pid must not block startup: check what the process really is."""
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as handle:
            cmdline = handle.read().decode("utf-8", "replace").replace("\x00", " ").strip()
        if cmdline:
            return "app.py" in cmdline
    except OSError:
        pass
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def acquire_instance_lock() -> Optional[str]:
    """
    Two processes writing the same data directory corrupt it: flock is
    unavailable on Android shared storage, so the only protection left is to
    refuse to start a second one. Returns a reason string when another live
    instance already holds the directory.
    """
    path = os.path.join(STORAGE.root, "server.lock")
    try:
        raw = (read_private(path) or "").strip()
        if raw:
            try:
                other = int(raw)
            except ValueError:
                other = 0
            if other and other != os.getpid() and _pid_is_this_app(other):
                return f"another instance is already using this data directory (pid {other})"
        write_private(path, str(os.getpid()))
        return None
    except OSError:
        return None


def release_instance_lock() -> None:
    try:
        path = os.path.join(STORAGE.root, "server.lock")
        raw = (read_private(path) or "").strip()
        if raw == str(os.getpid()):
            os.unlink(path)
    except OSError:
        pass


def load_api_file() -> Optional[str]:
    """Read the pair from api.txt so a deployment can ship pre-configured."""
    candidates = [
        os.path.join(CFG.data_dir, "api.txt"),
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "api.txt"),
    ]
    for path in candidates:
        raw = read_private(path)
        if not raw:
            continue
        parts = [x for x in re.split(r"[\s:,;]+", raw.strip()) if x]
        if len(parts) < 2 or not parts[0].isdigit() or not re.fullmatch(r"[0-9a-fA-F]{32}", parts[1]):
            log.warning("ignoring %s: expected '<api_id> <api_hash>'", path)
            continue
        os.environ.setdefault("TG_API_ID", parts[0])
        os.environ.setdefault("TG_API_HASH", parts[1].lower())
        CFG.refresh()
        return path
    return None


def print_banner(host: str, port: int) -> None:
    tg_state = (
        f"configured ({CFG.telegram_source})" if CFG.telegram_configured
        else "not configured - owner must finish /setup once"
    )
    url_host = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    lines = [
        "",
        "  " + "=" * 62,
        f"   {CFG.app_name} {CFG.version}  ·  build {CFG.build_stamp}",
        "  " + "-" * 62,
        f"   Local URL        http://{url_host}:{port}/",
        f"   Telegram         {tg_state}",
        f"   Storage dir      {STORAGE.root}",
        f"   Encryption       {'available' if CRYPTO_AVAILABLE else 'unavailable (pip install cryptography)'}",
        f"   Debug mode       {'ON' if CFG.debug else 'off'}",
        f"   Accounts         {AUTH.count()}",
        "  " + "=" * 62,
        "   Data, session files and the JSON index are never served by Flask.",
        "   Telegram sessions are per account and stay on this server.",
        "",
    ]
    print("\n".join(lines), flush=True)

def main() -> int:
    parser = argparse.ArgumentParser(prog="app.py", add_help=True,
                                     description="TeleDrive - Telegram-backed personal cloud drive")
    parser.add_argument("--api-id", type=int, help="Telegram API ID for this server")
    parser.add_argument("--api-hash", help="Telegram API Hash for this server")
    parser.add_argument("--host", help="bind address (default 127.0.0.1)")
    parser.add_argument("--port", type=int, help="port (default 5000)")
    args, _unknown = parser.parse_known_args()
    if args.api_id and args.api_hash:
        os.environ["TG_API_ID"] = str(args.api_id)
        os.environ["TG_API_HASH"] = args.api_hash.strip().lower()
        CFG.refresh()
    load_api_file()
    host = args.host or CFG.host
    port = args.port or CFG.port

    if not _env_bool("TELEDRIVE_ALLOW_MULTI", False):
        blocked = acquire_instance_lock()
        if blocked:
            sys.stderr.write(
                f"\n[teledrive] {blocked}.\n"
                "            Stop the other copy first (or set TELEDRIVE_ALLOW_MULTI=1\n"
                "            if you really mean to share one data directory).\n\n"
            )
            return 2

    if not CFG.telegram_configured:
        sys.stderr.write(
            "\n[teledrive] No Telegram API credentials yet.\n"
            "            Create the first account in the browser; it becomes the owner and\n"
            "            is taken to /setup, which walks you through my.telegram.org.\n"
            "            Every later account only needs its phone number.\n\n"
        )
    if not CRYPTO_AVAILABLE:
        sys.stderr.write(
            "[teledrive] cryptography is not installed: encryption features are disabled.\n"
            "            pip install cryptography\n"
        )
    for username, user in (STORAGE.read(DOC_USERS, {"users": {}}).get("users") or {}).items():
        try:
            UPLOADS.ensure_loaded(user["id"])
        except Exception:
            log.warning("could not restore the upload queue for %s", username)

    try:
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    except (ValueError, OSError):
        pass

    print_banner(host, port)
    try:
        APP.run(host=host, port=port, debug=CFG.debug,
                threaded=True, use_reloader=False)
    except KeyboardInterrupt:
        pass
    finally:
        TG.shutdown()
        release_instance_lock()
    return 0

if __name__ == "__main__":
    sys.exit(main())
