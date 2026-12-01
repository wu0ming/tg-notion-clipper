"""
Step 2 verification helper (part 2): fetch the FULL page content (blocks) of
the FALLBACK test entry just found in the archive DB, to read the exact
exception type/note recorded by video_archive_writer.prepare_video()'s
except-Exception branch (visible only in page body blocks, not in the
Summary property).

Read-only. Does not print NOTION_TOKEN.

Usage: python step2_check_fallback_detail.py <notion_page_url_or_id>
"""
import json
import sys
import urllib.request
import urllib.error
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
NOTION_API = "https://api.notion.com/v1"
NOTION_VERSION = "2025-09-03"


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


def call(token, method, path, payload=None):
    url = f"{NOTION_API}{path}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": f"Bearer {token}",
        "Notion-Version": NOTION_VERSION,
        "Content-Type": "application/json",
    })
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        print(f"HTTP {e.code} calling {method} {path}: {body}")
        sys.exit(1)


def clean_id(raw):
    raw = raw.strip().split("?")[0].rstrip("/").split("/")[-1]
    return raw.split("-")[-1] if len(raw) > 32 and "-" in raw and len(raw.split("-")[-1]) == 32 else raw


def plain_text(rich_text_list):
    return "".join(x.get("plain_text", "") for x in (rich_text_list or []))


def main():
    cfg = load_env()
    token = cfg.get("NOTION_TOKEN", "")
    if not token:
        sys.exit("ERROR: .env missing NOTION_TOKEN")
    if len(sys.argv) < 2:
        sys.exit("Usage: python step2_check_fallback_detail.py <notion_page_url_or_id>")
    page_id = clean_id(sys.argv[1])

    blocks = call(token, "GET", f"/blocks/{page_id}/children?page_size=100")
    print(f"Page body blocks ({len(blocks.get('results', []))}):\n")
    for b in blocks.get("results", []):
        btype = b.get("type", "")
        body = b.get(btype) or {}
        text = plain_text(body.get("rich_text"))
        if text:
            print(f"[{btype}] {text}")


if __name__ == "__main__":
    main()
