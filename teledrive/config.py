import json
import os
import re

from .errors import AppError
from .utils import ensure_dir, now_ts, read_private, write_private

APP_NAME = "TeleDrive"
APP_VERSION = "2.0.0"
BUILD_STAMP = "2027-01-01"


class AppConfig:
    def __init__(self, data_dir=None, env=None):
        self._env = env if env is not None else os.environ
        self.app_name = APP_NAME
        self.version = APP_VERSION
        self.build_stamp = BUILD_STAMP

        resolved_dir = data_dir if data_dir is not None else self._env.get("TELEDRIVE_DATA", "data")
        self.data_dir = os.path.abspath(resolved_dir)
        self.host = self._env.get("TELEDRIVE_HOST", "127.0.0.1")
        self.port = self._read_int("TELEDRIVE_PORT", 5000)
        self.debug = self._read_bool("TELEDRIVE_DEBUG", False)
        self.cookie_secure = self._read_bool("TELEDRIVE_COOKIE_SECURE", False)
        self.secret_key_env = self._env.get("TELEDRIVE_SECRET", "").strip()

        self.max_upload_bytes = self._read_int("TELEDRIVE_MAX_UPLOAD", 4 * 1024 * 1024 * 1024)
        self.upload_part_kb = self._read_int("TELEDRIVE_PART_KB", 512)
        self.upload_concurrency = max(1, self._read_int("TELEDRIVE_UPLOAD_CONCURRENCY", 2))
        self.download_request_size = 512 * 1024
        self.crypto_chunk_size = 4 * 1024 * 1024
        self.flood_max_wait = self._read_int("TELEDRIVE_FLOOD_MAX_WAIT", 120)

        self.session_lifetime = self._read_int("TELEDRIVE_SESSION_HOURS", 24 * 7) * 3600
        self.login_rate_limit = 10
        self.login_rate_window = 300
        self.api_rate_limit = 600
        self.api_rate_window = 60

        self.tg_api_id_raw = ""
        self.tg_api_hash = ""
        self.telegram_source = "none"
        self.telegram_env_locked = False
        self.telegram_configured = False
        self._instance = {}

        self.load_instance()

    def _read_int(self, name, default):
        raw = self._env.get(name, "").strip()
        if not raw:
            return default
        try:
            return int(raw)
        except ValueError:
            return default

    def _read_bool(self, name, default=False):
        raw = self._env.get(name, "").strip().lower()
        if not raw:
            return default
        return raw in ("1", "true", "yes", "on")

    def instance_path(self):
        return os.path.join(self.data_dir, "instance.json")

    def load_instance(self):
        try:
            with open(self.instance_path(), "r", encoding="utf-8") as handle:
                data = json.load(handle)
            self._instance = data if isinstance(data, dict) else {}
        except (FileNotFoundError, json.JSONDecodeError, OSError, UnicodeDecodeError):
            self._instance = {}
        self.refresh()

    def refresh(self):
        env_id = self._env.get("TG_API_ID", "").strip()
        env_hash = self._env.get("TG_API_HASH", "").strip()
        stored_id = str(self._instance.get("api_id") or "").strip()
        stored_hash = str(self._instance.get("api_hash") or "").strip()
        self.tg_api_id_raw = env_id or stored_id
        self.tg_api_hash = env_hash or stored_hash
        self.telegram_env_locked = bool(env_id or env_hash)
        self.telegram_configured = bool(self.tg_api_id_raw and self.tg_api_hash)
        if self.telegram_env_locked:
            self.telegram_source = "env"
        elif stored_id or stored_hash:
            self.telegram_source = "web"
        else:
            self.telegram_source = "none"

    def set_env_credentials(self, api_id, api_hash):
        self._env["TG_API_ID"] = str(api_id)
        self._env["TG_API_HASH"] = str(api_hash).strip().lower()
        self.refresh()

    def load_api_file(self, extra_dirs=None):
        candidates = [os.path.join(self.data_dir, "api.txt")]
        for directory in (extra_dirs or []):
            candidates.append(os.path.join(directory, "api.txt"))
        for path in candidates:
            raw = read_private(path)
            if not raw:
                continue
            parts = [item for item in re.split(r"[\s:,;]+", raw.strip()) if item]
            if len(parts) < 2 or not parts[0].isdigit() or not re.fullmatch(r"[0-9a-fA-F]{32}", parts[1]):
                continue
            self._env.setdefault("TG_API_ID", parts[0])
            self._env.setdefault("TG_API_HASH", parts[1].lower())
            self.refresh()
            return path
        return None

    def save_credentials(self, api_id, api_hash):
        if self.telegram_env_locked:
            raise AppError(
                "This server takes API credentials from environment variables. "
                "Unset TG_API_ID and TG_API_HASH to edit them here.",
                409,
                "config",
            )
        raw_id = re.sub(r"\D", "", str(api_id or ""))
        if not raw_id:
            raise AppError("API ID is required and must be numeric.")
        if not raw_id.isdigit() or not (1 <= int(raw_id) <= 2_147_483_647):
            raise AppError("API ID must be a positive integer.")
        cleaned_hash = (api_hash or "").strip()
        if not cleaned_hash:
            raise AppError("API Hash is required.")
        if not re.fullmatch(r"[0-9a-fA-F]{32}", cleaned_hash):
            raise AppError("API Hash must be exactly 32 hexadecimal characters.")
        self._instance["api_id"] = int(raw_id)
        self._instance["api_hash"] = cleaned_hash.lower()
        self._instance["updated"] = now_ts()
        ensure_dir(self.data_dir, 0o700)
        write_private(self.instance_path(), json.dumps(self._instance, indent=1, sort_keys=True))
        self.refresh()

    def clear_credentials(self):
        if self.telegram_env_locked:
            raise AppError("Credentials come from environment variables and cannot be cleared here.", 409, "config")
        self._instance.pop("api_id", None)
        self._instance.pop("api_hash", None)
        self._instance["updated"] = now_ts()
        ensure_dir(self.data_dir, 0o700)
        write_private(self.instance_path(), json.dumps(self._instance, indent=1, sort_keys=True))
        self.refresh()

    def tg_api_id(self):
        try:
            return int(self.tg_api_id_raw)
        except (TypeError, ValueError):
            return None

    def masked_hash(self):
        value = self.tg_api_hash or ""
        if not value:
            return ""
        if len(value) <= 8:
            return "set"
        return f"{value[:4]}...{value[-4:]}"

    def telegram_error(self):
        if not self.tg_api_id_raw and not self.tg_api_hash:
            return "Telegram API credentials are missing. Configure API ID and API Hash in Settings or via TG_API_ID and TG_API_HASH."
        if not self.tg_api_id_raw:
            return "The Telegram API ID is missing."
        if not self.tg_api_hash:
            return "The Telegram API Hash is missing."
        if self.tg_api_id() is None:
            return "The Telegram API ID is not an integer."
        return None
