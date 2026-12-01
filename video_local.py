"""Build a personal Markdown archive with the same evidence rules as the Telegram bot."""
import argparse
import json
import math
import tempfile
from pathlib import Path

import pysubs2

from video_evidence import select_steps
from video_render import VideoLimits, inspect_local, render_steps
from video_transcribe import transcribe
from video_ocr import read_screen_text
from utils import format_timestamp


def read_subtitles(path: Path) -> list[dict]:
    if path.suffix.lower() == ".json":
        if path.stat().st_size > 8 * 1024 * 1024:
            raise ValueError("转写文件超过 8 MiB")
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
        segments = payload.get("segments") if isinstance(payload, dict) else None
        if not isinstance(segments, list):
            raise ValueError("需要含 segments 列表的 BiliNote 转写文件")
        rows = []
        for seg in segments[:12000]:
            if not isinstance(seg, dict) or not isinstance(seg.get("text"), str):
                continue
            try:
                start, end = float(seg["start"]), float(seg["end"])
            except (KeyError, TypeError, ValueError, OverflowError):
                continue
            if math.isfinite(start) and math.isfinite(end) and 0 <= start < end and seg["text"].strip():
                rows.append({"start_sec": start, "end_sec": end, "text": seg["text"].strip()})
        if not rows:
            raise ValueError("转写文件没有可用的带时间段原文")
        return rows
    suffix = path.suffix.lower().lstrip(".")
    fmt = suffix if suffix in {"srt", "vtt", "ass", "ssa"} else None
    subtitles = pysubs2.load(str(path), encoding="utf-8-sig", format_=fmt)
    result = [{"start_sec": event.start / 1000, "end_sec": event.end / 1000,
               "text": " ".join(event.plaintext.splitlines()).strip()}
              for event in subtitles if not event.is_comment and event.end > event.start and event.plaintext.strip()]
    if not result:
        raise ValueError("字幕文件没有有效的时间段")
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("video", type=Path, help="本地原视频")
    parser.add_argument("--request", required=True, help="要归档的动作、主题或明确起止时间")
    parser.add_argument("--out", type=Path, required=True, help="新建的输出目录")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--subtitles", type=Path, help="SRT / VTT / ASS 或 BiliNote 的 *_transcript.json")
    group.add_argument("--model", type=Path, help="本地 faster-whisper 模型目录")
    parser.add_argument("--semantic-model", type=Path, help="可选的本机 BGE 中文量化模型；无硬匹配时查找待核候选")
    parser.add_argument("--device", choices=("cpu", "cuda"), default="cpu")
    parser.add_argument("--mode", choices=("timestamps", "frames", "clips"), default="frames")
    args = parser.parse_args()
    video = args.video.resolve(strict=True)
    target = args.out.resolve()
    if target.exists():
        parser.error("输出目录已存在，请使用新目录")
    duration, chapters = inspect_local(video)
    if not duration:
        parser.error("无法读取本地视频的时长；请检查 FFmpeg 安装及媒体格式")
    limits = VideoLimits.from_env()
    segments = []
    source = "用户提供的字幕"
    selection = select_steps(args.request, [], chapters, duration, limits.max_steps)
    if not selection.steps:
        if args.subtitles:
            segments = read_subtitles(args.subtitles)
            if args.subtitles.suffix.lower() == ".json":
                source = "外部带时间转写"
        elif args.model:
            segments = transcribe(video, model_path=args.model, device=args.device)
            source = "本机语音转写"
        else:
            segments = read_screen_text(video, duration)
            source = "画面文字（OCR）"
        selection = select_steps(args.request, segments, chapters, duration, limits.max_steps, caption_source=source)

    steps = selection.steps
    candidates = []
    semantic_note = ""
    if args.semantic_model and not steps:
        from candidate_matching import find_candidates
        try:
            candidates = find_candidates(args.semantic_model, args.request, segments, chapters, source, duration)
        except Exception as exc:
            detail = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
            semantic_note = f"本机语义检索未完成：{detail}"
    frames, clips, notice = render_steps(video, steps, args.mode, limits)
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as temp:
        staging = Path(temp) / "archive"
        staging.mkdir()
        lines = [f"# {video.name}", "", args.request, "", selection.note or "", notice or ""]
        if not steps:
            lines.append("没有定位到可核对的片段。可以提供起止时间或更具体的字幕原词。")
        if args.semantic_model and not steps:
            (staging / "candidates.json").write_text(json.dumps(
                {"status": "待人工核对", "request": args.request, "note": semantic_note, "candidates": candidates},
                ensure_ascii=False, indent=2), encoding="utf-8")
            if semantic_note:
                lines.extend(["", semantic_note])
            if candidates:
                lines.extend(["", "## 待人工核对的候选", "",
                              "时间指向与要求相似的原文。请播放对应位置确认画面。"])
                for hit in candidates:
                    lines.append(f"- {format_timestamp(int(hit['start_sec']))} · {hit['source']} · "
                                 f"相似度 {hit['similarity']:.2f} · {hit['quote']}")
        for i, step in enumerate(steps, 1):
            start = format_timestamp(step["start_sec"])
            end = format_timestamp(step["end_sec"]) if step.get("end_sec") is not None else ""
            interval = f"{start}–{end}" if end else start
            lines.extend(["", f"## {interval} · {step['title']}", "",
                          str(step.get("evidence_source", "")), str(step.get("explanation", ""))])
            for field, media, ext in [("frame_index", frames, "jpg"), ("clip_index", clips, "mp4")]:
                index = step.get(field)
                if isinstance(index, int) and 0 <= index < len(media):
                    name = f"step-{i}.{ext}"
                    (staging / name).write_bytes(media[index][1])
                    lines.append(f"![截图]({name})" if ext == "jpg" else f"[播放短片]({name})")
        (staging / "archive.md").write_text("\n".join(lines).strip() + "\n", encoding="utf-8")
        (staging / "evidence.json").write_text(json.dumps(
            {"source_file": video.name, "request": args.request, "duration": duration, "steps": steps,
             "notes": [n for n in (selection.note, notice) if n]}, ensure_ascii=False, indent=2), encoding="utf-8")
        staging.rename(target)
    print(f"已导出 {len(steps)} 个片段至 {target}")
    if args.semantic_model and not steps:
        print(semantic_note or f"另有 {len(candidates)} 个待人工核对的语义候选，详见 candidates.json")


if __name__ == "__main__":
    main()
