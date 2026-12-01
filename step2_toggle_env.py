"""
Step 2 exception-path test helper: safely toggle ONE non-secret .env config
key at a time, from a small whitelist, for abnormal-scenario testing
(over-budget / Notion write failure), and restore it afterward.

Whitelist-only by design: refuses any key not explicitly allowed below, so
this can never accidentally touch TELEGRAM_BOT_TOKEN, NOTION_TOKEN,
WEBHOOK_SECRET, or any other credential in .env. Only replaces the exact
"KEY=value" line; every other line (including secrets) is left byte-for-byte
untouched.

Usage:
    python step2_toggle_env.py VIDEO_MAX_DURATION_SEC=1
    python step2_toggle_env.py NOTION_DB_ARCHIVE=0000000000000000000000000000ffff
"""
import re
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = BASE_DIR / ".env"

# Only these two non-secret keys may be changed by this script.
ALLOWED_KEYS = {"VIDEO_MAX_DURATION_SEC", "NOTION_DB_ARCHIVE"}


def main():
    if len(sys.argv) != 2 or "=" not in sys.argv[1]:
        sys.exit("Usage: python step2_toggle_env.py KEY=value")
    key, _, value = sys.argv[1].partition("=")
    if key not in ALLOWED_KEYS:
        sys.exit(f"Refused: {key} is not in the test whitelist {sorted(ALLOWED_KEYS)}")

    text = ENV_PATH.read_text(encoding="utf-8-sig")
    pattern = rf"(?m)^{re.escape(key)}=.*$"
    if not re.search(pattern, text):
        sys.exit(f"ERROR: {key}= line not found in .env; refusing to append a new one for a test change")
    old_match = re.search(pattern, text).group(0)
    new_text = re.sub(pattern, f"{key}={value}", text)
    ENV_PATH.write_text(new_text, encoding="utf-8")
    print(f"Updated: {old_match}  ->  {key}={value}")


if __name__ == "__main__":
    main()
