import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from cryptography.fernet import Fernet

import config


class TenantConfiguration(unittest.TestCase):
    def setUp(self):
        patcher = patch.dict(os.environ, {
            "USER_CONFIGS": "", "USER_CONFIGS_FILE": "", "ALLOWED_USER_ID": "42,43",
            "NOTION_TOKEN": "default-token", "NOTION_DB_ARCHIVE": "admin-db",
            "MONTHLY_BUDGET_USD": "", "QUOTA_POLICY": "",
        })
        patcher.start()
        self.addCleanup(patcher.stop)
        config._parse_user_configs.cache_clear()
        self.addCleanup(config._parse_user_configs.cache_clear)

    def test_only_absent_mapping_enables_legacy_default(self):
        self.assertEqual(config.resolve_user_context(42).archive_db, "admin-db")
        for raw in ("{}", "[]", "garbled", '{"42":{"archive_db":""}}'):
            with self.subTest(raw=raw), patch.dict(os.environ, {"USER_CONFIGS": raw}):
                self.assertTrue(config.multi_user_enabled())
                self.assertEqual(config.allowed_user_ids(), set())
                self.assertIsNone(config.resolve_user_context(42))
                self.assertIsNone(config.resolve_user_context(None))

    def test_invalid_secret_bundle_blocks_startup_instead_of_implicit_legacy_mode(self):
        for raw in ("broken", "[]"):
            with self.subTest(raw=raw), patch.dict(os.environ, {"CLIPPER_SECRETS_JSON": raw}):
                with self.assertRaisesRegex(RuntimeError, "CLIPPER_SECRETS_JSON"):
                    config.load_secret_bundle()

    def test_missing_empty_and_replaced_mapping_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "users.json")
            with patch.dict(os.environ, {"USER_CONFIGS_FILE": str(path)}):
                self.assertIsNone(config.resolve_user_context(42))
                path.write_text("")
                self.assertIsNone(config.resolve_user_context(42))
                path.write_text('{"42":{"archive_db":"member-db"}}')
                self.assertEqual(config.resolve_user_context(42).archive_db, "member-db")
                path.unlink()
                self.assertIsNone(config.resolve_user_context(42))

    def test_invalid_budget_or_key_disables_only_that_entry(self):
        for bad in ({"monthly_budget_usd": "x"}, {"monthly_budget_usd": "nan"},
                    {"monthly_budget_usd": "inf"}, {"monthly_budget_usd": -1},
                    {"monthly_budget_usd": True}, {"quota_policy": "unknown"},
                    {"notion_token": "enc:invalid"}):
            mapping = {"42": {"archive_db": "a", **bad}, "43": {"archive_db": "b", "monthly_budget_usd": 0}}
            with self.subTest(bad=bad), patch.dict(os.environ, {"USER_CONFIGS": json.dumps(mapping)}):
                self.assertEqual(config.allowed_user_ids(), {43})
                self.assertIsNone(config.resolve_user_context(42))
                self.assertEqual(config.resolve_user_context(43).archive_db, "b")

    def test_shared_parse_cache_and_credential_rotation(self):
        master = Fernet.generate_key()
        encrypted = "enc:" + Fernet(master).encrypt(b"private").decode()
        mapping = json.dumps({"42": {"archive_db": "a", "notion_token": encrypted},
                              "43": {"archive_db": "b"}})
        with (patch.dict(os.environ, {"USER_CONFIGS": mapping, "CLIPPER_MASTER_KEY": master.decode()}),
              patch.object(config, "decrypt_secret", wraps=config.decrypt_secret) as decrypt):
            for _ in range(3):
                self.assertEqual(config.resolve_user_context(42).notion_token, "private")
                self.assertEqual(config.allowed_user_ids(), {42, 43})
            self.assertEqual(decrypt.call_count, 1)
            with patch.dict(os.environ, {"CLIPPER_MASTER_KEY": Fernet.generate_key().decode(), "NOTION_TOKEN": "new"}):
                self.assertIsNone(config.resolve_user_context(42))
                self.assertEqual(config.resolve_user_context(43).notion_token, "new")
            with patch.dict(os.environ, {"ALLOWED_USER_ID": "bad-id"}):
                self.assertEqual(config.allowed_user_ids(), set())

    def test_invalid_global_budget_does_not_enable_unlimited_calls(self):
        with patch.dict(os.environ, {"MONTHLY_BUDGET_USD": "-1"}):
            self.assertIsNone(config.resolve_user_context(42))
