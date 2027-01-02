"""FastAPI webhook receiver, REST API, and web frontend host for SmartInboxAI.

Provides:
- ``POST /action`` — ntfy action-button callback (strictly validates ``token``)
- ``GET /health`` — unauthenticated readiness probe
- ``GET /`` and ``/static/*`` — plain HTML/CSS/JS web frontend
- ``/api/*`` — authenticated REST endpoints for decisions, archive browsing,
  correcting wrongly filed documents, learning rule management, error recovery,
  document upload, and inline PDF / JPEG previews.
"""

import asyncio
import io
import json
import logging
import os
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal
from zipfile import BadZipFile, ZipFile

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from src.config import Settings
from src.file_ops import (
    SUPPORTED_EXTENSIONS,
    error_log_path,
    move_file,
    normalize_category_path,
    remove_dir_if_empty,
    resolve_safe_file,
    sanitize_document_filename,
    scan_archive_files,
    scan_archive_summary,
    scan_categories,
    scan_error_files,
)
from src.llm import _build_fallback_rule, synthesize_correction_rule
from src.models import (
    CorrectFileRequest,
    DocumentMetadata,
    ErrorActionRequest,
    ManualRuleRequest,
    PendingDecisionRequest,
)
from src.ocr import extract_text, render_pdf
from src.store import StateStore

logger = logging.getLogger("SmartInboxAI")

_VALID_ACTIONS = frozenset({"create", "alt1", "alt2", "reject"})
_STATIC_DIR = Path(__file__).parent / "static"
_SSE_KEEPALIVE_SECONDS: float = 30.0


def _verify_token(candidate: str | None, expected: str) -> bool:
    if not candidate or not expected:
        return False
    return secrets.compare_digest(candidate, expected)


def _dir_snapshot_token(settings: Settings) -> str:
    """Fast lightweight checksum across working dirs to detect external FS changes."""
    parts: list[str] = []
    for label, d in (
        ("i", settings.inbox_dir),
        ("p", settings.pending_dir),
        ("e", settings.error_dir),
        ("a", settings.archive_dir),
    ):
        try:
            st = d.stat()
            count = sum(1 for _ in d.iterdir())
            parts.append(f"{label}:{st.st_mtime_ns}:{count}")
        except OSError:
            parts.append(f"{label}:0:0")
    return "|".join(parts)


def create_webhook_app(
    settings: Settings,
    pending_decisions: dict[str, DocumentMetadata],
    store: StateStore | None = None,
    stop_event: asyncio.Event | None = None,
) -> FastAPI:
    """Create and return the FastAPI application.

    ``settings``, ``pending_decisions``, and ``store`` are captured by the
    endpoint closures so that no global state is needed.
    """
    state_store = (
        store
        if store is not None
        else StateStore(
            settings.data_dir / "state.json",
            settings.data_dir / "previews",
            pending_decisions=pending_decisions,
        )
    )

    app = FastAPI(
        title="SmartInboxAI",
        docs_url=None,
        redoc_url=None,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # ------------------------------------------------------------------
    # Authentication helper for /api/* routes
    # ------------------------------------------------------------------

    async def require_auth(
        request: Request,
        token: str | None = Query(default=None),
    ) -> str:
        candidate = token
        if not candidate:
            auth_header = request.headers.get("authorization", "")
            if auth_header.lower().startswith("bearer "):
                candidate = auth_header[7:].strip()
        if not candidate:
            candidate = request.headers.get("x-secret-token")

        if not _verify_token(candidate, settings.secret_token):
            logger.warning("Unauthorised API attempt on %s", request.url.path)
            raise HTTPException(status_code=403, detail="Forbidden: invalid or missing token.")
        return candidate  # type: ignore[return-value]

    # ------------------------------------------------------------------
    # Static web frontend
    # ------------------------------------------------------------------

    if _STATIC_DIR.is_dir():
        app.mount(
            "/static",
            StaticFiles(directory=str(_STATIC_DIR)),
            name="static",
        )

    @app.get("/", include_in_schema=False)
    async def serve_index() -> FileResponse:
        index_path = _STATIC_DIR / "index.html"
        if not index_path.is_file():
            raise HTTPException(status_code=404, detail="Frontend assets not found.")
        return FileResponse(index_path)

    # ------------------------------------------------------------------
    # Health check (unauthenticated)
    # ------------------------------------------------------------------

    @app.get("/health")
    async def health() -> dict[str, Any]:
        """Simple health / readiness probe."""
        return {"status": "ok", "pending": len(pending_decisions)}

    # ------------------------------------------------------------------
    # ntfy action callback (strictly validates SECRET_TOKEN query param)
    # ------------------------------------------------------------------

    @app.post("/action")
    async def handle_action(
        token: str | None = Query(default=None, description="Secret token for authorisation"),
        action: str = Query(..., description="Action to perform"),
        file: str = Query(..., description="Filename in /app/pending"),
    ) -> JSONResponse:
        """Process an ntfy action-button callback.

        Flow: validate token → validate action → look up pending
        decision → perform file operation → clean up state.
        """
        # 1. Token validation (missing or invalid → 403 Forbidden)
        if not _verify_token(token, settings.secret_token):
            logger.warning("Unauthorised callback attempt (invalid or missing token).")
            raise HTTPException(status_code=403, detail="⛔ Nicht autorisiert.")

        # 2. Action validation
        if action not in _VALID_ACTIONS:
            raise HTTPException(
                status_code=400, detail=f"Unbekannte Aktion: {action}"
            )

        # 3. Pending-decisions lookup
        if file not in pending_decisions:
            raise HTTPException(
                status_code=404,
                detail=f"Keine ausstehende Entscheidung für {file} gefunden.",
            )

        metadata = pending_decisions[file]
        try:
            pending_file = resolve_safe_file(settings.pending_dir, file)
        except ValueError:
            pending_decisions.pop(file, None)
            raise HTTPException(status_code=400, detail="Ungültiger Dateiname.")

        if not pending_file.exists():
            pending_decisions.pop(file, None)
            raise HTTPException(
                status_code=404,
                detail=f"Datei {file} nicht mehr in /app/pending gefunden.",
            )

        pending_info = state_store.get_pending_info(file) or {}
        text_excerpt = str(pending_info.get("text_excerpt", ""))
        original_filename = str(pending_info.get("original_filename", file))

        # 4. File operation
        try:
            if action == "create":
                target_cat, target_dir = normalize_category_path(
                    metadata.suggested_category,
                    settings.archive_dir,
                    settings.blacklist,
                )
                dest = move_file(pending_file, target_dir, file)
                msg = (
                    f"✅ Ordner erstellt & Datei verschoben nach "
                    f"{target_cat}/{dest.name}"
                )
                await state_store.record_activity(
                    filename=dest.name,
                    original_filename=original_filename,
                    status="filed_by_user",
                    category=target_cat,
                    message=msg,
                    text_excerpt=text_excerpt,
                    metadata=metadata,
                )

            elif action in ("alt1", "alt2"):
                chosen = (
                    metadata.alternative_1 if action == "alt1" else metadata.alternative_2
                )
                target_cat, target_dir = normalize_category_path(
                    chosen,
                    settings.archive_dir,
                    settings.blacklist,
                )
                dest = move_file(pending_file, target_dir, file)
                msg = f"✅ Datei verschoben nach {target_cat}/{dest.name}"
                await state_store.record_activity(
                    filename=dest.name,
                    original_filename=original_filename,
                    status="filed_by_user",
                    category=target_cat,
                    previous_category=metadata.suggested_category,
                    message=msg,
                    text_excerpt=text_excerpt,
                    metadata=metadata,
                )
                # Fast deterministic learning on ntfy callback (no external LLM call).
                if target_cat != metadata.suggested_category:
                    rule_text, keywords = _build_fallback_rule(
                        dest.name,
                        text_excerpt,
                        metadata.suggested_category,
                        target_cat,
                    )
                    await state_store.add_rule(
                        correct_category=target_cat,
                        wrong_category=metadata.suggested_category,
                        rule=rule_text,
                        keywords=keywords,
                        source_filename=dest.name,
                        text_excerpt=text_excerpt,
                    )

            else:  # reject
                move_file(pending_file, settings.error_dir, file)
                msg = f"❌ Datei abgelehnt und nach /app/error verschoben: {file}"
                await state_store.record_activity(
                    filename=file,
                    original_filename=original_filename,
                    status="rejected",
                    category="",
                    message=msg,
                    text_excerpt=text_excerpt,
                    metadata=metadata,
                )

            logger.info("Action '%s' completed for %s", action, file)
            return JSONResponse(content={"message": msg})

        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except Exception as exc:
            logger.error(
                "Error processing action '%s' for %s: %s", action, file, exc
            )
            raise HTTPException(
                status_code=500, detail=f"Fehler bei Verarbeitung: {exc}"
            )
        finally:
            await state_store.pop_pending_info(file)

    # ------------------------------------------------------------------
    # Dashboard & archive REST API
    # ------------------------------------------------------------------

    @app.get("/api/events", dependencies=[Depends(require_auth)])
    async def stream_events(request: Request) -> StreamingResponse:
        """Stream state-change notifications over Server-Sent Events."""
        queue = state_store.subscribe()

        async def event_generator():
            try:
                initial = json.dumps({"version": state_store.version})
                yield f"event: connected\ndata: {initial}\n\n"

                while True:
                    if stop_event is not None and stop_event.is_set():
                        break
                    if await request.is_disconnected():
                        break
                    try:
                        event = await asyncio.wait_for(
                            queue.get(), timeout=_SSE_KEEPALIVE_SECONDS
                        )
                    except asyncio.TimeoutError:
                        # Pure in-memory socket write — zero disk I/O or access logs.
                        yield ": keepalive\n\n"
                        continue

                    if event is None:
                        break
                    yield f"event: update\ndata: {json.dumps(event)}\n\n"
            finally:
                state_store.unsubscribe(queue)

        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @app.get("/api/dashboard", dependencies=[Depends(require_auth)])
    async def get_dashboard() -> dict[str, Any]:
        categories, archive_count = scan_archive_summary(
            settings.archive_dir, settings.blacklist
        )
        category_set = set(categories)

        # Merge in-memory pending_decisions with any orphan documents on disk.
        pending_items: list[dict[str, Any]] = []
        seen_pending: set[str] = set()

        for filename, meta in list(pending_decisions.items()):
            pending_path = settings.pending_dir / filename
            if not pending_path.is_file():
                continue
            seen_pending.add(filename)
            info = state_store.get_pending_info(filename) or {}
            st = pending_path.stat()
            pending_items.append(
                {
                    "filename": filename,
                    "original_filename": info.get("original_filename", filename),
                    "created_at": info.get(
                        "created_at",
                        datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat(),
                    ),
                    "size_bytes": st.st_size,
                    "metadata": meta.model_dump() if meta is not None else None,
                    "suggested_exists": (
                        meta.suggested_category in category_set
                        if meta is not None
                        else False
                    ),
                    "orphan": False,
                }
            )

        if settings.pending_dir.exists():
            for entry in sorted(
                settings.pending_dir.iterdir(),
                key=lambda p: p.stat().st_mtime if p.exists() else 0,
                reverse=True,
            ):
                if (
                    not entry.is_file()
                    or entry.name.startswith((".", "~$"))
                    or entry.suffix.lower() not in SUPPORTED_EXTENSIONS
                    or entry.name in seen_pending
                ):
                    continue
                st = entry.stat()
                pending_items.append(
                    {
                        "filename": entry.name,
                        "original_filename": entry.name,
                        "created_at": datetime.fromtimestamp(
                            st.st_mtime, tz=timezone.utc
                        ).isoformat(),
                        "size_bytes": st.st_size,
                        "metadata": None,
                        "suggested_exists": False,
                        "orphan": True,
                    }
                )

        # Files currently sitting in /inbox (waiting for stability/OCR).
        inbox_files: list[dict[str, Any]] = []
        if settings.inbox_dir.exists():
            for entry in settings.inbox_dir.rglob("*"):
                if (
                    not entry.is_file()
                    or entry.name.startswith((".", "~$"))
                    or entry.suffix.lower() not in SUPPORTED_EXTENSIONS
                ):
                    continue
                try:
                    st = entry.stat()
                    rel = entry.relative_to(settings.inbox_dir).as_posix()
                except OSError:
                    continue
                inbox_files.append(
                    {
                        "filename": entry.name,
                        "rel_path": rel,
                        "size_bytes": st.st_size,
                        "modified_at": datetime.fromtimestamp(
                            st.st_mtime, tz=timezone.utc
                        ).isoformat(),
                    }
                )

        errors = scan_error_files(settings.error_dir)

        recent_activity: list[dict[str, Any]] = []
        for record in state_store.activities[:60]:
            item = record.model_dump()
            # Annotate whether the archived file currently exists so UI can show "Correct Folder".
            can_correct = False
            if record.status in ("auto_filed", "filed_by_user", "corrected"):
                rel = (
                    f"{record.category}/{record.filename}"
                    if record.category
                    else record.filename
                )
                try:
                    target = resolve_safe_file(settings.archive_dir, rel)
                    can_correct = target.is_file()
                except ValueError:
                    can_correct = False
            item["can_correct"] = can_correct
            recent_activity.append(item)

        return {
            "version": f"{state_store.version}|{_dir_snapshot_token(settings)}",
            "store_version": state_store.version,
            "counts": {
                "pending": len(pending_items),
                "inbox": len(inbox_files),
                "archive": archive_count,
                "rules": len(state_store.rules),
                "errors": len(errors),
            },
            "categories": categories,
            "pending": pending_items,
            "inbox_files": inbox_files,
            "recent_activity": recent_activity,
            "errors": errors,
        }

    @app.get("/api/archive", dependencies=[Depends(require_auth)])
    async def list_archive(
        q: str = Query(default=""),
        category: str = Query(default=""),
    ) -> dict[str, Any]:
        categories = scan_categories(settings.archive_dir, settings.blacklist)
        files = scan_archive_files(settings.archive_dir, settings.blacklist)

        if category == "__root__":
            files = [f for f in files if f["category"] == ""]
        elif category:
            norm_prefix = category.replace("\\", "/").strip("/")
            files = [
                f
                for f in files
                if f["category"] == norm_prefix
                or f["category"].startswith(f"{norm_prefix}/")
            ]

        query_lower = q.strip().lower()
        if query_lower:
            files = [
                f
                for f in files
                if query_lower in f["filename"].lower()
                or query_lower in f["category"].lower()
                or query_lower in f["rel_path"].lower()
            ]

        return {
            "categories": categories,
            "files": files,
            "total": len(files),
        }

    # ------------------------------------------------------------------
    # Pending decision resolution from frontend
    # ------------------------------------------------------------------

    @app.post("/api/pending/{filename}/decide", dependencies=[Depends(require_auth)])
    async def decide_pending(
        filename: str,
        payload: PendingDecisionRequest,
    ) -> dict[str, Any]:
        try:
            pending_file = resolve_safe_file(settings.pending_dir, filename)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

        if not pending_file.is_file():
            await state_store.pop_pending_info(filename)
            raise HTTPException(
                status_code=404,
                detail=f"File {filename} was not found in pending.",
            )

        metadata = pending_decisions.get(filename)
        pending_info = state_store.get_pending_info(filename) or {}
        text_excerpt = str(pending_info.get("text_excerpt", ""))
        original_filename = str(pending_info.get("original_filename", filename))

        if payload.action == "reject":
            dest = move_file(pending_file, settings.error_dir, filename)
            await state_store.record_activity(
                filename=dest.name,
                original_filename=original_filename,
                status="rejected",
                category="",
                message=f"Rejected and moved to error folder: {dest.name}",
                text_excerpt=text_excerpt,
                metadata=metadata,
            )
            await state_store.pop_pending_info(filename)
            return {
                "status": "rejected",
                "filename": dest.name,
                "message": f"Moved {dest.name} to Errors.",
            }

        # Determine target category
        if payload.action == "custom":
            raw_target = payload.target_category or ""
        elif metadata is None:
            raise HTTPException(
                status_code=400,
                detail="No AI suggestion available; choose a custom folder.",
            )
        elif payload.action == "create":
            raw_target = metadata.suggested_category
        elif payload.action == "alt1":
            raw_target = metadata.alternative_1
        elif payload.action == "alt2":
            raw_target = metadata.alternative_2
        else:
            raise HTTPException(status_code=400, detail="Unsupported action.")

        try:
            target_cat, target_dir = normalize_category_path(
                raw_target,
                settings.archive_dir,
                settings.blacklist,
            )
            final_filename = (
                sanitize_document_filename(payload.new_filename, pending_file.suffix)
                if payload.new_filename and payload.new_filename.strip()
                else filename
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

        if not text_excerpt:
            try:
                text_excerpt = await asyncio.to_thread(
                    extract_text, pending_file, settings.max_text_pages
                )
            except Exception:
                text_excerpt = ""

        dest = move_file(pending_file, target_dir, final_filename)
        wrong_cat = (
            metadata.suggested_category
            if metadata is not None and metadata.suggested_category != target_cat
            else ""
        )

        learned_rule = None
        if payload.learn and (wrong_cat or payload.user_note.strip()):
            rule_text, keywords = await synthesize_correction_rule(
                dest.name,
                text_excerpt,
                wrong_cat,
                target_cat,
                user_note=payload.user_note,
                api_key=settings.llm_api_key,
                model=settings.llm_model,
            )
            rule_obj = await state_store.add_rule(
                correct_category=target_cat,
                wrong_category=wrong_cat,
                rule=rule_text,
                keywords=keywords,
                source_filename=dest.name,
                user_note=payload.user_note,
                text_excerpt=text_excerpt,
            )
            learned_rule = rule_obj.model_dump()

        await state_store.record_activity(
            filename=dest.name,
            original_filename=original_filename,
            status="filed_by_user",
            category=target_cat,
            previous_category=wrong_cat,
            message=f"Filed into {target_cat}",
            text_excerpt=text_excerpt,
            metadata=metadata,
        )
        await state_store.pop_pending_info(filename)

        return {
            "status": "filed",
            "filename": dest.name,
            "category": target_cat,
            "message": f"Moved {dest.name} to {target_cat}.",
            "learned_rule": learned_rule,
        }

    # ------------------------------------------------------------------
    # Correct wrongly moved archive files (+ self-improvement rule)
    # ------------------------------------------------------------------

    @app.post("/api/archive/correct", dependencies=[Depends(require_auth)])
    async def correct_archive_file(payload: CorrectFileRequest) -> dict[str, Any]:
        try:
            current_cat, current_dir = normalize_category_path(
                payload.current_category,
                settings.archive_dir,
                settings.blacklist,
                allow_empty=True,
            )
            target_cat, target_dir = normalize_category_path(
                payload.target_category,
                settings.archive_dir,
                settings.blacklist,
                allow_empty=False,
            )
            extension = Path(payload.filename).suffix.lower()
            safe_current_name = sanitize_document_filename(
                payload.filename, extension if extension in SUPPORTED_EXTENSIONS else ".pdf"
            )
            # Use raw filename on disk if it contains characters our sanitizer would alter.
            src_path = resolve_safe_file(current_dir, payload.filename.strip())
            if not src_path.is_file():
                src_path = resolve_safe_file(current_dir, safe_current_name)
            final_filename = (
                sanitize_document_filename(payload.new_filename, src_path.suffix)
                if payload.new_filename and payload.new_filename.strip()
                else src_path.name
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

        if not src_path.is_file():
            raise HTTPException(
                status_code=404,
                detail=f"File {payload.filename} not found in archive/{current_cat}.",
            )

        if current_cat == target_cat and src_path.name == final_filename:
            return {
                "status": "unchanged",
                "filename": src_path.name,
                "category": target_cat,
                "message": "No changes needed — file is already at that location.",
                "learned_rule": None,
            }

        # Grab any stored text excerpt before updating activity location.
        text_excerpt = state_store.find_text_excerpt(current_cat, src_path.name)
        if not text_excerpt:
            try:
                text_excerpt = await asyncio.to_thread(
                    extract_text, src_path, settings.max_text_pages
                )
            except Exception:
                text_excerpt = ""

        # Perform the move / rename.
        if current_cat == target_cat:
            dest_path = target_dir / final_filename
            if dest_path.exists():
                dest_path = move_file(src_path, target_dir, final_filename)
            else:
                src_path.rename(dest_path)
        else:
            dest_path = move_file(src_path, target_dir, final_filename)
            if payload.remove_empty_source and current_cat:
                remove_dir_if_empty(current_dir, settings.archive_dir)

        await state_store.update_activity_location(
            current_cat, src_path.name, target_cat, dest_path.name
        )

        # Learn a new rule when the category changed (or user explicitly added a hint).
        learned_rule = None
        category_changed = current_cat != target_cat
        if payload.learn and (category_changed or payload.user_note.strip()):
            rule_text, keywords = await synthesize_correction_rule(
                dest_path.name,
                text_excerpt,
                current_cat,
                target_cat,
                user_note=payload.user_note,
                api_key=settings.llm_api_key,
                model=settings.llm_model,
            )
            rule_obj = await state_store.add_rule(
                correct_category=target_cat,
                wrong_category=current_cat if category_changed else "",
                rule=rule_text,
                keywords=keywords,
                source_filename=dest_path.name,
                user_note=payload.user_note,
                text_excerpt=text_excerpt,
            )
            learned_rule = rule_obj.model_dump()

        msg = (
            f"Moved {dest_path.name} to {target_cat} and saved a learning rule."
            if learned_rule
            else f"Moved {dest_path.name} to {target_cat}."
        )
        await state_store.record_activity(
            filename=dest_path.name,
            original_filename=src_path.name,
            status="corrected",
            category=target_cat,
            previous_category=current_cat,
            message=msg,
            text_excerpt=text_excerpt,
        )

        return {
            "status": "corrected",
            "filename": dest_path.name,
            "category": target_cat,
            "previous_category": current_cat,
            "message": msg,
            "learned_rule": learned_rule,
        }

    # ------------------------------------------------------------------
    # Learning rules CRUD
    # ------------------------------------------------------------------

    @app.get("/api/learning/rules", dependencies=[Depends(require_auth)])
    async def list_rules() -> dict[str, Any]:
        return {
            "rules": [r.model_dump() for r in state_store.rules],
            "total": len(state_store.rules),
        }

    @app.post("/api/learning/rules", dependencies=[Depends(require_auth)])
    async def create_rule(payload: ManualRuleRequest) -> dict[str, Any]:
        try:
            correct_cat, _ = normalize_category_path(
                payload.correct_category,
                settings.archive_dir,
                settings.blacklist,
            )
            wrong_cat = ""
            if payload.wrong_category.strip():
                wrong_cat, _ = normalize_category_path(
                    payload.wrong_category,
                    settings.archive_dir,
                    settings.blacklist,
                )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

        if not payload.rule.strip():
            raise HTTPException(status_code=400, detail="Rule description is required.")

        rule_obj = await state_store.add_rule(
            correct_category=correct_cat,
            wrong_category=wrong_cat,
            rule=payload.rule.strip(),
            keywords=payload.keywords,
            source_filename="",
        )
        return {"rule": rule_obj.model_dump(), "message": "Sorting rule saved."}

    @app.delete("/api/learning/rules/{rule_id}", dependencies=[Depends(require_auth)])
    async def delete_rule(rule_id: str) -> dict[str, Any]:
        deleted = await state_store.delete_rule(rule_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="Rule not found.")
        return {"deleted": True, "id": rule_id}

    # ------------------------------------------------------------------
    # Error recovery actions
    # ------------------------------------------------------------------

    @app.post("/api/errors/action", dependencies=[Depends(require_auth)])
    async def handle_error_action(payload: ErrorActionRequest) -> dict[str, Any]:
        try:
            err_file = resolve_safe_file(settings.error_dir, payload.filename)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

        if not err_file.is_file():
            raise HTTPException(status_code=404, detail="Error file not found.")

        log_path = error_log_path(err_file)

        if payload.action == "retry":
            dest = move_file(err_file, settings.inbox_dir, err_file.name)
            log_path.unlink(missing_ok=True)
            await state_store.record_activity(
                filename=dest.name,
                status="pending",
                message="Returned to inbox for reprocessing.",
            )
            return {"status": "retried", "message": f"Re-queued {dest.name} in Inbox."}

        if payload.action == "move":
            if not payload.target_category:
                raise HTTPException(
                    status_code=400, detail="target_category is required for move."
                )
            try:
                target_cat, target_dir = normalize_category_path(
                    payload.target_category,
                    settings.archive_dir,
                    settings.blacklist,
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc))

            dest = move_file(err_file, target_dir, err_file.name)
            log_path.unlink(missing_ok=True)
            await state_store.record_activity(
                filename=dest.name,
                status="filed_by_user",
                category=target_cat,
                message=f"Manually filed from Errors to {target_cat}.",
            )
            return {
                "status": "moved",
                "category": target_cat,
                "filename": dest.name,
                "message": f"Filed {dest.name} into {target_cat}.",
            }

        # delete
        err_file.unlink(missing_ok=True)
        log_path.unlink(missing_ok=True)
        state_store.notify_change("error_deleted")
        return {"status": "deleted", "message": f"Deleted {err_file.name}."}

    # ------------------------------------------------------------------
    # Raw binary document upload (no python-multipart dependency required)
    # ------------------------------------------------------------------

    @app.post("/api/inbox/upload", dependencies=[Depends(require_auth)])
    async def upload_document(
        request: Request,
        filename: str = Query(..., description="Original document filename"),
    ) -> dict[str, Any]:
        try:
            extension = Path(filename.strip()).suffix.lower() or ".pdf"
            safe_name = sanitize_document_filename(filename, extension)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

        body = await request.body()
        if not body:
            raise HTTPException(status_code=400, detail="Uploaded file is empty.")
        if extension == ".pdf" and not body.startswith(b"%PDF-"):
            raise HTTPException(
                status_code=400, detail="Only valid PDF files are supported."
            )
        if extension == ".docx":
            try:
                with ZipFile(io.BytesIO(body)) as package:
                    if not {"[Content_Types].xml", "word/document.xml"}.issubset(package.namelist()):
                        raise BadZipFile("Missing Word document parts")
            except BadZipFile:
                raise HTTPException(status_code=400, detail="Invalid DOCX file.")

        settings.inbox_dir.mkdir(parents=True, exist_ok=True)
        dest = settings.inbox_dir / safe_name
        counter = 1
        while dest.exists():
            stem = Path(safe_name).stem
            dest = settings.inbox_dir / f"{stem}_{counter}{extension}"
            counter += 1

        tmp_path = dest.with_suffix(extension + ".uploading")
        tmp_path.write_bytes(body)
        os.replace(str(tmp_path), str(dest))
        state_store.notify_change("inbox")

        return {
            "status": "uploaded",
            "filename": dest.name,
            "size_bytes": len(body),
            "message": f"Uploaded {dest.name} to Inbox.",
        }

    # ------------------------------------------------------------------
    # Preview JPEG & inline PDF streaming
    # ------------------------------------------------------------------

    def _resolve_source_file(
        source: Literal["pending", "archive", "error"],
        path: str,
    ) -> Path:
        base_map = {
            "pending": settings.pending_dir,
            "archive": settings.archive_dir,
            "error": settings.error_dir,
        }
        base_dir = base_map[source]
        try:
            resolved = resolve_safe_file(base_dir, path)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        if not resolved.is_file():
            raise HTTPException(status_code=404, detail="File not found.")
        return resolved

    @app.get("/api/files/preview", dependencies=[Depends(require_auth)])
    async def get_file_preview(
        source: Literal["pending", "archive", "error"] = Query(...),
        path: str = Query(...),
    ) -> Response:
        pdf_path = _resolve_source_file(source, path)
        jpeg_bytes = await state_store.get_or_create_preview(pdf_path)
        if not jpeg_bytes:
            raise HTTPException(status_code=404, detail="Preview unavailable.")
        return Response(content=jpeg_bytes, media_type="image/jpeg")

    @app.get("/api/files/pdf", dependencies=[Depends(require_auth)])
    async def get_file_pdf(
        source: Literal["pending", "archive", "error"] = Query(...),
        path: str = Query(...),
    ) -> Response:
        pdf_path = _resolve_source_file(source, path)
        if pdf_path.suffix.lower() == ".docx":
            try:
                content = await asyncio.to_thread(render_pdf, pdf_path)
            except Exception as exc:
                logger.warning("Cannot render %s: %s", pdf_path.name, exc)
                raise HTTPException(status_code=404, detail="Preview unavailable.")
            return Response(content=content, media_type="application/pdf")
        return FileResponse(
            pdf_path,
            media_type="application/pdf",
            headers={"Content-Disposition": f'inline; filename="{pdf_path.name}"'},
        )

    @app.get("/api/files/download", dependencies=[Depends(require_auth)])
    async def download_document(
        source: Literal["pending", "archive", "error"] = Query(...),
        path: str = Query(...),
    ) -> FileResponse:
        document = _resolve_source_file(source, path)
        if document.suffix.lower() not in SUPPORTED_EXTENSIONS:
            raise HTTPException(status_code=404, detail="Document not found.")
        return FileResponse(document, filename=document.name)

    return app
