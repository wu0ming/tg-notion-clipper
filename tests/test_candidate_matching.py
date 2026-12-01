import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import candidate_matching as matcher
import video_local


class CandidateMatching(unittest.TestCase):
    def test_similar_opposite_or_negative_motion_is_not_a_candidate(self):
        confusing = [
            ("大腿内侧拉伸", "大腿外侧拉伸"),
            ("仰卧抬腿", "不要做仰卧抬腿"),
            ("坐姿双脚悬空", "坐姿单脚悬空"),
            ("脚尖向外旋转", "脚尖向内旋转"),
            ("肩外旋", "脚尖外旋"),
        ]
        for query, quote in confusing:
            with self.subTest(query=query):
                row = {"text": quote, "source": "字幕", "start_sec": 1}
                self.assertEqual(matcher.rank_for_review(query, [row], [0.99]), [])

    def test_candidates_keep_source_quote_and_ignore_weak_or_duplicate_matches(self):
        rows = [{"text": text, "source": "OCR", "start_sec": sec} for sec, text in (
            (212, "坐姿保持双脚悬空"), (213, "坐姿保持双脚悬空"), (215, "坐着稳住膝盖"), (250, "手脚悬空"),
        )]
        result = matcher.rank_for_review("坐着让双脚悬在空中", rows, [0.81, 0.80, 0.77, 0.59])
        self.assertEqual([(c["start_sec"], c["quote"], c["status"]) for c in result],
                         [(212, "坐姿保持双脚悬空", "待人工核对")])

    def test_exact_time_and_no_evidence_never_load_model(self):
        with patch.object(matcher, "_scores", side_effect=AssertionError):
            for request in ("请归档四个动作", "99:99", "04:10–04:20", "扶墙"):
                self.assertEqual(matcher.find_candidates(Path("."), request, [], [], "OCR", 200), [])

    def test_cli_separates_candidates_from_confirmed_steps_and_media(self):
        result = [{"start_sec": 212, "source": "用户提供的字幕", "quote": "坐姿保持双脚悬空",
                   "similarity": 0.8, "status": "待人工核对"}]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            video = root / "input.mp4"
            video.touch()
            srt = root / "input.srt"
            srt.write_text("1\n00:03:32,000 --> 00:03:33,000\n坐姿保持双脚悬空\n", encoding="utf-8")
            out = root / "out"
            argv = ["video_local.py", str(video), "--out", str(out), "--request", "归档「坐着让双脚悬在空中」",
                    "--subtitles", str(srt), "--mode", "clips", "--semantic-model", str(root)]
            with (patch("sys.argv", argv), patch.object(video_local, "inspect_local", return_value=(404, [])),
                  patch.object(matcher, "find_candidates", return_value=result), patch("builtins.print")):
                video_local.main()
            read = lambda name: json.loads((out / name).read_text(encoding="utf-8"))
            self.assertEqual(read("candidates.json")["candidates"], result)
            self.assertEqual(read("evidence.json")["steps"], [])
            self.assertFalse(list(out.glob("*.mp4")) + list(out.glob("*.jpg")))
            self.assertIn("待人工核对", (out / "archive.md").read_text(encoding="utf-8"))

    @unittest.skipUnless(os.environ.get("CLIPPER_TEST_BGE_DIR"), "本机未指定 BGE 模型目录")
    def test_pinned_local_model_recalls_spoken_variant(self):
        rows = [{"start_sec": t, "text": s} for t, s in (
            (186, "我们双手扶住墙"), (201, "然后抬起你弹响一侧的腿"), (212, "坐姿保持双脚悬空"),
            (240, "脚冲外做蹲起"),
        )]
        hits = matcher.find_candidates(Path(os.environ["CLIPPER_TEST_BGE_DIR"]), "归档「坐着让双脚悬在空中」",
                                       rows, [], "OCR", 404)
        self.assertGreater(len(hits), 0)
        self.assertEqual(hits[0]["start_sec"], 212)
