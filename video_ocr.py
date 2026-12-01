"""Read burned-in captions in a local video. All reported times are sampled observations."""
import logging
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from config import env

log = logging.getLogger("clipper")
ORDINAL = re.compile(r"(?:第[一二三四五六七八九十两\d]{1,3}(?:个|套|种)?(?:动作|步骤|步|式)|(?:动作|步骤)[一二三四五六七八九十\d])")
# The second scan spends its budget around observed step announcements.
MAX_SCANNED_ROWS = 224
PAGE_ROWS = 12
ROW_HEIGHT = 68
WIDTH = 930


def _ocr_page(items, scratch: Path, deadline: float) -> list[tuple[int, str]]:
    from PIL import Image

    page = Image.new("L", (WIDTH, len(items) * ROW_HEIGHT), 255)
    for i, (_, file) in enumerate(items):
        with Image.open(file) as band:
            # Most embedded captions use a white fill and dark outline.
            mask = band.convert("L").resize((WIDTH - 32, 43)).point(lambda x: 0 if x >= 208 else 255)
            page.paste(mask, (16, i * ROW_HEIGHT + 12))
    sheet = scratch / "batch.png"
    page.save(sheet)
    proc = subprocess.run(["tesseract", str(sheet), "stdout", "-l", "chi_sim", "--psm", "6", "-c", "tessedit_create_tsv=1"],
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          timeout=max(0.1, deadline - time.monotonic()),
                          env={**os.environ, "OMP_THREAD_LIMIT": "1"})
    if proc.returncode:
        raise RuntimeError("Tesseract could not read captions with chi_sim")
    rows = [[] for _ in items]
    for line in proc.stdout.decode("utf-8", errors="replace").splitlines()[1:]:
        parts = line.split("\t", 11)
        if len(parts) != 12 or parts[0] != "5" or float(parts[10]) < 12:
            continue
        y = (int(parts[7]) + int(parts[9]) // 2) // ROW_HEIGHT
        if 0 <= y < len(rows):
            rows[y].append(parts[11].strip())
    return [(t, re.sub(r"(?<=[\u3400-\u9fff])\s+(?=[\u3400-\u9fff])", "", " ".join(words)).strip())
            for (t, _), words in zip(items, rows) if words]


def read_screen_text(path: Path, duration: float) -> list[dict]:
    """Digitize a bounded sample of lower-screen Chinese captions without any network call."""
    if env("VIDEO_OCR_ENABLED", "true").lower() in {"0", "off", "false"}:
        return []
    if not (0 < duration <= 1800 and shutil.which("ffmpeg")):
        return []
    read_page = _ocr_page if shutil.which("tesseract") else None
    if env("VIDEO_OCR_ENGINE", "tesseract").strip().lower() == "rapidocr":
        from video_rapidocr import select_reader
        read_page = select_reader(read_page)
    if read_page is None:
        return []
    stride = max(1, math.ceil(duration / 450))
    deadline = time.monotonic() + 28
    observations = {}
    try:
        with tempfile.TemporaryDirectory(prefix="clipper-ocr-") as directory:
            scratch = Path(directory)
            pattern = scratch / "%04d.pgm"
            vf = (f"fps=1/{stride}:start_time=0:round=up,"
                  "crop=iw*0.88:ih*0.082:iw*0.06:ih*0.90,scale=840:43,format=gray")
            subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-threads", "1",
                            "-protocol_whitelist", "file,pipe", "-i", str(path.resolve()),
                            "-an", "-sn", "-dn", "-t", str(math.ceil(duration)), "-vf", vf,
                            "-threads", "1", "-frames:v", "450", str(pattern)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True,
                           timeout=min(12, max(.1, deadline - time.monotonic())))
            items = [(i * stride, p) for i, p in enumerate(sorted(scratch.glob("*.pgm")))]
            hop = max(1, math.ceil(len(items) / 84))
            coarse = items[::hop]

            def scan(batch):
                for i in range(0, len(batch), PAGE_ROWS):
                    if time.monotonic() >= deadline:
                        break
                    observations.update(read_page(batch[i:i + PAGE_ROWS], scratch, deadline))

            scan(coarse)
            anchors = [t for t, value in observations.items() if ORDINAL.search(value)]
            if anchors and hop > 1:
                visited = {t for t, _ in coarse}
                nearby = sorted((min(abs(t - a) for a in anchors), t, p) for t, p in items if t not in visited)
                refined = [(t, p) for delta, t, p in nearby[:MAX_SCANNED_ROWS - len(coarse)] if delta <= 75]
                scan(sorted(refined))
    except (ImportError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
        log.info("Local caption OCR ended (%s), retaining %d observations", type(exc).__name__, len(observations))
    rows = []
    for t, value in sorted(observations.items()):
        if len(value) < 2:
            continue
        row = {"start_sec": t, "end_sec": min(duration, t + stride), "text": value}
        # A posture followed by an actual movement can introduce an unnumbered exercise.
        # Repeated near-identical captions on adjacent frames corroborate the OCR reading.
        posture = re.search(r"(?:坐姿|站姿|跪姿|俯卧|仰卧|侧卧)(?:保持|抬|屈|伸|收|转|拉|蹲)", value)
        adjacent = [observations.get(t + stride, ""), observations.get(t - stride, "")]
        if posture and any(posture[0] in neighbor for neighbor in adjacent):
            row["kind"] = "action_title"
        rows.append(row)
    return rows
