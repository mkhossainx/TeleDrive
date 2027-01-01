import logging
import os
import tempfile
import time
import traceback

from flask import Flask, jsonify, request, session

from ..config import AppConfig
from ..errors import AppError, ErrorLog
from ..security import SecurityManager
from ..services.auth import AuthService
from ..services.crypto import CryptoBox, KeyVault
from ..services.diagnostics import DiagnosticsService
from ..services.downloads import DownloadService
from ..services.files import FileService
from ..services.telegram_client import TelegramService
from ..services.uploads import UploadService
from ..services.web_setup import TelegramWebSetupService
from ..storage.json_store import JSONStorageManager
from ..utils import human_bytes
from .helpers import client_ip, current_uid, fail, is_owner, render_page, wants_json
from .routes import register_blueprints

log = logging.getLogger("teledrive")


class AppContainer:
    def __init__(self, cfg=None, telegram_service=None):
        self.uptime_start = time.time()
        self.cfg = cfg if cfg is not None else AppConfig()
        self.storage = JSONStorageManager(self.cfg.data_dir)
        tempfile.tempdir = self.storage.temp_dir
        self.security = SecurityManager()
        self.errors = ErrorLog()
        self.auth = AuthService(self.cfg, self.storage, self.security)
        self.crypto = CryptoBox(self.cfg.crypto_chunk_size)
        self.vault = KeyVault()
        self.telegram = (
            telegram_service
            if telegram_service is not None
            else TelegramService(self.cfg, self.storage, self.security, self.auth)
        )
        self.web_setup = TelegramWebSetupService(self.cfg, self.telegram)
        self.downloads = DownloadService(self.cfg, self.telegram, self.crypto, self.vault)
        self.files = FileService(
            self.storage,
            self.security,
            self.telegram,
            self.crypto,
            self.vault,
            self.downloads,
        )
        self.uploads = UploadService(
            self.cfg,
            self.storage,
            self.telegram,
            self.crypto,
            self.vault,
        )
        self.diagnostics = DiagnosticsService(
            self.cfg,
            self.storage,
            self.telegram,
            self.downloads,
            self.errors,
            self.uptime_start,
        )

    def shutdown(self):
        self.telegram.shutdown()


def create_app(config=None, telegram_service=None):
    package_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    app = Flask(
        "teledrive",
        template_folder=os.path.join(package_root, "templates"),
        static_folder=os.path.join(package_root, "static"),
        static_url_path="/static",
    )

    ctx = AppContainer(cfg=config, telegram_service=telegram_service)
    app.extensions["teledrive"] = ctx

    app.config.update(
        SECRET_KEY=ctx.security.load_secret_key(ctx.storage.root, ctx.cfg.secret_key_env),
        SESSION_COOKIE_NAME="teledrive_session",
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=ctx.cfg.cookie_secure,
        PERMANENT_SESSION_LIFETIME=ctx.cfg.session_lifetime,
        MAX_CONTENT_LENGTH=ctx.cfg.max_upload_bytes + (8 * 1024 * 1024),
        MAX_FORM_MEMORY_SIZE=64 * 1024 * 1024,
        JSON_SORT_KEYS=False,
        TEMPLATES_AUTO_RELOAD=ctx.cfg.debug,
    )

    @app.before_request
    def before_request_guard():
        session.permanent = True
        if "csrf" not in session:
            session["csrf"] = ctx.security.new_token()

        if request.path.startswith("/api/"):
            if not ctx.security.allow(
                f"api:{client_ip()}",
                ctx.cfg.api_rate_limit,
                ctx.cfg.api_rate_window,
            ):
                return fail("Too many requests. Slow down.", 429, "rate")

        if request.method in ("POST", "PUT", "PATCH", "DELETE"):
            if not ctx.security.allow(
                f"post:{client_ip()}",
                ctx.cfg.api_rate_limit,
                ctx.cfg.api_rate_window,
            ):
                return fail("Too many requests. Slow down.", 429, "rate")
            token = request.headers.get("X-CSRF-Token") or request.form.get("_csrf") or ""
            if not ctx.security.same(token, session.get("csrf", "")):
                if wants_json():
                    return fail("Invalid or missing CSRF token. Reload the page and retry.", 400, "csrf")
                return render_page(
                    "auth.html",
                    mode="login",
                    error="That form expired. Submit your details again.",
                    csrf=session.get("csrf", ""),
                    first_user=False,
                    username=request.form.get("username", ""),
                ), 400
        return None

    @app.after_request
    def after_request_headers(response):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        if request.path.startswith(("/api/", "/d/", "/s/")):
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    @app.errorhandler(AppError)
    def handle_app_error(exc):
        if wants_json():
            return fail(exc.message, exc.status, exc.code)
        return render_page(
            "error.html",
            title="Request failed",
            message=exc.message,
            status=exc.status,
        ), exc.status

    @app.errorhandler(413)
    def handle_too_large(_exc):
        message = f"That upload is larger than the {human_bytes(ctx.cfg.max_upload_bytes)} limit."
        if wants_json():
            return fail(message, 413, "size")
        return render_page(
            "error.html",
            title="Upload too large",
            message=message,
            status=413,
        ), 413

    @app.errorhandler(404)
    def handle_not_found(_exc):
        if wants_json():
            return fail("Not found.", 404, "not_found")
        return render_page(
            "error.html",
            title="Not found",
            message="That page does not exist.",
            status=404,
        ), 404

    @app.errorhandler(Exception)
    def handle_unhandled(exc):
        trace = traceback.format_exc()
        error_id = ctx.errors.add(request.path, request.method, exc, trace, session.get("uid"))
        log.error("%s on %s %s\n%s", error_id, request.method, request.path, trace)
        uid_now = current_uid()
        privileged = ctx.cfg.debug or (uid_now and is_owner(uid_now))
        message = (
            f"Server error {error_id}: {type(exc).__name__}: {str(exc)[:200]}"
            if privileged
            else f"Something went wrong (reference {error_id})."
        )
        if wants_json():
            payload = {"ok": False, "error": message, "code": "internal", "error_id": error_id}
            if privileged:
                payload["detail"] = f"{type(exc).__name__}: {str(exc)[:400]}"
            return jsonify(payload), 500
        return render_page(
            "error.html",
            title=f"Server error {error_id}",
            message=message,
            status=500,
        ), 500

    register_blueprints(app)
    return app
