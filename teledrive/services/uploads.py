import logging
import os
import threading
import time

from ..errors import AppError, UploadCancelled
from ..storage.user_store import UserStore
from ..utils import ROOT_ID, clamp_int, new_id, now_ts
from .telegram_client import friendly_tg_error

log = logging.getLogger("teledrive")


class UploadService:
    def __init__(self, cfg, storage, telegram, crypto, vault):
        self.cfg = cfg
        self.storage = storage
        self.telegram = telegram
        self.crypto = crypto
        self.vault = vault
        self.jobs = {}
        self.lock = threading.RLock()
        self._loaded = set()
        self._threads = {}

    def _path(self, uid):
        return self.storage.user_path(uid, "uploads.json")

    def ensure_loaded(self, uid):
        with self.lock:
            if uid in self._loaded:
                return
            self._loaded.add(uid)
            doc = self.storage.read(self._path(uid), {"jobs": {}})
            for job_id, job in (doc.get("jobs") or {}).items():
                if job.get("uid") != uid:
                    continue
                if job.get("status") in ("queued", "running"):
                    job["status"] = "interrupted"
                    job["error"] = "Server restarted while this upload was running."
                    job["phase"] = "interrupted"
                job["speed"] = 0
                self.jobs[job_id] = job

    def _persist(self, uid, job):
        snapshot = {
            key: val
            for key, val in job.items()
            if key not in ("speed", "_t", "_speed")
        }

        def mutator(doc):
            jobs = doc.setdefault("jobs", {})
            jobs[job["id"]] = snapshot
            if len(jobs) > 100:
                ordered = sorted(jobs.items(), key=lambda kv: kv[1].get("created", 0), reverse=True)
                doc["jobs"] = dict(ordered[:100])

        try:
            self.storage.update(self._path(uid), {"jobs": {}}, mutator)
        except OSError:
            log.warning("could not persist upload job %s", job.get("id"))

    def _set(self, job, **fields):
        with self.lock:
            job.update(fields)
            job["updated"] = now_ts()

    def _progress(self, job, sent, total, phase="uploading"):
        with self.lock:
            now = time.monotonic()
            previous_sent = job.get("sent", 0) or 0
            previous_time = job.get("_t", now)
            elapsed = max(1e-6, now - previous_time)
            instant = max(0.0, (sent - previous_sent) / elapsed)
            smoothed = job.get("_speed", 0.0) * 0.7 + instant * 0.3
            job.update({
                "sent": int(sent),
                "total": int(total) or job.get("total", 0),
                "speed": smoothed,
                "phase": phase,
                "status": "running",
                "updated": now_ts(),
                "_t": now,
                "_speed": smoothed,
            })

    def create(self, uid, temp_path, name, mime, size, folder, encrypt, job_id=None):
        self.ensure_loaded(uid)
        stamp = now_ts()
        job = {
            "id": job_id or new_id("j"),
            "uid": uid,
            "name": name,
            "mime": mime,
            "size": int(size),
            "folder": folder,
            "encrypt": bool(encrypt),
            "temp": temp_path,
            "status": "queued",
            "phase": "queued",
            "sent": 0,
            "total": int(size),
            "speed": 0,
            "error": None,
            "file_id": None,
            "cancel": False,
            "created": stamp,
            "updated": stamp,
        }
        with self.lock:
            self.jobs[job["id"]] = job
        self._persist(uid, job)
        return job

    def start(self, job):
        thread = threading.Thread(
            target=self._run,
            args=(job,),
            name=f"upload-{job['id'][-6:]}",
            daemon=True,
        )
        with self.lock:
            self._threads[job["id"]] = thread
        thread.start()

    def _cleanup(self, job):
        for path in {job.get("temp"), (job.get("temp") or "") + ".enc"}:
            if not path:
                continue
            try:
                if os.path.exists(path):
                    os.unlink(path)
            except OSError:
                pass

    def _run(self, job):
        uid = job["uid"]
        store = UserStore(self.storage, uid)
        settings = store.settings()
        upload_path = job["temp"]
        enc_meta = None
        upload_size = int(job["size"])
        try:
            if job.get("cancel"):
                raise UploadCancelled()
            if not os.path.exists(upload_path):
                raise AppError("The temporary upload file disappeared. Upload the file again.", 410)
            if job["encrypt"]:
                key = self.vault.get(uid)
                if key is None:
                    raise AppError(
                        "Your vault is locked. Unlock it in Settings before uploading encrypted files.",
                        423,
                    )
                self._set(job, phase="encrypting", status="running")
                enc_path = upload_path + ".enc"
                enc_meta = self.crypto.encrypt_file(
                    upload_path,
                    enc_path,
                    key,
                    progress=lambda done, total: self._progress(job, done, total, phase="encrypting"),
                )
                if job.get("cancel"):
                    raise UploadCancelled()
                upload_path = enc_path
                upload_size = int(enc_meta["blob_size"])

            self._set(job, phase="uploading", status="running", total=upload_size, sent=0)
            concurrency = clamp_int(settings.get("concurrency"), 1, 8, self.cfg.upload_concurrency)
            part_kb = clamp_int(settings.get("chunk_kb"), 32, 512, self.cfg.upload_part_kb)
            info = self.telegram.upload(
                uid,
                upload_path,
                job["name"],
                job["mime"],
                upload_size,
                progress=lambda sent, total: self._progress(job, sent, total, phase="uploading"),
                cancel=lambda: bool(job.get("cancel")),
                concurrency=concurrency,
                part_kb=part_kb,
            )

            self._set(job, phase="indexing")
            file_id = new_id("f")
            stamp = now_ts()
            record = {
                "id": file_id,
                "name": job["name"],
                "mime": job["mime"] or "application/octet-stream",
                "size": int(job["size"]),
                "tg_size": int(info["size"]),
                "channel_id": int(info["channel_id"]),
                "message_id": int(info["message_id"]),
                "document_id": int(info["document_id"]),
                "dc_id": int(info["dc_id"]),
                "folder": job["folder"] or ROOT_ID,
                "created": stamp,
                "updated": stamp,
                "encrypted": bool(enc_meta),
                "enc": enc_meta,
            }

            def mutator(doc):
                doc.setdefault("files", {})[file_id] = record

            store.update("files", mutator, backup_label="upload")
            store.log_event("upload", f"Uploaded {job['name']}", {"file_id": file_id})

            self._set(
                job,
                status="done",
                phase="done",
                sent=upload_size,
                total=upload_size,
                file_id=file_id,
                error=None,
                speed=0,
            )
            self._cleanup(job)
        except UploadCancelled:
            self._set(job, status="cancelled", phase="cancelled", error="Cancelled by user.", speed=0)
            self._cleanup(job)
        except AppError as exc:
            self._set(job, status="error", phase="error", error=exc.message, speed=0)
        except Exception as exc:
            log.exception("upload job %s failed", job["id"])
            self._set(job, status="error", phase="error", error=friendly_tg_error(exc), speed=0)
        finally:
            self._persist(uid, job)
            with self.lock:
                self._threads.pop(job["id"], None)

    def cancel(self, uid, job_id):
        self.ensure_loaded(uid)
        should_cleanup = False
        with self.lock:
            job = self.jobs.get(job_id)
            if not job or job.get("uid") != uid:
                raise AppError("Upload job not found.", 404)
            job["cancel"] = True
            if job.get("status") != "running":
                if job.get("status") in ("queued", "error", "interrupted", "cancelled"):
                    job["status"] = "cancelled"
                    job["phase"] = "cancelled"
                    job["error"] = "Cancelled by user."
                should_cleanup = True
        self._persist(uid, job)
        if should_cleanup:
            self._cleanup(job)
        return {"cancelled": job_id}

    def retry(self, uid, job_id):
        self.ensure_loaded(uid)
        with self.lock:
            job = self.jobs.get(job_id)
            if not job or job.get("uid") != uid:
                raise AppError("Upload job not found.", 404)
            if job.get("status") == "running":
                raise AppError("This upload is still running.", 409)
            if not os.path.exists(job.get("temp") or ""):
                raise AppError("The temporary file is gone; upload the file again.", 410)
            job.update({
                "status": "queued",
                "phase": "queued",
                "sent": 0,
                "total": job.get("size", 0),
                "error": None,
                "cancel": False,
                "speed": 0,
                "file_id": None,
            })
        self._persist(uid, job)
        self.start(job)
        return {"job": self.serialize(job)}

    def clear(self, uid, job_id):
        self.ensure_loaded(uid)
        with self.lock:
            job = self.jobs.get(job_id)
            if not job or job.get("uid") != uid:
                raise AppError("Upload job not found.", 404)
            if job.get("status") == "running":
                raise AppError("Cancel the upload before clearing it.", 409)
            self.jobs.pop(job_id, None)
        self._cleanup(job)

        def mutator(doc):
            doc.setdefault("jobs", {}).pop(job_id, None)

        self.storage.update(self._path(uid), {"jobs": {}}, mutator)
        return {"cleared": job_id}

    @staticmethod
    def serialize(job):
        return {
            "id": job.get("id"),
            "name": job.get("name"),
            "size": job.get("size", 0),
            "folder": job.get("folder"),
            "encrypt": bool(job.get("encrypt")),
            "status": job.get("status"),
            "phase": job.get("phase"),
            "sent": job.get("sent", 0),
            "total": job.get("total", 0),
            "speed": round(float(job.get("speed") or 0), 1),
            "error": job.get("error"),
            "file_id": job.get("file_id"),
            "created": job.get("created"),
            "updated": job.get("updated"),
        }

    def queue(self, uid):
        self.ensure_loaded(uid)
        with self.lock:
            jobs = [job for job in self.jobs.values() if job.get("uid") == uid]
        jobs.sort(key=lambda item: item.get("created", 0), reverse=True)
        return [self.serialize(job) for job in jobs]

    def active_count(self, uid):
        with self.lock:
            return sum(
                1
                for job in self.jobs.values()
                if job.get("uid") == uid and job.get("status") in ("queued", "running")
            )
