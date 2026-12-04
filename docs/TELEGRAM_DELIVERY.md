# Telegram 收件、归档与恢复

| 运行方式 | Telegram 何时收到成功响应 | 实际执行与恢复 |
| --- | --- | --- |
| Cloud Run 单容器（默认） | 剪藏成功或失败任务可靠留存后 | 暂时失败回 HTTP 503，由 Telegram 再投递。配置私有状态桶即可跨缩容恢复。 |
| Cloud Run 加 Cloud Tasks | 普通剪藏成功登记到队列后立即响应，worker 开始时发 👀 | 队列将消息回调给同一个容器。平台保留文件 ID、指令和来源元数据，媒体内容留在来源方。停机、超时、Notion 写入失败后可重试。 |
| 本地 `python local_poll.py` | 整批更新写入 SQLite 后才推进 Telegram offset | 磁盘队列自动消费。重启后由本地队列重新领取任务，实质归档尝试最多四次。 |

这里的“确认”是 Telegram 和服务器之间的确认。用户界面里的 👀 代表 worker 已开始，👌 与 Notion 链接代表归档完成。相册成员、交互命令、回调按钮和超过队列负载上限的更新沿用同步通路。相册继续使用现有部署约束（单实例、单个 Uvicorn worker、并发 10）以便聚合同组消息。

## 部署持久状态

Cloud Run 设置 `TELEGRAM_STATE_BUCKET`，使用同区私有标准 Cloud Storage 桶。为 Cloud Run 运行身份授予该桶的对象读写权限，开启统一桶访问和禁止公开访问。状态含私人剪藏素材和中间结果，应与构建制品和公共资源分开保存。低用量可使用 Cloud Storage 免费额度，费用取决于项目的总用量。[Cloud Storage 价格](https://cloud.google.com/storage/pricing)

应用先保存任务，再发送一次状态消息并记录编号。瞬时失败最多四次总尝试，指数退避加随机抖动，并尊重 Notion 的 Retry-After 秒数。普通校验、配置及权限错误直接留存。若已经调用 AI 但没有拿到可验证结果，保留任务供排查。Notion 请求结果不明时通过原有去重键和区块确认恢复。同一任务只编辑原状态消息。Telegram 若接收了初次发送但响应丢失，服务无法找回该消息编号，保留原消息反应与任务记录。

修正原因后，可在原会话使用失败回执里的 `/retryclip <任务编号>`。任务编号与所属用户及会话绑定。首次迁移用 `TELEGRAM_STATE_CUTOVER` 指定旧投递时间边界（Unix 秒）：更早的更新会保存为 held，由运维检查，避免对旧任务重复调用 AI。Cloud Storage 使用 `telegram-state/v1/`，本地使用 SQLite 的 `telegram_archive_state`。回滚流量时保留状态桶与本地表，恢复新版本后继续使用相同配置。

## 启用托管队列

先将包含 `/internal/tasks/telegram` 的版本部署到已有 Cloud Run 服务。然后在 Google Cloud Shell 的仓库目录执行下面的脚本，将参数换成该服务实际使用的项目和地域。脚本会创建或更新专用队列、授予运行身份该队列的入队权限，并只更新现有 Cloud Run 服务的队列配置。

```sh
bash infra/enable-telegram-queue.sh YOUR_PROJECT_ID us-central1 tg-notion-clipper
```

脚本默认每秒派发不超过 2 个任务，同时最多执行 2 个。队列最多派发四次，退避 30 到 120 秒。工作请求最多运行 270 秒，Cloud Tasks 派发期限为 300 秒。Cloud Run 超时应至少为 300 秒，使用原有的按请求计费和缩到 0 即可。单条 Telegram 更新的编号与 bot 身份共同决定任务名，最终归档仍使用应用任务状态与 Notion 的 TelegramKey 核对重复投递。

将脚本设置的 `TELEGRAM_DELIVERY_MODE`、`TASKS_PROJECT`、`TASKS_LOCATION`、`TASKS_QUEUE` 与 `TASKS_WORKER_URL` 也保存到部署用的环境文件，下次重发服务时会继续生效。Worker URL 可填 Cloud Run 的 HTTPS 服务根地址。应用用服务账号的默认凭据入队，以现有 `WEBHOOK_SECRET` 给任务正文签名。轮换这个密钥前先排空待处理任务，防止旧签名失效。

## 排查与回退

- 异步入队失败时 webhook 返回 503。先检查目标队列、地域、服务账号权限和日志。队列通过 HTTP 重试推动运行，容器无需在请求结束后保持 CPU。
- 仅回退收件模式可将 `TELEGRAM_DELIVERY_MODE` 改回 `inline`，已排队的任务仍可由同版本的 worker 排空。需降版时先排空队列，再部署不包含 worker 的旧版本。
- Cloud Tasks 采用至少一次投递，超过平台保留期会删除任务。队列成功入队并不保证视频届时仍能下载。明确需要长期留存的媒体应在归档后查看 Notion 页面里的实际附件。第三方服务成功写入后断线，Telegram 的进度回执可能重复。
- 本地应把 `CLIPPER_DB_PATH` 指向可持久保存的磁盘，保留文件访问权限并定期备份。成功的本地 Telegram 任务会清除队列里的原始正文，保留编号用于去重。可用下面的查询查看失败队列，修复根因后仅重试选定的任务。
- `POST /ingest` 的本地异步模式继续使用 SQLite 和 `POST /jobs/run`。Cloud Run 的该接口使用 `async_queue=false` 同步调用，传 true 将返回 409 提示。Telegram 专用的托管队列不接收其他来源的请求。

```sql
SELECT job_id, attempts, error FROM clip_jobs
WHERE queue_name LIKE 'telegram:%' AND status='dead';
UPDATE clip_jobs SET status='retry', attempts=0, next_run_at=0
WHERE job_id='具体的失败任务编号' AND status='dead' AND queue_name LIKE 'telegram:%';
```

参考：[Cloud Tasks HTTP 投递](https://cloud.google.com/tasks/docs/dual-overview) · [队列重试和限流](https://cloud.google.com/tasks/docs/configuring-queues) · [任务保留期](https://cloud.google.com/tasks/docs/quotas) · [Telegram getUpdates 与 webhook](https://core.telegram.org/bots/api#getting-updates)
