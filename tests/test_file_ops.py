"""Tests for file system operations."""

import asyncio
import pytest
from pathlib import Path

from src.config import Settings
from src.file_ops import (
    build_new_filename,
    move_file,
    scan_archive_summary,
    scan_categories,
    wait_for_stable_file,
)
from src.models import DocumentMetadata


def test_scan_categories(tmp_path: Path) -> None:
    """Ensure scan_categories finds folders and respects the blacklist."""
    archive = tmp_path / "archive"
    archive.mkdir()

    # Create directories
    (archive / "Finance").mkdir()
    (archive / "Finance" / "Taxes").mkdir()
    (archive / "Health").mkdir()
    
    # Create blacklisted directories
    (archive / ".DS_Store").mkdir()
    (archive / "Health" / "ignore_me").mkdir()
    (archive / "Health" / "ignore_me" / "nested").mkdir()

    blacklist = {".DS_Store", "ignore_me"}
    
    categories = scan_categories(archive, blacklist)
    
    assert categories == [
        "Finance",
        "Finance/Taxes",
        "Health",
    ]
    # Ensure ignore_me and its nested contents are skipped
    assert "Health/ignore_me" not in categories
    assert "Health/ignore_me/nested" not in categories


def test_scan_archive_summary(tmp_path: Path) -> None:
    """Ensure scan_archive_summary collects categories and PDF count in one pass."""
    archive = tmp_path / "archive"
    archive.mkdir()

    (archive / "root.pdf").write_bytes(b"%PDF-1.4 root")
    (archive / "notes.txt").write_text("not a pdf")
    (archive / ".hidden.pdf").write_bytes(b"%PDF-1.4 hidden")

    fin = archive / "Finance"
    fin.mkdir()
    (fin / "bill.PDF").write_bytes(b"%PDF-1.4 bill")
    taxes = fin / "Taxes"
    taxes.mkdir()
    (taxes / "2025.pdf").write_bytes(b"%PDF-1.4 tax")

    ignored = archive / "ignore_me"
    ignored.mkdir()
    (ignored / "skip.pdf").write_bytes(b"%PDF-1.4 skip")
    (archive / ".hidden_dir").mkdir()
    (archive / ".hidden_dir" / "skip2.pdf").write_bytes(b"%PDF-1.4 skip2")

    categories, pdf_count = scan_archive_summary(archive, {".DS_Store", "ignore_me"})
    assert categories == ["Finance", "Finance/Taxes"]
    assert pdf_count == 3


@pytest.mark.asyncio
async def test_wait_for_stable_file(tmp_path: Path) -> None:
    """Ensure wait_for_stable_file works correctly."""
    filepath = tmp_path / "test.txt"
    filepath.write_text("hello")

    # Should stabilise immediately with checks=1 and stable_seconds=0
    is_stable = await wait_for_stable_file(filepath, stable_seconds=0, stable_checks=1)
    assert is_stable is True

    # Should return False if file doesn't exist
    is_stable = await wait_for_stable_file(tmp_path / "missing.txt", 0, 1)
    assert is_stable is False


def test_build_new_filename() -> None:
    """Ensure safe filenames are generated from metadata."""
    metadata = DocumentMetadata(
        year="2024",
        month="05",
        day="31",
        title="My_Special@Doc!",
        suggested_category="Misc",
        is_new_category=False,
        alternative_1="A",
        alternative_2="B",
    )
    # Special chars are replaced by _
    filename = build_new_filename(metadata)
    assert filename == "2024-05-31_My_Special_Doc.pdf"

    # Path separators and traversal in date fields are stripped; empty title falls back
    unsafe_metadata = DocumentMetadata(
        year="../2024/",
        month="05/..",
        day="3/1",
        title="///",
        suggested_category="Misc",
        is_new_category=False,
        alternative_1="A",
        alternative_2="B",
    )
    assert build_new_filename(unsafe_metadata) == "2024-05-31_Document.pdf"


def test_move_file(tmp_path: Path) -> None:
    """Ensure move_file moves the file and handles name collisions."""
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    dest_dir = tmp_path / "dest"
    dest_dir.mkdir()

    src_file = src_dir / "test.pdf"
    src_file.write_text("content")

    # First move
    dest1 = move_file(src_file, dest_dir, "test.pdf")
    assert dest1.name == "test.pdf"
    assert dest1.read_text() == "content"
    assert not src_file.exists()

    # Second move (collision)
    src_file.write_text("new content")
    dest2 = move_file(src_file, dest_dir, "test.pdf")
    assert dest2.name == "test_1.pdf"
    assert dest2.read_text() == "new content"


