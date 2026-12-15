"""#31: repeated OCR titles must not cut actions short, and requested outputs must be real."""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from PIL import Image  # noqa: E402

from video_evidence import action_boundaries, select_steps  # noqa: E402
from video_pipeline import _package  # noqa: E402
from video_render import VideoLimits, clip_window, media_mode, media_outputs, media_seconds, render_steps  # noqa: E402

QUERY = "整理视频里的四个动作，附上每个动作的名称、演示时间和可直接播放的短片。"
OCR = "画面文字（OCR）"


def issue_rows():
    """The synthetic OCR sequence from issue #31: titles at 198, 212 and 231 are sampled twice."""
    rows = []
    for t, text in [(185, "第一个动作"), (186, "我们双手扶住墙"), (187, "然后向后抬起"),
                    (192, "尽可能的把腿往上举"), (198, "第二个动作"),
                    (212, "坐姿保持双脚悬空"), (231, "第四个动作宽距的蹲起")]:
        for at in ([t, t + 1] if t in (198, 212, 231) else [t]):
            row = {"start_sec": at, "end_sec": at + 1, "text": text}
            if t == 212:
                row["kind"] = "action_title"
            rows.append(row)
    return rows


class BoundaryTests(unittest.TestCase):
    def test_repeated_titles_do_not_cut_the_action(self):
        sel = select_steps(QUERY, issue_rows(), [], 248, 4, caption_source=OCR, source_title="四个动作")
        self.assertEqual([s["start_sec"] for s in sel.steps], [185, 198, 212, 231])
        self.assertEqual([s["preview_limit_sec"] for s in sel.steps], [198, 212, 231, 248])

    def test_only_second_action_is_still_bounded_by_the_third(self):
        rows = [{"start_sec": 10, "text": "第一个动作"}, {"start_sec": 20, "text": "第二个动作"},
                {"start_sec": 21, "text": "第二个动作"}, {"start_sec": 30, "text": "第三个动作"}]
        step = select_steps("只要第二个动作的短片", rows, [], 60, 4, caption_source=OCR).steps[0]
        self.assertEqual((step["start_sec"], step["preview_limit_sec"]), (20, 30))

    def test_different_numbers_one_second_apart_stay_separate(self):
        self.assertEqual(action_boundaries([(10, ("ordinal", 1)), (11, ("ordinal", 2)), (11, ("ordinal", 2))]), {10, 11})

    def test_ocr_jitter_and_title_after_number_are_one_action(self):
        rows = [(231, ("ordinal", 4)), (232, ("ordinal", 4)),                 # "第四个动作宽距的蹲起" / misread "…的起"
                (212, ("title", "坐姿保持双脚悬空")), (213, ("title", "坐姿保持双脚悬")),
                (240, ("ordinal", 5)), (241, ("title", "站姿提踵"))]           # posture title right after its number
        self.assertEqual(action_boundaries(rows), {212, 231, 240})

    def test_subtitle_end_time_does_not_end_the_action(self):
        rows = [{"start_sec": 5, "end_sec": 6, "text": "第一个动作"}, {"start_sec": 20, "end_sec": 21, "text": "第二个动作"}]
        step = select_steps("第一个动作短片", rows, [], 40, 4).steps[0]
        self.assertIsNone(step["end_sec"])
        self.assertEqual(step["evidence_end_sec"], 6)
        self.assertEqual(clip_window(step, VideoLimits())[1:3], (5, 8))


class WindowTests(unittest.TestCase):
    def test_window_starts_at_the_action_and_slides_earlier_near_the_end(self):
        limits = VideoLimits()
        self.assertEqual(clip_window({"start_sec": 185, "preview_limit_sec": 198}, limits)[1:], (185, 8, False))
        tail = {"start_sec": 240, "preview_sec": 245, "preview_limit_sec": 248}
        self.assertEqual(clip_window(tail, limits)[1:3], (240, 8))
        late_cue = {"start_sec": 100, "preview_sec": 111, "preview_limit_sec": 130}
        self.assertEqual(clip_window(late_cue, limits)[1:3], (109, 8))  # what follows the cue is the demo
        near_end = {"start_sec": 100, "preview_sec": 111, "preview_limit_sec": 114}
        self.assertEqual(clip_window(near_end, limits)[1:3], (106, 8))   # never past the next action

    def test_explicit_short_span_is_kept(self):
        step = select_steps("/video 00:03-00:04 短片", [], [], 20, 4).steps[0]
        self.assertEqual(clip_window(step, VideoLimits())[1:], (3, 1, True))

    def test_combined_output_requests(self):
        with patch.dict(os.environ, {"VIDEO_ARCHIVE_MEDIA": "auto"}):
            cases = {"四个动作，动图+视频": {"gif", "mp4"}, "动图+MP4": {"gif", "mp4"}, "GIF 和 MP4": {"gif", "mp4"},
                     "只要动作分解图": {"sheet"}, QUERY: {"sheet", "mp4"}, "附截图和短片": {"frame", "mp4"},
                     "短片，不要分解图": {"mp4"}, "不要动图，要短片和分解图": {"sheet", "mp4"}, "截图和GIF": {"frame", "gif"}}
            for note, expected in cases.items():
                self.assertEqual(set(media_outputs(media_mode(note))), expected, note)


@unittest.skipUnless(shutil.which("ffmpeg"), "requires FFmpeg")
class RenderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.video = Path(cls.tmp.name) / "pattern.mp4"
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc2=duration=248:size=160x90:rate=8",
                        "-c:v", "libx264", "-preset", "ultrafast", "-threads", "1", "-y", str(cls.video)], check=True)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def durations(self, clips):
        out = []
        for _, data, _ in clips:
            path = Path(self.tmp.name) / "probe.mp4"
            path.write_bytes(data)
            out.append(round(media_seconds(path)))
        return out

    def test_issue_repro_gives_full_length_clips_and_pass(self):
        sel = select_steps(QUERY, issue_rows(), [], 248, 4, caption_source=OCR, source_title="四个动作")
        frames, clips, warning = render_steps(self.video, sel.steps, media_mode(QUERY), VideoLimits())
        self.assertEqual(warning, "")
        self.assertEqual(self.durations(clips), [8, 8, 8, 8])
        for s in sel.steps:
            self.assertLessEqual(s["clip_sec"] + s["clip_seconds"], s["preview_limit_sec"])
            self.assertNotIn("media_issue", s)
        self.assertEqual(len(frames), 4)  # one 2x2 breakdown sheet per action
        self.assertEqual(Image.open(BytesIO(frames[0][1])).size, (320, 180))

    def test_gif_and_mp4_for_the_same_action(self):
        steps = [{"start_sec": 20, "preview_limit_sec": 30, "evidence_source": OCR, "title": "第一个动作"}]
        frames, clips, warning = render_steps(self.video, steps, media_mode("动图+视频"), VideoLimits())
        self.assertEqual((warning, frames), ("", []))
        self.assertEqual(sorted(mime for _, _, mime in clips), ["image/gif", "video/mp4"])
        step = steps[0]
        gif = Image.open(BytesIO(clips[step["gif_index"]][1]))
        self.assertGreater(gif.n_frames, 30)
        self.assertEqual((step["clip_sec"], step["gif_sec"]), (20, 20))

    def test_gif_does_not_decode_the_rest_of_the_source(self):
        # palettegen waits for end of stream; with an output-side -t that was the end of the
        # 248 s source, which made the last GIF of a long video miss the render time limit.
        import time
        steps = [{"start_sec": 10, "preview_limit_sec": 18, "evidence_source": OCR, "title": "第一个动作"}]
        began = time.monotonic()
        _, clips, warning = render_steps(self.video, steps, "gif_only", VideoLimits())
        self.assertEqual((warning, len(clips)), ("", 1))
        self.assertLess(time.monotonic() - began, 5)

    def test_too_short_action_is_reported(self):
        steps = [{"start_sec": 10, "preview_limit_sec": 11, "evidence_source": OCR, "title": "第一个动作"},
                 {"start_sec": 11, "preview_limit_sec": 30, "evidence_source": OCR, "title": "第二个动作"}]
        _, clips, _ = render_steps(self.video, steps, "clip_only", VideoLimits())
        self.assertEqual(self.durations(clips), [1, 8])
        self.assertIn("1 秒", steps[0]["media_issue"])
        self.assertNotIn("media_issue", steps[1])

    def test_partial_status_names_the_incomplete_action(self):
        from types import SimpleNamespace
        steps = [{"start_sec": 10, "title": "a", "explanation": "", "media_issue": "动作区间仅 1 秒，示范可能不完整"},
                 {"start_sec": 20, "title": "b", "explanation": "", "clip_index": 0, "clip_mime": "video/mp4"}]
        asset = SimpleNamespace(url="", title="t", note="", access_status="PASS")
        out = _package(asset, SimpleNamespace(steps=steps, note=""), [{"name": "健身"}], QUERY, [], [], "")
        self.assertEqual(out["status"], "PARTIAL")
        self.assertIn("完整示范 1/2：第 1 项动作区间仅 1 秒", out["note"])


if __name__ == "__main__":
    unittest.main()
