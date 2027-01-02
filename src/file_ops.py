"""File-system operations for SmartInboxAI.

All functions accept their configuration as parameters so they can be
tested in isolation with ``tmp_path`` fixtures.
"""

import asyncio
import logging
import os
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path

from src.formats import SUPPORTED_EXTENSIONS
from src.models import DocumentMetadata

logger = logging.getLogger("SmartInboxAI")


def scan_categories(
    archive_path: Path,
    blacklist: set[str] | frozenset[str],
) -> list[str]:
    """Return sorted subfolder paths relative to *archive_path*.

    Blacklisted directory names are pruned in-place so their entire
    subtree is skipped.
    """
    categories: list[str] = []
    if not archive_path.exists():
        return categories

    for dirpath, dirnames, _ in os.walk(archive_path):
        # In-place filter — prevents os.walk from descending.
        dirnames[:] = [
            d for d in dirnames if d not in blacklist and not d.startswith(".")
        ]

        rel = os.path.relpath(dirpath, archive_path)
        if rel != ".":
            categories.append(Path(rel).as_posix())

    categories.sort()
    return categories


def scan_archive_summary(
    archive_path: Path,
    blacklist: set[str] | frozenset[str],
) -> tuple[list[str], int]:
    """Return sorted relative categories and total document count in a single walk.

    Avoids per-file ``stat()`` calls and skips blacklisted/hidden subtrees.
    """
    categories: list[str] = []
    document_count = 0
    if not archive_path.exists():
        return categories, document_count

    for dirpath, dirnames, filenames in os.walk(archive_path):
        dirnames[:] = [
            d for d in dirnames if d not in blacklist and not d.startswith(".")
        ]

        rel = os.path.relpath(dirpath, archive_path)
        if rel != ".":
            categories.append(Path(rel).as_posix())

        for fname in filenames:
            if not fname.startswith((".", "~$")) and Path(fname).suffix.lower() in SUPPORTED_EXTENSIONS:
                document_count += 1

    categories.sort()
    return categories, document_count


def normalize_category_path(
    category: str,
    archive_dir: Path,
    blacklist: set[str] | frozenset[str],
    *,
    allow_empty: bool = False,
) -> tuple[str, Path]:
    """Validate and normalise a relative category path within *archive_dir*.

    Raises :class:`ValueError` on traversal attempts, hidden segments,
    null bytes, or blacklisted directory names.
    """
    if "\x00" in category:
        raise ValueError("Invalid category path: null byte is not allowed.")

    raw = category.replace("\\", "/").strip()
    raw = re.sub(r"/+", "/", raw).strip("/")

    archive_root = archive_dir.resolve()
    if not raw:
        if allow_empty:
            return "", archive_root
        raise ValueError("Category path must not be empty.")

    parts: list[str] = []
    for part in raw.split("/"):
        cleaned = part.strip()
        if not cleaned or cleaned in (".", ".."):
            raise ValueError(f"Invalid category segment: {part!r}")
        if cleaned.startswith("."):
            raise ValueError(f"Hidden folder segments are not allowed: {part!r}")
        if cleaned in blacklist:
            raise ValueError(f"Category segment is blacklisted: {part!r}")
        parts.append(cleaned)

    rel = "/".join(parts)
    resolved = (archive_root / rel).resolve()
    if not resolved.is_relative_to(archive_root) or resolved == archive_root:
        raise ValueError("Category path escapes the archive directory.")

    return rel, resolved


def sanitize_document_filename(filename: str, extension: str = ".pdf") -> str:
    """Validate a filename and retain the expected document format."""
    extension = extension.lower()
    if extension not in SUPPORTED_EXTENSIONS:
        raise ValueError("Unsupported document format.")

    if "\x00" in filename:
        raise ValueError("Invalid filename: null byte is not allowed.")

    name = filename.strip()
    if not name or "/" in name or "\\" in name:
        raise ValueError("Filename must be a single name without path separators.")

    suffix = Path(name).suffix.lower()
    if suffix in SUPPORTED_EXTENSIONS:
        if suffix != extension:
            raise ValueError("Renaming cannot change the document format.")
        stem = name[:-len(suffix)]
    else:
        stem = name

    stem = stem.strip()
    # Keep Unicode word characters, spaces, hyphens, underscores, and dots.
    cleaned_chars = [
        ch if (ch.isalnum() or ch in ("_", "-", " ", ".")) else "_"
        for ch in stem
    ]
    cleaned = "".join(cleaned_chars)
    cleaned = re.sub(r"\.{2,}", ".", cleaned)
    cleaned = re.sub(r"\s+", "_", cleaned).strip(" ._")

    if not cleaned:
        raise ValueError("Filename must contain at least one valid character.")

    return f"{cleaned}{extension}"


def sanitize_pdf_filename(filename: str) -> str:
    """Validate and sanitise a single PDF filename."""
    return sanitize_document_filename(filename)


def resolve_safe_file(base_dir: Path, rel_path: str) -> Path:
    """Resolve *rel_path* strictly inside *base_dir*, rejecting escapes."""
    if "\x00" in rel_path:
        raise ValueError("Invalid file path: null byte is not allowed.")

    cleaned = rel_path.replace("\\", "/").strip().lstrip("/")
    if not cleaned:
        raise ValueError("File path must not be empty.")

    base_root = base_dir.resolve()
    resolved = (base_root / cleaned).resolve()
    if not resolved.is_relative_to(base_root) or resolved == base_root:
        raise ValueError("File path escapes the allowed directory.")
    return resolved


def scan_archive_files(
    archive_path: Path,
    blacklist: set[str] | frozenset[str],
) -> list[dict]:
    """List supported documents under *archive_path*, newest first."""
    results: list[dict] = []
    if not archive_path.exists():
        return results

    archive_root = archive_path.resolve()
    for dirpath, dirnames, filenames in os.walk(archive_root):
        dirnames[:] = [
            d for d in dirnames if d not in blacklist and not d.startswith(".")
        ]
        rel_dir = os.path.relpath(dirpath, archive_root)
        category = "" if rel_dir == "." else Path(rel_dir).as_posix()

        for fname in filenames:
            if fname.startswith((".", "~$")) or Path(fname).suffix.lower() not in SUPPORTED_EXTENSIONS:
                continue
            full_path = Path(dirpath) / fname
            try:
                stat = full_path.stat()
            except OSError:
                continue
            rel_path = f"{category}/{fname}" if category else fname
            modified_at = datetime.fromtimestamp(
                stat.st_mtime, tz=timezone.utc
            ).isoformat()
            results.append(
                {
                    "filename": fname,
                    "category": category,
                    "rel_path": rel_path,
                    "size_bytes": stat.st_size,
                    "modified_at": modified_at,
                    "mtime": stat.st_mtime,
                }
            )

    results.sort(key=lambda item: item["mtime"], reverse=True)
    return results


def error_log_path(document_path: Path) -> Path:
    """Use separate logs for documents with the same stem and different formats."""
    if document_path.suffix.lower() == ".pdf":
        return document_path.with_suffix(".log")
    return document_path.with_suffix(document_path.suffix + ".log")


def scan_error_files(error_path: Path) -> list[dict]:
    """List supported documents in *error_path* with sibling log details."""
    results: list[dict] = []
    if not error_path.exists():
        return results

    for entry in error_path.iterdir():
        if not entry.is_file() or entry.name.startswith("."):
            continue
        if entry.suffix.lower() not in SUPPORTED_EXTENSIONS:
            continue
        try:
            stat = entry.stat()
        except OSError:
            continue

        log_path = error_log_path(entry)
        error_message = ""
        if log_path.is_file():
            try:
                error_message = log_path.read_text(
                    encoding="utf-8", errors="replace"
                )[:4096].strip()
            except OSError:
                pass

        modified_at = datetime.fromtimestamp(
            stat.st_mtime, tz=timezone.utc
        ).isoformat()
        results.append(
            {
                "filename": entry.name,
                "size_bytes": stat.st_size,
                "modified_at": modified_at,
                "mtime": stat.st_mtime,
                "error_message": error_message,
            }
        )

    results.sort(key=lambda item: item["mtime"], reverse=True)
    return results


def remove_dir_if_empty(target_dir: Path, archive_dir: Path) -> bool:
    """Remove *target_dir* only if it is a strict subdir of *archive_dir* and empty.

    Ignores macOS ``.DS_Store`` metadata files.
    """
    archive_root = archive_dir.resolve()
    resolved = target_dir.resolve()
    if not resolved.is_relative_to(archive_root) or resolved == archive_root:
        return False
    if not resolved.is_dir():
        return False

    try:
        entries = list(resolved.iterdir())
        if all(e.name == ".DS_Store" and e.is_file() for e in entries):
            for e in entries:
                e.unlink(missing_ok=True)
            resolved.rmdir()
            logger.info("Removed empty source folder: %s", resolved)
            return True
    except OSError as exc:
        logger.warning("Could not remove empty directory %s: %s", resolved, exc)
    return False


async def wait_for_stable_file(
    filepath: Path,
    stable_seconds: int = 3,
    stable_checks: int = 3,
) -> bool:
    """Poll file size and return ``True`` once it is constant.

    Returns ``False`` if the file disappears or never stabilises within
    ~30 iterations.
    """
    last_size = -1
    stable_count = 0

    for _ in range(30):  # Max ~90 s at 3 s intervals.
        if not filepath.exists():
            return False

        current_size = filepath.stat().st_size
        if current_size == last_size and current_size > 0:
            stable_count += 1
            if stable_count >= stable_checks:
                return True
        else:
            stable_count = 0

        last_size = current_size
        await asyncio.sleep(stable_seconds)

    logger.warning("File %s did not stabilise within time limit.", filepath)
    return False


def build_new_filename(metadata: DocumentMetadata, extension: str = ".pdf") -> str:
    """Build a dated filename from *metadata* with the document's extension."""
    def _clean_part(value: str) -> str:
        return "".join(c for c in value if c.isalnum())

    year = _clean_part(metadata.year) or "0000"
    month = _clean_part(metadata.month) or "00"
    day = _clean_part(metadata.day) or "00"
    safe_title = "".join(
        c if c.isalnum() or c == "_" else "_" for c in metadata.title
    ).strip("_") or "Document"
    return f"{year}-{month}-{day}_{safe_title}{extension.lower()}"


def move_file(src: Path, dest_dir: Path, filename: str) -> Path:
    """Move *src* into *dest_dir* / *filename*, handling name collisions."""
    try:
        orig_stat = src.stat()
    except OSError:
        orig_stat = None

    paths_to_chmod = []
    curr = dest_dir
    while not curr.exists() and curr != curr.parent:
        paths_to_chmod.append(curr)
        curr = curr.parent

    dest_dir.mkdir(parents=True, exist_ok=True)

    for p in paths_to_chmod:
        try:
            p.chmod(0o777)
        except OSError:
            pass

    dest = dest_dir / filename

    stem, suffix = dest.stem, dest.suffix
    counter = 1
    while dest.exists():
        dest = dest_dir / f"{stem}_{counter}{suffix}"
        counter += 1

    shutil.move(str(src), str(dest))

    if orig_stat is not None:
        try:
            os.chmod(dest, orig_stat.st_mode)
            os.chown(dest, orig_stat.st_uid, orig_stat.st_gid)
        except OSError as e:
            logger.warning("Failed to restore permissions/owner for %s: %s", dest, e)

    logger.info("File moved: %s → %s", src.name, dest)
    return dest


