import asyncio
import base64
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI, HTTPException

import app
import durable_delivery as delivery
from album_aggregator import AlbumCoordinator
from clip_store import ClipStore
from local_poll import persist_updates, run_local_worker


CONFIG = {
    "TELEGRAM_DELIVERY_MODE": "cloud_tasks", "TASKS_PROJECT": "test-project",
    "TASKS_LOCATION": "us-central1", "TASKS_QUEUE": "clipper-telegram", "TASKS_WORKER_URL": "https://test.run.app",
    "TELEGRAM_BOT_TOKEN": "1:test", "WEBHOOK_SECRET": "test-secret", "ALLOWED_USER_ID": "17", "USER_CONFIGS": "",
}
UPDATE = {"update_id": 159, "message": {"message_id": 21, "from": {"id": 17}, "chat": {"id": 17}, "text": "剪藏"}}


class TestCloudDelivery(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.env = patch.dict(os.environ, CONFIG)
        self.env.start()
        self.addCleanup(self.env.stop)

    async def test_webhook_only_acknowledges_durable_creation_or_completed_work(self):
        proc = AsyncMock(return_value=False)
        with patch.object(delivery, "enqueue", AsyncMock(side_effect=[OSError(), True, False])):
            with self.assertRaises(HTTPException) as failure:
                await delivery.accept_update(UPDATE, proc)
            self.assertEqual(failure.exception.status_code, 503)
            self.assertTrue((await delivery.accept_update(UPDATE, proc))["created"])
            self.assertFalse((await delivery.accept_update(UPDATE, proc))["created"])
        proc.assert_not_awaited()
        with patch.dict(os.environ, {"TELEGRAM_DELIVERY_MODE": "inline"}):
            with self.assertRaises(HTTPException) as failure:
                await delivery.accept_update(UPDATE, proc)
            self.assertEqual(failure.exception.status_code, 503)

    async def test_tasks_rest_request_and_real_worker_with_duplicate_delivery(self):
        received = []
        async def capture(request):
            received.append(json.loads(request.content)["task"])
            if len(received) == 2:
                return httpx.Response(409, json={"error": {"status": "ALREADY_EXISTS"}})
            return httpx.Response(200, json={})
        mock = httpx.AsyncClient(transport=httpx.MockTransport(capture))
        processor = AsyncMock(side_effect=[False, True])
        web = FastAPI()
        delivery.mount_worker(web, processor)
        body = json.dumps(UPDATE).encode()
        with patch.object(delivery, "_access_token", return_value="mock-token"):
            # Each enqueue owns its HTTP client. Each points to the same simulated queue.
            with patch.object(delivery.httpx, "AsyncClient", return_value=mock):
                self.assertTrue(await delivery.enqueue(159, body))
            second = httpx.AsyncClient(transport=httpx.MockTransport(capture))
            with patch.object(delivery.httpx, "AsyncClient", return_value=second):
                self.assertFalse(await delivery.enqueue(159, body))
        self.assertEqual(received[0]["name"], received[1]["name"])
        req = received[0]["httpRequest"]
        self.assertEqual(req["url"], "https://test.run.app" + delivery.WORKER_PATH)
        decoded = base64.b64decode(req["body"])
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=web), base_url="https://test.run.app") as client:
            for content, headers, status in (
                (decoded, {}, 403),
                (b'{}', req["headers"], 403),
                (decoded, req["headers"], 503),
                (decoded, req["headers"], 200),
            ):
                response = await client.post(delivery.WORKER_PATH, content=content, headers=headers)
                self.assertEqual(response.status_code, status)
        self.assertEqual(processor.await_count, 2)

    async def test_commands_notes_and_unauthorized_updates_keep_inline_path(self):
        proc = AsyncMock(return_value=True)
        for msg in ({"text": "/find abc"}, {"text": "批注：测试", "reply_to_message": {"message_id": 20}},
                    {"from": {"id": 12345}}):
            with patch.object(delivery, "enqueue", AsyncMock()) as enqueue:
                await delivery.accept_update({"update_id": 12, "message": {**UPDATE["message"], **msg}}, proc)
                enqueue.assert_not_awaited()
        self.assertEqual(proc.await_count, 3)

    async def test_http_duplicate_while_retryable_failure_in_progress(self):
        started, finish = asyncio.Event(), asyncio.Event()
        async def fail(_update):
            started.set()
            await finish.wait()
            return False
        update = {"update_id": 9876543}
        with patch.object(app, "_process_message", fail):
            task = asyncio.create_task(app.process_update(update))
            await started.wait()
            self.assertFalse(await app.process_update(update))
            finish.set()
            self.assertFalse(await task)
        with patch.object(app, "_process_message", AsyncMock(return_value=True)) as processor:
            self.assertTrue(await app.process_update(update))
            self.assertTrue(await app.process_update(update))
            processor.assert_awaited_once()

    async def test_misconfigured_queue_rejected_before_serving(self):
        with patch.dict(os.environ, {"TASKS_WORKER_URL": "http://example.com/internal"}), self.assertRaises(ValueError):
            delivery.validate_delivery()

    async def test_album_is_persisted_before_ack_and_replayed_once_across_worker_calls(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
            "CLIPPER_DB_PATH": str(Path(tmp) / "album.db"), "TELEGRAM_STATE_BUCKET": "",
            "TELEGRAM_STATE_CUTOVER": "", "NOTION_DB_ARCHIVE": "sample", "NOTION_TOKEN": "fake",
        }):
            clock = [100.0]
            send = AsyncMock(return_value=10)
            api = AsyncMock(return_value={"ok": True})
            archive = AsyncMock(return_value=("归档成功：https://notion.so/page", "👌"))
            dispatches = []

            async def enqueue(update_id, body, *, dispatch_at):
                dispatches.append((json.loads(body), dispatch_at))
                if update_id == 21:
                    raise OSError("queue unavailable")
                return True

            async def accept(mid, uid):
                update = {"update_id": uid, "message": {
                    **UPDATE["message"], "message_id": mid, "media_group_id": "photo-group",
                }}
                return await delivery.accept_update(update, AsyncMock(return_value=False),
                                                    register=app._register_queued_archive,
                                                    acknowledge=app._acknowledge_queued_archive)

            with (patch.object(app, "now", side_effect=lambda: clock[0]), patch.object(app, "reply", send),
                  patch.object(app, "tg_call", api), patch.object(app, "_archive_album", archive),
                  patch.object(delivery, "enqueue", side_effect=enqueue)):
                with self.assertRaises(HTTPException):
                    await accept(2, 21)
                send.assert_not_awaited()
                await accept(2, 22)
                clock[0] += 1
                await accept(1, 23)
                send.assert_awaited_once()
                clock[0] = dispatches[-1][1] + 1
                self.assertTrue(await app._process_queued_archive(dispatches[-2][0]))
                archive.assert_not_awaited()
                self.assertTrue(await app._process_queued_archive(dispatches[-1][0]))
                self.assertTrue(await app._process_queued_archive(dispatches[-1][0]))
            archive.assert_awaited_once()
            self.assertEqual([m["message_id"] for m in archive.await_args.args[0]], [1, 2])
            self.assertEqual([call.args[0] for call in api.await_args_list].count("editMessageText"), 1)

    async def test_album_leader_failure_retries_all_members(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
            "CLIPPER_DB_PATH": str(Path(tmp)/"album.db"), "ALBUM_SILENCE_SECONDS": "0.01",
        }):
            coord = AlbumCoordinator()
            save = AsyncMock(side_effect=[("failure", "👎"), ("done", "👌")])
            async def send(mid):
                return await coord.submit(user_id=17, chat_id=17, media_group_id="g", message={"message_id": mid},
                                          on_ready=save)
            results = await asyncio.gather(send(1), send(2))
            self.assertEqual([res[1] for res in results], ["👎", "👎"])
            results = await asyncio.gather(send(1), send(2))
            self.assertIn(None, results)
            self.assertEqual(save.await_count, 2)


class TestLocalDelivery(unittest.IsolatedAsyncioTestCase):
    async def test_disk_queue_restarts_then_drains_without_network(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "test.db"
            queue = "telegram:1"
            first = ClipStore(db)
            self.assertEqual(persist_updates(first, queue, [UPDATE]), 160)
            persist_updates(first, queue, [UPDATE])
            second = ClipStore(db)
            self.assertIsNone(second.claim_next_job())
            wake = asyncio.Event()
            complete = asyncio.Event()
            async def process(update):
                self.assertEqual(update, UPDATE)
                complete.set()
                return True
            worker = asyncio.create_task(run_local_worker(second, queue, wake, process))
            try:
                await asyncio.wait_for(complete.wait(), 2)
                for _ in range(10):
                    await asyncio.sleep(0)
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)
            with closing(sqlite3.connect(db)) as conn:
                self.assertEqual(conn.execute("SELECT status,payload_json FROM clip_jobs").fetchall(), [("done", "{}")])

    async def test_expired_lease_reclaimed_stale_completion_fenced(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp)/"job.db"
            old, new = ClipStore(db), ClipStore(db)
            job, _ = old.enqueue_job(tenant_id=1, idempotency_key="a", source_type="test", canonical_url="", payload={})
            one = old.claim_next_job()
            self.assertIsNone(new.claim_next_job())
            two = new.claim_next_job(now=one["updated_at"] + 331)
            self.assertEqual(two["attempts"], 2)
            self.assertFalse(old.complete_job(job["job_id"], attempt=one["attempts"]))
            self.assertEqual(old.fail_job(job["job_id"], "old", attempt=one["attempts"]), "stale")
            self.assertTrue(new.complete_job(job["job_id"], attempt=two["attempts"]))
