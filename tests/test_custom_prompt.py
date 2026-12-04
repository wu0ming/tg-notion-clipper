import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

import app
from config import UserContext
import gemini_processor as gemini
import prompt_config as prompts


class TestCustomPrompt(unittest.IsolatedAsyncioTestCase):
    async def test_notion_edit_reaches_next_model_call_and_reset_restores_default(self):
        instructions = "你是档案整理员。用英文总结，先列出关键数字。"
        material = "请整理这条资料 {{title}}。"
        page_reads = []

        def text_block(kind, text):
            return {"type": kind, kind: {"rich_text": [{"plain_text": text}]}}

        def notion(request):
            path = request.url.path
            if path == "/v1/databases/prompt-archive":
                return httpx.Response(200, json={"parent": {"type": "page_id", "page_id": "archive-parent"}})
            if path == "/v1/blocks/archive-parent/children":
                if not request.url.params.get("start_cursor"):
                    return httpx.Response(200, json={"results": [], "has_more": True, "next_cursor": "page-2"})
                return httpx.Response(200, json={"results": [
                    {"type": "child_page", "id": "prompt-page", "child_page": {"title": prompts.PROMPT_PAGE_TITLE}},
                ]})
            self.assertEqual(path, "/v1/blocks/prompt-page/children")
            page_reads.append(path)
            return httpx.Response(200, json={"results": [
                text_block("paragraph", "页面说明"),
                text_block("heading_2", "系统提示词"),
                text_block("code", instructions),
                text_block("heading_2", "素材消息模板"),
                text_block("code", material),
            ]})

        output = {"title": "Clip", "category": "技术", "summary": "Summary", "tags": [], "key_points": []}
        generate = AsyncMock(return_value=SimpleNamespace(text=json.dumps(output)))
        manager = AsyncMock()
        manager.__aenter__.return_value = SimpleNamespace(models=SimpleNamespace(generate_content=generate))
        rules = [{"name": "技术"}, {"name": "收件箱"}]
        kwargs = {"archive_db": "prompt-archive", "notion_token": "test-prompt", "is_public_only": True}
        async with httpx.AsyncClient(transport=httpx.MockTransport(notion)) as client:
            with (patch("notion_writer._get_client", return_value=client),
                  patch.object(gemini, "_client", return_value=manager) as model_client,
                  patch.object(gemini, "get_categories", AsyncMock(return_value=(rules, "test")))):
                await gemini.analyze_content("Web", "标题", "正文", status="PARTIAL", **kwargs)
                first = generate.await_args.kwargs
                self.assertIn(instructions, first["config"].system_instruction)
                self.assertIn("分类名: 技术", first["config"].system_instruction)
                self.assertNotIn("个人知识管理助手", first["config"].system_instruction)
                self.assertNotIn("页面说明", first["config"].system_instruction)
                self.assertNotIn(prompts.DEFAULT_LANGUAGE, first["config"].system_instruction)
                self.assertIn("请整理这条资料 标题", first["contents"])
                self.assertIn("只有部分内容", first["contents"])
                self.assertIn("正文", first["contents"])
                self.assertNotIn("【输入素材】", first["contents"])
                self.assertIsNotNone(first["config"].response_schema)
                model_client.assert_called_once_with(allow_free=False)

                instructions = "  "
                material = ""
                await gemini.analyze_content("Web", "标题", "正文", **kwargs)
                self.assertIn(prompts.DEFAULT_LANGUAGE, generate.await_args.kwargs["config"].system_instruction)
                self.assertIn("【输入素材】", generate.await_args.kwargs["contents"])
                self.assertEqual(model_client.call_args.kwargs, {"allow_free": True})
        self.assertEqual(len(page_reads), 2)

    def test_seeded_defaults_and_legacy_style(self):
        self.assertEqual(prompts._read_templates(prompts.prompt_seed_blocks()), ({}, "系统默认"))
        old = {"type": "code", "code": {"rich_text": [{"plain_text": "摘要先列时间线。"}]}}
        templates, _ = prompts._read_templates([old])
        system, _ = gemini._prompt_parts(
            [{"name": "技术"}], "Web", "标题", "正文", "", "PASS",
            input_type="Link", suggested_tags=None, user_hashtags=None, extended=False,
            custom_prompt=templates,
        )
        self.assertIn("个人知识管理助手", system)
        self.assertIn("摘要先列时间线。", system)

    async def test_telegram_prompt_checks_private_archive_and_does_not_publish_text(self):
        ctx = UserContext(user_id=7, archive_db="my-archive", notion_token="my-token")
        data = {"message_id": 1, "chat": {"id": 7, "type": "private"}, "from": {"id": 7}, "text": "/prompt"}
        with (patch.object(app, "resolve_user_context", return_value=ctx),
              patch.object(app, "get_clip_prompt",
                           AsyncMock(return_value=({"system": "自定义内容"}, "Notion 自定义", "page"))) as load,
              patch.object(app, "reply", AsyncMock()) as response):
            await app._process_message({"message": data})
            load.assert_awaited_once_with(force=True, archive_db="my-archive", notion_token="my-token")
            private_reply = response.await_args.args[1]
            self.assertIn("https://www.notion.so/page", private_reply)
            self.assertNotIn("自定义内容", private_reply)
            data["chat"]["type"] = "supergroup"
            await app._process_message({"message": data})
            self.assertEqual(load.await_count, 1)
            self.assertNotIn("notion.so", response.await_args.args[1])
