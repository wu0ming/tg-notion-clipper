import json
import os
import time
import unittest
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import httpx

import app
import category_config
import cloud_usage
import notion_writer
import template_config
from config import UserContext


class ServerlessStatsTests(unittest.IsolatedAsyncioTestCase):
    async def test_usage_persists_across_store_instances_and_is_tenant_scoped(self):
        objects = {}

        async def gcs(method, url, **kwargs):
            params = kwargs["params"]
            if method == "POST":
                self.assertEqual(params["ifGenerationMatch"], 0)
                metadata = json.loads(kwargs["content"].split(b"\r\n\r\n")[1].split(b"\r\n")[0])
                objects[metadata["name"]] = {"metadata": metadata["metadata"]}
                return httpx.Response(200, json={})
            return httpx.Response(200, json={"items": [record for name, record in objects.items()
                                                       if name.startswith(params["prefix"])]})

        tokens = dict(prompt_tokens=120, output_tokens=20, thinking_tokens=5, cached_tokens=8, cost_usd=0.00017)
        with (patch.dict(os.environ, {"TELEGRAM_STATE_BUCKET": "private", "TELEGRAM_BOT_TOKEN": "7:test"}),
              patch.object(cloud_usage.StateStore, "_request", side_effect=gcs)):
            await cloud_usage.record_cloud_usage(17, **tokens)
            usage = await cloud_usage.cloud_usage_since(17, time.time() - 7 * 86400)
            self.assertEqual(usage, {"calls": 1, **tokens})
            self.assertEqual((await cloud_usage.cloud_usage_since(18, time.time() - 7 * 86400))["calls"], 0)

    async def test_notion_paginates_and_counts_current_pages_in_both_destinations(self):
        common = {"object": "page", "id": "existing", "properties": {
            "Status": {"select": {"name": "PASS"}}, "FetchTier": {"select": {"name": "Direct"}},
        }}
        replies = [
            {"results": [common], "has_more": True, "next_cursor": "next"},
            {"results": [{**common, "id": "trashed", "in_trash": True}]},
            {"results": [common, {"object": "page", "id": "new", "properties": {}}]},
        ]
        with (patch.object(notion_writer, "_get_client"), patch.object(notion_writer, "resolve_data_source_id",
                                                                      AsyncMock(side_effect=["a", "b"])),
              patch.object(notion_writer, "_request", AsyncMock(side_effect=replies)) as request):
            result = await notion_writer.notion_archive_stats(days=7, scope={"archive_db": "archive", "inbox_db": "inbox"})
        self.assertEqual(result, {"recent_clips": 2, "by_status": {"PASS": 1, "未标注": 1},
                                  "by_tier": {"Direct": 1, "未标注": 1}})
        cutoff = request.await_args_list[0].kwargs["json"]["filter"]["created_time"]["on_or_after"]
        self.assertAlmostEqual(datetime.fromisoformat(cutoff).timestamp(), time.time() - 7 * 86400, delta=1)

    async def test_report_distinguishes_unconfigured_or_unavailable_usage(self):
        ctx = UserContext(17, "archive")
        stats = {"recent_clips": 3, "by_status": {}, "by_tier": {}}
        with (patch.dict(os.environ, {"TELEGRAM_STATE_BUCKET": ""}),
              patch.object(app, "notion_archive_stats", AsyncMock(return_value=stats))):
            self.assertIn("尚未配置持久记录", await app._cloud_stats_message(ctx))
        with (patch.dict(os.environ, {"TELEGRAM_STATE_BUCKET": "private"}),
              patch.object(app, "notion_archive_stats", AsyncMock(return_value=stats)),
              patch.object(app, "cloud_usage_since", AsyncMock(side_effect=OSError))):
            report = await app._cloud_stats_message(ctx)
        self.assertIn("Notion 归档：3 页", report)
        self.assertIn("持久存储读取失败", report)

    async def test_config_cache_refetches_only_on_reload_and_preserves_good_values(self):
        cat = AsyncMock(side_effect=[[{"name": "A"}], OSError(), [{"name": "B"}]])
        tree = AsyncMock(side_effect=[[{"type": "divider"}], OSError(), [{"type": "paragraph"}]])
        async def load_configs(force=False):
            categories, cat_source = await category_config.get_categories(force, config_db="categories")
            blocks, template_source, _ = await template_config.get_template(force, template_page="template")
            return categories[0]["name"], blocks[0]["type"], cat_source, template_source

        with (patch.object(category_config, "_states", {}), patch.object(category_config, "_fetch_from_notion", cat),
              patch.object(template_config, "_template_states", {}), patch.object(template_config, "_fetch_block_tree", tree)):
            self.assertEqual((await load_configs())[:2], ("A", "divider"))
            with patch("time.time", return_value=time.time() + 3600):
                self.assertEqual((await load_configs())[:2], ("A", "divider"))
            a, b, cat_source, template_source = await load_configs(True)
            self.assertEqual((a, b), ("A", "divider"))
            self.assertIn("刷新失败", cat_source)
            self.assertIn("刷新失败", template_source)
            self.assertEqual((await load_configs(True))[:2], ("B", "paragraph"))
        self.assertEqual((cat.await_count, tree.await_count), (3, 3))
