"""Tests for the processing pipeline."""

import pytest
import shutil
from pathlib import Path
from unittest.mock import AsyncMock, patch

from src.models import DocumentMetadata
from src.formats import is_valid_upload
from src.ocr import extract_text, generate_preview, render_pdf
from src.pipeline import process_file
from src.notifier import NtfyNotifier


@pytest.fixture
def mock_metadata() -> DocumentMetadata:
    return DocumentMetadata(
        year="2024",
        month="01",
        day="01",
        title="Test",
        suggested_category="Finance",
        is_new_category=False,
        alternative_1="Alt1",
        alternative_2="Alt2",
    )


@pytest.fixture
def mock_notifier(mock_settings) -> NtfyNotifier:
    """NtfyNotifier with all send methods mocked."""
    notifier = NtfyNotifier(mock_settings)
    notifier.send_auto_filed = AsyncMock()
    notifier.send_decision_request = AsyncMock()
    notifier.send_error = AsyncMock()
    return notifier


@pytest.mark.asyncio
@patch("src.pipeline.wait_for_stable_file", return_value=True)
@patch("src.pipeline.has_text", return_value=True)
@patch("src.pipeline.extract_text", return_value="Some text")
@patch("src.pipeline.generate_preview")
@patch("src.pipeline.scan_categories", return_value=[])
@patch("src.pipeline.analyze_with_llm")
async def test_process_file_existing_category(
    mock_llm, mock_scan, mock_preview, mock_extract, mock_has_text, mock_wait,
    mock_settings, mock_notifier, mock_metadata, tmp_path
):
    """Ensure process_file handles existing categories correctly."""
    mock_llm.return_value = mock_metadata

    # Setup test file
    pdf_path = tmp_path / "inbox" / "original.pdf"
    pdf_path.write_text("pdf content")

    # Fake preview
    mock_preview.return_value = tmp_path / "inbox" / "original.jpg"
    (tmp_path / "inbox" / "original.jpg").write_text("img")

    pending_decisions = {}

    await process_file(pdf_path, mock_settings, mock_notifier, pending_decisions)

    # 1. File was renamed and moved to archive/Finance
    dest_path = tmp_path / "archive" / "Finance" / "2024-01-01_Test.pdf"
    assert dest_path.exists()

    # 2. Original is gone
    assert not pdf_path.exists()

    # 3. Notification sent
    mock_notifier.send_auto_filed.assert_called_once_with("2024-01-01_Test.pdf", "Finance")


async def test_process_file_retries_garbled_ocr_before_analysis(
    mock_settings, mock_notifier, mock_metadata,
):
    source = mock_settings.inbox_dir / "scan.pdf"
    source.write_bytes(b"%PDF-scan")
    with (
        patch("src.pipeline.has_text", return_value=True),
        patch("src.pipeline.suspect_ocr_pages", return_value=[1]),
        patch("src.pipeline.run_ocr", new_callable=AsyncMock) as ocr,
        patch("src.pipeline.extract_text", return_value="Antrag auf Exmatrikulation") as extract,
        patch("src.pipeline.generate_preview", return_value=b"jpeg"),
        patch("src.pipeline.analyze_with_llm", return_value=mock_metadata) as llm,
    ):
        await process_file(source, mock_settings, mock_notifier, {})

    ocr.assert_awaited_once_with(mock_settings.pending_dir / "scan.pdf", redo_pages=[1])
    extract.assert_called_once()
    assert llm.call_args.args[0] == "Antrag auf Exmatrikulation"
    mock_notifier.send_error.assert_not_awaited()


@pytest.mark.asyncio
@patch("src.pipeline.wait_for_stable_file", return_value=True)
@patch("src.pipeline.has_text", return_value=True)
@patch("src.pipeline.extract_text", return_value="Some text")
@patch("src.pipeline.generate_preview")
@patch("src.pipeline.scan_categories", return_value=[])
@patch("src.pipeline.analyze_with_llm")
async def test_process_file_new_category(
    mock_llm, mock_scan, mock_preview, mock_extract, mock_has_text, mock_wait,
    mock_settings, mock_notifier, mock_metadata, tmp_path
):
    """Ensure process_file handles new categories by moving to pending."""
    mock_metadata.is_new_category = True
    mock_llm.return_value = mock_metadata

    pdf_path = tmp_path / "inbox" / "original.pdf"
    pdf_path.write_text("pdf content")
    mock_preview.return_value = tmp_path / "inbox" / "original.jpg"
    (tmp_path / "inbox" / "original.jpg").write_text("img")

    pending_decisions = {}

    await process_file(pdf_path, mock_settings, mock_notifier, pending_decisions)

    # 1. File moved to pending
    pending_path = tmp_path / "pending" / "2024-01-01_Test.pdf"
    assert pending_path.exists()

    # 2. Added to pending_decisions dict
    assert "2024-01-01_Test.pdf" in pending_decisions

    # 3. Decision requested
    mock_notifier.send_decision_request.assert_called_once()


@pytest.mark.asyncio
@patch("src.pipeline.wait_for_stable_file", return_value=True)
@patch("src.pipeline.has_text", return_value=True)
@patch("src.pipeline.extract_text", return_value="Some text")
@patch("src.pipeline.generate_preview", return_value=b"jpeg")
@patch("src.pipeline.scan_categories", return_value=["Finance"])
@patch("src.pipeline.analyze_with_llm")
async def test_auto_file_does_not_overwrite_existing_pending_file(
    mock_llm, mock_scan, mock_preview, mock_extract, mock_has_text, mock_wait,
    mock_settings, mock_notifier, mock_metadata, tmp_path
):
    """Auto-filing must not rename through pending/ and overwrite a waiting file."""
    existing_pending = tmp_path / "pending" / "2024-01-01_Test.pdf"
    existing_pending.write_text("existing pending")

    mock_llm.return_value = mock_metadata
    pdf_path = tmp_path / "inbox" / "original.pdf"
    pdf_path.write_text("new pdf content")

    await process_file(pdf_path, mock_settings, mock_notifier, {})

    assert existing_pending.read_text() == "existing pending"
    dest_path = tmp_path / "archive" / "Finance" / "2024-01-01_Test.pdf"
    assert dest_path.read_text() == "new pdf content"


@pytest.mark.asyncio
@patch("src.pipeline.wait_for_stable_file", return_value=True)
@patch("src.pipeline.has_text", return_value=True)
@patch("src.pipeline.extract_text", return_value="Some text")
@patch("src.pipeline.generate_preview", return_value=b"jpeg")
@patch("src.pipeline.scan_categories", return_value=[])
@patch("src.pipeline.analyze_with_llm")
async def test_pending_rename_collision_preserves_both_files(
    mock_llm, mock_scan, mock_preview, mock_extract, mock_has_text, mock_wait,
    mock_settings, mock_notifier, mock_metadata, tmp_path
):
    """Pending rename must use collision-safe naming and keep both metadata entries."""
    existing_pending = tmp_path / "pending" / "2024-01-01_Test.pdf"
    existing_pending.write_text("existing pending")
    existing_meta = mock_metadata.model_copy(update={"suggested_category": "OldCat", "is_new_category": True})
    pending_decisions = {"2024-01-01_Test.pdf": existing_meta}

    new_meta = mock_metadata.model_copy(update={"suggested_category": "NewCat", "is_new_category": True})
    mock_llm.return_value = new_meta
    pdf_path = tmp_path / "inbox" / "original.pdf"
    pdf_path.write_text("new pdf content")

    await process_file(pdf_path, mock_settings, mock_notifier, pending_decisions)

    assert existing_pending.read_text() == "existing pending"
    assert pending_decisions["2024-01-01_Test.pdf"] == existing_meta

    renamed_new = tmp_path / "pending" / "2024-01-01_Test_1.pdf"
    assert renamed_new.read_text() == "new pdf content"
    assert pending_decisions["2024-01-01_Test_1.pdf"] == new_meta
    mock_notifier.send_decision_request.assert_called_once_with(
        "2024-01-01_Test_1.pdf", new_meta, b"jpeg"
    )


@pytest.mark.asyncio
@patch("src.pipeline.wait_for_stable_file", return_value=True)
@patch("src.pipeline.has_text", return_value=True)
@patch("src.pipeline.extract_text", return_value="Some text")
@patch("src.pipeline.generate_preview", return_value=b"jpeg")
@patch("src.pipeline.scan_categories", return_value=["Finance"])
@patch("src.pipeline.analyze_with_llm")
async def test_auto_file_rejects_traversal_category_to_error(
    mock_llm, mock_scan, mock_preview, mock_extract, mock_has_text, mock_wait,
    mock_settings, mock_notifier, mock_metadata, tmp_path
):
    """Traversal category paths must be rejected and moved safely to error_dir."""
    mock_llm.return_value = mock_metadata.model_copy(
        update={"suggested_category": "../../tmp/escape", "is_new_category": False}
    )
    pdf_path = tmp_path / "inbox" / "original.pdf"
    pdf_path.write_text("pdf content")

    await process_file(pdf_path, mock_settings, mock_notifier, {})

    assert not (tmp_path.parent / "tmp" / "escape").exists()
    assert (tmp_path / "error" / "original.pdf").read_text() == "pdf content"
    mock_notifier.send_error.assert_called_once()
    mock_notifier.send_auto_filed.assert_not_called()


@pytest.mark.skipif(
    not (shutil.which("libreoffice") or shutil.which("soffice")) or not shutil.which("pdftoppm"),
    reason="LibreOffice and Poppler are required to render DOCX files",
)
@pytest.mark.parametrize("new_category", [False, True])
async def test_real_docx_processing(
    mock_settings, mock_notifier, mock_metadata, docx_bytes, new_category
):
    source = mock_settings.inbox_dir / "Invoice.DOCX"
    source.write_bytes(docx_bytes)
    mock_metadata.is_new_category = new_category
    pending = {}
    with patch("src.pipeline.analyze_with_llm", return_value=mock_metadata) as llm:
        await process_file(source, mock_settings, mock_notifier, pending)

    text = llm.call_args.args[0]
    assert "Invoice for office supplies" in text
    assert "Amount 100 EUR" in text
    assert not source.exists()
    name = "2024-01-01_Test.docx"
    if new_category:
        assert (mock_settings.pending_dir / name).read_bytes() == docx_bytes
        assert name in pending
        assert mock_notifier.send_decision_request.call_args.args[2].startswith(b"\xff\xd8")
    else:
        assert (mock_settings.archive_dir / "Finance" / name).read_bytes() == docx_bytes
        mock_notifier.send_auto_filed.assert_awaited_once_with(name, "Finance")
    mock_notifier.send_error.assert_not_awaited()


@pytest.mark.skipif(
    not shutil.which("pdftoppm"),
    reason="Poppler is required to render previews",
)
@pytest.mark.parametrize(
    "office_document", [".xls", ".xlsx", ".ppt", ".pptx", ".odt", ".ods", ".odp"],
    indirect=True,
)
async def test_real_office_processing(
    mock_settings, mock_notifier, mock_metadata, office_document
):
    extension, content = office_document
    source = mock_settings.inbox_dir / f"Invoice{extension.upper()}"
    source.write_bytes(content)
    assert is_valid_upload(content, extension)

    with patch("src.pipeline.analyze_with_llm", return_value=mock_metadata) as llm:
        await process_file(source, mock_settings, mock_notifier, {})

    mock_notifier.send_error.assert_not_awaited()
    text = llm.call_args.args[0]
    assert "Invoice for office supplies" in text
    assert "Amount 100 EUR" in text
    name = f"2024-01-01_Test{extension}"
    archived = mock_settings.archive_dir / "Finance" / name
    assert archived.read_bytes() == content
    mock_notifier.send_auto_filed.assert_awaited_once_with(name, "Finance")

    assert "Invoice for office supplies" in extract_text(archived)
    assert generate_preview(archived).startswith(b"\xff\xd8")
    assert render_pdf(archived).startswith(b"%PDF-")


async def test_docx_processing_preserves_original_and_handles_collisions(
    mock_settings, mock_notifier, mock_metadata, docx_bytes
):
    source = mock_settings.inbox_dir / "Invoice.docx"
    source.write_bytes(docx_bytes)
    target_dir = mock_settings.archive_dir / "Finance"
    target_dir.mkdir()
    existing = target_dir / "2024-01-01_Test.docx"
    existing.write_bytes(b"existing Word document")

    def convert(path, workdir):
        assert path.read_bytes() == docx_bytes
        rendered = workdir / "Invoice.pdf"
        rendered.write_bytes(b"%PDF-temporary")
        return rendered

    with (
        patch("src.pipeline.convert_office_to_pdf", side_effect=convert),
        patch("src.pipeline.has_text", return_value=True),
        patch("src.pipeline.extract_text", return_value="Invoice") as extract,
        patch("src.pipeline.generate_preview", return_value=b"jpeg"),
        patch("src.pipeline.analyze_with_llm", return_value=mock_metadata),
    ):
        await process_file(source, mock_settings, mock_notifier, {})

    assert existing.read_bytes() == b"existing Word document"
    assert (target_dir / "2024-01-01_Test_1.docx").read_bytes() == docx_bytes
    rendered = extract.call_args.args[0]
    assert rendered.suffix == ".pdf"
    assert not rendered.exists()
    mock_notifier.send_auto_filed.assert_awaited_once_with(
        "2024-01-01_Test_1.docx", "Finance"
    )
    mock_notifier.send_error.assert_not_awaited()


@pytest.mark.asyncio
@patch("src.pipeline.wait_for_stable_file", return_value=True)
@patch("src.pipeline.has_text", return_value=True)
@patch("src.pipeline.extract_text", return_value="Some text")
@patch("src.pipeline.generate_preview", return_value=b"jpeg")
@patch("src.pipeline.scan_categories", return_value=["Finance"])
@patch("src.pipeline.analyze_with_llm")
async def test_auto_file_leading_slash_stays_in_archive(
    mock_llm, mock_scan, mock_preview, mock_extract, mock_has_text, mock_wait,
    mock_settings, mock_notifier, mock_metadata, tmp_path
):
    """A leading slash in suggested_category must stay inside archive_dir."""
    mock_llm.return_value = mock_metadata.model_copy(
        update={"suggested_category": "/Finance", "is_new_category": False}
    )
    pdf_path = tmp_path / "inbox" / "original.pdf"
    pdf_path.write_text("pdf content")

    await process_file(pdf_path, mock_settings, mock_notifier, {})

    dest_path = tmp_path / "archive" / "Finance" / "2024-01-01_Test.pdf"
    assert dest_path.read_text() == "pdf content"
    mock_notifier.send_auto_filed.assert_called_once_with("2024-01-01_Test.pdf", "Finance")
