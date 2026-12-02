"""Tenant-scoped, append-only Gemini usage in the existing private state bucket."""
import hashlib
import json
import logging
import time
from datetime import datetime, timezone
from uuid import uuid4

from config import env
from telegram_archive import StateStore

log = logging.getLogger("clipper")
USAGE_FIELDS = ("prompt_tokens", "output_tokens", "thinking_tokens", "cached_tokens", "cost_usd")


def _prefix(tenant_id: int, timestamp: float) -> str:
    bot_id = env("TELEGRAM_BOT_TOKEN").partition(":")[0]
    tenant = hashlib.sha256(f"{bot_id}:{tenant_id}".encode()).hexdigest()
    month = datetime.fromtimestamp(timestamp, timezone.utc).strftime("%Y-%m")
    return f"clipper-usage/v1/{tenant}/{month}/"


async def record_cloud_usage(tenant_id: int, **usage) -> None:
    timestamp = time.time()
    storage = StateStore()
    boundary = uuid4().hex
    name = _prefix(tenant_id, timestamp) + boundary
    metadata = {"created_at": str(timestamp), **{field: str(usage[field]) for field in USAGE_FIELDS}}
    # Using object metadata lets the report read one list page for up to 1,000 calls.
    body = (
        f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n"
        + json.dumps({"name": name, "metadata": metadata})
        + f"\r\n--{boundary}\r\nContent-Type: application/octet-stream\r\n\r\n\r\n--{boundary}--\r\n"
    ).encode()
    await storage._request(
        "POST", f"https://storage.googleapis.com/upload/storage/v1/b/{storage.bucket}/o",
        params={"uploadType": "multipart", "ifGenerationMatch": 0}, allowed=(412,),
        headers={"Content-Type": f"multipart/related; boundary={boundary}"}, content=body,
    )


async def cloud_usage_since(tenant_id: int, cutoff: float) -> dict:
    storage = StateStore()
    start = datetime.fromtimestamp(cutoff, timezone.utc)
    end = datetime.now(timezone.utc)
    usage = dict.fromkeys(("calls", *USAGE_FIELDS), 0)
    for month in range(start.year * 12 + start.month - 1, end.year * 12 + end.month):
        year, month_index = divmod(month, 12)
        month_start = datetime(year, month_index + 1, 1, tzinfo=timezone.utc)
        params = {"prefix": _prefix(tenant_id, month_start.timestamp()),
                  "fields": "items(metadata),nextPageToken", "maxResults": 1000}
        while True:
            page = (await storage._request(
                "GET", f"https://storage.googleapis.com/storage/v1/b/{storage.bucket}/o", params=params,
            )).json()
            for item in page.get("items", []):
                metadata = item["metadata"]
                if float(metadata["created_at"]) >= cutoff:
                    usage["calls"] += 1
                    for field in USAGE_FIELDS:
                        usage[field] += float(metadata[field]) if field == "cost_usd" else int(metadata[field])
            if not (cursor := page.get("nextPageToken")):
                break
            params["pageToken"] = cursor
    return usage
