import asyncio
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import httpx

import app
from config import UserContext
import notion_writer
import video_archive_writer as writer
import video_pipeline


class VideoTelegramArchive(unittest.IsolatedAsyncioTestCase):
    link = "https://bili2233.cn/cyHJo8i"
    share = "【膝盖弹响，四个动作彻底解决，关节疼痛也适用-哔哩哔哩】"
    origin = {"type": "hidden_user", "sender_user_name": "频道作者"}
    base = {"from": {"id": 10}, "chat": {"id": 10, "type": "private"}}

    def test_share_title_is_not_an_instruction_and_forward_is_not_a_note(self):
        text = f"{self.share} {self.link}"
        self.assertIsNone(writer.requested_video(text, [], self.base, None))
        source = {**self.base, "message_id": 8, "forward_origin": self.origin, "text": text}
        self.assertIsNone(writer.requested_video(text + "\n把动作截图", [], source, None))
        direct = writer.requested_video(text + "\n只要靠墙静蹲的动作截图", [], self.base, None)
        self.assertEqual((direct.url, direct.instruction), (self.link, "只要靠墙静蹲的动作截图"))
        for target in ({**source, "chat": {"id": 11}}, {**source, "from": {"id": 12}}):
            self.assertIsNone(writer.requested_video("只要靠墙静蹲的动作截图", [], {**self.base, "reply_to_message": target}, None))

    async def test_reply_runs_once_and_links_correct_media_in_real_notion_payload(self):
        target = {**self.base, "message_id": 8, "forward_origin": self.origin, "text": f"{self.share} {self.link}"}
        msg = {**self.base, "message_id": 9, "reply_to_message": target, "text": "只归档靠墙静蹲的动作和短视频"}
        ctx = UserContext(10, "archive", notion_token="fake")
        existing = []
        created = []
        uploaded = []
        schema = {"Name": {"type": "title"}, "TelegramKey": {"type": "rich_text"}, "URL": {"type": "url"}}
        def handle(req):
            self.assertEqual(req.headers["Authorization"], "Bearer fake")
            path = req.url.path
            if path == "/v1/databases/archive":
                return httpx.Response(200, json={"data_sources": [{"id": "ds"}]})
            if path == "/v1/data_sources/ds":
                return httpx.Response(200, json={"properties": schema})
            if path == "/v1/data_sources/ds/query":
                self.assertEqual(json.loads(req.content)["filter"]["rich_text"]["equals"], "10:9")
                return httpx.Response(200, json={"results": existing})
            if path == "/v1/file_uploads":
                uploaded.append(f"upload-{len(uploaded) + 1}")
                return httpx.Response(200, json={"id": uploaded[-1]})
            if path.endswith("/send"):
                self.assertIn(b"trace-", req.content)
                return httpx.Response(200, json={"status": "uploaded"})
            self.assertEqual(path, "/v1/pages")
            created.append(json.loads(req.content))
            existing.append({"id": "new", "url": "https://www.notion.so/new"})
            return httpx.Response(200, json=existing[0])

        video_url = "https://www.bilibili.com/video/BV1xx411c7mD"
        ts_url = video_url + "?t=18"
        asset = video_pipeline.VideoAsset("Bilibili", "bilibili:test", video_url, title="动作合集")
        result = app.AnalysisResult(title="靠墙静蹲", category="健身", tags=["视频"], summary="字幕定位到一处。", key_points=[])
        output = {"asset": asset, "result": result, "status": "PASS", "note": "", "steps": [{
            "title": "靠墙静蹲", "start_sec": 18, "end_sec": 25, "timestamp_url": ts_url, "explanation": "现在开始靠墙静蹲",
            "evidence_source": "原视频字幕", "frame_index": 1, "frame_sec": 20, "clip_index": 0, "clip_sec": 18,
        }], "frames": [(12, b"unused", "image/jpeg"), (20, b"trace-frame", "image/jpeg")],
            "clips": [(18, b"trace-clip", "video/mp4")]}
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            with (patch.object(app, "_get_tg_client", return_value=client),
                  patch.object(app, "_maybe_store", return_value=None),
                  patch.object(app, "resolve_user_context", return_value=ctx),
                  patch.object(app, "tg_call", AsyncMock(return_value={"ok": True})),
                  patch.object(app, "get_categories", AsyncMock(return_value=([{"name": "健身"}], "test"))),
                  patch.object(app, "analyze_content", AsyncMock()) as paid,
                  patch.object(video_pipeline, "analyze_instruction_video", AsyncMock(return_value=output)) as analyze,
                  patch.object(notion_writer, "_ds_cache", {}), patch.object(notion_writer, "_schema_cache", {}),
                  patch.object(notion_writer, "get_template", AsyncMock(return_value=([], "", ""))),
                  patch.object(notion_writer, "_get_client", return_value=client),
                  patch.object(writer, "notion_client", return_value=client)):
                for _ in range(2):
                    self.assertTrue(await app._process_message({"message": msg}))
        paid.assert_not_awaited()
        analyze.assert_awaited_once_with(client, self.link, msg["text"], [{"name": "健身"}])
        self.assertEqual(len(created), 1)
        blocks = created[0]["children"]
        self.assertEqual([b[b["type"]]["file_upload"]["id"] for b in blocks if b["type"] in ("image", "video")], uploaded)
        rendered = json.dumps(blocks, ensure_ascii=False)
        for text in (self.share, "Telegram 转发原文", "原视频字幕", ts_url, "00:18-00:25", "现在开始靠墙静蹲", msg["text"]):
            self.assertIn(text, rendered)
        self.assertNotIn("个人批注", rendered)

    @unittest.skipUnless(shutil.which("ffmpeg"), "requires FFmpeg")
    async def test_uploaded_video_creates_jpeg_and_mp4_without_a_model(self):
        msg = {**self.base, "message_id": 60, "caption": "把 00:01 到 00:03 的动作保存成短片",
               "video": {"file_id": "fixture", "duration": 4, "file_name": "fixture.mp4"}}
        with tempfile.TemporaryDirectory() as directory:
            fixture = Path(directory) / "fixture.mp4"
            await asyncio.to_thread(subprocess.run, [
                "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=96x64:rate=10",
                "-t", "4", "-threads", "1", "-c:v", "libx264", str(fixture),
            ], check=True, timeout=10)
            with (patch.dict(os.environ, {"VIDEO_ARCHIVE_MEDIA": "auto", "VIDEO_ASR_MODEL": ""}),
                  patch.object(app, "find_existing_page", AsyncMock(return_value=None)),
                  patch.object(app, "get_categories", AsyncMock(return_value=([{"name": "健身"}], "fixture"))),
                  patch.object(app, "_maybe_store", return_value=None),
                  patch.object(app, "_get_tg_client"), patch.object(writer, "notion_client"),
                  patch.object(writer, "download_media", AsyncMock(return_value=fixture.read_bytes())),
                  patch.object(writer, "upload_file", AsyncMock(side_effect=["jpeg", "mp4"])) as upload,
                  patch.object(app, "analyze_content", AsyncMock()) as paid,
                  patch.object(app, "save_to_notion", AsyncMock(return_value=("https://notion.so/fixture", False))) as save):
                _, reaction = await app._archive_message(msg["caption"], [], msg, app.extract_media(msg))
        self.assertEqual(reaction, "👌")
        paid.assert_not_awaited()
        self.assertTrue(upload.await_args_list[0].args[1][0].startswith(b"\xff\xd8"))
        self.assertEqual(upload.await_args_list[1].args[1][0][4:8], b"ftyp")
        rendered = json.dumps(save.await_args.kwargs["extra_blocks"], ensure_ascii=False)
        for marker in ("用户时间码", "00:01-00:03", "jpeg", "mp4"):
            self.assertIn(marker, rendered)

    async def test_cold_notion_lookup_checks_tenant_database(self):
        def handle(req):
            if req.url.path == "/v1/databases/mine":
                return httpx.Response(200, json={"data_sources": [{"id": "my-source"}]})
            return httpx.Response(200, json={
                "id": "page", "properties": {}, "parent": {"type": "data_source_id", "data_source_id": "their-source"}})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            with patch.object(notion_writer, "_get_client", return_value=client), patch.object(notion_writer, "_ds_cache", {}):
                self.assertIsNone(await notion_writer.get_page_summary("page", scope={"archive_db": "mine"}))
                self.assertIsNotNone(await notion_writer.get_page_summary("page", scope={"archive_db": "their-source"}))

    async def test_large_attachment_timestamp_archive_does_not_download_the_file(self):
        msg = {**self.base, "message_id": 65, "caption": "只要时间，记录 01:00–01:05 的动作",
               "video": {"file_id": "huge", "duration": 800, "file_size": 120_000_000}}
        request = writer.requested_video(msg["caption"], [], msg, app.extract_media(msg))
        with (patch.dict(os.environ, {"VIDEO_ARCHIVE_MEDIA": "auto"}),
              patch.object(writer, "download_media", AsyncMock()) as download):
            result = await writer.prepare_video(request, None, [])
        download.assert_not_awaited()
        self.assertEqual(result["status"], "PASS")
        self.assertEqual([(step["start_sec"], step["end_sec"]) for step in result["steps"]], [(60, 65)])

    async def test_template_overflow_preserves_evidence_in_one_notion_request(self):
        posts = []
        def handle(req):
            if req.url.path == "/v1/databases/archive":
                return httpx.Response(200, json={"data_sources": [{"id": "ds"}]})
            if req.url.path == "/v1/data_sources/ds":
                return httpx.Response(200, json={"properties": {"Name": {"type": "title"}}})
            self.assertEqual(req.url.path, "/v1/pages")
            posts.append(json.loads(req.content))
            return httpx.Response(200, json={"id": "page", "url": "https://notion.so/page"})

        para = {"object": "block", "type": "paragraph", "paragraph": {"rich_text": [{"type": "text", "text": {"content": "固定格式"}}]}}
        media_block = {"object": "block", "type": "video", "video": {"type": "file_upload", "file_upload": {"id": "short-mp4"}}}
        result = app.AnalysisResult(title="动作", category="健身", summary="一处", key_points=[], tags=[])
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            with (patch.object(notion_writer, "_get_client", return_value=client), patch.object(notion_writer, "_ds_cache", {}),
                  patch.object(notion_writer, "_schema_cache", {}),
                  patch.object(notion_writer, "get_template", AsyncMock(return_value=([para] * 105, "template", "id")))):
                await notion_writer.save_to_notion(result, "Telegram", "", "PASS", "", extra_blocks=[media_block],
                                                  media_warnings=[], scope={"archive_db": "archive"})
        self.assertEqual(len(posts), 1)
        self.assertLessEqual(len(posts[0]["children"]), 100)
        self.assertIn("short-mp4", json.dumps(posts))
        self.assertIn("紧凑视频版式", json.dumps(posts, ensure_ascii=False))

    async def test_attachment_and_failed_media_upload_keep_time_and_source(self):
        msg = {**self.base, "message_id": 60, "caption": "截取 00:08 的动作", "video": {
            "file_id": "tg-private-id", "file_name": "练习.mp4", "duration": 15, "file_size": 800}}
        request = writer.requested_video(msg["caption"], [], msg, app.extract_media(msg))
        self.assertIsNotNone(request)
        step = {"title": "自选区间", "start_sec": 8, "end_sec": 13, "frame_index": 0, "clip_index": 0}
        output = {"steps": [step], "frames": [(8, b"img", "image/jpeg")], "clips": [(8, b"vid", "video/mp4")]}
        with (patch.object(writer, "download_media", AsyncMock(return_value=b"local-input")),
              patch.object(video_pipeline, "analyze_local_instruction_video", AsyncMock(return_value=output)) as analyze,
              patch.object(writer, "notion_client"),
              patch.object(writer, "upload_file", AsyncMock(side_effect=[RuntimeError(), "clip-upload"]))):
            prepared = await writer.prepare_video(request, None, [])
            blocks, warnings = await writer.evidence_blocks(request, prepared, "tenant")
        analyze.assert_awaited_once_with(b"local-input", "练习.mp4", 15, msg["caption"], [])
        rendered = json.dumps(blocks, ensure_ascii=False)
        self.assertIn("00:08-00:13", rendered)
        self.assertIn("clip-upload", rendered)
        self.assertNotIn('"type": "image"', rendered)
        self.assertIn("截图未上传", warnings[0])


if __name__ == "__main__":
    unittest.main()
