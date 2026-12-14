"""
Description: 本地轮询模式——不部署云端也能在自己电脑上端到端试跑（Telegram getUpdates 长轮询）
用法：python local_poll.py          （若 Bot 已绑定 Webhook，会提示并退出）
      python local_poll.py --force  （临时删除 Webhook 后轮询；之后需重新执行 set_webhook.py）
Changelog:
- v1.1 (2026-11): 新增
- v2.4 (2026-11): 支持 callback_query 及后台任务追踪，确保跨批次相册不被阻塞
"""
import asyncio
import sys
import json
import sqlite3

import httpx

from config import env, missing_keys
from app import process_update
from clip_store import ClipStore, get_store
from telegram_archive import ArchiveJob, task_key


async def run_local_worker(store: ClipStore, queue: str, wakeup: asyncio.Event, processor=process_update) -> None:
    """Concurrent processing allows updates belonging to one album to meet."""

    async def dispatch(job: dict) -> None:
        retry_at = 0
        try:
            update = json.loads(job["payload_json"])
            completed = await asyncio.wait_for(processor(update), timeout=270)
            if not completed:
                message = update.get("message") or update.get("edited_message") or {}
                chat = (message.get("chat") or {}).get("id")
                if chat is not None:
                    ident = f"album:{message['media_group_id']}" if message.get("media_group_id") else update["update_id"]
                    state = (await ArchiveJob.load(task_key(job["tenant_id"], chat, ident))).data
                    retry_at = max(state.get("next_run", 0), state.get("notify_until", 0))
                raise RuntimeError("Archive incomplete")
            store.complete_job(job["job_id"], attempt=job["attempts"])
        except Exception as exc:
            status = store.fail_job(job["job_id"], type(exc).__name__, attempt=job["attempts"], retry_at=retry_at)
            print(f"Telegram job {job['job_id']} ({status}, attempt {job['attempts']})")
        finally:
            wakeup.set()

    pending = set()
    try:
        while True:
            wakeup.clear()
            for task in tuple(pending):
                if task.done():
                    pending.remove(task)
                    task.result()
            while len(pending) < 10:
                job = store.claim_next_job(queue_name=queue)
                if job is None:
                    break
                pending.add(asyncio.create_task(dispatch(job)))
            try:
                await asyncio.wait_for(wakeup.wait(), timeout=3)
            except asyncio.TimeoutError:
                pass
    finally:
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)


def persist_updates(store: ClipStore, queue: str, updates: list[dict]) -> int | None:
    for update in updates:
        message = update.get("callback_query") or update.get("message") or update.get("edited_message") or {}
        uid = (message.get("from") or {}).get("id") or 0
        store.enqueue_job(tenant_id=uid, idempotency_key=str(update["update_id"]), source_type="telegram",
                          canonical_url="", payload=update, max_attempts=8, queue_name=queue)
    return updates[-1]["update_id"] + 1 if updates else None


async def main(force: bool) -> None:
    missing = missing_keys()
    if missing:
        sys.exit(f"缺少配置：{', '.join(missing)}（请先填写 .env）")
    api = f"https://api.telegram.org/bot{env('TELEGRAM_BOT_TOKEN')}"
    async with httpx.AsyncClient(timeout=70.0) as client:
        me = (await client.get(f"{api}/getMe")).json()
        if not me.get("ok"):
            sys.exit(f"Telegram Token 无效：{me}")
        info = (await client.get(f"{api}/getWebhookInfo")).json().get("result", {})
        if info.get("url"):
            if not force:
                sys.exit(f"Bot 已绑定 Webhook：{info['url']}\n云端正在接收消息，无需本地轮询。如需本地调试请加 --force。")
            await client.post(f"{api}/deleteWebhook")
            print("已临时删除 Webhook，调试结束后请运行 python set_webhook.py <CloudRun地址> 恢复。")
        print(f"本地轮询已启动：@{me['result']['username']}，在 Telegram 给它发消息即可（Ctrl+C 退出）")
        store = get_store()
        queue = f"telegram:{me['result']['id']}"
        wakeup = asyncio.Event()

        async def poll() -> None:
            offset = None
            while True:
                try:
                    params = {"timeout": 50, "allowed_updates": '["message","edited_message","callback_query"]'}
                    if offset is not None:
                        params["offset"] = offset
                    response = await client.get(f"{api}/getUpdates", params=params)
                    response.raise_for_status()
                    data = response.json()
                    if not data.get("ok"):
                        raise ValueError("Telegram did not return updates")
                    updates = data["result"]
                    if updates:
                        offset = persist_updates(store, queue, updates)
                        wakeup.set()
                except (httpx.HTTPError, ValueError, sqlite3.Error) as exc:
                    print(f"轮询暂时失败（{type(exc).__name__}），5 秒后重试")
                    await asyncio.sleep(5)

        async with asyncio.TaskGroup() as group:
            group.create_task(poll())
            group.create_task(run_local_worker(store, queue, wakeup))


if __name__ == "__main__":
    try:
        asyncio.run(main("--force" in sys.argv))
    except KeyboardInterrupt:
        print("已退出")
