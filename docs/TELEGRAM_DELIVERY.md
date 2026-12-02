# Telegram 收件、归档与恢复

| 运行方式 | Telegram 何时收到成功响应 | 实际执行与恢复 |
| --- | --- | --- |
| Cloud Run 单容器（默认） | 剪藏成功或失败任务可靠留存后 | 暂时失败回 HTTP 503，由 Telegram 再投递。配置私有状态桶即可跨缩容恢复。 |
| Cloud Run 加 Cloud Tasks | 状态桶和队列都接收成功后，发 👀 与一条含任务编号的进度消息，然后确认 webhook | Worker 根据任务编号读取持久状态并执行归档，完成后编辑原回执。相册成员在共享状态中聚合，队列按静默窗口触发处理。 |
| 本地 `python local_poll.py` | 整批更新写入 SQLite 后才推进 Telegram offset | 磁盘队列自动消费。重启后由本地队列重新领取任务，实质归档尝试最多四次。 |

使用托管队列时，👀 表示已入队，👌 与 Notion 链接表示归档完成。文字、链接、图片、相册、PDF、音频和视频均可入队。交互命令、回调按钮和回复原消息的显式批注即时处理。单容器和本地模式继续使用进程内相册聚合。

## 部署持久状态

Cloud Run 设置 `TELEGRAM_STATE_BUCKET`，使用同区私有标准 Cloud Storage 桶。为 Cloud Run 运行身份授予该桶的对象读写权限，开启统一桶访问和禁止公开访问。状态含私人剪藏素材和中间结果，应与构建制品和公共资源分开保存。低用量可使用 Cloud Storage 免费额度，费用取决于项目的总用量。[Cloud Storage 价格](https://cloud.google.com/storage/pricing)

应用先保存任务，再发送一次状态消息并记录编号。瞬时失败最多四次总尝试，指数退避加随机抖动，并尊重 Notion 的 Retry-After 秒数。普通校验、配置及权限错误直接留存。若已经调用 AI 但没有拿到可验证结果，保留任务供排查。Notion 请求结果不明时通过原有去重键和区块确认恢复。同一任务只编辑原状态消息。Telegram 若接收了初次发送但响应丢失，服务无法找回该消息编号，保留原消息反应与任务记录。

修正原因后，可在原会话使用失败回执里的 `/retryclip <任务编号>`。任务编号与所属用户及会话绑定。首次迁移用 `TELEGRAM_STATE_CUTOVER` 指定旧投递时间边界（Unix 秒）：更早的更新会保存为 held，由运维检查，避免对旧任务重复调用 AI。Cloud Storage 使用 `telegram-state/v1/`，本地使用 SQLite 的 `telegram_archive_state`。回滚流量时保留状态桶与本地表，恢复新版本后继续使用相同配置。

`/queue <任务编号>` 查询状态、尝试次数和已完成归档的链接。遇到队列投递耗尽，超过 15 分钟且租约和退避均已到期的任务可由原用户使用 `/retryclip` 重新入队。已有不确定的 AI 调用时应先排查。

## 统计与配置刷新

- Cloud Run 的 `/stats` 用 Notion 里的归档总表及收件箱统计最近七天仍在库里的页面。统计按页面创建时间计算，跨库重复页面 ID 只计一次。
- Gemini 在每次调用后写一条用量记录到现有私有状态桶的 `clipper-usage/v1/`。同一运行身份需要该桶的对象创建和列表权限。周用量和月度预算使用同一份数据，从启用持久写入时开始。历史容器临时数据库的用量和账单差额不做推算。未配置、读取失败和暂无持久记录分别显示。费用为 Gemini 估算，Cloud Run、抓取和网络成本从云端账单核对。
- 分类与模板在首次使用时加载。修改 Notion 后发送 `/reload` 刷新，读取失败保留上次有效结果。实例冷启动重新读取配置，运行中的实例各自维护缓存。

## 启用托管队列

先将包含 `/internal/tasks/telegram` 的版本部署到已有 Cloud Run 服务。然后在 Google Cloud Shell 的仓库目录执行下面的脚本，将参数换成该服务实际使用的项目和地域。脚本会创建或更新专用队列、授予运行身份该队列的入队权限，并只更新现有 Cloud Run 服务的队列配置。

```sh
bash infra/enable-telegram-queue.sh YOUR_PROJECT_ID us-central1 tg-notion-clipper
```

如需先部署不承接生产流量的候选修订，可在服务名后补上队列名和标记，例如 `clipper-telegram issue22-queue`。

脚本默认每秒派发不超过 2 个任务，同时最多执行 2 个。队列最多派发四次，退避 30 到 120 秒。工作请求最多运行 270 秒，Cloud Tasks 派发期限为 300 秒。Cloud Run 超时应至少为 300 秒，使用原有的按请求计费和缩到 0 即可。单条 Telegram 更新的编号与 bot 身份共同决定任务名，最终归档仍使用应用任务状态与 Notion 的 TelegramKey 核对重复投递。

将脚本设置的 `TELEGRAM_DELIVERY_MODE`、`TASKS_PROJECT`、`TASKS_LOCATION`、`TASKS_QUEUE` 与 `TASKS_WORKER_URL` 也保存到部署用的环境文件，下次重发服务时会继续生效。Worker URL 可填 Cloud Run 的 HTTPS 服务根地址。应用用服务账号的默认凭据入队，以现有 `WEBHOOK_SECRET` 给任务正文签名。轮换这个密钥前先排空待处理任务，防止旧签名失效。

## 排查与回退

- 异步入队失败时 webhook 返回 503。先检查目标队列、地域、服务账号权限和日志。队列通过 HTTP 重试推动运行，容器无需在请求结束后保持 CPU。
- 仅回退收件模式可将 `TELEGRAM_DELIVERY_MODE` 改回 `inline`，已排队的任务仍可由同版本的 worker 排空。需降版时先排空队列，再部署不包含 worker 的旧版本。
- Cloud Tasks 采用至少一次投递，平台删除任务后仍保留归档状态。链接和媒体文件从来源方及时获取，长期留存应在归档后核对 Notion 的实际附件。Telegram 首次回执结果不明时，可用任务编号核对结果。
- 本地应把 `CLIPPER_DB_PATH` 指向可持久保存的磁盘，保留文件访问权限并定期备份。成功的本地 Telegram 任务会清除队列里的原始正文，保留编号用于去重。可用下面的查询查看失败队列，修复根因后仅重试选定的任务。
- `POST /ingest` 的本地异步模式继续使用 SQLite 和 `POST /jobs/run`。Cloud Run 的该接口使用 `async_queue=false` 同步调用，传 true 将返回 409 提示。Telegram 专用的托管队列不接收其他来源的请求。

```sql
SELECT job_id, attempts, error FROM clip_jobs
WHERE queue_name LIKE 'telegram:%' AND status='dead';
UPDATE clip_jobs SET status='retry', attempts=0, next_run_at=0
WHERE job_id='具体的失败任务编号' AND status='dead' AND queue_name LIKE 'telegram:%';
```

参考：[Cloud Tasks HTTP 投递](https://cloud.google.com/tasks/docs/dual-overview) · [队列重试和限流](https://cloud.google.com/tasks/docs/configuring-queues) · [任务保留期](https://cloud.google.com/tasks/docs/quotas) · [Telegram getUpdates 与 webhook](https://core.telegram.org/bots/api#getting-updates)

## 重型媒体的 Cloud Run Jobs 试验

生产候选默认将视频、音频及重型 OCR 也交给 Cloud Tasks 尽早处理，降低源素材失效概率。Cloud Run Delayed Jobs 仍为 Preview，启动可延迟最多 12 小时。普通 Jobs 按实例计费且每个实例至少计费一分钟；Cloud Run 免费额度按结算账号汇总。目标项目须用同地域的隔离作业验证 Delayed Jobs 可用性和账单 SKU 后，再决定是否接入。

普通和延迟作业对照试验应使用同一镜像、规格及公开或合成的已持久媒体，在 `us-central1` 分别执行，记录排队延迟、计费实例时间、CPU/内存、网络出站和模型用量。延迟侧使用 `gcloud beta run jobs execute JOB --region=us-central1 --async --delay-execution`，普通侧使用普通作业执行。使用带参数的运行需要 `run.jobs.runWithOverrides`。作业超时、重投递和源媒体有效期验证通过后再切换重型任务。

参考：[Cloud Run 延迟作业](https://docs.cloud.google.com/run/docs/delayed-jobs) · [Cloud Run 价格](https://cloud.google.com/run/pricing) · [Cloud Run IAM 权限](https://docs.cloud.google.com/run/docs/reference/iam/permissions)
