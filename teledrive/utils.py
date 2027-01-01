from datetime import datetime, timezone
import logging
import os
import threading
import time
import uuid

log = logging.getLogger("teledrive")

ROOT_ID = "root"

CATEGORY_MAP = {
    "image": {"jpg", "jpeg", "png", "gif", "webp", "bmp", "svg", "heic", "avif", "tiff"},
    "video": {"mp4", "mkv", "mov", "avi", "webm", "flv", "m4v", "wmv", "mpeg", "mpg", "3gp"},
    "audio": {"mp3", "wav", "flac", "ogg", "m4a", "aac", "opus", "wma", "aiff"},
    "pdf": {"pdf"},
    "archive": {"zip", "rar", "7z", "tar", "gz", "bz2", "xz", "iso", "apk", "dmg"},
    "doc": {"doc", "docx", "odt", "rtf", "txt", "md", "epub", "xls", "xlsx", "ods", "csv", "ppt", "pptx", "odp"},
    "code": {
        "py", "js", "ts", "c", "h", "cpp", "hpp", "cs", "rs", "go", "java", "kt",
        "rb", "php", "sh", "json", "yaml", "yml", "toml", "ini", "xml", "html",
        "css", "lua", "sql",
    },
}

TEXT_EXTENSIONS = {
    "txt", "md", "markdown", "rst", "log", "csv", "tsv", "json", "jsonl", "yaml", "yml",
    "toml", "ini", "cfg", "conf", "env", "sql", "py", "js", "mjs", "ts", "jsx", "tsx",
    "c", "h", "cpp", "hpp", "cc", "cs", "rs", "go", "java", "kt", "rb", "php", "sh",
    "bash", "zsh", "lua", "html", "htm", "css", "scss", "xml", "svg", "srt", "vtt",
    "diff", "patch",
}

TEXT_MIMES = {
    "application/json",
    "application/xml",
    "application/javascript",
    "application/x-sh",
    "application/x-yaml",
    "application/sql",
    "application/ld+json",
    "application/x-httpd-php",
}

_FSYNC_WARNED = False


def env_int(name, default):
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        log.warning("invalid integer for %s=%r, using %s", name, raw, default)
        return default


def env_bool(name, default=False):
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


def now_ts():
    return int(time.time())


def iso(ts=None):
    dt = datetime.fromtimestamp(ts if ts is not None else now_ts(), tz=timezone.utc)
    return dt.isoformat().replace("+00:00", "Z")


def human_bytes(value):
    try:
        n = float(value)
    except (TypeError, ValueError):
        return "0 B"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.2f} {unit}"
        n /= 1024
    return f"{n:.2f} TB"


def new_id(prefix):
    return f"{prefix}_{uuid.uuid4().hex}"


def clamp_int(value, low, high, default):
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, parsed))


def ensure_dir(path, mode=0o700):
    os.makedirs(path, exist_ok=True)
    try:
        os.chmod(path, mode)
    except OSError:
        pass
    return path


def safe_fsync(handle):
    global _FSYNC_WARNED
    try:
        os.fsync(handle.fileno())
    except OSError as exc:
        if not _FSYNC_WARNED:
            _FSYNC_WARNED = True
            log.warning("fsync unavailable (%s)", exc)


def write_private(path, data):
    ensure_dir(os.path.dirname(path) or ".", 0o700)
    tmp = f"{path}.tmp-{os.getpid()}-{threading.get_ident()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(data)
            handle.flush()
            safe_fsync(handle)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    os.replace(tmp, path)


def read_private(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return handle.read()
    except (FileNotFoundError, OSError, UnicodeDecodeError):
        return None


def file_extension(name):
    _, dot, ext = (name or "").rpartition(".")
    return ext.lower() if dot and 0 < len(ext) <= 12 else ""


def is_textual(mime, name):
    lower_mime = (mime or "").lower()
    if lower_mime.startswith("text/"):
        return True
    if lower_mime in TEXT_MIMES:
        return True
    return file_extension(name) in TEXT_EXTENSIONS


def file_category(name, mime=""):
    ext = file_extension(name)
    for category, extensions in CATEGORY_MAP.items():
        if ext in extensions:
            return category
    if mime:
        major = mime.split("/", 1)[0]
        if major in ("image", "video", "audio"):
            return major
        if mime == "application/pdf":
            return "pdf"
    return "other"


def parse_range_header(raw, size):
    from .errors import AppError

    if not raw or size <= 0:
        return None
    raw = raw.strip()
    if not raw.lower().startswith("bytes="):
        return None
    spec = raw[6:].strip()
    if "," in spec or "-" not in spec:
        return None
    first, _, last = spec.partition("-")
    first, last = first.strip(), last.strip()
    try:
        if first == "" and last == "":
            return None
        if first == "":
            suffix = int(last)
            if suffix <= 0:
                raise AppError("Range is not satisfiable.", 416)
            start = max(0, size - suffix)
            end = size - 1
        elif last == "":
            start = int(first)
            end = size - 1
        else:
            start = int(first)
            end = int(last)
    except ValueError:
        return None
    if start < 0 or end < start or start >= size:
        raise AppError("Range is not satisfiable.", 416)
    end = min(end, size - 1)
    return start, end
