import logging
import re
from urllib.parse import quote as urlquote

from flask import Blueprint, Response, request, stream_with_context

from ...errors import AppError
from ...services.telegram_client import friendly_tg_error
from ...utils import is_textual, parse_range_header
from ..helpers import container, require_uid

log = logging.getLogger("teledrive")

media_bp = Blueprint("media", __name__)

INLINE_TYPES = {
    "image/jpeg",
    "image/png",
    "image/gif",
    "image/webp",
    "image/bmp",
    "image/avif",
    "image/svg+xml",
    "video/mp4",
    "video/webm",
    "video/quicktime",
    "video/x-matroska",
    "audio/mpeg",
    "audio/ogg",
    "audio/wav",
    "audio/flac",
    "audio/mp4",
    "audio/webm",
    "application/pdf",
    "text/plain",
}


def _serve_file(file_id, inline):
    uid = require_uid()
    ctx = container()
    record = ctx.files.store(uid).files().get(file_id)
    if not record:
        raise AppError("File not found.", 404)
    name = record.get("name", "download")
    mime = record.get("mime") or "application/octet-stream"
    size = int(record.get("size") or 0)
    if size <= 0:
        raise AppError("This file has no content indexed.", 409)

    if inline and mime not in INLINE_TYPES and not is_textual(mime, name):
        inline = False
    if record.get("encrypted") and ctx.vault.get(uid) is None:
        raise AppError("This file is encrypted and the vault is locked.", 423, "crypto")

    try:
        span = parse_range_header(request.headers.get("Range"), size)
    except AppError:
        return Response(status=416, headers={"Content-Range": f"bytes */{size}"})

    if span:
        start, end = span
        status = 206
        content_length = end - start + 1
    else:
        start, end = 0, size - 1
        status = 200
        content_length = size

    disposition = "inline" if inline else "attachment"
    ascii_name = re.sub(r"[^A-Za-z0-9._-]", "_", name) or "download"
    if inline and is_textual(mime, name):
        mime = "text/plain; charset=utf-8"
    headers = {
        "Content-Type": mime,
        "Content-Length": str(content_length),
        "Accept-Ranges": "bytes",
        "Content-Disposition": f'{disposition}; filename="{ascii_name}"; filename*=UTF-8\'\'{urlquote(name)}',
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
    }
    if inline:
        headers["Content-Security-Policy"] = "sandbox; default-src 'none'; img-src 'self' data:; media-src 'self'"
    if status == 206:
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"

    if not ctx.telegram.has_session(uid):
        raise AppError(
            "The Telegram session for this account is missing. Open Connect and log in again.",
            409,
            "telegram",
        )

    generator = None
    try:
        generator = ctx.downloads.iter_range(uid, record, start, end)
        first = next(generator)
    except StopIteration:
        raise AppError("This file is empty on the Telegram side.", 502)
    except AppError:
        raise
    except Exception as exc:
        log.warning("streamed download failed for %s: %s", file_id, exc)
        close = getattr(generator, "close", None) if generator is not None else None
        if close:
            try:
                close()
            except Exception:
                pass
        blob_size = int(record.get("tg_size") or size or 0)
        if not record.get("encrypted") and blob_size <= 32 * 1024 * 1024:
            try:
                blob = ctx.telegram.fetch_file_bytes(uid, int(record["channel_id"]), int(record["message_id"]))
            except Exception as exc2:
                raise AppError("Telegram could not serve this file: " + friendly_tg_error(exc2), 502, "telegram")
            body = blob[start : end + 1]
            headers["Content-Length"] = str(len(body))
            return Response(body, status=status, headers=headers)
        raise AppError("Telegram could not serve this file: " + friendly_tg_error(exc), 502, "telegram")

    def stream():
        try:
            yield first
            for chunk in generator:
                yield chunk
        except (GeneratorExit, BrokenPipeError, ConnectionResetError):
            raise
        finally:
            close = getattr(generator, "close", None)
            if close:
                try:
                    close()
                except Exception:
                    pass

    return Response(stream_with_context(stream()), status=status, headers=headers)


@media_bp.get("/d/<file_id>")
def download_file(file_id):
    return _serve_file(file_id, inline=False)


@media_bp.get("/s/<file_id>")
def stream_file(file_id):
    return _serve_file(file_id, inline=True)
