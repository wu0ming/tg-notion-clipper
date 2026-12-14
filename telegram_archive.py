"""Durable Telegram archive state. Delivery remains owned by Telegram / Cloud Tasks."""
import asyncio
import contextvars
import hashlib
import json
import random
import time
from urllib.parse import quote

import httpx

from clip_store import get_store
from config import env
from durable_delivery import _access_token

MAX_ATTEMPTS = 4
LEASE_SECONDS = 290
ARCHIVE_TIMEOUT = 240
current_job = contextvars.ContextVar("telegram_archive_job", default=None)


class StateUnavailable(RuntimeError):
    """A delivery may retry, but it must not continue processing without its lease."""


class AnalysisUncertain(RuntimeError):
    """The previous attempt might already have used the model."""


class StateStore:
    def __init__(self):
        self.bucket = env("TELEGRAM_STATE_BUCKET")

    async def read(self, key):
        if not self.bucket:
            return await asyncio.to_thread(self._local_read, key)
        origin = "https://storage.googleapis.com/storage/v1"
        name = quote(f"telegram-state/v1/{key}.json", safe="")
        url = f"{origin}/b/{self.bucket}/o/{name}"
        response = await self._request("GET", url, params={"fields": "generation"}, allowed=(404,))
        if response.status_code == 404:
            return 0, {}
        version = response.json()["generation"]
        # Pin the data read to the generation we will use for the next write.
        response = await self._request("GET", url, params={"alt": "media", "ifGenerationMatch": version},
                                       allowed=(404, 412))
        if response.status_code != 200:
            raise StateUnavailable("state changed during read")
        return version, response.json()

    async def write(self, key, version, data):
        if not self.bucket:
            return await asyncio.to_thread(self._local_write, key, version, data)
        url = f"https://storage.googleapis.com/upload/storage/v1/b/{self.bucket}/o"
        response = await self._request("POST", url, allowed=(412,), params={
            "uploadType": "media", "name": f"telegram-state/v1/{key}.json",
            "ifGenerationMatch": version, "fields": "generation",
        }, json=data)
        if response.status_code == 412:
            raise StateUnavailable("state lease changed")
        return response.json()["generation"]

    @staticmethod
    async def _request(method, url, *, allowed=(), headers=None, **kwargs):
        try:
            token = await asyncio.to_thread(_access_token)
            async with httpx.AsyncClient(timeout=8) as client:
                response = await client.request(
                    method, url, headers={**(headers or {}), "Authorization": f"Bearer {token}"}, **kwargs
                )
            if response.status_code not in allowed:
                response.raise_for_status()
            return response
        except Exception:
            raise StateUnavailable("archive state store unavailable") from None

    @staticmethod
    def _local_read(key):
        with get_store()._conn() as conn:
            row = conn.execute("SELECT version, payload FROM telegram_archive_state WHERE task_key=?", (key,)).fetchone()
            return (row["version"], json.loads(row["payload"])) if row else (0, {})

    @staticmethod
    def _local_write(key, version, data):
        with get_store()._conn() as conn:
            conn.execute("PRAGMA synchronous=FULL")
            payload = json.dumps(data, ensure_ascii=False)
            if version == 0:
                result = conn.execute("INSERT OR IGNORE INTO telegram_archive_state VALUES (?, 1, ?)", (key, payload))
            else:
                result = conn.execute(
                    "UPDATE telegram_archive_state SET version=version+1, payload=? WHERE task_key=? AND version=?",
                    (payload, key, version),
                )
            if result.rowcount != 1:
                raise StateUnavailable("state lease changed")
        return version + 1


def task_key(tenant, chat, identifier):
    bot = env("TELEGRAM_BOT_TOKEN").partition(":")[0]
    return hashlib.sha256(f"{bot}:{tenant}:{chat}:{identifier}".encode()).hexdigest()[:32]


class ArchiveJob:
    def __init__(self, store, key, version, data):
        self.store, self.key, self.version, self.data = store, key, version, data

    @classmethod
    async def load(cls, key):
        store = StateStore()
        version, data = await store.read(key)
        return cls(store, key, version, data)

    async def save(self, **fields):
        data = {**self.data, **fields}
        self.version = await self.store.write(self.key, self.version, data)
        self.data = data


async def checkpoint(name, work, *, pack=lambda value: value, unpack=lambda value: value, paid=False):
    """Results are reusable across process restarts. Do not repeat ambiguous paid work."""
    job = current_job.get()
    if job is None:
        return await work()
    saved = job.data.get("steps", {}).get(name)
    if saved is not None:
        if saved.get("started"):
            raise AnalysisUncertain("previous analysis may already have run")
        if saved.get("failed"):
            raise RuntimeError("checkpointed analysis failure")
        return unpack(saved["result"])
    if paid:
        await job.save(steps={**job.data.get("steps", {}), name: {"started": True}})
    try:
        result = await work()
    except Exception:
        if paid:
            await job.save(steps={**job.data.get("steps", {}), name: {"failed": True}})
        raise
    await job.save(steps={**job.data.get("steps", {}), name: {"result": pack(result)}})
    return result


def retry_delay(attempt, retry_after):
    return max(retry_after or 0, min(30, 2 ** attempt) + random.uniform(0, 1))


def now():
    return time.time()
