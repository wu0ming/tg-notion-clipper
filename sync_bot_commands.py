"""
Description: 把 bot_commands.py 登记的命令同步到 Telegram 原生「菜单」，部署后由 deploy.ps1 调用一次。
             先读后比，只有差异时才调用 setMyCommands，再用 getMyCommands 回读核对名称、顺序和说明。
用法：python sync_bot_commands.py            同步（有差异才写入）
      python sync_bot_commands.py --check    只读对比，有差异时退出码为 1
      python sync_bot_commands.py --prune    同时删除本项目作用域中的旧语言覆盖与 all_chat_administrators 列表
      可选：--env-file 路径（默认本目录 .env，与 deploy.ps1 相同）  --tasks auto|on|off
退出码：0 一致或已同步；1 --check 发现差异；2 API 或配置错误（可直接重新运行重试）。
说明：
- 启用条件取自目标部署配置（deploy.ps1 读取的 .env），不读本机环境变量。Cloud Run 上
  /queue、/retryclip 只在配置了 TELEGRAM_STATE_BUCKET 时可用；本地轮询模式可用 --tasks on。
- 只管理 default、all_private_chats、all_group_chats 三个作用域、language_code 为空的列表。
  其它语言覆盖和管理员列表只报告，带 --prune 才删除。指定会话（chat）作用域无法枚举，不处理。
- 只读取私聊菜单按钮类型，不调用 setChatMenuButton，因此自定义 Web App 按钮不会被覆盖。
- 不改 Webhook、不清空待处理消息，任何输出都不包含 Bot Token。
Changelog:
- v3.2 (2026-12): 新增（#32）
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from pathlib import Path
import re
import sys
import time

import httpx

import bot_commands

BASE_DIR = Path(__file__).resolve().parent
RERUN_HINT = "可直接重新运行：python sync_bot_commands.py（只读检查加 --check）"
# Telegram 无法列出已设置的语言覆盖，只能逐个探测；覆盖常见客户端语言。
PROBE_LANGUAGES = ("zh", "en", "ru", "es", "de", "fr", "pt", "it", "ja", "ko", "uk", "tr", "ar", "fa", "id", "hi")
UNMANAGED_SCOPES = ("all_chat_administrators",)


class SyncError(RuntimeError):
    pass


def read_env_file(path: Path) -> dict[str, str]:
    """与 deploy.ps1 相同的解析规则：KEY=VALUE，去掉首尾空白和引号。"""
    cfg: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        if m := re.match(r"^\s*([A-Za-z0-9_]+)\s*=\s*(.*)$", line):
            cfg[m.group(1)] = m.group(2).strip().strip('"').strip("'")
    return cfg


def tasks_enabled_from(cfg: dict[str, str]) -> bool:
    # Cloud Run 上 K_SERVICE 已设置，app._durable_archive_enabled() 只看 TELEGRAM_STATE_BUCKET。
    return bool(cfg.get("TELEGRAM_STATE_BUCKET", "").strip())


def desired_menus(tasks_enabled: bool) -> dict[str, list[dict]]:
    return {scope: bot_commands.menu_commands(tasks_enabled=tasks_enabled, private=private)
            for scope, private in bot_commands.MANAGED_SCOPES}


class TelegramApi:
    def __init__(self, token: str, *, transport: httpx.BaseTransport | None = None,
                 retries: int = 3, sleep=None):
        if not token:
            raise SyncError("目标配置缺少 TELEGRAM_BOT_TOKEN")
        self._token = token
        self._client = httpx.Client(base_url="https://api.telegram.org", timeout=20, transport=transport)
        self._retries = retries
        self._sleep = sleep or time.sleep
        self.writes: list[str] = []

    def _redact(self, text: str) -> str:
        return text.replace(self._token, "<token>")

    def call(self, method: str, payload: dict) -> object:
        last = ""
        for attempt in range(self._retries):
            try:
                resp = self._client.post(f"/bot{self._token}/{method}", json=payload)
                data = resp.json()
            except (httpx.HTTPError, ValueError) as exc:
                last = f"{type(exc).__name__}: {self._redact(str(exc))}"
            else:
                if data.get("ok"):
                    return data.get("result")
                last = f"HTTP {resp.status_code}: {self._redact(str(data.get('description', '')))}"
                retry_after = (data.get("parameters") or {}).get("retry_after")
                if resp.status_code < 500 and resp.status_code != 429:
                    break
                if retry_after:
                    self._sleep(min(int(retry_after), 30))
                    continue
            if attempt + 1 < self._retries:
                self._sleep(2 ** attempt)
        raise SyncError(f"{method} 失败（{last}）")

    def write(self, method: str, payload: dict) -> object:
        self.writes.append(method)
        return self.call(method, payload)

    def close(self) -> None:
        self._client.close()


@dataclass
class Report:
    lines: list[str] = field(default_factory=list)
    differences: int = 0
    writes: int = 0

    def add(self, text: str) -> None:
        self.lines.append(text)


def _fmt(commands: list[dict]) -> str:
    return ", ".join(f"/{c['command']}" for c in commands) or "（空）"


def _normalize(commands) -> list[dict]:
    return [{"command": c.get("command", ""), "description": c.get("description", "")} for c in commands or []]


def _diff(current: list[dict], desired: list[dict]) -> list[str]:
    cur = {c["command"]: c["description"] for c in current}
    want = {c["command"]: c["description"] for c in desired}
    out = []
    if missing := [n for n in want if n not in cur]:
        out.append("缺少 " + " ".join("/" + n for n in missing))
    if extra := [n for n in cur if n not in want]:
        out.append("多余 " + " ".join("/" + n for n in extra))
    if stale := [n for n in want if n in cur and cur[n] != want[n]]:
        out.append("说明过时 " + " ".join(f"/{n}（「{cur[n]}」→「{want[n]}」）" for n in stale))
    if not out and [c["command"] for c in current] != [c["command"] for c in desired]:
        out.append("顺序不同")
    return out


def sync(api: TelegramApi, desired: dict[str, list[dict]], *, check: bool = False, prune: bool = False,
         languages: tuple[str, ...] = PROBE_LANGUAGES) -> Report:
    report = Report()
    for scope, want in desired.items():
        payload = {"scope": {"type": scope}, "language_code": ""}
        current = _normalize(api.call("getMyCommands", payload))
        if current == want:
            report.add(f"[一致] {scope}：{_fmt(want)}")
            continue
        report.differences += 1
        report.add(f"[差异] {scope}：" + "；".join(_diff(current, want)))
        if check:
            continue
        api.write("setMyCommands", {**payload, "commands": want})
        report.writes += 1
        back = _normalize(api.call("getMyCommands", payload))
        if back != want:
            raise SyncError(f"{scope} 写入后回读不一致：{_fmt(back)}")
        report.add(f"[已更新] {scope}：回读核对通过（{len(want)} 条，名称、顺序和说明一致）")

    for scope in [s for s in desired] + list(UNMANAGED_SCOPES):
        for lang in ([""] if scope in UNMANAGED_SCOPES else []) + list(languages):
            payload = {"scope": {"type": scope}, "language_code": lang}
            found = _normalize(api.call("getMyCommands", payload))
            if not found:
                continue
            label = f"{scope}" + (f" language_code={lang}" if lang else "")
            if prune and not check:
                api.write("deleteMyCommands", payload)
                report.writes += 1
                report.add(f"[已删除] {label} 覆盖列表：{_fmt(found)}")
            else:
                report.add(f"[提示] {label} 存在覆盖列表，会优先于本项目菜单：{_fmt(found)}。加 --prune 可删除。")

    button = api.call("getChatMenuButton", {}) or {}
    kind = button.get("type", "default")
    if kind == "web_app":
        report.add(f"[保留] 私聊菜单按钮是自定义 Web App（{button.get('text', '')}），未修改。命令列表仍可通过输入 / 查看。")
    else:
        report.add(f"[一致] 私聊菜单按钮：{kind}（显示命令菜单）")
    return report


def main(argv: list[str] | None = None, *, transport: httpx.BaseTransport | None = None) -> int:
    parser = argparse.ArgumentParser(description="同步 Telegram Bot 命令菜单")
    parser.add_argument("--check", action="store_true", help="只读对比，有差异时退出码为 1")
    parser.add_argument("--prune", action="store_true", help="删除旧语言覆盖和 all_chat_administrators 列表")
    parser.add_argument("--env-file", default=str(BASE_DIR / ".env"), help="目标部署配置（默认与 deploy.ps1 相同的 .env）")
    parser.add_argument("--tasks", choices=("auto", "on", "off"), default="auto",
                        help="是否展示 /queue、/retryclip；auto 按目标配置的 TELEGRAM_STATE_BUCKET 判断")
    args = parser.parse_args(argv)

    env_path = Path(args.env_file)
    if not env_path.exists():
        print(f"[失败] 找不到目标配置 {env_path}", file=sys.stderr)
        return 2
    cfg = read_env_file(env_path)
    tasks = tasks_enabled_from(cfg) if args.tasks == "auto" else args.tasks == "on"
    print(f"命令菜单同步：任务恢复命令{'启用' if tasks else '关闭'}（依据：{'TELEGRAM_STATE_BUCKET' if args.tasks == 'auto' else '--tasks'}）"
          + ("，只读检查" if args.check else ""))
    try:
        api = TelegramApi(cfg.get("TELEGRAM_BOT_TOKEN", ""), transport=transport)
    except SyncError as exc:
        print(f"[失败] {exc}", file=sys.stderr)
        return 2
    try:
        report = sync(api, desired_menus(tasks), check=args.check, prune=args.prune)
    except SyncError as exc:
        print(f"[失败] {exc}。Webhook 与待处理消息未受影响。{RERUN_HINT}", file=sys.stderr)
        return 2
    finally:
        api.close()
    for line in report.lines:
        print("  " + line)
    if args.check and report.differences:
        print(f"发现 {report.differences} 个作用域与预期不同。运行 python sync_bot_commands.py 同步。")
        return 1
    print(f"完成：写入 {report.writes} 次。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
