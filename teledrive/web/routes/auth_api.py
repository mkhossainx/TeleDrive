import time

from flask import Blueprint

from ...services.crypto import CRYPTO_AVAILABLE
from ...storage.user_store import UserStore
from ..helpers import body_json, container, ok, require_uid

auth_api_bp = Blueprint("auth_api", __name__)


@auth_api_bp.post("/api/password")
def api_password():
    uid = require_uid()
    data = body_json()
    ctx = container()
    ctx.auth.change_password(uid, data.get("current") or "", data.get("new") or "")
    UserStore(ctx.storage, uid).log_event("auth", "Password changed")
    return ok({"changed": True})


@auth_api_bp.get("/api/health")
def api_health():
    ctx = container()
    return ok({
        "app": ctx.cfg.app_name,
        "version": ctx.cfg.version,
        "build": ctx.cfg.build_stamp,
        "uptime": int(time.time() - ctx.uptime_start),
        "telegram_configured": ctx.cfg.telegram_configured,
        "crypto_available": CRYPTO_AVAILABLE,
        "debug": ctx.cfg.debug,
        "accounts": ctx.auth.count(),
    })
