from ..errors import AppError
from .telegram_client import AsyncBridge


class DownloadService:
    def __init__(self, cfg, telegram, crypto, vault):
        self.cfg = cfg
        self.telegram = telegram
        self.crypto = crypto
        self.vault = vault

    def iter_range(self, uid, record, start, end):
        if record.get("encrypted"):
            return self._iter_encrypted(uid, record, start, end)
        return self._iter_plain(uid, record, start, end)

    def _iter_plain(self, uid, record, start, end):
        length = end - start + 1
        blob_size = int(record.get("tg_size") or record.get("size") or 0)
        if length <= 0:
            return
        iterator = self.telegram.open_stream(
            uid,
            int(record["channel_id"]),
            int(record["message_id"]),
            start,
            length,
            blob_size,
        )
        if hasattr(iterator, "__anext__"):
            bridge = AsyncBridge(self.telegram.loop, iterator)
            try:
                for chunk in bridge:
                    yield chunk
            finally:
                bridge.close()
        else:
            try:
                for chunk in iterator:
                    yield chunk
            finally:
                closer = getattr(iterator, "close", None)
                if closer:
                    closer()

    def _iter_encrypted(self, uid, record, start, end):
        key = self.vault.get(uid)
        if key is None:
            raise AppError("This file is encrypted and your vault is locked.", 423, "crypto")
        meta = record.get("enc") or {}
        plain_size = int(meta.get("plain_size") or record.get("size") or 0)
        chunk_size = int(meta.get("chunk_size") or self.cfg.crypto_chunk_size)
        blob_size = int(record.get("tg_size") or 0)
        box = self.crypto.for_chunk(chunk_size)
        if end >= plain_size:
            end = plain_size - 1
        if end < start:
            return
        first = start // chunk_size
        last = end // chunk_size
        for index in range(first, last + 1):
            offset = box.record_offset(index)
            length = box.record_size(index, plain_size)
            blob = self.telegram.fetch_blob_range_sync(
                uid,
                int(record["channel_id"]),
                int(record["message_id"]),
                offset,
                length,
                blob_size,
                timeout=600,
            )
            plain = box.decrypt_record(blob, key, index, plain_size)
            record_start = index * chunk_size
            low = max(start, record_start) - record_start
            high = min(end + 1, record_start + len(plain)) - record_start
            if high > low:
                yield plain[low:high]

    def read_head(self, uid, record, length=512):
        size = int(record.get("tg_size") or record.get("size") or 0)
        if size <= 0:
            return b""
        capped = min(length, size)
        return self.telegram.fetch_blob_range_sync(
            uid,
            int(record["channel_id"]),
            int(record["message_id"]),
            0,
            capped,
            size,
            timeout=120,
        )
