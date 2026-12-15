# 给视频一条归档指令

把视频链接和要求发在同一条消息，或回复之前发给机器人的视频消息。转发来源的标题和配文会作为原文保存。附在自己消息里的要求才参与选择。

| 想要的结果 | 发给机器人的话 |
| --- | --- |
| 找出一组动作 | 把视频里的四个动作分别归档，每个留一个短片。 |
| 只关注一个细节 | 只截取提到「脚尖外旋」的动作，保留截图。 |
| 已知具体位置 | 归档 03:32–03:51，每段留一个短片。 |
| 省算力 | 只要时间戳。遇到没有公开字幕的链接，可直接再给起止时间。 |

## 指定剪藏内容

在同一条消息附上 B 站或 YouTube 链接，或直接回复自己之前发给机器人的视频。可以用自然语言，也可以用 `/video` 明确要求定位。转发配文不会自动当成指令，`批注：` 仍用于补充笔记。

| 示例 | 输出 |
| --- | --- |
| `/video 只要第2和第4个动作，附截图和短片` | 查找原文明确标出的编号，按片中顺序保存，缺号会提示 |
| `/video 只要「坐姿」的动图` | 将匹配位置保存为可循环的 GIF |
| `/video 5到7秒，只要短片` | 静音 MP4，不生成截图 |
| `整理视频里的四个动作，附可直接播放的短片` | 每个动作一段 MP4，加一张带时间码的 2×2 动作分解图 |
| `/video 四个动作，动图+视频` | 同一段示范同时生成循环 GIF 和原速 MP4 |
| `/video 只要动作分解图` | 每个动作一张 2×2 JPG，四格按时间顺序并标出原片时间 |
| `/video 01:20–01:26 只要时间戳` | 只保存时间，跳过媒体下载和裁剪 |
| `只要摘要，不要截图` | 使用普通摘要流程，无需加命令 |

输出选项适用于默认的 `VIDEO_ARCHIVE_MEDIA=auto`。自动定位的动作从动作起点开始取 `VIDEO_CLIP_SECONDS` 秒（默认 8 秒，可设 1–12 秒），始终停在下一个动作之前；靠近下一个动作时起点向前移，不缩短。动作的终点取下一个不同动作的起点：画面文字（OCR）在相邻帧重复读到同一标题或出现轻微错字，只算一次。生成后逐段测量短片实际时长，自动定位的短片不足 3 秒、被截断或缺少要求的附件时，回执和 Notion 状态为 `PARTIAL`，并写明第几项不完整。明确给出的起止时间照原样执行（最长 12 秒），1 秒也不会被判为不完整。Notion 每个动作依次显示标题与原片时间链接、截图或动图、分解图、短片和要点，定位依据与原文收在折叠块里。页面区分来源区间和短片时长。上传视频先读第一条可转换的文本字幕轨（仅尝试首轨），没有可用字幕时再按配置尝试画面文字识别。为保留字幕，建议将原视频作为文件发送。只有时间戳且已经给出位置时不下载附件，其余基于本地字幕的查找需要读取文件。编号来自原片，程序不会按抽样帧猜测第几个动作。

### 本地复测

运行 `python -m unittest discover -s tests -p "test_video_instruction.py" -v`。需要项目依赖和 FFmpeg。测试拼接官网的 4 个真实演示短片，使用人工标注的内嵌字幕作为可核对的定位依据。16 秒样片的时间与 B 站原片时间不同。媒体由 FFmpeg 实际生成和解码。Telegram 下载、B 站响应和 Notion 上传使用本地模拟，不消耗线上额度，测试不能确认线上取流或实际写入。

**怎样定位。** 先检查用户时间码，再比对章节与带时间字幕。确实需要媒体时，优先获取低清源。无可引用的字幕时，读取画面下方的中文字幕（Tesseract OCR），以低频扫描寻找动作提示，再在提示附近加密取样。FFmpeg 在命中位置生成 JPEG 和按需生成的静音 MP4。字幕的观察时间、截图和短片各有含义，短片只截取附近的一小段。纯视觉演示、口语同义词、特殊排版或 OCR 错字都可能漏检。证据不足时保留来源、要求和待补状态，可以回复时间码补拍。

**归档证据。** Notion 页保存可回跳的原片时间、命中原因和成功上传的素材。上传中途失败会保留可用证据。没有配置 Gemini 也可以走这条归档路径。链接证据可回到原片，直接发送的 Telegram 文件以源消息和片内秒数为依据。

## 一条真实样例

[B 站原片 · 夹芯曲麒 · 06:44](https://www.bilibili.com/video/BV1zT421i7NG/)。本次游客访问未取得公开字幕和章节，但标准播放器提供可读取的 360p 源，约 7.6 MB。下表边界按原画面人工复核、取整至秒。仅记录视频内容。

| 作者演示的动作 | 实际演示区间 |
| --- | --- |
| 扶墙站立勾脚 | [03:05–03:18](https://www.bilibili.com/video/BV1zT421i7NG/?t=185) |
| 仰卧抬腿 | [03:18–03:32](https://www.bilibili.com/video/BV1zT421i7NG/?t=198) |
| 坐姿脚尖外旋、内旋并屈伸膝 | [03:32–03:51](https://www.bilibili.com/video/BV1zT421i7NG/?t=212) |
| 宽距蹲起 | [03:51–04:08](https://www.bilibili.com/video/BV1zT421i7NG/?t=231) |

本次用原始分享短链、空缓存和“针对膝盖弹响的四个关键动作，附截图和短视频”实跑。默认路径在开发运行机用时 56.42 秒，生成 4 张 JPEG 和 4 段静音 MP4，没有调用生成式模型。四个自动定位起点与上表相符。截图来自 03:13、03:24、03:38 和 04:01。完整演示结束点和动作标准名称由人工复核；默认 OCR 对“蹲起”出现错字。单片结果用于回归，未测生产 Telegram 延迟和 Notion 账户写入耗时。

## 云端已知限制（2026-12-01 真实联测记录）

- **云端不启用语音转写。** `faster-whisper` 仅是 `video_local.py` 本机命令行工具的可选依赖（见 `requirements-local-asr.txt`），默认云端镜像（`Dockerfile`）不安装该依赖、不打包模型权重，`deploy.ps1` 也不设置 `VIDEO_ASR_MODEL`。这是刻意的资源取舍：个人免费额度下，1 vCPU / 1 GiB 的 Cloud Run 实例叠加语音转写容易导致内存不足、CPU 排队和超时风险上升。无字幕、无法引用章节、也没有画面文字时，云端请求会停在 `PARTIAL`/`FALLBACK`，仅保留来源与指令，不会自动转写语音；需要语音转写时改用本机 `video_local.py --model ...`（见下文"在电脑上处理本地视频"）。
- **2026-12-14 已定位并修复视频流问题。** 在 us-central1、asia-east1、asia-northeast1 三地用 Cloud Run 任务实测：元数据、`playurl` 和 `yt-dlp` 都能拿到直链，失败发生在下载。海外镜像（`upos-sz-mirrorcosov.bilivideo.com` 返回 567，`upos-hz-mirrorakam.akamaized.net` 返回 403）拒绝不带 `Range` 的整段 GET，只接受有界的分段请求。`download_source` 现在按 4 MiB 分段下载，镜像拒绝 `Range` 时再退回整段 GET。同时优先选 H.264 轨道：1 vCPU 上抽帧 6:44 的 360p 视频，H.264 用 8 秒，HEVC 用 15 秒，后者超过 OCR 抽帧的 12 秒上限。超出下载预算时退回更小的轨道。B 站接口返回 412 时，会取访客 Cookie（`buvid3`）重试一次。修复后在 us-central1 用真实链接复测：README 指令自动定位 03:05、03:18、03:32、03:51，生成 4 张截图和 4 段短片，用时 29.7 秒；给出时间码的指令用时 9.9 秒。412 重试只有单元测试覆盖，当天没有复现到 412。下面是修复前的记录。
- **B 站视频流在 Cloud Run us-central1 不总是可读。** 2026-12-01 用同一条真实短链（`BV1zT421i7NG`）对已部署的候选版本（修订 `tg-notion-clipper-00016-nxl`）做过两次真实 Telegram webhook 请求：
  - 第一次：B 站公开元数据接口（`api.bilibili.com/x/web-interface/view`）与播放页兜底均失败（`HTTPStatusError`），状态降级为 `FALLBACK`。
  - 第二次（约 1.5 小时后）：元数据获取成功（拿到标题），但官方 `playurl` 接口与 `yt-dlp` 均未返回可用的候选视频流，`download_source` 正常返回"来源暂未提供可读取的低清直链"，状态为 `PARTIAL`。
  - 两次均未命中公开字幕或章节，且输入指令（"四个关键动作"）未给出具体时间码，所以也没有走时间码直达路径。
  - 对照：本文档上方"一条真实样例"的 56.42 秒成功记录是在**本机、国内网络环境**下跑的（`video_local.py` 读本地文件），与 Cloud Run 的云端出口 IP 环境不是同一条路径，不能作为云端表现的参考。
  - 旧版文档曾提到"B站公开视频与 Telegram 本地上传视频不受 YouTube 机房 IP 限制"，候选分支的 README 改写后移除了这句话；但本次真实测试表明 Cloud Run 访问 B 站视频流确实可能失败（元数据接口可能也不稳定），这条限制目前看来并未解决，只是未再写明，这里予以补充记录。
  - 排查时发现 `video_pipeline.py`（B 站元数据获取失败分支）与 `video_archive_writer.py`（`prepare_video` 整体兜底分支）原本在降级为 `FALLBACK`/`PARTIAL` 时不写任何日志，Cloud Run 日志里完全看不到这类失败；已在这两处补充 `log.warning`（只加日志，不改返回值和业务逻辑），修订 `tg-notion-clipper-00016-nxl` 已包含此修复，后续同类失败可以在日志里直接看到异常类型与状态码。
  - **补充证据与"超预算"验收项未能完成**：后续排查确认该失败的具体状态码是 **HTTP 412（Precondition Failed）**——国内站点反爬/风控体系典型的"识别到异常流量、主动拒绝"响应，比"随机网络抖动"更像是针对云端机房 IP 的定向限制。同一天内连续 6 次真实 webhook 请求中，B 站元数据接口仅成功 1 次（约 17%），具有随机性。曾尝试通过临时将 `VIDEO_MAX_DURATION_SEC` 调到 1 秒来验证"超预算"分支的行为，但 `video_pipeline.py` 的 `_fetch_bilibili_asset` 在元数据获取失败时把 `duration_sec` 留在默认值 0，而 `analyze_instruction_video` 对"时长未知"和"时长超出预算"走的是同一条判断（`0 < duration_sec <= limits.duration` 为假）与同一条提示文案，两种原因在 Notion 记录里无法区分；加上元数据接口本身就不稳定，这条验收项**未能用真实 B 站链接完成验证**，已将测试配置改回默认值 `VIDEO_MAX_DURATION_SEC=900` 并重新部署（修订 `tg-notion-clipper-00018-gvg`）。后续如需验证超预算分支，建议改用本机 `video_local.py` 配合一个已知时长超限的本地视频文件，绕开 B 站接口的不稳定性。

## 个人部署与降级

| 配置 | 工作方式与适用边界 |
| --- | --- |
| 一个 Cloud Run 服务 + 已有 Notion | 1 vCPU、1 GiB、最少 0 个实例。默认每项任务至多取 16 MiB 媒体，最长片长 900 秒，最多 4 个位置，短片每段默认 8 秒，媒体渲染总时限 60 秒。OCR 单实例同时只做一条，繁忙或超预算保留部分结果。容器内文件只用于这次处理，最终附件写入 Notion。 |
| 同一个服务 + Cloud Tasks | 适合希望快速确认收件、Notion 或来源偶发限流的情况。先持久入队，再回调原容器消费。无需额外容器、常开实例或自建队列库。[启用与恢复](TELEGRAM_DELIVERY.md) |
| 时间与文字优先 | 设 `VIDEO_ARCHIVE_MEDIA=timestamps`，跳过下载与切片。设 `VIDEO_OCR_ENABLED=false` 可单独关闭画面文字识别。没有语义证据时标为待补，保留可用来源。 |
| 自有电脑补强 | 长视频、云端取不到的合法本地源、没有字幕但有讲解时，使用下面的离线导出。可以把确定的时间码回复给机器人；本地处理与线上任务按需分别触发。 |

Google Cloud Run 按请求计费的月免费量以 us-central1 活跃价格为基准，180,000 vCPU 秒、360,000 GiB 秒、200 万次请求。假设每天处理 10 条，每条占用 120 秒，30 天在 1 vCPU / 1 GiB 下各用 36,000 秒，约占 20% 的 CPU 和 10% 的内存免费量。该估算不含其他工作负载、冷启动、地区价差、网络和镜像存储。每日条数和耗时应换成自己的运行日志。月度预算告警不是硬封顶。按请求计费的实例可能随时缩容，本地 SQLite 用量计数不能跨冷启动充当记账总账。[Cloud Run 定价](https://cloud.google.com/run/pricing) · [容器文件系统](https://docs.cloud.google.com/run/docs/container-contract#file_system) · [Cloud Tasks 定价](https://cloud.google.com/tasks/pricing)

Google AI Pro 官方列有可领取的开发者抵扣。学生账户是否显示该权益、是否已绑定对应账单账号，要在本人的权益页确认。基础方案不依赖这笔抵扣。[权益说明](https://developers.google.com/profile/help/benefits) · [查看本人权益](https://me.developers.google.com/benefits)

## 在电脑上处理本地视频

安装 Python 依赖及系统 FFmpeg。已有字幕可直接提供 SRT、WebVTT、ASS，或 BiliNote 的 `*_transcript.json`。使用 video-subtitle-extractor 等工具生成的 SRT 也可直接导入，已知时间可直接跳过语音识别。默认使用设定的步骤和渲染上限。未提供字幕或模型时可使用本机 Tesseract（需中文简体语言包）读取画面字幕。

```bash
python -m pip install -r requirements.txt
python video_local.py input.mp4 --request "只保留提到脚尖外旋的动作" --subtitles input.srt --mode clips --out video-exports/session-1
```

没有字幕但有清晰语音时，安装可选的 faster-whisper，首次下载模型到自己的机器。之后传入模型目录即可离线运行；带合适 CUDA/cuDNN 环境的电脑可选 `--device cuda`，CPU 可用 `--device cpu`。

```bash
python -m pip install -r requirements-local-asr.txt
hf download Systran/faster-whisper-small --local-dir models/faster-whisper-small
python video_local.py input.mp4 --request "归档视频里的四个动作" --model models/faster-whisper-small --device cpu --mode clips --out video-exports/session-2
```

汉字较难辨认时，可额外安装 `python -m pip install -r requirements-local-ocr.txt`，设置 `VIDEO_OCR_ENGINE=rapidocr` 后使用同一命令。云端默认使用 Tesseract。

每次导出到新目录，包含 Markdown、证据 JSON、截图及请求的短片。本机部署 Bot 时可以配置 `VIDEO_ASR_MODEL` 和 `VIDEO_ASR_DEVICE` 使用同一模型。默认云端镜像保持轻量。[faster-whisper 安装及 GPU 要求](https://github.com/SYSTRAN/faster-whisper)

## 本机查找“意思相近”的动作

如果你说“坐着让双脚悬在空中”，原字幕写的是“坐姿保持双脚悬空”，可为本机工具选配 BGE 中文模型。字幕、章节或画面文字无法按原词定位时，工具才启用语义搜索。计算使用本机 CPU；一次性下载模型后可离线运行。

在项目目录运行以下命令。第二条会把固定版本的模型和分词器放到项目外的目录。量化模型文件约 23 MiB。

```sh
python -m pip install -r requirements-local-semantic.txt huggingface_hub
hf download Xenova/bge-small-zh-v1.5 tokenizer.json onnx/model_quantized.onnx --revision 75c43b069aac4d136ba6bc1122f995fedcfd2781 --local-dir ../bge-small-zh
python video_local.py sample.mp4 --subtitles sample.srt --request "只归档「坐着让双脚悬在空中」" --semantic-model ../bge-small-zh --mode clips --out result-semantic
```

模型文件 `onnx/model_quantized.onnx` 的 SHA-256 为 `15b717c382bcb518ba457b93ea6850ede7f4f1cd8937454aa06972366cd19bcc`。分词器 `tokenizer.json` 的 SHA-256 为 `48cea5d44424912a6fd1ea647bf4fe50b55ab8b1e5879c3275f80e339e8fae26`。没有外挂字幕时可去掉 `--subtitles` 读取画面文字，也可按上文使用本机语音转写。

候选保存在 `candidates.json` 和 `archive.md` 的“待人工核对”区，附原句、出现时刻和相似度。样例的这个问法定位到 **03:32**，该秒画面文字为“坐姿保持双脚悬空”。相似度表示文字接近程度。请回放确认实际画面后，再用具体时间码导出截图或短片。候选不会自动上传，也不会写入 `evidence.json` 的已定位步骤。

每次最多从 2,048 条带时间的原文中保留 3 个候选。工具会排除过低分数、明确的方向或姿势冲突和警示性语句；只有同义词、没有文字重合时仍可能漏检。模型缺失或不可读时，导出结果会记录原因。要复测本机模型，可设置环境变量 `CLIPPER_TEST_BGE_DIR` 指向模型目录，再运行 `python -m unittest discover -s tests -p test_candidate_matching.py`。

模型来源见 [BAAI 原始模型卡](https://huggingface.co/BAAI/bge-small-zh-v1.5) 与 [量化 ONNX 文件](https://huggingface.co/Xenova/bge-small-zh-v1.5/tree/75c43b069aac4d136ba6bc1122f995fedcfd2781)。
