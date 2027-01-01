from importlib.metadata import PackageNotFoundError, version as pkg_version
import os
import shutil
import sys
import time
import uuid

from ..storage.user_store import UserStore
from ..utils import human_bytes, now_ts
from .telegram_client import friendly_tg_error


def package_version(name):
    try:
        return pkg_version(name)
    except (PackageNotFoundError, ValueError):
        return "?"


def probe_write(path, payload):
    try:
        with open(path, "wb") as handle:
            handle.write(payload)
        size = os.path.getsize(path)
        with open(path, "rb") as handle:
            back = handle.read()
        os.unlink(path)
        if size != len(payload) or back != payload:
            return False, f"short write: {size} of {len(payload)} bytes"
        return True, f"wrote and read back {size} bytes"
    except OSError as exc:
        return False, f"{type(exc).__name__}: {exc.strerror or exc} ({os.path.basename(path)})"


class DiagnosticsService:
    def __init__(self, cfg, storage, telegram, downloads, errors, uptime_start):
        self.cfg = cfg
        self.storage = storage
        self.telegram = telegram
        self.downloads = downloads
        self.errors = errors
        self.uptime_start = uptime_start

    def run_selftest(self, uid):
        checks = []
        blob = os.urandom(1_500_000)
        ok_flag, detail = probe_write(
            os.path.join(self.storage.temp_dir, f"selftest-{uuid.uuid4().hex}.bin"),
            blob,
        )
        checks.append({"name": "temp dir: 1.5 MB write, read back, delete", "ok": ok_flag, "detail": detail})

        ok_flag, detail = probe_write(
            os.path.join(self.storage.user_dir(uid), f"selftest-{uuid.uuid4().hex}.bin"),
            blob[:200_000],
        )
        checks.append({"name": "user dir: 200 KB write, read back, delete", "ok": ok_flag, "detail": detail})

        store = UserStore(self.storage, uid)
        try:
            store.update("settings", lambda doc: doc.__setitem__("selftest_at", now_ts()))
            checks.append({"name": "JSON write (settings.json)", "ok": True, "detail": "ok"})
        except Exception as exc:
            checks.append({
                "name": "JSON write (settings.json)",
                "ok": False,
                "detail": f"{type(exc).__name__}: {exc}",
            })

        has_session = self.telegram.has_session(uid)
        checks.append({
            "name": "Telegram session file",
            "ok": has_session,
            "detail": "present" if has_session else "missing - log in again",
        })

        status = self.telegram.status(uid)
        checks.append({
            "name": "Telegram client",
            "ok": bool(status.get("authorized")),
            "detail": status.get("error") or ("authorized" if status.get("authorized") else "not authorized"),
        })

        try:
            usage = shutil.disk_usage(self.storage.root)
            checks.append({
                "name": "free disk space",
                "ok": usage.free > 200 * 1024 * 1024,
                "detail": f"{human_bytes(usage.free)} free",
            })
        except OSError as exc:
            checks.append({"name": "free disk space", "ok": False, "detail": str(exc)})

        sample = next(iter(store.files().values()), None)
        if sample:
            name = sample.get("name", "file")
            try:
                total = int(sample.get("size") or 1)
                stream = self.downloads.iter_range(uid, sample, 0, min(4095, max(0, total - 1)))
                head = b""
                for piece in stream:
                    head = piece
                    break
                closer = getattr(stream, "close", None)
                if closer:
                    closer()
                checks.append({
                    "name": f"download probe ({name})",
                    "ok": len(head) > 0,
                    "detail": f"read {len(head)} bytes from Telegram",
                })
            except Exception as exc:
                checks.append({
                    "name": f"download probe ({name})",
                    "ok": False,
                    "detail": friendly_tg_error(exc),
                })

        return checks

    def snapshot(self, uid, max_content_length):
        def writable(path):
            probe = os.path.join(path, f".probe-{uuid.uuid4().hex[:8]}")
            try:
                with open(probe, "w", encoding="utf-8") as handle:
                    handle.write("x")
                os.unlink(probe)
                return True
            except OSError:
                return False

        return {
            "app": {
                "version": self.cfg.version,
                "build": self.cfg.build_stamp,
                "debug": self.cfg.debug,
                "uptime_seconds": int(time.time() - self.uptime_start),
            },
            "runtime": {
                "python": sys.version.split()[0],
                "platform": sys.platform,
                "flask": package_version("flask"),
                "werkzeug": package_version("werkzeug"),
                "telethon": package_version("telethon"),
                "cryptography": package_version("cryptography"),
            },
            "storage": {
                "data_dir": os.path.basename(self.storage.root) or ".",
                "temp_dir": os.path.relpath(self.storage.temp_dir, self.storage.root),
                "data_writable": writable(self.storage.root),
                "temp_writable": writable(self.storage.temp_dir),
                "max_upload_bytes": self.cfg.max_upload_bytes,
                "max_content_length": max_content_length,
                "flock": bool(self.storage._flock_ok),
            },
            "telegram": {
                "configured": self.cfg.telegram_configured,
                "source": self.cfg.telegram_source,
                "session_present": self.telegram.has_session(uid),
            },
            "errors": self.errors.snapshot(20),
        }
