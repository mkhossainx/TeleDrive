import os

from ..utils import read_private, write_private


class InstanceLock:
    def __init__(self, data_dir):
        self.path = os.path.join(data_dir, "server.lock")

    @staticmethod
    def _pid_is_teledrive(pid):
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as handle:
                cmdline = handle.read().decode("utf-8", "replace").replace("\x00", " ").strip().lower()
            if cmdline:
                return "teledrive" in cmdline or "run.py" in cmdline
        except OSError:
            pass
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False

    def acquire(self):
        try:
            raw = (read_private(self.path) or "").strip()
            if raw:
                try:
                    other = int(raw)
                except ValueError:
                    other = 0
                if other and other != os.getpid() and self._pid_is_teledrive(other):
                    return f"another instance is already using this data directory (pid {other})"
            write_private(self.path, str(os.getpid()))
            return None
        except OSError:
            return None

    def release(self):
        try:
            raw = (read_private(self.path) or "").strip()
            if raw == str(os.getpid()):
                os.unlink(self.path)
        except OSError:
            pass
