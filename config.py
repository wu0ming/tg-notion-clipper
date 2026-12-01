"""
Description: 配置加载。本地运行时读取同目录 .env；部署到 Cloud Run 后读取环境变量 / Secret Manager 注入值。
Changelog:
- v1.1 (2026-11): 新增，无第三方依赖的 .env 读取，已存在的环境变量优先
- v2.4 (2026-11): 支持多用户独立 Notion 知识库映射（USER_CONFIGS）及可选 Fernet 凭证解密
"""
from dataclasses import dataclass
from functools import lru_cache
import json
import logging
import math
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
log = logging.getLogger("clipper")


def load_dotenv(path: Path = BASE_DIR / ".env") -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def load_secret_bundle() -> None:
    """Load optional JSON-packed secrets injected from a single Cloud Run Secret Manager slot."""
    raw = os.environ.get("CLIPPER_SECRETS_JSON", "").strip()
    if not raw:
        return
    try:
        data = json.loads(raw)
    except ValueError:
        raise RuntimeError("CLIPPER_SECRETS_JSON 不是有效 JSON，无法确定租户配置") from None
    if not isinstance(data, dict):
        raise RuntimeError("CLIPPER_SECRETS_JSON 需要为 JSON 对象")
    for key, value in data.items():
        if key == "USER_CONFIGS" and isinstance(value, (dict, list)):
            value = json.dumps(value, ensure_ascii=False)
        if isinstance(key, str) and value is not None and str(value).strip():
            os.environ.setdefault(key.strip(), str(value).strip())


load_dotenv()
load_secret_bundle()


def env(key: str, default: str = "") -> str:
    return os.environ.get(key, default).strip()


def decrypt_secret(value: str, *, master_key: str | None = None) -> str:
    """支持可选 Fernet 加密字段（前缀 enc:，依赖 CLIPPER_MASTER_KEY）。"""
    if not value or not value.startswith("enc:"):
        return value
    master = env("CLIPPER_MASTER_KEY") if master_key is None else master_key
    if not master:
        raise RuntimeError("检测到加密凭证，但未配置 CLIPPER_MASTER_KEY")
    from cryptography.fernet import Fernet
    return Fernet(master.encode("utf-8")).decrypt(value[4:].encode("utf-8")).decode("utf-8")


def encrypt_secret(value: str) -> str:
    master = env("CLIPPER_MASTER_KEY")
    if not master or not value:
        return value
    from cryptography.fernet import Fernet
    return "enc:" + Fernet(master.encode("utf-8")).encrypt(value.encode("utf-8")).decode("utf-8")


@dataclass(frozen=True)
class UserContext:
    user_id: int
    archive_db: str
    config_db: str = ""
    inbox_db: str = ""
    template_page: str = ""
    notion_token: str = ""
    role: str = "member"
    monthly_budget_usd: float = 0.0
    quota_policy: str = "downgrade"

    def notion_scope(self) -> dict:
        return {
            "tenant_id": self.user_id,
            "archive_db": self.archive_db,
            "config_db": self.config_db,
            "inbox_db": self.inbox_db,
            "template_page": self.template_page,
            "notion_token": self.notion_token,
        }


def _budget(value) -> float:
    if value is None or value == "":
        return 0.0
    if isinstance(value, bool):
        raise ValueError("预算需要为非负有限数字")
    amount = float(value)
    if not math.isfinite(amount) or amount < 0:
        raise ValueError("预算需要为非负有限数字")
    return amount


def _quota_policy(value) -> str:
    if value is None or value == "":
        return "downgrade"
    if not isinstance(value, str):
        raise ValueError("quota_policy 需要为文本")
    policy = value.strip().lower()
    if policy not in {"stop", "downgrade"}:
        raise ValueError("quota_policy 需要为 stop 或 downgrade")
    return policy


def multi_user_enabled() -> bool:
    """Blank example env values keep single-user mode; '{}' intentionally denies everyone."""
    return bool(env("USER_CONFIGS") or env("USER_CONFIGS_FILE"))


@lru_cache(maxsize=1)
def _parse_user_configs(raw: str, default_token: str, master_key: str) -> dict[int, UserContext]:
    # The cache also expires on a master-key or default-token rotation.
    try:
        data = json.loads(raw)
    except ValueError:
        log.warning("多用户映射 JSON 无效，暂时禁用全部用户")
        return {}
    if not isinstance(data, dict):
        log.warning("多用户映射需要为 JSON 对象，暂时禁用全部用户")
        return {}
    out: dict[int, UserContext] = {}
    seen: set[int] = set()
    for key, val in data.items():
        try:
            uid = int(key)
            if not key.lstrip("-").isdigit() or not isinstance(val, dict):
                raise ValueError()
            if uid in seen:
                out.pop(uid, None)
                raise ValueError("多条配置指向相同用户")
            seen.add(uid)

            def setting(field: str, default: str = "") -> str:
                value = val.get(field)
                if value is None or value == "":
                    return default
                if not isinstance(value, str):
                    raise ValueError(f"{field} 需要为文本")
                return value.strip()

            archive_db = setting("archive_db")
            if not archive_db:
                raise ValueError("缺少 archive_db")
            token = setting("notion_token")
            out[uid] = UserContext(
                user_id=uid,
                archive_db=archive_db,
                config_db=setting("config_db"),
                inbox_db=setting("inbox_db"),
                template_page=setting("template_page"),
                notion_token=decrypt_secret(token, master_key=master_key) if token else default_token,
                role=setting("role", "member"),
                monthly_budget_usd=_budget(val.get("monthly_budget_usd")),
                quota_policy=_quota_policy(val.get("quota_policy")),
            )
        except Exception as exc:
            # A corrupt encrypted token, absent archive or malformed budget disables
            # this entry. Do not log JSON, IDs supplied as arbitrary text or credentials.
            safe_id = key if key.isascii() and key.isdecimal() else "无效 ID"
            log.warning("用户 %s 的映射无效，已禁用该项（%s）", safe_id, type(exc).__name__)
    return out


def _user_mapping() -> dict[int, UserContext] | None:
    raw = env("USER_CONFIGS")
    if not raw:
        filename = env("USER_CONFIGS_FILE")
        if not filename:
            return None
        try:
            raw = Path(filename).read_text(encoding="utf-8-sig")
        except (OSError, ValueError):
            log.warning("多用户映射文件无法读取，暂时禁用全部用户")
            return {}
    return _parse_user_configs(raw, env("NOTION_TOKEN"), env("CLIPPER_MASTER_KEY"))


def get_user_configs() -> dict[int, UserContext]:
    return dict(_user_mapping() or {})


def _allowed_ids(mapping: dict[int, UserContext] | None) -> set[int]:
    raw = env("ALLOWED_USER_ID")
    ids = set()
    for part in raw.replace(";", ",").split(","):
        try:
            ids.add(int(part.strip()))
        except ValueError:
            continue
    if mapping is None:
        return ids
    return ids.intersection(mapping) if raw else set(mapping)


def allowed_user_ids() -> set[int]:
    return _allowed_ids(_user_mapping())


def resolve_user_context(user_id: int | None) -> UserContext | None:
    """A configured tenant map is authoritative even when every entry is unavailable."""
    if user_id is not None and type(user_id) is not int:
        return None
    mapping = _user_mapping()
    if user_id is not None and user_id not in _allowed_ids(mapping):
        return None
    if mapping is not None:
        return mapping.get(user_id) if user_id is not None else None
    try:
        budget = _budget(env("MONTHLY_BUDGET_USD"))
        policy = _quota_policy(env("QUOTA_POLICY"))
    except ValueError:
        log.warning("全局预算或额度策略无效，暂时禁用归档")
        return None
    return UserContext(
        user_id=user_id or 0,
        archive_db=env("NOTION_DB_ARCHIVE"),
        config_db=env("NOTION_DB_CONFIG"),
        inbox_db=env("NOTION_DB_INBOX"),
        template_page=env("NOTION_PAGE_TEMPLATE"),
        notion_token=env("NOTION_TOKEN"),
        role="admin",
        monthly_budget_usd=budget,
        quota_policy=policy,
    )


REQUIRED_KEYS = ["TELEGRAM_BOT_TOKEN", "ALLOWED_USER_ID", "NOTION_TOKEN"]


def missing_keys(extra: list[str] | None = None) -> list[str]:
    return [k for k in REQUIRED_KEYS + (extra or []) if not env(k)]
