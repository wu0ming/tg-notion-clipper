"""
Description: Telegram Bot Webhook 入口（部署于 Google Cloud Run）+ 本地轮询共用的消息处理流水线
Changelog:
- v1.0–v2.3: 同步请求处理、update_id 去重、Notion 动态分类、URL 预查重、转发来源隔离、GitHub 结构化抓取、Flash-Lite 成本控制
- v2.4–v3.0 (2026-11):
  - #5 Telegram 图文相册聚合与轻量知识单元拆分、跨来源 ProjectKey 增量合并
  - #2/#4 共享视频文件与视频链接按需拆解/关键帧流水线
  - #3 多用户独立 Notion 知识库上下文隔离
  - #11 六类实体感知模板与 PDF 文本层优先
  - #12 Telegram Inline Keyboard 交互纠偏、/find /recent /stats 命令与 FTS5 索引同步
  - #13 统一 /ingest 入口、持久任务队列与租户月度额度控制
"""
import asyncio
import base64
import contextvars
import hashlib
import hmac
import json
import logging
import os
import re
import traceback
from collections import OrderedDict
from contextlib import asynccontextmanager
from dataclasses import fields
from datetime import datetime, timezone
from weakref import WeakValueDictionary

import httpx
from fastapi import FastAPI, Header, HTTPException, Request
from pydantic import BaseModel, Field, ValidationError

from album_aggregator import (
    KnowledgeUnit,
    combine_unit_materials,
    coordinator as album_coordinator,
    parse_album_member,
    plan_knowledge_units,
    strip_control_hashtags,
)
from browser_clipper import BrowserClip, MAX_CLIP_BYTES, archive_browser_clip, authorized_clip, clip_token_user, issue_clip_token
from category_config import get_categories
from classification_rules import choose_category, local_archive_requested, pending_category
from clip_store import get_store, store_available
from cloud_usage import cloud_usage_since
from durable_delivery import QueueEntry, accept_update, delivery_mode, enqueue, mount_worker, validate_delivery
from config import UserContext, env, resolve_user_context
from gemini_processor import AnalysisResult, analyze_content, plan_album_units_llm, recover_web
from notion_writer import (
    _clean_id,
    NotionError,
    append_telegram_note,
    close_client,
    enrich_notion_page,
    fetch_page_content,
    find_existing,
    find_existing_page,
    get_page_summary,
    notion_archive_stats,
    query_notion_clips,
    save_to_notion,
    update_page_tags,
)
from router import FetchResult, smart_fetch
from telegram_media import TelegramMedia, download_media, extract_media, extract_pdf_text_layer
from telegram_archive import (
    ARCHIVE_TIMEOUT, LEASE_SECONDS, MAX_ATTEMPTS, AnalysisUncertain, ArchiveJob,
    StateUnavailable, checkpoint, current_job, now, retry_delay, task_key,
)
from telegram_source import explicit_note, forward_source
from template_config import get_template
from prompt_config import PROMPT_PAGE_TITLE, get_clip_prompt
from utils import (
    URL_RE,
    clean_tags,
    extract_project_key,
    extract_url,
    format_timestamp,
    normalize_url,
    truncate,
    url_fingerprint,
)
from video_archive_writer import VideoRequest, evidence_blocks, prepare_video, requested_video, strip_share_title
from video_pipeline import VideoAsset, extract_audio_from_bytes, extract_frames_from_bytes


class _CloudRunFormatter(logging.Formatter):
    """Cloud Run 环境下输出单行 JSON，便于 Cloud Logging 按 severity 和字段检索"""
    def format(self, record: logging.LogRecord) -> str:
        payload = {"severity": record.levelname, "message": record.getMessage(), "logger": record.name}
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


def _setup_logging() -> None:
    handler = logging.StreamHandler()
    if os.environ.get("K_SERVICE"):
        handler.setFormatter(_CloudRunFormatter())
    else:
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
    # httpx 默认把完整请求 URL 写进 INFO 日志，Telegram 的 URL 里带 Bot Token，会泄露到 Cloud Logging
    for _name in ("httpx", "httpcore"):
        logging.getLogger(_name).setLevel(logging.WARNING)


_setup_logging()
log = logging.getLogger("clipper")


def _safe_failure(exc: BaseException) -> str:
    """Keep stack locations while treating arbitrary exception text as private input."""
    parts = []
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        message = str(exc)
        # Some Python exceptions embed the offending input, which can be a secret
        # or private clip. Keep only known fixed diagnostics; never log the value.
        if re.match(r"^invalid literal for int\(\) with base \d+: ", message):
            message = message.split(":", 1)[0] + ": [redacted]"
        elif isinstance(exc, NotionError) and exc.code is not None:
            message = f"Notion HTTP {exc.code}: [redacted]"
        elif isinstance(exc, json.JSONDecodeError):
            message = f"invalid JSON at line {exc.lineno}, column {exc.colno}"
        elif message in {"Telegram 未返回可下载的附件路径", "Telegram 返回了一个空附件"}:
            pass
        else:
            message = "[redacted]"
        frames = traceback.extract_tb(exc.__traceback__)
        locations = " > ".join(f"{os.path.basename(f.filename)}:{f.lineno}:{f.name}" for f in frames[-30:])
        parts.append(f"{type(exc).__name__}: {message}; stack={locations or '[unavailable]'}")
        exc = exc.__cause__ or (None if exc.__suppress_context__ else exc.__context__)
    return " | caused by: ".join(parts)

_tg_client: httpx.AsyncClient | None = None
_tg_loop: asyncio.AbstractEventLoop | None = None


def _get_tg_client() -> httpx.AsyncClient:
    """获取当前事件循环对应的 Telegram httpx 连接池"""
    global _tg_client, _tg_loop
    loop = asyncio.get_running_loop()
    if _tg_client is None or _tg_client.is_closed or _tg_loop is not loop:
        _tg_client = httpx.AsyncClient()
        _tg_loop = loop
    return _tg_client


async def _close_tg_client() -> None:
    global _tg_client, _tg_loop
    if _tg_client and not _tg_client.is_closed:
        await _tg_client.aclose()
    _tg_client = None
    _tg_loop = None


@asynccontextmanager
async def lifespan(app_instance):
    validate_delivery()
    yield
    await _close_tg_client()
    await close_client()


app = FastAPI(title="tg-notion-clipper", lifespan=lifespan)

_seen_updates: "OrderedDict[int, None]" = OrderedDict()
_inflight_updates: set[int] = set()
_lock = asyncio.Lock()
_archive_slots: asyncio.Semaphore | None = None
_archive_loop: asyncio.AbstractEventLoop | None = None
_url_locks: WeakValueDictionary[tuple[asyncio.AbstractEventLoop, str], asyncio.Lock] = WeakValueDictionary()
_active_user_ctx: contextvars.ContextVar[UserContext | None] = contextvars.ContextVar("active_user_ctx", default=None)

HELP_TEXT = (
    "📎 怎么剪藏\n"
    "直接发或转发文字、链接、图片、相册、语音、视频或 PDF，我会分类打标并保存到 Notion。\n"
    "· 可附「批注：内容」和 #标签；相册支持 #合并 / #拆分。\n"
    "· 视频可附要求，例如「只归档靠墙静蹲的片段，保留截图」。也可转发后回复视频提出要求。\n"
    "· 回复原视频试试 /video 只要第2和第4个动作，附截图和短片，或 /video 00:03-00:06 动图。\n"
    "· 回复自己已归档的原消息，发「批注：内容」可补充笔记。链接无法识别时，会按原文和可用附件整理。\n\n"
    "⏳ 查进度和恢复\n"
    "归档完成后，原进度消息会更新并附上 Notion 链接。\n"
    "· /queue <任务编号> 查看状态、尝试次数和已归档的链接。\n"
    "· /retryclip <任务编号> 按失败回执提示，在原会话恢复任务，无需重新转发。\n"
    "· 👀 已接收或处理中 · 👌 已归档 · 👍 已收录 · 🤔 降级留存 · 👎 归档未完成\n\n"
    "🔎 查找和设置\n"
    "· /find 关键词 搜索归档 · /recent [数量] 查看最近归档（默认 5 条）\n"
    "· /stats 查看近 7 天归档和 AI 用量 · /retag <页面ID> 标签1 标签2 修改标签\n"
    "· /categories 查看分类 · /template 查看模板 · /reload 重新读取 Notion 配置\n"
    "· /prompt 在私聊打开 Notion，可编辑主提示词和素材消息模板\n"
    "· /clipkey 在私聊获取浏览器剪藏配对码 · /id 查看 Telegram 数字 ID"
)


def _store_enabled() -> bool:
    return store_available() and (bool(env("CLIPPER_DB_PATH")) or env("NOTION_TOKEN") not in {"", "x"})


def _maybe_store():
    return get_store() if _store_enabled() else None


def _ctx_scope(ctx: UserContext | None) -> dict | None:
    return ctx.notion_scope() if ctx is not None else None


async def tg_call(method: str, payload: dict) -> dict | None:
    token = env("TELEGRAM_BOT_TOKEN")
    try:
        client = _get_tg_client()
        response = await client.post(
            f"https://api.telegram.org/bot{token}/{method}",
            json=payload,
            timeout=2.0 if method in {"setMessageReaction", "sendChatAction", "answerCallbackQuery"} else 5.0,
        )
        data = response.json()
        if response.is_success and data.get("ok"):
            return data
        if method == "editMessageText" and "message is not modified" in str(data.get("description", "")).lower():
            return {"ok": True}
        log.warning("Telegram %s 调用失败：HTTP %s", method, response.status_code)
    except Exception as exc:
        log.warning("Telegram %s 调用失败：%s", method, type(exc).__name__)
    return None


async def reply(chat_id: int, text: str, reply_to: int | None = None, reply_markup: dict | None = None) -> int | None:
    payload: dict = {"chat_id": chat_id, "text": truncate(text, 4000), "disable_web_page_preview": True}
    if reply_to:
        payload["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
    if reply_markup:
        payload["reply_markup"] = reply_markup
    response = await tg_call("sendMessage", payload)
    return (response.get("result") or {}).get("message_id") if response else None


async def set_reaction(chat_id: int, message_id: int | None, emoji: str) -> None:
    if message_id:
        await tg_call("setMessageReaction", {"chat_id": chat_id, "message_id": message_id,
                                              "reaction": [{"type": "emoji", "emoji": emoji}]})


def build_clip_keyboard(clip_id: str, *, is_duplicate: bool = False, has_url: bool = False) -> dict | None:
    if not clip_id:
        return None
    if is_duplicate:
        return {"inline_keyboard": [[
            {"text": "📝 追加批注", "callback_data": f"note:{clip_id}"},
            {"text": "🔄 强制重抓", "callback_data": f"refetch:{clip_id}"},
        ]]}
    row = [
        {"text": "🔍 精读升级", "callback_data": f"deep:{clip_id}"},
        {"text": "🏷️ 改标签", "callback_data": f"tag:{clip_id}"},
        {"text": "📝 追加批注", "callback_data": f"note:{clip_id}"},
    ]
    if has_url:
        row.append({"text": "🔄 重抓", "callback_data": f"refetch:{clip_id}"})
    return {"inline_keyboard": [row[:3], row[3:]] if len(row) > 3 else [row]}


def _slots() -> asyncio.Semaphore:
    global _archive_slots, _archive_loop
    loop = asyncio.get_running_loop()
    if _archive_loop is not loop:
        _archive_slots = asyncio.Semaphore(3)
        _archive_loop = loop
    return _archive_slots


async def _claim_update(update_id: int) -> str:
    async with _lock:
        if update_id in _seen_updates:
            return "done"
        if update_id in _inflight_updates:
            return "busy"
        _inflight_updates.add(update_id)
        return "claimed"


async def _finish_update(update_id: int, completed: bool) -> None:
    async with _lock:
        _inflight_updates.discard(update_id)
        if completed:
            _seen_updates[update_id] = None
            while len(_seen_updates) > 500:
                _seen_updates.popitem(last=False)


async def _find_duplicate(url: str, *, scope: dict | None = None, project_key: str = "") -> str | None:
    if not url and not project_key:
        return None
    if store := _maybe_store():
        tenant_id = (scope or {}).get("tenant_id", 0)
        if hit := store.find_match(tenant_id=tenant_id, canonical_url=url, project_key=project_key):
            return hit["page_url"]
    try:
        find_kwargs = {"scope": scope} if scope is not None else {}
        if project_key:
            find_kwargs["project_key"] = project_key
        existing = await find_existing(url, **find_kwargs)
        has_inbox = bool(scope.get("inbox_db")) if scope is not None else bool(env("NOTION_DB_INBOX"))
        if existing or not has_inbox:
            return existing
        return await find_existing(url, inbox=True, **find_kwargs)
    except Exception as exc:
        log.warning("Notion 预查重失败：%s", type(exc).__name__)
        return None


def _duplicate_receipt(url: str) -> tuple[str, str]:
    return f"♻️ 该链接已归档过，跳过重复写入：\n{url}", "👍"


async def _budget_status(ctx: UserContext | None) -> tuple[bool, str]:
    """检查租户月度预算（80% 提醒，100% 按策略降级或停止付费）。"""
    if ctx is None or ctx.monthly_budget_usd <= 0:
        return False, ""
    if env("TELEGRAM_STATE_BUCKET"):
        month = datetime.now(timezone.utc).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        try:
            spent = (await cloud_usage_since(ctx.user_id, month.timestamp()))["cost_usd"]
        except Exception as exc:
            log.warning("Gemini budget lookup failed: %s", type(exc).__name__)
            return True, "暂时无法核对本月模型用量，已暂停付费分析。"
    elif os.environ.get("K_SERVICE"):
        return True, "尚未配置持久模型用量存储，已暂停付费分析。"
    elif store := _maybe_store():
        spent = store.monthly_spend(ctx.user_id)
    else:
        return False, ""
    ratio = spent / ctx.monthly_budget_usd
    if ratio >= 1.0:
        return True, f"本月额度已达上限（${spent:.4f} / ${ctx.monthly_budget_usd:.2f}）"
    if ratio >= 0.8:
        return False, f"额度提示：本月已用 {ratio * 100:.0f}%（${spent:.4f} / ${ctx.monthly_budget_usd:.2f}）"
    return False, ""


def _record_clip_index(ctx: UserContext | None, *, page_url: str, canonical_url: str, project_key: str,
                       telegram_key: str, album_key: str, result: AnalysisResult, source: str,
                       status: str, fetch_tier: str, content: str, user_note: str) -> str:
    store = _maybe_store()
    if not store or not page_url:
        return ""
    tenant_id = ctx.user_id if ctx is not None else 0
    try:
        return store.upsert_clip(
            page_id=_clean_id(page_url),
            page_url=page_url,
            tenant_id=tenant_id,
            canonical_url=canonical_url,
            url_hash=url_fingerprint(canonical_url) if canonical_url else "",
            project_key=project_key,
            telegram_key=telegram_key,
            album_key=album_key,
            title=result.title,
            category=result.category,
            entity_type=getattr(result, "entity_type", "通用"),
            tags=result.tags,
            source=source,
            status=status,
            fetch_tier=fetch_tier,
            summary=result.summary,
            content_preview=content[:10000],
            user_note=user_note,
        )
    except Exception:
        return ""


async def _cloud_stats_message(ctx: UserContext) -> str:
    async def archives():
        return await asyncio.wait_for(notion_archive_stats(days=7, scope=ctx.notion_scope()), timeout=12)

    async def usage():
        if not env("TELEGRAM_STATE_BUCKET"):
            return None
        return await asyncio.wait_for(cloud_usage_since(ctx.user_id, now() - 7 * 86400), timeout=10)

    archives_result, usage_result = await asyncio.gather(archives(), usage(), return_exceptions=True)
    lines = ["📊 近 7 天剪藏统计"]
    if isinstance(archives_result, Exception):
        log.warning("Notion stats read failed: %s", type(archives_result).__name__)
        lines.append("· Notion 归档：读取失败，请稍后重试")
    else:
        lines.extend([
            f"· Notion 归档：{archives_result['recent_clips']} 页（含收件箱）",
            f"· 状态：{archives_result['by_status'] or '无'}",
            f"· 抓取层级：{archives_result['by_tier'] or '无'}",
        ])
    if isinstance(usage_result, Exception):
        log.warning("Gemini stats read failed: %s", type(usage_result).__name__)
        lines.append("· Gemini 用量：持久存储读取失败，请稍后重试")
    elif usage_result is None:
        lines.append("· Gemini 用量：尚未配置持久记录")
    elif usage_result["calls"] == 0:
        lines.append("· Gemini 用量：近 7 天暂无持久记录")
    else:
        u = usage_result
        lines.extend([
            f"· Gemini 调用：{u['calls']} 次 | 输入 {u['prompt_tokens']} / 输出 {u['output_tokens']} / 思考 {u['thinking_tokens']} / 缓存 {u['cached_tokens']}",
            f"· 模型费用估算：${u['cost_usd']:.6f}",
        ])
    return "\n".join(lines)


async def _find_cross_source_page(url: str, project_key: str, scope: dict | None) -> dict | None:
    if not project_key:
        return None
    if store := _maybe_store():
        tenant_id = (scope or {}).get("tenant_id", 0)
        if hit := store.find_match(tenant_id=tenant_id, project_key=project_key):
            return {"id": hit["page_id"], "url": hit["page_url"]}
    db = (scope or {}).get("archive_db") if scope is not None else env("NOTION_DB_ARCHIVE")
    if not db:
        return None
    try:
        return await find_existing_page(project_key=project_key, scope=scope)
    except Exception as exc:
        log.warning("跨来源匹配查询失败：%s", type(exc).__name__)
        return None


async def _fetch_for_archive(url):
    key = hashlib.sha256(url.encode()).hexdigest()[:16]
    return await checkpoint(f"fetch:{key}", lambda: smart_fetch(url),
                            pack=lambda result: {f.name: getattr(result, f.name, f.default) for f in fields(FetchResult)},
                            unpack=lambda result: FetchResult(**result))


async def _analyze_for_archive(key, *args, **kwargs):
    return await checkpoint(f"analysis:{key}", lambda: analyze_content(*args, **kwargs), paid=True,
                            pack=lambda value: [value[0].model_dump(mode="json"), None, value[2]],
                            unpack=lambda value: (AnalysisResult.model_validate(value[0]), None, value[2]))


async def _recover_for_archive(url, note):
    key = hashlib.sha256(f"{url}\0{note}".encode()).hexdigest()[:16]
    return await checkpoint(f"recover:{key}", lambda: recover_web(url, note), paid=True)


def _pack_video(output):
    asset = output["asset"]
    return {**output,
            "asset": {f.name: getattr(asset, f.name) for f in fields(VideoAsset)
                      if f.name not in {"media_bytes", "keyframes"}},
            "result": output["result"].model_dump(mode="json"),
            **{kind: [[sec, base64.b64encode(data).decode("ascii"), mime] for sec, data, mime in output[kind]]
               for kind in ("frames", "clips")}}


def _unpack_video(output):
    return {**output, "asset": VideoAsset(**output["asset"]), "result": AnalysisResult.model_validate(output["result"]),
            **{kind: [(sec, base64.b64decode(data), mime) for sec, data, mime in output[kind]]
               for kind in ("frames", "clips")}}


async def _archive_requested_video(request: VideoRequest, message: dict, ctx: UserContext | None) -> tuple[str, str]:
    scope = _ctx_scope(ctx)
    chat_id = (message.get("chat") or {}).get("id")
    message_id = message.get("message_id")
    tg_key = f"{chat_id}:{message_id}" if chat_id is not None and message_id else ""
    if tg_key and not _has_archive_write() and (page := await find_existing_page(telegram_key=tg_key, scope=scope)):
        return _duplicate_receipt(page["url"])

    categories, _ = await get_categories(**({"config_db": ctx.config_db, "notion_token": ctx.notion_token} if ctx else {}))
    output = await checkpoint("video", lambda: prepare_video(request, _get_tg_client(), categories),
                              pack=_pack_video, unpack=_unpack_video, paid=True)
    asset, result, status = output["asset"], output["result"], output["status"]
    blocks, warnings = await checkpoint("video-evidence", lambda: evidence_blocks(request, output, ctx.notion_token if ctx else ""))
    if warnings and status == "PASS":
        status = "PARTIAL"
    note = "；".join(filter(None, [output.get("note", ""), *warnings]))
    source = asset.source_type
    url = asset.url if request.url else ""
    if request.url and not url:
        url = request.url
    media_info = request.media.metadata(request.source_message) if request.media else None
    if media_info:
        media_info["archive_note"] = "完整视频保留在 Telegram 原消息，可按上面的时间段回看。"
    forwarded = forward_source(request.source_message)
    if not asset.title and (supplied_title := request.supplied_title()):
        asset.title = supplied_title
        result.title = truncate(supplied_title, 100)
    # A targeted note contains only the matching evidence. The source link remains available for the full video.
    content = "\n".join(filter(None, (
        asset.title and f"视频标题：{asset.title}",
        asset.author and f"作者：{asset.author}",
        asset.duration_sec and f"时长：{format_timestamp(asset.duration_sec)}",
    )))
    clip_key = "" if tg_key else hashlib.sha256(f"video:{url}:{request.instruction}".encode()).hexdigest()
    tier = "Video-Evidence"
    write_warnings = []
    page_url, duplicate = await save_to_notion(
        result, source, url, status, content, "", note, inbox=not output["steps"] or status == "FALLBACK",
        input_type="Video" if request.media else "Link", fetch_tier=tier, original_url=request.url,
        telegram_message={"chat_id": chat_id, "message_id": message_id},
        forwarded_text=request.source_text if forwarded else "", forward_metadata=forwarded,
        media_metadata=media_info, extra_blocks=blocks, deduplicate_by_url=False, clip_key=clip_key,
        media_warnings=write_warnings, scope=scope,
    )
    if duplicate:
        return _duplicate_receipt(page_url)
    if write_warnings:
        if status == "PASS":
            status = "PARTIAL"
        note = "；".join(filter(None, [note, *write_warnings]))
    _record_clip_index(ctx, page_url=page_url, canonical_url=url, project_key="", telegram_key=tg_key,
                       album_key="", result=result, source=source, status=status, fetch_tier=tier,
                       content="\n".join((request.instruction, content, result.extracted_text or "")), user_note="")
    lines = [f"已归档至【{result.category}】 · {status}", result.title, result.summary]
    if note:
        lines.append(note)
    lines.append(f"Notion：{page_url}")
    return "\n".join(lines), "👌" if status == "PASS" else "🤔"


async def _archive_message(text: str, entities: list | None, message: dict,
                           media: TelegramMedia | None = None, *,
                           user_ctx: UserContext | None = None,
                           force_refetch: bool = False) -> tuple[str, str]:
    user_ctx = user_ctx if user_ctx is not None else _active_user_ctx.get()
    if instruction := requested_video(text, entities, message, media):
        return await _archive_requested_video(instruction, message, user_ctx)
    forward = forward_source(message)
    raw_url, accompanying = extract_url(text, entities)
    url = ""
    if raw_url:
        try:
            url = normalize_url(raw_url)
        except ValueError:
            return await _archive_clip(text, message, media, forward, None, text,
                                       user_ctx=user_ctx, force_refetch=force_refetch, invalid_url=raw_url)
    if not raw_url or media:
        return await _archive_clip(text, message, media, forward, raw_url, accompanying,
                                   user_ctx=user_ctx, force_refetch=force_refetch)

    has_new_material = bool(message.get("message_id") and (forward or accompanying))
    dedup = not has_new_material and not force_refetch
    if not url or not dedup:
        return await _archive_clip(text, message, media, forward, raw_url, accompanying,
                                   url=url, deduplicate_by_url=dedup,
                                   user_ctx=user_ctx, force_refetch=force_refetch)
    tenant_tag = user_ctx.user_id if user_ctx is not None else 0
    key = (asyncio.get_running_loop(), f"{tenant_tag}:{url}")
    lock = _url_locks.setdefault(key, asyncio.Lock())
    async with lock:
        return await _archive_clip(text, message, media, forward, raw_url, accompanying, url=url,
                                   user_ctx=user_ctx, force_refetch=force_refetch)


async def _archive_clip(text: str, message: dict, media: TelegramMedia | None, forward: dict,
                        raw_url: str | None, accompanying: str, *, url: str = "",
                        deduplicate_by_url: bool = True,
                        user_ctx: UserContext | None = None,
                        force_refetch: bool = False,
                        invalid_url: str = "") -> tuple[str, str]:
    scope = _ctx_scope(user_ctx)
    tenant_id = user_ctx.user_id if user_ctx is not None else 0
    cat_kwargs = {"config_db": user_ctx.config_db, "notion_token": user_ctx.notion_token} if user_ctx is not None else {}

    user_note = accompanying_text = ""
    if not forward and (media or raw_url):
        raw_user_text = text.strip() if media else strip_share_title(accompanying)
        if (note_text := explicit_note(raw_user_text)) is not None:
            user_note = strip_control_hashtags(note_text)
        else:
            user_note = strip_control_hashtags(raw_user_text)
    tag_text = "" if forward else (user_note if media or raw_url else text)
    user_tags = clean_tags(re.findall(r"(?<!\w)#([\w]+)", URL_RE.sub(" ", tag_text)), limit=5)

    title = channel = note = model = ""
    content, source = ("", "Telegram") if forward else (text, "Note")
    input_type, status, tier = "Text", "PASS", ""
    media_bytes = None
    attachment = None
    attachments_list: list[tuple[bytes, str, str]] = []
    analyze = True
    fetched_model_content = None
    reference_links = ()
    project_key = "" if invalid_url else extract_project_key(url or raw_url or "", text, source)
    explicit_split = bool(re.search(r"#独立\b|单独保存", tag_text))

    over_budget, budget_msg = await _budget_status(user_ctx)
    use_local = over_budget or local_archive_requested(user_tags)

    if media:
        source, title, input_type, tier = "Telegram", media.file_name, media.input_type, "Direct-Multimodal"
        content = ""
        try:
            media_bytes = await download_media(_get_tg_client(), env("TELEGRAM_BOT_TOKEN"), media)
            attachment = (media_bytes, media.mime_type, media.file_name)
            attachments_list.append(attachment)
        except ValueError as exc:
            note = f"附件未下载：{exc}"
            status, tier, analyze = "FALLBACK", "Tier4-Fallback", False
        except Exception as exc:
            note = f"附件下载失败（{type(exc).__name__}）"
            status, tier, analyze = "FALLBACK", "Tier4-Fallback", False
    elif raw_url:
        input_type = "Link"
        if deduplicate_by_url and not _has_archive_write():
            find_kwargs = {"scope": scope} if scope is not None else {}
            if duplicate := await _find_duplicate(url, **find_kwargs):
                return _duplicate_receipt(duplicate)

        try:
            fetched = await _fetch_for_archive(raw_url)
        except StateUnavailable:
            raise
        except Exception as exc:
            source, content, status, note = "Web", "", "FALLBACK", f"链接抓取失败（{type(exc).__name__}）"
        else:
            source, title, content, status, note = (fetched.source_type, fetched.title, fetched.content,
                                                   fetched.status, fetched.note)
            channel, tier = fetched.channel, fetched.fetch_tier
            fetched_model_content = getattr(fetched, "model_content", None)
            reference_links = getattr(fetched, "reference_links", ())
            if fetched.clean_url != url:
                url = fetched.clean_url
                if deduplicate_by_url and not _has_archive_write():
                    find_kwargs = {"scope": scope} if scope is not None else {}
                    if duplicate := await _find_duplicate(url, **find_kwargs):
                        return _duplicate_receipt(duplicate)
            project_key = extract_project_key(url, f"{text}\n{content}", source) or project_key
        if status == "NEEDS_GEMINI_WEB" and use_local:
            status, note = "FALLBACK", "已按本地归档或额度设置保留来源，网页正文暂缺"
        if status == "NEEDS_GEMINI_WEB":
            try:
                web_title, web_content, status, web_note = await _recover_for_archive(url, user_note or accompanying_text)
            except (StateUnavailable, AnalysisUncertain):
                raise
            except Exception as exc:
                web_title, web_content, status, web_note = "", "", "FALLBACK", f"Gemini 联网失败（{type(exc).__name__}）"
            note = "；".join(filter(None, (note, web_note)))
            if status in {"PASS", "PARTIAL"} and web_content:
                title, content, channel, tier = web_title or title, web_content, "Gemini 联网", "Tier3-GeminiWeb"
            else:
                status = "FALLBACK"
        if status == "FALLBACK":
            tier, analyze = "Tier4-Fallback", False

    if invalid_url:
        # This is source evidence for the normal content model, not a URL to fetch.
        if invalid_url not in text:
            content = "\n\n".join(filter(None, (content, f"【未验证链接，仅作原文参考】\n{invalid_url}")))
        note = "；".join(filter(None, (note, "链接格式无法识别，已保留原始内容")))
        if status == "PASS":
            status = "PARTIAL"
        if media and not media_bytes and (text.strip() or content):
            status, analyze = "PARTIAL", True
            if not forward and text.strip():
                content = "\n\n".join(filter(None, (text, content)))

    # PDF 优先文本层；视频分类只取有限预览图。
    model_media_parts: list[tuple[bytes, str]] | None = None
    model_media_bytes = media_bytes
    model_media_mime = media.mime_type if media else None
    if input_type == "PDF" and media_bytes:
        if pdf_text := extract_pdf_text_layer(media_bytes):
            content = pdf_text
            model_media_bytes = None
            model_media_mime = None
            note = "；".join(filter(None, (note, "PDF 优先提取文本层")))
    elif input_type == "Video" and media_bytes:
        # Generic saves never send the original video to a model. Explicit requests took the evidence route above.
        model_media_bytes = model_media_mime = None
        if not use_local:
            suffix = os.path.splitext(media.file_name)[1]
            frames = await asyncio.to_thread(extract_frames_from_bytes, media_bytes, suffix, media.duration, max_frames=3)
            # The narration usually carries what the frames cannot: a low-bitrate audio track costs
            # about 32 tokens a second and stays on the paid key with the rest of the private media.
            audio_limit = int(env("VIDEO_AUDIO_MAX_SEC", "600") or 0)
            audio = await asyncio.to_thread(extract_audio_from_bytes, media_bytes, suffix, audio_limit)
            model_media_parts = [(frame, mime) for _, frame, mime in frames] + ([(audio, "audio/mpeg")] if audio else [])
            if model_media_parts:
                tier = "Video-Keyframes"
                heard = (f"，附前 {min(int(media.duration or audio_limit), audio_limit)} 秒音轨" if audio else "")
                note = f"已抽取 {len(frames)} 张画面{heard}用于分类"
            else:
                model_media_parts = None
                content = f"文件名：{media.file_name}。无法解码预览画面，只能按文件名和随附文字分类。"

    if analyze and over_budget and (user_ctx and user_ctx.quota_policy == "stop"):
        note = "；".join(filter(None, (note, budget_msg)))
        status, tier, analyze = "AI_PENDING", "Tier4-Fallback", False

    if analyze:
        model_content = content if fetched_model_content is None else fetched_model_content
        if forward and text:
            model_content = "\n\n".join(filter(None, (f"【Telegram 转发内容】\n{text}", model_content)))
        is_public = bool(raw_url and not forward and not user_note and not accompanying_text and not media_bytes and not model_media_parts)
        req_key = f"tg:{tenant_id}:{message.get('message_id')}" if message.get("message_id") else ""
        try:
            a_kwargs: dict = {
                "media_bytes": model_media_bytes,
                "media_mime": model_media_mime,
                "input_type": input_type,
                "user_hashtags": user_tags,
            }
            if model_media_parts:
                a_kwargs["media_parts"] = model_media_parts
            if url:
                a_kwargs["url"] = url
            if is_public:
                a_kwargs["is_public_only"] = True
            if use_local:
                a_kwargs["local_only"] = True
            if user_ctx is not None:
                a_kwargs.update(tenant_id=tenant_id, request_key=req_key, archive_db=user_ctx.archive_db, **cat_kwargs)
            result, _, model = await _analyze_for_archive("single", source, title, model_content, user_note, status, **a_kwargs)
        except (StateUnavailable, AnalysisUncertain):
            raise
        except Exception as exc:
            log.warning("Gemini 分类暂不可用：%s", type(exc).__name__)
            note = "；".join(filter(None, (note, f"AI 分类暂不可用（{type(exc).__name__}）")))
            status, tier, analyze = "AI_PENDING", "Tier4-Fallback", False

    if not analyze:
        categories, _ = await get_categories(**cat_kwargs)
        fallback = choose_category(categories, url=url, title=title, content=content, user_note=user_note,
                                   user_hashtags=user_tags) or pending_category(categories)
        summary = "AI 分类暂不可用，已留存原始素材，待整理。" if status == "AI_PENDING" else "原始内容暂时无法读取，已留存可用素材。"
        result = AnalysisResult(
            title=truncate(title or text.strip() or url or "待整理归档", 40),
            category=fallback["name"],
            tags=clean_tags([*user_tags, "待整理"], limit=5),
            summary=summary,
            key_points=[],
        )

    # #5 跨批次、跨来源增量合并（例如先存 X 帖文，再存同一 GitHub 仓库时合并为一页）
    if not explicit_split and not force_refetch and project_key and (
        existing_page := await _find_cross_source_page(url, project_key, scope)
    ):
        source_key = f"tg-{message.get('chat', {}).get('id', 0)}-{message.get('message_id', 0)}" if message.get("message_id") else url_fingerprint(url)[:12]
        enrich_kwargs = {"scope": scope} if scope is not None else {}
        page_url, already_enriched = await enrich_notion_page(
            existing_page["url"],
            source_type=source,
            url=url or raw_url or "",
            raw_content=content,
            user_note=user_note,
            accompanying_text=accompanying_text,
            forwarded_text=text if forward else "",
            forward_metadata=forward,
            key_points=result.key_points,
            attachments=attachments_list,
            tags=result.tags,
            source_key=source_key,
            **enrich_kwargs,
        )
        if already_enriched:
            return _duplicate_receipt(page_url)
        _record_clip_index(
            user_ctx, page_url=page_url, canonical_url=url or existing_page["url"],
            project_key=project_key, telegram_key=f"{message.get('chat', {}).get('id')}:{message.get('message_id')}" if message.get("message_id") else "",
            album_key="", result=result, source=source, status=status, fetch_tier=tier,
            content=content, user_note=user_note or accompanying_text,
        )
        return (f"🔗 已按同一项目（{project_key}）增量合并至已有归档页：\n"
                f"新增来源：{source} · {status}\n标题：{result.title}\nNotion：{page_url}"), "👌"

    inbox = status in {"FALLBACK", "AI_PENDING"}
    media_metadata = media.metadata(message) if media else None
    if media_metadata is not None and not media_bytes:
        media_metadata["archive_note"] = "附件保留在 Telegram，未能下载原文件。"

    save_kwargs: dict = {
        "inbox": inbox,
        "input_type": input_type,
        "fetch_tier": tier,
        "original_url": raw_url or "",
        "media_metadata": media_metadata,
        "attachment": attachment,
        "telegram_message": {"chat_id": (message.get("chat") or {}).get("id"), "message_id": message.get("message_id")},
        "forwarded_text": text if forward else "",
        "forward_metadata": forward,
        "accompanying_text": accompanying_text,
        "deduplicate_by_url": deduplicate_by_url,
        "reference_links": reference_links,
    }
    if project_key:
        save_kwargs["project_key"] = project_key
    if scope is not None:
        save_kwargs["scope"] = scope

    page_url, is_dup = await save_to_notion(result, source, url, status, content, user_note, note, **save_kwargs)
    log.info("archived source=%s status=%s model=%s tier=%s channel=%s dup=%s", source, status, model, tier, channel, is_dup)

    if is_dup:
        return _duplicate_receipt(page_url)

    tg_key = f"{(message.get('chat') or {}).get('id')}:{message.get('message_id')}" if message.get("message_id") else ""
    _record_clip_index(
        user_ctx, page_url=page_url, canonical_url=url, project_key=project_key,
        telegram_key=tg_key, album_key="", result=result, source=source,
        status=status, fetch_tier=tier, content=content, user_note=user_note or accompanying_text,
    )

    degraded = tier in {"Tier3-GeminiWeb", "Tier4-Fallback"}
    icon = "🟠" if degraded or status == "PARTIAL" else "✅"
    tags = " ".join(f"#{tag.replace(' ', '_')}" for tag in result.tags)
    lines = [f"{icon} 已归档至【{result.category}】（{source} · {status}）",
             f"标题：{result.title}", f"标签：{tags}", f"摘要：{result.summary}"]
    if inbox and ((scope or {}).get("inbox_db") if scope is not None else env("NOTION_DB_INBOX")):
        lines.append("去向：Notion 收件箱")
    if note:
        lines.append(f"提示：{truncate(note, 700)}")
    if budget_msg and not over_budget:
        lines.append(budget_msg)
    if forward:
        lines.append(f"消息判定：Telegram 转发（{forward.get('来源类型') or '未知'}，已隔离原发配文）")
    elif user_note:
        lines.append("消息判定：本人直发（📝 个人批注已强调录入）")
    if channel:
        lines.append(f"渠道：{channel}")
    if tier:
        lines.append(f"抓取层级：{tier}")
    lines.append(f"Notion：{page_url}")
    return "\n".join(lines), "🤔" if degraded else "👌"


async def _archive_album(members: list[dict], *, user_ctx: UserContext | None = None) -> tuple[str, str]:
    """#5 相册聚合归档：下载一次素材、智能分组、组内缓存 URL、统一汇总回执。"""
    scope = _ctx_scope(user_ctx)
    tenant_id = user_ctx.user_id if user_ctx is not None else 0
    cat_kwargs = {"config_db": user_ctx.config_db, "notion_token": user_ctx.notion_token} if user_ctx is not None else {}

    parsed_members = [parse_album_member(m) for m in members]
    chat_id = (members[0].get("chat") or {}).get("id") or 0
    media_group_id = str(members[0].get("media_group_id") or "")
    album_key = album_coordinator.album_key(tenant_id, chat_id, media_group_id)

    downloaded: dict[int, tuple[bytes, str, str]] = {}
    download_errors: dict[int, str] = {}
    for m in parsed_members:
        if m.media:
            try:
                data = await download_media(_get_tg_client(), env("TELEGRAM_BOT_TOKEN"), m.media)
                downloaded[m.message_id] = (data, m.media.mime_type, m.media.file_name)
            except Exception as exc:
                download_errors[m.message_id] = f"{m.media.file_name} 下载失败（{type(exc).__name__}）"

    over_budget, _ = await _budget_status(user_ctx)
    requested_tags = [tag for member in parsed_members if not member.forward
                      for tag in re.findall(r"(?<!\w)#([\w]+)", member.text)]
    album_local = over_budget or local_archive_requested(requested_tags)
    members_by_id = {member.message_id: member for member in parsed_members}
    units = await checkpoint(
        "album-plan", lambda: plan_knowledge_units(parsed_members, downloaded, llm_planner=None if album_local else plan_album_units_llm),
        paid=not album_local,
        pack=lambda plan: [[unit.unit_index, [m.message_id for m in unit.members], unit.topic, unit.reason, unit.mode] for unit in plan],
        unpack=lambda plan: [KnowledgeUnit(index, [members_by_id[mid] for mid in ids], topic, reason, mode)
                             for index, ids, topic, reason, mode in plan],
    )
    url_fetch_cache: dict[str, object] = {}
    summary_lines = [f"📦 相册已归档（共 {len(parsed_members)} 条素材 → {len(units)} 篇笔记）"]
    any_degraded = False
    store = _maybe_store()

    for unit in units:
        mats = combine_unit_materials(unit)
        raw_url = mats["raw_url"]
        user_note = mats["user_note"]
        accompanying_text = mats["accompanying_text"]
        forwarded_text = mats["forwarded_text"]
        forward_meta = mats["forward_metadata"]
        user_tags = mats["user_tags"]
        unit_attachments = [downloaded[m.message_id] for m in unit.members if m.message_id in downloaded]
        unit_media_meta = []
        unit_dl_notes = [download_errors[m.message_id] for m in unit.members if m.message_id in download_errors]
        for m in unit.members:
            if m.media:
                meta = m.media.metadata(m.message)
                if m.message_id not in downloaded:
                    meta["archive_note"] = "附件保留在 Telegram，未能下载原文件。"
                unit_media_meta.append(meta)

        url = ""
        title = channel = note = ""
        content = mats["plain_text"]
        source = "Telegram"
        status = "PASS"
        tier = "Direct-Multimodal" if unit_attachments else "Album-Aggregate"
        input_type = "Album" if len(unit.members) > 1 else (unit.members[0].media.input_type if unit.members[0].media else "Text")
        fetched_model_content = None
        reference_links = ()

        if raw_url:
            try:
                url = normalize_url(raw_url)
            except ValueError:
                url = ""
            if url:
                if url not in url_fetch_cache:
                    try:
                        url_fetch_cache[url] = await _fetch_for_archive(raw_url)
                    except StateUnavailable:
                        raise
                    except Exception as exc:
                        url_fetch_cache[url] = exc
                cached_fetch = url_fetch_cache[url]
                if isinstance(cached_fetch, Exception):
                    note = f"链接抓取失败（{type(cached_fetch).__name__}）"
                    status = "PARTIAL" if unit_attachments else "FALLBACK"
                else:
                    source = cached_fetch.source_type
                    title = cached_fetch.title
                    content = "\n\n".join(filter(None, (mats["plain_text"], cached_fetch.content)))
                    status = cached_fetch.status
                    note = cached_fetch.note
                    channel = cached_fetch.channel
                    fetched_model_content = getattr(cached_fetch, "model_content", None)
                    reference_links = getattr(cached_fetch, "reference_links", ())
                    if status == "NEEDS_GEMINI_WEB" and album_local:
                        status, note = "PARTIAL", "已按本地归档或额度设置保留来源，网页正文暂缺"
                    if status == "NEEDS_GEMINI_WEB":
                        try:
                            wt, wc, ws, wn = await _recover_for_archive(url, user_note or accompanying_text)
                            note = "；".join(filter(None, (note, wn)))
                            if ws in {"PASS", "PARTIAL"} and wc:
                                title, content, status, channel = wt or title, wc, ws, "Gemini 联网"
                            else:
                                status = "PARTIAL" if unit_attachments else "FALLBACK"
                        except (StateUnavailable, AnalysisUncertain):
                            raise
                        except Exception as exc:
                            note = "；".join(filter(None, (note, f"Gemini 联网失败（{type(exc).__name__}）")))
                            status = "PARTIAL" if unit_attachments else "FALLBACK"

        if unit_dl_notes:
            note = "；".join(filter(None, (note, *unit_dl_notes)))
            if not unit_attachments and not content:
                status = "FALLBACK"

        model_media = [(b, mime) for b, mime, _ in unit_attachments if mime.startswith(("image/", "audio/")) or mime == "application/pdf"]
        model_content = content if fetched_model_content is None else "\n\n".join(filter(None, (mats["plain_text"], fetched_model_content)))
        if forwarded_text:
            model_content = "\n\n".join(filter(None, (f"【Telegram 转发内容】\n{forwarded_text}", model_content)))

        try:
            a_kwargs: dict = {
                "media_parts": model_media,
                "input_type": input_type,
                "user_hashtags": user_tags,
                "url": url,
            }
            if album_local:
                a_kwargs["local_only"] = True
            if user_ctx is not None:
                a_kwargs.update(tenant_id=tenant_id, archive_db=user_ctx.archive_db, **cat_kwargs)
            result, _, _ = await _analyze_for_archive(str(unit.unit_index), source, title or unit.topic,
                                                     model_content, user_note, status, **a_kwargs)
        except (StateUnavailable, AnalysisUncertain):
            raise
        except Exception as exc:
            log.warning("相册单元 AI 分类失败：%s", type(exc).__name__)
            categories, _ = await get_categories(**cat_kwargs)
            fallback = choose_category(categories, url=url, title=title, content=content, user_note=user_note,
                                       user_hashtags=user_tags) or pending_category(categories)
            status = "AI_PENDING"
            any_degraded = True
            note = "；".join(filter(None, (note, f"AI 分类暂不可用（{type(exc).__name__}）")))
            result = AnalysisResult(
                title=truncate(title or unit.topic or mats["plain_text"] or "相册待整理", 40),
                category=fallback["name"],
                tags=clean_tags([*user_tags, "待整理"], limit=5),
                summary="AI 分类暂不可用，已完整保留相册素材与附件。",
                key_points=[],
            )

        leader_mid = unit.members[0].message_id
        tg_msg = {"chat_id": chat_id, "message_id": leader_mid}
        if len(units) > 1:
            tg_msg["unit_index"] = unit.unit_index

        proj_key = extract_project_key(url or raw_url or "", content, source) if len(units) == 1 else ""
        save_kwargs: dict = {
            "inbox": status in {"FALLBACK", "AI_PENDING"},
            "input_type": input_type,
            "fetch_tier": tier,
            "original_url": raw_url or "",
            "media_metadata": unit_media_meta,
            "attachments": unit_attachments,
            "telegram_message": tg_msg,
            "forwarded_text": forwarded_text,
            "forward_metadata": forward_meta,
            "accompanying_text": accompanying_text,
            "deduplicate_by_url": False,
            "reference_links": reference_links,
            "album_key": album_key,
        }
        if proj_key:
            save_kwargs["project_key"] = proj_key
        if scope is not None:
            save_kwargs["scope"] = scope

        page_url, _ = await save_to_notion(result, source, url, status, content, user_note, note, **save_kwargs)
        tg_key_str = f"{chat_id}:{leader_mid}" + (f":u{unit.unit_index}" if len(units) > 1 else "")
        _record_clip_index(
            user_ctx, page_url=page_url, canonical_url=url, project_key=proj_key,
            telegram_key=tg_key_str, album_key=album_key, result=result, source=source,
            status=status, fetch_tier=tier, content=content, user_note=user_note or accompanying_text,
        )
        if store:
            store.save_album_unit(album_key, unit.unit_index, tenant_id, tg_key_str, page_url,
                                  [m.message_id for m in unit.members])

        if status in {"FALLBACK", "AI_PENDING", "PARTIAL"}:
            any_degraded = True
        summary_lines.append(f"• 【{result.category}】{result.title} ({len(unit.members)} 项) → {page_url}")
        if unit_dl_notes:
            summary_lines.append(f"  ⚠️ {'；'.join(unit_dl_notes)}")

    return "\n".join(summary_lines), "🤔" if any_degraded else "👌"


async def _append_late_album_member(album_key: str, message: dict, *, user_ctx: UserContext | None = None) -> tuple[str, str] | None:
    tenant_id = user_ctx.user_id if user_ctx is not None else 0
    scope = _ctx_scope(user_ctx)
    cat_kwargs = {"config_db": user_ctx.config_db, "notion_token": user_ctx.notion_token} if user_ctx is not None else {}
    store = _maybe_store()
    msg_id = int(message.get("message_id") or 0)
    if store and store.get_album_member_page(album_key, tenant_id, msg_id):
        return None
    units = store.get_album_units(album_key, tenant_id) if store else []
    target_url = units[0]["page_url"] if units else ""
    if not target_url:
        try:
            if page := await find_existing_page(album_key=album_key, scope=scope):
                target_url = page.get("url", "")
        except Exception as exc:
            log.warning("晚到相册 Notion 回退查询失败：%s", type(exc).__name__)
    if not target_url:
        return None
    member = parse_album_member(message)
    atts: list[tuple[bytes, str, str]] = []
    media_bytes: bytes | None = None
    if member.media:
        try:
            media_bytes = await download_media(_get_tg_client(), env("TELEGRAM_BOT_TOKEN"), member.media)
            atts.append((media_bytes, member.media.mime_type, member.media.file_name))
        except Exception as exc:
            log.warning("晚到相册媒体下载失败：%s", type(exc).__name__)

    late_summary = ""
    late_extracted = ""
    late_key_points: list[str] = []
    late_tags: list[str] = []
    user_note = ""
    if not member.forward:
        raw_late = member.explicit_user_note if member.explicit_user_note is not None else (
            member.accompanying if member.raw_url else member.text.strip()
        )
        user_note = strip_control_hashtags(raw_late)
    accompanying = ""

    if media_bytes or member.text.strip():
        model_bytes = media_bytes
        model_mime = member.media.mime_type if member.media else None
        model_text = "" if member.forward else member.text
        if member.media and member.media.input_type == "Video":
            model_bytes = model_mime = None
        if member.media and member.media.input_type == "PDF" and media_bytes:
            if pdf_text := extract_pdf_text_layer(media_bytes):
                model_text = pdf_text
                model_bytes = None
                model_mime = None
        try:
            a_kwargs: dict = {
                "media_bytes": model_bytes,
                "media_mime": model_mime,
                "input_type": member.media.input_type if member.media else "Text",
                "user_hashtags": [],
            }
            own_tags = re.findall(r"(?<!\w)#([\w]+)", user_note)
            if (await _budget_status(user_ctx))[0] or local_archive_requested(own_tags):
                a_kwargs["local_only"] = True
            if user_ctx is not None:
                a_kwargs.update(tenant_id=tenant_id, request_key=f"tg-late:{tenant_id}:{msg_id}",
                                archive_db=user_ctx.archive_db, **cat_kwargs)
            late_res, _, _ = await _analyze_for_archive(
                "late",
                "Telegram",
                member.media.file_name if member.media else "相册补充素材",
                model_text if not member.forward else f"【Telegram 转发内容】\n{member.text}",
                user_note,
                "PASS",
                **a_kwargs,
            )
            late_summary = late_res.summary
            late_extracted = getattr(late_res, "extracted_text", "") or ""
            late_key_points = list(late_res.key_points or [])
            late_tags = list(late_res.tags or [])
        except (StateUnavailable, AnalysisUncertain):
            raise
        except Exception as exc:
            log.warning("晚到相册素材 AI 分析失败，仍保留原附件：%s", type(exc).__name__)

    combined_body = "\n\n".join(filter(None, (
        f"摘要：{late_summary}" if late_summary else "",
        f"视觉识别 / 文本提取：\n{late_extracted}" if late_extracted else "",
        ("" if member.forward else member.text) if not late_summary else "",
    )))
    enrich_kwargs = {"scope": scope} if scope is not None else {}
    await enrich_notion_page(
        target_url,
        source_type="Telegram",
        raw_content=combined_body,
        user_note=user_note,
        accompanying_text=accompanying,
        forwarded_text=member.text if member.forward else "",
        forward_metadata=member.forward,
        key_points=late_key_points,
        attachments=atts,
        tags=late_tags,
        source_key=f"album-late-{msg_id}",
        input_type_override="Album",
        **enrich_kwargs,
    )
    if store:
        unit_idx = units[0]["unit_index"] if units else 0
        tg_key = units[0]["telegram_key"] if units else f"{(message.get('chat') or {}).get('id')}:{msg_id}"
        member_ids = [*(units[0]["member_ids"] if units else []), msg_id]
        store.save_album_unit(album_key, unit_idx, tenant_id, tg_key, target_url, member_ids)
    extra_hint = f"\n补充识别：{truncate(late_summary, 240)}" if late_summary else ""
    return f"📎 晚到相册素材已完成识别并补充到原页面：{extra_hint}\n{target_url}", "👌"


async def archive_text(text: str, entities: list | None) -> str:
    receipt, _ = await _archive_message(text, entities, {})
    return receipt


async def _handle_note_reply(message: dict, target: dict, note: str, *, user_ctx: UserContext | None = None) -> bool:
    chat_id, message_id = message["chat"]["id"], message.get("message_id")
    target_id = target.get("message_id")
    if not note or not isinstance(message_id, int) or not isinstance(target_id, int) or (
        (target.get("chat") or {}).get("id") != chat_id or
        (target.get("from") or {}).get("id") != (message.get("from") or {}).get("id")
    ):
        await reply(chat_id, "请回复自己在当前聊天里已归档的原消息，并在「批注：」后填写内容。", message_id)
        return True
    try:
        page_url = await append_telegram_note(chat_id, target_id, message_id, note, scope=_ctx_scope(user_ctx))
    except Exception as exc:
        log.warning("Telegram 批注写入失败：%s", type(exc).__name__)
        await reply(chat_id, "批注暂未写入，请稍后重试。", message_id)
        return False
    receipt = f"个人批注已保存\n{page_url}" if page_url else "找不到这条原消息对应的归档页面。"
    await reply(chat_id, receipt, message_id)
    return True


async def _resolve_clip_for_action(target_id: str, ctx: UserContext) -> dict | None:
    if store := _maybe_store():
        if clip := store.get_clip(target_id, ctx.user_id):
            return clip
    try:
        return await get_page_summary(target_id, scope=ctx.notion_scope())
    except Exception as exc:
        log.warning("Notion 页面元数据回退查询失败：%s", type(exc).__name__)
        return None


async def _handle_callback_query(cb: dict) -> bool:
    cb_id = str(cb.get("id") or "")
    user_id = (cb.get("from") or {}).get("id")
    ctx = resolve_user_context(user_id) if type(user_id) is int else None
    if ctx is None:
        if cb_id:
            await tg_call("answerCallbackQuery", {"callback_query_id": cb_id, "text": "未授权操作", "show_alert": True})
        return True
    data = str(cb.get("data") or "")
    action, _, target_id = data.partition(":")
    msg = cb.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    store = _maybe_store()
    if store and cb_id and not store.claim_callback(cb_id, ctx.user_id, action, target_id):
        await tg_call("answerCallbackQuery", {"callback_query_id": cb_id, "text": "该操作已处理"})
        return True
    clip = await _resolve_clip_for_action(target_id, ctx)
    if not clip:
        await tg_call("answerCallbackQuery", {"callback_query_id": cb_id, "text": "未找到归档记录（请检查页面是否存在）"})
        return True

    scope = ctx.notion_scope()
    result_text = ""
    if action == "note":
        result_text = f"请回复原消息发送「批注：内容」，或打开页面补充：{clip['page_url']}"
        if chat_id:
            await reply(chat_id, result_text, msg.get("message_id"))
    elif action == "tag":
        result_text = f"修改标签请发送：/retag {clip['page_id']} 标签1 标签2"
        if chat_id:
            await reply(chat_id, result_text, msg.get("message_id"))
    elif action == "deep" and ((await _budget_status(ctx))[0] or local_archive_requested()):
        result_text = "当前使用本地归档模式或本月模型额度已用完，已保留原归档。"
        if chat_id:
            await reply(chat_id, result_text, msg.get("message_id"))
    elif action == "deep":
        try:
            page_data = await fetch_page_content(clip["page_id"], scope=scope)
            result, _, model = await analyze_content(
                clip["source"] or "Web", clip["title"], page_data["text"], "请精读深挖这篇文章并补充深度要点",
                "PASS", url=clip["canonical_url"], force_complex=True,
                tenant_id=ctx.user_id, config_db=ctx.config_db, notion_token=ctx.notion_token, archive_db=ctx.archive_db,
            )
            url, _ = await enrich_notion_page(
                clip["page_id"], source_type="深度精读", raw_content=result.summary,
                key_points=result.key_points, tags=result.tags, source_key=f"deep-{cb_id[:8]}", scope=scope,
            )
            result_text = f"🔍 已完成深度精读（{model}）：\n{url}"
        except Exception as exc:
            result_text = f"深度精读失败（{type(exc).__name__}）"
        if chat_id:
            await reply(chat_id, result_text, msg.get("message_id"))
    elif action == "refetch":
        if not clip.get("canonical_url"):
            result_text = "该记录没有原始链接，无法重抓。"
        else:
            receipt, _ = await _archive_message(clip["canonical_url"], [], {"chat": {"id": chat_id}, "message_id": msg.get("message_id")},
                                                user_ctx=ctx, force_refetch=True)
            result_text = receipt
        if chat_id:
            await reply(chat_id, result_text, msg.get("message_id"))

    if store and cb_id:
        store.finish_callback(cb_id, result_text)
    if cb_id:
        await tg_call("answerCallbackQuery", {"callback_query_id": cb_id, "text": truncate(result_text or "已收到", 180)})
    return True


def _extract_receipt_notion_url(receipt: str) -> str | None:
    for line in reversed(receipt.splitlines()):
        if "https://www.notion.so/" in line or "https://notion.so/" in line or "https://app.notion.com/" in line:
            match = URL_RE.search(line)
            if match:
                return match.group(0)
    return None


def _retryable_archive_error(exc: Exception) -> bool:
    if isinstance(exc, NotionError):
        return exc.retryable
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in (408, 429) or 500 <= exc.response.status_code < 600
    if isinstance(exc, (ValueError, TypeError, KeyError, PermissionError, AnalysisUncertain)):
        return False
    # Unknown failures get the same finite budget as a temporary service error.
    return True


def _has_archive_write():
    job = current_job.get()
    return bool(job and job.data.get("pages"))


async def _register_archive(job, message, tenant, *, members=None, update=None):
    cutoff = int(env("TELEGRAM_STATE_CUTOVER") or 0)
    old_delivery = bool(cutoff and (message.get("edit_date") or message.get("date") or 0) < cutoff)
    await job.save(status="held" if old_delivery else "pending", tenant=tenant, chat=message["chat"]["id"],
                   message=message, update=update, members=members, attempts=0, registered_at=now(),
                   error="Pre-cutover delivery; prior AI usage unknown" if old_delivery else "")
    if old_delivery:
        log.info("archive held task=%s reason=pre-cutover", job.key)
    return not old_delivery


async def _register_queued_archive(update: dict) -> QueueEntry | None:
    message = update.get("message") or update["edited_message"]
    tenant, chat_id, member_id = message["from"]["id"], message["chat"]["id"], message["message_id"]
    group = message.get("media_group_id")
    text = message.get("text") or message.get("caption") or ""
    entities = message.get("entities") or message.get("caption_entities") or []
    if group and not requested_video(text, entities, message, extract_media(message)):
        key = task_key(tenant, chat_id, f"album:{group}")
        job = await ArchiveJob.load(key)
        if job.data.get("status") in {"done", "failed", "held"}:
            known = job.data.get("member_ids") or [m["message_id"] for m in job.data.get("members") or []]
            if member_id in known or job.data["status"] == "held":
                return None
        if not job.data or job.data.get("status") == "collecting":
            if job.data and any(m["message_id"] == member_id for m in job.data["members"]):
                return QueueEntry(key, member_id, job.data["dispatch_at"])
            arrival = now()
            first = job.data.get("registered_at", arrival)
            dispatch_at = max(arrival + 2, min(
                first + float(env("ALBUM_MAX_WAIT_SECONDS") or 8),
                arrival + float(env("ALBUM_SILENCE_SECONDS") or 2),
            ))
            members = sorted([*(job.data.get("members") or []), message], key=lambda m: m["message_id"])
            cutoff = int(env("TELEGRAM_STATE_CUTOVER") or 0)
            held = cutoff and (message.get("edit_date") or message.get("date") or 0) < cutoff
            await job.save(status="held" if held else "collecting", tenant=tenant, chat=chat_id,
                           message=members[0], members=members, registered_at=first, attempts=0,
                           dispatch_at=dispatch_at, leader_member=member_id)
            return None if held else QueueEntry(key, member_id, dispatch_at)

        if any(m["message_id"] == member_id for m in job.data.get("members") or []):
            if not job.data.get("leader_member"):  # Existing album from an inline revision.
                return None
            return QueueEntry(key, member_id)
        parent_album = key
        key = task_key(tenant, chat_id, f"late:{member_id}")
    else:
        parent_album = None
        key = task_key(tenant, chat_id, update["update_id"])

    job = await ArchiveJob.load(key)
    if job.data.get("status") in {"done", "failed", "held"}:
        return None
    if not job.data and not await _register_archive(job, message, tenant, update=update):
        return None
    dispatch_at = job.data.get("dispatch_at")
    if dispatch_at is None:
        dispatch_at = now() + (ARCHIVE_TIMEOUT + 30 if parent_album else 2)
        await job.save(parent_album=parent_album, dispatch_at=dispatch_at)
    return QueueEntry(key, dispatch_at=dispatch_at)


async def _acknowledge_queued_archive(key: str) -> None:
    job = await ArchiveJob.load(key)
    if job.data.get("status") not in {"pending", "collecting"} or "status_message" in job.data:
        return
    await job.save(status_message=None, feedback_until=now() + 12)
    message_id = job.data["message"]["message_id"]
    chat_id = job.data["chat"]
    status_message, _ = await asyncio.gather(
        reply(chat_id, f"⏳ 正在处理，任务已加入队列。\n任务编号：{key}", message_id),
        set_reaction(chat_id, message_id, "👀"),
    )
    if status_message:
        # An album member can arrive while the Telegram request is in flight.
        for _ in range(4):
            job = await ArchiveJob.load(key)
            try:
                await job.save(status_message=status_message, feedback_until=0)
                return
            except StateUnavailable:
                continue
    # If Telegram's response is ambiguous, the worker keeps the reaction and avoids a duplicate message.


async def _queued_archive_work(job: ArchiveJob, ctx: UserContext):
    message = job.data["message"]
    if job.data.get("members"):
        return await _archive_album(job.data["members"], user_ctx=ctx)
    if key := job.data.get("parent_album"):
        parent = await ArchiveJob.load(key)
        if parent.data.get("status") in {"failed", "held"}:
            raise ValueError("Original album did not finish")
        if parent.data.get("status") != "done":
            raise StateUnavailable("Original album not yet finished")
        album_key = album_coordinator.album_key(ctx.user_id, job.data["chat"], str(message["media_group_id"]))
        result = await _append_late_album_member(album_key, message, user_ctx=ctx)
        if result is None:
            raise RuntimeError("Could not locate album page")
        return result
    return await _archive_original(message, ctx)


async def _process_queued_archive(body: dict) -> bool:
    key = body.get("archive_job")
    if key is None:
        # Accept Cloud Tasks created by a prior revision.
        return await process_update(body)
    job = await ArchiveJob.load(key)
    status = job.data.get("status")
    if status in {"done", "failed", "held"}:
        return True
    if not job.data:
        return False
    if job.data.get("leader_member") and body.get("album_member") != job.data["leader_member"]:
        return True
    if job.data.get("feedback_until", 0) > now():
        return False
    if status == "collecting" and job.data["dispatch_at"] > now():
        return False
    ctx = resolve_user_context(job.data["tenant"])
    if ctx is None:
        await job.save(status="held", error="Tenant configuration unavailable")
        return True
    if key := job.data.get("parent_album"):
        parent = await ArchiveJob.load(key)
        if parent.data.get("status") not in {"done", "failed", "held"}:
            return False
    _, reaction = await _run_archive(
        job, job.data["message"], ctx, lambda: _queued_archive_work(job, ctx), members=job.data.get("members"),
    )
    return reaction != "👎"


async def _run_archive(job: ArchiveJob, message: dict, ctx: UserContext, work, *, members=None, update=None):
    timestamp = now()
    data = job.data
    status = data.get("status")
    if status == "running" and data["lease_until"] > timestamp:
        return "", "👎"
    if status == "retry" and data["next_run"] > timestamp:
        return "", "👎"
    if status in {"done", "failed", "held"}:
        return "", "👌"
    chat_id, message_id = message["chat"]["id"], message.get("message_id")
    if not data:
        if not await _register_archive(job, message, ctx.user_id, members=members, update=update):
            return "", "👌"
    attempts = job.data["attempts"]
    if status == "notify":
        receipt, reaction, terminal = (job.data[k] for k in ("receipt", "reaction", "terminal"))
    else:
        if attempts >= MAX_ATTEMPTS:
            receipt, reaction, terminal = "❌ 归档未完成，任务已保留。", "👎", "failed"
        else:
            attempts += 1
            await job.save(status="running", lease_until=timestamp + LEASE_SECONDS, attempts=attempts)
            if "status_message" not in job.data:
                # Record the send intent first. Telegram offers no idempotency key for this call.
                await job.save(status_message=None)
                await set_reaction(chat_id, message_id, "👀")
                status_message, _ = await asyncio.gather(
                    reply(chat_id, "⏳ 正在处理并准备归档…", message_id),
                    tg_call("sendChatAction", {"chat_id": chat_id, "action": "typing"}),
                )
                if status_message:
                    await job.save(status_message=status_message)
            token = current_job.set(job)
            started = now()
            try:
                async with asyncio.timeout(ARCHIVE_TIMEOUT):
                    async with _slots():
                        receipt, reaction = await work()
                terminal = "done"
            except StateUnavailable:
                raise
            except Exception as exc:
                retry = attempts < MAX_ATTEMPTS and _retryable_archive_error(exc)
                log.error("archive task=%s attempt=%s/%s elapsed_ms=%d retry=%s %s", job.key, attempts,
                          MAX_ATTEMPTS, (now() - started) * 1000, retry, _safe_failure(exc))
                if retry:
                    await job.save(status="retry", next_run=now() + retry_delay(attempts, getattr(exc, "retry_after", None)),
                                   error=type(exc).__name__)
                    return "", "👎"
                why = "上次分析结果未能确认" if isinstance(exc, AnalysisUncertain) else type(exc).__name__
                receipt, reaction, terminal = f"❌ 归档未完成（{why}），任务已保留。", "👎", "failed"
                await job.save(error=why)
            finally:
                current_job.reset(token)
        if terminal == "failed":
            receipt += f"\n任务编号：{job.key}"
            if not any(step.get("started") for step in job.data.get("steps", {}).values()):
                receipt += f"\n修正原因后可发送 /retryclip {job.key} 恢复。"
        await job.save(status="notify", receipt=receipt, reaction=reaction, terminal=terminal, notify_attempts=0)
    notify_attempts = job.data["notify_attempts"]
    if job.data.get("notify_until", 0) > now():
        return "", "👎"
    await job.save(notify_attempts=notify_attempts + 1, notify_until=now() + 15)
    status_message = job.data.get("status_message")
    if notify_attempts == 0:
        for member in (members or [message]):
            await set_reaction(chat_id, member.get("message_id"), reaction)
    if status_message:
        payload = {"chat_id": chat_id, "message_id": status_message, "text": truncate(receipt, 4000),
                   "disable_web_page_preview": True}
        if page_url := _extract_receipt_notion_url(receipt):
            if page_id := _clean_id(page_url):
                if keyboard := build_clip_keyboard(page_id, is_duplicate=reaction == "👍",
                                                   has_url="http" in (message.get("text") or message.get("caption") or "")):
                    payload["reply_markup"] = keyboard
        edited = await tg_call("editMessageText", payload)
        if edited:
            log.info("archive status message edited task=%s", job.key)
        if not edited and notify_attempts + 1 < MAX_ATTEMPTS:
            return "", "👎"
    # Successful archives only need a small replay tombstone.
    if terminal == "done":
        job.data = {
            "status_message": status_message, "member_ids": [m["message_id"] for m in members or []],
            "tenant": ctx.user_id, "chat": chat_id, "attempts": attempts,
            "page_url": _extract_receipt_notion_url(receipt),
            **({"resume_id": job.data["resume_id"]} if "resume_id" in job.data else {}),
        }
    await job.save(status=terminal, notify_until=0)
    return receipt, reaction if terminal == "done" else "🤔"


def _durable_archive_enabled():
    return bool(env("TELEGRAM_STATE_BUCKET")) or (not os.environ.get("K_SERVICE") and store_available())


async def _process_message(update: dict) -> bool:
    if cb := update.get("callback_query"):
        return await _handle_callback_query(cb)
    message = update.get("message") or update.get("edited_message")
    if not message:
        return True
    chat_id = message["chat"]["id"]
    message_id = message.get("message_id")
    user_id = (message.get("from") or {}).get("id")
    if type(user_id) is not int:
        return True
    text = message.get("text") or message.get("caption") or ""
    entities = message.get("entities") or message.get("caption_entities") or []

    forwarded = bool(forward_source(message))
    cmd = text.strip().split()[0].split("@")[0].lower() if not forwarded and text.strip().startswith("/") else ""
    if cmd == "/id":
        await reply(chat_id, f"你的 Telegram 数字 ID：{user_id}", message_id)
        return True
    user_ctx = resolve_user_context(user_id)
    if user_ctx is None:
        log.info("忽略非白名单或未配置知识库用户 %s", user_id)
        return True
    if not forwarded and message.get("text") and (target := message.get("reply_to_message")):
        if (note := explicit_note(text)) is not None:
            return await _handle_note_reply(message, target, note, user_ctx=user_ctx)
    if cmd in ("/start", "/help"):
        await reply(chat_id, HELP_TEXT, message_id)
        return True
    if cmd == "/queue":
        args = text.split()
        key = args[1] if len(args) == 2 else ""
        if not re.fullmatch(r"[a-f0-9]{32}", key) or not _durable_archive_enabled():
            await reply(chat_id, "用法：/queue <任务编号>（见队列回执）", message_id)
            return True
        job = await ArchiveJob.load(key)
        data = job.data
        if data.get("tenant") != user_id or data.get("chat") != chat_id:
            await reply(chat_id, "未找到此会话的任务。", message_id)
            return True
        label = {"collecting": "正在收集相册", "pending": "已加入队列", "running": "处理中",
                 "retry": "等待重试", "notify": "正在发送结果", "held": "待核对",
                 "failed": "失败，已保留", "done": "已完成"}.get(data["status"], "待核对")
        detail = f"任务 {key}\n状态：{label} | 已尝试 {data.get('attempts', 0)} 次"
        if page_url := data.get("page_url"):
            detail += f"\n{page_url}"
        await reply(chat_id, detail, message_id)
        return True
    if cmd == "/retryclip" and _durable_archive_enabled():
        args = text.strip().split()
        key = args[1] if len(args) == 2 else ""
        if not re.fullmatch(r"[a-f0-9]{32}", key):
            await reply(chat_id, "用法：/retryclip <任务编号>", message_id)
            return True
        job = await ArchiveJob.load(key)
        if job.data.get("tenant") != user_id or job.data.get("chat") != chat_id:
            await reply(chat_id, "未找到此会话的任务。", message_id)
            return True
        resume_id = update.get("update_id", message_id)
        same_command = job.data.get("resume_id") == resume_id
        if same_command and job.data.get("status") in {"done", "failed"}:
            return True
        stale = (job.data.get("status") in {"collecting", "pending", "running", "retry"}
                 and job.data.get("registered_at", now()) + 900 < now()
                 and max(job.data.get("lease_until", 0), job.data.get("next_run", 0)) <= now())
        if not same_command and (not (job.data.get("status") == "failed" or stale) or any(
            step.get("started") for step in job.data.get("steps", {}).values()
        )):
            await reply(chat_id, "该任务当前无法安全重试。", message_id)
            return True
        original = job.data["message"]
        if not same_command:
            await job.save(status="pending", attempts=0, resume_id=resume_id)
        if delivery_mode() == "cloud_tasks":
            body = json.dumps({"archive_job": key, "album_member": job.data.get("leader_member")}).encode()
            await enqueue(resume_id, body)
            if not same_command and not job.data.get("status_message"):
                await reply(chat_id, f"⏳ 任务已重新加入队列。\n任务编号：{key}", message_id)
            return True
        _, reaction = await _run_archive(
            job, original, user_ctx, lambda: _queued_archive_work(job, user_ctx), members=job.data.get("members"),
        )
        return reaction != "👎"
    if cmd == "/clipkey":
        if message["chat"].get("type") != "private":
            await reply(chat_id, "请在与 Bot 的私聊中获取配对码。", message_id)
            return True
        token = issue_clip_token(user_id)
        message_text = f"浏览器剪藏配对码（180 天内有效）\n\n{token}\n\n将这行配对码粘贴到脚本的「配置配对码」。" if token else "浏览器剪藏配对暂不可用。"
        await reply(chat_id, message_text, message_id)
        return True
    if cmd in ("/reload", "/categories"):
        cats, src = await get_categories(force=(cmd == "/reload"), config_db=user_ctx.config_db,
                                        notion_token=user_ctx.notion_token)
        lines = [f"当前 {len(cats)} 个启用分类（来源：{src}）："]
        lines += [f"{i}. {c['name']}：{c.get('description', '')[:40]}" for i, c in enumerate(cats, 1)]
        if cmd == "/reload":
            _, tpl_src, tpl_pid = await get_template(
                force=True, template_page=user_ctx.template_page,
                archive_db=user_ctx.archive_db, notion_token=user_ctx.notion_token,
            )
            lines.append(f"\n📋 剪藏模板：{tpl_src}" + (f"（https://www.notion.so/{tpl_pid}）" if tpl_pid else ""))
            if user_ctx.inbox_db and user_ctx.inbox_db != user_ctx.archive_db:
                _, inbox_src, _ = await get_template(
                    force=True, template_page=user_ctx.template_page,
                    archive_db=user_ctx.inbox_db, notion_token=user_ctx.notion_token,
                )
                lines.append(f"· 收件箱模板：{inbox_src}")
            if message["chat"].get("type") == "private":
                _, prompt_status, _ = await get_clip_prompt(
                    force=True, archive_db=user_ctx.archive_db, notion_token=user_ctx.notion_token,
                )
                lines.append(f"· 剪藏 Prompt：{prompt_status}。发 /prompt 打开编辑页。")
        await reply(chat_id, "\n".join(lines), message_id)
        return True
    if cmd == "/prompt":
        if message["chat"].get("type") != "private":
            await reply(chat_id, "请在与 Bot 的私聊中打开剪藏提示词配置。", message_id)
            return True
        _, prompt_status, page_id = await get_clip_prompt(
            force=True, archive_db=user_ctx.archive_db, notion_token=user_ctx.notion_token,
        )
        lines = [f"✍️ 当前剪藏 Prompt：{prompt_status}"]
        if page_id:
            lines.append(f"编辑页面：https://www.notion.so/{page_id}")
            lines.append("可编辑「系统提示词」和「素材消息模板」两段纯文本。清空其中一段可恢复该段默认。")
        else:
            lines.append(f"如尚未设置，可运行 python setup_notion.py --prompt-only 创建「{PROMPT_PAGE_TITLE}」。")
        await reply(chat_id, "\n".join(lines), message_id)
        return True
    if cmd == "/template":
        blocks, tpl_src, tpl_pid = await get_template(
            force=False, template_page=user_ctx.template_page,
            archive_db=user_ctx.archive_db, notion_token=user_ctx.notion_token,
        )
        lines = [f"📋 当前剪藏模板：{tpl_src}"]
        if tpl_pid:
            lines.append(f"页面：https://www.notion.so/{tpl_pid}")
        if blocks:
            lines.append("可直接在 Notion 增删改区块或调整顺序，修改后发 /reload 刷新。")
        else:
            lines.append("可在「信息归档」下创建名为「剪藏模板」的子页面（或运行 python setup_notion.py --upgrade --with-template）。")
        await reply(chat_id, "\n".join(lines), message_id)
        return True
    if cmd == "/find":
        query = text.strip()[len("/find"):].strip()
        if not query:
            await reply(chat_id, "用法：/find 关键词（本地 FTS5 + Notion 云端检索，支持中英文）", message_id)
            return True
        store = _maybe_store()
        hits = store.search_clips(query, tenant_id=user_ctx.user_id, limit=5) if store else []
        source_label = "本地检索"
        if not hits:
            try:
                hits = await query_notion_clips(query, limit=5, scope=user_ctx.notion_scope())
                source_label = "Notion 云端检索"
            except Exception as exc:
                log.warning("Notion /find 回退失败：%s", type(exc).__name__)
        if not hits:
            await reply(chat_id, f"未找到与「{query}」匹配的归档。", message_id)
            return True
        lines = [f"🔍 关键词「{query}」{source_label}结果（Top {len(hits)}）："]
        for i, h in enumerate(hits, 1):
            t_str = " ".join(f"#{t}" for t in h["tags"][:4])
            lines.append(f"{i}. 【{h['category']}】{h['title']} {t_str}\n   {h['page_url']}")
        await reply(chat_id, "\n".join(lines), message_id)
        return True
    if cmd == "/recent":
        arg = text.strip()[len("/recent"):].strip()
        limit = min(20, max(1, int(arg))) if arg.isdigit() else 5
        store = _maybe_store()
        hits = store.list_recent_clips(tenant_id=user_ctx.user_id, limit=limit) if store else []
        source_label = "最近"
        if not hits:
            try:
                hits = await query_notion_clips("", limit=limit, scope=user_ctx.notion_scope())
                source_label = "Notion 最近"
            except Exception as exc:
                log.warning("Notion /recent 回退失败：%s", type(exc).__name__)
        if not hits:
            await reply(chat_id, "暂无归档记录。", message_id)
            return True
        lines = [f"🕒 {source_label} {len(hits)} 条归档："]
        for i, h in enumerate(hits, 1):
            lines.append(f"{i}. 【{h['category']}】{h['title']} ({h['status']})\n   {h['page_url']}")
        await reply(chat_id, "\n".join(lines), message_id)
        return True
    if cmd == "/stats":
        if os.environ.get("K_SERVICE") or env("TELEGRAM_STATE_BUCKET"):
            await reply(chat_id, await _cloud_stats_message(user_ctx), message_id)
            return True
        st = get_store().stats(tenant_id=user_ctx.user_id, days=7)
        u = st["usage"]
        lines = [
            f"📊 近 {st['days']} 天归档统计（累计索引 {st['total_clips']} 条）",
            f"· 近 7 天归档：{st['recent_clips']} 条 | 状态：{st['by_status'] or '无'}",
            f"· 抓取层级：{st['by_tier'] or '无'}",
            f"· Gemini 调用：{u.get('calls', 0)} 次 | 输入 {u.get('prompt_tokens', 0)} / 输出 {u.get('output_tokens', 0)} / 思考 {u.get('thinking_tokens', 0)} / 缓存 {u.get('cached_tokens', 0)}",
            f"· 估算模型费用：${u.get('cost_usd', 0.0):.4f}",
        ]
        if st["tag_suggestions"]:
            lines.append("· 标签纠偏高频建议：" + "；".join(st["tag_suggestions"]))
        await reply(chat_id, "\n".join(lines), message_id)
        return True
    if cmd == "/retag":
        parts = text.strip().split()
        if len(parts) < 3:
            await reply(chat_id, "用法：/retag <page_id> 新标签1 新标签2", message_id)
            return True
        target_id, new_tags = parts[1], clean_tags(parts[2:], limit=8)
        clip = await _resolve_clip_for_action(target_id, user_ctx)
        if not clip:
            await reply(chat_id, "未找到该页面或无权限修改。", message_id)
            return True
        updated = await update_page_tags(clip["page_id"], new_tags, scope=user_ctx.notion_scope())
        if store := _maybe_store():
            store.record_correction(tenant_id=user_ctx.user_id, clip_id=clip["id"], url=clip["canonical_url"],
                                    title=clip["title"], old_tags=clip["tags"], new_tags=updated)
        await reply(chat_id, f"🏷️ 已更新标签为：{' '.join('#' + t for t in updated)}\n{clip['page_url']}", message_id)
        return True

    media = extract_media(message)
    if cmd == "/video" and not requested_video(text, entities, message, media):
        await reply(chat_id, "请回复自己发的视频或同条附上 B 站、YouTube 链接，例如 /video 00:03-00:06 截图和短片。普通摘要可直接发送视频和要求。", message_id)
        return True
    if not media and not text.strip():
        await reply(chat_id, "支持文字、链接、图片、相册、语音、音频、视频和 PDF。", message_id)
        return True

    # #5 相册聚合路径
    if (mgid := message.get("media_group_id")) and not requested_video(text, entities, message, media):
        key = task_key(user_id, chat_id, f"album:{mgid}")
        if _durable_archive_enabled():
            saved_job = await ArchiveJob.load(key)
            if saved_job.data.get("status") == "done":
                if message_id in saved_job.data["member_ids"]:
                    return True
                late_job = await ArchiveJob.load(task_key(user_id, chat_id, f"late:{message_id}"))
                async def save_late():
                    album_key = album_coordinator.album_key(user_id, chat_id, str(mgid))
                    return await _append_late_album_member(album_key, message, user_ctx=user_ctx) or ("相册素材已在归档中。", "👍")
                _, reaction = await _run_archive(late_job, message, user_ctx, save_late, update=update)
                return reaction != "👎"
            if saved_job.data.get("status") in {"running", "retry", "notify", "pending"}:
                saved_members = saved_job.data["members"]
                if any(member.get("message_id") == message_id for member in saved_members):
                    _, reaction = await _run_archive(
                        saved_job, saved_members[0], user_ctx, lambda: _archive_album(saved_members, user_ctx=user_ctx),
                        members=saved_members,
                    )
                    return reaction != "👎"
                # Let the in-flight attempt finish before handling a late member.
                return False
            if saved_job.data.get("status") in {"failed", "held"}:
                if any(member.get("message_id") == message_id for member in saved_job.data["members"]):
                    return True
                late_job = await ArchiveJob.load(task_key(user_id, chat_id, f"late:{message_id}"))
                if not late_job.data:
                    await late_job.save(status="held", tenant=user_id, chat=chat_id, message=message,
                                        error="Original album did not finish")
                return True

        async def mark_arrived(m_dict: dict) -> None:
            await set_reaction(chat_id, m_dict.get("message_id"), "👀")

        async def run_album(members: list[dict]) -> tuple[str, str]:
            if _durable_archive_enabled():
                job = await ArchiveJob.load(key)
                return await _run_archive(job, members[0], user_ctx, lambda: _archive_album(members, user_ctx=user_ctx),
                                          members=members)
            placeholder, _ = await asyncio.gather(
                reply(chat_id, f"⏳ 正在聚合处理 {len(members)} 条相册素材…", members[0].get("message_id")),
                tg_call("sendChatAction", {"chat_id": chat_id, "action": "typing"}),
            )
            try:
                async with _slots():
                    receipt, reaction = await _archive_album(members, user_ctx=user_ctx)
            except Exception as exc:
                log.error("相册归档失败：%s", _safe_failure(exc))
                receipt, reaction = f"❌ 相册写入失败（{type(exc).__name__}）。请稍后重试。", "👎"
            for m_item in members:
                await set_reaction(chat_id, m_item.get("message_id"), reaction)
            edited = None
            if placeholder:
                edited = await tg_call("editMessageText", {
                    "chat_id": chat_id, "message_id": placeholder,
                    "text": truncate(receipt, 4000), "disable_web_page_preview": True,
                })
            if not edited:
                await reply(chat_id, receipt, members[0].get("message_id"))
            return receipt, reaction

        async def run_late(akey: str, late_msg: dict) -> tuple[str, str] | None:
            res = await _append_late_album_member(akey, late_msg, user_ctx=user_ctx)
            if res:
                await set_reaction(chat_id, late_msg.get("message_id"), res[1])
                await reply(chat_id, res[0], late_msg.get("message_id"))
            return res

        res = await album_coordinator.submit(
            user_id=user_ctx.user_id, chat_id=chat_id, media_group_id=str(mgid),
            message=message, on_ready=run_album, on_late=run_late, on_member_arrived=mark_arrived,
        )
        return True if res is None else (res[1] != "👎")

    if _durable_archive_enabled() and type(message_id) is int:
        identifier = update.get("update_id", f"message:{message_id}")
        job = await ArchiveJob.load(task_key(user_id, chat_id, identifier))
        _, reaction = await _run_archive(job, message, user_ctx, lambda: _archive_original(message, user_ctx), update=update)
        return reaction != "👎"

    await set_reaction(chat_id, message_id, "👀")
    placeholder, _ = await asyncio.gather(
        reply(chat_id, "⏳ 正在处理并准备归档…", message_id),
        tg_call("sendChatAction", {"chat_id": chat_id, "action": "typing"}),
    )
    try:
        async with _slots():
            ctx_token = _active_user_ctx.set(user_ctx)
            try:
                receipt, reaction = await _archive_message(text, entities, message, media)
            finally:
                _active_user_ctx.reset(ctx_token)
    except Exception as exc:
        log.error("归档失败：%s", _safe_failure(exc))
        receipt, reaction = f"❌ 写入失败（{type(exc).__name__}）。请稍后重新发送原消息。", "👎"
    await set_reaction(chat_id, message_id, reaction)
    keyboard = None
    if page_url := _extract_receipt_notion_url(receipt):
        if page_id := _clean_id(page_url):
            keyboard = build_clip_keyboard(page_id, is_duplicate=(reaction == "👍"), has_url=("http" in text))
    edited = None
    if placeholder:
        edit_payload: dict = {"chat_id": chat_id, "message_id": placeholder,
                              "text": truncate(receipt, 4000), "disable_web_page_preview": True}
        if keyboard:
            edit_payload["reply_markup"] = keyboard
        edited = await tg_call("editMessageText", edit_payload)
    if not edited:
        await reply(chat_id, receipt, message_id, reply_markup=keyboard)
    return reaction != "👎"


async def _archive_original(message: dict, user_ctx: UserContext) -> tuple[str, str]:
    text = message.get("text") or message.get("caption") or ""
    entities = message.get("entities") or message.get("caption_entities") or []
    token = _active_user_ctx.set(user_ctx)
    try:
        return await _archive_message(text, entities, message, extract_media(message))
    finally:
        _active_user_ctx.reset(token)


async def process_update(update: dict) -> bool:
    """A completed replay can be acknowledged. A concurrent delivery must retry."""
    update_id = update.get("update_id")
    if update_id is None:
        return await _process_message(update)
    claim = await _claim_update(update_id)
    if claim != "claimed":
        return claim == "done"
    completed = False
    try:
        completed = await _process_message(update)
        return completed
    except StateUnavailable:
        log.warning("Telegram task state unavailable; retry delivery")
        return False
    finally:
        await _finish_update(update_id, completed)


mount_worker(app, _process_queued_archive)


def configured_channels() -> list[str]:
    """列出已配置 API Key 的可选抓取渠道（不含任何密钥值）"""
    mapping = (("Tavily", "TAVILY_API_KEY"), ("Firecrawl", "FIRECRAWL_API_KEY"),
               ("ZenRows", "ZENROWS_API_KEY"), ("Jina", "JINA_API_KEY"), ("Reddit OAuth", "REDDIT_CLIENT_SECRET"))
    return [name for name, key in mapping if env(key)]


class IngestRequest(BaseModel):
    url: str = Field(default="", max_length=2000)
    text: str = Field(default="", max_length=20000)
    title: str = Field(default="", max_length=250)
    markdown: str = Field(default="", max_length=180000)
    annotation: str = Field(default="", max_length=8000)
    source_type: str = Field(default="ingest", max_length=40)
    user_id: int | None = None
    idempotency_key: str = Field(default="", max_length=128)
    async_queue: bool = False


async def _execute_ingest_payload(payload: IngestRequest, ctx: UserContext) -> dict:
    if payload.markdown:
        clip = BrowserClip(title=payload.title or payload.url or "快捷剪藏", url=payload.url,
                           mode="page", markdown=payload.markdown, annotation=payload.annotation)
        return await archive_browser_clip(clip, user_id=ctx.user_id)
    combined = "\n".join(filter(None, (payload.url, payload.annotation and f"批注：{payload.annotation}", payload.text)))
    receipt, reaction = await _archive_message(combined, [], {}, user_ctx=ctx)
    page_url = _extract_receipt_notion_url(receipt) or ""
    return {"ok": reaction != "👎", "url": page_url, "duplicate": reaction == "👍", "receipt": receipt}


async def process_pending_jobs(limit: int = 10) -> list[dict]:
    """#13 持久队列 Worker：指数退避重试与死信隔离。"""
    store = get_store()
    results = []
    for _ in range(limit):
        job = store.claim_next_job()
        if not job:
            break
        ctx = resolve_user_context(job["tenant_id"] if job["tenant_id"] else None)
        if ctx is None:
            store.fail_job(job["job_id"], "无效租户上下文", retryable=False, attempt=job["attempts"])
            results.append({"job_id": job["job_id"], "status": "dead"})
            continue
        try:
            req = IngestRequest.model_validate_json(job["payload_json"])
            out = await asyncio.wait_for(_execute_ingest_payload(req, ctx), timeout=270)
            if out.get("ok") is False:
                raise RuntimeError("Archive incomplete")
            store.complete_job(job["job_id"], page_url=out.get("url", ""), fetch_tier="Ingest", attempt=job["attempts"])
            results.append({"job_id": job["job_id"], "status": "done", "url": out.get("url", "")})
        except Exception as exc:
            status = store.fail_job(job["job_id"], type(exc).__name__, attempt=job["attempts"])
            results.append({"job_id": job["job_id"], "status": status})
    return results


@app.get("/")
async def health():
    return {"ok": True, "service": "tg-notion-clipper", "channels": configured_channels()}


@app.post("/webhook")
async def telegram_webhook(request: Request,
                           x_telegram_bot_api_secret_token: str | None = Header(default=None)):
    secret = env("WEBHOOK_SECRET")
    if not secret or not hmac.compare_digest(x_telegram_bot_api_secret_token or "", secret):
        raise HTTPException(status_code=403, detail="Invalid secret token")
    update = await request.json()
    return await accept_update(update, process_update, register=_register_queued_archive,
                               acknowledge=_acknowledge_queued_archive)


@app.post("/clip")
async def post_browser_clip(request: Request):
    user_id = clip_token_user(request.headers.get("Authorization", ""))
    if user_id is None:
        raise HTTPException(status_code=401, detail="配对码无效或已过期")
    payload = bytearray()
    async for chunk in request.stream():
        if len(payload) + len(chunk) > MAX_CLIP_BYTES:
            raise HTTPException(status_code=413, detail="剪藏内容超过服务端接收上限")
        payload.extend(chunk)
    try:
        clip = BrowserClip.model_validate_json(payload)
    except ValidationError:
        raise HTTPException(status_code=422, detail="剪藏内容格式不正确或超出长度限制") from None
    try:
        async with _slots():
            return await archive_browser_clip(clip, user_id=user_id)
    except Exception as exc:
        log.warning("浏览器剪藏归档失败：%s", type(exc).__name__)
        raise HTTPException(status_code=502, detail="暂未归档，可重试或先下载 Markdown") from None


@app.post("/ingest")
async def post_ingest(payload: IngestRequest, request: Request,
                      x_ingest_secret: str | None = Header(default=None)):
    """#13 统一 Ingest API：供浏览器、RSS、快捷指令复用，统一鉴权、规范化与幂等。"""
    token_uid = clip_token_user(request.headers.get("Authorization", ""))
    secret = env("INGEST_SECRET") or env("WEBHOOK_SECRET")
    secret_ok = bool(secret and x_ingest_secret and hmac.compare_digest(x_ingest_secret, secret))
    if token_uid is None and not secret_ok:
        raise HTTPException(status_code=401, detail="鉴权失败")
    target_uid = token_uid if token_uid is not None else payload.user_id
    ctx = resolve_user_context(target_uid)
    if ctx is None:
        raise HTTPException(status_code=403, detail="未授权或未配置知识库的用户")
    if not (payload.url or payload.text or payload.markdown):
        raise HTTPException(status_code=422, detail="至少提供 url、text 或 markdown 之一")

    canon = normalize_url(payload.url) if payload.url else ""
    idem = payload.idempotency_key or hashlib.sha256(
        f"{ctx.user_id}:{canon}:{payload.title}:{payload.text[:200]}".encode("utf-8")
    ).hexdigest()[:32]
    if payload.async_queue:
        if env("K_SERVICE"):
            raise HTTPException(409, "Cloud Run 的 /ingest 请使用 async_queue=false 同步归档。")
        job, created = get_store().enqueue_job(
            tenant_id=ctx.user_id, idempotency_key=idem, source_type=payload.source_type,
            canonical_url=canon, payload=payload.model_dump(),
        )
        return {"ok": True, "queued": True, "created": created, "job_id": job["job_id"], "status": job["status"]}
    async with _slots():
        return await _execute_ingest_payload(payload, ctx)


@app.post("/jobs/run")
async def post_run_jobs(limit: int = 10, x_ingest_secret: str | None = Header(default=None),
                        x_telegram_bot_api_secret_token: str | None = Header(default=None)):
    secret = env("INGEST_SECRET") or env("WEBHOOK_SECRET")
    provided = x_ingest_secret or x_telegram_bot_api_secret_token or ""
    if not secret or not hmac.compare_digest(provided, secret):
        raise HTTPException(status_code=403, detail="Invalid secret token")
    processed = await process_pending_jobs(max(1, min(50, limit)))
    return {"ok": True, "processed": processed}
