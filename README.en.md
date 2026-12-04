# Clipper (`tg-notion-clipper`)

[中文](README.md) · [Website & Interactive Demo](https://wu0ming.github.io/tg-notion-clipper/) · [Issues & Feedback](https://github.com/wu0ming/tg-notion-clipper/issues)

**Turn Telegram messages and web clips into organized Notion notes.** Clipper is a self-hosted tool. Forward something on your phone or capture a page on your computer, and Gemini organizes it using the categories and tags you set.

> Try the interactive demo to see how a request turns a fitness video into a list of movements you can play directly from the archive. To save clips to Notion, run your own Clipper instance.

## Capture from Telegram or your browser

- **Telegram Bot** accepts links, text, images and albums, voice and audio, PDFs, and videos. Send or forward an item to capture it.
- **Browser userscript** runs in Tampermonkey. Capture a whole page or a selection as Markdown and add a personal note if you like.

## What a saved clip looks like

1. Send an article about an open-source tool and add a note, such as “Try this for local document search.”
2. Clipper extracts the available text. Gemini uses your Notion rules to file it under Open-Source Tools and add tags.
3. Open the Notion page from the bot’s reply to see the summary, tags, source link, and available original text. Your own note appears separately.

Edit your categories, clipping template, or clipping prompt in Notion to control filing rules, page layout, and how AI summaries are written.

## Quick setup and deployment

### 1. Prerequisites

- Python 3.13, matching the repository’s container
- A Telegram bot and token from [@BotFather](https://t.me/BotFather)
- A Gemini API key from [Google AI Studio](https://aistudio.google.com/apikey)
- A [Notion internal integration](https://www.notion.so/my-integrations) and a Notion parent page connected to it

### 2. Local setup and initialization

Download the repository and copy [`.env.example`](.env.example) to `.env`. Set `TELEGRAM_BOT_TOKEN`, `GEMINI_API_KEY`, `NOTION_TOKEN`, and `NOTION_PARENT_PAGE_ID`. Set `ALLOWED_USER_ID` yourself or use the setup script below.

```bash
python -m venv .venv
# Windows: .venv\Scripts\Activate.ps1
# macOS / Linux: source .venv/bin/activate
python -m pip install -r requirements.txt

# Initialize your Notion archive, category config, clipping template, and clipping prompt
python setup_notion.py

# Send one message to your bot first, then run the allowlist setup (or set your numeric ID manually in .env)
python setup_telegram.py
```

### 3. Deploy to Google Cloud Run

Set up a Google Cloud project and install the Google Cloud CLI. Add `GCP_PROJECT_ID` to `.env`.

```powershell
gcloud auth login
powershell -NoProfile -ExecutionPolicy Bypass -File deploy.ps1
```

The script deploys the service and configures the Telegram webhook. Send a clip to the bot and follow its Notion link to check the result. To try it on your computer, run `python local_poll.py`. See the [Telegram delivery guide](docs/TELEGRAM_DELIVERY.md).

> Your setup uses the Telegram, Gemini, Notion, and hosting services you configure. Third-party costs depend on usage and each provider’s terms.

## Browser pairing and useful commands

### Desktop browser pairing

1. Install [`browser/tg-notion-clipper.user.js`](browser/tg-notion-clipper.user.js) in Tampermonkey.
2. Replace the placeholder domain in `endpoint` with your service domain and keep the `/clip` path. Set `@connect` to the same domain.
3. Send `/clipkey` to your Telegram Bot to obtain a pairing code, then enter it in the userscript.

### Useful Telegram commands

- `/prompt` — Check your clipping prompt and open its Notion editor in a private chat with the bot.
- `/reload` — Refresh categories and templates. In a private chat, it also checks the clipping prompt.
- `/categories` — View your currently active categories.
- `/template` — View your clipping template.
- `/recent` — List recently archived items.
- `/find <keyword>` — Search your saved archive.
- `/clipkey` — Generate or retrieve a pairing code for the browser userscript.
- `/help` — View help. With the queue enabled, use `/queue <task-id>` to check progress and follow the receipt's `/retryclip <task-id>` instructions to resume a failed clip.

### Customize the clipping prompt

Open **剪藏 Prompt** under your Notion archive parent (**信息归档**). Edit **系统提示词** to change the role, analysis task, language, and writing instructions. Edit **素材消息模板** to change how the source, text, and notes reach Gemini. Keep both headings so Clipper can find the templates. It fills the variables in double braces at runtime.

The next standard AI analysis from Telegram or the browser uses the updated templates. Each has a 6,000-character limit. Clear either block to restore its default. Clipper retains category rules, source text, personal notes, media instructions, and source coverage notices, and validates the structured output. Custom instructions use the regular Gemini API path, including for public links.

New setups create this page. On an existing install, run `python setup_notion.py --prompt-only` to add it. Older one-block pages still work as writing guidance. Web recovery, album grouping, and video moment selection use dedicated instructions.

## Source limitations

- **Webpages** behind logins or access restrictions may yield only part of the text. Clipper keeps the source, available content, and processing status where possible.
- **Video** timestamps depend on access to the media and evidence such as subtitles, chapters, or a time range you provide. The [website demo](https://wu0ming.github.io/tg-notion-clipper/#demo) shows how a request extracts movements, timestamps, source links, and playable clips from a publicly available fitness video.

When you send a supported video link or file, ask for a playable short clip for each movement. Clipper embeds the clips in Notion when it can access the footage and verify the timestamps.

## Documentation and license

- [Telegram delivery and recovery](docs/TELEGRAM_DELIVERY.md)
- [Privacy and security](docs/PRIVACY_AND_SECURITY.md)
- [Feedback and bug reports](https://github.com/wu0ming/tg-notion-clipper/issues)
- [PolyForm Noncommercial 1.0.0 license](LICENSE)
