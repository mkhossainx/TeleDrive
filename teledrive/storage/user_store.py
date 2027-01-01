import logging

from ..utils import now_ts

log = logging.getLogger("teledrive")

USER_DOCS = {
    "profile": "profile.json",
    "files": "files.json",
    "folders": "folders.json",
    "settings": "settings.json",
    "trash": "trash.json",
    "favorites": "favorites.json",
    "activity": "activity.json",
    "uploads": "uploads.json",
}


def user_doc_default(kind):
    defaults = {
        "profile": {},
        "files": {"files": {}},
        "folders": {"folders": {}},
        "settings": {},
        "trash": {"files": {}, "folders": {}},
        "favorites": {"files": []},
        "activity": {"events": []},
        "uploads": {"jobs": {}},
    }
    return defaults[kind]


class UserStore:
    def __init__(self, storage, uid):
        self.storage = storage
        self.uid = uid

    def path(self, kind):
        return self.storage.user_path(self.uid, USER_DOCS[kind])

    def read(self, kind):
        return self.storage.read(self.path(kind), user_doc_default(kind))

    def update(self, kind, mutator, backup_label=""):
        return self.storage.update(self.path(kind), user_doc_default(kind), mutator, backup_label)

    def settings(self):
        return self.read("settings")

    def patch_settings(self, patch):
        def mutator(doc):
            doc.update(patch)

        return self.update("settings", mutator)

    def files(self):
        return self.read("files").get("files", {}) or {}

    def folders(self):
        return self.read("folders").get("folders", {}) or {}

    def trash(self):
        doc = self.read("trash")
        doc.setdefault("files", {})
        doc.setdefault("folders", {})
        return doc

    def favorites(self):
        return list(self.read("favorites").get("files", []) or [])

    def log_event(self, kind, message, extra=None):
        event = {"ts": now_ts(), "type": kind, "message": message}
        if extra:
            event.update(extra)

        def mutator(doc):
            events = doc.setdefault("events", [])
            events.insert(0, event)
            del events[600:]

        try:
            self.update("activity", mutator)
        except OSError:
            log.warning("activity log write failed for %s", self.uid)
