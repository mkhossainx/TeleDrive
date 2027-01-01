import threading
from collections import deque

from .utils import now_ts


class AppError(Exception):
    def __init__(self, message, status=400, code="error"):
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code


class TelegramError(AppError):
    def __init__(self, message, status=502):
        super().__init__(message, status, "telegram")


class UploadCancelled(Exception):
    pass


class ErrorLog:
    def __init__(self, size=40):
        self._items = deque(maxlen=size)
        self._lock = threading.Lock()
        self._seq = 0

    def add(self, path, method, exc, trace, uid=None):
        with self._lock:
            self._seq += 1
            error_id = f"E{self._seq:04d}"
            self._items.appendleft({
                "id": error_id,
                "ts": now_ts(),
                "method": method,
                "path": path,
                "type": type(exc).__name__,
                "message": str(exc)[:500],
                "traceback": trace[-4000:],
                "uid": uid,
            })
            return error_id

    def snapshot(self, limit=20):
        with self._lock:
            return list(self._items)[:limit]

    def clear(self):
        with self._lock:
            self._items.clear()
