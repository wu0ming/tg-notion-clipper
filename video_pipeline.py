"""Shared VideoAsset pipeline (#2 Telegram video files + #4 instruction-driven YouTube/Bilibili links)."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field, replace
import hashlib
import zlib
import html
import json
import logging
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import parse_qsl, urlparse, urljoin
import xml.etree.ElementTree as ET

import httpx

from config import env
from video_evidence import NO_MEDIA, ORDINAL, SPAN, VIDEO_COMMAND, clean_instruction, description_chapters, select_steps
from video_render import (MediaBudget, VideoLimits, bilibili_get, download_source, embedded_subtitles, inspect_local,
                          media_mode, render_steps)
from utils import build_video_step_blocks, canonical_video_id, format_timestamp

log = logging.getLogger("clipper")

VISUAL_STEPS_RE = re.compile(
    r"动作|拆解|步骤|分步|截图|关键帧|图文|教程|康复|训练|实操|逐帧|设计细节|环节|短视频|短片|动图|片段|时间码|时间戳|定位|gif|screenshots?|keyframes?|clips?|(\d{1,2}:\d{2})",
    re.IGNORECASE,
)
DEEP_VIDEO_RE = re.compile(r"精读|深挖|逐字|完整分析", re.IGNORECASE)
YOUTUBE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{6,20}$")
BILIBILI_ID_RE = re.compile(r"(BV[0-9A-Za-z]+|av[0-9]+)")
BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}


@dataclass
class VideoAsset:
    source_type: str
    canonical_id: str
    url: str
    title: str = ""
    author: str = ""
    description: str = ""
    duration_sec: int = 0
    part: int = 1
    chapters: list[dict] = field(default_factory=list)
    transcript_segments: list[dict] = field(default_factory=list)
    access_status: str = "PASS"
    note: str = ""
    keyframes: list[tuple[int, bytes, str]] = field(default_factory=list)
    media_bytes: bytes | None = None
    media_mime: str = ""
    player_cid: int = 0

    def format_transcript(self, max_chars: int = 12000) -> str:
        lines = [f"[{format_timestamp(seg['start_sec'])}] {seg['text']}"
                 for seg in self.transcript_segments if (seg.get("text") or "").strip()]
        text = "\n".join(lines)
        if len(text) <= max_chars:
            return text
        # 长字幕按时间分段平衡采样，保留开头、中段与结尾关键节点
        step = max(2, len(lines) // 80)
        sampled = [lines[i] for i in range(0, len(lines), step)]
        joined = "\n".join(sampled)
        if len(joined) > max_chars:
            half = max_chars // 2 - 40
            return joined[:half] + "\n…（中段字幕已按时间抽样省略）…\n" + joined[-half:]
        return joined

    def render_archive_text(self) -> str:
        parts = [f"视频标题：{self.title or '未命名视频'}"]
        if self.author:
            parts.append(f"作者/频道：{self.author}")
        if self.duration_sec:
            parts.append(f"时长：{format_timestamp(self.duration_sec)}（{self.duration_sec} 秒）")
        if self.chapters:
            chap_lines = [f"- [{format_timestamp(c.get('start_sec', 0))}] {c.get('title', '')}" for c in self.chapters[:30]]
            parts.append("章节：\n" + "\n".join(chap_lines))
        if self.description:
            parts.append("简介：\n" + self.description[:2000])
        if self.transcript_segments:
            parts.append("带时间戳字幕：\n" + self.format_transcript(max_chars=24000))
        return "\n\n".join(parts)

    def to_cache_dict(self) -> dict:
        return {
            "source_type": self.source_type,
            "canonical_id": self.canonical_id,
            "url": self.url,
            "title": self.title,
            "author": self.author,
            "description": self.description,
            "duration_sec": self.duration_sec,
            "part": self.part,
            "player_cid": self.player_cid,
            "chapters": self.chapters,
            "transcript_segments": self.transcript_segments,
            "access_status": self.access_status,
            "note": self.note,
        }

    @classmethod
    def from_cache_dict(cls, data: dict) -> "VideoAsset":
        return cls(**{k: v for k, v in data.items() if k in {
            "source_type", "canonical_id", "url", "title", "author", "description",
            "duration_sec", "part", "player_cid", "chapters", "transcript_segments", "access_status", "note",
        }})


def classify_video_intent(user_note: str = "", *, is_direct_file: bool = False) -> str:
    note = NO_MEDIA.sub(" ", clean_instruction(user_note))
    if re.search(r"(?:只要|只需|仅需|只做|仅做)(?:简单|文字|普通)?(?:摘要|总结|概括)", note):
        return "deep_summary" if is_direct_file else "standard_summary"
    if (VIDEO_COMMAND.match(user_note.strip()) or ORDINAL.search(note) or SPAN.search(note)
            or VISUAL_STEPS_RE.search(note) or re.search(r"时间点|截屏|截取|mp4", note, re.I)):
        return "visual_steps"
    if is_direct_file or DEEP_VIDEO_RE.search(note):
        return "deep_summary"
    return "standard_summary"


def timestamp_link(url: str, sec: int | float) -> str:
    sec_i = max(0, int(sec))
    cid = canonical_video_id(url)
    if cid.startswith("youtube:"):
        vid = cid.split(":", 1)[1]
        return f"https://youtu.be/{vid}?t={sec_i}"
    if cid.startswith("bilibili:"):
        _, vid, part = cid.split(":", 2)
        p_num = part.lstrip("p")
        q = f"p={p_num}&t={sec_i}" if p_num and p_num != "1" else f"t={sec_i}"
        return f"https://www.bilibili.com/video/{vid}?{q}"
    return url


def _parse_youtube_id(url: str) -> str:
    cid = canonical_video_id(url)
    if cid.startswith("youtube:"):
        vid = cid.split(":", 1)[1]
        return vid if YOUTUBE_ID_RE.match(vid) else ""
    return ""


def _parse_bilibili_id(url: str) -> tuple[str, int]:
    parsed = urlparse(url)
    m = BILIBILI_ID_RE.search(parsed.path)
    if not m:
        return "", 1
    vid = m.group(1)
    p_str = dict(parse_qsl(parsed.query)).get("p", "1")
    return vid, int(p_str) if p_str.isdigit() else 1


def _extract_yt_player_json(page_html: str) -> dict:
    marker = "ytInitialPlayerResponse"
    idx = page_html.find(marker)
    if idx == -1:
        return {}
    brace = page_html.find("{", idx)
    if brace == -1:
        return {}
    decoder = json.JSONDecoder()
    try:
        obj, _ = decoder.raw_decode(page_html, brace)
        return obj if isinstance(obj, dict) else {}
    except ValueError:
        return {}


def _parse_yt_xml_captions(xml_text: str) -> list[dict]:
    segments = []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []
    for node in root.findall(".//text"):
        start = float(node.attrib.get("start", "0") or 0)
        dur = float(node.attrib.get("dur", "0") or 0)
        text = html.unescape("".join(node.itertext())).replace("\n", " ").strip()
        if text:
            segments.append({"start_sec": int(start), "end_sec": int(start + dur), "text": text})
    return segments


def _parse_yt_json3_captions(data: dict) -> list[dict]:
    segments = []
    for ev in data.get("events") or []:
        segs = ev.get("segs") or []
        text = "".join(s.get("utf8", "") for s in segs).replace("\n", " ").strip()
        if text:
            start = int((ev.get("tStartMs") or 0) / 1000)
            dur = int((ev.get("dDurationMs") or 0) / 1000)
            segments.append({"start_sec": start, "end_sec": start + dur, "text": text})
    return segments


def _pick_caption_track(tracks: list[dict]) -> dict | None:
    if not tracks:
        return None
    prefs = ("zh-Hans", "zh-CN", "zh-Hant", "zh-TW", "zh", "en")
    for pref in prefs:
        for tr in tracks:
            if (tr.get("languageCode") or "").lower().startswith(pref.lower()) and tr.get("kind") != "asr":
                return tr
    for pref in prefs:
        for tr in tracks:
            if (tr.get("languageCode") or "").lower().startswith(pref.lower()):
                return tr
    return tracks[0]


async def _fetch_youtube_asset(client: httpx.AsyncClient, url: str) -> VideoAsset:
    vid = _parse_youtube_id(url)
    cid = f"youtube:{vid}" if vid else url
    asset = VideoAsset(source_type="YouTube", canonical_id=cid, url=url)
    notes = []

    if vid:
        # 1) Optional youtube-transcript-api (zero video download)
        try:
            from youtube_transcript_api import YouTubeTranscriptApi  # type: ignore
            from requests import Session

            class TimedSession(Session):
                def request(self, method, url, **kwargs):
                    kwargs["timeout"] = 5
                    return super().request(method, url, **kwargs)

            def _get_transcript():
                api = YouTubeTranscriptApi(http_client=TimedSession())
                if hasattr(api, "fetch"):
                    fetched = api.fetch(vid, languages=["zh-Hans", "zh-Hant", "zh", "en"])
                    return [{"start_sec": int(item.start), "end_sec": int(item.start + item.duration), "text": item.text}
                            for item in fetched]
                rows = YouTubeTranscriptApi.get_transcript(vid, languages=["zh-Hans", "zh-Hant", "zh", "en"])
                return [{"start_sec": int(r["start"]), "end_sec": int(r["start"] + r.get("duration", 0)), "text": r["text"]}
                        for r in rows]

            asset.transcript_segments = await asyncio.wait_for(asyncio.to_thread(_get_transcript), timeout=10)
        except ImportError:
            pass
        except Exception as exc:
            notes.append(f"transcript-api: {type(exc).__name__}")

    # 2) Public oEmbed metadata
    try:
        oe = await client.get("https://www.youtube.com/oembed", params={"url": url, "format": "json"}, timeout=10.0)
        if oe.is_success:
            data = oe.json()
            asset.title = data.get("title") or asset.title
            asset.author = data.get("author_name") or asset.author
    except Exception:
        pass

    # 3) Watch page playerResponse captions + duration/description when needed
    if not asset.transcript_segments or not asset.duration_sec:
        try:
            watch = await client.get(f"https://www.youtube.com/watch?v={vid}" if vid else url,
                                     headers=BROWSER_HEADERS, timeout=12.0, follow_redirects=True)
            if watch.is_success:
                pr = _extract_yt_player_json(watch.text)
                vd = pr.get("videoDetails") or {}
                asset.title = asset.title or vd.get("title", "")
                asset.author = asset.author or vd.get("author", "")
                asset.description = asset.description or vd.get("shortDescription", "")
                if str(vd.get("lengthSeconds", "")).isdigit():
                    asset.duration_sec = int(vd["lengthSeconds"])
                tracks = (((pr.get("captions") or {}).get("playerCaptionsTracklistRenderer") or {}).get("captionTracks") or [])
                if not asset.transcript_segments and (track := _pick_caption_track(tracks)) and (cap_url := track.get("baseUrl")):
                    cap_host = (urlparse(cap_url).hostname or "").lower()
                    if cap_url.startswith("https://") and (cap_host.endswith(".youtube.com") or cap_host == "www.youtube.com" or cap_host.endswith(".googlevideo.com")):
                        cap_resp = await client.get(cap_url + ("&fmt=json3" if "fmt=" not in cap_url else ""),
                                                    headers=BROWSER_HEADERS, timeout=10.0)
                        if cap_resp.is_success:
                            if cap_resp.text.lstrip().startswith("{"):
                                asset.transcript_segments = _parse_yt_json3_captions(cap_resp.json())
                            else:
                                asset.transcript_segments = _parse_yt_xml_captions(cap_resp.text)
        except Exception as exc:
            notes.append(f"watch-meta: {type(exc).__name__}")

    if asset.transcript_segments:
        asset.access_status = "PASS"
    elif asset.title or asset.description:
        asset.access_status = "PARTIAL"
        notes.append("未获取到可用字幕")
    else:
        asset.access_status = "FALLBACK"
        notes.append("无法读取 YouTube 元数据或字幕")
    asset.note = "；".join(dict.fromkeys(notes))
    return asset


async def _fetch_bilibili_asset(client: httpx.AsyncClient, url: str) -> VideoAsset:
    vid, part = _parse_bilibili_id(url)
    cid_key = f"bilibili:{vid}:p{part}" if vid else url
    asset = VideoAsset(source_type="Bilibili", canonical_id=cid_key, url=url, part=part)
    notes = []
    if not vid:
        asset.access_status = "FALLBACK"
        asset.note = "未识别到 B站 BV/av 号"
        return asset

    params = {"bvid": vid} if vid.startswith("BV") else {"aid": vid[2:]}
    headers = {"User-Agent": "Mozilla/5.0", "Referer": "https://www.bilibili.com/"}
    cid = 0
    try:
        try:
            resp = await bilibili_get(client, "https://api.bilibili.com/x/web-interface/view", params=params)
            resp.raise_for_status()
            payload = resp.json()
            if payload.get("code") != 0 or not payload.get("data"):
                raise ValueError("No public metadata")
            data = payload["data"]
        except (httpx.HTTPError, ValueError):
            # The public watch page also embeds the same metadata and the selected part's CID.
            page = f"https://www.bilibili.com/video/{vid}/"
            async with client.stream("GET", page, headers=headers, timeout=7, follow_redirects=False) as response:
                response.raise_for_status()
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(body) + len(chunk) > 2_000_000:
                        raise ValueError("Watch page too large")
                    body.extend(chunk)
            if body.startswith(b"\x1f\x8b"):
                body = zlib.decompressobj(16 + zlib.MAX_WBITS).decompress(body, 2_000_000)
            text = body.decode("utf-8", "replace")
            state = re.search(r"window\.__INITIAL_STATE__\s*=\s*(?=\{)", text)
            if not state:
                raise ValueError("Missing player state")
            data = json.JSONDecoder().raw_decode(text[state.end():])[0]["videoData"]
        asset.title = data.get("title") or ""
        asset.author = (data.get("owner") or {}).get("name") or ""
        asset.description = data.get("desc") or ""
        asset.duration_sec = int(data.get("duration") or 0)
        pages = data.get("pages") or []
        if pages:
            if not 1 <= part <= len(pages):
                raise ValueError("Unknown video part")
            idx = part - 1
            cid = int(pages[idx].get("cid") or data.get("cid") or 0)
            if pages[idx].get("duration"):
                asset.duration_sec = int(pages[idx]["duration"])
        else:
            cid = int(data.get("cid") or 0)
    except Exception as exc:
        asset.access_status = "FALLBACK"
        asset.note = f"B站信息获取失败：{type(exc).__name__}"
        status = getattr(getattr(exc, "response", None), "status_code", None)
        log.warning("B站视频信息获取失败：vid=%s exc=%s status=%s", vid, type(exc).__name__, status)
        return asset

    asset.player_cid = cid
    if cid:
        try:
            sub_resp = await bilibili_get(client, "https://api.bilibili.com/x/player/v2",
                                          params={**params, "cid": cid}, timeout=10.0)
            if sub_resp.is_success:
                player_data = sub_resp.json().get("data") or {}
                asset.chapters = [
                    {"start_sec": int(p["from"]), "end_sec": int(p["to"]), "title": str(p["content"])}
                    for p in (player_data.get("view_points") or [])[:100]
                    if p.get("content") and isinstance(p.get("from"), (int, float)) and isinstance(p.get("to"), (int, float))
                ]
                subtitles = ((player_data.get("subtitle") or {}).get("subtitles") or [])
                subtitles = sorted(subtitles, key=lambda s: not str(s.get("lan", "")).removeprefix("ai-").startswith("zh"))[:3]
                for item in subtitles:
                    sub_url = item.get("subtitle_url") or ""
                    if sub_url.startswith("//"):
                        sub_url = "https:" + sub_url
                    sub_host = (urlparse(sub_url).hostname or "").lower()
                    if sub_url.startswith("https://") and sub_host.endswith((".hdslb.com", ".bilibili.com", ".bilivideo.com")):
                        s_json = await client.get(sub_url, headers=headers, timeout=10.0)
                        if s_json.is_success:
                            body = s_json.json().get("body") or []
                            asset.transcript_segments = [
                                {"start_sec": int(seg.get("from", 0)), "end_sec": int(seg.get("to", 0)),
                                 "text": str(seg.get("content") or "").strip()}
                                for seg in body if str(seg.get("content") or "").strip()
                            ]
                            if asset.transcript_segments:
                                break
        except Exception as exc:
            notes.append(f"字幕未取得：{type(exc).__name__}")

    if asset.transcript_segments:
        asset.access_status = "PASS"
    else:
        asset.access_status = "PARTIAL"
        notes.append("无公开字幕")
    asset.note = "；".join(dict.fromkeys(notes))
    return asset


SHORT_HOSTS = {"bili2233.cn", "www.bili2233.cn", "b23.tv", "bili22.cn", "bili23.cn", "bili33.cn"}
BILI_HOSTS = {"www.bilibili.com", "bilibili.com", "m.bilibili.com"}


async def expand_video_short_link(client: httpx.AsyncClient, url: str) -> str:
    try:
        for _ in range(6):
            parsed = urlparse(url)
            if parsed.scheme not in ("http", "https") or parsed.username or parsed.password or parsed.port not in (None, 443):
                break
            host = (parsed.hostname or "").lower()
            if host in BILI_HOSTS and canonical_video_id(url):
                vid, part = _parse_bilibili_id(url)
                if vid and part > 0:
                    return f"https://www.bilibili.com/video/{vid}" + (f"?p={part}" if part > 1 else "")
                break
            if host not in SHORT_HOSTS | {"www.bilibili.com", "m.bilibili.com", "bilibili.com", "bili.im"}:
                break
            location = ""
            for timeout in (5, 7):
                try:
                    async with client.stream("GET", url, headers={"User-Agent": "Mozilla/5.0", "Referer": "https://www.bilibili.com/"},
                                             follow_redirects=False, timeout=timeout) as response:
                        if response.is_redirect:
                            location = response.headers.get("location") or ""
                    break
                except httpx.TimeoutException:
                    continue
            if not location:
                break
            url = urljoin(url, location)
    except (httpx.HTTPError, ValueError):
        pass
    return ""


async def fetch_video_asset(client: httpx.AsyncClient, url: str, *, use_cache: bool = True) -> VideoAsset:
    """获取 YouTube / B站 VideoAsset，优先使用缓存和 Tier 1 无下载字幕接口。"""
    original_url = url
    if (urlparse(url).hostname or "").lower() in SHORT_HOSTS:
        url = await expand_video_short_link(client, url)
        if not url:
            return VideoAsset("Bilibili", "", original_url, access_status="FALLBACK", note="B站短链未能解析至原视频。")
    cid = canonical_video_id(url)
    if use_cache and cid:
        try:
            from clip_store import get_store, store_available
            if store_available() and (cached := get_store().get_video_cache(cid)):
                cached_asset = VideoAsset.from_cache_dict(cached)
                if cached_asset.source_type != "Bilibili" or cached_asset.player_cid:
                    return cached_asset
        except Exception:
            pass

    host = (urlparse(url).hostname or "").lower()
    if host in {"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be"}:
        asset = await _fetch_youtube_asset(client, url)
    elif host in BILI_HOSTS:
        asset = await _fetch_bilibili_asset(client, url)
    else:
        return VideoAsset("Web", "", original_url, access_status="FALLBACK", note="未识别的视频来源。")
    if not asset.chapters and (asset.source_type != "Bilibili" or asset.part == 1):
        asset.chapters = description_chapters(asset.description)

    if use_cache and cid and asset.access_status in {"PASS", "PARTIAL"}:
        try:
            from clip_store import get_store, store_available
            if store_available():
                get_store().set_video_cache(cid, asset.to_cache_dict())
        except Exception:
            pass
    return asset


async def fetch_video_as_fetch_result(client: httpx.AsyncClient, url: str):
    from router import FetchResult
    asset = await fetch_video_asset(client, url)
    return FetchResult(
        source_type=asset.source_type,
        clean_url=asset.url,
        title=asset.title or url,
        content=asset.render_archive_text(),
        status=asset.access_status,
        note=asset.note,
        channel=f"{asset.source_type} 字幕/API",
        fetch_tier="Video-Pipeline",
    )


def extract_frames_from_file(video_path: Path, target_secs: list[int]) -> list[tuple[int, bytes, str]]:
    """Compatibility entry for general (untargeted) direct video summaries."""
    limits = replace(VideoLimits.from_env(), max_steps=8)
    steps = [{"start_sec": max(0, int(sec)), "end_sec": max(0, int(sec)) + 1} for sec in target_secs[:8]]
    frames, _, _ = render_steps(video_path, steps, "frames", limits)
    seen = set()
    unique = []
    for item in frames:
        key = hashlib.sha256(item[1]).digest()
        if key not in seen:
            unique.append(item)
            seen.add(key)
    return unique


def extract_frames_from_bytes(video_bytes: bytes, suffix: str, duration_sec: int | None = None,
                              max_frames: int = 8) -> list[tuple[int, bytes, str]]:
    if not video_bytes or not shutil.which("ffmpeg"):
        return []
    duration = max(1, int(duration_sec or 60))
    count = min(8, max(1, int(max_frames)))
    targets = list(range(min(1, duration - 1), duration, max(1, duration // count)))[:count]
    with tempfile.TemporaryDirectory() as tmpdir:
        path = Path(tmpdir) / "source"
        path.write_bytes(video_bytes)
        return extract_frames_from_file(path, targets)


def extract_audio_from_bytes(video_bytes: bytes, suffix: str, max_seconds: int) -> bytes:
    """Mono 16 kHz 32 kbps MP3 of the first max_seconds, so a generic save can hear the narration.

    Returns b"" when there is no audio track, ffmpeg is missing or decoding fails. About 240 KB a minute.
    """
    ffmpeg = shutil.which("ffmpeg")
    if not video_bytes or max_seconds <= 0 or not ffmpeg:
        return b""
    safe_suffix = suffix if re.fullmatch(r"\.[A-Za-z0-9]{1,5}", suffix or "") else ""
    with tempfile.TemporaryDirectory() as tmpdir:
        source = Path(tmpdir) / f"source{safe_suffix}"
        out = Path(tmpdir) / "audio.mp3"
        source.write_bytes(video_bytes)
        try:
            subprocess.run([ffmpeg, "-nostdin", "-v", "error", "-threads", "1", "-protocol_whitelist", "file,pipe",
                            "-i", str(source), "-map", "0:a:0", "-vn", "-sn", "-t", str(int(max_seconds)),
                            "-ac", "1", "-ar", "16000", "-b:a", "32k", "-f", "mp3", str(out)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30, check=True)
            data = out.read_bytes()
        except (OSError, subprocess.SubprocessError):
            return b""
    # A silent or tiny track adds tokens without evidence.
    return data if len(data) > 4096 else b""


async def extract_link_keyframes(url: str, target_secs: list[int], duration_sec: int = 0) -> tuple[list[tuple[int, bytes, str]], str]:
    limits = VideoLimits.from_env()
    if not 0 < duration_sec <= limits.duration:
        return [], "片长未知或超过媒体处理上限，已保留时间依据。"
    platform = "YouTube" if _parse_youtube_id(url) else "Bilibili"
    with tempfile.TemporaryDirectory() as tmpdir:
        path = Path(tmpdir) / "source"
        async with httpx.AsyncClient() as client:
            note = await download_source(client, url, platform, path, limits)
        if note:
            return [], note
        steps = [{"start_sec": s, "end_sec": s + 1} for s in target_secs[:limits.max_steps]]
        frames, _, note = await asyncio.to_thread(render_steps, path, steps, "frames", limits)
        return frames, note


_asr_lock = asyncio.Lock()


async def _transcribe_local(path: Path) -> tuple[list[dict], str]:
    if not env("VIDEO_ASR_MODEL"):
        return [], ""
    if _asr_lock.locked():
        return [], "本机转写正在处理其他视频，可稍后重试。"
    async with _asr_lock:
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-c",
            "import json,sys; from pathlib import Path; from video_transcribe import transcribe; "
            "print(json.dumps(transcribe(Path(sys.argv[1]))[:12000], ensure_ascii=True))", str(path),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=90)
            if proc.returncode == 0 and len(stdout) <= 4 * 1024 * 1024:
                rows = json.loads(stdout)
                if isinstance(rows, list) and rows:
                    return rows, ""
        except (TimeoutError, ValueError):
            pass
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
    return [], "本机转写未在预算内取得可用结果。"


def _package(asset, selection, categories, user_note, frames, clips, media_note):
    from gemini_processor import AnalysisResult
    from classification_rules import choose_category, pending_category

    steps = selection.steps
    matched = choose_category(categories, url=asset.url, title=asset.title,
                              content=" ".join(s["title"] for s in steps), user_note=user_note)
    category = matched or pending_category(categories)
    for step in steps:
        if asset.url:
            step["timestamp_url"] = timestamp_link(asset.url, step["start_sec"])
    reasons = [n for n in (asset.note, selection.note, media_note) if n]
    if any(s.get("clip_seconds") and s.get("end_sec") and
           s["end_sec"] - s["start_sec"] > s["clip_seconds"] for s in steps):
        reasons.append("标题标注来源区间，附件为该区间内的短预览。")
    issues = [(i, s["media_issue"]) for i, s in enumerate(steps, 1) if s.get("media_issue")]
    if issues:
        # Name what is incomplete instead of reporting PASS on a 1-second clip.
        reasons.append(f"已定位 {len(steps)}/{len(steps)}，完整示范 {len(steps) - len(issues)}/{len(steps)}：" +
                       "；".join(f"第 {i} 项{text}" for i, text in issues))
    status = ("PASS" if not selection.note and not media_note and not issues and asset.access_status != "FALLBACK"
              else "PARTIAL") if steps else ("PARTIAL" if asset.title or asset.access_status != "FALLBACK" else "FALLBACK")
    counts = [(sum("frame_index" in s for s in steps), "张截图"), (sum("sheet_index" in s for s in steps), "张分解图"),
              (sum("gif_index" in s or ("clip_index" in s and s.get("clip_mime") == "image/gif") for s in steps), "段动图"),
              (sum("clip_index" in s and s.get("clip_mime") != "image/gif" for s in steps), "段短片")]
    made = "、".join(f"{n} {label}" for n, label in counts if n) or "0 张截图、0 段短片"
    return {
        "asset": asset, "result": AnalysisResult(
            title=(asset.title or "视频动作归档")[:80], category=category["name"], tags=["视频教程"],
            summary=(f"根据指令找到 {len(steps)} 个有时间依据的位置，提取 {made}。"
                     if steps else "已保存来源和归档要求，等待可验证的时间定位。"),
            key_points=[f"[{format_timestamp(s['start_sec'])}] {s['title']}" for s in steps],
            extracted_text="\n".join(s["explanation"] for s in steps), entity_type="视频教程/访谈",
        ), "status": status, "note": "；".join(dict.fromkeys(reasons)), "steps": steps, "frames": frames, "clips": clips,
    }


def render_video_blocks_with_uploads(steps: list[dict], upload_ids: dict[int, str]) -> list[dict]:
    return build_video_step_blocks(steps, upload_ids)

_ocr_lock = asyncio.Lock()


async def _screen_evidence(path, asset, user_note, limits):
    from video_ocr import read_screen_text
    if _ocr_lock.locked():
        return None, "画面文字识别正在处理其他视频，可稍后重试。"
    async with _ocr_lock:
        try:
            rows = await asyncio.to_thread(read_screen_text, path, asset.duration_sec)
        except (OSError, ValueError, RuntimeError):
            rows = []
    if rows:
        found = select_steps(user_note, rows, asset.chapters, asset.duration_sec, limits.max_steps,
                             caption_source="画面文字（OCR）", source_title=asset.title)
        if found.steps:
            return found, ""
    return None, "本次画面文字识别未找到匹配的时间依据。"


async def analyze_instruction_video(client: httpx.AsyncClient, url: str, user_note: str,
                                    categories: list[dict]) -> dict | None:
    if classify_video_intent(user_note) != "visual_steps":
        return None
    limits = VideoLimits.from_env()
    asset = await fetch_video_asset(client, url)
    mode = media_mode(user_note)
    selection = select_steps(user_note, asset.transcript_segments, asset.chapters, asset.duration_sec, limits.max_steps, source_title=asset.title)
    frames, clips, notes = [], [], []
    can_download = bool(asset.canonical_id and 0 < asset.duration_sec <= limits.duration)
    if mode == "timestamps":
        return _package(asset, selection, categories, user_note, frames, clips, "")
    ocr_enabled = env("VIDEO_OCR_ENABLED", "true").casefold() not in {"false", "0", "off"}
    if not selection.steps and (SPAN.search(clean_instruction(user_note)) or (not ocr_enabled and not env("VIDEO_ASR_MODEL"))):
        return _package(asset, selection, categories, user_note, frames, clips, "")
    if not can_download:
        reason = (f"片长 {asset.duration_sec} 秒，超过媒体处理上限 {limits.duration} 秒。"
                  if asset.duration_sec > limits.duration else "未能读取视频信息或片长，可将视频文件直接发给机器人并附上要求。")
        return _package(asset, selection, categories, user_note, frames, clips, reason)
    if selection.steps and mode == "frames" and asset.source_type == "YouTube":
        targets = [s["start_sec"] for s in selection.steps]
        frames, note = await extract_link_keyframes(asset.url, targets, asset.duration_sec)
        by_sec = {sec: i for i, (sec, _, _) in enumerate(frames)}
        for s in selection.steps:
            if s["start_sec"] in by_sec:
                s.update(frame_index=by_sec[s["start_sec"]], frame_sec=s["start_sec"])
        return _package(asset, selection, categories, user_note, frames, clips, note)

    with tempfile.TemporaryDirectory() as tmpdir:
        path = Path(tmpdir) / "video"
        budget = MediaBudget()
        media_note = await download_source(client, asset.url, asset.source_type, path, limits, cid=asset.player_cid, budget=budget)
        if media_note:
            notes.append(media_note + " 可直接发送视频文件并附上相同要求。")
        if not selection.steps and not media_note and ocr_enabled:
            found, note = await _screen_evidence(path, asset, user_note, limits)
            if found:
                selection = found
            elif note:
                notes.append(note)
        if not selection.steps and env("VIDEO_ASR_MODEL") and not media_note:
            # The selected low-resolution stream is usually video-only (DASH).
            audio = Path(tmpdir) / "audio"
            audio_note = await download_source(client, asset.url, asset.source_type, audio, limits,
                                               audio_only=True, cid=asset.player_cid, budget=budget)
            rows, note = ([], audio_note) if audio_note else await _transcribe_local(audio)
            if rows:
                selection = select_steps(user_note, rows, asset.chapters, asset.duration_sec, limits.max_steps,
                                         caption_source="本机语音转写", source_title=asset.title)
            if note:
                notes.append(note)
        if selection.steps and not media_note:
            frames, clips, note = await asyncio.to_thread(render_steps, path, selection.steps, mode, limits)
            if note:
                notes.append(note)
    return _package(asset, selection, categories, user_note, frames, clips, "；".join(notes))


async def analyze_local_instruction_video(video_bytes: bytes, filename: str, duration_sec: int | None,
                                          user_note: str, categories: list[dict]) -> dict | None:
    if classify_video_intent(user_note) != "visual_steps":
        return None
    asset = VideoAsset("Telegram", "", "", title=filename or "Telegram 视频", duration_sec=int(duration_sec or 0))
    limits = VideoLimits.from_env()
    selection = select_steps(user_note, [], [], asset.duration_sec, limits.max_steps)
    frames, clips, notes = [], [], []
    mode = media_mode(user_note)
    explicit = SPAN.search(clean_instruction(user_note))
    if mode == "timestamps" and (explicit or not video_bytes):
        return _package(asset, selection, categories, user_note, frames, clips, "")
    if not video_bytes or len(video_bytes) > limits.media_bytes:
        notes.append("视频数据超出本次处理条件，已保留原始附件信息。")
    else:
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "source"
            path.write_bytes(video_bytes)
            duration, asset.chapters = await asyncio.to_thread(inspect_local, path)
            asset.duration_sec = duration or asset.duration_sec
            selection = select_steps(user_note, [], asset.chapters, asset.duration_sec, limits.max_steps, source_title=asset.title)
            if explicit and not selection.steps:
                return _package(asset, selection, categories, user_note, frames, clips, "")
            if not 0 < asset.duration_sec <= limits.duration:
                reason = (f"片长 {asset.duration_sec} 秒，超过媒体处理上限 {limits.duration} 秒。"
                          if asset.duration_sec else "无法读取本地视频片长，已保留来源。")
                return _package(asset, selection, categories, user_note, frames, clips, reason)
            if not explicit:
                asset.transcript_segments = await asyncio.to_thread(embedded_subtitles, path, asset.duration_sec)
                if asset.transcript_segments:
                    selection = select_steps(user_note, asset.transcript_segments, asset.chapters,
                                             asset.duration_sec, limits.max_steps,
                                             caption_source="内嵌字幕", source_title=asset.title)
            if mode == "timestamps":
                return _package(asset, selection, categories, user_note, frames, clips, "")
            if not selection.steps and env("VIDEO_OCR_ENABLED", "true").casefold() not in {"false", "0", "off"}:
                found, note = await _screen_evidence(path, asset, user_note, limits)
                if found:
                    selection = found
                elif note:
                    notes.append(note)
            if not selection.steps and env("VIDEO_ASR_MODEL"):
                rows, note = await _transcribe_local(path)
                selection = select_steps(user_note, rows, asset.chapters, asset.duration_sec, limits.max_steps,
                                         caption_source="本机语音转写", source_title=asset.title)
                if note:
                    notes.append(note)
            if selection.steps:
                frames, clips, note = await asyncio.to_thread(render_steps, path, selection.steps, mode, limits)
                if note:
                    notes.append(note)
    return _package(asset, selection, categories, user_note, frames, clips, "；".join(notes))
