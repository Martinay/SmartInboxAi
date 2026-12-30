"""SmartInboxAI – Entry point.

Loads configuration, wires dependencies, and runs the ntfy-backed
notifier alongside the FastAPI webhook server and file watcher in a
single asyncio event loop.
"""

import asyncio
import logging
import sys

import uvicorn

from src.config import load_settings
from src.models import DocumentMetadata
from src.notifier import NtfyNotifier
from src.store import StateStore
from src.watcher import watch_inbox
from src.webhook import create_webhook_app

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger("SmartInboxAI")


async def main() -> None:
    """Start the webhook server and file watcher concurrently."""
    settings = load_settings()

    # Validate critical configuration.
    if not settings.secret_token:
        logger.error("SECRET_TOKEN is not set!")
        sys.exit(1)
    if not settings.ntfy_url:
        logger.warning(
            "NTFY_URL is not set – push notifications disabled (Web UI remains active)."
        )
    if not settings.callback_base_url:
        logger.warning(
            "CALLBACK_BASE_URL is not set – ntfy action callbacks may not work."
        )
    if not settings.llm_api_key:
        logger.warning("LLM_API_KEY is not set – LLM calls will fail.")

    logger.info("SmartInboxAI starting…")
    logger.info("Inbox:     %s", settings.inbox_dir)
    logger.info("Archive:   %s", settings.archive_dir)
    logger.info("Pending:   %s", settings.pending_dir)
    logger.info("Error:     %s", settings.error_dir)
    logger.info("Data:      %s", settings.data_dir)
    logger.info("ntfy:      %s", settings.ntfy_url or "(disabled)")
    logger.info("Webhook:   :%d", settings.webhook_port)
    logger.info("Blacklist: %s", settings.blacklist)

    # Ensure working directories exist before restoring persisted state.
    for d in (
        settings.inbox_dir,
        settings.archive_dir,
        settings.pending_dir,
        settings.error_dir,
        settings.data_dir,
    ):
        d.mkdir(parents=True, exist_ok=True)

    # Shared mutable state for pending user decisions & persistent store.
    pending_decisions: dict[str, DocumentMetadata] = {}
    store = StateStore(
        settings.data_dir / "state.json",
        settings.data_dir / "previews",
        pending_decisions=pending_decisions,
    )
    restored = store.restore_persisted_pending(settings.pending_dir)
    if restored:
        logger.info("Restored %d pending decision(s) from state store.", restored)

    # Build the notifier and webhook app.
    stop_event = asyncio.Event()
    notifier = NtfyNotifier(settings)
    app = create_webhook_app(
        settings,
        pending_decisions,
        store=store,
        stop_event=stop_event,
    )

    # Configure uvicorn to run inside the existing event loop.
    config = uvicorn.Config(
        app,
        host="0.0.0.0",
        port=settings.webhook_port,
        log_level="info",
        timeout_graceful_shutdown=5,
    )
    server = uvicorn.Server(config)

    # Wake active SSE streams immediately on SIGINT/SIGTERM so uvicorn exits cleanly.
    loop = asyncio.get_running_loop()
    orig_handle_exit = server.handle_exit

    def _handle_exit(sig: int, frame: object) -> None:
        loop.call_soon_threadsafe(stop_event.set)
        loop.call_soon_threadsafe(store.close_subscribers)
        orig_handle_exit(sig, frame)

    server.handle_exit = _handle_exit  # type: ignore[method-assign]

    try:
        await asyncio.gather(
            server.serve(),
            watch_inbox(
                settings,
                notifier,
                pending_decisions,
                stop_event,
                store=store,
            ),
        )
    except KeyboardInterrupt:
        logger.info("Shutting down SmartInboxAI…")
    finally:
        stop_event.set()
        store.close_subscribers()
        server.should_exit = True

    logger.info("SmartInboxAI stopped.")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
