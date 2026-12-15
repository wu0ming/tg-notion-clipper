import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from video_evidence import select_steps
from video_pipeline import analyze_local_instruction_video, expand_video_short_link
from video_render import VideoLimits, download_source, inspect_local, render_steps


class EvidenceTests(unittest.TestCase):
    def test_select_only_target_and_preserve_missing_status(self):
        rows = [{"start_sec": 1, "text": "准备步骤"}, {"start_sec": 22, "text": "第二个动作抬腿"}]
        self.assertEqual(select_steps("只截取「抬腿」动作", rows, [], 30, 3).steps[0]["start_sec"], 22)
        self.assertFalse(select_steps("截取「深蹲」动作", rows, [], 30, 3).steps)
        self.assertIn("找到 1 项", select_steps("归档四个动作", rows, [], 30, 4).note)

    def test_exact_motion_with_function_words_and_caution_only_mention(self):
        rows = [{"start_sec": 2, "text": "不要做脚尖外旋"}, {"start_sec": 4, "text": "然后脚尖做一个外旋"}]
        action = select_steps("归档「脚尖外旋」的动作示范", rows, [], 20, 4)
        self.assertEqual([s["start_sec"] for s in action.steps], [4])
        mention = select_steps("截取提到「脚尖外旋」的动作", rows[:1], [], 20, 4)
        self.assertEqual([s["start_sec"] for s in mention.steps], [2])

    def test_title_can_scope_numbered_group_but_cannot_supply_locations(self):
        rows = [{"start_sec": 10, "text": "第一个动作"}, {"start_sec": 11, "text": "向后抬腿"},
                {"start_sec": 18, "text": "坐姿保持双脚悬空", "kind": "action_title"}]
        query = "整理针对膝盖弹响的两个关键动作，附截图和短视频"
        kwargs = {"source_title": "膝盖弹响，两个动作", "caption_source": "画面文字（OCR）"}
        found = select_steps(query, rows, [], 25, 4, **kwargs)
        self.assertEqual([r["start_sec"] for r in found.steps], [10, 18])
        self.assertEqual(found.steps[0]["preview_sec"], 12)
        self.assertIsNone(found.steps[0]["end_sec"])
        self.assertTrue(all("主题来自原片标题" in r["explanation"] for r in found.steps))
        self.assertFalse(select_steps(query, [], [], 25, 4, **kwargs).steps)
        self.assertFalse(select_steps("截取膝盖弹响相关动作", rows, [], 25, 4, **kwargs).steps)

    def test_ranges_deduplicated_clamped_and_invalid_reported(self):
        found = select_steps("截图 00:09–00:30，00:09，00:31", [], [], 20, 2)
        self.assertEqual([(s["start_sec"], s["end_sec"]) for s in found.steps], [(9, 20)])
        self.assertIn("无效", found.note)

    def test_multiple_parts_and_helpful_ocr_mentions(self):
        rows = [{"start_sec": 1, "text": "比如表现为坐姿屈膝"}, {"start_sec": 15, "text": "第一个动作"},
                {"start_sec": 16, "text": "点击操作按钮"}, {"start_sec": 17, "text": "站姿抬起", "kind": "action_title"},
                {"start_sec": 20, "text": "第二个动作"}]
        found = select_steps("归档两个动作", rows, [], 40, 4, caption_source="画面文字（OCR）")
        self.assertEqual([s["start_sec"] for s in found.steps], [15, 20])
        self.assertIn("点击操作按钮", found.steps[0]["explanation"])

    def test_real_bounded_frames_and_four_second_silent_clip(self):
        if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
            self.skipTest("ffmpeg/ffprobe are not installed")
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.mp4"
            subprocess.run(["ffmpeg", "-v", "error", "-threads", "1", "-filter_threads", "1",
                            "-f", "lavfi", "-i", "testsrc2=duration=8:size=128x96:rate=8",
                            "-c:v", "libx264", "-threads", "1", str(source)], check=True)
            self.assertEqual(inspect_local(source)[0], 8)
            rows = [{"start_sec": 1, "end_sec": None, "preview_sec": 4, "preview_limit_sec": 8}]
            frames, clips, note = render_steps(source, rows, "clips", VideoLimits())
            self.assertEqual(note, "")
            # The clip now starts with the action (entry movement included) and runs to its bound.
            self.assertEqual((frames[0][0], clips[0][0]), (4, 1))
            self.assertTrue(frames[0][1].startswith(b"\xff\xd8"))
            out = Path(directory) / "clip.mp4"
            out.write_bytes(clips[0][1])
            probe = json.loads(subprocess.check_output(["ffprobe", "-v", "error", "-show_streams", "-show_format",
                                                       "-of", "json", str(out)]))
            self.assertEqual([s["codec_type"] for s in probe["streams"]], ["video"])
            self.assertEqual(float(probe["format"]["duration"]), 7)

    def test_invalid_config_is_bounded(self):
        with patch.dict(os.environ, {"VIDEO_MAX_KEYFRAMES": "1000", "VIDEO_DOWNLOAD_MAX_MB": "oops",
                                     "VIDEO_CLIP_SECONDS": "-2"}):
            limits = VideoLimits.from_env()
            self.assertEqual((limits.max_steps, limits.clip_seconds, limits.media_bytes), (8, 1, 16*1024*1024))


class TransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_short_link_accepts_canonical_bv_and_rejects_offsite_hop(self):
        async def run(target):
            requests = []
            def serve(req):
                requests.append(str(req.url))
                return httpx.Response(302, headers={"location": target})
            async with httpx.AsyncClient(transport=httpx.MockTransport(serve), follow_redirects=True) as client:
                result = await expand_video_short_link(client, "https://bili2233.cn/clip")
            self.assertEqual(len(requests), 1)
            return result
        self.assertEqual(await run("https://www.bilibili.com/video/BVabc?p=2&share_source=x"),
                         "https://www.bilibili.com/video/BVabc?p=2")
        self.assertFalse(await run("https://not-bilibili.example/clip"))

    async def test_timestamp_only_accepts_oversized_original_without_downloading(self):
        with patch.dict(os.environ, {"VIDEO_ARCHIVE_MEDIA": "timestamps"}):
            result = await analyze_local_instruction_video(b"", "my.mp4", 45, "截图 00:21 到 00:27", [])
        self.assertEqual(result["status"], "PASS")
        self.assertEqual(result["steps"][0]["start_sec"], 21)

    async def test_official_mirror_fallback_and_strict_media_cap(self):
        from video_render import _cdn_url
        self.assertTrue(_cdn_url("https://upos-example.akamaized.net/media", "Bilibili"))
        self.assertFalse(_cdn_url("https://unrelated.akamaized.net/media", "Bilibili"))
        cdn = "https://test.bilivideo.com/low"
        mirror = "https://upos-example.akamaized.net/low"
        def transport(req):
            if req.url.path == "/x/player/playurl":
                return httpx.Response(200, json={"data":{"dash":{"video":[
                    {"height":360,"bandwidth":2,"baseUrl":cdn,"backupUrl":[mirror]}]}}})
            if str(req.url) == cdn:
                return httpx.Response(403)
            return httpx.Response(200, content=b"some video")
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp)/"media"
            async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as c:
                with patch("video_render._extractor_streams", AsyncMock(return_value=[])):
                    url = "https://www.bilibili.com/video/BVabc"
                    self.assertIn("预算", await download_source(c,url,"Bilibili",dest,VideoLimits(media_bytes=4),cid=33))
                    self.assertEqual(await download_source(c,url,"Bilibili",dest,VideoLimits(media_bytes=20),cid=33), "")
                    self.assertEqual(dest.read_bytes(), b"some video")

    async def test_overseas_mirror_needs_bounded_range_chunks(self):
        # Replays what upos-hz-mirrorakam / upos-sz-mirrorcosov answered from Cloud Run us-central1:
        # a plain or open-ended GET is refused, a bounded Range request is served as 206.
        body = bytes(range(256)) * 40
        seen = []
        def transport(req):
            if req.url.path == "/x/player/playurl":
                return httpx.Response(200, json={"data": {"dash": {"video": [
                    {"height": 360, "bandwidth": 1, "baseUrl": "https://upos-hz-mirrorakam.akamaized.net/v.m4s"}]}}})
            rng = req.headers.get("range", "")
            seen.append(rng)
            start, _, end = rng.removeprefix("bytes=").partition("-")
            if not rng or not end:
                return httpx.Response(403)
            start, end = int(start), min(int(end), len(body) - 1)
            return httpx.Response(206, content=body[start:end + 1],
                                  headers={"Content-Range": f"bytes {start}-{end}/{len(body)}"})
        with tempfile.TemporaryDirectory() as tmp, patch("video_render._CHUNK_BYTES", 4096):
            dest = Path(tmp) / "media"
            async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as c:
                with patch("video_render._extractor_streams", AsyncMock(return_value=[])):
                    url = "https://www.bilibili.com/video/BVabc"
                    self.assertEqual(await download_source(c, url, "Bilibili", dest, VideoLimits(media_bytes=1 << 20), cid=33), "")
                    self.assertEqual(dest.read_bytes(), body)
                    self.assertEqual(seen, ["bytes=0-4095", "bytes=4096-8191", "bytes=8192-12287"])
                    self.assertIn("预算", await download_source(c, url, "Bilibili", dest, VideoLimits(media_bytes=5000), cid=33))

    async def test_mirror_rejecting_range_falls_back_to_plain_get(self):
        def transport(req):
            if req.url.path == "/x/player/playurl":
                return httpx.Response(200, json={"data": {"dash": {"video": [
                    {"height": 360, "bandwidth": 1, "baseUrl": "https://test.bilivideo.com/low"}]}}})
            return httpx.Response(416) if req.headers.get("range") else httpx.Response(200, content=b"whole file")
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "media"
            async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as c:
                with patch("video_render._extractor_streams", AsyncMock(return_value=[])):
                    self.assertEqual(await download_source(c, "https://www.bilibili.com/video/BVabc", "Bilibili", dest,
                                                           VideoLimits(media_bytes=100), cid=33), "")
            self.assertEqual(dest.read_bytes(), b"whole file")

    async def test_prefers_h264_and_falls_back_to_smaller_track_over_budget(self):
        sizes = {"/avc.m4s": b"a" * 30, "/hevc.m4s": b"h" * 12}
        def transport(req):
            if req.url.path == "/x/player/playurl":
                return httpx.Response(200, json={"data": {"dash": {"video": [
                    {"height": 360, "bandwidth": 150, "codecs": "hev1.1.6.L120.90", "baseUrl": "https://a.bilivideo.com/hevc.m4s"},
                    {"height": 360, "bandwidth": 210, "codecs": "avc1.64001E", "baseUrl": "https://a.bilivideo.com/avc.m4s"},
                    {"height": 480, "bandwidth": 300, "codecs": "avc1.64001F", "baseUrl": "https://a.bilivideo.com/480.m4s"}]}}})
            return httpx.Response(200, content=sizes.get(req.url.path, b"x" * 99))
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "media"
            async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as c:
                with patch("video_render._extractor_streams", AsyncMock(return_value=[])):
                    url = "https://www.bilibili.com/video/BVabc"
                    self.assertEqual(await download_source(c, url, "Bilibili", dest, VideoLimits(media_bytes=64), cid=33), "")
                    self.assertEqual(dest.read_bytes(), sizes["/avc.m4s"])
                    self.assertEqual(await download_source(c, url, "Bilibili", dest, VideoLimits(media_bytes=20), cid=33), "")
                    self.assertEqual(dest.read_bytes(), sizes["/hevc.m4s"])
                    self.assertIn("预算", await download_source(c, url, "Bilibili", dest, VideoLimits(media_bytes=8), cid=33))

    async def test_bilibili_api_412_retries_once_with_visitor_cookie(self):
        import video_render
        calls = []
        def transport(req):
            calls.append((req.url.path, req.headers.get("cookie", "")))
            if req.url.path == "/x/frontend/finger/spi":
                return httpx.Response(200, json={"code": 0, "data": {"b_3": "B3", "b_4": "B4"}})
            if "buvid3=B3" in req.headers.get("cookie", ""):
                return httpx.Response(200, json={"code": 0, "data": {"title": "ok"}})
            return httpx.Response(412, text="risk control")
        with patch.dict(video_render._BILI_COOKIE, clear=True):
            async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as c:
                res = await video_render.bilibili_get(c, "https://api.bilibili.com/x/web-interface/view", params={"bvid": "BVabc"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual([p for p, _ in calls], ["/x/web-interface/view", "/x/frontend/finger/spi", "/x/web-interface/view"])


if __name__ == "__main__":
    unittest.main()
