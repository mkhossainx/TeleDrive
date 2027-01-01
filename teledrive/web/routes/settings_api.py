import binascii
import secrets

from flask import Blueprint

from ...errors import AppError
from ...services.crypto import CRYPTO_AVAILABLE, CryptoBox
from ...storage.user_store import UserStore
from ...utils import clamp_int, now_ts
from ..helpers import body_json, container, instance_payload, ok, require_uid

settings_api_bp = Blueprint("settings_api", __name__)


@settings_api_bp.get("/api/settings")
def api_settings_get():
    uid = require_uid()
    ctx = container()
    settings = UserStore(ctx.storage, uid).settings()
    return ok({
        "settings": {
            "encrypt_uploads": bool(settings.get("encrypt_uploads")),
            "chunk_kb": int(settings.get("chunk_kb") or ctx.cfg.upload_part_kb),
            "concurrency": int(settings.get("concurrency") or ctx.cfg.upload_concurrency),
            "sort": settings.get("sort") or "name",
            "view_mode": settings.get("view") or "grid",
            "storage_channel_id": settings.get("storage_channel_id"),
            "storage_channel_title": settings.get("storage_channel_title"),
        },
        "crypto": {
            "available": CRYPTO_AVAILABLE,
            "unlocked": ctx.vault.get(uid) is not None,
            "configured": bool(settings.get("enc_salt")),
            "chunk_size": ctx.crypto.chunk_size,
        },
        "server": {
            "version": ctx.cfg.version,
            "build": ctx.cfg.build_stamp,
            "max_upload_bytes": ctx.cfg.max_upload_bytes,
            "part_kb": ctx.cfg.upload_part_kb,
        },
        "telegram_configured": ctx.cfg.telegram_configured,
        "instance": instance_payload(),
    })


@settings_api_bp.post("/api/settings")
def api_settings_post():
    uid = require_uid()
    ctx = container()
    data = body_json()
    patch = {}
    response_patch = {}
    if "encrypt_uploads" in data:
        enabled = bool(data.get("encrypt_uploads"))
        if enabled and not CRYPTO_AVAILABLE:
            raise AppError("The cryptography package is not installed on the server.", 400)
        if enabled and ctx.vault.get(uid) is None:
            raise AppError("Unlock the encryption vault first, then enable encryption.", 409)
        patch["encrypt_uploads"] = enabled
        response_patch["encrypt_uploads"] = enabled
    if "chunk_kb" in data:
        value = clamp_int(data.get("chunk_kb"), 32, 512, ctx.cfg.upload_part_kb)
        patch["chunk_kb"] = value
        response_patch["chunk_kb"] = value
    if "concurrency" in data:
        value = clamp_int(data.get("concurrency"), 1, 8, ctx.cfg.upload_concurrency)
        patch["concurrency"] = value
        response_patch["concurrency"] = value
    if "sort" in data:
        raw_sort = data.get("sort")
        value = str(raw_sort) if raw_sort in ("name", "size", "date", "type") else "name"
        patch["sort"] = value
        response_patch["sort"] = value
    if "view_mode" in data:
        raw_view = data.get("view_mode")
        value = str(raw_view) if raw_view in ("grid", "list") else "grid"
        patch["view"] = value
        response_patch["view_mode"] = value
    if not patch:
        raise AppError("Nothing to update.")
    UserStore(ctx.storage, uid).patch_settings(patch)
    return ok({"settings": response_patch})


@settings_api_bp.get("/api/crypto/status")
def api_crypto_status():
    uid = require_uid()
    ctx = container()
    settings = UserStore(ctx.storage, uid).settings()
    return ok({
        "crypto": {
            "available": CRYPTO_AVAILABLE,
            "unlocked": ctx.vault.get(uid) is not None,
            "configured": bool(settings.get("enc_salt")),
            "encrypt_uploads": bool(settings.get("encrypt_uploads")),
            "chunk_size": ctx.crypto.chunk_size,
        }
    })


@settings_api_bp.post("/api/crypto/unlock")
def api_crypto_unlock():
    uid = require_uid()
    ctx = container()
    if not CRYPTO_AVAILABLE:
        raise AppError("The cryptography package is not installed on the server.", 400)
    passphrase = body_json().get("passphrase") or ""
    if len(passphrase) < 8:
        raise AppError("Use a passphrase of at least 8 characters.")
    store = UserStore(ctx.storage, uid)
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
        ctx.vault.put(uid, key)
        store.log_event("crypto", "Encryption vault created")
        return ok({"unlocked": True, "created": True})
    try:
        salt = binascii.unhexlify(salt_hex)
    except binascii.Error:
        raise AppError("The stored encryption salt is corrupt.", 500, "crypto")
    key = CryptoBox.derive_key(passphrase, salt)
    if not ctx.security.same(CryptoBox.verifier(key), settings.get("enc_verifier", "")):
        raise AppError("Wrong passphrase.", 403, "crypto")
    ctx.vault.put(uid, key)
    return ok({"unlocked": True, "created": False})


@settings_api_bp.post("/api/crypto/lock")
def api_crypto_lock():
    uid = require_uid()
    container().vault.drop(uid)
    return ok({"unlocked": False})
