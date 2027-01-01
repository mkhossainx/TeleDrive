import json

from flask import Blueprint, redirect, request, session

from ...errors import AppError
from ...storage.user_store import UserStore
from ...utils import ROOT_ID
from ..helpers import client_ip, container, current_uid, is_owner, render_page

pages_bp = Blueprint("pages", __name__)


def _render_shell(view, folder=ROOT_ID, query=""):
    uid = current_uid()
    if not uid:
        return redirect("/login")
    ctx = container()
    settings = UserStore(ctx.storage, uid).settings()
    username = (ctx.auth.get(uid) or {}).get("username", "")
    bootstrap = {
        "view": view,
        "folder": folder,
        "query": query,
        "csrf": session.get("csrf", ""),
        "user": {"id": uid, "username": username},
        "settings": {
            "encrypt_uploads": bool(settings.get("encrypt_uploads")),
            "chunk_kb": int(settings.get("chunk_kb") or ctx.cfg.upload_part_kb),
            "concurrency": int(settings.get("concurrency") or ctx.cfg.upload_concurrency),
            "sort": settings.get("sort") or "name",
            "view_mode": settings.get("view") or "grid",
        },
        "limits": {
            "max_upload_bytes": ctx.cfg.max_upload_bytes,
            "part_kb": ctx.cfg.upload_part_kb,
            "download_request_size": ctx.cfg.download_request_size,
        },
        "telegram_configured": ctx.cfg.telegram_configured,
        "telegram_source": ctx.cfg.telegram_source,
        "version": ctx.cfg.version,
        "build": ctx.cfg.build_stamp,
    }
    return render_page(
        "shell.html",
        bootstrap=json.dumps(bootstrap),
        csrf=session.get("csrf", ""),
        active=view,
        username=username,
    )


@pages_bp.get("/")
def landing():
    if current_uid():
        return redirect("/dashboard")
    return render_page("landing.html")


@pages_bp.get("/login")
def login_page():
    if current_uid():
        return redirect("/dashboard")
    ctx = container()
    return render_page(
        "auth.html",
        mode="login",
        error=None,
        csrf=session.get("csrf", ""),
        first_user=ctx.auth.count() == 0,
        username="",
    )


@pages_bp.get("/register")
def register_page():
    if current_uid():
        return redirect("/dashboard")
    ctx = container()
    return render_page(
        "auth.html",
        mode="register",
        error=None,
        csrf=session.get("csrf", ""),
        first_user=ctx.auth.count() == 0,
        username="",
    )


@pages_bp.post("/login")
def login_submit():
    ctx = container()
    if not ctx.security.allow(
        f"login:{client_ip()}",
        ctx.cfg.login_rate_limit,
        ctx.cfg.login_rate_window,
    ):
        return render_page(
            "auth.html",
            mode="login",
            error="Too many attempts. Wait a few minutes.",
            csrf=session.get("csrf", ""),
            first_user=ctx.auth.count() == 0,
            username=request.form.get("username", ""),
        ), 429
    username = (request.form.get("username") or "").strip()
    password = request.form.get("password") or ""
    user = ctx.auth.authenticate(username, password)
    if not user:
        return render_page(
            "auth.html",
            mode="login",
            error="Wrong username or password.",
            csrf=session.get("csrf", ""),
            first_user=ctx.auth.count() == 0,
            username=username,
        ), 401
    session.clear()
    session["uid"] = user["id"]
    session["csrf"] = ctx.security.new_token()
    session.permanent = True
    UserStore(ctx.storage, user["id"]).log_event("auth", "Signed in")
    return redirect("/dashboard")


@pages_bp.post("/register")
def register_submit():
    ctx = container()
    if not ctx.security.allow(
        f"login:{client_ip()}",
        ctx.cfg.login_rate_limit,
        ctx.cfg.login_rate_window,
    ):
        return render_page(
            "auth.html",
            mode="register",
            error="Too many attempts. Wait a few minutes.",
            csrf=session.get("csrf", ""),
            first_user=ctx.auth.count() == 0,
            username=request.form.get("username", ""),
        ), 429
    username = (request.form.get("username") or "").strip()
    password = request.form.get("password") or ""
    confirm = request.form.get("confirm") or ""
    if password != confirm:
        return render_page(
            "auth.html",
            mode="register",
            error="The two passwords do not match.",
            csrf=session.get("csrf", ""),
            first_user=ctx.auth.count() == 0,
            username=username,
        ), 400
    try:
        user = ctx.auth.register(username, password)
    except AppError as exc:
        return render_page(
            "auth.html",
            mode="register",
            error=exc.message,
            csrf=session.get("csrf", ""),
            first_user=ctx.auth.count() == 0,
            username=username,
        ), exc.status
    session.clear()
    session["uid"] = user["id"]
    session["csrf"] = ctx.security.new_token()
    session.permanent = True
    if user.get("role") == "owner" and not ctx.cfg.telegram_configured:
        return redirect("/setup")
    return redirect("/connect")


@pages_bp.post("/logout")
def logout():
    uid = current_uid()
    if uid:
        ctx = container()
        ctx.vault.drop(uid)
        UserStore(ctx.storage, uid).log_event("auth", "Signed out")
    session.clear()
    return redirect("/login")


@pages_bp.get("/setup")
def setup_page():
    uid = current_uid()
    if not uid:
        return redirect("/login")
    if not is_owner(uid):
        return redirect("/connect")
    ctx = container()
    return render_page(
        "setup.html",
        csrf=session.get("csrf", ""),
        telegram_configured=ctx.cfg.telegram_configured,
        telegram_source=ctx.cfg.telegram_source,
        telegram_env_locked=ctx.cfg.telegram_env_locked,
        api_id=ctx.cfg.tg_api_id() or "",
        api_hash_masked=ctx.cfg.masked_hash(),
        owner=is_owner(uid),
        username=(ctx.auth.get(uid) or {}).get("username", ""),
    )


@pages_bp.get("/connect")
def connect_page():
    uid = current_uid()
    if not uid:
        return redirect("/login")
    ctx = container()
    return render_page(
        "connect.html",
        csrf=session.get("csrf", ""),
        telegram_configured=ctx.cfg.telegram_configured,
        telegram_error=ctx.cfg.telegram_error(),
        owner=is_owner(uid),
        username=(ctx.auth.get(uid) or {}).get("username", ""),
    )


@pages_bp.get("/dashboard")
def page_dashboard():
    return _render_shell("dashboard")


@pages_bp.get("/files")
@pages_bp.get("/files/<folder_id>")
def page_files(folder_id=ROOT_ID):
    uid = current_uid()
    if not uid:
        return redirect("/login")
    ctx = container()
    try:
        folder = ctx.files.resolve_folder(uid, folder_id)
    except AppError:
        folder = ROOT_ID
    return _render_shell("files", folder=folder)


@pages_bp.get("/recent")
def page_recent():
    return _render_shell("recent")


@pages_bp.get("/favorites")
def page_favorites():
    return _render_shell("favorites")


@pages_bp.get("/trash")
def page_trash():
    return _render_shell("trash")


@pages_bp.get("/uploads")
def page_uploads():
    return _render_shell("uploads")


@pages_bp.get("/settings")
def page_settings():
    return _render_shell("settings")
