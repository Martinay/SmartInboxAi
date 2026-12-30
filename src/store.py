"""Persistent JSON state store and learning memory for SmartInboxAI.

Stores pending decision metadata, recent activity history, learned
correction rules, and cached JPEG page-1 previews in ``settings.data_dir``
using atomic writes (temp file + ``os.replace``) so state survives
container restarts without external database dependencies.
"""

import asyncio
import hashlib
import json
import logging
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from src.models import ActivityRecord, CorrectionRule, DocumentMetadata
from src.ocr import generate_preview

logger = logging.getLogger("SmartInboxAI")

_MAX_ACTIVITIES = 500
_MAX_RULES = 500
_TOKEN_RE = re.compile(r"[a-z0-9äöüß]{3,}")

_STOPWORDS = frozenset(
    {
        "der", "die", "das", "und", "oder", "für", "von", "mit", "bei", "aus",
        "auf", "nach", "über", "unter", "durch", "wie", "was", "wer", "ein",
        "eine", "einer", "einem", "einen", "eines", "ist", "sind", "war",
        "wird", "werden", "hat", "haben", "nicht", "auch", "noch", "nur",
        "schon", "mehr", "sehr", "zur", "zum", "vom", "beim", "im", "in",
        "an", "am", "zu", "als", "bis", "seit", "vor", "nach", "alle",
        "dies", "diese", "dieser", "dieses", "diesem", "diesen", "ihr", "ihre",
        "ihren", "ihrem", "wir", "sie", "ich", "man", "bitte", "vielen", "dank",
        "sehr", "geehrte", "herr", "frau", "datum", "seite", "nr", "eur",
        "the", "and", "for", "with", "from", "this", "that", "your", "our",
        "have", "has", "was", "were", "are", "not", "but", "you", "all",
        "can", "will", "about", "into", "more", "per", "page", "date", "pdf",
    }
)


def _utc_now_iso() -> str:
    return datetime.now(tz=timezone.utc).isoformat()


def _extract_tokens(text: str) -> set[str]:
    return {
        tok
        for tok in _TOKEN_RE.findall(text.lower())
        if tok not in _STOPWORDS
    }


def _normalise_keywords(keywords: list[str]) -> list[str]:
    seen: set[str] = set()
    cleaned: list[str] = []
    for kw in keywords:
        val = kw.strip().lower()
        if len(val) < 2 or val in seen:
            continue
        seen.add(val)
        cleaned.append(val)
    return cleaned[:12]


class StateStore:
    """Atomic JSON-backed state store for activity, pending state, and rules."""

    def __init__(
        self,
        state_path: Path,
        previews_dir: Path,
        pending_decisions: dict[str, DocumentMetadata] | None = None,
    ) -> None:
        self._state_path = state_path
        self._previews_dir = previews_dir
        self._lock = asyncio.Lock()

        self.pending_decisions: dict[str, DocumentMetadata] = (
            pending_decisions if pending_decisions is not None else {}
        )
        self.version: int = 1
        self.pending_meta: dict[str, dict[str, Any]] = {}
        self.activities: list[ActivityRecord] = []
        self.rules: list[CorrectionRule] = []
        self._subscribers: set[asyncio.Queue[dict[str, Any] | None]] = set()
        self._closed: bool = False

        self._load_sync()

    # ------------------------------------------------------------------
    # In-memory change notifications (SSE pub/sub)
    # ------------------------------------------------------------------

    def _publish(self, event: dict[str, Any] | None) -> None:
        for q in list(self._subscribers):
            try:
                q.put_nowait(event)
            except asyncio.QueueFull:
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
                try:
                    q.put_nowait(event)
                except asyncio.QueueFull:
                    pass

    def subscribe(self) -> asyncio.Queue[dict[str, Any] | None]:
        """Subscribe to state-change events for SSE streaming."""
        q: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(maxsize=32)
        if self._closed:
            q.put_nowait(None)
            return q
        self._subscribers.add(q)
        return q

    def unsubscribe(self, queue: asyncio.Queue[dict[str, Any] | None]) -> None:
        """Remove a subscriber queue."""
        self._subscribers.discard(queue)

    def notify_change(self, reason: str = "update") -> int:
        """Bump the in-memory version and notify subscribers without disk I/O."""
        self.version += 1
        self._publish({"version": self.version, "reason": reason})
        return self.version

    def close_subscribers(self) -> None:
        """Signal all active SSE subscribers to terminate cleanly."""
        self._closed = True
        self._publish(None)

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------

    def _load_sync(self) -> None:
        if not self._state_path.exists():
            return
        try:
            raw = json.loads(self._state_path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("Failed to load state file %s: %s", self._state_path, exc)
            return

        if not isinstance(raw, dict):
            return

        self.version = int(raw.get("version", 1))
        loaded_pending = raw.get("pending_meta", {})
        if isinstance(loaded_pending, dict):
            self.pending_meta = loaded_pending

        loaded_activities = raw.get("activities", [])
        if isinstance(loaded_activities, list):
            parsed_activities: list[ActivityRecord] = []
            for item in loaded_activities:
                try:
                    parsed_activities.append(ActivityRecord(**item))
                except Exception:
                    continue
            self.activities = parsed_activities[:_MAX_ACTIVITIES]

        loaded_rules = raw.get("rules", [])
        if isinstance(loaded_rules, list):
            parsed_rules: list[CorrectionRule] = []
            for item in loaded_rules:
                try:
                    parsed_rules.append(CorrectionRule(**item))
                except Exception:
                    continue
            self.rules = parsed_rules[:_MAX_RULES]

    def _save_sync(self) -> None:
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": self.version,
            "pending_meta": self.pending_meta,
            "activities": [a.model_dump() for a in self.activities[:_MAX_ACTIVITIES]],
            "rules": [r.model_dump() for r in self.rules[:_MAX_RULES]],
        }
        tmp_path = self._state_path.with_suffix(".json.tmp")
        tmp_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(str(tmp_path), str(self._state_path))

    def _bump_and_save_sync(self, reason: str = "state") -> None:
        self.version += 1
        self._save_sync()
        self._publish({"version": self.version, "reason": reason})

    # ------------------------------------------------------------------
    # Startup restoration
    # ------------------------------------------------------------------

    def restore_persisted_pending(self, pending_dir: Path) -> int:
        """Restore persisted pending decisions for files still on disk.

        Called explicitly on application startup (never inside ``__init__``
        so unit tests with in-memory/mocked ``pending_decisions`` remain
        untouched).
        """
        restored = 0
        stale_keys: list[str] = []

        for filename, info in list(self.pending_meta.items()):
            file_path = pending_dir / filename
            if not file_path.is_file():
                stale_keys.append(filename)
                continue
            meta_raw = info.get("metadata")
            if isinstance(meta_raw, dict):
                try:
                    self.pending_decisions[filename] = DocumentMetadata(**meta_raw)
                    restored += 1
                except Exception:
                    stale_keys.append(filename)

        if stale_keys:
            for key in stale_keys:
                self.pending_meta.pop(key, None)
            self._bump_and_save_sync("pending")

        return restored

    # ------------------------------------------------------------------
    # Pending decisions
    # ------------------------------------------------------------------

    async def add_pending(
        self,
        filename: str,
        metadata: DocumentMetadata,
        *,
        original_filename: str = "",
        text_excerpt: str = "",
    ) -> None:
        async with self._lock:
            self.pending_decisions[filename] = metadata
            self.pending_meta[filename] = {
                "metadata": metadata.model_dump(),
                "original_filename": original_filename or filename,
                "text_excerpt": text_excerpt[:2000],
                "created_at": _utc_now_iso(),
            }
            self._bump_and_save_sync("pending")

    async def pop_pending_info(self, filename: str) -> dict[str, Any] | None:
        async with self._lock:
            self.pending_decisions.pop(filename, None)
            info = self.pending_meta.pop(filename, None)
            self._bump_and_save_sync("pending")
            return info

    def get_pending_info(self, filename: str) -> dict[str, Any] | None:
        return self.pending_meta.get(filename)

    # ------------------------------------------------------------------
    # Activity log
    # ------------------------------------------------------------------

    async def record_activity(
        self,
        *,
        filename: str,
        status: Literal[
            "auto_filed",
            "pending",
            "filed_by_user",
            "corrected",
            "rejected",
            "error",
        ],
        category: str = "",
        previous_category: str = "",
        original_filename: str = "",
        message: str = "",
        text_excerpt: str = "",
        metadata: DocumentMetadata | None = None,
    ) -> ActivityRecord:
        record = ActivityRecord(
            id=uuid.uuid4().hex[:12],
            timestamp=_utc_now_iso(),
            filename=filename,
            original_filename=original_filename or filename,
            status=status,
            category=category,
            previous_category=previous_category,
            message=message,
            text_excerpt=text_excerpt[:2000],
            metadata=metadata,
        )
        async with self._lock:
            self.activities.insert(0, record)
            if len(self.activities) > _MAX_ACTIVITIES:
                self.activities = self.activities[:_MAX_ACTIVITIES]
            self._bump_and_save_sync("activity")
        return record

    async def update_activity_location(
        self,
        old_category: str,
        old_filename: str,
        new_category: str,
        new_filename: str,
    ) -> str:
        """Update matching activity records after a move/rename.

        Returns any stored ``text_excerpt`` found for the moved document.
        """
        found_excerpt = ""
        changed = False
        async with self._lock:
            for item in self.activities:
                if (
                    item.filename == old_filename
                    and item.category == old_category
                    and item.status in ("auto_filed", "filed_by_user", "corrected")
                ):
                    if item.text_excerpt and not found_excerpt:
                        found_excerpt = item.text_excerpt
                    item.previous_category = old_category
                    item.category = new_category
                    item.filename = new_filename
                    changed = True
            if changed:
                self._bump_and_save_sync("archive")
        return found_excerpt

    def find_text_excerpt(self, category: str, filename: str) -> str:
        """Look up the most recent stored text excerpt for a file."""
        for item in self.activities:
            if (
                item.filename == filename
                and (not category or item.category == category)
                and item.text_excerpt
            ):
                return item.text_excerpt
        info = self.pending_meta.get(filename)
        if info and info.get("text_excerpt"):
            return str(info["text_excerpt"])
        return ""

    # ------------------------------------------------------------------
    # Learning rules
    # ------------------------------------------------------------------

    async def add_rule(
        self,
        *,
        correct_category: str,
        rule: str,
        wrong_category: str = "",
        keywords: list[str] | None = None,
        source_filename: str = "",
        user_note: str = "",
        text_excerpt: str = "",
    ) -> CorrectionRule:
        clean_rule = rule.strip()
        clean_keywords = _normalise_keywords(keywords or [])
        now = _utc_now_iso()

        async with self._lock:
            # Deduplicate identical (wrong, correct, rule) entries.
            for idx, existing in enumerate(self.rules):
                if (
                    existing.correct_category.lower() == correct_category.lower()
                    and existing.wrong_category.lower() == wrong_category.lower()
                    and existing.rule.lower() == clean_rule.lower()
                ):
                    merged_kw = _normalise_keywords(
                        [*existing.keywords, *clean_keywords]
                    )
                    updated = existing.model_copy(
                        update={
                            "created_at": now,
                            "keywords": merged_kw,
                            "user_note": user_note or existing.user_note,
                            "source_filename": source_filename or existing.source_filename,
                            "text_excerpt": text_excerpt[:1000] or existing.text_excerpt,
                        }
                    )
                    self.rules.pop(idx)
                    self.rules.insert(0, updated)
                    self._bump_and_save_sync("rules")
                    return updated

            new_rule = CorrectionRule(
                id=uuid.uuid4().hex[:12],
                created_at=now,
                source_filename=source_filename,
                wrong_category=wrong_category,
                correct_category=correct_category,
                rule=clean_rule,
                keywords=clean_keywords,
                user_note=user_note.strip(),
                text_excerpt=text_excerpt[:1000],
            )
            self.rules.insert(0, new_rule)
            if len(self.rules) > _MAX_RULES:
                self.rules = self.rules[:_MAX_RULES]
            self._bump_and_save_sync("rules")
            return new_rule

    async def delete_rule(self, rule_id: str) -> bool:
        async with self._lock:
            before = len(self.rules)
            self.rules = [r for r in self.rules if r.id != rule_id]
            if len(self.rules) < before:
                self._bump_and_save_sync("rules")
                return True
            return False

    def select_relevant_rules(
        self,
        text: str,
        categories: list[str],
        limit: int = 10,
    ) -> list[CorrectionRule]:
        """Rank and select the most relevant learned rules for a document."""
        if not self.rules:
            return []

        lower_text = text.lower()
        doc_tokens = _extract_tokens(text)
        category_set = set(categories)

        scored: list[tuple[float, int, CorrectionRule]] = []
        for idx, rule in enumerate(self.rules):
            score = 0.0
            for kw in rule.keywords:
                kw_lower = kw.lower()
                if kw_lower in lower_text:
                    score += 4.0

            ref_text = " ".join(
                part for part in (rule.rule, rule.user_note, rule.text_excerpt) if part
            )
            ref_tokens = _extract_tokens(ref_text)
            overlap = doc_tokens & ref_tokens
            if overlap:
                score += min(len(overlap), 6) * 1.5

            if score > 0 and rule.correct_category in category_set:
                score += 2.0

            scored.append((score, -idx, rule))

        scored.sort(key=lambda item: (item[0], item[1]), reverse=True)

        selected: list[CorrectionRule] = []
        selected_ids: set[str] = set()

        for score, _, rule in scored:
            if score > 0 and len(selected) < limit:
                selected.append(rule)
                selected_ids.add(rule.id)

        # Backfill up to 4 recent/manual rules so global preferences always apply.
        backfill_cap = min(limit, max(len(selected), 4))
        if len(selected) < backfill_cap:
            # Prefer manual rules (no source_filename) first, then recency.
            candidates = sorted(
                (r for r in self.rules if r.id not in selected_ids),
                key=lambda r: (0 if not r.source_filename else 1),
            )
            for rule in candidates:
                if len(selected) >= backfill_cap:
                    break
                selected.append(rule)
                selected_ids.add(rule.id)

        return selected

    # ------------------------------------------------------------------
    # Preview cache
    # ------------------------------------------------------------------

    def _preview_cache_path(self, pdf_path: Path) -> Path | None:
        try:
            stat = pdf_path.stat()
        except OSError:
            return None
        key_raw = f"{pdf_path.resolve()}:{stat.st_size}:{stat.st_mtime_ns}"
        digest = hashlib.sha256(key_raw.encode("utf-8")).hexdigest()[:32]
        return self._previews_dir / f"{digest}.jpg"

    def cache_preview_bytes(self, pdf_path: Path, jpeg_bytes: bytes) -> None:
        if not jpeg_bytes:
            return
        cache_path = self._preview_cache_path(pdf_path)
        if cache_path is None:
            return
        try:
            self._previews_dir.mkdir(parents=True, exist_ok=True)
            tmp_path = cache_path.with_suffix(".jpg.tmp")
            tmp_path.write_bytes(jpeg_bytes)
            os.replace(str(tmp_path), str(cache_path))
        except OSError as exc:
            logger.debug("Could not cache preview for %s: %s", pdf_path.name, exc)

    async def get_or_create_preview(self, pdf_path: Path) -> bytes | None:
        if not pdf_path.is_file():
            return None
        cache_path = self._preview_cache_path(pdf_path)
        if cache_path is not None and cache_path.is_file():
            try:
                return cache_path.read_bytes()
            except OSError:
                pass

        try:
            jpeg_bytes = await asyncio.to_thread(generate_preview, pdf_path)
        except Exception as exc:
            logger.debug("Preview generation unavailable for %s: %s", pdf_path.name, exc)
            return None

        if jpeg_bytes:
            self.cache_preview_bytes(pdf_path, jpeg_bytes)
            return jpeg_bytes
        return None
