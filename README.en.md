# tg-notion-clipper

[简体中文](README.md) | English

> Your own effortless, intelligent clipping tool that grows with you.

## Why I built this

Whenever I come across an interesting article, video or image, I want to save it for later. Saving is easy; organizing everything is not. Over time, my bookmarks pile up, and when I actually need something, I struggle to find it.

I wanted a smarter clipping tool that fits my life. I focus on discovering and saving things, while AI handles as much of the extraction, organization, categorization and tagging as possible. More importantly, I wanted **an effortless, personalized clipping workflow that evolves with our interests and needs**, rather than a fixed taxonomy.

Recently, for instance, I started imagining what my future home might look like and watching home tours. Whenever I see a clever storage solution, beautiful lighting, a furniture arrangement or a practical little idea, I want to keep it. I added a "My Future Home" category (未来的家) in my Notion category configuration, with custom tags for things like structural finishes, furnishings, renovation tips, clever ideas, and modern, vintage or Chinese styles. AI can then organize new clips according to those rules.

When the time comes to renovate, I'd love to filter and export all those little inspirations, turn them into my own design brief, and hand it straight to my designer. 🤩

Our interests change at different stages of life. Today it might be home design; tomorrow it might be learning a skill, planning a trip or exploring a new field. By updating the category configuration, we can make the same tool fit our current needs without building a new application every time.

**I want this to be more than a bookmark collection: a tool that turns everyday discoveries into something genuinely useful over time.**

## How does it work?

Capturing something should be effortless: forward it on your phone or clip it straight from your desktop browser without switching apps.

**Two ways to clip. One personal knowledge base.**

| Where | How to capture |
| :--- | :--- |
| 📱 Mobile · Telegram Bot | Forward links, text, screenshots, albums, voice messages, videos or PDFs, with your own notes if desired. |
| 💻 Desktop · [Browser clipping userscript](browser/tg-notion-clipper.user.js) | Use a draggable floating toolbar in Tampermonkey to clip entire pages or selected content as Markdown, optionally adding a personal note, without switching to Telegram. |

![Product framework: Telegram and browser inputs, Cloud Run processing, Gemini organization and Notion knowledge base](docs/product-framework.en.svg)

Both inputs share the same category rules, tagging system and Notion archive workflow. The backend runs on Google Cloud Run and also accepts external clients via `/ingest`. If a page is restricted or AI is temporarily unavailable, the system preserves available original content, attachments and status information where possible.

Install Tampermonkey and obtain the [userscript](browser/tg-notion-clipper.user.js), then pair it using the Telegram command `/clipkey`. Self-hosters must configure their own Cloud Run service address. See [Browser clipping, unified ingest and local tools](#f-browser-clipping-unified-ingest-and-local-tools).

## Architecture and feature overview

[![tg-notion-clipper V2.3 workflow and deployment status (Chinese)](docs/preview.png)](https://wu0ming.github.io/tg-notion-clipper/)

[Interactive architecture diagram (Chinese)](https://wu0ming.github.io/tg-notion-clipper/) · [Alternative preview](https://htmlpreview.github.io/?https://github.com/wu0ming/tg-notion-clipper/blob/main/docs/index.html)

| Status | Capability | Details |
| :--- | :--- | :--- |
| Deployed | Cloud Run container runtime | Bundled `ffmpeg`, `yt-dlp`, `youtube-transcript-api` and `cryptography` (1 GiB memory, request-based billing, scales to zero). |
| Deployed | [#5 Album aggregation and per-image recognition](https://github.com/wu0ming/tg-notion-clipper/issues/5) | Quiet-window aggregation, grouping using `#合并` / `#拆分` / `#独立` (merge/split/standalone), independent visual recognition for every image including late arrivals, and cross-source merging via `ProjectKey`. |
| Deployed | [#2/#4 Video files and video links](https://github.com/wu0ming/tg-notion-clipper/issues/4) | Direct analysis of Telegram videos; automatic `ffmpeg` frame extraction for large files; subtitle-first YouTube/Bilibili retrieval and on-demand keyframes for instructions such as `动作`, `拆解`, `步骤`, `截图` (actions, breakdown, steps, screenshots). |
| Deployed | [#6 L0 routing, Flex and public/private separation](https://github.com/wu0ming/tg-notion-clipper/issues/6) | Local routing without model overhead; `GEMINI_SERVICE_TIER=flex` for discounted inference with automatic `standard` fallback on timeout; separate API keys for public and private inputs. |
| Deployed | [#11 Six entity templates and PDF text extraction](https://github.com/wu0ming/tg-notion-clipper/issues/11) | Structured fields for open-source projects, research papers, software tools, industry reports, video tutorials and general content; local PDF text extraction first. |
| Deployed | [#12 Corrections, search and stateless fallback](https://github.com/wu0ming/tg-notion-clipper/issues/12) | Inline buttons, explicit hashtag preservation, `/find`, `/recent`, `/retag`, `/stats`; falls back to Notion after a cold start clears the SQLite hot index. |
| Optional configuration | External credentials and multi-user mode ([#3](https://github.com/wu0ming/tg-notion-clipper/issues/3) / [#9](https://github.com/wu0ming/tg-notion-clipper/issues/9)) | `GITHUB_TOKEN` for Discussions GraphQL, `REDDIT_CLIENT_*` for Reddit OAuth and `USER_CONFIGS` for isolated user databases; encrypted and synchronized by `deploy.ps1`. |

---

## Key features

- **Multi-platform link extraction and fallbacks** ([`router.py`](router.py))
  - **GitHub:** repositories, files, branches, issues, pull requests, discussions and releases. Original content is retained, while selected comments are passed to the model. Public REST endpoints can be accessed anonymously; private repositories or Discussions GraphQL require an appropriately scoped read-only `GITHUB_TOKEN`.
  - **X / Twitter, V2EX and WeChat Official Accounts:** FxTwitter API (including long posts and quotes), official V2EX API, direct WeChat article parsing and `wsrv.nl` image proxy.
  - **Reddit:** optional official OAuth → public JSON → general extraction chain.
  - **YouTube / Bilibili:** subtitles, chapters and descriptions first, without downloading the video. When explicitly asked to break down actions, steps or keyframes, use bundled `yt-dlp` and `ffmpeg` for illustrated notes.
  - **General web extraction:** prioritize services with monthly free quotas: **Tavily Extract → Firecrawl → ZenRows → Jina Reader (with `JINA_TOKEN_BUDGET`) → direct HTML → Gemini URL Context fallback**.
- **Media and album recognition** ([`album_aggregator.py`](album_aggregator.py) and [`gemini_processor.py`](gemini_processor.py))
  - Every image in an album receives independent visual recognition and OCR before the combined classification. Late arrivals caused by Telegram webhook delays are recognized separately and update `InputType=Album`.
  - Voice/audio transcription, text-layer-first PDF extraction and automatic video analysis, including `ffmpeg` sampling for files over 18 MB. Original files or video blocks are uploaded to Notion where supported (Bot download limit: 20 MB).
- **Source separation and prominent personal notes** ([`telegram_source.py`](telegram_source.py) and [`notion_writer.py`](notion_writer.py))
  - Telegram `forward_origin` / `forward_*` metadata distinguishes forwarded messages from direct messages. Forwarded text and its source are kept in separate sections, not treated as personal notes.
  - Captions accompanying links or media sent directly by the user are recognized as personal notes even without the `批注：` prefix. They appear as a prominent yellow callout (`📝 个人批注`) and are identified in Notion channel metadata and Telegram receipts. Reply to your archived original message with `批注：...` to append a note.
- **Custom Notion clipping templates (WYSIWYG, five-minute cache)** ([`template_config.py`](template_config.py))
  - Create a page named `剪藏模板` or `检查模板` under the archive parent page (`信息归档`). Drag blocks to reorder them, edit headings, customize callout colors/icons and add or remove modules, fixed tasks or dividers. The cache has a five-minute TTL; use `/reload` to refresh immediately and `/template` to view the current template. Empty variables and empty toggle blocks are hidden automatically.
- **Stateless serverless persistence** ([`app.py`](app.py) and [`clip_store.py`](clip_store.py))
  - Scaling to zero or a Cloud Run cold start can clear the temporary `/tmp` SQLite cache. Notion is the archive source of truth: `/find`, `/recent`, `/retag`, inline buttons (deep read, retag, append note, refetch) and late album updates can query and recover from Notion.
- **Five-slot Google Secret Manager synchronization** ([`deploy.ps1`](deploy.ps1) and [`config.py`](config.py))
  - The deployment script stores four core secrets and one combined encrypted JSON package, `CLIPPER_SECRETS`, in Secret Manager, targeting no more than five active versions (below the six-version free-tier allowance described in the Chinese README). Third-party API keys and multi-user Notion tokens are not exposed in plaintext environment YAML.

---

## Quick setup and deployment

### 1. Prepare the environment and core configuration

```bash
python -m venv .venv
# Windows
.venv\Scripts\pip install -r requirements.txt
# macOS / Linux
.venv/bin/pip install -r requirements.txt
```

Copy [`.env.example`](.env.example) to `.env` and fill in:

| Variable | Description | Where to get it |
| :--- | :--- | :--- |
| `TELEGRAM_BOT_TOKEN` | Telegram bot token | [@BotFather](https://t.me/BotFather) |
| `ALLOWED_USER_ID` | Allowed numeric Telegram user IDs, comma-separated for multiple users | Run `setup_telegram.py` or send `/id` to the bot privately |
| `GEMINI_API_KEY` | Gemini API key | [Google AI Studio](https://aistudio.google.com/apikey) |
| `NOTION_TOKEN` | Primary Notion internal integration token | [Notion Integrations](https://www.notion.so/my-integrations) |
| `NOTION_PARENT_PAGE_ID` | Notion parent page ID/link connected to the integration | The 32-character ID in the Notion page URL |
| `GCP_PROJECT_ID` | Google Cloud project ID | [GCP Console](https://console.cloud.google.com/) |

Initialize Notion databases and the Telegram allowlist:

```bash
# Create the archive (归档总表), category configuration (分类配置)
# and clipping template (剪藏模板), then update .env.
# Add --with-inbox to create a separate inbox.
python setup_notion.py

# Upgrade an existing archive without losing data, adding
# EntityType / ProjectKey / AlbumKey and the clipping template.
python setup_notion.py --upgrade --with-template

# Send any message to the bot first, then populate ALLOWED_USER_ID.
python setup_telegram.py
```

> The setup scripts and bot currently use Chinese labels and some Chinese keywords. English translations here explain their meaning; retain the literal page names, keywords and commands where shown.

---

### 2. Deploy to Google Cloud Run

Prerequisite: install the [Google Cloud CLI](https://cloud.google.com/sdk/docs/install) and run `gcloud auth login`.

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File deploy.ps1
```

The deployment script:

1. Generates or reuses `WEBHOOK_SECRET`.
2. Enables Cloud Run, Artifact Registry, Secret Manager and Cloud Build APIs.
3. Stores the core secrets and combined `CLIPPER_SECRETS` package in Secret Manager (target: at most five active versions out of the six-version free allowance).
4. Builds the container using [`Dockerfile`](Dockerfile), with `ffmpeg`, `yt-dlp`, `youtube-transcript-api` and `cryptography` (`1Gi` memory, `min-instances=0`, `max-instances=1`).
5. Configures Artifact Registry image cleanup (keep the latest two images to help stay within the 0.5 GB free storage allowance) and optional budget alerts.
6. Runs [`set_webhook.py`](set_webhook.py) to register the Telegram webhook.

Free-tier allowances and model prices may change; check your provider's current billing terms.

---

### 3. Advanced configuration

#### A. Multi-user setup

Friends, family or a team can share one bot and Cloud Run instance while keeping independent Notion knowledge bases, category rules, budgets and quota policies, isolated by Telegram ID.

> **Important:** Setting `USER_CONFIGS` enables strict multi-user mode. Unknown users will not fall back to the global `NOTION_DB_ARCHIVE`. The administrator must also have an entry in `USER_CONFIGS` and `ALLOWED_USER_ID`.

1. **Collect Telegram numeric IDs:** each user can send `/id` to the bot in a private chat.
2. **Create and authorize each user's Notion databases:**
   - **Same workspace and integration:** the new user creates a Notion page and connects your integration. Run:
     ```bash
     python setup_notion.py --user-id 222222222 --parent-page <NEW_USER_PAGE_ID> --with-inbox
     ```
     This creates the user's archive (归档总表), category configuration (分类配置) and inbox (归档收件箱) and prints a JSON snippet.
   - **Different workspaces / integration tokens:** temporarily use the new user's token in `.env` and run `setup_notion.py --user-id ...`, or obtain the IDs of the user's existing databases and their integration token (`ntn_...`).
3. **Optional: encrypt third-party `notion_token` values with `CLIPPER_MASTER_KEY`:**
   - Generate a Fernet key if needed:
     ```bash
     python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
     ```
   - Set `CLIPPER_MASTER_KEY=...` in `.env`, then encrypt each user's token:
     ```bash
     python -c "from config import encrypt_secret; print(encrypt_secret('ntn_USER_TOKEN'))"
     ```
4. **Configure `ALLOWED_USER_ID` and `USER_CONFIGS` (or `USER_CONFIGS_FILE`):**
   - In `.env`, list all permitted IDs:
     ```env
     ALLOWED_USER_ID=111111111,222222222
     ```
   - Define `USER_CONFIGS`. Prefer a gitignored `users.json` and set `USER_CONFIGS_FILE=users.json`; `deploy.ps1` reads and encrypts it into `CLIPPER_SECRETS` for Cloud Run.
     ```json
     {
       "111111111": {
         "archive_db": "<ADMIN_ARCHIVE_DB_ID>",
         "config_db": "<ADMIN_CATEGORY_CONFIG_DB_ID>",
         "role": "admin",
         "monthly_budget_usd": 5.0,
         "quota_policy": "downgrade"
       },
       "222222222": {
         "archive_db": "<USER_ARCHIVE_DB_ID>",
         "config_db": "<USER_CATEGORY_CONFIG_DB_ID>",
         "inbox_db": "<OPTIONAL_INBOX_DB_ID>",
         "template_page": "<OPTIONAL_CLIPPING_TEMPLATE_PAGE_ID>",
         "notion_token": "enc:gAAAAAB...",
         "role": "member",
         "monthly_budget_usd": 1.0,
         "quota_policy": "stop"
       }
     }
     ```
   - Fields:
     - `template_page`: optional; defaults to searching the archive database's parent page for a child called `剪藏模板` or `检查模板`.
     - `notion_token`: defaults to global `NOTION_TOKEN`; use an `ntn_...` or `enc:...` value for cross-workspace isolation.
     - `monthly_budget_usd`: monthly estimated model-spending cap; receipts warn at 80%. Set to `0` for unlimited.
     - `quota_policy`: `downgrade` disables paid complex-model fallback or downgrades after the cap; `stop` pauses AI and saves original content as `AI_PENDING`.
5. **Run `deploy.ps1` again** to apply the configuration. The same isolation rules cover Telegram webhooks, browser `/clipkey`, `/ingest`, `/find` and `mcp_server.py`.

#### B. Cost control and extraction quotas

| Variable | Suggested value | Purpose |
| :--- | :--- | :--- |
| `GEMINI_SERVICE_TIER` | `flex` | Discounted Gemini inference (half-price per the existing configuration guide), with automatic `standard` fallback when unavailable or timed out |
| `GEMINI_API_KEY_FREE` | Separate free-tier project key | Only public links without notes or private media use the free-tier key; private messages still use `GEMINI_API_KEY` |
| `JINA_TOKEN_BUDGET` | `6000` | Caps output tokens per Jina Reader call to conserve quota |
| `JINA_RETAIN_IMAGES` | `none` (default `all`) | Disable images for text-only pages to save traffic and tokens |
| `TAVILY_API_KEY` / `FIRECRAWL_API_KEY` / `ZENROWS_API_KEY` | Free-tier keys | Prioritize renewable monthly quotas over one-time Jina quotas |

#### C. Enable GitHub Discussions (optional read-only token)

Public repositories, issues, PRs and releases are accessible via anonymous REST. Discussions GraphQL requires `GITHUB_TOKEN`.

1. Create an expiring, public-repository, read-only token at [GitHub fine-grained tokens](https://github.com/settings/personal-access-tokens/new).
2. Set `GITHUB_TOKEN=github_pat_...` in `.env`.
3. Run the read-only check: `python tests/live_check.py --github-discussion https://github.com/vercel/next.js/discussions/48110`. If successful, run `deploy.ps1`; the token is packaged securely in `CLIPPER_SECRETS` without consuming an extra secret slot.

#### D. Video parameters and Cloud Run limitations

| Variable | Default | Description |
| :--- | :--- | :--- |
| `VIDEO_MAX_KEYFRAMES` | `8` | Maximum frames per instruction-driven video breakdown |
| `VIDEO_MAX_DURATION_SEC` | `1800` | Maximum linked-video duration eligible for `yt-dlp` frame extraction, in seconds |
| `VIDEO_INLINE_MAX_SECONDS` | `45` | Longer uploaded Telegram videos are sampled using containerized `ffmpeg` to reduce input tokens |
| `VIDEO_INLINE_MAX_BYTES` | `18874368` (18 MB) | Larger Telegram videos are sampled using `ffmpeg` rather than sent whole |

- **Multimodal token savings:** direct video and second-pass album synthesis default to `MEDIA_RESOLUTION_LOW` (roughly 65–76% lower media input tokens); single images and per-image OCR use `MEDIA_RESOLUTION_MEDIUM` (roughly 51% lower). Ordinary short videos default to `gemini-3.5-flash-lite` with `flex`. Explicit instructions such as `精读`, `深挖`, `步骤`, `拆解` (deep read, dig deeper, steps, breakdown), or large files, trigger escalation to more capable models and higher resolutions. These figures reflect the existing project documentation, not guaranteed savings.
- **YouTube IP restrictions:** Cloud Run uses Google data-center IPs. Subtitle extraction without video downloads often works, but if YouTube challenges `yt-dlp` traffic, the pipeline keeps available subtitles and timestamped chapters under `PARTIAL` status. Public Bilibili videos and Telegram-uploaded videos are not subject to that specific YouTube restriction.
- **Web extraction:** the Cloud Run image does not require Node.js or `DEFUDDLE_ENABLED`; the six-stage Python extraction chain is included.

#### E. Custom Notion clipping templates

1. Run `python setup_notion.py --upgrade --with-template` or manually create a child page under `信息归档` called **`剪藏模板`** or **`检查模板`** and add template blocks. Optionally set `NOTION_PAGE_TEMPLATE`.
2. Open the page in Notion and edit it like a normal document: add, delete and reorder blocks, change callout colors/icons, insert `to_do` / `divider` blocks or use bold formatting. Leading blocks starting with `使用说明` or `模板说明` are omitted from clipped pages.
3. Two kinds of placeholders are supported. Empty blocks and empty toggles are automatically hidden:
   - **Inline variables:** `{{user_note}}`, `{{summary}}`, `{{url}}` (becomes a bookmark when it occupies its own paragraph), `{{original_url}}`, `{{category}}`, `{{tags}}`, `{{source}}`, `{{origin}}`, `{{channel_meta}}`, `{{status}}`, `{{status_notice}}`, `{{fetch_note}}`, `{{date}}`, `{{created}}`, `{{entity_type}}`, `{{project_key}}`, `{{accompanying_text}}`.
   - **Block-expansion variables:** `{{key_points}}`, `{{entity_sections}}`, `{{video_steps}}`, `{{forwarded_section}}`, `{{forward_source}}`, `{{raw_content}}`, `{{extracted_text}}`, `{{reference_links}}`, `{{media_metadata}}`, `{{attachments}}`.
4. Changes take effect within **five minutes**, or immediately after sending `/reload` to the bot privately. Use `/template` to inspect the current template and its link.

#### F. Browser clipping, unified ingest and local tools

- **Browser clipping (Tampermonkey):** install [`browser/tg-notion-clipper.user.js`](browser/tg-notion-clipper.user.js). Send `/clipkey` to the Telegram bot privately for a signed pairing code valid for 180 days and enter it into the script. Self-hosters must set the script's `endpoint` and `@connect` to their own Cloud Run domain.
- **Unified `/ingest` and task queue:** external clients, such as shortcuts or RSS triggers, can call `POST /ingest` with `Authorization: Bearer <PAIRING_CODE>` or `X-Ingest-Secret: <INGEST_SECRET>` (falls back to `WEBHOOK_SECRET` if unset). Supports `async_queue=true` to enqueue tasks and `POST /jobs/run` to consume them.
- **Local offline tools** (operate on the local SQLite database `data/clipper.db` or export directory):
  - `python mcp_server.py`: isolated MCP stdio search and note-appending service for Claude Desktop, Cursor and Antigravity.
  - `python markdown_mirror.py --user-id <TG_ID> --out ./mirror`: incremental Obsidian/Markdown backlink mirror export.
  - `python link_checker.py --user-id <TG_ID>`: check archived links and save local snapshots.

---

## Telegram commands and status

| Command / action | Purpose |
| :--- | :--- |
| Send a link | Automatically fetch, extract entities, classify with AI and archive in Notion with inline buttons |
| Send a link/attachment with your own caption | Direct captions become prominent yellow personal-note callouts (`📝 个人批注`) and guide classification, even without `批注：`; forwarded content remains separate |
| Reply to your archived original message with `批注：内容` | Append a note to the original Notion page (requires the `TelegramKey` archive column) |
| Send images or albums | Per-image visual recognition; use `#合并`, `#拆分` or `#独立` for merge, split or standalone grouping |
| Send a video or video link | Direct multimodal analysis or frame sampling for large files; add `步骤`, `拆解` or `截图` for illustrated keyframe steps |
| Send PDF, voice or plain text | Extract PDF text first, transcribe voice, archive plain text as `Note` |
| `#标签` | Preserve explicit hashtags |
| `/find <keyword>` · `/recent [N]` | Search local FTS5 index; fall back to Notion after Cloud Run cold starts |
| `/retag <page_id> <tags...>` | Update page tags and record correction suggestions, with cloud fallback |
| `/stats` | Seven-day clipping statistics, model tokens, estimated costs and frequent tag correction suggestions |
| `/categories` · `/template` · `/reload` | View categories, inspect the custom template or refresh both caches immediately |
| `/clipkey` · `/id` · `/help` | Browser pairing code, numeric user ID and help |

---

## Local testing

```bash
# Offline unit tests (mock all external requests)
python -m unittest discover -s tests -p "test_*.py" -v

# Live connectivity checks for extraction services, Gemini and Notion
python tests/live_check.py
```

---

## Project structure

| File | Purpose |
| :--- | :--- |
| `app.py` | FastAPI entrypoint: webhook authentication, multi-user context, `/clip`, `/ingest`, `/jobs/run`, commands and Notion fallback |
| `album_aggregator.py` | Telegram album quiet-window aggregation and knowledge-unit splitting |
| `video_pipeline.py` | Shared `VideoAsset` pipeline: subtitles first, `yt-dlp`/`ffmpeg` illustrated keyframe steps |
| `clip_store.py` | SQLite WAL local index: FTS5 search, album state, usage/quota, corrections and persistent job queue |
| `router.py` | Multi-platform URL routing and fallback extraction |
| `gemini_processor.py` | Gemini structured classification, L0/Flex/public-private routing, per-image album recognition and six entity templates |
| `notion_writer.py` | Notion REST API (`2025-09-03`), highlighted notes, multiple attachments/video uploads, 100-block batching and cloud query fallback |
| `telegram_media.py` / `telegram_source.py` | Telegram media detection/streaming downloads, PDF text extraction and forwarded-source separation |
| `sinks.py` / `link_checker.py` / `markdown_mirror.py` / `mcp_server.py` | Output abstraction, dead-link checks, Obsidian mirror export and MCP service |
| `config.py` / `utils.py` / `category_config.py` / `template_config.py` | Configuration and `CLIPPER_SECRETS_JSON` loading, multi-user context, pure utilities, dynamic category cache and custom Notion templates |
| `setup_notion.py` / `sync_categories.py` / `setup_telegram.py` | Database initialization, `--upgrade` migrations and multi-user `--user-id` setup |
| `deploy.bat` / `deploy.ps1` / `Dockerfile` | Cloud Run container build with `ffmpeg` / `yt-dlp` and five-slot Secret Manager deployment |

## License

From the license change onward, project-owned code that the maintainer has the right to license is source-available under [PolyForm Noncommercial License 1.0.0](LICENSE).

- Personal noncommercial use, learning, research, modification and distribution are allowed in accordance with the license.
- Commercial use, including commercial products, paid services and internal use in commercial operations, requires separate authorization unless permitted by the license. Contact the maintainer through this repository for commercial licensing.
- Third-party components remain under their respective licenses, including MIT and Apache-2.0 components bundled in the browser userscript. Original copyright and license notices remain intact.
- Rights granted under MIT for previously released versions are not retroactively affected; see the [legacy MIT notice](docs/legacy-mit-notice.txt).

This is not an OSI-approved open-source license.
