from collections import deque
import copy
import os
import uuid

from ..errors import AppError
from ..storage.user_store import UserStore
from ..utils import ROOT_ID, ensure_dir, file_category, is_textual, new_id, now_ts
from .telegram_client import friendly_tg_error


class FileService:
    TEXT_MAX_BYTES = 2 * 1024 * 1024

    def __init__(self, storage, security, telegram, crypto, vault, downloads):
        self.storage = storage
        self.security = security
        self.telegram = telegram
        self.crypto = crypto
        self.vault = vault
        self.downloads = downloads

    def store(self, uid):
        return UserStore(self.storage, uid)

    def folder_exists(self, uid, folder_id):
        if folder_id == ROOT_ID:
            return True
        return folder_id in self.store(uid).folders()

    def resolve_folder(self, uid, folder_id):
        resolved = (folder_id or ROOT_ID).strip()
        if resolved == ROOT_ID:
            return ROOT_ID
        if not self.folder_exists(uid, resolved):
            raise AppError("That folder does not exist.", 404)
        return resolved

    def folder_children(self, uid, parent):
        folders = self.store(uid).folders()
        return [folder for folder in folders.values() if (folder.get("parent") or ROOT_ID) == parent]

    @staticmethod
    def _collect_descendants(folders_map, folder_id):
        out = []
        stack = [folder_id]
        seen = set()
        while stack:
            current = stack.pop()
            for fid, folder in folders_map.items():
                if (folder.get("parent") or ROOT_ID) == current and fid not in seen:
                    seen.add(fid)
                    out.append(fid)
                    stack.append(fid)
        return out

    def folder_descendants(self, uid, folder_id):
        return self._collect_descendants(self.store(uid).folders(), folder_id)

    def breadcrumb(self, uid, folder_id):
        folders = self.store(uid).folders()
        trail = [{"id": ROOT_ID, "name": "My Drive"}]
        chain = []
        current = folder_id
        guard = 0
        while current and current != ROOT_ID and guard < 256:
            guard += 1
            folder = folders.get(current)
            if not folder:
                break
            chain.append({"id": current, "name": folder.get("name", "?")})
            current = folder.get("parent") or ROOT_ID
        trail.extend(reversed(chain))
        return trail

    def folder_tree(self, uid):
        folders = self.store(uid).folders()
        children = {}
        for folder in folders.values():
            parent = folder.get("parent") or ROOT_ID
            children.setdefault(parent, []).append(folder)
        for bucket in children.values():
            bucket.sort(key=lambda item: item.get("name", "").lower())

        def build(parent, depth):
            if depth > 32:
                return []
            out = []
            for folder in children.get(parent, []):
                out.append({
                    "id": folder["id"],
                    "name": folder.get("name", "?"),
                    "depth": depth,
                    "children": build(folder["id"], depth + 1),
                })
            return out

        return build(ROOT_ID, 0)

    def create_folder(self, uid, name, parent):
        target_parent = self.resolve_folder(uid, parent)
        clean = self.security.safe_name(name, "")
        if not clean:
            raise AppError("Folder name cannot be empty.")
        store = self.store(uid)
        created = {}

        def mutator(doc):
            folders = doc.setdefault("folders", {})
            siblings = {
                folder.get("name", "").lower()
                for folder in folders.values()
                if (folder.get("parent") or ROOT_ID) == target_parent
            }
            if clean.lower() in siblings:
                raise AppError("A folder with that name already exists here.", 409)
            stamp = now_ts()
            folder = {
                "id": new_id("d"),
                "name": clean,
                "parent": target_parent,
                "created": stamp,
                "updated": stamp,
            }
            folders[folder["id"]] = folder
            created.update(folder)

        store.update("folders", mutator, backup_label="mkdir")
        store.log_event("folder", f"Created folder {clean}")
        return created

    def _folder_entry(self, folder, counts):
        fid = folder["id"]
        return {
            "type": "folder",
            "id": fid,
            "name": folder.get("name", "?"),
            "parent": folder.get("parent") or ROOT_ID,
            "created": folder.get("created", 0),
            "updated": folder.get("updated", 0),
            "count": counts.get(fid, 0),
        }

    def file_entry(self, record, favorites):
        return {
            "type": "file",
            "id": record["id"],
            "name": record.get("name", "?"),
            "mime": record.get("mime", "application/octet-stream"),
            "size": record.get("size", 0),
            "tg_size": record.get("tg_size", record.get("size", 0)),
            "folder": record.get("folder") or ROOT_ID,
            "created": record.get("created", 0),
            "updated": record.get("updated", 0),
            "encrypted": bool(record.get("encrypted")),
            "category": file_category(record.get("name", ""), record.get("mime", "")),
            "favorite": record["id"] in favorites,
            "message_id": record.get("message_id"),
        }

    def _sort_items(self, items, sort, direction):
        reverse = direction == "desc"
        if sort == "size":
            key_fn = lambda item: (item.get("size", 0) or 0)
        elif sort == "date":
            key_fn = lambda item: (item.get("created", 0) or 0)
        elif sort == "type":
            key_fn = lambda item: (item.get("category") or "folder", (item.get("name") or "").lower())
        else:
            key_fn = lambda item: (item.get("name") or "").lower()
        folders = [item for item in items if item["type"] == "folder"]
        files = [item for item in items if item["type"] == "file"]
        folders.sort(key=key_fn, reverse=reverse)
        files.sort(key=key_fn, reverse=reverse)
        return folders + files

    def list_view(self, uid, view="files", folder=ROOT_ID, query="", sort="name", direction="asc"):
        store = self.store(uid)
        files = store.files()
        folders = store.folders()
        favorites = set(store.favorites())
        counts = {}
        for record in files.values():
            key = record.get("folder") or ROOT_ID
            counts[key] = counts.get(key, 0) + 1
        for item in folders.values():
            key = item.get("parent") or ROOT_ID
            counts[key] = counts.get(key, 0) + 1

        items = []
        trail = []

        if view == "trash":
            trash = store.trash()
            for item in trash.get("folders", {}).values():
                items.append(self._folder_entry(item, {}))
            for record in trash.get("files", {}).values():
                entry = self.file_entry(record, favorites)
                entry["trashed_at"] = record.get("trashed_at", 0)
                items.append(entry)
            trail = [{"id": ROOT_ID, "name": "Trash"}]
        elif view == "search":
            needle = (query or "").strip().lower()
            if not needle:
                raise AppError("Type something to search for.")
            for item in folders.values():
                if needle in item.get("name", "").lower():
                    items.append(self._folder_entry(item, counts))
            for record in files.values():
                if needle in record.get("name", "").lower():
                    items.append(self.file_entry(record, favorites))
            trail = [{"id": ROOT_ID, "name": f"Search - {query}"}]
        elif view == "recent":
            recent = sorted(files.values(), key=lambda rec: rec.get("created", 0), reverse=True)[:200]
            items = [self.file_entry(rec, favorites) for rec in recent]
            trail = [{"id": ROOT_ID, "name": "Recent"}]
        elif view == "favorites":
            for record in files.values():
                if record["id"] in favorites:
                    items.append(self.file_entry(record, favorites))
            trail = [{"id": ROOT_ID, "name": "Favorites"}]
        else:
            folder = self.resolve_folder(uid, folder)
            for child in folders.values():
                if (child.get("parent") or ROOT_ID) == folder:
                    items.append(self._folder_entry(child, counts))
            for record in files.values():
                if (record.get("folder") or ROOT_ID) == folder:
                    items.append(self.file_entry(record, favorites))
            trail = self.breadcrumb(uid, folder)

        items = self._sort_items(items, sort, direction)
        return {
            "view": view,
            "folder": folder,
            "query": query,
            "sort": sort,
            "direction": direction,
            "breadcrumb": trail,
            "items": items,
            "total_size": sum(item.get("size", 0) for item in items if item["type"] == "file"),
        }

    def _split_ids(self, ids):
        file_ids = []
        folder_ids = []
        for raw in ids or []:
            item = str(raw)
            if item.startswith("d_"):
                folder_ids.append(item)
            elif item.startswith("f_"):
                file_ids.append(item)
            else:
                raise AppError(f"Unknown item id {item!r}.")
        return file_ids, folder_ids

    def rename(self, uid, item_id, name):
        clean = self.security.safe_name(name, "")
        if not clean:
            raise AppError("Name cannot be empty.")
        store = self.store(uid)
        if item_id.startswith("d_"):
            def folder_mutator(doc):
                folders = doc.setdefault("folders", {})
                target = folders.get(item_id)
                if not target:
                    raise AppError("Folder not found.", 404)
                parent = target.get("parent") or ROOT_ID
                for fid, sibling in folders.items():
                    if fid != item_id and (sibling.get("parent") or ROOT_ID) == parent:
                        if sibling.get("name", "").lower() == clean.lower():
                            raise AppError("A folder with that name already exists here.", 409)
                target.update({"name": clean, "updated": now_ts()})

            store.update("folders", folder_mutator, backup_label="rename")
            store.log_event("rename", f"Renamed folder to {clean}")
            return {"id": item_id, "name": clean}
        if item_id.startswith("f_"):
            def file_mutator(doc):
                files = doc.setdefault("files", {})
                target = files.get(item_id)
                if not target:
                    raise AppError("File not found.", 404)
                target.update({"name": clean, "updated": now_ts()})

            store.update("files", file_mutator, backup_label="rename")
            store.log_event("rename", f"Renamed file to {clean}")
            return {"id": item_id, "name": clean}
        raise AppError("Unknown item id.")

    def _assert_valid_target(self, uid, moved_folders, target):
        for folder_id in moved_folders:
            if folder_id == target:
                raise AppError("Cannot move a folder into itself.")
            if target in self.folder_descendants(uid, folder_id):
                raise AppError("Cannot move a folder into one of its own subfolders.")

    def move(self, uid, ids, target):
        destination = self.resolve_folder(uid, target)
        file_ids, folder_ids = self._split_ids(ids)
        store = self.store(uid)
        existing_folders = store.folders()
        for folder_id in folder_ids:
            if folder_id not in existing_folders:
                raise AppError("Folder not found.", 404)
        self._assert_valid_target(uid, folder_ids, destination)
        existing_files = store.files()
        for file_id in file_ids:
            if file_id not in existing_files:
                raise AppError("File not found.", 404)
        moved = 0
        if folder_ids:
            def folder_mutator(doc):
                nonlocal moved
                folders = doc.setdefault("folders", {})
                for folder_id in folder_ids:
                    if folder_id in folders:
                        folders[folder_id].update({"parent": destination, "updated": now_ts()})
                        moved += 1

            store.update("folders", folder_mutator, backup_label="move")
        if file_ids:
            def file_mutator(doc):
                nonlocal moved
                files = doc.setdefault("files", {})
                for file_id in file_ids:
                    if file_id in files:
                        files[file_id].update({"folder": destination, "updated": now_ts()})
                        moved += 1

            store.update("files", file_mutator, backup_label="move")
        store.log_event("move", f"Moved {moved} item(s)")
        return {"moved": moved, "target": destination}

    def copy(self, uid, ids, target):
        destination = self.resolve_folder(uid, target)
        file_ids, folder_ids = self._split_ids(ids)
        store = self.store(uid)
        files = store.files()
        folders = store.folders()
        created = 0
        new_file_records = {}
        new_folder_records = {}

        for file_id in file_ids:
            record = files.get(file_id)
            if not record:
                raise AppError("File not found.", 404)
            clone = copy.deepcopy(record)
            clone["id"] = new_id("f")
            clone["folder"] = destination
            stamp = now_ts()
            clone["created"] = stamp
            clone["updated"] = stamp
            clone["name"] = self._copy_name(record.get("name", "file"))
            new_file_records[clone["id"]] = clone
            created += 1

        for folder_id in folder_ids:
            if folder_id not in folders:
                raise AppError("Folder not found.", 404)
            for new_folder, new_files in self._clone_subtree(folders, files, folder_id, destination):
                new_folder_records[new_folder["id"]] = new_folder
                new_file_records.update(new_files)
                created += 1 + len(new_files)

        if new_folder_records:
            def folder_mutator(doc):
                doc.setdefault("folders", {}).update(new_folder_records)

            store.update("folders", folder_mutator, backup_label="copy")
        if new_file_records:
            def file_mutator(doc):
                doc.setdefault("files", {}).update(new_file_records)

            store.update("files", file_mutator, backup_label="copy")
        store.log_event("copy", f"Copied {created} item(s)")
        return {"copied": created, "target": destination}

    def _copy_name(self, name):
        stem, dot, ext = name.rpartition(".")
        if dot and 0 < len(ext) <= 12:
            return f"{stem} (copy).{ext}"
        return f"{name} (copy)"

    def _clone_subtree(self, folders, files, folder_id, target):
        if folder_id not in folders:
            return
        queue = deque([(folder_id, target, True)])
        while queue:
            source_id, parent_id, is_root = queue.popleft()
            source = folders.get(source_id)
            if not source:
                continue
            stamp = now_ts()
            clone = {
                "id": new_id("d"),
                "name": self._copy_name(source.get("name", "folder")) if is_root else source.get("name", "folder"),
                "parent": parent_id,
                "created": stamp,
                "updated": stamp,
            }
            clone_files = {}
            for record in files.values():
                if (record.get("folder") or ROOT_ID) == source_id:
                    item = copy.deepcopy(record)
                    item["id"] = new_id("f")
                    item["folder"] = clone["id"]
                    item["created"] = stamp
                    item["updated"] = stamp
                    clone_files[item["id"]] = item
            yield clone, clone_files
            for child in folders.values():
                if (child.get("parent") or ROOT_ID) == source_id:
                    queue.append((child["id"], clone["id"], False))

    def _trash_closure(self, uid, file_ids, folder_ids):
        store = self.store(uid)
        files = store.files()
        folders = store.folders()
        all_folders = {fid for fid in folder_ids if fid in folders}
        for folder_id in list(all_folders):
            all_folders.update(self._collect_descendants(folders, folder_id))
        all_files = {fid for fid in file_ids if fid in files}
        for record in files.values():
            if (record.get("folder") or ROOT_ID) in all_folders:
                all_files.add(record["id"])
        return all_files, all_folders, files, folders

    def trash_items(self, uid, ids):
        file_ids, folder_ids = self._split_ids(ids)
        store = self.store(uid)
        all_files, all_folders, files, folders = self._trash_closure(uid, file_ids, folder_ids)
        if not all_files and not all_folders:
            raise AppError("Nothing to move to trash.", 404)
        batch = uuid.uuid4().hex
        stamp = now_ts()
        moved_files = {}
        moved_folders = {}
        for file_id in all_files:
            record = copy.deepcopy(files[file_id])
            record["trashed_at"] = stamp
            record["trash_batch"] = batch
            moved_files[file_id] = record
        for folder_id in all_folders:
            folder = copy.deepcopy(folders[folder_id])
            folder["trashed_at"] = stamp
            folder["trash_batch"] = batch
            moved_folders[folder_id] = folder

        def file_mutator(doc):
            for file_id in moved_files:
                doc.setdefault("files", {}).pop(file_id, None)

        def folder_mutator(doc):
            for folder_id in moved_folders:
                doc.setdefault("folders", {}).pop(folder_id, None)

        def trash_mutator(doc):
            doc.setdefault("files", {}).update(moved_files)
            doc.setdefault("folders", {}).update(moved_folders)

        store.update("files", file_mutator, backup_label="trash")
        store.update("folders", folder_mutator, backup_label="trash")
        store.update("trash", trash_mutator, backup_label="trash")
        total = len(moved_files) + len(moved_folders)
        store.log_event("trash", f"Moved {total} item(s) to trash")
        return {"trashed": total, "batch": batch}

    def restore_items(self, uid, ids):
        file_ids, folder_ids = self._split_ids(ids)
        store = self.store(uid)
        trash = store.trash()
        batches = set()
        for item_id in list(file_ids) + list(folder_ids):
            record = trash["files"].get(item_id) or trash["folders"].get(item_id)
            if not record:
                raise AppError("Item is not in the trash.", 404)
            batch = record.get("trash_batch") or ""
            if batch:
                batches.add(batch)

        restore_files = {
            key: copy.deepcopy(val)
            for key, val in trash["files"].items()
            if (val.get("trash_batch") and val.get("trash_batch") in batches) or key in file_ids
        }
        restore_folders = {
            key: copy.deepcopy(val)
            for key, val in trash["folders"].items()
            if (val.get("trash_batch") and val.get("trash_batch") in batches) or key in folder_ids
        }
        live_folders = store.folders()

        for folder in restore_folders.values():
            parent = folder.get("parent") or ROOT_ID
            if parent != ROOT_ID and parent not in live_folders and parent not in restore_folders:
                folder["parent"] = ROOT_ID
            folder.pop("trashed_at", None)
            folder.pop("trash_batch", None)

        for record in restore_files.values():
            parent = record.get("folder") or ROOT_ID
            if parent != ROOT_ID and parent not in live_folders and parent not in restore_folders:
                record["folder"] = ROOT_ID
            record.pop("trashed_at", None)
            record.pop("trash_batch", None)

        def folder_mutator(doc):
            doc.setdefault("folders", {}).update(restore_folders)

        def file_mutator(doc):
            doc.setdefault("files", {}).update(restore_files)

        def trash_mutator(doc):
            for key in restore_files:
                doc.setdefault("files", {}).pop(key, None)
            for key in restore_folders:
                doc.setdefault("folders", {}).pop(key, None)

        store.update("folders", folder_mutator, backup_label="restore")
        store.update("files", file_mutator, backup_label="restore")
        store.update("trash", trash_mutator, backup_label="restore")
        total = len(restore_files) + len(restore_folders)
        store.log_event("restore", f"Restored {total} item(s)")
        return {"restored": total}

    def read_text(self, uid, file_id, limit=1_000_000):
        record = self.store(uid).files().get(file_id)
        if not record:
            raise AppError("File not found.", 404)
        if not is_textual(record.get("mime", ""), record.get("name", "")):
            raise AppError("This file is not text.", 400)
        size = int(record.get("size") or 0)
        if size <= 0:
            raise AppError("This file has no content indexed.", 409)
        chunks = []
        collected = 0
        iterator = self.downloads.iter_range(uid, record, 0, min(size, limit) - 1)
        try:
            for chunk in iterator:
                chunks.append(chunk)
                collected += len(chunk)
                if collected >= limit:
                    break
        finally:
            close = getattr(iterator, "close", None)
            if close:
                close()
        raw = b"".join(chunks)[:limit]
        text = raw.decode("utf-8", "replace")
        return {
            "text": text,
            "truncated": size > limit,
            "size": size,
            "name": record.get("name", ""),
        }

    def save_text(self, uid, file_id, text):
        store = self.store(uid)
        record = store.files().get(file_id)
        if not record:
            raise AppError("File not found.", 404)
        if not is_textual(record.get("mime", ""), record.get("name", "")):
            raise AppError("This file is not text.", 400)
        payload = (text or "").encode("utf-8")
        if len(payload) > self.TEXT_MAX_BYTES:
            raise AppError("That text is too large to save from here (2 MB limit).", 413)
        encrypted = bool(record.get("encrypted"))
        key = self.vault.get(uid) if encrypted else None
        if encrypted and key is None:
            raise AppError("This file is encrypted and the vault is locked.", 423, "crypto")
        ensure_dir(self.storage.temp_dir, 0o700)
        job = new_id("j")
        raw_path = os.path.join(self.storage.temp_dir, f"{job}.txt")
        enc_path = raw_path + ".enc"
        with open(raw_path, "wb") as handle:
            handle.write(payload)
        upload_path = raw_path
        upload_size = len(payload)
        enc_meta = None
        try:
            if encrypted:
                enc_meta = self.crypto.encrypt_file(raw_path, enc_path, key)
                upload_path = enc_path
                upload_size = int(enc_meta["blob_size"])
            info = self.telegram.upload(
                uid,
                upload_path,
                record.get("name", "note.txt"),
                record.get("mime") or "text/plain",
                upload_size,
            )
        finally:
            for path in (raw_path, enc_path):
                try:
                    if os.path.exists(path):
                        os.unlink(path)
                except OSError:
                    pass
        old_channel = int(record.get("channel_id", 0) or 0)
        old_message = int(record.get("message_id", 0) or 0)

        def mutator(doc):
            item = doc.setdefault("files", {}).get(file_id)
            if not item:
                return
            item.update({
                "channel_id": int(info["channel_id"]),
                "message_id": int(info["message_id"]),
                "document_id": int(info["document_id"]),
                "dc_id": int(info["dc_id"]),
                "size": len(payload),
                "tg_size": int(info["size"]),
                "updated": now_ts(),
                "enc": enc_meta if encrypted else None,
            })

        store.update("files", mutator, backup_label="save-text")
        if old_message and (old_channel != int(info["channel_id"]) or old_message != int(info["message_id"])):
            if self.message_refcount(uid, old_channel, old_message) == 0:
                try:
                    self.telegram.delete_message(uid, old_channel, old_message)
                except Exception:
                    pass
        store.log_event("edit", f"Saved changes to {record.get('name', 'file')}")
        return store.files().get(file_id) or {}

    def message_refcount(self, uid, channel_id, message_id, excluding=None):
        store = self.store(uid)
        trash = store.trash()
        excluded = set()
        if isinstance(excluding, str):
            excluded.add(excluding)
        elif excluding:
            excluded.update(excluding)
        count = 0
        for source in (store.files(), trash.get("files", {})):
            for item_id, record in source.items():
                if item_id in excluded:
                    continue
                if (
                    int(record.get("channel_id", 0) or 0) == int(channel_id)
                    and int(record.get("message_id", 0) or 0) == int(message_id)
                ):
                    count += 1
        return count

    def delete_items(self, uid, ids):
        file_ids, folder_ids = self._split_ids(ids)
        store = self.store(uid)
        trash = store.trash()
        live_files = store.files()
        live_folders = store.folders()
        all_folders = {}
        all_folders.update(live_folders)
        all_folders.update(trash.get("folders", {}))

        doomed_files = {}
        doomed_folders = {}
        for item_id in file_ids:
            record = trash["files"].get(item_id) or live_files.get(item_id)
            if not record:
                raise AppError("File not found.", 404)
            doomed_files[item_id] = record
        for item_id in folder_ids:
            folder = trash["folders"].get(item_id) or live_folders.get(item_id)
            if not folder:
                raise AppError("Folder not found.", 404)
            doomed_folders[item_id] = folder
            for descendant in self._collect_descendants(all_folders, item_id):
                doomed_folders.setdefault(descendant, all_folders.get(descendant, {}))
        if doomed_folders:
            for source in (live_files, trash["files"]):
                for record in source.values():
                    if (record.get("folder") or ROOT_ID) in doomed_folders:
                        doomed_files[record["id"]] = record

        msg_groups = {}
        for item_id, record in doomed_files.items():
            channel_id = int(record.get("channel_id", 0) or 0)
            message_id = int(record.get("message_id", 0) or 0)
            if channel_id and message_id:
                msg_groups.setdefault((channel_id, message_id), []).append(item_id)

        purged = 0
        failed = []
        failed_ids = set()
        doomed_file_ids = set(doomed_files.keys())

        for (channel_id, message_id), group_ids in msg_groups.items():
            if self.message_refcount(uid, channel_id, message_id, excluding=doomed_file_ids) > 0:
                continue
            try:
                self.telegram.delete_message(uid, channel_id, message_id)
                purged += 1
            except Exception as exc:
                err_msg = friendly_tg_error(exc)
                for item_id in group_ids:
                    failed_ids.add(item_id)
                    failed.append({"id": item_id, "error": err_msg})

        deleted_files = {key: val for key, val in doomed_files.items() if key not in failed_ids}
        protected = set()
        for item_id in failed_ids:
            parent = (doomed_files.get(item_id) or {}).get("folder") or ROOT_ID
            guard = 0
            while parent and parent != ROOT_ID and guard < 256:
                protected.add(parent)
                parent = (all_folders.get(parent) or {}).get("parent") or ROOT_ID
                guard += 1
        deleted_folders = {key: val for key, val in doomed_folders.items() if key not in protected}

        def file_mutator(doc):
            for item_id in deleted_files:
                doc.setdefault("files", {}).pop(item_id, None)

        def folder_mutator(doc):
            for item_id in deleted_folders:
                doc.setdefault("folders", {}).pop(item_id, None)

        def trash_mutator(doc):
            for item_id in deleted_files:
                doc.setdefault("files", {}).pop(item_id, None)
            for item_id in deleted_folders:
                doc.setdefault("folders", {}).pop(item_id, None)

        def favorites_mutator(doc):
            doc["files"] = [fid for fid in doc.get("files", []) if fid not in deleted_files]

        store.update("files", file_mutator, backup_label="delete")
        store.update("folders", folder_mutator, backup_label="delete")
        store.update("trash", trash_mutator, backup_label="delete")
        store.update("favorites", favorites_mutator)
        deleted_count = len(deleted_files) + len(deleted_folders)
        suffix = f", {len(failed)} kept because Telegram refused the purge" if failed else ""
        store.log_event(
            "delete",
            f"Permanently deleted {deleted_count} item(s), {purged} Telegram message(s) purged{suffix}",
        )
        return {
            "deleted": deleted_count,
            "purged": purged,
            "failed": failed,
        }

    def set_favorite(self, uid, ids, value):
        file_ids, _ = self._split_ids(ids)
        store = self.store(uid)
        live = store.files()
        for file_id in file_ids:
            if file_id not in live:
                raise AppError("File not found.", 404)

        def mutator(doc):
            current = set(doc.get("files", []))
            for file_id in file_ids:
                if value:
                    current.add(file_id)
                else:
                    current.discard(file_id)
            doc["files"] = sorted(current)

        store.update("favorites", mutator)
        return {"favorites": len(file_ids), "value": bool(value)}

    def stats(self, uid):
        store = self.store(uid)
        files = store.files()
        folders = store.folders()
        trash = store.trash()
        favorites = store.favorites()
        total_size = sum(int(rec.get("size", 0) or 0) for rec in files.values())
        stored_size = sum(int(rec.get("tg_size", rec.get("size", 0)) or 0) for rec in files.values())
        distribution = {}
        for record in files.values():
            category = file_category(record.get("name", ""), record.get("mime", ""))
            bucket = distribution.setdefault(category, {"category": category, "count": 0, "size": 0})
            bucket["count"] += 1
            bucket["size"] += int(record.get("size", 0) or 0)
        recent = sorted(files.values(), key=lambda rec: rec.get("created", 0), reverse=True)[:8]
        fav_set = set(favorites)
        return {
            "files": len(files),
            "folders": len(folders),
            "total_size": total_size,
            "stored_size": stored_size,
            "trash": len(trash.get("files", {})) + len(trash.get("folders", {})),
            "favorites": len(favorites),
            "distribution": sorted(distribution.values(), key=lambda item: item["size"], reverse=True),
            "recent": [self.file_entry(rec, fav_set) for rec in recent],
        }
