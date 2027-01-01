from flask import Blueprint, request

from ...errors import AppError
from ...services.telegram_client import friendly_tg_error
from ...storage.user_store import UserStore
from ...utils import ROOT_ID, clamp_int
from ..helpers import body_json, container, ok, require_uid

files_api_bp = Blueprint("files_api", __name__)


@files_api_bp.get("/api/list")
def api_list():
    uid = require_uid()
    view = (request.args.get("view") or "files").strip()
    if view not in ("files", "recent", "favorites", "trash", "search"):
        view = "files"
    folder = request.args.get("folder") or ROOT_ID
    result = container().files.list_view(
        uid,
        view=view,
        folder=folder,
        query=request.args.get("q", ""),
        sort=request.args.get("sort", "name"),
        direction=request.args.get("dir", "asc"),
    )
    return ok(result)


@files_api_bp.get("/api/folders")
def api_folders():
    uid = require_uid()
    return ok({"tree": container().files.folder_tree(uid), "root": ROOT_ID})


@files_api_bp.post("/api/folders/create")
def api_create_folder():
    uid = require_uid()
    data = body_json()
    folder = container().files.create_folder(uid, data.get("name", ""), data.get("parent") or ROOT_ID)
    return ok({"folder": folder})


@files_api_bp.get("/api/file/ready")
def api_file_ready():
    uid = require_uid()
    ctx = container()
    record = ctx.files.store(uid).files().get(request.args.get("id", ""))
    if not record:
        raise AppError("File not found.", 404)
    size = int(record.get("size") or 0)
    if size <= 0:
        raise AppError("This file has no content indexed.", 409)
    if not ctx.telegram.has_session(uid):
        raise AppError("The Telegram session for this account is missing. Open Connect and log in again.", 409)
    stream = None
    try:
        stream = ctx.downloads.iter_range(uid, record, 0, min(4095, size - 1))
        next(stream)
    except StopIteration:
        raise AppError("This file is empty on the Telegram side.", 502)
    except AppError:
        raise
    except Exception as exc:
        raise AppError("Telegram could not serve this file: " + friendly_tg_error(exc), 502, "telegram")
    finally:
        close = getattr(stream, "close", None) if stream is not None else None
        if close:
            try:
                close()
            except Exception:
                pass
    return ok({"ready": True, "size": size, "encrypted": bool(record.get("encrypted"))})


@files_api_bp.get("/api/file/text")
def api_file_text():
    uid = require_uid()
    file_id = request.args.get("id", "")
    return ok({"file": container().files.read_text(uid, file_id)})


@files_api_bp.post("/api/file/content")
def api_file_content():
    uid = require_uid()
    data = body_json()
    text = data.get("text")
    if not isinstance(text, str):
        raise AppError("Nothing to save.")
    ctx = container()
    record = ctx.files.save_text(uid, str(data.get("id", "")), text)
    favorites = set(UserStore(ctx.storage, uid).favorites())
    return ok({"file": ctx.files.file_entry(record, favorites)})


@files_api_bp.post("/api/rename")
def api_rename():
    uid = require_uid()
    data = body_json()
    return ok(container().files.rename(uid, str(data.get("id", "")), data.get("name", "")))


@files_api_bp.post("/api/move")
def api_move():
    uid = require_uid()
    data = body_json()
    return ok(container().files.move(uid, data.get("ids") or [], data.get("target") or ROOT_ID))


@files_api_bp.post("/api/copy")
def api_copy():
    uid = require_uid()
    data = body_json()
    return ok(container().files.copy(uid, data.get("ids") or [], data.get("target") or ROOT_ID))


@files_api_bp.post("/api/trash")
def api_trash():
    uid = require_uid()
    data = body_json()
    return ok(container().files.trash_items(uid, data.get("ids") or []))


@files_api_bp.post("/api/restore")
def api_restore():
    uid = require_uid()
    data = body_json()
    return ok(container().files.restore_items(uid, data.get("ids") or []))


@files_api_bp.post("/api/delete")
def api_delete():
    uid = require_uid()
    data = body_json()
    return ok(container().files.delete_items(uid, data.get("ids") or []))


@files_api_bp.post("/api/favorite")
def api_favorite():
    uid = require_uid()
    data = body_json()
    return ok(container().files.set_favorite(uid, data.get("ids") or [], bool(data.get("value", True))))


@files_api_bp.get("/api/stats")
def api_stats():
    uid = require_uid()
    ctx = container()
    stats = ctx.files.stats(uid)
    stats["queue"] = ctx.uploads.queue(uid)[:6]
    stats["active_uploads"] = ctx.uploads.active_count(uid)
    stats["has_session"] = ctx.telegram.has_session(uid)
    stats["vault_unlocked"] = ctx.vault.get(uid) is not None
    stats["limits"] = {"max_upload_bytes": ctx.cfg.max_upload_bytes}
    return ok({"stats": stats})


@files_api_bp.get("/api/activity")
def api_activity():
    uid = require_uid()
    limit = clamp_int(request.args.get("limit"), 1, 200, 30)
    events = UserStore(container().storage, uid).read("activity").get("events", [])[:limit]
    return ok({"events": events})
