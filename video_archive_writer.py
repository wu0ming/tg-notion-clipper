"""Bind a Telegram user's request to its source and attach verified video evidence to Notion."""
from dataclasses import dataclass
import logging
import re
from urllib.parse import urlsplit

import httpx

from config import env
from classification_rules import choose_category, pending_category
from gemini_processor import AnalysisResult
from notion_writer import _get_client as notion_client, upload_file
from telegram_media import TelegramMedia, TelegramMediaLimit, download_media, extract_media
from telegram_source import explicit_note, forward_source
from utils import build_video_step_blocks, detect_source, extract_url, format_timestamp, rich_text
import video_pipeline
from video_evidence import SPAN, clean_instruction
from video_render import VideoLimits, media_mode

log = logging.getLogger("clipper")

_SHARE_TITLE = re.compile(r"【(?P<title>[^【】\n]*?)[-－–—]\s*(?:哔哩哔哩|bilibili)\s*】", re.I)


def strip_share_title(text: str) -> str:
    return _SHARE_TITLE.sub("", text).strip()


@dataclass
class VideoRequest:
    instruction: str
    source_message: dict
    source_text: str
    url: str
    media: TelegramMedia | None

    def supplied_title(self) -> str:
        if self.media:
            return self.media.file_name
        match = _SHARE_TITLE.search(self.source_text)
        return match.group("title").strip() if match else ""


def requested_video(text: str, entities: list | None, message: dict, media: TelegramMedia | None) -> VideoRequest | None:
    # A channel's caption can describe exercises or even contain commands; only the sender can request work.
    if forward_source(message):
        return None
    url, rest = extract_url(text, entities)
    source_message, source_text = message, text
    if not media and not url and (target := message.get("reply_to_message")):
        sender = (message.get("from") or {}).get("id")
        chat = (message.get("chat") or {}).get("id")
        if sender is None or chat is None or sender != (target.get("from") or {}).get("id") or chat != (target.get("chat") or {}).get("id"):
            return None
        source_message = target
        source_text = target.get("text") or target.get("caption") or ""
        media = extract_media(target)
        url, _ = extract_url(source_text, target.get("entities") or target.get("caption_entities"))
        rest = text
    if media and media.input_type != "Video":
        return None
    if not media:
        try:
            parsed = urlsplit(url or "")
            if (parsed.scheme not in {"https", "http"} or parsed.username or parsed.password
                    or parsed.port not in {None, 80, 443} or detect_source(url or "") not in {"Bilibili", "YouTube"}):
                return None
        except ValueError:
            return None
    instruction = strip_share_title(rest)
    instruction = explicit_note(instruction) or instruction
    if video_pipeline.classify_video_intent(instruction) != "visual_steps":
        return None
    return VideoRequest(instruction, source_message, source_text, url if not media else "", media)


async def prepare_video(request: VideoRequest, client: httpx.AsyncClient, categories: list[dict]) -> dict:
    """A failed media fetch still produces a searchable record containing the original instruction."""
    try:
        if request.media:
            media = request.media
            data = b""
            if media_mode(request.instruction) != "timestamps" or not SPAN.search(clean_instruction(request.instruction)):
                data = await download_media(client, env("TELEGRAM_BOT_TOKEN"), media,
                                            max_bytes=VideoLimits.from_env().media_bytes)
            return await video_pipeline.analyze_local_instruction_video(
                data, media.file_name, media.duration, request.instruction, categories,
            )
        output = await video_pipeline.analyze_instruction_video(client, request.url, request.instruction, categories)
        if output is not None:
            return output
        note = "未能解析视频指令"
    except TelegramMediaLimit as exc:
        note = str(exc)
    except ValueError:
        note = "视频信息或时间范围无效"
    except Exception as exc:
        note = f"视频暂时无法处理（{type(exc).__name__}）"
        log.warning("prepare_video 异常降级：exc=%s", type(exc).__name__)
    title = request.supplied_title() or "视频定位待处理"
    asset = video_pipeline.VideoAsset(
        source_type="Telegram" if request.media else detect_source(request.url), canonical_id="",
        title=title, url=request.url, duration_sec=(request.media.duration or 0) if request.media else 0,
    )
    rule = choose_category(categories, url=request.url, title=title, user_note=request.instruction) or pending_category(categories)
    result = AnalysisResult(title=title[:100], category=rule["name"],
                            tags=["视频", "待定位"], summary="已保存归档要求和视频来源，尚未定位到动作。", key_points=[])
    return {"asset": asset, "result": result, "status": "FALLBACK", "steps": [], "frames": [], "clips": [], "note": note}


async def evidence_blocks(request: VideoRequest, output: dict, token: str) -> tuple[list[dict], list[str]]:
    blocks = [{"object": "block", "type": "callout", "callout": {
        "rich_text": rich_text(f"视频归档要求：{request.instruction}"),
        "icon": {"type": "emoji", "emoji": "🎬"},
    }}]
    if mid := request.source_message.get("message_id"):
        blocks.append({"object": "block", "type": "paragraph", "paragraph": {
            "rich_text": rich_text(f"Telegram 原消息编号 {mid}"),
        }})
    warnings = []
    uploads = {}
    # frames holds cover frames and breakdown sheets; clips holds MP4s and GIFs (see render_steps).
    for kind, fields_, extension in (("frames", ("frame_index", "sheet_index"), "jpg"),
                                     ("clips", ("clip_index", "gif_index"), "mp4")):
        ids = {}
        roles = {step.get(f): f for step in output["steps"] for f in fields_ if step.get(f) is not None}
        for idx, (sec, data, mime) in enumerate(output.get(kind, [])):
            if idx not in roles:
                continue
            gif = mime == "image/gif"
            name = {"sheet_index": "分解图", "frame_index": "截图", "gif_index": "动图"}.get(roles[idx], "动图" if gif else "短片")
            stem = {"sheet_index": "sheet", "gif_index": "gif"}.get(roles[idx], kind)
            try:
                ext = "gif" if gif else extension
                ids[idx] = await upload_file(notion_client(), (data, mime, f"{stem}-{sec}s.{ext}"), token=token)
            except Exception as exc:
                warnings.append(f"{format_timestamp(sec)} {name}未上传（{type(exc).__name__}）")
        uploads[kind] = ids
    blocks.extend(build_video_step_blocks(output["steps"], uploads["frames"], uploads["clips"]))
    return blocks, warnings
