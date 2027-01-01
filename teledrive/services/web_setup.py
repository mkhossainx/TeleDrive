from http.cookiejar import CookieJar
import json
import re
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPCookieProcessor, Request, build_opener

from ..errors import AppError


class TelegramWebSetupService:
    BASE = "https://my.telegram.org"
    UA = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    )
    TTL = 600
    COOLDOWN = 5 * 60
    RE_API_ID = re.compile(r"App\s+api_id.{0,400}?(\d{4,12})(?![0-9])", re.I | re.S)
    RE_API_HASH = re.compile(r"App\s+api_hash.{0,400}?([0-9a-fA-F]{32})(?![0-9a-fA-F])", re.I | re.S)
    RE_HIDDEN_HASH = re.compile(r'name="hash"[^>]*value="([^"]+)"', re.I)
    RE_CREATE_FORM = re.compile(r'name="app_title"', re.I)

    def __init__(self, cfg, telegram):
        self.cfg = cfg
        self.telegram = telegram
        self._sessions = {}
        self._cooldowns = {}
        self._lock = threading.Lock()

    def _check_cooldown(self, phone):
        with self._lock:
            until = self._cooldowns.get(phone, 0.0)
        if until > time.monotonic():
            minutes = max(1, int((until - time.monotonic()) / 60) + 1)
            raise AppError(
                f"Please wait about {minutes} minute(s) before trying again, or enter credentials manually.",
                429,
                "web",
            )

    def _mark_blocked(self, phone):
        with self._lock:
            self._cooldowns[phone] = time.monotonic() + self.COOLDOWN

    def _session(self, uid):
        with self._lock:
            entry = self._sessions.get(uid)
            if not entry:
                raise AppError("Start again with your phone number.", 409, "web")
            if time.monotonic() > entry["expires"]:
                self._sessions.pop(uid, None)
                raise AppError("This setup attempt expired. Start again with your phone number.", 409, "web")
            return entry

    def drop(self, uid):
        with self._lock:
            self._sessions.pop(uid, None)

    def _open(self, opener, path, data=None, referer=None, ajax=False):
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
        req = Request(self.BASE + path, data=payload, headers=headers)
        try:
            with opener.open(req, timeout=30) as response:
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
                    "Telegram is blocking new login attempts from this address. "
                    "Try a different network or enter credentials manually.",
                    429,
                    "web",
                )
            if "flood" in low:
                raise AppError("Telegram is rate-limiting this address. Try again later.", 429, "web")
            if exc.code in (401, 403):
                raise AppError(
                    "my.telegram.org refused the login. Check the phone number and code, or enter manually.",
                    403,
                    "web",
                )
            detail = f": {text}" if text else f" (HTTP {exc.code})"
            raise AppError("my.telegram.org refused the request" + detail, 502, "web")
        except URLError as exc:
            raise AppError(
                f"Cannot reach my.telegram.org from this server ({exc.reason}). Enter credentials manually.",
                502,
                "web",
            )
        except OSError as exc:
            raise AppError(f"Network error talking to my.telegram.org: {exc}", 502, "web")

    @staticmethod
    def error_text(body):
        cleaned = (body or "").strip()
        if not cleaned:
            return ""
        try:
            payload = json.loads(cleaned)
        except ValueError:
            return re.sub(r"<[^>]+>", " ", cleaned)[:200].strip()
        if isinstance(payload, dict):
            for key in ("text", "error", "message", "description"):
                value = payload.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()[:200]
        return ""

    def start(self, uid, phone):
        normalized = (phone or "").strip().replace(" ", "")
        if not re.fullmatch(r"\+[1-9]\d{6,15}", normalized):
            raise AppError("Use the international format, such as +14155552671.")
        self._check_cooldown(normalized)
        opener = build_opener(HTTPCookieProcessor(CookieJar()))
        try:
            body = self._open(opener, "/auth/send_password", {"phone": normalized}, ajax=True)
        except AppError as exc:
            if exc.status == 429:
                self._mark_blocked(normalized)
            raise
        if "too many tries" in body.lower():
            self._mark_blocked(normalized)
            raise AppError("Telegram rejected the request: too many tries. Wait and try again.", 429, "web")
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
                self._mark_blocked(normalized)
                raise AppError(
                    "Telegram is blocking new login attempts from this address. Enter credentials manually.",
                    429,
                    "web",
                )
            suffix = f": {text}" if text else ". Check the country code and try again."
            raise AppError("my.telegram.org did not accept that number" + suffix, 502, "web")
        with self._lock:
            self._sessions[uid] = {
                "opener": opener,
                "phone": normalized,
                "random_hash": random_hash,
                "step": "code",
                "expires": time.monotonic() + self.TTL,
            }
        masked = normalized[:3] + "*" * max(0, len(normalized) - 5) + normalized[-2:]
        return {"step": "code", "phone": masked}

    def verify(self, uid, code):
        entry = self._session(uid)
        cleaned = re.sub(r"\s+", "", code or "")
        if not cleaned:
            raise AppError("Enter the code Telegram sent you.")
        try:
            body = self._open(
                entry["opener"],
                "/auth/login",
                {"phone": entry["phone"], "random_hash": entry["random_hash"], "password": cleaned},
                ajax=True,
            )
        except AppError as exc:
            if exc.status == 429:
                self._mark_blocked(entry["phone"])
            raise
        if "too many tries" in body.lower():
            self._mark_blocked(entry["phone"])
            self.drop(uid)
            raise AppError("Telegram is blocking new attempts from this address. Try again later.", 429, "web")
        page = self._open(entry["opener"], "/apps", referer=self.BASE + "/apps")
        pair = self.parse_credentials(page)
        created = False
        if pair is None:
            form = self.parse_create_form(page)
            if form is None:
                self.drop(uid)
                raise AppError(
                    "The code was not accepted or the portal page changed. Try again or enter manually.",
                    403,
                    "web",
                )
            self._open(entry["opener"], "/apps", form, referer=self.BASE + "/apps")
            page = self._open(entry["opener"], "/apps", referer=self.BASE + "/apps")
            pair = self.parse_credentials(page)
            created = True
            if pair is None:
                self.drop(uid)
                raise AppError(
                    "Telegram did not return the new application credentials. Enter them manually.",
                    502,
                    "web",
                )
        self.drop(uid)
        api_id, api_hash = pair
        self.cfg.save_credentials(api_id, api_hash)
        self.telegram.drop_clients()
        return {"configured": True, "api_id": int(api_id), "created": created}

    @classmethod
    def parse_credentials(cls, html):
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
    def parse_create_form(cls, html):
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
