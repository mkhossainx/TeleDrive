import re

from ..errors import AppError
from ..storage.user_store import UserStore
from ..utils import new_id, now_ts


class AuthService:
    def __init__(self, cfg, storage, security):
        self.cfg = cfg
        self.storage = storage
        self.security = security

    def _read(self):
        doc = self.storage.read(self.storage.users_doc_path, {"users": {}})
        doc.setdefault("users", {})
        return doc

    def _update(self, mutator):
        doc = self.storage.update(
            self.storage.users_doc_path,
            {"users": {}},
            mutator,
            backup_label="users",
        )
        doc.setdefault("users", {})
        return doc

    def list_users(self):
        return dict(self._read()["users"])

    def get(self, uid):
        return self.get_checked(uid)[0]

    def get_checked(self, uid):
        doc, healthy = self.storage.read_checked(self.storage.users_doc_path, {"users": {}})
        return (doc.get("users") or {}).get(uid), healthy

    def find_by_username(self, username):
        needle = (username or "").strip().lower()
        for user in self._read()["users"].values():
            if user.get("username", "").lower() == needle:
                return user
        return None

    def count(self):
        return len(self._read()["users"])

    def register(self, username, password):
        cleaned = (username or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_.-]{3,32}", cleaned):
            raise AppError("Username must be 3-32 characters: letters, digits, dot, dash, underscore.")
        if len(password or "") < 8:
            raise AppError("Password must be at least 8 characters.")

        uid = new_id("u")
        hashed = self.security.hash_password(password)
        created_record = {}

        def mutator(doc):
            users = doc.setdefault("users", {})
            lower = cleaned.lower()
            for existing in users.values():
                if existing.get("username", "").lower() == lower:
                    raise AppError("That username is already taken.", 409)
            record = {
                "id": uid,
                "username": cleaned,
                "password": hashed,
                "created": now_ts(),
                "role": "owner" if len(users) == 0 else "member",
            }
            users[uid] = record
            created_record.update(record)

        self._update(mutator)
        saved = self.get(uid)
        if not saved or not self.security.verify_password(saved.get("password", ""), password):
            raise AppError(
                "The account could not be saved. Check that the data directory is writable.",
                500,
                "storage",
            )

        store = UserStore(self.storage, uid)
        store.update(
            "profile",
            lambda doc: doc.update({
                "id": uid,
                "username": cleaned,
                "created": now_ts(),
                "role": created_record["role"],
            }),
        )
        store.patch_settings({
            "encrypt_uploads": False,
            "sort": "name",
            "view": "grid",
            "chunk_kb": self.cfg.upload_part_kb,
            "concurrency": self.cfg.upload_concurrency,
        })
        store.log_event("account", f"Account created for {cleaned}")
        return created_record

    def authenticate(self, username, password):
        user = self.find_by_username(username)
        if not user:
            self.security.hash_password(password or "")
            return None
        if not self.security.verify_password(user.get("password", ""), password or ""):
            return None
        return user

    def change_password(self, uid, old_password, new_password):
        user = self.get(uid)
        if not user:
            raise AppError("Account not found.", 404)
        if not self.security.verify_password(user.get("password", ""), old_password or ""):
            raise AppError("Current password is incorrect.", 403)
        if len(new_password or "") < 8:
            raise AppError("New password must be at least 8 characters.")
        hashed = self.security.hash_password(new_password)

        def mutator(doc):
            target = doc.setdefault("users", {}).get(uid)
            if target is not None:
                target["password"] = hashed

        self._update(mutator)
