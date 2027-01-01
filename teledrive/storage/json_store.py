import contextlib
import copy
from datetime import datetime, timezone
import errno
import hashlib
import json
import logging
import os
import re
import shutil
import threading

try:
    import fcntl
except ImportError:
    fcntl = None

from ..utils import ensure_dir, now_ts, safe_fsync

log = logging.getLogger("teledrive")


class JSONStorageManager:
    FLOCK_UNSUPPORTED = frozenset({
        errno.ENOSYS,
        errno.EOPNOTSUPP,
        getattr(errno, "ENOTSUP", errno.EOPNOTSUPP),
        errno.EINVAL,
        errno.ENOLCK,
    })

    def __init__(self, root):
        self.root = ensure_dir(os.path.abspath(root), 0o700)
        self.lock_dir = ensure_dir(os.path.join(self.root, ".locks"), 0o700)
        self.temp_dir = ensure_dir(os.path.join(self.root, "temp"), 0o700)
        self.backup_dir = ensure_dir(os.path.join(self.root, "backups"), 0o700)
        self.cache_dir = ensure_dir(os.path.join(self.root, "cache"), 0o700)
        self.user_root = ensure_dir(os.path.join(self.root, "users"), 0o700)
        self.users_doc_path = os.path.join(self.root, "users.json")
        self._thread_locks = {}
        self._thread_locks_guard = threading.Lock()
        self._flock_ok = fcntl is not None
        self._flock_warned = False

    def user_dir(self, uid):
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", uid)
        return ensure_dir(os.path.join(self.user_root, safe), 0o700)

    def user_path(self, uid, name):
        return os.path.join(self.user_dir(uid), name)

    def session_path(self, uid):
        return self.user_path(uid, "telegram.session")

    def _thread_lock(self, path):
        with self._thread_locks_guard:
            lock = self._thread_locks.get(path)
            if lock is None:
                lock = threading.RLock()
                self._thread_locks[path] = lock
            return lock

    def _flock_path(self, path):
        digest = hashlib.sha1(path.encode("utf-8")).hexdigest()[:20]
        return os.path.join(self.lock_dir, f"{digest}.lock")

    @contextlib.contextmanager
    def _locked(self, path, exclusive):
        fd = None
        if self._flock_ok:
            try:
                fd = os.open(self._flock_path(path), os.O_RDWR | os.O_CREAT, 0o600)
                fcntl.flock(fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
            except OSError as exc:
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                    fd = None
                if exc.errno in self.FLOCK_UNSUPPORTED:
                    self._flock_ok = False
                    if not self._flock_warned:
                        self._flock_warned = True
                        log.warning("flock unavailable (%s); falling back to in-process locks", exc)
                else:
                    raise
        try:
            yield
        finally:
            if fd is not None:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
                try:
                    os.close(fd)
                except OSError:
                    pass

    def _quarantine(self, path):
        try:
            target = f"{path}.corrupt-{now_ts()}"
            os.replace(path, target)
            log.error("quarantined corrupt json %s -> %s", path, target)
        except OSError:
            pass

    def _load_raw(self, path):
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)

    def _load_ex(self, path, default):
        for candidate in (path, path + ".bak"):
            if not os.path.exists(candidate):
                continue
            try:
                return self._load_raw(candidate), True
            except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
                if candidate == path:
                    self._quarantine(path)
                else:
                    log.error("backup json %s is unreadable", candidate)
            except OSError as exc:
                log.error("cannot read %s: %s", candidate, exc)
                break
        return copy.deepcopy(default), False

    def _load(self, path, default):
        return self._load_ex(path, default)[0]

    def _save(self, path, data, keep_backup=True):
        ensure_dir(os.path.dirname(path) or ".", 0o700)
        tmp = f"{path}.tmp-{os.getpid()}-{threading.get_ident()}"
        payload = json.dumps(data, ensure_ascii=False, indent=1, sort_keys=False)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                safe_fsync(handle)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        if keep_backup and os.path.exists(path):
            try:
                shutil.copyfile(path, path + ".bak")
            except OSError:
                pass
        os.replace(tmp, path)

    def snapshot(self, path, label=""):
        if not os.path.exists(path):
            return None
        stamp = datetime.now(tz=timezone.utc).strftime("%Y%m%d-%H%M%S")
        base = os.path.basename(path).replace(".json", "")
        target = os.path.join(self.backup_dir, f"{base}-{label or 'snap'}-{stamp}.json")
        try:
            shutil.copyfile(path, target)
            os.chmod(target, 0o600)
            return target
        except OSError:
            return None

    def read(self, path, default):
        return self.read_checked(path, default)[0]

    def read_checked(self, path, default):
        with self._thread_lock(path):
            with self._locked(path, exclusive=False):
                return self._load_ex(path, default)

    def update(self, path, default, mutator, backup_label=""):
        with self._thread_lock(path):
            with self._locked(path, exclusive=True):
                data = self._load(path, default)
                mutator(data)
                if backup_label:
                    self.snapshot(path, backup_label)
                self._save(path, data)
                return data

    def write(self, path, data):
        with self._thread_lock(path):
            with self._locked(path, exclusive=True):
                self._save(path, data)
