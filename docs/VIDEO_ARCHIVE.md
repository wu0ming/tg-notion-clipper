# 给视频一条归档指令

把视频链接和要求发在同一条消息，或回复之前发给机器人的视频消息。转发来源的标题和配文会作为原文保存。附在自己消息里的要求才参与选择。

| 想要的结果 | 发给机器人的话 |
| --- | --- |
| 找出一组动作 | 把视频里的四个动作分别归档，每个留一个短片。 |
| 只关注一个细节 | 只截取提到「脚尖外旋」的动作，保留截图。 |
| 已知具体位置 | 归档 03:32–03:51，每段留一个短片。 |
| 省算力 | 只要时间戳。遇到没有公开字幕的链接，可直接再给起止时间。 |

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

## 个人部署与降级

| 配置 | 工作方式与适用边界 |
| --- | --- |
| 一个 Cloud Run 服务 + 已有 Notion | 1 vCPU、1 GiB、最少 0 个实例。默认每项任务至多取 16 MiB 媒体，最长片长 900 秒，最多 4 个位置，短片每段 4 秒。OCR 单实例同时只做一条，繁忙或超预算保留部分结果。容器内文件只用于这次处理，最终附件写入 Notion。 |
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
