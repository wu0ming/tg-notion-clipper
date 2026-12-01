"""Deterministic classification against the active user's configuration."""
import re
import unicodedata
from functools import lru_cache
from urllib.parse import urlsplit

from category_config import load_domain_rules
from config import env

LOCAL_TAG = "仅归档"


def local_archive_requested(user_hashtags=()) -> bool:
    # A misspelled deployment setting must not unexpectedly turn paid calls on.
    return env("CLASSIFICATION_MODE").casefold() not in {"", "auto"} or LOCAL_TAG in (user_hashtags or ())


def _normalized(text: str) -> str:
    return unicodedata.normalize("NFKC", text or "").strip().casefold()


@lru_cache(maxsize=512)
def _phrase_pattern(phrase: str) -> re.Pattern:
    # ASCII abbreviations require word boundaries, including when adjacent to CJK text.
    boundary = "[a-z0-9_]"
    prefix = f"(?<!{boundary})" if re.match(boundary, phrase[0]) else ""
    suffix = f"(?!{boundary})" if re.match(boundary, phrase[-1]) else ""
    return re.compile(prefix + re.escape(phrase) + suffix)


def domain_rule(url: str) -> dict:
    try:
        host = (urlsplit(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return {}
    if host:
        for rule in load_domain_rules():
            for raw in rule["domains"]:
                domain = raw.lower().removeprefix("www.").rstrip(".")
                if host == domain or host.endswith("." + domain):
                    return rule
    return {}


def choose_category(categories, *, url="", title="", content="", user_note="", user_hashtags=()) -> dict | None:
    """Resolve an exact user instruction, a unique keyword match or an enabled domain fallback."""
    by_name = {_normalized(c["name"]): c for c in categories}
    # Only the caller's note and hashtags can set a category explicitly. A quoted
    # instruction in the source material remains ordinary text.
    directed = re.findall(r"(?:归档到|归入|分类到|存入|保存到)\s*[「『“\"]([^」』”\"\n]{1,100})[」』”\"]", user_note)
    if directed:
        names = {_normalized(name) for name in directed}
        return by_name.get(next(iter(names))) if len(names) == 1 else None
    explicit = {_normalized(tag.lstrip("#")) for tag in (user_hashtags or ())} & by_name.keys()
    if explicit:
        return by_name[next(iter(explicit))] if len(explicit) == 1 else None

    text = _normalized(f"{user_note[:1000]}\n{title[:300]}\n{content[:5500]}")
    matches = []
    for rule in categories:
        for raw in rule.get("match_keywords", ()):
            keyword = _normalized(raw)
            if keyword and _phrase_pattern(keyword).search(text):
                matches.append(rule)
                break
    if matches:
        return matches[0] if len(matches) == 1 else None
    return by_name.get(_normalized(domain_rule(url).get("category", "")))


def pending_category(categories) -> dict:
    """Use a recognisable review bucket even when none of the user's categories match."""
    return next((rule for rule in categories if rule["name"] in {"收件箱", "待整理"}), {"name": "待整理"})
