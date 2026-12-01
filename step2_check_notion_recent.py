"""
Step 2 verification helper: query the production Notion archive DB for the
most recent entries, to check whether the synthetic webhook test produced a
REAL video-evidence archive or a silent FALLBACK placeholder (the candidate
code's prepare_video() catches all exceptions and writes a FALLBACK note
without raising, so an HTTP 200 + no ERROR log does not by itself prove
success).

Only reads Notion; writes nothing. Does not print NOTION_TOKEN.

Usage: python step2_check_notion_recent.py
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
    db_raw = cfg.get("NOTION_DB_ARCHIVE", "")
    if not token or not db_raw:
        sys.exit("ERROR: .env missing NOTION_TOKEN / NOTION_DB_ARCHIVE")
    db_id = clean_id(db_raw)

    db = call(token, "GET", f"/databases/{db_id}")
    sources = db.get("data_sources") or []
    if not sources:
        sys.exit("ERROR: archive database has no data sources")
    ds_id = sources[0]["id"]

    result = call(token, "POST", f"/data_sources/{ds_id}/query", {
        "page_size": 5,
        "sorts": [{"timestamp": "created_time", "direction": "descending"}],
    })

    print(f"Most recent {len(result.get('results', []))} entries in archive DB (newest first):\n")
    for page in result.get("results", []):
        props = page.get("properties", {})
        name = plain_text((props.get("Name") or {}).get("title"))
        status = ((props.get("Status") or {}).get("select") or {}).get("name", "")
        category = ((props.get("Category") or {}).get("select") or {}).get("name", "")
        summary = plain_text((props.get("Summary") or {}).get("rich_text"))
        url_prop = (props.get("URL") or {}).get("url", "")
        created = page.get("created_time", "")
        page_url = page.get("url", "")
        print(f"- [{created}] Status={status!r} Category={category!r}")
        print(f"  Name: {name}")
        print(f"  Summary: {summary[:200]}")
        print(f"  URL field: {url_prop}")
        print(f"  Notion page: {page_url}\n")


if __name__ == "__main__":
    main()
