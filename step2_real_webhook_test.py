"""
Step 2 (modified per user instruction): deploy candidate code directly to the
existing production Cloud Run service (no isolated test bot/Notion/Cloud Run),
then run one real functional test against the live webhook using the same
case already validated in dev (docs real-video verification record):
  bilibili short link https://www.bilibili.com/video/BV1zT421i7NG/
  instruction: archive the 4 key knee-pop actions with screenshots + short clips

Secrets are read from local .env at runtime and NEVER printed.

Usage: python step2_real_webhook_test.py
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
    secret = cfg.get("WEBHOOK_SECRET", "")
    allowed_raw = cfg.get("ALLOWED_USER_ID", "")
    if not token or not secret or not allowed_raw:
        sys.exit("ERROR: .env missing TELEGRAM_BOT_TOKEN / WEBHOOK_SECRET / ALLOWED_USER_ID")

    user_id = int(allowed_raw.replace(";", ",").split(",")[0].strip())

    # 1. Discover current webhook URL (should be the same production service URL)
    info = tg_api(token, "getWebhookInfo")
    webhook_url = (info.get("result") or {}).get("url", "")
    if not webhook_url:
        sys.exit("ERROR: no webhook URL currently registered with Telegram - aborting test")
    print("Target webhook URL:", webhook_url)
    print("pending_update_count before test:", (info.get("result") or {}).get("pending_update_count"))

    # 2. Build a synthetic Telegram Update mirroring the real validated case
    #    (docs real-video verification record: 06:44 clip, 4 knee-pop actions)
    now = int(time.time())
    update_id = 900000000 + (now % 100000)
    message_id = 800000 + (now % 100000)
    text = (
        "https://www.bilibili.com/video/BV1zT421i7NG/\n"
        "请把视频中针对膝盖弹响的四个关键动作归档，附截图和短视频"
    )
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

    # 3. POST to the live webhook with the correct secret header, exactly as Telegram would
    req = urllib.request.Request(
        webhook_url,
        data=json.dumps(update).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "X-Telegram-Bot-Api-Secret-Token": secret,
        },
        method="POST",
    )
    print("\nSending synthetic webhook request (same case as docs real-video verification record)...")
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=180) as resp:
            body = resp.read().decode("utf-8")
            print(f"HTTP {resp.status} in {time.time() - t0:.1f}s")
            print("Response body:", body)
    except urllib.error.HTTPError as e:
        print(f"HTTP {e.code} in {time.time() - t0:.1f}s")
        print("Error body:", e.read().decode("utf-8", "replace"))
    except Exception as e:
        print(f"Request failed after {time.time() - t0:.1f}s:", type(e).__name__, str(e))

    # 4. Re-check webhook health after the call (should still be clean / no pending backlog)
    info2 = tg_api(token, "getWebhookInfo")
    print("\npending_update_count after test:", (info2.get("result") or {}).get("pending_update_count"))
    last_error = (info2.get("result") or {}).get("last_error_message")
    if last_error:
        print("last_error_message:", last_error)
    print(
        "\nCheck your real Telegram chat with the bot for its reply (processing emoji -> archived link),"
        " and check the Notion archive for the new test page (delete it afterwards)."
    )


if __name__ == "__main__":
    main()
