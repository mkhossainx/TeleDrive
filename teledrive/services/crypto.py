import hashlib
import os
import secrets
import struct
import threading
import time

from ..errors import AppError

try:
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    CRYPTO_AVAILABLE = True
except ModuleNotFoundError:
    AESGCM = None
    InvalidTag = Exception
    CRYPTO_AVAILABLE = False


class CryptoBox:
    MAGIC = b"TDRV1"
    VERSION = 1
    HEADER = struct.Struct(">5sBBIQ")
    HEADER_SIZE = HEADER.size
    NONCE_SIZE = 12
    TAG_SIZE = 16
    KDF_ROUNDS = 200_000

    def __init__(self, chunk_size):
        self.chunk_size = max(64 * 1024, int(chunk_size))

    @classmethod
    def derive_key(cls, passphrase, salt):
        return hashlib.pbkdf2_hmac(
            "sha256",
            passphrase.encode("utf-8"),
            salt,
            cls.KDF_ROUNDS,
            dklen=32,
        )

    @classmethod
    def verifier(cls, key):
        return hashlib.sha256(b"teledrive-verifier:" + key).hexdigest()

    def record_size(self, index, plain_size):
        plain_len = min(self.chunk_size, plain_size - index * self.chunk_size)
        return self.NONCE_SIZE + plain_len + self.TAG_SIZE

    def record_offset(self, index):
        return self.HEADER_SIZE + index * (self.NONCE_SIZE + self.chunk_size + self.TAG_SIZE)

    def for_chunk(self, chunk_size):
        if int(chunk_size) == self.chunk_size:
            return self
        return CryptoBox(int(chunk_size))

    def records(self, plain_size):
        return (plain_size + self.chunk_size - 1) // self.chunk_size

    def blob_size(self, plain_size):
        count = self.records(plain_size)
        if count == 0:
            return self.HEADER_SIZE
        return self.record_offset(count - 1) + self.record_size(count - 1, plain_size)

    def pack_header(self, plain_size):
        return self.HEADER.pack(self.MAGIC, self.VERSION, 0, self.chunk_size, plain_size)

    def parse_header(self, raw):
        if len(raw) < self.HEADER_SIZE:
            raise AppError("Encrypted header is truncated.", 502, "crypto")
        magic, version, _, chunk, plain_size = self.HEADER.unpack(raw[: self.HEADER_SIZE])
        if magic != self.MAGIC:
            raise AppError("This file is not a TeleDrive encrypted blob.", 502, "crypto")
        if version != self.VERSION:
            raise AppError(f"Unsupported encrypted blob version {version}.", 502, "crypto")
        if chunk < 64 * 1024 or chunk > 64 * 1024 * 1024:
            raise AppError("Encrypted blob has an invalid chunk size.", 502, "crypto")
        return int(chunk), int(plain_size)

    def encrypt_file(self, src_path, dst_path, key, progress=None):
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
                ciphertext = aes.encrypt(nonce, data, index.to_bytes(8, "big"))
                fout.write(nonce)
                fout.write(ciphertext)
                written += len(data)
                if progress:
                    progress(written, plain_size)
        blob_size = os.path.getsize(dst_path)
        expected = self.blob_size(plain_size)
        if blob_size != expected:
            raise AppError(
                f"Encrypted blob size mismatch ({blob_size} != {expected}).",
                500,
                "crypto",
            )
        return {
            "chunk_size": self.chunk_size,
            "plain_size": plain_size,
            "records": total,
            "blob_size": blob_size,
            "algo": "AES-256-GCM",
            "kdf": f"PBKDF2-HMAC-SHA256/{self.KDF_ROUNDS}",
        }

    def decrypt_record(self, blob, key, index, plain_size):
        if not CRYPTO_AVAILABLE:
            raise AppError("The cryptography package is not installed.", 500, "crypto")
        expected = self.record_size(index, plain_size)
        if len(blob) != expected:
            raise AppError(
                f"Encrypted record {index} has {len(blob)} bytes, expected {expected}.",
                502,
                "crypto",
            )
        nonce = blob[: self.NONCE_SIZE]
        ciphertext = blob[self.NONCE_SIZE :]
        try:
            return AESGCM(key).decrypt(nonce, ciphertext, index.to_bytes(8, "big"))
        except InvalidTag:
            raise AppError(
                "Decryption failed: wrong passphrase or corrupted record.",
                403,
                "crypto",
            )


class KeyVault:
    def __init__(self, ttl=12 * 3600):
        self.ttl = ttl
        self._keys = {}
        self._lock = threading.Lock()

    def put(self, uid, key):
        with self._lock:
            self._keys[uid] = (key, time.monotonic() + self.ttl)

    def get(self, uid):
        with self._lock:
            entry = self._keys.get(uid)
            if not entry:
                return None
            key, expiry = entry
            if time.monotonic() > expiry:
                self._keys.pop(uid, None)
                return None
            return key

    def drop(self, uid):
        with self._lock:
            self._keys.pop(uid, None)
