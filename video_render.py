"""Bound CPU, media bytes and wall time before generating any video evidence."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import importlib.util
import json
import os
import re
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
from urllib.parse import urljoin, urlsplit

import httpx


def _integer(key: str, default: int, low: int, high: int) -> int:
    try:
        value = int(os.environ.get(key, default))
    except (ValueError, TypeError):
        value = default
    return min(high, max(low, value))


@dataclass(frozen=True)
class VideoLimits:
    max_steps: int = 4
    media_bytes: int = 16 * 1024 * 1024
    duration: int = 900
    clip_seconds: int = 4
    render_seconds: int = 36

    @classmethod
    def from_env(cls):
        return cls(
            _integer("VIDEO_MAX_KEYFRAMES", 4, 1, 8),
            _integer("VIDEO_DOWNLOAD_MAX_MB", 16, 1, 48) * 1024 * 1024,
            _integer("VIDEO_MAX_DURATION_SEC", 900, 1, 1800),
            _integer("VIDEO_CLIP_SECONDS", 4, 1, 8),
            _integer("VIDEO_RENDER_TIMEOUT_SEC", 36, 2, 75),
        )


def media_mode(note: str) -> str:
    mode = os.environ.get("VIDEO_ARCHIVE_MEDIA", "auto").lower().strip()
    if mode in {"frames", "clips", "timestamps"}:
        return mode
    if any(word in note for word in ("只要时间", "仅时间", "仅需时间", "不用截图", "不要截图")) and not any(word in note for word in ("短视频", "动图", "短片")):
        return "timestamps"
    return "clips" if any(word in note.lower() for word in ("动图", "短视频", "片段", "短片", "gif", "mp4", "clip")) else "frames"


def render_steps(path: Path, steps: list[dict], mode: str, limits: VideoLimits):
    """Attach indexes only for media that ffmpeg actually produced."""
    frames, clips = [], []
    if mode == "timestamps" or not steps:
        return frames, clips, ""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return frames, clips, "运行环境未安装 yt-dlp 或 ffmpeg，已保留时间依据。"
    deadline = time.monotonic() + limits.render_seconds
    with tempfile.TemporaryDirectory() as tmp:
        for i, step in enumerate(steps[:limits.max_steps]):
            start = max(0, int(step["start_sec"]))
            end = step.get("end_sec")
            length = min(limits.clip_seconds, max(1, end - start)) if end is not None else limits.clip_seconds
            sec = start + min(1, (length - 1) // 2)
            clip_start = start
            if "preview_sec" in step:
                sec = max(start, int(step["preview_sec"]))
                clip_start = max(start, sec - 1)
                length = min(length, max(1, int(step["preview_limit_sec"]) - clip_start))
            for kind in (("frame", "clip") if mode == "clips" else ("frame",)):
                remaining = deadline - time.monotonic()
                if remaining < 0.1:
                    return frames, clips, "媒体处理已到设定时限，剩余位置保留原片时间。"
                is_frame = kind == "frame"
                out = Path(tmp) / (f"{i}.jpg" if is_frame else f"{i}.mp4")
                at = sec if is_frame else clip_start
                size = 384_000 if is_frame else 1_500_000
                command = [
                    ffmpeg, "-nostdin", "-v", "error", "-y", "-filter_threads", "1",
                    "-protocol_whitelist", "file,pipe", "-format_whitelist", "mov,matroska,webm,avi,flv,mpegts,asf,ogg",
                    "-max_pixels", "16777216", "-threads", "1", "-ss", str(at), "-i", str(path),
                    "-map", "0:v:0", "-an", "-sn", "-dn", "-map_metadata", "-1",
                ]
                if is_frame:
                    command += ["-frames:v", "1", "-vf", "scale='min(640,iw)':-2", "-q:v", "5"]
                else:
                    command += ["-t", str(length), "-vf", "fps=8,scale='trunc(min(480,iw)/2)*2':-2",
                                "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "veryfast",
                                "-b:v", "320k", "-maxrate", "500k", "-bufsize", "500k", "-movflags", "+faststart"]
                command += ["-threads", "1", "-fs", str(size), str(out)]
                try:
                    done = subprocess.run(command, timeout=min(12, remaining), stdout=subprocess.DEVNULL,
                                          stderr=subprocess.DEVNULL, check=False)
                except (OSError, subprocess.TimeoutExpired):
                    continue
                if done.returncode or not out.is_file() or not 0 < out.stat().st_size < size:
                    continue
                if is_frame:
                    step.update(frame_index=len(frames), frame_sec=sec)
                    frames.append((sec, out.read_bytes(), "image/jpeg"))
                else:
                    step.update(clip_index=len(clips), clip_sec=clip_start, clip_seconds=length)
                    clips.append((clip_start, out.read_bytes(), "video/mp4"))
    ok = len(frames) == len(steps) and (mode != "clips" or len(clips) == len(steps))
    return frames, clips, "" if ok else "部分素材未能解码，已保留对应的来源时间。"


def inspect_local(path: Path) -> tuple[int, list[dict]]:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return 0, []
    try:
        probe = subprocess.run([ffprobe, "-v", "error", "-probesize", "1000000", "-analyzeduration", "1000000",
                                "-protocol_whitelist", "file,pipe", "-format_whitelist", "mov,matroska,webm,avi,flv,mpegts,asf,ogg",
                                "-show_entries", "format=duration:chapter=start_time,end_time:chapter_tags=title",
                                "-of", "json", str(path)], capture_output=True, timeout=4, check=True)
        if len(probe.stdout) > 512_000:
            return 0, []
        result = json.loads(probe.stdout)
        duration = max(0, int(float(result.get("format", {}).get("duration", 0)) + 0.999))
        chapters = [{"start_sec": int(float(c["start_time"])), "end_sec": int(float(c["end_time"])),
                     "title": str(c["tags"]["title"])[:200]} for c in result.get("chapters", [])[:200]
                    if c.get("tags", {}).get("title")]
        return duration, chapters
    except (ValueError, TypeError, KeyError, OverflowError, OSError, subprocess.SubprocessError):
        return 0, []


def _cdn_url(url: str, platform: str) -> bool:
    try:
        parsed = urlsplit(url)
        domains = ("bilivideo.com", "bilivideo.cn", "hdslb.com", "bilibili.com") if platform == "Bilibili" else ("googlevideo.com", "youtube.com")
        return bool(parsed.scheme == "https" and not parsed.username and not parsed.password and
                    parsed.port in (None, 443) and (any(parsed.hostname == d or (parsed.hostname or "").endswith("." + d) for d in domains)
                        or (platform == "Bilibili" and re.fullmatch(r"upos-[a-z0-9-]+\.akamaized\.net", parsed.hostname or ""))))
    except ValueError:
        return False


async def _dashed_streams(client, url, cid, audio_only):
    vid = urlsplit(url).path.rstrip("/").split("/")[-1]
    if not cid or not re.fullmatch(r"BV[0-9A-Za-z]+|av[0-9]+", vid):
        return []
    params = {"bvid": vid} if vid.startswith("BV") else {"aid": vid[2:]}
    params.update(cid=str(cid), qn="16", fnval="16")
    headers = {"User-Agent": "Mozilla/5.0", "Referer": "https://www.bilibili.com/"}
    try:
        res = await client.get("https://api.bilibili.com/x/player/playurl", params=params, headers=headers,
                               timeout=5, follow_redirects=False)
        res.raise_for_status()
        dash = (res.json().get("data") or {}).get("dash") or {}
        tracks = dash.get("audio" if audio_only else "video") or []
        tracks = [t for t in tracks if audio_only or 0 < int(t.get("height") or 0) <= 480]
        if not tracks:
            return []
        preferred = min(tracks, key=lambda t: int(t.get("bandwidth") or 10**12))
        return [preferred.get("baseUrl") or preferred.get("base_url"),
                *(preferred.get("backupUrl") or preferred.get("backup_url") or [])][:4]
    except (ValueError, TypeError, httpx.HTTPError):
        return []


async def _extractor_streams(url, audio_only):
    if not importlib.util.find_spec("yt_dlp"):
        return []
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "yt_dlp", "--ignore-config", "--no-playlist", "--no-warnings", "--no-progress",
        "--socket-timeout", "6", "--retries", "0", "--extractor-retries", "0",
        "--skip-download", "--print", "%(formats)j", "--", url,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=18)
    except TimeoutError:
        return []
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    if proc.returncode or len(stdout) > 2_000_000:
        return []
    try:
        formats = json.loads(stdout)
        usable = [f for f in formats if f.get("protocol") == "https" and
                  (f.get("vcodec") == "none" and f.get("acodec") != "none" if audio_only else
                   f.get("vcodec") != "none" and 0 < (f.get("height") or 0) <= 480)]
        usable.sort(key=lambda f: (f.get("height") or 0, f.get("tbr") or 100_000))
        return [f["url"] for f in usable[:4] if f.get("url")]
    except (TypeError, ValueError, KeyError):
        return []


@dataclass
class MediaBudget:
    used: int = 0


async def download_source(client: httpx.AsyncClient, video_url: str, platform: str, path: Path,
                          limits: VideoLimits, *, audio_only: bool = False, cid: int = 0, budget: MediaBudget | None = None) -> str:
    """Download one low-resolution track with a shared byte cap across fallback CDN addresses."""
    if not shutil.which("ffmpeg"):
        return "运行环境未安装 yt-dlp 或 ffmpeg，已保留时间依据。"
    try:
        source = urlsplit(video_url)
        allowed = {"www.bilibili.com", "bilibili.com", "m.bilibili.com"} if platform == "Bilibili" else {"youtu.be", "youtube.com", "www.youtube.com", "m.youtube.com"}
        if source.scheme != "https" or source.hostname not in allowed or source.username or source.password or source.port not in (None, 443):
            return "视频来源地址无法识别。"
        meter = budget or MediaBudget()
        async with asyncio.timeout(45):
            tried = set()
            for provider in ("extractor", "official"):
                if provider == "extractor":
                    candidates = await _extractor_streams(video_url, audio_only)
                elif platform == "Bilibili":
                    candidates = await _dashed_streams(client, video_url, cid, audio_only)
                else:
                    break
                for stream in dict.fromkeys(candidates):
                    if stream in tried:
                        continue
                    tried.add(stream)
                    if not stream or not _cdn_url(stream, platform):
                        continue
                    remaining = limits.media_bytes - meter.used
                    if remaining <= 0:
                        return "源媒体超出本次下载预算，保留时间码。"
                    # Stream with an independent byte counter. Several Bilibili CDN mirrors
                    # reject a Range header even for byte zero.
                    headers = {"Accept-Encoding": "identity", "User-Agent": "Mozilla/5.0",
                               "Referer": "https://www.bilibili.com/" if platform == "Bilibili" else video_url}
                    try:
                        for _ in range(3):
                            async with client.stream("GET", stream, headers=headers, follow_redirects=False, timeout=8) as r:
                                if r.is_redirect:
                                    stream = urljoin(stream, r.headers.get("location", ""))
                                    if not _cdn_url(stream, platform):
                                        break
                                    continue
                                r.raise_for_status()
                                length = r.headers.get("content-length", "")
                                if length.isdigit() and int(length) > remaining:
                                    return "源媒体超出本次下载预算，保留时间码。"
                                written = 0
                                with path.open("wb") as out:
                                    async for chunk in r.aiter_bytes(chunk_size=32 * 1024):
                                        meter.used += len(chunk)
                                        if meter.used > limits.media_bytes:
                                            return "源媒体超出本次下载预算，保留时间码。"
                                        out.write(chunk)
                                        written += len(chunk)
                                if written and (not length.isdigit() or written == int(length)):
                                    return ""
                                break
                    except httpx.HTTPError:
                        continue
    except (OSError, httpx.HTTPError, TimeoutError, ValueError):
        return "媒体来源暂时不可用或处理超时，保留时间码。"
    return "来源暂未提供可读取的低清直链。"
