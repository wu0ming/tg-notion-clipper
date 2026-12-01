"""Optional offline PP-OCRv4 recognizer for the caption bands sampled by video_ocr."""
from __future__ import annotations

import importlib.util
import json
import logging
import os
import subprocess
import sys
import time
from pathlib import Path

log = logging.getLogger("clipper")
PACKAGE_UNAVAILABLE = 69
# The shared sampler currently feeds batches of 12 small PGM crops.
MAX_PAGE = 16
MAX_BAND_BYTES = 64 * 1024


def select_reader(fallback):
    """Choose a reader once per video. A broken optional install can still use Tesseract."""
    if importlib.util.find_spec("rapidocr_onnxruntime") is None:
        return fallback

    available = True

    def read_page(items, scratch, deadline):
        nonlocal available
        if available:
            paths = [str(path) for _, path in items]
            if len(paths) > MAX_PAGE:
                raise ValueError("RapidOCR caption batch exceeds its frame budget")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return []
            # Process isolation lets us enforce the same wall-clock deadline during native inference.
            process = subprocess.run(
                [sys.executable, str(Path(__file__).resolve()), *paths],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                env={**os.environ, "OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1"},
                timeout=remaining, check=False,
            )
            if process.returncode == 0:
                try:
                    texts = json.loads(process.stdout)
                except (ValueError, UnicodeError):
                    texts = None
                if (isinstance(texts, list) and len(texts) == len(items)
                        and all(isinstance(text, str) for text in texts)):
                    return [(t, text) for (t, _), text in zip(items, texts) if text]
            available = False
            log.info("Optional RapidOCR worker returned an unusable batch (status %d)", process.returncode)
        if fallback and time.monotonic() < deadline:
            return fallback(items, scratch, deadline)
        return []

    return read_page


def recognize(paths):
    import cv2
    import numpy as np
    from rapidocr_onnxruntime import RapidOCR

    cv2.setNumThreads(1)
    # The pinned distribution carries its Chinese ONNX models. No download or API is needed.
    engine = RapidOCR(intra_op_num_threads=1, inter_op_num_threads=1)
    result = []
    for name in paths:
        band = Path(name)
        if band.suffix != ".pgm" or not 0 < band.stat().st_size <= MAX_BAND_BYTES:
            raise ValueError("Invalid stored caption band")
        image = cv2.imdecode(np.frombuffer(band.read_bytes(), np.uint8), cv2.IMREAD_GRAYSCALE)
        if image is None or image.shape != (43, 840):
            raise ValueError("Unexpected caption band dimensions")
        # Trim the empty sides of a white subtitle line before single-line recognition.
        columns = np.flatnonzero((image > 214).sum(axis=0) >= 3)
        text = ""
        if len(columns) >= 4:
            left = max(0, int(columns[0]) - 3)
            right = min(image.shape[1], int(columns[-1]) + 4)
            if right - left >= 12:
                crop = cv2.cvtColor(image[:, left:right], cv2.COLOR_GRAY2BGR)
                lines, _ = engine(crop, use_det=False, use_cls=False)
                if lines and lines[0][1] >= 0.78:
                    text = str(lines[0][0]).strip()[:300]
        result.append(text)
    return result


if __name__ == "__main__":
    paths = sys.argv[1:]
    if not 0 < len(paths) <= MAX_PAGE:
        raise SystemExit(2)
    try:
        output = recognize(paths)
    except (ImportError, OSError):
        raise SystemExit(PACKAGE_UNAVAILABLE)
    print(json.dumps(output))
