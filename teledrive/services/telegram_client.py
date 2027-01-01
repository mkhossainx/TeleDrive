import asyncio
import concurrent.futures
import logging
import os
import re
import sys
import threading

from telethon import TelegramClient, errors, functions, types
from telethon.sessions import StringSession

from ..errors import AppError, TelegramError, UploadCancelled
from ..storage.user_store import UserStore
from ..utils import now_ts, read_private, write_private

log = logging.getLogger("teledrive")


def friendly_tg_error(exc):
    if isinstance(exc, errors.FloodWaitError):
        return f"Telegram asked us to slow down: wait {exc.seconds} seconds and retry."
    if isinstance(exc, errors.SessionPasswordNeededError):
        return "This account has two-step verification enabled; the password is required."
    if isinstance(exc, errors.PhoneCodeInvalidError):
        return "That login code is not valid."
    if isinstance(exc, errors.PhoneCodeExpiredError):
        return "That login code expired; request a new one."
    if isinstance(exc, errors.PasswordHashInvalidError):
        return "The two-step verification password is wrong."
    if isinstance(exc, errors.PhoneNumberInvalidError):
        return "Telegram rejected that phone number. Use international format."
    if isinstance(exc, errors.AuthKeyUnregisteredError):
        return "This Telegram session was revoked. Log in again."
    if isinstance(exc, errors.AuthKeyDuplicatedError):
        return "Telegram rejected the session key (duplicated). Log in again."
    if isinstance(exc, errors.UserDeactivatedBanError):
        return "This Telegram account is banned or deactivated."
    if isinstance(exc, errors.ChatAdminRequiredError):
        return "The Telegram account lacks the permission required for this action."
    if isinstance(exc, errors.ChannelPrivateError):
        return "The storage channel is no longer accessible from this account."
    if isinstance(exc, errors.TakeoutInitDelayError):
        return "Telegram requires a takeout delay before this action."
    if isinstance(exc, errors.RPCError):
        name = type(exc).__name__
        text = getattr(exc, "message", "") or str(exc)
        return f"Telegram error {name}: {text[:300]}"
    if isinstance(exc, (ConnectionError, asyncio.TimeoutError, concurrent.futures.TimeoutError)):
        return "Lost the connection to Telegram. Check the network and retry."
    if isinstance(exc, AppError):
        return exc.message
    return f"{type(exc).__name__}: {str(exc)[:300]}"


class AsyncBridge:
    def __init__(self, loop, iterator, timeout=120.0):
        self.loop = loop
        self.iterator = iterator
        self.timeout = timeout
        self.done = False

    def __iter__(self):
        return self

    def __next__(self):
        if self.done:
            raise StopIteration
        future = asyncio.run_coroutine_threadsafe(self.iterator.__anext__(), self.loop)
        try:
            return future.result(self.timeout)
        except StopAsyncIteration:
            self.done = True
            raise StopIteration
        except concurrent.futures.TimeoutError:
            future.cancel()
            self.done = True
            raise AppError("The Telegram download stalled.", 504)
        except BaseException:
            self.done = True
            raise

    def close(self):
        if self.done:
            return
        self.done = True
        try:
            asyncio.run_coroutine_threadsafe(self.iterator.close(), self.loop).result(15)
        except Exception:
            pass


class TelegramBlobIterator:
    MAX_REFETCH = 3

    def __init__(self, service, client, uid, channel_id, message_id, offset, length, file_size):
        self.service = service
        self.client = client
        self.uid = uid
        self.channel_id = channel_id
        self.message_id = message_id
        self.offset = max(0, offset)
        self.length = max(0, length)
        self.file_size = file_size
        self._inner = None
        self._closed = False
        self._refetches_left = self.MAX_REFETCH

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self._closed:
            raise StopAsyncIteration
        while self.length > 0:
            if self._inner is None:
                self._inner = await self.service._download_once(
                    self.client,
                    self.uid,
                    self.channel_id,
                    self.message_id,
                    self.offset,
                    self.length,
                    self.file_size,
                )
            try:
                chunk = await self._inner.__anext__()
            except StopAsyncIteration:
                self._inner = None
                break
            except (errors.FileReferenceExpiredError, errors.FilerefUpgradeNeededError):
                await self._close_inner()
                self._refetches_left -= 1
                if self._refetches_left < 0:
                    raise TelegramError("Telegram kept expiring the file reference; retry the download.", 502)
                continue
            except errors.FloodWaitError as exc:
                if exc.seconds > self.service.cfg.flood_max_wait:
                    raise TelegramError(friendly_tg_error(exc), 429)
                await asyncio.sleep(exc.seconds + 1)
                await self._close_inner()
                continue
            if not chunk:
                self._inner = None
                break
            if len(chunk) > self.length:
                chunk = chunk[: self.length]
            self.length -= len(chunk)
            self.offset += len(chunk)
            return bytes(chunk)
        raise StopAsyncIteration

    async def _close_inner(self):
        inner, self._inner = self._inner, None
        if inner is None:
            return
        closer = getattr(inner, "close", None) or getattr(inner, "aclose", None)
        if closer is not None:
            try:
                await closer()
            except Exception:
                pass

    async def close(self):
        self._closed = True
        await self._close_inner()


class TelegramService:
    def __init__(self, cfg, storage, security, auth):
        self.cfg = cfg
        self.storage = storage
        self.security = security
        self.auth = auth
        self.loop = asyncio.new_event_loop()
        self._clients = {}
        self._states = {}
        self._state_lock = threading.Lock()
        self._upload_sems = {}
        self._closed = False
        self._thread = threading.Thread(target=self._loop_main, name="telethon-loop", daemon=True)
        self._thread.start()

    def _loop_main(self):
        asyncio.set_event_loop(self.loop)
        try:
            self.loop.run_forever()
        except Exception:
            log.exception("telethon loop crashed")

    def call(self, coro, timeout=90.0):
        if self._closed:
            coro.close()
            raise TelegramError("The Telegram subsystem is shutting down.", 503)
        future = asyncio.run_coroutine_threadsafe(coro, self.loop)
        try:
            return future.result(timeout)
        except concurrent.futures.TimeoutError:
            future.cancel()
            raise TelegramError("Telegram did not answer in time. Retry in a moment.", 504)

    def shutdown(self):
        if self._closed:
            return
        self._closed = True
        try:
            future = asyncio.run_coroutine_threadsafe(self._close_all(), self.loop)
            future.result(20)
        except Exception:
            pass
        self.loop.call_soon_threadsafe(self.loop.stop)

    async def _close_all(self):
        for uid, client in list(self._clients.items()):
            try:
                self._save_session(uid, client)
                await client.disconnect()
            except Exception:
                pass
        self._clients.clear()

    def drop_clients(self):
        try:
            self.call(self._drop_clients(), timeout=30)
        except Exception:
            pass

    async def _drop_clients(self):
        for _, client in list(self._clients.items()):
            try:
                await client.disconnect()
            except Exception:
                pass
        self._clients.clear()

    def _get_state(self, uid):
        with self._state_lock:
            state = self._states.get(uid)
            return dict(state) if state else {}

    def _set_state(self, uid, state):
        with self._state_lock:
            self._states[uid] = dict(state)

    def _pop_state(self, uid):
        with self._state_lock:
            self._states.pop(uid, None)

    def _session_string(self, uid):
        raw = read_private(self.storage.session_path(uid))
        if not raw:
            return None
        stripped = raw.strip()
        return stripped or None

    def _save_session(self, uid, client):
        try:
            data = client.session.save()
        except Exception:
            log.warning("could not serialize session for %s", uid)
            return
        if not data:
            return
        write_private(self.storage.session_path(uid), data)

    def has_session(self, uid):
        return self._session_string(uid) is not None

    def _drop_session(self, uid):
        path = self.storage.session_path(uid)
        for target in (path, path + ".bak"):
            try:
                os.unlink(target)
            except OSError:
                pass

    def _new_client(self, uid):
        api_id = self.cfg.tg_api_id()
        api_hash = self.cfg.tg_api_hash
        if api_id is None or not api_hash:
            raise TelegramError("Telegram API credentials are not configured on the server.", 503)
        session = StringSession(self._session_string(uid) or "")
        system_ver = f"{sys.platform}-{os.uname().machine}" if hasattr(os, "uname") else sys.platform
        return TelegramClient(
            session,
            api_id,
            api_hash,
            device_model="TeleDrive",
            system_version=system_ver,
            app_version=f"TeleDrive {self.cfg.version}",
            connection_retries=5,
            retry_delay=2,
            timeout=30,
            request_retries=3,
            auto_reconnect=True,
            flood_sleep_threshold=self.cfg.flood_max_wait,
            sequential_updates=False,
        )

    async def _client(self, uid):
        client = self._clients.get(uid)
        if client is None:
            client = self._new_client(uid)
            self._clients[uid] = client
        if not client.is_connected():
            await client.connect()
        return client

    async def _upload_sem(self, uid, concurrency):
        limit = max(1, int(concurrency))
        entry = self._upload_sems.get(uid)
        if entry is None or entry[0] != limit:
            sem = asyncio.Semaphore(limit)
            self._upload_sems[uid] = (limit, sem)
            return sem
        return entry[1]

    async def _rpc(self, factory, attempts=3):
        last = None
        for attempt in range(attempts):
            try:
                return await factory()
            except errors.FloodWaitError as exc:
                last = exc
                if exc.seconds > self.cfg.flood_max_wait or attempt == attempts - 1:
                    raise
                log.info("flood wait %ss (attempt %s)", exc.seconds, attempt + 1)
                await asyncio.sleep(exc.seconds + 1)
        raise last

    def status(self, uid):
        try:
            return self.call(self._status(uid), timeout=40)
        except Exception as exc:
            return {
                "configured": self.cfg.telegram_configured,
                "connected": False,
                "authorized": False,
                "step": self._get_state(uid).get("step", "idle"),
                "me": None,
                "channel": None,
                "error": friendly_tg_error(exc),
            }

    async def _status(self, uid):
        state = self._get_state(uid)
        out = {
            "configured": self.cfg.telegram_configured,
            "connected": False,
            "authorized": False,
            "step": state.get("step", "idle"),
            "me": None,
            "channel": None,
            "error": self.cfg.telegram_error(),
        }
        if not self.cfg.telegram_configured:
            return out
        if not self._session_string(uid) and not state:
            return out
        client = await self._client(uid)
        out["connected"] = bool(client.is_connected())
        if not await client.is_user_authorized():
            return out
        out["authorized"] = True
        me = await self._rpc(lambda: client.get_me())
        if me is not None:
            out["me"] = {
                "id": me.id,
                "username": me.username,
                "first_name": me.first_name,
                "last_name": me.last_name,
                "phone": me.phone,
                "premium": bool(getattr(me, "premium", False)),
            }
        settings = UserStore(self.storage, uid).settings()
        channel_id = settings.get("storage_channel_id")
        if channel_id:
            try:
                entity = await self._rpc(lambda: client.get_entity(types.PeerChannel(int(channel_id))))
                out["channel"] = {"id": entity.id, "title": getattr(entity, "title", "")}
            except Exception as exc:
                out["error"] = f"Storage channel unreachable: {friendly_tg_error(exc)}"
        return out

    def start_login(self, uid, phone):
        return self.call(self._start_login(uid, phone), timeout=90)

    async def _start_login(self, uid, phone):
        if not self.cfg.telegram_configured:
            raise TelegramError(self.cfg.telegram_error() or "Telegram is not configured.", 503)
        normalized = (phone or "").strip().replace(" ", "")
        if not re.fullmatch(r"\+[1-9]\d{6,15}", normalized):
            raise AppError("Use the international format, such as +14155552671.", 400)
        client = await self._client(uid)
        if await client.is_user_authorized():
            await self._ensure_storage_channel(uid, client)
            return {"step": "authorized"}
        sent = await self._rpc(lambda: client.send_code_request(normalized))
        self._set_state(uid, {
            "step": "code",
            "phone": normalized,
            "phone_code_hash": sent.phone_code_hash,
            "sent_at": now_ts(),
            "delivery": type(sent.type).__name__,
        })
        return {"step": "code", "delivery": type(sent.type).__name__, "phone": normalized}

    def submit_code(self, uid, code):
        return self.call(self._submit_code(uid, code), timeout=90)

    async def _submit_code(self, uid, code):
        state = self._get_state(uid)
        if not state or state.get("step") != "code":
            raise AppError("No login in progress. Start again with your phone number.", 409)
        digits = re.sub(r"\D", "", code or "")
        if not digits:
            raise AppError("Enter the code Telegram sent you.", 400)
        client = await self._client(uid)
        try:
            await self._rpc(lambda: client.sign_in(
                phone=state["phone"],
                code=digits,
                phone_code_hash=state["phone_code_hash"],
            ))
        except errors.SessionPasswordNeededError:
            state["step"] = "password"
            self._set_state(uid, state)
            return {"step": "password"}
        self._pop_state(uid)
        await self._finish_login(uid, client)
        return {"step": "authorized"}

    def submit_password(self, uid, password):
        return self.call(self._submit_password(uid, password), timeout=90)

    async def _submit_password(self, uid, password):
        state = self._get_state(uid)
        if not state or state.get("step") != "password":
            raise AppError("No two-step verification step in progress.", 409)
        if not password:
            raise AppError("Enter your two-step verification password.", 400)
        client = await self._client(uid)
        await self._rpc(lambda: client.sign_in(password=password))
        self._pop_state(uid)
        await self._finish_login(uid, client)
        return {"step": "authorized"}

    async def _finish_login(self, uid, client):
        self._save_session(uid, client)
        store = UserStore(self.storage, uid)
        me = await self._rpc(lambda: client.get_me())
        if me is not None:
            store.update("profile", lambda doc: doc.update({
                "telegram": {
                    "id": me.id,
                    "username": me.username,
                    "phone": me.phone,
                    "first_name": me.first_name,
                    "last_name": me.last_name,
                },
                "telegram_linked_at": now_ts(),
            }))
        await self._ensure_storage_channel(uid, client)
        store.log_event("telegram", "Telegram account linked")

    def cancel_login(self, uid):
        self._pop_state(uid)
        return {"step": "idle"}

    def disconnect(self, uid, revoke=False):
        return self.call(self._disconnect(uid, revoke), timeout=60)

    async def _disconnect(self, uid, revoke):
        client = self._clients.pop(uid, None)
        if client is None and not self._session_string(uid):
            raise AppError("No Telegram account is connected.", 409)
        if client is None:
            client = self._new_client(uid)
            await client.connect()
        store = UserStore(self.storage, uid)
        try:
            if revoke and await client.is_user_authorized():
                await client.log_out()
                self._drop_session(uid)
                store.log_event("telegram", "Telegram session revoked")
            else:
                self._save_session(uid, client)
                store.log_event("telegram", "Telegram client disconnected (session kept)")
        finally:
            try:
                await client.disconnect()
            except Exception:
                pass
        if revoke:
            def mutator(doc):
                doc.pop("storage_channel_id", None)
                doc.pop("storage_channel_title", None)

            store.update("settings", mutator)
        return {"revoked": bool(revoke)}

    def reconnect(self, uid):
        return self.call(self._reconnect(uid), timeout=60)

    async def _reconnect(self, uid):
        client = await self._client(uid)
        if not await client.is_user_authorized():
            raise AppError("No authorized Telegram session. Log in first.", 409)
        await self._ensure_storage_channel(uid, client)
        return {"connected": client.is_connected()}

    async def _ensure_storage_channel(self, uid, client):
        store = UserStore(self.storage, uid)
        settings = store.settings()
        channel_id = settings.get("storage_channel_id")
        title = settings.get("storage_channel_title") or self._channel_title(uid)

        if channel_id:
            try:
                entity = await self._rpc(lambda: client.get_entity(types.PeerChannel(int(channel_id))))
                if entity is not None:
                    return entity
            except Exception as exc:
                log.warning("stored channel %s unusable for %s: %s", channel_id, uid, exc)

        try:
            async for dialog in client.iter_dialogs(limit=None):
                if dialog.is_channel and not dialog.is_group and dialog.name == title:
                    entity = dialog.entity
                    self._remember_channel(uid, entity)
                    return entity
        except Exception as exc:
            log.info("dialog scan failed for %s: %s", uid, exc)

        try:
            result = await self._rpc(lambda: client(functions.channels.CreateChannelRequest(
                title=title,
                about="TeleDrive private storage. Files uploaded through TeleDrive are stored as messages here.",
                megagroup=False,
                broadcast=True,
            )))
        except Exception as exc:
            raise TelegramError("Could not create the Telegram storage channel: " + friendly_tg_error(exc))
        chats = getattr(result, "chats", None) or []
        if not chats:
            raise TelegramError("Telegram did not return the created storage channel.", 502)
        entity = chats[0]
        self._remember_channel(uid, entity)
        store.log_event("telegram", f"Created storage channel {getattr(entity, 'title', '')}")
        return entity

    def _channel_title(self, uid):
        user = self.auth.get(uid) or {}
        name = user.get("username") or uid[-6:]
        return f"TeleDrive Storage - {name}"

    def _remember_channel(self, uid, entity):
        def mutator(doc):
            doc["storage_channel_id"] = int(entity.id)
            doc["storage_channel_title"] = getattr(entity, "title", "")

        UserStore(self.storage, uid).update("settings", mutator)

    async def _channel(self, uid, client):
        store = UserStore(self.storage, uid)
        channel_id = store.settings().get("storage_channel_id")
        if not channel_id:
            return await self._ensure_storage_channel(uid, client)
        try:
            return await self._rpc(lambda: client.get_entity(types.PeerChannel(int(channel_id))))
        except Exception:
            return await self._ensure_storage_channel(uid, client)

    def upload(self, uid, path, name, mime, size, progress=None, cancel=None, concurrency=1, part_kb=None):
        return self.call(
            self._upload(uid, path, name, mime, size, progress, cancel, concurrency, part_kb),
            timeout=3600,
        )

    async def _upload(self, uid, path, name, mime, size, progress, cancel, concurrency, part_kb):
        sem = await self._upload_sem(uid, concurrency)
        async with sem:
            client = await self._client(uid)
            if not await client.is_user_authorized():
                raise TelegramError("The Telegram session is not authorized. Reconnect the account.", 409)
            channel = await self._channel(uid, client)

            def callback(sent, total):
                if cancel and cancel():
                    raise UploadCancelled()
                if progress:
                    progress(sent, total)

            effective_part_kb = int(part_kb or self.cfg.upload_part_kb)
            input_file = await self._rpc(
                lambda: client.upload_file(
                    path,
                    part_size_kb=effective_part_kb,
                    file_size=size,
                    file_name=name,
                    progress_callback=callback,
                ),
                attempts=2,
            )
            if cancel and cancel():
                raise UploadCancelled()

            message = await self._rpc(
                lambda: client.send_file(
                    channel,
                    input_file,
                    caption=name[:1000],
                    force_document=True,
                    mime_type=mime or "application/octet-stream",
                    attributes=[types.DocumentAttributeFilename(file_name=name)],
                    supports_streaming=True,
                    progress_callback=None,
                ),
                attempts=2,
            )

            document = getattr(message, "document", None)
            if document is None:
                raise TelegramError(
                    "Telegram accepted the upload but returned no document; the file is not stored.",
                    502,
                )
            if int(document.size) != int(size):
                raise TelegramError(
                    f"Telegram stored {document.size} bytes but {size} were uploaded; refusing to index it.",
                    502,
                )
            return {
                "channel_id": int(getattr(channel, "id", 0)),
                "message_id": int(message.id),
                "document_id": int(document.id),
                "document_access_hash": int(document.access_hash),
                "dc_id": int(getattr(document, "dc_id", 0) or 0),
                "size": int(document.size),
            }

    def delete_message(self, uid, channel_id, message_id):
        return self.call(self._delete_message(uid, channel_id, message_id), timeout=120)

    async def _delete_message(self, uid, channel_id, message_id):
        client = await self._client(uid)
        if not await client.is_user_authorized():
            raise TelegramError("The Telegram session is not authorized. Reconnect the account.", 409)
        try:
            entity = await self._rpc(lambda: client.get_entity(types.PeerChannel(int(channel_id))))
        except Exception as exc:
            raise TelegramError("Storage channel not reachable: " + friendly_tg_error(exc))
        await self._rpc(lambda: client.delete_messages(entity, [int(message_id)]), attempts=2)
        return True

    def verify_message(self, uid, channel_id, message_id):
        return self.call(self._verify_message(uid, channel_id, message_id), timeout=120)

    async def _verify_message(self, uid, channel_id, message_id):
        client = await self._client(uid)
        entity = await self._rpc(lambda: client.get_entity(types.PeerChannel(int(channel_id))))
        message = await self._rpc(lambda: client.get_messages(entity, ids=int(message_id)))
        if message is None:
            return {"exists": False}
        document = getattr(message, "document", None)
        return {
            "exists": True,
            "size": int(getattr(document, "size", 0) or 0),
            "document_id": int(getattr(document, "id", 0) or 0),
        }

    def fetch_file_bytes(self, uid, channel_id, message_id):
        return self.call(self._fetch_file_bytes(uid, channel_id, message_id), timeout=600)

    async def _fetch_file_bytes(self, uid, channel_id, message_id):
        client = await self._client(uid)
        if not await client.is_user_authorized():
            raise TelegramError("The Telegram session is not authorized. Open Connect and log in again.", 409)
        try:
            entity = await self._rpc(lambda: client.get_entity(types.PeerChannel(int(channel_id))))
        except Exception as exc:
            raise TelegramError("The storage channel is not reachable: " + friendly_tg_error(exc), 502)
        message = await self._rpc(lambda: client.get_messages(entity, ids=int(message_id)))
        if message is None or getattr(message, "document", None) is None:
            raise TelegramError("The Telegram message holding this file no longer exists.", 410)
        data = await self._rpc(lambda: client.download_media(message, bytes))
        if not isinstance(data, (bytes, bytearray)):
            raise TelegramError("Telegram returned no data for this file.", 502)
        return bytes(data)

    def open_stream(self, uid, channel_id, message_id, offset, length, file_size):
        client = self.call(self._client(uid), timeout=60)
        return TelegramBlobIterator(self, client, uid, channel_id, message_id, offset, length, file_size)

    def fetch_blob_range_sync(self, uid, channel_id, message_id, offset, length, file_size, timeout=600):
        return self.call(
            self.fetch_blob_range(uid, channel_id, message_id, offset, length, file_size),
            timeout=timeout,
        )

    async def fetch_blob_range(self, uid, channel_id, message_id, offset, length, file_size):
        client = await self._client(uid)
        iterator = TelegramBlobIterator(
            self,
            client,
            uid,
            channel_id,
            message_id,
            offset,
            length,
            file_size,
        )
        chunks = []
        try:
            async for chunk in iterator:
                chunks.append(chunk)
        finally:
            await iterator.close()
        return b"".join(chunks)

    async def _download_once(self, client, uid, channel_id, message_id, offset, length, file_size):
        entity = await self._rpc(lambda: client.get_entity(types.PeerChannel(int(channel_id))))
        message = await self._rpc(lambda: client.get_messages(entity, ids=int(message_id)))
        if message is None or getattr(message, "document", None) is None:
            raise TelegramError("The Telegram message holding this file no longer exists.", 410)
        chunk = self.cfg.download_request_size
        chunk -= chunk % 4096
        if length < chunk:
            chunk = max(4096, length - (length % 4096) or 4096)
        limit = (length + chunk - 1) // chunk
        return client.iter_download(
            message,
            offset=offset,
            limit=limit,
            chunk_size=chunk,
            request_size=chunk,
            file_size=file_size,
        )
