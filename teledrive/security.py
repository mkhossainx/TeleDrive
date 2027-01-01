import binascii
from collections import deque
import hashlib
import hmac
import logging
import os
import re
import secrets
import threading
import time

from .utils import read_private, write_private

log = logging.getLogger("teledrive")


class SecurityManager:
    PBKDF2_ROUNDS = 240_000
    _BAD_NAME = re.compile(r"[\x00-\x1f\x7f/\\]")

    def __init__(self):
        self._hits = {}
        self._hits_lock = threading.Lock()

    def hash_password(self, password):
        salt = secrets.token_bytes(16)
        digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, self.PBKDF2_ROUNDS)
        return f"pbkdf2_sha256${self.PBKDF2_ROUNDS}${salt.hex()}${digest.hex()}"

    def verify_password(self, stored, password):
        try:
            algo, rounds, salt_hex, digest_hex = stored.split("$", 3)
            if algo != "pbkdf2_sha256":
                return False
            rounds_int = int(rounds)
            salt = binascii.unhexlify(salt_hex)
            expected = binascii.unhexlify(digest_hex)
        except (ValueError, binascii.Error, AttributeError):
            return False
        candidate = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, rounds_int)
        return hmac.compare_digest(candidate, expected)

    def allow(self, key, limit, window):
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
                stale = [k for k, v in self._hits.items() if not v][:1024]
                for k in stale:
                    self._hits.pop(k, None)
            return True

    def safe_name(self, name, fallback="untitled"):
        cleaned = self._BAD_NAME.sub("_", (name or "").strip())
        cleaned = cleaned.replace("\u202e", "")
        cleaned = re.sub(r"\.{2,}", ".", cleaned)
        cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
        if not cleaned:
            cleaned = fallback
        if len(cleaned) > 200:
            stem, dot, ext = cleaned.rpartition(".")
            if dot and len(ext) <= 12:
                cleaned = stem[: 200 - len(ext) - 1] + "." + ext
            else:
                cleaned = cleaned[:200]
        return cleaned

    @staticmethod
    def within(base, candidate):
        base_abs = os.path.abspath(base)
        cand_abs = os.path.abspath(candidate)
        return cand_abs == base_abs or cand_abs.startswith(base_abs + os.sep)

    @staticmethod
    def new_token():
        return secrets.token_urlsafe(32)

    @staticmethod
    def same(a, b):
        return hmac.compare_digest(a or "", b or "")

    @staticmethod
    def load_secret_key(storage_root, env_secret=""):
        if env_secret:
            return env_secret
        path = os.path.join(storage_root, "secret.key")
        existing = read_private(path)
        if existing and len(existing.strip()) >= 32:
            return existing.strip()
        key = secrets.token_hex(32)
        write_private(path, key)
        log.warning("generated a new secret key at %s", path)
        return key
