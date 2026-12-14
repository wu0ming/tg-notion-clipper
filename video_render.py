"""Bound CPU, media bytes and wall time before generating any video evidence."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import importlib.util
import json
import logging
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

from video_evidence import CLIP, FRAME, GIF, NO_MEDIA, clean_instruction

log = logging.getLogger("clipper")
BROWSER_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"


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
    note = clean_instruction(note).lower()
    positive = NO_MEDIA.sub(" ", note)
    if re.search(r"(?:只要|仅要|仅需|只需|仅|只保留|只记录)\s*(?:时间|时间戳|时间码)", positive):
        return "timestamps"
    no_frame = any(re.search(FRAME, match[0]) for match in NO_MEDIA.finditer(note))
    if re.search(GIF, positive):
        return "gif_only" if no_frame or not re.search(FRAME, positive) else "gifs"
    no_clip = any(re.search(CLIP, match[0]) for match in NO_MEDIA.finditer(note))
    if not no_clip and re.search(CLIP, positive) and not re.search(r"(?:只要|只需|仅需|仅保留)截图", positive):
        return "clip_only" if no_frame or re.search(rf"(?:只要|只需|仅需|只保留){CLIP}", positive) else "clips"
    return "timestamps" if no_frame else "frames"


def render_steps(path: Path, steps: list[dict], mode: str, limits: VideoLimits):
    """Attach indexes only for media that ffmpeg actually produced."""
    frames, clips = [], []
    if mode == "timestamps" or not steps:
        return frames, clips, ""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return frames, clips, "运行环境未安装 yt-dlp 或 ffmpeg，已保留时间依据。"
    deadline = time.monotonic() + limits.render_seconds
    gif = mode in {"gifs", "gif_only"}
    want_frame = mode not in {"gif_only", "clip_only"}
    want_clip = mode != "frames"
    kinds = (["frame"] if want_frame else []) + (["clip"] if want_clip else [])
    with tempfile.TemporaryDirectory() as tmp:
        for i, step in enumerate(steps[:limits.max_steps]):
            start = max(0, int(step["start_sec"]))
            end = step.get("end_sec")
            length = min(limits.clip_seconds, max(1, end - start)) if end is not None else limits.clip_seconds
            if "preview_limit_sec" in step:
                length = min(length, max(1, step["preview_limit_sec"] - start))
            sec = start + min(1, (length - 1) // 2)
            clip_start = start
            if "preview_sec" in step:
                sec = max(start, int(step["preview_sec"]))
                clip_start = max(start, sec - 1)
                length = min(length, max(1, int(step["preview_limit_sec"]) - clip_start))
            for kind in kinds:
                remaining = deadline - time.monotonic()
                if remaining < 0.1:
                    return frames, clips, "媒体处理已到设定时限，剩余位置保留原片时间。"
                is_frame = kind == "frame"
                ext = "jpg" if is_frame else "gif" if gif else "mp4"
                out = Path(tmp) / f"{i}.{ext}"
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
                elif gif:
                    command += ["-t", str(length), "-vf", "fps=6,scale='min(320,iw)':-2", "-loop", "0"]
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
                    step["clip_mime"] = "image/gif" if gif else "video/mp4"
                    clips.append((clip_start, out.read_bytes(), step["clip_mime"]))
    ok = (not want_frame or len(frames) == len(steps)) and (not want_clip or len(clips) == len(steps))
    return frames, clips, "" if ok else "部分素材未能解码，已保留对应的来源时间。"


def embedded_subtitles(path: Path, duration: int) -> list[dict]:
    """Read a bounded text subtitle track before spending CPU on OCR or ASR."""
    try:
        import pysubs2
    except ImportError:
        return []
    if not (ffmpeg := shutil.which("ffmpeg")):
        return []
    cap = 1024 * 1024
    try:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "captions.srt"
            subprocess.run([ffmpeg, "-nostdin", "-v", "error", "-threads", "1",
                            "-protocol_whitelist", "file,pipe", "-format_whitelist",
                            "mov,matroska,webm,avi,flv,mpegts,asf,ogg", "-i", str(path),
                            "-map", "0:s:0", "-t", str(duration), "-c:s", "srt", "-fs", str(cap), str(out)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=6, check=True)
            if not 0 < out.stat().st_size < cap:
                return []
            subs = pysubs2.load(str(out), encoding="utf-8-sig", format_="srt")
            return [{"start_sec": s.start / 1000, "end_sec": s.end / 1000,
                     "text": " ".join(s.plaintext.splitlines()).strip()[:500]}
                    for s in subs[:12000] if 0 <= s.start < s.end and s.plaintext.strip()]
    except (OSError, ValueError, subprocess.SubprocessError):
        return []


def inspect_local(path: Path) -> tuple[int, list[dict]]:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        # Some portable Windows distributions include only the FFmpeg executable.
        if ffmpeg := shutil.which("ffmpeg"):
            try:
                info = subprocess.run([ffmpeg, "-nostdin", "-hide_banner", "-protocol_whitelist", "file,pipe",
                                       "-format_whitelist", "mov,matroska,webm,avi,flv,mpegts,asf,ogg",
                                       "-i", str(path)], capture_output=True, timeout=4)
                match = re.search(rb"(?m)^  Duration: (\d+):(\d+):(\d+)\.(\d+),", info.stderr)
                if match:
                    h, m, s, fraction = map(int, match.groups())
                    return h * 3600 + m * 60 + s + bool(fraction), []
            except (OSError, ValueError, subprocess.SubprocessError):
                pass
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


def _decode_cost(codec: str) -> int:
    # On one Cloud Run vCPU, ffmpeg sampled a 6:44 360p track in 8 s as H.264 and 15 s as HEVC.
    # Caption OCR allows 12 s for that step, so H.264 goes first at the same height.
    return 0 if codec.startswith("avc") else 1


_BILI_COOKIE: dict[str, str] = {}


async def _refresh_bilibili_cookie(client: httpx.AsyncClient) -> None:
    """Ask Bilibili for a visitor buvid pair, as its web player does before calling the API."""
    try:
        res = await client.get("https://api.bilibili.com/x/frontend/finger/spi", timeout=5,
                               headers={"User-Agent": BROWSER_UA, "Referer": "https://www.bilibili.com/"})
        data = (res.json().get("data") or {}) if res.is_success else {}
        if data.get("b_3"):
            _BILI_COOKIE.update(buvid3=str(data["b_3"]), buvid4=str(data.get("b_4") or ""), b_nut=str(int(time.time())))
    except (httpx.HTTPError, ValueError, AttributeError):
        pass


async def bilibili_get(client: httpx.AsyncClient, url: str, *, params: dict | None = None,
                       timeout: float = 5.0) -> httpx.Response:
    """GET a Bilibili API with browser headers; retry once with a visitor cookie after a 412 risk-control reply."""
    for attempt in range(2):
        headers = {"User-Agent": BROWSER_UA, "Referer": "https://www.bilibili.com/"}
        if _BILI_COOKIE:
            headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in _BILI_COOKIE.items())
        res = await client.get(url, params=params, headers=headers, timeout=timeout, follow_redirects=False)
        if res.status_code != 412 or attempt:
            return res
        log.warning("B站接口返回 412，换访客 Cookie 重试：path=%s", urlsplit(url).path)
        _BILI_COOKIE.clear()
        await _refresh_bilibili_cookie(client)
        if not _BILI_COOKIE:
            return res
    return res


async def _dashed_streams(client, url, cid, audio_only):
    vid = urlsplit(url).path.rstrip("/").split("/")[-1]
    if not cid or not re.fullmatch(r"BV[0-9A-Za-z]+|av[0-9]+", vid):
        return []
    params = {"bvid": vid} if vid.startswith("BV") else {"aid": vid[2:]}
    params.update(cid=str(cid), qn="16", fnval="16")
    try:
        res = await bilibili_get(client, "https://api.bilibili.com/x/player/playurl", params=params)
        res.raise_for_status()
        dash = (res.json().get("data") or {}).get("dash") or {}
        tracks = dash.get("audio" if audio_only else "video") or []
        tracks = [t for t in tracks if audio_only or 0 < int(t.get("height") or 0) <= 480]
        if not tracks:
            return []
        tracks.sort(key=lambda t: (int(t.get("height") or 0), _decode_cost(str(t.get("codecs") or "")),
                                   int(t.get("bandwidth") or 10**12)))
        urls = []
        for track in tracks[:2]:
            urls += [track.get("baseUrl") or track.get("base_url"),
                     *(track.get("backupUrl") or track.get("backup_url") or [])][:2]
        return urls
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
        usable.sort(key=lambda f: (f.get("height") or 0, _decode_cost(str(f.get("vcodec") or "")), f.get("tbr") or 100_000))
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
        failures: list[str] = []
        over_budget = False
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
                    if limits.media_bytes - meter.used <= 0:
                        return _BUDGET_NOTE
                    headers = {"Accept-Encoding": "identity", "User-Agent": BROWSER_UA,
                               "Referer": "https://www.bilibili.com/" if platform == "Bilibili" else video_url}
                    try:
                        result = await _download_stream(client, stream, platform, headers, path, limits, meter)
                    except httpx.HTTPStatusError as exc:
                        failures.append(f"{urlsplit(stream).hostname}:{exc.response.status_code}")
                        continue
                    except httpx.HTTPError as exc:
                        failures.append(f"{urlsplit(stream).hostname}:{type(exc).__name__}")
                        continue
                    if result == _TOO_BIG:
                        over_budget = True
                        continue
                    if result is not None:
                        return result
                    failures.append(f"{urlsplit(stream).hostname}:incomplete")
    except (OSError, httpx.HTTPError, TimeoutError, ValueError):
        return "媒体来源暂时不可用或处理超时，保留时间码。"
    if over_budget:
        return _BUDGET_NOTE
    if failures:
        log.warning("视频直链均未下载成功：platform=%s failures=%s", platform, ",".join(failures[:8]))
    return "来源暂未提供可读取的低清直链。"


_BUDGET_NOTE = "源媒体超出本次下载预算，保留时间码。"
_TOO_BIG = "too_big"  # declared size exceeds the budget before any byte is read: try a smaller track
_CHUNK_BYTES = 4 * 1024 * 1024
_CONTENT_RANGE = re.compile(r"bytes (\d+)-(\d+)/(\d+)")


async def _download_stream(client: httpx.AsyncClient, stream: str, platform: str, headers: dict,
                           path: Path, limits: VideoLimits, meter: MediaBudget) -> str | None:
    """Fetch one CDN address in bounded Range chunks.

    Overseas Bilibili mirrors (upos-sz-mirrorcosov, upos-hz-mirrorakam) answer a plain GET
    with 567/403 but serve bounded ``Range`` requests, which is what the web player sends.
    A mirror that rejects Range at byte zero gets one plain GET instead. Returns "" when
    the file is complete, the budget note when it would overflow, None to try the next address.
    """
    offset, total, use_range = 0, None, True
    with path.open("wb") as out:
        while True:
            request_headers = dict(headers)
            if use_range:
                request_headers["Range"] = f"bytes={offset}-{offset + _CHUNK_BYTES - 1}"
            response = None
            for _ in range(3):
                candidate = await client.send(client.build_request("GET", stream, headers=request_headers, timeout=8),
                                              stream=True, follow_redirects=False)
                if not candidate.is_redirect:
                    response = candidate
                    break
                await candidate.aclose()
                stream = urljoin(stream, candidate.headers.get("location", ""))
                if not _cdn_url(stream, platform):
                    return None
            if response is None:
                return None
            try:
                if use_range and offset == 0 and response.status_code not in (200, 206):
                    use_range = False
                    continue
                response.raise_for_status()
                partial = response.status_code == 206
                if partial:
                    match = _CONTENT_RANGE.fullmatch(response.headers.get("content-range", ""))
                    if not match or int(match[1]) != offset:
                        return None
                    total = int(match[3])
                elif offset:
                    return None
                else:
                    length = response.headers.get("content-length", "")
                    total = int(length) if length.isdigit() else None
                if total is not None and total - offset > limits.media_bytes - meter.used:
                    return _TOO_BIG if offset == 0 else _BUDGET_NOTE
                start = offset
                async for chunk in response.aiter_bytes(chunk_size=32 * 1024):
                    meter.used += len(chunk)
                    if meter.used > limits.media_bytes:
                        return _BUDGET_NOTE
                    out.write(chunk)
                    offset += len(chunk)
            finally:
                await response.aclose()
            if not partial:
                return "" if offset and (total is None or offset == total) else None
            if offset >= total:
                return ""
            if offset == start:
                return None
