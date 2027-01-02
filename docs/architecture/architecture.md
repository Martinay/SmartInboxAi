# Architecture

## Stack
- **Python 3.12+**, managed by **uv**
- Fully asynchronous (`asyncio`) – no blocking calls
- **FastAPI** + **uvicorn** for the webhook server
- **httpx** for outgoing ntfy notifications
- Deployed as a single Docker container

## Project Layout
```
src/
├── main.py          # Entry point – wires uvicorn + file watcher + StateStore
├── config.py        # Settings dataclass, loaded from .env
├── watcher.py       # watchfiles-based inbox monitor
├── pipeline.py      # Full document processing pipeline (injects learned rules)
├── ocr.py           # OCR + preview generation
├── llm.py           # LLM analysis + correction rule synthesis via litellm
├── models.py        # Pydantic data models & API payloads
├── store.py         # Atomic JSON state store (pending, activity, rules, preview cache)
├── file_ops.py      # Safe file move / rename / traversal guard / scan helpers
├── notifier.py      # NtfyNotifier – push notifications via ntfy
├── webhook.py       # FastAPI app – webhook callbacks, REST API & static frontend
└── static/          # Plain HTML, CSS, and ES-module JS frontend
    ├── index.html
    ├── styles.css
    └── app.js

pyproject.toml       # uv project + dependencies
Dockerfile           # python:3.12-slim + system deps + uv
docker-compose.yml   # Container definition with volume mounts + port
.env                 # Runtime secrets (not committed)
```

## Volume Mounts
| Mount | Purpose |
|---|---|
| `/app/inbox` | Watched directory – new scans land here |
| `/app/archive` | Target archive with category subfolders |
| `/app/pending` | Temp storage while awaiting user decision via ntfy / Web UI |
| `/app/error` | Failed or rejected documents |
| `/app/data` | Persistent JSON state (`state.json`) & cached JPEG previews |

## Exposed Ports
| Port | Purpose |
|---|---|
| `8000` | FastAPI webhook server (receives ntfy action-button callbacks) |

## Runtime Flow
```
asyncio.run(main)
  ├── uvicorn.Server (FastAPI on :8000)
  └── watchfiles.awatch(/app/inbox)
        └── per supported document → asyncio.create_task(process_file)
```

The uvicorn server and file watcher run concurrently via `asyncio.gather()`. Each incoming supported document spawns an independent task so multiple files can be processed in parallel. The Docker image includes LibreOffice Writer, Calc, and Impress for temporary PDF renderings of Office documents. The FastAPI server handles incoming action callbacks from ntfy push notifications.

```mermaid
graph LR
    subgraph Docker Container
        W[File Watcher] --> P[Pipeline]
        P --> N[NtfyNotifier]
        P --> PD[(pending_decisions)]
        F[FastAPI :8000] --> PD
        F --> FO[file_ops]
    end

    N -- "HTTP POST" --> NTFY[ntfy Server]
    NTFY -- "Push" --> PHONE[📱 Handy]
    PHONE -- "HTTP POST /action" --> F
```

## Environment Variables
| Variable | Required | Description |
|---|---|---|
| `LLM_API_KEY` | Yes | API key for litellm (supports OpenAI, Mistral, etc.) |
| `NTFY_URL` | Yes | Full URL to the ntfy topic (e.g. `http://ntfy.local/my_topic`) |
| `NTFY_TOKEN` | No | Bearer token for authenticated ntfy topics |
| `SECRET_TOKEN` | Yes | Shared secret embedded in callback URLs for authorisation |
| `CALLBACK_BASE_URL` | Yes | Base URL the phone uses to reach FastAPI (e.g. `http://192.168.1.100:8000`) |
| `WEBHOOK_PORT` | No | FastAPI server port (default: `8000`) |
| `IGNORE_FOLDERS` | No | Comma-separated folder names to skip during category scan |
| `WATCHFILES_FORCE_POLLING` | No | Set to `true` to enable periodic disk polling (required for Docker bind-mounts on Windows/macOS hosts; default: disabled) |

## Blacklist
Folders matching any of these names are excluded from category scanning and never offered as targets:
- **System**: `@eaDir`, `.snapshot`, `#recycle`, `.DS_Store`, `@tmp`
- **User-defined**: values from `IGNORE_FOLDERS`

Filtering happens in-place during `os.walk()`, so blacklisted subtrees are never traversed.
