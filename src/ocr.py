"""OCR and PDF processing functions.

Handles text detection, OCR via ``ocrmypdf``, text extraction with
``pypdf``, and JPEG preview generation with ``pdf2image``.
"""

import asyncio
import io
import logging
import re
import shutil
import subprocess
import uuid
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from pdf2image import convert_from_path
from pypdf import PdfReader

from src.formats import OFFICE_PDF_FILTERS

logger = logging.getLogger("SmartInboxAI")

# Common words in the two OCR languages. Longer samples with very few of these
# are worth rechecking when they come from an invisible scan text layer.
_COMMON_OCR_WORDS = frozenset(
    "der die das den dem des ein eine einer einem einen und oder für von mit bei "
    "aus auf nach über unter durch ist sind war wird werden hat haben nicht auch "
    "als zum zur im in am an zu es ich wir sie the a an and of to in for is are "
    "with on by from this that as at be or not it".split()
)


def _text_quality(text: str) -> tuple[int, int]:
    words = re.findall(r"[^\W\d_]+", text.casefold())
    return len(words), sum(word in _COMMON_OCR_WORDS for word in words)


def suspect_ocr_pages(pdf_path: Path, max_pages: int = 3) -> list[int]:
    """Find scan pages with a substantial but likely garbled invisible text layer."""
    pages = []
    try:
        reader = PdfReader(str(pdf_path))
        for number, page in enumerate(reader.pages[:max_pages], start=1):
            words, common = _text_quality(page.extract_text() or "")
            if words < 40 or common / words >= 0.05:
                continue
            content = page.get_contents()
            if content is not None and any(
                operator == b"Tr" and operands == [3]
                for operands, operator in content.operations
            ):
                pages.append(number)
    except Exception as exc:
        logger.warning("Error checking OCR quality for %s: %s", pdf_path.name, exc)
    return pages


def _ocr_improved(original: Path, candidate: Path, pages: list[int]) -> bool:
    """Only replace an existing text layer when re-OCR produces stronger text."""
    previous = PdfReader(str(original))
    updated = PdfReader(str(candidate))
    if len(previous.pages) != len(updated.pages):
        return False
    for number in pages:
        _, before = _text_quality(previous.pages[number - 1].extract_text() or "")
        words, after = _text_quality(updated.pages[number - 1].extract_text() or "")
        if not words or after < max(5, before + 1) or after / words < 0.05:
            return False
    return True


def convert_office_to_pdf(document_path: Path, output_dir: Path) -> Path:
    """Render an Office document using a private LibreOffice profile."""
    output_dir = output_dir.resolve()
    export_filter = OFFICE_PDF_FILTERS[document_path.suffix.lower()]
    executable = shutil.which("libreoffice") or "soffice"
    result = subprocess.run(
        [
            executable,
            f"-env:UserInstallation={(output_dir / 'profile').as_uri()}",
            "--headless",
            "--convert-to", f"pdf:{export_filter}",
            "--outdir", str(output_dir),
            str(document_path.resolve()),
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    pdf_path = output_dir / f"{document_path.stem}.pdf"
    if result.returncode or not pdf_path.is_file():
        raise RuntimeError(
            f"Could not render {document_path.name}: {result.stderr.strip() or result.stdout.strip()}"
        )
    return pdf_path


@contextmanager
def pdf_view(document_path: Path):
    """Yield a PDF for rendering or extracting text, cleaning up Office conversions."""
    if document_path.suffix.lower() in OFFICE_PDF_FILTERS:
        with TemporaryDirectory() as workdir:
            yield convert_office_to_pdf(document_path, Path(workdir))
    else:
        yield document_path


def render_pdf(document_path: Path) -> bytes:
    """Return a temporary PDF representation as bytes."""
    with pdf_view(document_path) as pdf_path:
        return pdf_path.read_bytes()


def has_text(pdf_path: Path, max_pages: int = 3) -> bool:
    """Check whether at least one of the first *max_pages* pages has text."""
    try:
        reader = PdfReader(str(pdf_path))
        for page in reader.pages[:max_pages]:
            text = page.extract_text()
            if text and text.strip():
                return True
    except Exception as exc:
        logger.warning("Error checking text for %s: %s", pdf_path.name, exc)
    return False


async def run_ocr(pdf_path: Path, *, redo_pages: list[int] | None = None) -> Path:
    """Run ``ocrmypdf`` asynchronously and replace the original in-place.

    Returns the path to the (now OCR'd) file.
    """
    output_path = pdf_path.parent / f".{pdf_path.stem}.{uuid.uuid4().hex}.ocr.pdf"

    options = ["--skip-text"]
    if redo_pages:
        options = [
            "--redo-ocr", "--pages", ",".join(map(str, redo_pages)),
            "--rotate-pages-threshold", "5",
            "--output-type", "pdf", "--optimize", "0",
        ]

    try:
        process = await asyncio.create_subprocess_exec(
            "ocrmypdf",
            "-l",
            "eng+deu",
            "--rotate-pages",
            *options,
            str(pdf_path),
            str(output_path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await process.communicate()

        if process.returncode != 0:
            error_msg = stderr.decode().strip() if stderr else "Unknown OCR error"
            raise RuntimeError(f"OCR failed for {pdf_path.name}: {error_msg}")

        if redo_pages and not await asyncio.to_thread(
            _ocr_improved, pdf_path, output_path, redo_pages
        ):
            logger.warning("Re-OCR did not improve text for %s", pdf_path.name)
            output_path.unlink(missing_ok=True)
            return pdf_path

        # Replace original with OCR'd version.
        shutil.move(str(output_path), str(pdf_path))
    except BaseException:
        output_path.unlink(missing_ok=True)
        raise

    logger.info("OCR completed for %s", pdf_path.name)
    return pdf_path


def extract_text(pdf_path: Path, max_pages: int = 3) -> str:
    """Extract text from the first *max_pages* pages of a supported document."""
    text_parts: list[str] = []

    with pdf_view(pdf_path) as rendered_path:
        reader = PdfReader(str(rendered_path))
        for page in reader.pages[:max_pages]:
            page_text = page.extract_text()
            if page_text:
                text_parts.append(page_text.strip())

    return "\n\n".join(text_parts)


def generate_preview(pdf_path: Path) -> bytes:
    """Render page 1 as JPEG (150 DPI, quality 85) for ntfy previews in memory."""
    with pdf_view(pdf_path) as rendered_path:
        images = convert_from_path(str(rendered_path), first_page=1, last_page=1, dpi=150)

    buf = io.BytesIO()
    images[0].save(buf, format="JPEG", quality=85)
    logger.info("In-memory preview created for: %s", pdf_path.name)
    return buf.getvalue()
