import mimetypes
import os

from flask import Blueprint, request

from ...errors import AppError
from ...storage.user_store import UserStore
from ...utils import ROOT_ID, ensure_dir, human_bytes, new_id
from ..helpers import body_json, container, ok, require_uid

uploads_api_bp = Blueprint("uploads_api", __name__)


@uploads_api_bp.post("/api/upload")
def api_upload():
    uid = require_uid()
    ctx = container()
    if not ctx.cfg.telegram_configured:
        raise AppError(ctx.cfg.telegram_error() or "Telegram is not configured.", 503)
    if not ctx.telegram.has_session(uid):
        raise AppError("Connect your Telegram account before uploading.", 409, "telegram")
    upload = request.files.get("file")
    if upload is None:
        raise AppError("No file was sent.")
    folder = ctx.files.resolve_folder(uid, request.form.get("folder") or ROOT_ID)
    name = ctx.security.safe_name(upload.filename or "upload.bin")
    mime = upload.mimetype or mimetypes.guess_type(name)[0] or "application/octet-stream"
    settings = UserStore(ctx.storage, uid).settings()
    encrypt = bool(settings.get("encrypt_uploads"))
    if encrypt and ctx.vault.get(uid) is None:
        raise AppError("Encryption is enabled but the vault is locked. Unlock it in Settings.", 423, "crypto")
    job_id = new_id("j")
    try:
        ensure_dir(ctx.storage.temp_dir, 0o700)
    except OSError as exc:
        raise AppError(
            f"The upload directory is not writable ({exc.strerror or exc}).",
            507,
            "storage",
        )
    temp_path = os.path.join(ctx.storage.temp_dir, f"{job_id}.part")
    if not ctx.security.within(ctx.storage.temp_dir, temp_path):
        raise AppError("Invalid temporary path.", 400)
    try:
        upload.save(temp_path)
    except OSError as exc:
        raise AppError(
            f"Could not write the upload to disk ({exc.strerror or exc}). Check free space on the server.",
            507,
            "storage",
        )
    try:
        size = os.path.getsize(temp_path)
        if size <= 0:
            raise AppError("The uploaded file is empty.")
        if size > ctx.cfg.max_upload_bytes:
            raise AppError(
                f"That file is {human_bytes(size)}; the limit is {human_bytes(ctx.cfg.max_upload_bytes)}.",
                413,
            )
        job = ctx.uploads.create(uid, temp_path, name, mime, size, folder, encrypt, job_id=job_id)
        ctx.uploads.start(job)
        return ok({"job": ctx.uploads.serialize(job)})
    except BaseException:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise


@uploads_api_bp.get("/api/upload/queue")
def api_upload_queue():
    uid = require_uid()
    return ok({"jobs": container().uploads.queue(uid)})


@uploads_api_bp.post("/api/upload/cancel")
def api_upload_cancel():
    uid = require_uid()
    return ok(container().uploads.cancel(uid, str(body_json().get("job", ""))))


@uploads_api_bp.post("/api/upload/retry")
def api_upload_retry():
    uid = require_uid()
    return ok(container().uploads.retry(uid, str(body_json().get("job", ""))))


@uploads_api_bp.post("/api/upload/clear")
def api_upload_clear():
    uid = require_uid()
    return ok(container().uploads.clear(uid, str(body_json().get("job", ""))))
