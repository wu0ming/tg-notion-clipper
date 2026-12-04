"""Read the archive's editable writing instructions from Notion."""
import asyncio
import logging
import time

from category_config import configuration_scope
from config import env
from template_config import find_archive_config_page
from utils import rich_text

PROMPT_PAGE_TITLE = "剪藏 Prompt"
PROMPT_MAX_LENGTH = 6000
DEFAULT_LANGUAGE = "所有输出使用简体中文（专有名词、法规缩写保留原文）。"
DEFAULT_TAG_STYLE = (
    "语义匹配时优先使用命中分类或全局建议标签的原名，避免另造同义词；无需生搬硬套。\n"
    "保留用户指定标签，根据命中分类的标签规则按需补充 1–2 个精准新标签，合计 2–5 个。"
)
DEFAULT_CLIP_PROMPT = f"{DEFAULT_LANGUAGE}\n{DEFAULT_TAG_STYLE}"
PROMPT_PAGE_HELP = (
    "编辑下方的纯文本代码块，设置语言、标题、摘要、要点和标签的写法。"
    "例如：摘要先给结论，要点优先保留原文中的数字和出处。"
    "下一次 AI 剪藏会读取本页。可在 Telegram 私聊发送 /prompt 或 /reload 检查。"
    "清空代码块即可使用系统默认提示词。"
)
_locations: dict[tuple[str, str], tuple[float, str]] = {}
log = logging.getLogger("clipper")


def prompt_seed_blocks() -> list[dict]:
    return [
        {"type": "paragraph", "paragraph": {"rich_text": rich_text(PROMPT_PAGE_HELP)}},
        {"type": "code", "code": {"language": "plain text", "rich_text": rich_text(DEFAULT_CLIP_PROMPT)}},
    ]


def _match_prompt_title(title: str) -> int:
    return 0 if title.strip() == PROMPT_PAGE_TITLE else 99


async def get_clip_prompt(*, archive_db: str = "", notion_token: str = "",
                          force: bool = False) -> tuple[str, str, str]:
    """Return any custom text, its status, and the editable page ID."""
    from notion_writer import NotionError, _clean_id, _get_client, _list_blocks

    default_db = _clean_id(env("NOTION_DB_ARCHIVE"))
    db = _clean_id(archive_db) if archive_db or notion_token else default_db
    allow_default_parent = db == default_db and (not notion_token or notion_token == env("NOTION_TOKEN"))
    if not (notion_token or env("NOTION_TOKEN")) or not (
        db or (allow_default_parent and env("NOTION_PARENT_PAGE_ID"))
    ):
        return "", "系统默认（未配置归档位置）", ""
    key = configuration_scope(db, notion_token)
    expires, page_id = _locations.get(key, (0.0, ""))
    try:
        async with asyncio.timeout(8):
            client = _get_client()
            if force or expires <= time.monotonic():
                page_id = await find_archive_config_page(
                    client, _match_prompt_title, archive_db=db, notion_token=notion_token,
                    allow_default_parent=allow_default_parent,
                )
                _locations[key] = (time.monotonic() + 60, page_id)
            if not page_id:
                return "", "系统默认（未找到剪藏 Prompt 页面）", ""
            # Only the page location is cached. Both the web and Telegram workers
            # read the current text, even when /reload ran on a different worker.
            blocks = await _list_blocks(client, page_id, token=notion_token)
    except (NotionError, TimeoutError) as exc:
        _locations.pop(key, None)
        log.warning("读取 Notion 剪藏 Prompt 失败：%s", type(exc).__name__)
        return "", "系统默认（暂时无法读取配置）", page_id

    code_blocks = [
        "".join(item.get("plain_text") or item.get("text", {}).get("content", "")
                for item in block["code"].get("rich_text", []))
        for block in blocks if block.get("type") == "code"
    ]
    prompt = "\n\n".join(text.strip() for text in code_blocks if text.strip())
    if len(prompt) > PROMPT_MAX_LENGTH:
        return "", f"系统默认（提示词超过 {PROMPT_MAX_LENGTH} 字符）", page_id
    if not prompt:
        return "", "系统默认（代码块为空）", page_id
    if prompt == DEFAULT_CLIP_PROMPT:
        return "", "系统默认（可编辑页面里的提示词）", page_id
    return prompt, "Notion 自定义（已生效）", page_id
