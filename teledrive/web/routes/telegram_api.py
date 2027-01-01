from flask import Blueprint, request

from ...errors import AppError
from ...storage.user_store import UserStore
from ..helpers import body_json, client_ip, container, instance_payload, ok, require_owner, require_uid

telegram_api_bp = Blueprint("telegram_api", __name__)


@telegram_api_bp.get("/api/tg/status")
def api_tg_status():
    uid = require_uid()
    ctx = container()
    status = ctx.telegram.status(uid)
    return ok({"status": status, "has_session": ctx.telegram.has_session(uid)})


@telegram_api_bp.post("/api/tg/phone")
def api_tg_phone():
    uid = require_uid()
    phone = (body_json().get("phone") or "").strip()
    result = container().telegram.start_login(uid, phone)
    return ok({"step": result})


@telegram_api_bp.post("/api/tg/code")
def api_tg_code():
    uid = require_uid()
    code = (body_json().get("code") or "").strip()
    result = container().telegram.submit_code(uid, code)
    return ok({"step": result})


@telegram_api_bp.post("/api/tg/password")
def api_tg_password():
    uid = require_uid()
    password = body_json().get("password") or ""
    result = container().telegram.submit_password(uid, password)
    return ok({"step": result})


@telegram_api_bp.post("/api/tg/cancel")
def api_tg_cancel():
    uid = require_uid()
    return ok({"step": container().telegram.cancel_login(uid)})


@telegram_api_bp.post("/api/tg/disconnect")
def api_tg_disconnect():
    uid = require_uid()
    revoke = bool(body_json().get("revoke"))
    return ok(container().telegram.disconnect(uid, revoke))


@telegram_api_bp.post("/api/tg/reconnect")
def api_tg_reconnect():
    uid = require_uid()
    return ok(container().telegram.reconnect(uid))


@telegram_api_bp.get("/api/tg/verify")
def api_tg_verify():
    uid = require_uid()
    ctx = container()
    file_id = request.args.get("file_id", "")
    record = ctx.files.store(uid).files().get(file_id)
    if not record:
        raise AppError("File not found.", 404)
    result = ctx.telegram.verify_message(uid, int(record["channel_id"]), int(record["message_id"]))
    return ok({"telegram": result, "recorded_size": record.get("tg_size", record.get("size"))})


@telegram_api_bp.get("/api/instance")
def api_instance_get():
    require_uid()
    return ok({"instance": instance_payload()})


@telegram_api_bp.post("/api/setup/web/start")
def api_setup_web_start():
    uid = require_owner()
    ctx = container()
    if not ctx.security.allow(f"weblogin:{uid}", 6, 900):
        raise AppError("Too many attempts. Wait 15 minutes and try again.", 429, "rate")
    data = body_json()
    return ok({"web": ctx.web_setup.start(uid, data.get("phone") or "")})


@telegram_api_bp.post("/api/setup/web/verify")
def api_setup_web_verify():
    uid = require_owner()
    ctx = container()
    if not ctx.security.allow(f"webcode:{uid}", 6, 900):
        raise AppError("Too many attempts. Wait 15 minutes and try again.", 429, "rate")
    data = body_json()
    result = ctx.web_setup.verify(uid, data.get("code") or "")
    UserStore(ctx.storage, uid).log_event("server", "Telegram API pair fetched from my.telegram.org")
    result["instance"] = instance_payload()
    return ok(result)


@telegram_api_bp.post("/api/setup/web/cancel")
def api_setup_web_cancel():
    uid = require_owner()
    container().web_setup.drop(uid)
    return ok({"cancelled": True})


@telegram_api_bp.post("/api/instance/credentials")
def api_instance_set():
    uid = require_owner()
    ctx = container()
    if not ctx.security.allow(f"creds:{client_ip()}", 20, 300):
        raise AppError("Too many attempts. Wait a few minutes.", 429, "rate")
    data = body_json()
    api_id = data.get("api_id")
    api_hash = data.get("api_hash")
    if api_hash is None or (isinstance(api_hash, str) and not api_hash.strip()):
        api_hash = ctx.cfg.tg_api_hash
    ctx.cfg.save_credentials(api_id, api_hash or "")
    ctx.telegram.drop_clients()
    UserStore(ctx.storage, uid).log_event("server", "Telegram API credentials updated from the web UI")
    return ok({"instance": instance_payload()})


@telegram_api_bp.post("/api/instance/clear")
def api_instance_clear():
    uid = require_owner()
    ctx = container()
    ctx.cfg.clear_credentials()
    ctx.telegram.drop_clients()
    UserStore(ctx.storage, uid).log_event("server", "Telegram API credentials cleared")
    return ok({"instance": instance_payload()})
