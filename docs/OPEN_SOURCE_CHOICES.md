# 视频归档如何复用现有项目

选型依据是一条真实 6:44 的中文视频、默认 1 vCPU / 1 GiB 的 Cloud Run 服务，以及已有的 Telegram 和 Notion 知识库。实测环境为开发运行机；以下耗时用于核对路径，不能当作部署后的延迟保证。

| 已有项目 | 如何使用 | 依据和边界 |
| --- | --- | --- |
| [BiliNote](https://github.com/JefferyHcool/BiliNote) | 本地工具通过 `--subtitles task_transcript.json` 直接复用 BiliNote 已有的带时间转写。它的笔记可以独立生成，不需要在 Cloud Run 再部署一份 BiliNote。 | 对照了上游下载器、转写模型和文件写入代码。它本身已有结构化笔记、截图、时间跳转、本地转写。原项目侧重一整套视频笔记应用，我们已有 Telegram 身份、个性化分类和 Notion 归档。接口取 [segments 的 start/end/text](https://github.com/JefferyHcool/BiliNote/blob/main/backend/app/models/transcriber_model.py)，普通无时间摘要不能导入为证据。 |
| [yt-dlp](https://github.com/yt-dlp/yt-dlp) | 复用视频平台提取器，挑选低清媒体；B 站公开播放器作为受限后备，FFmpeg 做截帧和编码。 | 用本次 B 站短链及标准链接实跑，yt-dlp 能枚举音视频格式。另一次网络超时，单靠下载器不能保证每次成功。项目只维护限额、选取和降级策略。 |
| [Tesseract](https://github.com/tesseract-ocr/tesseract) 与 [RapidOCR](https://github.com/RapidAI/RapidOCR) | 标配 Tesseract 中文简体语言包。可在本机安装 `requirements-local-ocr.txt`，设 `VIDEO_OCR_ENGINE=rapidocr` 运行 ONNX 中文识别。两者复用同一套有界视频采样。 | 实片两个后端都命中人工核准的四个起点。Tesseract 约 14 秒，第四条字幕有错字。RapidOCR 实际入口约 18 秒，识别出更完整的姿势描述；包含 ONNX Runtime、OpenCV 和随包模型，只在需要时安装。 |
| [faster-whisper](https://github.com/SYSTRAN/faster-whisper) | 本机已有媒体但无可读字幕时，转写为逐段带时间文本。支持 CPU INT8 和兼容的 NVIDIA GPU。 | 视听模型只在显式安装、指定模型目录时加载；基础容器不下载权重。本例不需要转写。没有语音讲解的演示仍需视觉证据。 |
| [pysubs2](https://pysubs2.readthedocs.io/en/latest/) 与 [video-subtitle-extractor](https://github.com/YaoFANGUK/video-subtitle-extractor) | SRT、VTT、ASS 通过 pysubs2 直接读取。若常规 OCR 读不清，可以用 VSE 在本机定位字幕区域、去重并导出 SRT，再交给同一归档入口。 | 用三类带时间字幕测试了相同片段的起止秒及原文。VSE 全视频处理适合更重的桌面任务；它的速度未在本项目测量。另评估了 [RapidVideOCR](https://github.com/SWHL/RapidVideOCR)，可配合 VideoSubFinder 的带时间关键帧生成字幕。 |
| [BGE-small-zh-v1.5](https://huggingface.co/BAAI/bge-small-zh-v1.5) | 本地可选量化模型查找意思相近的字幕，输出单独的待核候选和证据。 | 用实际 OCR 测试了原词、错字、同义改写和未示范的动作。语义相近可能混淆仰卧与俯卧、内旋与外旋，所以相似度不足以确认动作。 |
| [PySceneDetect](https://www.scenedetect.com/) 与 [RapidFuzz](https://github.com/rapidfuzz/RapidFuzz) | 用于对照实验，未加入默认依赖。 | 同一视频有 95 处检测到的镜头起点，包含四处动作起点附近的切换，也含大量讲解镜头。模糊字符串比对能处理部分错字，在这组口语改写上没有改善。 |

自己维护的部分是把用户指令、来源、证据和 Notion 页面对应起来，以及处理资源上限、确认收件、重试和无证据降级。第三方项目继续使用各自的许可证。本项目自身的非商业许可见 [LICENSE](../LICENSE)。
