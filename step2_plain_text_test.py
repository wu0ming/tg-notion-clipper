"""
Step 2 acceptance check (remaining item): "production bot still accepts
ordinary messages" — the candidate branch refactored classification_rules.py,
category_config.py, and wrapped the webhook intake with durable_delivery.py's
accept_update(). This sends one plain text note (no video, no URL) through
the live production webhook to confirm the everyday archiving path still
works end-to-end after those changes.

Secrets are read from local .env at runtime and NEVER printed.

Usage: python step2_plain_text_test.py
"""
import json
import sys
import time
import urllib.request
import urllib.error
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent


def load_env():
    cfg = {}
    p = BASE_DIR / ".env"
    if p.exists():
        for line in p.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            cfg[k.strip()] = v.strip().strip('"').strip("'")
    return cfg


def tg_api(token, method, payload=None):
    url = f"https://api.telegram.org/bot{token}/{method}"
    data = json.dumps(payload or {}).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def main():
    cfg = load_env()
    token = cfg.get("TELEGRAM_BOT_TOKEN", "")
    webhook_secret = cfg.get("WEBHOOK_SECRET", "")
    allowed_raw = cfg.get("ALLOWED_USER_ID", "")
    if not token or not webhook_secret or not allowed_raw:
        sys.exit("ERROR: .env missing TELEGRAM_BOT_TOKEN / WEBHOOK_SECRET / ALLOWED_USER_ID")
    user_id = int(allowed_raw.replace(";", ",").split(",")[0].strip())

    info = tg_api(token, "getWebhookInfo")
    webhook_url = (info.get("result") or {}).get("url", "")
    if not webhook_url:
        sys.exit("ERROR: no webhook URL currently registered with Telegram - aborting test")
    print("Target webhook URL:", webhook_url)
    print("pending_update_count before test:", (info.get("result") or {}).get("pending_update_count"))

    now = int(time.time())
    update_id = 910000000 + (now % 100000)
    message_id = 810000 + (now % 100000)
    # Plain text note, no URL, no media: exercises the ordinary archive path
    # (classification_rules.py / category_config.py / notion_writer.py) without
    # touching the video pipeline at all.
    text = "测试笔记：候选版本联测 - 验证普通文字归档流程仍正常工作（可删除）"
    update = {
        "update_id": update_id,
        "message": {
            "message_id": message_id,
            "date": now,
            "chat": {"id": user_id, "type": "private", "first_name": "Test"},
            "from": {"id": user_id, "is_bot": False, "first_name": "Test"},
            "text": text,
        },
    }

    req = urllib.request.Request(
        webhook_url,
        data=json.dumps(update).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "X-Telegram-Bot-Api-Secret-Token": webhook_secret,
        },
        method="POST",
    )
    print("\nSending plain-text webhook request...")
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            body = resp.read().decode("utf-8")
            print(f"HTTP {resp.status} in {time.time() - t0:.1f}s")
            print("Response body:", body)
    except urllib.error.HTTPError as e:
        print(f"HTTP {e.code} in {time.time() - t0:.1f}s")
        print("Error body:", e.read().decode("utf-8", "replace"))
    except Exception as e:
        print(f"Request failed after {time.time() - t0:.1f}s:", type(e).__name__, str(e))

    info2 = tg_api(token, "getWebhookInfo")
    print("\npending_update_count after test:", (info2.get("result") or {}).get("pending_update_count"))
    last_error = (info2.get("result") or {}).get("last_error_message")
    if last_error:
        print("last_error_message:", last_error)


if __name__ == "__main__":
    main()
