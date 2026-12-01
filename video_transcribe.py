"""Optional offline speech recognition. The base container never downloads model weights."""
from pathlib import Path
from config import env


def transcribe(path: Path, *, model_path: Path | None = None, device: str | None = None) -> list[dict]:
    location = str(model_path) if model_path is not None else env("VIDEO_ASR_MODEL")
    if not location:
        return []
    if not Path(location).is_dir():
        raise ValueError("VIDEO_ASR_MODEL must point to an installed faster-whisper model directory")
    from faster_whisper import WhisperModel

    device = device or env("VIDEO_ASR_DEVICE") or "cpu"
    if device not in {"cpu", "cuda"}:
        raise ValueError("VIDEO_ASR_DEVICE must be cpu or cuda")
    model = WhisperModel(location, device=device, compute_type="int8" if device == "cpu" else "int8_float16",
                         cpu_threads=2, num_workers=1, local_files_only=True)
    segments, _ = model.transcribe(str(path), beam_size=1, vad_filter=True,
                                   condition_on_previous_text=False)
    return [{"start_sec": seg.start, "end_sec": seg.end, "text": seg.text.strip()}
            for seg in segments if seg.text.strip()]
