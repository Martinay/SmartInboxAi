"""Document processing pipeline.

Orchestrates the full lifecycle of a supported document:
stability check → OCR → text extraction → preview → category scan →
LLM analysis → rename → route (auto-file or ask user).
"""

import asyncio
import logging
from pathlib import Path
from tempfile import TemporaryDirectory

from src.config import Settings
from src.file_ops import (
    build_new_filename,
    error_log_path,
    move_file,
    normalize_category_path,
    scan_categories,
    wait_for_stable_file,
)
from src.llm import analyze_with_llm
from src.models import DocumentMetadata
from src.formats import OFFICE_PDF_FILTERS
from src.ocr import (
    convert_office_to_pdf,
    extract_text,
    generate_preview,
    has_text,
    run_ocr,
    suspect_ocr_pages,
)
from src.notifier import NtfyNotifier
from src.store import StateStore

logger = logging.getLogger("SmartInboxAI")


async def process_file(
    pdf_path: Path,
    settings: Settings,
    notifier: NtfyNotifier,
    pending_decisions: dict[str, DocumentMetadata],
    *,
    store: StateStore | None = None,
) -> None:
    """Full processing pipeline for a single document.

    All dependencies are passed as parameters so the function can be
    tested with mocks.
    """
    original_name = pdf_path.name
    logger.info("Starting processing: %s", original_name)

    try:
        # 1. Wait for file to stabilise
        stable = await wait_for_stable_file(
            pdf_path,
            stable_seconds=settings.file_stable_seconds,
            stable_checks=settings.file_stable_checks,
        )
        if not stable:
            logger.warning(
                "File %s is not stable or has disappeared.", original_name
            )
            return

        # Move to pending directory immediately
        pdf_path = move_file(pdf_path, settings.pending_dir, pdf_path.name)

        # 2–4. Render Office documents to a temporary PDF for analysis and previews.
        with TemporaryDirectory() as workdir:
            analysis_path = pdf_path
            if pdf_path.suffix.lower() in OFFICE_PDF_FILTERS:
                analysis_path = await asyncio.to_thread(
                    convert_office_to_pdf, pdf_path, Path(workdir)
                )
            if not await asyncio.to_thread(
                has_text, analysis_path, max_pages=settings.max_text_pages
            ):
                logger.info("No text found in %s, starting OCR…", original_name)
                await run_ocr(analysis_path)
            else:
                logger.info("Text already present in %s", original_name)

            redo_pages = await asyncio.to_thread(
                suspect_ocr_pages, analysis_path, max_pages=settings.max_text_pages
            )
            if redo_pages:
                logger.info("Suspect OCR text in %s on pages %s", original_name, redo_pages)
                await run_ocr(analysis_path, redo_pages=redo_pages)

            text = await asyncio.to_thread(
                extract_text, analysis_path, max_pages=settings.max_text_pages
            )
            if not text.strip():
                raise RuntimeError(
                    f"No text extractable from {original_name} (even after OCR)."
                )
            preview_bytes = await asyncio.to_thread(generate_preview, analysis_path)

        # 5. Scan current categories
        categories = scan_categories(settings.archive_dir, settings.blacklist)
        logger.info("Found categories: %d", len(categories))

        # 6. LLM analysis (enriched with matching learned rules when available)
        llm_kwargs: dict = {
            "api_key": settings.llm_api_key,
            "model": settings.llm_model,
            "temperature": settings.llm_temperature,
            "max_text_chars": settings.max_text_chars,
        }
        if store is not None:
            relevant_rules = store.select_relevant_rules(text, categories)
            if relevant_rules:
                logger.info(
                    "Applying %d learned rule(s) for %s",
                    len(relevant_rules),
                    original_name,
                )
                llm_kwargs["learned_rules"] = relevant_rules

        metadata = await analyze_with_llm(text, categories, **llm_kwargs)

        # 7. Compute target filename (avoid overwriting existing files in pending/)
        new_filename = build_new_filename(metadata, pdf_path.suffix)

        # 8. Route: auto-file or ask user
        if not metadata.is_new_category:
            # Existing category → validate path and move directly to archive.
            target_cat, target_dir = normalize_category_path(
                metadata.suggested_category,
                settings.archive_dir,
                settings.blacklist,
            )
            dest = move_file(pdf_path, target_dir, new_filename)
            final_name = dest.name if isinstance(dest, Path) else new_filename
            if store is not None:
                if isinstance(preview_bytes, (bytes, bytearray)) and isinstance(dest, Path):
                    store.cache_preview_bytes(dest, bytes(preview_bytes))
                await store.record_activity(
                    filename=final_name,
                    original_filename=original_name,
                    status="auto_filed",
                    category=target_cat,
                    message=f"Auto-filed into {target_cat}",
                    text_excerpt=text[:2000],
                    metadata=metadata,
                )
            await notifier.send_auto_filed(
                final_name, target_cat
            )
            logger.info(
                "Auto-filed: %s → %s",
                final_name,
                target_cat,
            )
        else:
            # New category → rename collision-safely inside pending/, then ask user.
            if pdf_path.name != new_filename:
                pdf_path = move_file(pdf_path, pdf_path.parent, new_filename)
                logger.info("File renamed: %s → %s", original_name, pdf_path.name)
            final_name = pdf_path.name
            pending_decisions[final_name] = metadata
            if store is not None:
                if isinstance(preview_bytes, (bytes, bytearray)):
                    store.cache_preview_bytes(pdf_path, bytes(preview_bytes))
                await store.add_pending(
                    final_name,
                    metadata,
                    original_filename=original_name,
                    text_excerpt=text[:2000],
                )
                await store.record_activity(
                    filename=final_name,
                    original_filename=original_name,
                    status="pending",
                    category=metadata.suggested_category,
                    message=f"Awaiting decision (suggested: {metadata.suggested_category})",
                    text_excerpt=text[:2000],
                    metadata=metadata,
                )
            await notifier.send_decision_request(
                final_name, metadata, preview_bytes
            )
            logger.info(
                "User decision requested for: %s (suggested: %s)",
                final_name,
                metadata.suggested_category,
            )

    except Exception as exc:
        logger.error("Error processing %s: %s", original_name, exc)

        # Move to error directory and create log.
        error_filename = original_name
        try:
            if pdf_path.exists():
                error_file_path = move_file(pdf_path, settings.error_dir, pdf_path.name)
                error_filename = error_file_path.name
                log_path = error_log_path(error_file_path)
                log_path.write_text(f"Error processing {original_name}:\n{exc}", encoding="utf-8")
        except Exception as move_exc:
            logger.error("Could not move file to /error: %s", move_exc)

        if store is not None:
            await store.record_activity(
                filename=error_filename,
                original_filename=original_name,
                status="error",
                message=str(exc),
            )

        await notifier.send_error(original_name, str(exc))
