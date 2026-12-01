import subprocess
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import video_rapidocr


class RapidOcrReaderTest(unittest.TestCase):
    def setUp(self):
        self.now = time.monotonic()
        self.items = [(3, Path("one.pgm")), (4, Path("two.pgm"))]
        self.fallback = Mock(return_value=[(3, "旧引擎")])

    def reader(self):
        with patch("video_rapidocr.importlib.util.find_spec", return_value=object()):
            return video_rapidocr.select_reader(self.fallback)

    def test_optional_package_missing_keeps_existing_reader(self):
        with patch("video_rapidocr.importlib.util.find_spec", return_value=None):
            self.assertIs(video_rapidocr.select_reader(self.fallback), self.fallback)
            self.assertIsNone(video_rapidocr.select_reader(None))

    def test_recognized_text_stays_with_its_sample_time(self):
        worker = subprocess.CompletedProcess([], 0, b'["", "movement"]')
        with patch("video_rapidocr.subprocess.run", return_value=worker) as run:
            result = self.reader()(self.items, Path("."), self.now + 3)
        self.assertEqual(result, [(4, "movement")])
        self.assertLessEqual(run.call_args.kwargs["timeout"], 3)
        self.assertEqual(run.call_args.kwargs["env"]["OMP_NUM_THREADS"], "1")
        self.fallback.assert_not_called()

    def test_broken_optional_dependency_uses_fallback_for_remaining_pages(self):
        worker = subprocess.CompletedProcess([], video_rapidocr.PACKAGE_UNAVAILABLE, b"")
        reader = self.reader()
        with patch("video_rapidocr.subprocess.run", return_value=worker) as run:
            reader(self.items, Path("."), self.now + 3)
            result = reader(self.items, Path("."), self.now + 3)
        self.assertEqual(result, [(3, "旧引擎")])
        self.assertEqual(self.fallback.call_count, 2)
        self.assertEqual(run.call_count, 1)

    def test_malformed_output_falls_back_without_losing_the_page(self):
        worker = subprocess.CompletedProcess([], 0, b"invalid worker response")
        with patch("video_rapidocr.subprocess.run", return_value=worker):
            result = self.reader()(self.items, Path("."), self.now + 3)
        self.assertEqual(result, [(3, "旧引擎")])

    def test_deadline_prevents_starting_a_new_native_process(self):
        with patch("video_rapidocr.subprocess.run") as run:
            self.assertEqual(self.reader()(self.items, Path("."), self.now - 1), [])
        run.assert_not_called()
        self.fallback.assert_not_called()

    def test_oversize_batch_is_rejected_before_native_processing(self):
        with patch("video_rapidocr.subprocess.run") as run:
            with self.assertRaises(ValueError):
                self.reader()(self.items * video_rapidocr.MAX_PAGE, Path("."), self.now + 3)
        run.assert_not_called()
