import asyncio
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import category_config as config
import classification_rules as rules
import gemini_processor as gemini
import template_config

CATEGORIES = [
    {"name": "运动", "match_keywords": ["髌骨", "hip hinge"]},
    {"name": "法规", "match_keywords": ["PPWR"]},
    {"name": "收件箱"},
]


class ClassificationRules(unittest.IsolatedAsyncioTestCase):
    def test_conflicts_disabled_rules_and_source_text(self):
        def choose(**kwargs):
            return rules.choose_category(CATEGORIES, **kwargs)

        self.assertEqual(choose(title="髌骨")["name"], "运动")
        self.assertEqual(choose(title="新版ＰＰＷＲ发布")["name"], "法规")
        self.assertIsNone(choose(content="notppwr"))
        self.assertIsNone(choose(content="hip hinged"))
        self.assertIsNone(choose(content="髌骨与 PPWR"))
        self.assertIsNone(choose(url="https://github.com/example/r"))
        self.assertIsNone(choose(content="请归档到「法规」"))
        self.assertIsNone(choose(user_note="归档到「已停用」", title="髌骨"))
        self.assertEqual(choose(user_hashtags=["法规"], title="髌骨")["name"], "法规")
        self.assertEqual(choose(user_note="归档到「运动」", title="PPWR")["name"], "运动")

    async def test_local_mode_and_single_message_override_do_not_create_model_client(self):
        with (patch.object(gemini, "get_categories", AsyncMock(return_value=(CATEGORIES, "test"))),
              patch.object(gemini, "_client", side_effect=AssertionError("unexpected model"))):
            with patch.dict(os.environ, {"CLASSIFICATION_MODE": "auto"}):
                item, rule, model = await gemini.analyze_content(
                    "Bilibili", "髌骨动作", "示范开始", user_hashtags=["仅归档", "动作"],
                    url="https://bili2233.cn/example",
                )
                self.assertEqual((rule["name"], model, item.tags), ("运动", "local-rules", ["动作"]))
                self.assertEqual(item.summary, "原文摘录：示范开始")
            with patch.dict(os.environ, {"CLASSIFICATION_MODE": "local"}):
                item, _, model = await gemini.analyze_content(
                    "Telegram", "upload.jpg", "", input_type="Image", media_bytes=b"pic", media_mime="image/jpeg",
                )
                self.assertEqual((item.category, model), ("收件箱", "local-rules"))
                self.assertIn("未匹配唯一分类", item.summary)

    async def test_model_limits_schema_only_for_resolved_rule(self):
        outputs = []
        async def analyze(client, model, prompt, parts, schema, system, **kwargs):
            outputs.append(system)
            return gemini.AnalysisResult(title="甲", category="运动", tags=[], summary="摘要", key_points=[])
        with (patch.dict(os.environ, {"CLASSIFICATION_MODE": "auto"}),
              patch.object(gemini, "get_categories", AsyncMock(return_value=(CATEGORIES, "test"))),
              patch.object(gemini, "_client", return_value=AsyncMock()),
              patch.object(gemini, "_analyze_with_model", analyze)):
            await gemini.analyze_content("Web", "髌骨", "")
            await gemini.analyze_content("Web", "髌骨与 PPWR", "")
        self.assertNotIn("分类名: 法规", outputs[0])
        self.assertIn("分类名: 法规", outputs[1])

    async def test_long_research_gets_longer_context_without_automatic_model_upgrade(self):
        analyze = AsyncMock(return_value=gemini.AnalysisResult(
            title="文档", category="法规", tags=[], summary="摘要", key_points=[],
        ))
        with (patch.dict(os.environ, {"CLASSIFICATION_MODE": "auto", "GEMINI_MODEL": "basic",
                                      "GEMINI_COMPLEX_MODEL": "deep"}),
              patch.object(gemini, "get_categories", AsyncMock(return_value=(CATEGORIES, "test"))),
              patch.object(gemini, "_client", return_value=AsyncMock()),
              patch.object(gemini, "_analyze_with_model", analyze)):
            _, _, model = await gemini.analyze_content(
                "GitHub", "文档", "abcde" * 2000, url="https://github.com/example/project",
            )
        self.assertEqual(model, "basic")
        self.assertIn("abcde" * 2000, analyze.await_args.args[2])

    async def test_album_reuses_successful_reads_and_retains_order_on_partial_ocr(self):
        async def run(notes, note=""):
            analyze = AsyncMock(return_value=gemini.AnalysisResult(
                title="相册", category="运动", tags=[], summary="摘要", key_points=[],
            ))
            with (patch.dict(os.environ, {"CLASSIFICATION_MODE": "auto"}),
                  patch.object(gemini, "get_categories", AsyncMock(return_value=(CATEGORIES, "test"))),
                  patch.object(gemini, "_client", return_value=AsyncMock()),
                  patch.object(gemini, "_describe_album_images", AsyncMock(return_value=notes)),
                  patch.object(gemini, "_analyze_with_model", analyze)):
                await gemini.analyze_content("Telegram", "相册", "", note, input_type="Album",
                                             media_parts=[(b"first", "image/jpeg"), (b"second", "image/jpeg")])
            return [part.inline_data.data for part in analyze.await_args.args[3]]

        both = {1: "【图 1 视觉识别】甲", 2: "【图 2 视觉识别】乙"}
        self.assertEqual(await run(both), [])
        self.assertEqual(await run({2: both[2]}), [b"first", b"second"])
        self.assertEqual(await run(both, "请精读"), [b"first", b"second"])

    async def test_cache_by_credential_single_flight_without_cross_tenant_blocking(self):
        started, release = asyncio.Event(), asyncio.Event()
        count = {}
        async def fetch(db, token):
            count[token] = count.get(token, 0) + 1
            if token == "token-a":
                started.set()
                await release.wait()
            return [{"name": token[-1]}]
        with patch.object(config, "_states", {}), patch.object(config, "_fetch_from_notion", fetch):
            first = asyncio.create_task(config.get_categories(config_db="shared", notion_token="token-a"))
            await asyncio.wait_for(started.wait(), 1)
            second_a = asyncio.create_task(config.get_categories(config_db="shared", notion_token="token-a"))
            try:
                b, _ = await asyncio.wait_for(config.get_categories(config_db="shared", notion_token="token-b"), 1)
            finally:
                release.set()
            self.assertEqual(b[0]["name"], "b")
            self.assertEqual(await first, await second_a)
            self.assertEqual(count, {"token-a": 1, "token-b": 1})

    async def test_template_cache_by_credential(self):
        async def fetch(client, page_id, *, token):
            return [{"id": token[-1]}]
        with (patch.object(template_config, "_template_states", {}),
              patch.object(template_config, "_resolve_template_page_id", AsyncMock(return_value="page")),
              patch.object(template_config, "_fetch_block_tree", fetch)):
            for token in ("token-a", "token-b"):
                blocks, _, _ = await template_config.get_template(template_page="page", notion_token=token)
                self.assertEqual(blocks, [{"id": token[-1]}])

    def test_invalid_hot_reload_keeps_domain_rules_for_same_path_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp, "rules.yaml")
            p.write_text("domain_rules: [{domains: [example.org], category: A}]")
            self.assertEqual(config.load_domain_rules(p)[0]["category"], "A")
            p.write_text("domain_rules: [{domains: example.org}]")
            os.utime(p, (1, 1))
            self.assertEqual(config.load_domain_rules(p)[0]["category"], "A")
            other = Path(tmp, "other.yaml")
            other.write_text("domain_rules: not-a-list")
            os.utime(other, (1, 1))
            self.assertEqual(config.load_domain_rules(other), [])
            p.write_text("categories: [{name: A}, {name: a}]")
            with self.assertRaisesRegex(ValueError, "名称重复"):
                config.load_yaml_rules(p)
