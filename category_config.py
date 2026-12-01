"""
Description: 分类配置加载。优先读 Notion「分类配置」表（你在 Notion 里直接增删改行即可生效），5 分钟缓存；
  读取失败时沿用上一次从 Notion 成功读到的分类；未配置或从未读到时才用 rules.yaml 兜底
  配置表字段：分类名 / 描述 / 提取重点 / 标签池 / 建议标签（可选） / 启用 / 排序
Changelog:
- v1.2 (2026-11): 新增
"""
import argparse
import asyncio
import hashlib
import logging
import re
import time
from pathlib import Path

import yaml

from config import env, BASE_DIR
from utils import clean_tags

CACHE_TTL = 300
RULES_PATH = BASE_DIR / "rules.yaml"
F_NAME, F_DESC, F_FOCUS, F_TAGS, F_ENABLED, F_ORDER = "分类名", "描述", "提取重点", "标签池", "启用", "排序"
F_SUGGESTED_TAGS = "建议标签"
F_KEYWORDS = "匹配关键词"
log = logging.getLogger("clipper")

_state: dict[tuple[str, str], dict] = {}
_states: dict[tuple[str, str], dict] = {}
_domain_cache: dict[Path, tuple[float, list[dict]]] = {}


def configuration_scope(target: str, token: str) -> tuple[str, str]:
    credential = (token or env("NOTION_TOKEN")).encode()
    return target, hashlib.sha256(credential).hexdigest()


def _suggested_tags(value: str | list[str] | None) -> list[str]:
    tags = re.split(r"[,，、;；\r\n]+", value) if isinstance(value, str) else value or []
    return clean_tags(tags, limit=len(tags))


def global_suggested_tags() -> list[str]:
    return _suggested_tags(env("GLOBAL_SUGGESTED_TAGS"))


def _yaml_mtime(path: Path = RULES_PATH) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def load_yaml_rules(path: Path = RULES_PATH) -> list[dict]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("categories"), list) or not data["categories"]:
        raise ValueError("categories 需要包含至少一个分类")
    out, names = [], set()
    for index, row in enumerate(data["categories"], 1):
        name = row.get("name") if isinstance(row, dict) else None
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 100 or "," in name:
            raise ValueError(f"categories 第 {index} 项的 name 需要为 1–100 个字符且不含英文逗号")
        name = name.strip()
        if name.casefold() in names:
            raise ValueError(f"categories 第 {index} 项名称重复：{name}")
        names.add(name.casefold())
        normalized = {"name": name}
        for field in ("description", "extraction_focus", "tagging_rule"):
            value = row.get(field, "")
            if not isinstance(value, str):
                raise ValueError(f"{name} 的 {field} 应为文本")
            normalized[field] = value
        for field in ("suggested_tags", "match_keywords"):
            value = row.get(field, [])
            if not isinstance(value, (str, list)) or (isinstance(value, list) and
                    not all(isinstance(item, str) and item.strip() for item in value)):
                raise ValueError(f"{name} 的 {field} 应为短语列表或以逗号分隔的文本")
            normalized[field] = _suggested_tags(value)
        out.append(normalized)
    return out


def _read_domain_rules(path: Path) -> list[dict]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    rows = data.get("domain_rules", []) if isinstance(data, dict) else None
    if not isinstance(rows, list):
        raise ValueError("domain_rules 应为规则列表")
    for index, row in enumerate(rows, 1):
        label = f"domain_rules 第 {index} 项"
        domains = row.get("domains") if isinstance(row, dict) else None
        if not isinstance(domains, list) or not domains or not all(
            isinstance(d, str) and re.fullmatch(r"[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+", d) for d in domains
        ):
            raise ValueError(f"{label} 的 domains 需要为域名列表")
        if any(not isinstance(row.get(f, ""), str) for f in ("category", "entity_type")):
            raise ValueError(f"{label} 的 category / entity_type 应为文本")
        tags = row.get("tags", [])
        if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
            raise ValueError(f"{label} 的 tags 应为文本列表")
    return rows


def load_domain_rules(path: Path = RULES_PATH) -> list[dict]:
    """Only replace a working configuration after a valid reload."""
    mtime = _yaml_mtime(path)
    previous = _domain_cache.get(path)
    if previous and previous[0] == mtime:
        return previous[1]
    try:
        rules = _read_domain_rules(path)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        log.warning("域名规则未加载：%s，运行 python category_config.py --check 查看详情", type(exc).__name__)
        rules = previous[1] if previous else []
    _domain_cache[path] = (mtime, rules)
    return rules


def _plain(prop: dict | None) -> str:
    if not prop:
        return ""
    items = prop.get(prop.get("type") or "", [])
    if isinstance(items, list):
        return "".join(i.get("plain_text", "") for i in items).strip()
    return ""


def parse_suggested_tags_property(prop: dict | None) -> list[str]:
    if prop and prop.get("type") == "multi_select":
        return _suggested_tags([item["name"] for item in prop.get("multi_select", []) if item.get("name")])
    return _suggested_tags(_plain(prop)) if prop and prop.get("type") == "rich_text" else []


def parse_config_rows(pages: list[dict]) -> list[dict]:
    """把配置表的页面整理成分类列表：只取已启用、名称非空的行；按排序升序；重名只留第一个"""
    rows = []
    for p in pages:
        props = p.get("properties", {})
        if not (props.get(F_ENABLED) or {}).get("checkbox", False):
            continue
        name = _plain(props.get(F_NAME)).replace(",", "、").strip()[:100]  # Notion 下拉选项不能含英文逗号
        if not name:
            continue
        order = (props.get(F_ORDER) or {}).get("number")
        rows.append({"name": name, "description": _plain(props.get(F_DESC)),
                     "extraction_focus": _plain(props.get(F_FOCUS)), "tagging_rule": _plain(props.get(F_TAGS)),
                     "suggested_tags": parse_suggested_tags_property(props.get(F_SUGGESTED_TAGS)),
                     "match_keywords": parse_suggested_tags_property(props.get(F_KEYWORDS)),
                     "_order": order if isinstance(order, (int, float)) else 9999})
    rows.sort(key=lambda r: r["_order"])
    seen, out = set(), []
    for r in rows:
        if r["name"] in seen:
            continue
        seen.add(r["name"])
        r.pop("_order")
        out.append(r)
    return out


async def _fetch_from_notion(config_db: str = "", notion_token: str = "") -> list[dict]:
    from notion_writer import resolve_data_source_id, _request, _get_client
    client = _get_client()
    db = config_db or env("NOTION_DB_CONFIG")
    ds = await resolve_data_source_id(client, db, token=notion_token)
    pages, cursor = [], None
    while True:
        body = {"page_size": 100}
        if cursor:
            body["start_cursor"] = cursor
        data = await _request(client, "POST", f"/data_sources/{ds}/query", token=notion_token, json=body)
        pages += data.get("results", [])
        if not data.get("has_more"):
            break
        cursor = data.get("next_cursor")
    return parse_config_rows(pages)


async def get_categories(force: bool = False, *, config_db: str | None = None,
                         notion_token: str = "") -> tuple[list[dict], str]:
    """返回 (启用的分类列表, 来源说明)。支持多用户按 config_db 隔离缓存与 rules.yaml 热加载。"""
    target_db = env("NOTION_DB_CONFIG") if config_db is None else config_db
    key = configuration_scope(target_db, notion_token)
    registry = _state if config_db is None and not notion_token else _states
    state = registry.setdefault(key, {"cats": None, "loaded_at": 0.0, "source": "", "mtime": 0.0})
    # Independent tenants can refresh concurrently. Readers of the same configuration
    # reuse the result of the first in-flight read after taking this lock.
    async with state.setdefault("lock", asyncio.Lock()):
        yaml_mtime = _yaml_mtime()
        if not target_db:
            if not force and state["cats"] and state.get("mtime") == yaml_mtime:
                return state["cats"], state["source"]
            try:
                cats = load_yaml_rules()
            except (OSError, ValueError, yaml.YAMLError):
                if not state["cats"]:
                    raise
                state.update(source="rules.yaml（配置有误，使用上次有效版本）", mtime=yaml_mtime)
                return state["cats"], state["source"]
            state.update(cats=cats, loaded_at=time.time(), source="rules.yaml", mtime=yaml_mtime)
            return cats, "rules.yaml"
        if not force and state["cats"] and time.time() - state["loaded_at"] < CACHE_TTL:
            return state["cats"], state["source"]
        try:
            cats = await _fetch_from_notion() if config_db is None and not notion_token else await _fetch_from_notion(target_db, notion_token)
            if cats:
                state.update(cats=cats, loaded_at=time.time(), source="Notion 分类配置表")
                return cats, state["source"]
            log.warning("分类配置表里没有启用的分类，沿用旧配置")
        except Exception as exc:
            log.warning("读取分类配置表失败：%s", type(exc).__name__)
        if state["cats"] and state["source"].startswith("Notion"):
            state.update(loaded_at=time.time(), source="Notion 分类配置表（缓存，最近一次读取失败）")
            return state["cats"], state["source"]
        try:
            cats = load_yaml_rules()
        except (OSError, ValueError, yaml.YAMLError):
            if not state["cats"]:
                raise
            state.update(loaded_at=time.time(), source="rules.yaml（配置有误，使用上次有效版本）")
            return state["cats"], state["source"]
        state.update(cats=cats, loaded_at=time.time(), source="rules.yaml（配置表暂不可用）", mtime=yaml_mtime)
        return cats, state["source"]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="离线校验分类与域名规则")
    parser.add_argument("--check", required=True, nargs="?", const=RULES_PATH, type=Path, metavar="PATH")
    path = parser.parse_args().check
    if env("CLASSIFICATION_MODE").casefold() not in {"", "auto", "local"}:
        parser.exit(2, "CLASSIFICATION_MODE 应为 auto 或 local\n")
    try:
        cats = load_yaml_rules(path)
        domains = _read_domain_rules(path)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        parser.exit(2, f"{path}: {exc}\n")
    print(f"{path}: {len(cats)} 个分类，{len(domains)} 条域名规则，校验通过")
