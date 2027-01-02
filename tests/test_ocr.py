"""Tests for OCR module."""

import shutil
import textwrap
import pytest
from unittest.mock import AsyncMock, MagicMock, patch
from pathlib import Path

from src.ocr import has_text, run_ocr, extract_text, generate_preview, suspect_ocr_pages

from PIL import Image, ImageDraw, ImageFont
from pypdf import PdfReader, PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject


def write_text_pdf(path: Path, pages: list[tuple[str, int]]) -> None:
    """Make a PDF with explicit visible or invisible text rendering modes."""
    writer = PdfWriter()
    for text, mode in pages:
        page = writer.add_blank_page(width=595, height=842)
        font = DictionaryObject({
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        })
        page[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): font}),
        })
        content = DecodedStreamObject()
        lines = " T* ".join(f"({line}) Tj" for line in textwrap.wrap(text, width=70))
        content.set_data(f"BT /F1 12 Tf {mode} Tr 14 TL 20 800 Td {lines} ET".encode())
        page[NameObject("/Contents")] = writer._add_object(content)
    writer.write(path)


GARBLED_TEXT = "xqrwzj vbpqzlm uewqrx wqlaezy mznjxvq " * 12
READABLE_TEXT = "The student is applying for deregistration from the university. " * 12


def test_suspect_ocr_pages_checks_hidden_text_and_page_limit(tmp_path: Path) -> None:
    path = tmp_path / "scan.pdf"
    write_text_pdf(path, [
        (GARBLED_TEXT, 0), (READABLE_TEXT, 3), (GARBLED_TEXT, 3), (GARBLED_TEXT, 3),
    ])

    assert has_text(path)
    assert suspect_ocr_pages(path) == [3]
    assert suspect_ocr_pages(path, max_pages=4) == [3, 4]


@pytest.mark.skipif(not shutil.which("ocrmypdf"), reason="OCRmyPDF is required")
async def test_repair_sideways_scan_with_real_ocr(tmp_path: Path) -> None:
    image = Image.new("RGB", (1800, 2400), "white")
    draw = ImageDraw.Draw(image)
    font = ImageFont.truetype("LiberationSans-Regular.ttf", 48)
    for line in range(18):
        draw.text(
            (100, 100 + line * 110),
            "The student is applying for deregistration from the university.",
            font=font, fill="black",
        )
    scan = tmp_path / "image.pdf"
    Image.init()  # Pillow's PDF writer requires the JPEG encoder to be loaded.
    image.transpose(Image.Transpose.ROTATE_90).save(scan, resolution=150)

    hidden = tmp_path / "hidden.pdf"
    write_text_pdf(hidden, [(GARBLED_TEXT, 3)])
    writer = PdfWriter(clone_from=scan)
    writer.pages[0].merge_page(PdfReader(hidden).pages[0])
    path = tmp_path / "scan.pdf"
    writer.write(path)

    assert suspect_ocr_pages(path) == [1]
    await run_ocr(path, redo_pages=[1])

    assert "deregistration" in extract_text(path).lower()
    assert suspect_ocr_pages(path) == []


@patch("src.ocr.PdfReader")
def test_has_text(mock_pdf_reader) -> None:
    """Ensure has_text correctly identifies extractable text."""
    # Setup mock reader with one page returning text
    mock_page = MagicMock()
    mock_page.extract_text.return_value = "Hello World"
    mock_reader_instance = mock_pdf_reader.return_value
    mock_reader_instance.pages = [mock_page]

    assert has_text(Path("dummy.pdf")) is True

    # Setup mock reader returning empty text
    mock_page.extract_text.return_value = "   \n"
    assert has_text(Path("dummy.pdf")) is False

    # Setup mock reader raising exception
    mock_pdf_reader.side_effect = Exception("Corrupt PDF")
    assert has_text(Path("dummy.pdf")) is False


@patch("src.ocr.PdfReader")
def test_extract_text(mock_pdf_reader) -> None:
    """Ensure extract_text concatenates page texts."""
    mock_page1 = MagicMock()
    mock_page1.extract_text.return_value = "Page 1 Text"
    mock_page2 = MagicMock()
    mock_page2.extract_text.return_value = "Page 2 Text"
    
    mock_reader_instance = mock_pdf_reader.return_value
    mock_reader_instance.pages = [mock_page1, mock_page2]

    text = extract_text(Path("dummy.pdf"))
    assert text == "Page 1 Text\n\nPage 2 Text"


@pytest.mark.asyncio
@patch("src.ocr.asyncio.create_subprocess_exec")
@patch("src.ocr.shutil.move")
async def test_run_ocr_success(mock_move, mock_exec) -> None:
    """Ensure run_ocr handles successful execution."""
    mock_process = AsyncMock()
    mock_process.communicate.return_value = (b"", b"")
    mock_process.returncode = 0
    mock_exec.return_value = mock_process

    pdf_path = Path("test.pdf")
    result = await run_ocr(pdf_path)

    assert result == pdf_path
    mock_exec.assert_called_once()
    assert "--rotate-pages" in mock_exec.call_args.args
    assert "--skip-text" in mock_exec.call_args.args
    mock_move.assert_called_once()


@pytest.mark.parametrize("candidate_text", [READABLE_TEXT, GARBLED_TEXT])
@pytest.mark.asyncio
@patch("src.ocr.asyncio.create_subprocess_exec")
async def test_redo_ocr_replaces_only_improved_text(mock_exec, tmp_path, candidate_text):
    path = tmp_path / "scan.pdf"
    write_text_pdf(path, [(GARBLED_TEXT, 3), (READABLE_TEXT, 0)])
    original = path.read_bytes()

    async def fake_exec(*args, **kwargs):
        assert "--redo-ocr" in args
        assert "--skip-text" not in args
        assert "--rotate-pages" in args
        assert args[args.index("--pages") + 1] == "1"
        write_text_pdf(Path(args[-1]), [(candidate_text, 3), (READABLE_TEXT, 0)])
        process = AsyncMock()
        process.communicate.return_value = (b"", b"")
        process.returncode = 0
        return process

    mock_exec.side_effect = fake_exec
    await run_ocr(path, redo_pages=[1])

    if candidate_text == READABLE_TEXT:
        assert suspect_ocr_pages(path) == []
        assert extract_text(path).count("deregistration") == 24
    else:
        assert path.read_bytes() == original
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.asyncio
@patch("src.ocr.asyncio.create_subprocess_exec")
async def test_run_ocr_failure(mock_exec) -> None:
    """Ensure run_ocr raises RuntimeError on failure."""
    mock_process = AsyncMock()
    mock_process.communicate.return_value = (b"", b"ocr error")
    mock_process.returncode = 1
    mock_exec.return_value = mock_process

    with pytest.raises(RuntimeError, match="OCR failed"):
        await run_ocr(Path("test.pdf"))


@pytest.mark.asyncio
@patch("src.ocr.asyncio.create_subprocess_exec")
async def test_run_ocr_uses_unique_hidden_temp_file(mock_exec, tmp_path: Path) -> None:
    """run_ocr must not collide with an existing <stem>.ocr.pdf file."""
    pdf_path = tmp_path / "doc.pdf"
    pdf_path.write_bytes(b"%PDF-orig")
    decoy_ocr = tmp_path / "doc.ocr.pdf"
    decoy_ocr.write_bytes(b"%PDF-decoy")

    async def fake_exec(*args, **kwargs):
        output_arg = Path(args[-1])
        assert output_arg != decoy_ocr
        assert output_arg.parent == tmp_path
        assert output_arg.name.startswith(".doc.")
        assert output_arg.name.endswith(".ocr.pdf")
        output_arg.write_bytes(b"%PDF-new-ocr")
        proc = AsyncMock()
        proc.communicate.return_value = (b"", b"")
        proc.returncode = 0
        return proc

    mock_exec.side_effect = fake_exec

    await run_ocr(pdf_path)

    assert decoy_ocr.read_bytes() == b"%PDF-decoy"
    assert pdf_path.read_bytes() == b"%PDF-new-ocr"


@pytest.mark.asyncio
@patch("src.ocr.asyncio.create_subprocess_exec")
async def test_run_ocr_cleans_up_temp_file_on_failure(mock_exec, tmp_path: Path) -> None:
    """Partial OCR output must be deleted when ocrmypdf fails."""
    pdf_path = tmp_path / "doc.pdf"
    pdf_path.write_bytes(b"%PDF-orig")
    created_temp: list[Path] = []

    async def fake_exec(*args, **kwargs):
        output_arg = Path(args[-1])
        output_arg.write_bytes(b"partial")
        created_temp.append(output_arg)
        proc = AsyncMock()
        proc.communicate.return_value = (b"", b"boom")
        proc.returncode = 1
        return proc

    mock_exec.side_effect = fake_exec

    with pytest.raises(RuntimeError, match="OCR failed"):
        await run_ocr(pdf_path)

    assert len(created_temp) == 1
    assert not created_temp[0].exists()
    assert pdf_path.read_bytes() == b"%PDF-orig"


@patch("src.ocr.convert_from_path")
def test_generate_preview(mock_convert) -> None:
    """Ensure generate_preview calls pdf2image and returns bytes."""
    mock_image = MagicMock()
    mock_convert.return_value = [mock_image]

    pdf_path = Path("test.pdf")
    preview_bytes = generate_preview(pdf_path)

    assert isinstance(preview_bytes, bytes)
    mock_convert.assert_called_once_with(str(pdf_path), first_page=1, last_page=1, dpi=150)
    mock_image.save.assert_called_once()
