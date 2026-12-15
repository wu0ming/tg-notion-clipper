"""
Description: Telegram Bot 命令的唯一登记表。命令菜单（setMyCommands）、/start 与 /help 文案、
             无参数引导都由这里生成，避免菜单、帮助和实际处理逻辑各写一份而逐渐不一致。
Changelog:
- v3.2 (2026-12): 新增（#32）。按日常剪藏 / 查找与统计 / 任务恢复 / 配置分组，
                  支持仅私聊命令与依赖持久化任务的命令。
"""
from __future__ import annotations

from dataclasses import dataclass
import re

GROUP_DAILY = "日常剪藏"
GROUP_FIND = "查找与统计"
GROUP_TASKS = "任务恢复"
GROUP_CONFIG = "配置"
GROUP_ORDER = (GROUP_DAILY, GROUP_FIND, GROUP_TASKS, GROUP_CONFIG)

_GROUP_ICONS = {GROUP_DAILY: "📎", GROUP_FIND: "🔎", GROUP_TASKS: "⏳", GROUP_CONFIG: "⚙️"}


@dataclass(frozen=True)
class BotCommand:
    name: str                       # 不含斜杠，Telegram 要求小写字母、数字、下划线
    description: str                # 菜单里展示的短说明
    group: str
    usage: str                      # /help 中的写法
    examples: tuple[str, ...] = ()
    private_only: bool = False      # 仅私聊可用，群聊菜单和帮助不展示
    requires_tasks: bool = False    # 仅在启用持久化任务（TELEGRAM_STATE_BUCKET 或本地 SQLite）时可用
    in_menu: bool = True

    @property
    def slash(self) -> str:
        return "/" + self.name


# 顺序即菜单顺序（见 #32 建议表）。
COMMANDS: tuple[BotCommand, ...] = (
    BotCommand("video", "剪藏视频动作、截图或指定片段", GROUP_DAILY,
               "/video 要求：回复自己发的视频或链接，或把链接和命令一起发送",
               ("/video 只要第2和第4个动作，附截图和短片", "/video 00:03-00:06 动图",
                "/video 四个动作，动图+视频", "/video 只要动作分解图")),
    BotCommand("recent", "查看最近剪藏，默认 5 条", GROUP_FIND, "/recent [数量] 查看最近归档（默认 5 条，最多 20）",
               ("/recent", "/recent 10")),
    BotCommand("find", "按关键词搜索笔记", GROUP_FIND, "/find 关键词 搜索归档（本地索引 + Notion 云端）",
               ("/find 深蹲", "/find prompt engineering")),
    BotCommand("stats", "查看近 7 天剪藏和 AI 用量", GROUP_FIND, "/stats 查看近 7 天归档和 AI 用量"),
    BotCommand("help", "查看剪藏方法和指令示例", GROUP_CONFIG, "/help 查看本说明"),
    BotCommand("queue", "用任务编号查询归档进度", GROUP_TASKS,
               "/queue <任务编号> 查看状态、尝试次数和已归档的链接",
               ("/queue 0123456789abcdef0123456789abcdef",), requires_tasks=True),
    BotCommand("retryclip", "按失败回执恢复任务", GROUP_TASKS,
               "/retryclip <任务编号> 按失败回执提示在原会话恢复，无需重新转发",
               ("/retryclip 0123456789abcdef0123456789abcdef",), requires_tasks=True),
    BotCommand("categories", "查看已启用的分类", GROUP_CONFIG, "/categories 查看已启用的分类"),
    BotCommand("retag", "修改已归档笔记的标签", GROUP_CONFIG, "/retag <页面ID> 标签1 标签2 修改标签",
               ("/retag 1a2b3c4d5e6f7a8b9c0d1e2f3a4b5c6d 健身 拉伸",)),
    BotCommand("template", "查看当前归档模板", GROUP_CONFIG, "/template 查看当前归档模板"),
    BotCommand("prompt", "打开 Notion 编辑剪藏提示词", GROUP_CONFIG,
               "/prompt 打开 Notion 编辑主提示词和素材消息模板（仅私聊）", private_only=True),
    BotCommand("reload", "重新读取 Notion 配置", GROUP_CONFIG, "/reload 重新读取 Notion 分类、模板和提示词"),
    BotCommand("clipkey", "获取浏览器剪藏配对码", GROUP_CONFIG, "/clipkey 获取浏览器剪藏配对码（仅私聊）",
               private_only=True),
    BotCommand("id", "查看我的 Telegram 数字 ID", GROUP_CONFIG, "/id 查看 Telegram 数字 ID（首次配置白名单用）"),
    BotCommand("start", "开始使用", GROUP_CONFIG, "/start 与 /help 相同", in_menu=False),
)

_BY_SLASH = {c.slash: c for c in COMMANDS}
_COMMAND_TOKEN = re.compile(r"/[a-z0-9_]{1,32}")

# 管理的 Telegram 命令作用域：(scope type, 是否私聊)。default 作为兜底，按群聊口径（不含仅私聊命令）。
MANAGED_SCOPES: tuple[tuple[str, bool], ...] = (
    ("default", False),
    ("all_private_chats", True),
    ("all_group_chats", False),
)


def get(slash: str) -> BotCommand | None:
    return _BY_SLASH.get(slash)


def is_command_token(cmd: str) -> bool:
    """`/usr/bin` 或 `/12:30` 之类不是命令，只有形如 /name 的才按命令处理。"""
    return bool(_COMMAND_TOKEN.fullmatch(cmd or ""))


def visible(command: BotCommand, *, tasks_enabled: bool, private: bool) -> bool:
    return (tasks_enabled or not command.requires_tasks) and (private or not command.private_only)


def menu_commands(*, tasks_enabled: bool, private: bool) -> list[dict]:
    return [{"command": c.name, "description": c.description}
            for c in COMMANDS if c.in_menu and visible(c, tasks_enabled=tasks_enabled, private=private)]


def help_text(*, tasks_enabled: bool, private: bool = True) -> str:
    sections: list[str] = []
    for group in GROUP_ORDER:
        lines = [f"{_GROUP_ICONS[group]} {group}"]
        if group == GROUP_DAILY:
            lines += [
                "直接发或转发文字、链接、图片、相册、语音、视频或 PDF，我会分类打标并保存到 Notion。",
                "· 可附「批注：内容」和 #标签；相册支持 #合并 / #拆分。",
                "· 视频可直接附要求，例如「只归档靠墙静蹲的片段，保留截图」。",
                "· 回复自己已归档的原消息，发「批注：内容」可补充笔记。",
                "· 👀 已接收或处理中 · 👌 已归档 · 👍 已收录 · 🤔 降级留存 · 👎 归档未完成",
            ]
        if group == GROUP_TASKS:
            lines.append("归档完成后，原进度消息会更新并附上 Notion 链接。任务编号见进度或失败回执。")
        commands = [c for c in COMMANDS if c.group == group and c.in_menu
                    and visible(c, tasks_enabled=tasks_enabled, private=private)]
        if group != GROUP_DAILY and not commands:
            continue
        for c in commands:
            lines.append(f"· {c.usage}")
            if c.name == "video":
                lines += [f"  例：{e}" for e in c.examples]
        sections.append("\n".join(lines))
    if not private:
        sections.append("提示词编辑、浏览器配对等私人设置，请在与 Bot 的私聊中发 /help 查看。")
    return "\n\n".join(sections)


def _examples(name: str) -> str:
    return "\n".join(_BY_SLASH["/" + name].examples)


VIDEO_GUIDE = (
    "🎬 /video 需要素材：回复自己发的视频或链接，或把链接和命令一起发送。\n"
    "可复制的例子：\n" + _examples("video") + "\n"
    "支持 B 站、YouTube 等链接。只想要普通摘要时，直接发送视频和要求即可。"
)

FIND_GUIDE = "🔎 用法：/find 关键词（本地索引 + Notion 云端检索，支持中英文）\n例：\n" + _examples("find")

QUEUE_GUIDE = (
    "⏳ 用法：/queue <任务编号>\n例：" + _examples("queue") + "\n"
    "任务编号是进度消息或失败回执里「任务编号：」后面的 32 位字母数字。"
)

RETRY_GUIDE = (
    "🔁 用法：/retryclip <任务编号>\n例：" + _examples("retryclip") + "\n"
    "任务编号见失败回执中「/retryclip …」那一行，可直接点按复制。"
)

RETAG_GUIDE = (
    "🏷️ 用法：/retag <页面ID> 新标签1 新标签2\n例：" + _examples("retag") + "\n"
    "页面ID 是 Notion 页面链接末尾的 32 位编号，可从归档回执、/recent 或 /find 的结果链接中取得。"
)

TASKS_DISABLED = "⏳ 当前部署未启用持久化任务，/queue 和 /retryclip 不可用。发 /help 查看可用指令。"


def unknown_command_text(cmd: str) -> str:
    return f"未识别的指令 {cmd}，本条消息未归档。发 /help 查看可用指令；若要保存这段文字，请去掉开头的斜杠再发送。"
