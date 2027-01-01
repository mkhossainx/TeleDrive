import logging

from flask import current_app, jsonify, render_template, request, session

from ..errors import AppError

log = logging.getLogger("teledrive")


def container():
    return current_app.extensions["teledrive"]


def wants_json():
    if request.path.startswith("/api/"):
        return True
    accept = request.headers.get("Accept", "")
    return "application/json" in accept and "text/html" not in accept


def ok(payload=None, status=200):
    body = {"ok": True}
    if payload:
        body.update(payload)
    return jsonify(body), status


def fail(message, status=400, code="error"):
    return jsonify({"ok": False, "error": message, "code": code}), status


def current_uid():
    uid = session.get("uid")
    if not uid:
        return None
    ctx = container()
    user, healthy = ctx.auth.get_checked(uid)
    if user:
        return uid
    if not healthy:
        log.warning("users.json could not be read; keeping session for %s", uid)
        return uid
    session.clear()
    return None


def require_uid():
    uid = current_uid()
    if not uid:
        raise AppError("Your session expired. Sign in again.", 401, "auth")
    return uid


def is_owner(uid):
    user = container().auth.get(uid) or {}
    return user.get("role") == "owner"


def require_owner():
    uid = require_uid()
    if not is_owner(uid):
        raise AppError(
            "Only the account that set up this server can change Telegram API credentials.",
            403,
            "owner",
        )
    return uid


def body_json():
    if request.is_json:
        data = request.get_json(silent=True)
        return data if isinstance(data, dict) else {}
    return request.form.to_dict()


def client_ip():
    forwarded = request.headers.get("X-Forwarded-For", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.remote_addr or "unknown"


def render_page(template_name, **context):
    cfg = container().cfg
    context.setdefault("app_name", cfg.app_name)
    context.setdefault("version", cfg.version)
    context.setdefault("build", cfg.build_stamp)
    return render_template(template_name, **context)


def instance_payload():
    ctx = container()
    cfg = ctx.cfg
    uid = require_uid()
    return {
        "configured": cfg.telegram_configured,
        "source": cfg.telegram_source,
        "env_locked": cfg.telegram_env_locked,
        "api_id": cfg.tg_api_id(),
        "api_hash_set": bool(cfg.tg_api_hash),
        "api_hash_masked": cfg.masked_hash(),
        "error": cfg.telegram_error(),
        "can_edit": is_owner(uid),
    }
