import json
from pathlib import Path
import tempfile
import unittest

from video_local import read_subtitles


class LocalSubtitles(unittest.TestCase):
    def test_subtitle_interchange_formats(self):
        formats = {
            "clip.srt": "1\n00:00:04,500 --> 00:00:06,000\n屈膝\n",
            "clip.vtt": "WEBVTT\n\n00:00:04.500 --> 00:00:06.000\n屈膝\n",
            "clip.ass": "[Script Info]\nScriptType: v4.00+\n[Events]\n"
                        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
                        "Dialogue: 0,0:00:04.50,0:00:06.00,Default,,0,0,0,,屈膝\n",
            "task_transcript.json": json.dumps({"language": "zh", "full_text": "屈膝",
                "segments": [{"start": 4.5, "end": 6, "text": "屈膝"}, {"text": "no position"}]}),
        }
        with tempfile.TemporaryDirectory() as folder:
            for name, body in formats.items():
                with self.subTest(name=name):
                    source = Path(folder, name)
                    source.write_text(body, encoding="utf-8-sig")
                    self.assertEqual(read_subtitles(source), [{"start_sec": 4.5, "end_sec": 6.0, "text": "屈膝"}])

    def test_untimed_summary_cannot_become_evidence(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder, "summary.json")
            path.write_text('{"full_text":"summary only"}')
            with self.assertRaisesRegex(ValueError, "segments"):
                read_subtitles(path)
