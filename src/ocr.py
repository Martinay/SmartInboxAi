"""OCR and PDF processing functions.

Handles text detection, OCR via ``ocrmypdf``, text extraction with
``pypdf``, and JPEG preview generation with ``pdf2image``.
"""

import asyncio
import io
import logging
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


async def run_ocr(pdf_path: Path) -> Path:
    """Run ``ocrmypdf`` asynchronously and replace the original in-place.

    Returns the path to the (now OCR'd) file.
    """
    output_path = pdf_path.parent / f".{pdf_path.stem}.{uuid.uuid4().hex}.ocr.pdf"

    try:
        process = await asyncio.create_subprocess_exec(
            "ocrmypdf",
            "-l",
            "eng+deu",
            "--skip-text",
            str(pdf_path),
            str(output_path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await process.communicate()

        if process.returncode != 0:
            error_msg = stderr.decode().strip() if stderr else "Unknown OCR error"
            raise RuntimeError(f"OCR failed for {pdf_path.name}: {error_msg}")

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
