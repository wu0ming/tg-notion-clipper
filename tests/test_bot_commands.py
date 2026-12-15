import inspect
import json
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import httpx

import app
import bot_commands
import sync_bot_commands as sync_mod
from config import UserContext

TOKEN = "123456:SECRET-token-value"


class FakeTelegram:
    """In-memory Bot API: commands keyed by (scope type, language_code)."""

    def __init__(self, menus=None, button=None, fail=None):
        self.menus = dict(menus or {})
        self.button = button or {"type": "commands"}
        self.fail = dict(fail or {})   # method -> remaining failures
        self.calls: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        assert TOKEN in request.url.path
        self.calls.append(method)
        if self.fail.get(method):
            self.fail[method] -= 1
            return httpx.Response(502, json={"ok": False, "description": f"Bad Gateway for bot{TOKEN}"})
        body = json.loads(request.content or b"{}")
        key = ((body.get("scope") or {}).get("type", "default"), body.get("language_code", ""))
        if method == "getMyCommands":
            return httpx.Response(200, json={"ok": True, "result": self.menus.get(key, [])})
        if method == "setMyCommands":
            self.menus[key] = body["commands"]
            return httpx.Response(200, json={"ok": True, "result": True})
        if method == "deleteMyCommands":
            self.menus.pop(key, None)
            return httpx.Response(200, json={"ok": True, "result": True})
        if method == "getChatMenuButton":
            return httpx.Response(200, json={"ok": True, "result": self.button})
        return httpx.Response(400, json={"ok": False, "description": f"unexpected {method}"})

    @property
    def writes(self):
        return [c for c in self.calls if c.startswith(("set", "delete"))]


LIVE_OLD_MENU = [
    {"command": "help", "description": "查看使用说明"},
    {"command": "categories", "description": "查看当前启用的分类"},
    {"command": "prompt", "description": "配置剪藏提示词"},
    {"command": "reload", "description": "刷新 Notion 分类、模板和剪藏提示词"},
    {"command": "clipkey", "description": "获取浏览器剪藏配对码"},
    {"command": "id", "description": "获取 Telegram 用户数字 ID"},
]


class TestRegistry(unittest.TestCase):
    def test_menu_order_matches_issue_and_scopes(self):
        private = [c["command"] for c in bot_commands.menu_commands(tasks_enabled=True, private=True)]
        self.assertEqual(private, ["video", "recent", "find", "stats", "help", "queue", "retryclip", "categories",
                                   "retag", "template", "prompt", "reload", "clipkey", "id"])
        group = [c["command"] for c in bot_commands.menu_commands(tasks_enabled=False, private=False)]
        self.assertNotIn("prompt", group)
        self.assertNotIn("clipkey", group)
        self.assertNotIn("queue", group)
        self.assertNotIn("start", private)
        for c in bot_commands.COMMANDS:
            self.assertRegex(c.name, r"^[a-z0-9_]{1,32}$")
            self.assertTrue(3 <= len(c.description) <= 256)

    def test_every_registered_command_has_a_handler(self):
        source = inspect.getsource(app._process_message)
        handled = set(re.findall(r'"(/[a-z0-9_]+)"', source))
        for c in bot_commands.COMMANDS:
            self.assertIn(c.slash, handled, f"{c.slash} 在菜单或帮助中出现，但 _process_message 没有处理")

    def test_help_hides_task_and_private_commands(self):
        off = bot_commands.help_text(tasks_enabled=False, private=True)
        self.assertNotIn("/queue", off)
        self.assertNotIn("/retryclip", off)
        self.assertIn("/clipkey", off)
        on = bot_commands.help_text(tasks_enabled=True, private=True)
        self.assertIn("/queue", on)
        self.assertIn("任务恢复", on)
        group = bot_commands.help_text(tasks_enabled=True, private=False)
        self.assertNotIn("/clipkey", group)
        self.assertNotIn("/prompt", group)
        for name in bot_commands.GROUP_ORDER:
            self.assertIn(name, on)
        self.assertLess(on.index("日常剪藏"), on.index("查找与统计"))
        self.assertLess(len(on), 4096)

    def test_command_token(self):
        self.assertTrue(bot_commands.is_command_token("/foo"))
        self.assertFalse(bot_commands.is_command_token("/usr/bin"))
        self.assertFalse(bot_commands.is_command_token("/"))


class TestDispatch(unittest.IsolatedAsyncioTestCase):
    ctx = UserContext(user_id=7, archive_db="archive", notion_token="token")

    async def send(self, text, chat_type="private", durable=False, **extra):
        msg = {"message_id": 1, "chat": {"id": 7, "type": chat_type}, "from": {"id": 7}, "text": text, **extra}
        with (patch.object(app, "resolve_user_context", return_value=self.ctx),
              patch.object(app, "_durable_archive_enabled", return_value=durable),
              patch.object(app, "_archive_message", AsyncMock()) as archive,
              patch.object(app, "_run_archive", AsyncMock()) as run_archive,
              patch.object(app, "save_to_notion", AsyncMock()) as save,
              patch.object(app, "query_notion_clips", AsyncMock()) as query,
              patch.object(app, "set_reaction", AsyncMock()),
              patch.object(app, "tg_call", AsyncMock()),
              patch.object(app, "reply", AsyncMock()) as reply):
            self.assertTrue(await app._process_message({"update_id": 5, "message": msg}))
        for fn in (archive, run_archive, save, query):
            fn.assert_not_awaited()
        reply.assert_awaited_once()
        return reply.await_args.args[1]

    async def test_help_and_start_share_generated_text(self):
        private = await self.send("/help")
        self.assertEqual(private, await self.send("/start"))
        self.assertNotIn("/queue", private)
        self.assertIn("/queue", await self.send("/help", durable=True))
        group = await self.send("/help@SomeBot", chat_type="supergroup", durable=True)
        self.assertNotIn("/clipkey", group)
        self.assertNotIn("/prompt", group)

    async def test_bare_video_and_find_only_guide(self):
        video = await self.send("/video")
        self.assertIn("回复自己发的视频或链接，或把链接和命令一起发送", video)
        self.assertIn("/video 只要第2和第4个动作，附截图和短片", video)
        self.assertIn("/video 00:03-00:06 动图", video)
        self.assertIn("/find 深蹲", await self.send("/find"))

    async def test_missing_arguments_explain_where_ids_come_from(self):
        self.assertIn("任务编号", await self.send("/queue", durable=True))
        self.assertIn("失败回执", await self.send("/retryclip", durable=True))
        self.assertIn("Notion 页面链接", await self.send("/retag"))

    async def test_disabled_and_unknown_commands_stop(self):
        self.assertIn("未启用", await self.send("/retryclip 0123456789abcdef0123456789abcdef"))
        self.assertIn("未启用", await self.send("/queue 0123456789abcdef0123456789abcdef"))
        self.assertIn("/help", await self.send("/vidoe 00:03"))

    async def test_forwarded_command_is_not_executed(self):
        msg = {"message_id": 1, "chat": {"id": 7, "type": "private"}, "from": {"id": 7}, "text": "/help",
               "forward_origin": {"type": "hidden_user", "sender_user_name": "x", "date": 1}}
        with (patch.object(app, "resolve_user_context", return_value=self.ctx),
              patch.object(app, "_durable_archive_enabled", return_value=False),
              patch.object(app, "help_text") as help_fn,
              patch.object(app, "_archive_message", AsyncMock(return_value=("ok", "👌"))) as archive,
              patch.object(app, "set_reaction", AsyncMock()),
              patch.object(app, "tg_call", AsyncMock(return_value=None)),
              patch.object(app, "reply", AsyncMock())):
            await app._process_message({"update_id": 6, "message": msg})
        help_fn.assert_not_called()
        archive.assert_awaited_once()


class TestSync(unittest.TestCase):
    def run_sync(self, fake, *, check=False, prune=False, tasks=False):
        api = sync_mod.TelegramApi(TOKEN, transport=httpx.MockTransport(fake), sleep=lambda _: None)
        try:
            return sync_mod.sync(api, sync_mod.desired_menus(tasks), check=check, prune=prune, languages=("zh", "en"))
        finally:
            api.close()

    def test_first_sync_writes_second_sync_is_zero_writes(self):
        fake = FakeTelegram({("default", ""): LIVE_OLD_MENU})
        report = self.run_sync(fake)
        self.assertEqual(fake.writes, ["setMyCommands"] * 3)
        self.assertEqual(report.writes, 3)
        self.assertEqual([c["command"] for c in fake.menus[("all_private_chats", "")]][:5],
                         ["video", "recent", "find", "stats", "help"])
        self.assertNotIn("clipkey", [c["command"] for c in fake.menus[("all_group_chats", "")]])
        self.assertTrue(any("说明过时" in line for line in report.lines))
        fake.calls.clear()
        again = self.run_sync(fake)
        self.assertEqual(fake.writes, [])
        self.assertEqual(again.writes, 0)
        self.assertEqual(again.differences, 0)

    def test_check_mode_is_read_only(self):
        fake = FakeTelegram({("default", ""): LIVE_OLD_MENU})
        report = self.run_sync(fake, check=True, prune=True)
        self.assertEqual(fake.writes, [])
        self.assertEqual(report.differences, 3)

    def test_web_app_button_is_preserved_and_overrides_reported(self):
        fake = FakeTelegram({("all_private_chats", "en"): LIVE_OLD_MENU[:1]},
                            button={"type": "web_app", "text": "打开", "web_app": {"url": "https://example.com"}})
        report = self.run_sync(fake)
        self.assertNotIn("setChatMenuButton", fake.calls)
        self.assertNotIn("deleteMyCommands", fake.calls)
        self.assertTrue(any("Web App" in line for line in report.lines))
        self.assertTrue(any("language_code=en" in line and "--prune" in line for line in report.lines))
        self.run_sync(fake, prune=True)
        self.assertNotIn(("all_private_chats", "en"), fake.menus)

    def test_api_failure_is_reported_without_token_and_retry_succeeds(self):
        fake = FakeTelegram(fail={"setMyCommands": 3})
        with self.assertRaises(sync_mod.SyncError) as caught:
            self.run_sync(fake)
        self.assertNotIn(TOKEN, str(caught.exception))
        self.assertIn("setMyCommands", str(caught.exception))
        report = self.run_sync(fake)
        self.assertEqual(report.writes, 3)
        self.assertEqual(self.run_sync(fake).writes, 0)

    def test_enable_condition_comes_from_target_env_file_and_cli_never_prints_token(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text(f'TELEGRAM_BOT_TOKEN="{TOKEN}"\nTELEGRAM_STATE_BUCKET=bucket-a\n', encoding="utf-8")
            fake = FakeTelegram(fail={"getMyCommands": 3})
            with (patch.dict("os.environ", {"TELEGRAM_STATE_BUCKET": ""}),
                  patch.object(sync_mod.time, "sleep", lambda _: None),
                  patch("sys.stdout") as out, patch("sys.stderr") as err):
                self.assertEqual(sync_mod.main(["--env-file", str(env_file)], transport=httpx.MockTransport(fake)), 2)
                self.assertEqual(sync_mod.main(["--env-file", str(env_file)], transport=httpx.MockTransport(fake)), 0)
                self.assertEqual(sync_mod.main(["--check", "--env-file", str(env_file)],
                                               transport=httpx.MockTransport(fake)), 0)
            printed = "".join(str(c.args[0]) for c in out.write.call_args_list + err.write.call_args_list if c.args)
            self.assertNotIn(TOKEN, printed)
            self.assertIn("queue", [c["command"] for c in fake.menus[("all_private_chats", "")]])
            fake.menus[("all_private_chats", "")] = []
            with patch("sys.stdout"), patch("sys.stderr"):
                self.assertEqual(sync_mod.main(["--check", "--env-file", str(env_file)],
                                               transport=httpx.MockTransport(fake)), 1)


if __name__ == "__main__":
    unittest.main()
