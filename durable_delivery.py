"""Telegram delivery on request-billed Cloud Run, optionally backed by Cloud Tasks."""
import asyncio
import base64
import hashlib
import hmac
import json
import logging
import re
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
from urllib.parse import urlsplit

import httpx
from fastapi import HTTPException, Request

from config import env, resolve_user_context
from telegram_media import extract_media
from telegram_source import explicit_note, forward_source

log = logging.getLogger("clipper")
WORKER_PATH = "/internal/tasks/telegram"
# Metadata, file IDs and text only. Leave room for headers and the task envelope.
MAX_TASK_BODY = 64 * 1024


@dataclass(frozen=True)
class QueueEntry:
    key: str
    member_id: int | None = None
    dispatch_at: float = 0


def delivery_mode() -> str:
    mode = env("TELEGRAM_DELIVERY_MODE") or "inline"
    if mode not in {"inline", "cloud_tasks"}:
        raise ValueError("TELEGRAM_DELIVERY_MODE must be inline or cloud_tasks")
    return mode


def queue_target() -> tuple[str, str]:
    project = env("TASKS_PROJECT") or env("GCP_PROJECT_ID")
    region = env("TASKS_LOCATION") or env("GCP_REGION") or "us-central1"
    queue = env("TASKS_QUEUE") or "clipper-telegram"
    url = env("TASKS_WORKER_URL").rstrip("/")
    parts = urlsplit(url)
    if not all(re.fullmatch(r"[\w-]+", item, flags=re.ASCII) for item in (project, region, queue)):
        raise ValueError("Missing or invalid Cloud Tasks project, location or queue")
    if (parts.scheme != "https" or not parts.hostname or parts.username or parts.password
            or parts.query or parts.fragment or parts.path not in {"", WORKER_PATH}):
        raise ValueError("TASKS_WORKER_URL must be the HTTPS Cloud Run origin or Telegram worker endpoint")
    if not env("WEBHOOK_SECRET") or not env("TELEGRAM_BOT_TOKEN"):
        raise ValueError("Cloud Tasks requires WEBHOOK_SECRET and TELEGRAM_BOT_TOKEN")
    parent = f"projects/{project}/locations/{region}/queues/{queue}"
    return parent, url if parts.path else url + WORKER_PATH


def validate_delivery() -> None:
    if delivery_mode() == "cloud_tasks":
        queue_target()
        if env("K_SERVICE") and not env("TELEGRAM_STATE_BUCKET"):
            raise ValueError("Cloud Tasks on Cloud Run requires TELEGRAM_STATE_BUCKET")


_auth_lock = threading.Lock()


@lru_cache(maxsize=1)
def _credentials():
    import google.auth
    return google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])[0]


def _access_token() -> str:
    # ADC uses the runtime service account on Cloud Run. Refresh in a thread.
    from google.auth.transport.requests import Request as GoogleRequest
    with _auth_lock:
        creds = _credentials()
        if not creds.valid:
            creds.refresh(GoogleRequest())
        return creds.token


def _signature(body: bytes, secret: str) -> str:
    return hmac.digest(secret.encode(), b"clipper:telegram-task:v1\0" + body, "sha256").hex()


async def enqueue(update_id: int, body: bytes, *, dispatch_at: float = 0) -> bool:
    parent, worker = queue_target()
    # Telegram may replay the webhook after create succeeds but the HTTP response is lost.
    bot_id = env("TELEGRAM_BOT_TOKEN").partition(":")[0]
    task_id = hashlib.sha256(f"telegram:{bot_id}:{update_id}".encode()).hexdigest()
    task = {
        "name": f"{parent}/tasks/{task_id}",
        "dispatchDeadline": "300s",
        "httpRequest": {
            "httpMethod": "POST", "url": worker,
            "headers": {"Content-Type": "application/json", "X-Clipper-Signature": _signature(body, env("WEBHOOK_SECRET"))},
            "body": base64.b64encode(body).decode("ascii"),
        },
    }
    if dispatch_at:
        task["scheduleTime"] = datetime.fromtimestamp(dispatch_at, timezone.utc).isoformat()
    token = await asyncio.to_thread(_access_token)
    async with httpx.AsyncClient(timeout=8) as client:
        response = await client.post(f"https://cloudtasks.googleapis.com/v2/{parent}/tasks",
                                     headers={"Authorization": f"Bearer {token}"}, json={"task": task})
    if response.status_code == 409 and response.json().get("error", {}).get("status") == "ALREADY_EXISTS":
        return False
    response.raise_for_status()
    return True


def _should_queue(update: dict) -> bool:
    # Commands are interactive except real /video jobs, which may need OCR and rendering.
    message = update.get("message") or update.get("edited_message") or {}
    user_id = (message.get("from") or {}).get("id")
    if type(user_id) is not int or resolve_user_context(user_id) is None:
        return False
    if type(message.get("message_id")) is not int or type((message.get("chat") or {}).get("id")) is not int:
        return False
    text = (message.get("text") or message.get("caption") or "").strip()
    if not forward_source(message):
        if text.startswith("/") and text.split()[0].split("@")[0].lower() == "/video":
            from video_archive_writer import requested_video
            entities = message.get("entities") or message.get("caption_entities") or []
            return requested_video(text, entities, message, extract_media(message)) is not None
        if text.startswith("/") or (message.get("reply_to_message") and message.get("text") and explicit_note(text) is not None):
            return False
    return bool(text or extract_media(message))


async def _process(update: dict, processor) -> dict:
    if not await processor(update):
        raise HTTPException(503, "Archive incomplete; retry delivery")
    return {"ok": True}


async def accept_update(update: dict, processor, *, register=None, acknowledge=None) -> dict:
    if not isinstance(update, dict):
        raise HTTPException(422, "Invalid Telegram update")
    if delivery_mode() == "cloud_tasks" and _should_queue(update):
        if type(update.get("update_id")) is not int:
            raise HTTPException(422, "Missing Telegram update ID")
        try:
            if register is not None:
                entry = await register(update)
                if entry is None:
                    return {"ok": True, "queued": False}
                body = json.dumps({"archive_job": entry.key, "album_member": entry.member_id}).encode()
                created = await enqueue(update["update_id"], body, dispatch_at=entry.dispatch_at)
            else:
                body = json.dumps(update, ensure_ascii=False, separators=(",", ":")).encode()
                if len(body) > MAX_TASK_BODY:
                    raise ValueError("Task payload too large")
                created = await enqueue(update["update_id"], body)
        except Exception as exc:
            log.warning("Telegram queue temporarily unavailable: %s", type(exc).__name__)
            raise HTTPException(503, "Queue unavailable; retry delivery") from None
        if register is not None and acknowledge is not None:
            try:
                await acknowledge(entry.key)
            except Exception as exc:
                # The worker can still create the status message if no send intent was recorded.
                log.warning("Queued Telegram progress not confirmed: %s", type(exc).__name__)
        return {"ok": True, "queued": True, "created": created}
    return await _process(update, processor)


def mount_worker(app, processor) -> None:
    @app.post(WORKER_PATH, include_in_schema=False)
    async def telegram_worker(request: Request):
        # In-flight tasks may still arrive after switching intake back to inline mode.
        signature = request.headers.get("X-Clipper-Signature", "")
        secret = env("WEBHOOK_SECRET")
        if not secret or not re.fullmatch(r"[a-f0-9]{64}", signature):
            raise HTTPException(403, "Invalid task signature")
        body = bytearray()
        async for chunk in request.stream():
            if len(chunk) + len(body) > MAX_TASK_BODY:
                raise HTTPException(413, "Task payload too large")
            body.extend(chunk)
        if not hmac.compare_digest(signature, _signature(body, secret)):
            raise HTTPException(403, "Invalid task signature")
        update = json.loads(body)
        # Finish before the Cloud Run / Cloud Tasks deadline. On timeout let the queue retry.
        try:
            return await asyncio.wait_for(_process(update, processor), timeout=270)
        except TimeoutError:
            raise HTTPException(503, "Archive timed out; retry delivery") from None
