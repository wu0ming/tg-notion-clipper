# Clipper (`tg-notion-clipper`)

[English](README.en.md) · [产品官网与交互演示](https://wu0ming.github.io/tg-notion-clipper/) · [问题反馈](https://github.com/wu0ming/tg-notion-clipper/issues)

**把 Telegram 和浏览器里的收藏，整理进自己的 Notion。** Clipper 是一款自部署剪藏工具。你可以在手机上转发素材，在电脑上剪藏整页或选区，让 Gemini 按你的规则分类和打标签。

> 官网上可以直接试用模拟剪藏，看看怎样从健身视频里提取动作集并在归档卡片里直接播放。实际归档需要部署你自己的 Clipper。

## 怎么剪藏

- **Telegram Bot** 支持链接、文字、图片与相册、语音与音频、PDF 和视频。转发一条消息，或直接发送素材。
- **浏览器脚本** 在 Tampermonkey 中运行，可以把整页或选区转成 Markdown，并附上个人批注。

## 一条收藏怎样变成笔记

1. 把一篇开源工具文章发给 Bot，附上一句「下次测试本地文档检索时试试」。
2. Clipper 提取可用正文。Gemini 参考你在 Notion 中定义的规则，归到「开源工具」，并添加标签。
3. 打开 Bot 回执中的 Notion 页面，即可查看摘要、标签、来源和可用原文。自己的批注单独显示，方便回看。

在 Notion 编辑分类或剪藏模板，给 Bot 发 `/reload` 即可刷新。之后的收藏会按新规则整理。

## 快速配置与部署

### 1. 准备条件

- Python 3.13（与仓库的容器环境一致）
- 用 [@BotFather](https://t.me/BotFather) 创建的 Telegram Bot 和令牌
- [Google AI Studio](https://aistudio.google.com/apikey) 的 Gemini API 密钥
- [Notion 内部集成](https://www.notion.so/my-integrations) 和一个已连接该集成的 Notion 父页面

### 2. 本地配置与初始化

下载仓库代码，把 [`.env.example`](.env.example) 复制为 `.env`。填写 `TELEGRAM_BOT_TOKEN`、`GEMINI_API_KEY`、`NOTION_TOKEN` 和 `NOTION_PARENT_PAGE_ID`。你可以手工填写 `ALLOWED_USER_ID`，也可以用下面的脚本获取。

```bash
python -m venv .venv
# Windows：.venv\Scripts\Activate.ps1
# macOS / Linux：source .venv/bin/activate
python -m pip install -r requirements.txt

# 初始化 Notion 归档页面、分类配置与剪藏模板
python setup_notion.py

# 先给你的 Bot 发送一条消息，再运行脚本配置白名单（也可在 .env 中手工设置数字 ID）
python setup_telegram.py
```

### 3. 部署到 Google Cloud Run

准备 Google Cloud 项目和 Google Cloud CLI，在 `.env` 中填写 `GCP_PROJECT_ID`。

```powershell
gcloud auth login
powershell -NoProfile -ExecutionPolicy Bypass -File deploy.ps1
```

脚本会部署服务并为 Bot 配置 Telegram Webhook。完成后发一条素材给 Bot，打开回执里的 Notion 页面检查结果。也可以在本机用 `python local_poll.py` 试跑，详见[收件与恢复](docs/TELEGRAM_DELIVERY.md)。

> 归档使用你配置的 Telegram、Gemini、Notion 和运行环境。第三方服务费用取决于实际用量与各服务商的规则。

## 浏览器配对与常用命令

### 桌面浏览器配对

1. 在 Tampermonkey 中安装 [`browser/tg-notion-clipper.user.js`](browser/tg-notion-clipper.user.js)。
2. 把 `endpoint` 里的占位域名换成自己的服务域名，保留 `/clip` 路径。把 `@connect` 改为同一个域名。
3. 在 Telegram 向 Bot 发送 `/clipkey` 获取配对码，在浏览器脚本中填入完成配对。

### 常用 Telegram 命令

- `/reload` 用于刷新在 Notion 中编辑过的分类和模板。
- `/categories` 用于查看当前生效的分类配置。
- `/recent` 用于查看最近保存的归档条目。
- `/find <关键词>` 用于检索已有归档内容。
- `/clipkey` 用于获取桌面浏览器脚本配对码。

## 来源限制

- **网页**需要登录或抓取受限时，Clipper 会尽量保留来源、可用内容和处理状态。
- **视频**定位取决于能否访问素材，以及有没有字幕、章节或明确的时间范围。[官网演示](https://wu0ming.github.io/tg-notion-clipper/#demo)用公开健身视频展示如何按指令保存动作名、时间段、原片链接和可直接播放的短片。

发送 B 站、YouTube 链接或视频文件时，可附上这样的指令。

> 整理视频里的四个动作，附上每个动作的名称、演示时间和可直接播放的短片。

素材能获取且有可核对的时间依据时，短片会作为视频块写入 Notion 正文。

也可以直接回复原消息 `/video 只要第2和第4个动作，附截图和短片`。支持指定时间范围、只留时间戳或生成 GIF，详见[视频剪藏示例与复测](docs/VIDEO_ARCHIVE.md)。

## 文档与许可

- [Telegram 收件与恢复](docs/TELEGRAM_DELIVERY.md)
- [隐私与安全](docs/PRIVACY_AND_SECURITY.md)
- [问题反馈](https://github.com/wu0ming/tg-notion-clipper/issues)
- [PolyForm Noncommercial 1.0.0 许可](LICENSE)
