# Step 1 Preflight Result

## A. Diff vs main
- origin/main HEAD: `102578315e9624192f6c52f5a7dd096d46235fa7`
- Candidate commit: `0d2df8cd88366af9a4fd8a34c1c8d4bf5ea1b3a7` (branch `feat/evidence-video-archive`)
- diff --stat:
```
.dockerignore                        |   3 +
 .env.example                         |  27 +-
 .gcloudignore                        |   3 +
 .gitignore                           |   2 +
 Dockerfile                           |   4 +-
 README.en.md                         |  23 +-
 README.md                            |  24 +-
 album_aggregator.py                  |  39 ++-
 app.py                               | 279 ++++++++++++---------
 browser_clipper.py                   |   2 +
 candidate_matching.py                | 101 ++++++++
 category_config.py                   | 130 ++++++++--
 classification_rules.py              |  73 ++++++
 clip_store.py                        |  96 ++++---
 config.py                            | 187 +++++++++-----
 deploy.ps1                           |   2 +-
 docs/OPEN_SOURCE_CHOICES.md          |  15 ++
 docs/TELEGRAM_DELIVERY.md            |  38 +++
 docs/VIDEO_ARCHIVE.md                |  81 ++++++
 durable_delivery.py                  | 154 ++++++++++++
 gemini_processor.py                  |  97 ++++---
 infra/enable-telegram-queue.sh       |  28 +++
 local_poll.py                        |  88 +++++--
 notion_writer.py                     |  59 ++++-
 requirements-local-asr.txt           |   2 +
 requirements-local-ocr.txt           |   3 +
 requirements-local-semantic.txt      |   4 +
 requirements.txt                     |   3 +
 router.py                            |   2 +-
 rules.yaml                           |   9 +-
 setup_notion.py                      |  13 +-
 sync_categories.py                   |  11 +-
 telegram_media.py                    |  28 ++-
 template_config.py                   |   5 +-
 tests/test_candidate_matching.py     |  69 +++++
 tests/test_classification_rules.py   | 146 +++++++++++
 tests/test_custom_template.py        |   5 +-
 tests/test_durable_delivery.py       | 167 +++++++++++++
 tests/test_local_video_inputs.py     |  32 +++
 tests/test_optional_rapidocr.py      |  60 +++++
 tests/test_telegram_provenance.py    |   4 +-
 tests/test_user_config.py            |  82 ++++++
 tests/test_video_evidence.py         | 132 ++++++++++
 tests/test_video_telegram_archive.py | 195 +++++++++++++++
 utils.py                             |  16 +-
 video_archive_writer.py              | 130 ++++++++++
 video_evidence.py                    | 261 +++++++++++++++++++
 video_local.py                       | 138 ++++++++++
 video_ocr.py                         | 110 ++++++++
 video_pipeline.py                    | 473 +++++++++++++++++++++++------------
 video_rapidocr.py                    |  99 ++++++++
 video_render.py                      | 265 ++++++++++++++++++++
 video_transcribe.py                  |  22 ++
 53 files changed, 3495 insertions(+), 546 deletions(-)
```
Full diff file: step1_candidate_vs_main.diff

## B. Pull Request
- PR URL: https://github.com/wu0ming/tg-notion-clipper/pull/19

## C. Production rollback reference (recorded BEFORE any change)
- GCP project: gen-lang-client-0269301657
- GCP region: us-central1
- Current Cloud Run revision + URL: tg-notion-clipper-00014-b6k	https://tg-notion-clipper-tjbkbd3w3q-uc.a.run.app
- Current Telegram webhook info:
```
{
  "ok": true,
  "result": {
    "url": "https://tg-notion-clipper-tjbkbd3w3q-uc.a.run.app/webhook",
    "has_custom_certificate": false,
    "pending_update_count": 0,
    "max_connections": 5,
    "ip_address": "34.143.73.2",
    "allowed_updates": [
      "message",
      "edited_message",
      "callback_query"
    ]
  }
}
```
