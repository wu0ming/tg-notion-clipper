import os
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import app
import httpx
import notion_writer
from notion_writer import NotionError
from telegram_archive import ArchiveJob, StateUnavailable, current_job, task_key


class TestArchiveRecovery(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {
            "CLIPPER_DB_PATH": str(Path(folder) / "clipper.db"), "TELEGRAM_STATE_BUCKET": "",
            "TELEGRAM_STATE_CUTOVER": "", "ALLOWED_USER_ID": "72",
            "NOTION_TOKEN": "test", "NOTION_DB_ARCHIVE": "test", "USER_CONFIGS": "",
        }))
        self.message = {"message_id": 19, "from": {"id": 72}, "chat": {"id": 71}, "text": "原始文字", "date": 120}
        self.update = {"update_id": 118, "message": self.message}
        self.key = task_key(72, 71, 118)
        self.clock = 1000
        self.enterContext(patch.object(app, "now", side_effect=lambda: self.clock))
        self.send = self.enterContext(patch.object(app, "reply", AsyncMock(return_value=79)))
        self.api = self.enterContext(patch.object(app, "tg_call", AsyncMock(return_value={"ok": True})))
        self.result = app.AnalysisResult(title="测试", category="笔记", tags=[], summary="", key_points=[])
        self.analyze = self.enterContext(patch.object(app, "analyze_content", AsyncMock(return_value=(self.result, {}, "test"))))

    async def deliver(self):
        # Bypass the in-process replay cache to model process replacement.
        return await app._process_message(self.update)

    def count_edits(self):
        edits = [call.args[1] for call in self.api.await_args_list if call.args[0] == "editMessageText"]
        self.assertTrue(all(edit["message_id"] == 79 for edit in edits))
        return len(edits)

    async def test_value_error_is_terminal_and_keeps_original(self):
        with patch.object(app, "save_to_notion", AsyncMock(side_effect=ValueError("private value"))) as save:
            self.assertTrue(await self.deliver())
            self.assertTrue(await self.deliver())
        save.assert_awaited_once()
        self.send.assert_awaited_once()
        self.assertEqual(self.count_edits(), 1)
        job = await ArchiveJob.load(self.key)
        self.assertEqual(job.data["status"], "failed")
        self.assertEqual(job.data["attempts"], 1)
        self.assertEqual(job.data["update"], self.update)

    async def test_transient_failure_resumes_after_restart_and_retry_after(self):
        with patch.object(app, "save_to_notion", AsyncMock(side_effect=[
            NotionError("429", 429, retry_after=20), ("https://notion.so/sample", False),
        ])) as save:
            self.assertFalse(await self.deliver())
            job = await ArchiveJob.load(self.key)
            self.assertEqual(job.data["next_run"], 1020)
            self.clock = 1019
            self.assertFalse(await self.deliver())
            self.clock = 1020
            self.assertTrue(await self.deliver())
            self.assertTrue(await self.deliver())
        self.assertEqual(save.await_count, 2)
        self.analyze.assert_awaited_once()
        self.send.assert_awaited_once()
        self.assertEqual(self.count_edits(), 1)

    async def test_retries_exhaust_after_four_writes(self):
        with patch.object(app, "save_to_notion", AsyncMock(side_effect=NotionError("503", 503))) as save:
            for expected in (False, False, False, True, True):
                self.assertEqual(await self.deliver(), expected)
                self.clock += 50
        self.assertEqual(save.await_count, 4)
        self.analyze.assert_awaited_once()
        self.send.assert_awaited_once()
        self.assertEqual(self.count_edits(), 1)

    async def test_ambiguous_send_is_not_repeated(self):
        self.send.return_value = None
        with patch.object(app, "save_to_notion", AsyncMock(return_value=("https://notion.so/sample", False))):
            self.assertTrue(await self.deliver())
            self.assertTrue(await self.deliver())
        self.send.assert_awaited_once()
        self.assertEqual(self.count_edits(), 0)

    async def test_retained_labeled_image_resumes_by_editing_the_existing_status_once(self):
        caption = "官网地址：example.org"
        media_message = {**self.message, "text": "", "caption": caption,
                         "caption_entities": [{"type": "url", "offset": 0, "length": len(caption)}],
                         "photo": [{"file_id": "file", "width": 4, "height": 4}],
                         "forward_origin": {"type": "hidden_user"}}
        job = await ArchiveJob.load(self.key)
        await job.save(status="failed", attempts=1, message=media_message, tenant=72, chat=71, status_message=79)
        command = {"update_id": 120, "message": {**self.message, "message_id": 20, "text": f"/retryclip {self.key}"}}
        with (patch.object(app, "download_media", AsyncMock(return_value=b"picture")),
              patch.object(app, "save_to_notion", AsyncMock(return_value=("https://notion.so/sample", False))) as save):
            self.assertTrue(await app._process_message(command))
            self.assertTrue(await app._process_message({**self.update, "message": media_message}))
            self.assertTrue(await app._process_message(command))
        save.assert_awaited_once()
        self.analyze.assert_awaited_once()
        self.send.assert_not_awaited()
        self.assertEqual(self.count_edits(), 1)
        self.assertEqual(save.call_args.kwargs["original_url"], "https://example.org")
        self.assertEqual(save.call_args.kwargs["forwarded_text"], caption)
        self.assertEqual(self.analyze.call_args.kwargs["media_bytes"], b"picture")

    async def test_malformed_link_keeps_caption_for_existing_model_without_fetch(self):
        malformed = "https://example.org：443/path"
        self.update["message"] = {**self.message, "text": "原始图文",
                                  "entities": [{"type": "text_link", "url": malformed}],
                                  "photo": [{"file_id": "file", "width": 4, "height": 4}]}
        with (patch.object(app, "download_media", AsyncMock(side_effect=ValueError("unavailable"))),
              patch.object(app, "smart_fetch", AsyncMock()) as fetch,
              patch.object(app, "save_to_notion", AsyncMock(return_value=("https://notion.so/sample", False))) as save):
            self.assertTrue(await self.deliver())
        fetch.assert_not_awaited()
        self.analyze.assert_awaited_once()
        self.assertIn("原始图文", self.analyze.call_args.args[2])
        self.assertIn(malformed, self.analyze.call_args.args[2])
        self.assertNotIn("url", self.analyze.call_args.kwargs)
        self.assertEqual(save.call_args.args[3], "PARTIAL")

    async def test_queued_resume_keeps_existing_status_message(self):
        job = await ArchiveJob.load(self.key)
        await job.save(status="failed", attempts=1, message=self.message, tenant=72, chat=71, status_message=79)
        command = {"update_id": 120, "message": {**self.message, "message_id": 20, "text": f"/retryclip {self.key}"}}
        with (patch.object(app, "delivery_mode", return_value="cloud_tasks"),
              patch.object(app, "enqueue", AsyncMock(return_value=True)) as enqueue,
              patch.object(app, "save_to_notion", AsyncMock(return_value=("https://notion.so/sample", False))) as save):
            self.assertTrue(await app._process_message(command))
            self.assertTrue(await app._process_queued_archive(json.loads(enqueue.call_args.args[1])))
            self.assertTrue(await app._process_message(command))
        enqueue.assert_awaited_once()
        save.assert_awaited_once()
        self.send.assert_not_awaited()
        self.assertEqual(self.count_edits(), 1)

    async def test_legacy_delivery_is_held_without_analysis_or_new_notice(self):
        with patch.dict(os.environ, {"TELEGRAM_STATE_CUTOVER": "121"}):
            self.assertTrue(await self.deliver())
        job = await ArchiveJob.load(self.key)
        self.assertEqual(job.data["status"], "held")
        self.assertEqual(job.data["update"], self.update)
        self.send.assert_not_awaited()
        self.analyze.assert_not_awaited()

    async def test_stale_lease_cannot_replace_state(self):
        first = await ArchiveJob.load(self.key)
        stale = await ArchiveJob.load(self.key)
        await first.save(status="running")
        with self.assertRaises(StateUnavailable):
            await stale.save(status="done")
        self.assertEqual((await ArchiveJob.load(self.key)).data["status"], "running")

    async def test_uncertain_analysis_is_not_called_again(self):
        job = await ArchiveJob.load(self.key)
        await job.save(status="retry", attempts=1, next_run=0, steps={"analysis:single": {"started": True}},
                       message=self.message, update=self.update, tenant=72, chat=71, status_message=79)
        self.assertTrue(await self.deliver())
        self.analyze.assert_not_awaited()
        self.assertEqual(self.count_edits(), 1)
        self.assertEqual((await ArchiveJob.load(self.key)).data["status"], "failed")

    async def test_lost_notion_response_repairs_trailing_blocks_without_duplicates(self):
        page = {"id": "page", "url": "https://notion.so/page"}
        blocks = []
        creates = 0
        appends = 0
        schema = {"Name": {"type": "title"}, "TelegramKey": {"type": "rich_text"}}

        def response(request):
            nonlocal creates, appends
            route = request.url.path
            if route == "/v1/databases/test":
                return httpx.Response(200, json={"data_sources": [{"id": "source"}]})
            if route == "/v1/data_sources/source":
                return httpx.Response(200, json={"properties": schema})
            if route.endswith("/query"):
                return httpx.Response(200, json={"results": [page] if creates else []})
            if route == "/v1/pages":
                creates += 1
                blocks.extend(json.loads(request.content)["children"])
                return httpx.Response(200, json=page)
            if request.method == "GET":
                return httpx.Response(200, json={"results": blocks})
            appends += 1
            blocks.extend(json.loads(request.content)["children"])
            if appends == 1:
                raise httpx.ReadTimeout("response lost")
            return httpx.Response(200, json={})

        async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
            with (patch.object(notion_writer, "_get_client", return_value=client),
                  patch.object(notion_writer, "MAX_CHILDREN_PER_BATCH", 1),
                  patch.object(notion_writer, "_ds_cache", {}), patch.object(notion_writer, "_schema_cache", {}),
                  patch.object(notion_writer, "get_template", AsyncMock(return_value=([], "", "")))):
                self.assertFalse(await self.deliver())
                first_batch_size = len(blocks)
                self.clock += 60
                self.assertTrue(await self.deliver())
        self.assertEqual(first_batch_size, 2)
        self.assertEqual(creates, 1)
        # A confirmed append is never submitted again after the timeout.
        self.assertEqual(appends, len(blocks) - 1)
        self.analyze.assert_awaited_once()
