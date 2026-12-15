"""Exercise the real decoder and Telegram routing with the public repository demo."""
import asyncio
from io import BytesIO
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from PIL import Image

import app
import video_archive_writer as writer
from video_evidence import select_steps
from video_pipeline import analyze_instruction_video, analyze_local_instruction_video, classify_video_intent
from video_render import media_mode


TITLES = ["扶墙站立勾脚", "仰卧抬腿", "坐姿外旋、内旋屈伸膝", "宽距蹲起"]
ROWS = [{"start_sec": i * 4, "end_sec": i * 4 + 4, "text": f"第{i+1}个动作：{name}"}
        for i, name in enumerate(TITLES)]
LINK = "https://www.bilibili.com/video/BVtestClips"
PICK = "/video 只要第2和第4个动作，附截图和短片"


class InstructionTests(unittest.TestCase):
    def test_documented_examples_and_delivery_phrases(self):
        for note, expected in [
            ("把视频里的四个动作分别归档，每个留一个短片。", [0, 4, 8, 12]),
            ("整理视频里的站立和蹲起动作，附上名称、演示时间和可直接播放的短片。", [0, 12]),
            ("整理视频里的仰卧和坐姿动作，附上名称、演示时间和可直接播放的短片。", [4, 8]),
            (PICK, [4, 12]), ("只要第4、第2个动作", [4, 12]),
            ("只要第2步，带讲解和截图", [4]), ("只要第2个动作，截图和讲解，不要短片", [4]),
            ("只要时间戳，不要截图和短片", [0, 4, 8, 12]),
            ("只要「划船」的截图", []),
        ]:
            with self.subTest(note=note):
                self.assertEqual(classify_video_intent(note), "visual_steps")
                self.assertEqual([s["start_sec"] for s in select_steps(note, ROWS, [], 16, 4).steps], expected)
        self.assertIn("未定位", select_steps("「抬腿」和「划船」动作", ROWS, [], 16, 4).note)
        self.assertIn("未找到明确编号", select_steps("第2和第5个动作", ROWS, [], 16, 4).note)

    def test_plain_summary_and_command_usage(self):
        self.assertEqual(classify_video_intent("只要总结，不要截图"), "standard_summary")
        self.assertIsNone(writer.requested_video(LINK + "\n只要摘要，不要短片", [], {}, None))
        req = writer.requested_video("/video@myBot " + LINK + "\n「抬腿」", [], {}, None)
        self.assertEqual(req.url, LINK)
        self.assertEqual(select_steps(req.instruction, ROWS, [], 16, 4).steps[0]["start_sec"], 4)

    def test_chinese_time_and_delivery_constraints(self):
        with patch.dict(os.environ, VIDEO_ARCHIVE_MEDIA="auto"):
            for text, expected in [("只要时间戳，不要截图和短片", "timestamps"),
                                   ("不要短片，保留截图", "frames"), ("不要截图，短片", "clip_only"),
                                   ("只要动图", "gif_only"), ("截图和GIF", "gifs")]:
                self.assertEqual(media_mode(text), expected)
        for text in ["00：04至00：08", "4到8秒", "0分4秒到0分8秒", "第4秒至第8秒"]:
            step = select_steps(text, [], [], 16, 4).steps[0]
            self.assertEqual((step["start_sec"], step["end_sec"]), (4, 8))

    def test_only_valid_video_jobs_use_queue(self):
        import durable_delivery
        base = {"message_id": 31, "from": {"id": 8}, "chat": {"id": 8}}
        source = {**base, "message_id": 30, "video": {"file_id": "test"}}
        with patch.object(durable_delivery, "resolve_user_context", return_value=object()):
            for message, queued in [
                ({"text": "/video"}, False), ({"text": "/help"}, False),
                ({"text": PICK + " " + LINK}, True),
                ({"text": PICK, "reply_to_message": source}, True),
                ({"text": PICK, "reply_to_message": {**source, "from": {"id": 9}}}, False),
                ({"caption": "/video@bot 5到7秒 短片", "video": source["video"]}, True),
            ]:
                self.assertEqual(durable_delivery._should_queue({"message": {**base, **message}}), queued)

    def test_step_context_stops_at_unselected_step(self):
        rows = ROWS + [{"start_sec": 5, "text": "这一段是原讲解"},
                       {"start_sec": 6, "text": "注意这里的方向"},
                       {"start_sec": 9, "text": "下一步的内容"}]
        step = select_steps("第二个动作，带上讲解和注意事项", rows, [], 16, 4).steps[0]
        self.assertIn("这一段是原讲解", step["explanation"])
        self.assertIn("注意这里的方向", step["precautions"])
        self.assertNotIn("下一步的内容", str(step))


def demo_mp4(path: Path) -> bytes:
    """Concatenate four unmodified video streams. Add test labels, not inferred detections."""
    source = Path(__file__).resolve().parents[1] / "docs" / "media"
    for i in range(1, 5):
        shutil.copyfile(source / f"fitness-{i}.mp4", path / f"{i}.mp4")
    (path / "parts.txt").write_text("".join(f"file '{i}.mp4'\n" for i in range(1, 5)), encoding="ascii")
    (path / "labels.srt").write_text("".join(
        f"{i+1}\n00:00:{i*4:02},000 --> 00:00:{i*4+4:02},000\n{r['text']}\n\n"
        for i, r in enumerate(ROWS)), encoding="utf-8")
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "concat", "-i", "parts.txt", "-i", "labels.srt",
                    "-map", "0:v", "-map", "1:s", "-c:v", "copy", "-c:s", "mov_text", "demo.mp4"],
                   cwd=path, check=True, timeout=15)
    return (path / "demo.mp4").read_bytes()


@unittest.skipUnless(shutil.which("ffmpeg"), "requires FFmpeg")
class RealVideoTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory() as tmp:
            cls.data = demo_mp4(Path(tmp))

    def setUp(self):
        self.enterContext(patch.dict(os.environ, VIDEO_ARCHIVE_MEDIA="auto", VIDEO_OCR_ENABLED="false",
                                     VIDEO_ASR_MODEL="", VIDEO_MAX_KEYFRAMES="4", VIDEO_CLIP_SECONDS="4",
                                     VIDEO_MAX_DURATION_SEC="900"))

    async def test_telegram_reply_real_media_to_notion_blocks(self):
        base = {"from": {"id": 9}, "chat": {"id": 9, "type": "private"}}
        source = {**base, "message_id": 10, "video": {"file_name": "demo.mp4", "file_id": "fixture"}}
        msg = {**base, "message_id": 11, "text": PICK, "reply_to_message": source}
        save = AsyncMock(return_value=("https://notion.so/demo", False))
        upload = AsyncMock(side_effect=["f2", "f4", "v2", "v4"])
        with (patch.object(app, "find_existing_page", AsyncMock(return_value=None)),
              patch.object(app, "get_categories", AsyncMock(return_value=([{"name": "健身"}], "fixture"))),
              patch.object(app, "_maybe_store", return_value=None), patch.object(app, "_get_tg_client"),
              patch.object(writer, "notion_client"), patch.object(writer, "upload_file", upload),
              patch.object(writer, "download_media", AsyncMock(return_value=self.data)),
              patch.object(app, "save_to_notion", save), patch.object(app, "analyze_content", AsyncMock()) as ai):
            receipt, _ = await app._archive_message(PICK, [], msg)
        ai.assert_not_awaited()
        self.assertIn("PASS", receipt)
        blocks = save.await_args.kwargs["extra_blocks"]
        ids = [b[b["type"]]["file_upload"]["id"] for b in blocks if b["type"] in ("image", "video")]
        self.assertEqual(ids, ["f2", "v2", "f4", "v4"])
        rendered = json.dumps(blocks, ensure_ascii=False)
        self.assertIn("内嵌字幕", rendered)
        for i, title in enumerate(TITLES):
            self.assertEqual(title in rendered, i in (1, 3))
        for call in upload.await_args_list:
            data, mime, name = call.args[1]
            if mime == "image/jpeg":
                Image.open(BytesIO(data)).verify()
            else:
                self.assertEqual(data[4:8], b"ftyp")
                decoded = await asyncio.to_thread(subprocess.run, ["ffmpeg", "-v", "error", "-i", "pipe:0",
                    "-f", "framemd5", "-"], input=data, capture_output=True, check=True, timeout=10)
                self.assertEqual(sum(x.startswith(b"0,") for x in decoded.stdout.splitlines()), 32)

    async def test_gif_is_an_animated_image_upload(self):
        text = "/video 只要「坐姿」的动图"
        out = await analyze_local_instruction_video(self.data, "demo.mp4", None, text, [])
        self.assertEqual((out["status"], out["frames"]), ("PASS", []))
        sec, data, mime = out["clips"][0]
        self.assertEqual((sec, mime), (8, "image/gif"))
        self.assertEqual(Image.open(BytesIO(data)).n_frames, 24)
        req = writer.VideoRequest(text, {}, "", "", None)
        with (patch.object(writer, "notion_client"), patch.object(writer, "upload_file", AsyncMock(return_value="gif")) as up):
            blocks, warnings = await writer.evidence_blocks(req, out, "test")
        self.assertFalse(warnings)
        self.assertTrue(up.await_args.args[1][2].endswith(".gif"))
        images = [b["image"]["file_upload"]["id"] for b in blocks if b["type"] == "image"]
        self.assertEqual(images, ["gif"])
        self.assertEqual(blocks[-1]["type"], "toggle")  # raw evidence is folded after the media

    async def test_real_limits_no_unrelated_media_processing(self):
        with (patch.object(app, "analyze_content", AsyncMock()) as ai,
              patch("video_pipeline._screen_evidence", AsyncMock()) as ocr,
              patch("video_pipeline.embedded_subtitles") as subs):
            with patch.dict(os.environ, VIDEO_MAX_DURATION_SEC="3"):
                out = await analyze_local_instruction_video(self.data, "demo.mp4", None, PICK, [])
                self.assertIn("超过媒体处理上限 3 秒", out["note"])
                self.assertEqual(out["status"], "PARTIAL")
            out = await analyze_local_instruction_video(self.data, "demo.mp4", None, "/video 18到20秒 短片", [])
            self.assertEqual((out["status"], out["clips"]), ("PARTIAL", []))
            out = await analyze_local_instruction_video(self.data, "demo.mp4", None, "/video 5到7秒 只要短片", [])
            self.assertEqual((out["frames"], out["steps"][0]["clip_seconds"]), ([], 2))
            subs.assert_not_called()
            ai.assert_not_awaited()
            ocr.assert_not_awaited()

    async def test_bili_http_replay_with_real_decoder_and_time_links(self):
        def serve(req):
            if req.url.path == "/x/web-interface/view":
                return httpx.Response(200, json={"code": 0, "data": {"title": "测试", "cid": 1, "duration": 16}})
            if req.url.path == "/x/player/v2":
                return httpx.Response(200, json={"data": {"view_points": [
                    {"from": r["start_sec"], "to": r["end_sec"], "content": r["text"]} for r in ROWS]}})
            if req.url.path == "/x/player/playurl":
                return httpx.Response(200, json={"data": {"dash": {"video": [
                    {"height": 360, "bandwidth": 1, "baseUrl": "https://test.bilivideo.com/video"}]}}})
            self.assertEqual(req.url.host, "test.bilivideo.com")
            return httpx.Response(200, content=self.data)

        async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
            with (patch("clip_store.store_available", return_value=False),
                  patch("video_render._extractor_streams", AsyncMock(return_value=[]))):
                result = await analyze_instruction_video(client, LINK, PICK, [])
        self.assertEqual(result["status"], "PASS")
        self.assertEqual([s["timestamp_url"] for s in result["steps"]], [LINK + "?t=4", LINK + "?t=12"])
        self.assertEqual([s for s, _, _ in result["clips"]], [4, 12])
