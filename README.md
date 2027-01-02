# SmartInboxAI

Automated Document Management System (DMS) for NAS systems. Monitors an inbox folder for new PDF, Microsoft Office, and OpenDocument files, performs OCR when needed, extracts metadata via AI, and automatically sorts documents – with a built-in Web UI, self-improving correction memory, and ntfy push notifications for manual decisions.

## Features

- **Web Frontend (Plain HTML, CSS & JS)** – Manage pending decisions, browse & search the archive, upload documents, inspect errors, and view/edit learned sorting rules directly at `http://localhost:8000`
- **Self-Improving File Correction** – Fix wrongly moved files in a couple of clicks; SmartInboxAI distills a reusable sorting rule and applies it to similar future documents
- **Asynchronous File Monitoring** – Processes supported files at startup and reacts to new documents in the inbox folder
- **Office Support** – Renders Word (`.docx`), Excel (`.xlsx`, `.xls`), PowerPoint (`.pptx`, `.ppt`), and OpenDocument (`.odt`, `.ods`, `.odp`) files with LibreOffice for text extraction and previews. Archives and downloads the original editable files.
- **OCR (German & English)** – Recognizes text in scanned documents via OCRmyPDF
- **AI-Powered Analysis** – Extracts date, title, and category using GPT-4o-mini (or any LiteLLM model)
- **Dynamic Categories** – Automatically reads folder structure from the archive
- **ntfy Notifications** – Push messages with preview images and action buttons via a local ntfy server
- **FastAPI Webhook & REST API** – Receives decisions via HTTP callback and powers the frontend, secured with `SECRET_TOKEN`

## Quick Start

### 1. Set Up Environment Variables

```bash
cp .env.example .env
# Edit .env and enter your own values
```

### 2. Build Docker Image

```bash
docker build -t smartinboxai .
```

### 3. Start Container

```bash
docker run -d \
  --name smartinboxai \
  --env-file .env \
  -p 8000:8000 \
  -v /path/to/inbox:/app/inbox \
  -v /path/to/archive:/app/archive \
  -v /path/to/pending:/app/pending \
  -v /path/to/error:/app/error \
  -v /path/to/data:/app/data \
  --restart unless-stopped \
  smartinboxai
```

### 4. Docker Compose (Alternative)

Create a `docker-compose.yml`:

```yaml
services:
  smartinboxai:
    build: .
    container_name: smartinboxai
    env_file: .env
    ports:
      - "8000:8000"
    volumes:
      - /path/to/inbox:/app/inbox
      - /path/to/archive:/app/archive
      - /path/to/pending:/app/pending
      - /path/to/error:/app/error
      - /path/to/data:/app/data
    restart: unless-stopped
```

```bash
docker compose up -d
```

## Directory Structure

| Directory | Description |
|---|---|
| `/app/inbox` | Monitored input folder – new scans land here |
| `/app/archive` | Target archive with category subfolders |
| `/app/pending` | Temporary storage for pending user decisions |
| `/app/error` | Failed or rejected documents |
| `/app/data` | Persistent state (`state.json` for pending state, activity history, learned correction rules) and cached page-1 previews |

## Environment Variables

| Variable | Description |
|---|---|
| `LLM_API_KEY` | API key for LiteLLM (OpenAI, Mistral, etc.). Can also be provided via `LLM_API_KEY_FILE` when using Docker secrets. |
| `LLM_MODEL` | Optional. LLM model identifier (default: `gpt-4o-mini`). For Mistral API, use `mistral/mistral-small-latest` or `mistral/mistral-large-latest`. |
| `NTFY_URL` | Full URL to the ntfy topic (e.g., `http://ntfy.local/my_topic`) |
| `NTFY_TOKEN` | Optional ntfy access token for protected topics. Can also be provided via `NTFY_TOKEN_FILE`. |
| `SECRET_TOKEN` | Secret token to secure callback URLs. Can also be provided via `SECRET_TOKEN_FILE`. |
| `CALLBACK_BASE_URL` | Base URL for action button callbacks (e.g., `http://192.168.1.100:8000`) |
| `WEBHOOK_PORT` | Port for the FastAPI server (default: `8000`) |
| `IGNORE_FOLDERS` | Comma-separated list of folder names to ignore |
| `DATA_DIR` | Optional. Directory for persistent state and preview cache (default: `/app/data`) |
| `WATCHFILES_FORCE_POLLING` | Optional. Set to `true` to force polling mode. **Default: disabled** (uses native OS events / inotify to allow disks to sleep). Required on Windows and macOS host systems when running in Docker, as bind-mounts do not forward filesystem events across the OS boundary. |

> [!NOTE]
> All secret variables (`LLM_API_KEY`, `NTFY_TOKEN`, `SECRET_TOKEN`) support their `_FILE` counterparts (e.g., `LLM_API_KEY_FILE`, `SECRET_TOKEN_FILE`) for Docker secrets compatibility. For backward compatibility, `OPENAI_API_KEY` and `OPENAI_API_KEY_FILE` are also accepted as fallbacks.

## Workflow

At startup, monitoring begins before the inbox is scanned recursively for existing
PDF and supported Office files (case-insensitive). Existing and newly arriving documents use the same
processing pipeline and file-stability check. Other file formats and paths ignored by
the watcher are skipped. Startup discoveries and overlapping watcher events are
deduplicated while processing; delayed events for unchanged files are also ignored.
Each document is processed in an independent asynchronous task. Office files are
rendered to temporary PDFs for OCR, text extraction and preview generation, and
the original document bytes are retained when renamed or moved.

```
New PDF or Office document in /inbox
       │
       ▼
  Render Office files to temporary PDF
       │
       ▼
  Text exists? ──No──▶ OCR (eng+ger)
       │                         │
       ▼                         ▼
  Text Extraction ◀──────────────┘
       │
       ▼
  Generate Preview Image
       │
       ▼
  Scan Categories (/archive)
       │
       ▼
  LLM Analysis (gpt-4o-mini)
       │
       ▼
  Rename File (YYYY-MM-DD_Title + original extension)
       │
        ├── Category exists ──▶ Auto-Move + ntfy ✅
        │
        └── New Category ──▶ /pending + ntfy-decision
                                    │
                                    ├── 📂 Create & Move
                                    ├── ➡️ Alternative 1
                                    ├── ➡️ Alternative 2
                                    └── ❌ Reject (→ /error)
```
