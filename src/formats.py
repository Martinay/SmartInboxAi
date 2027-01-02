"""Supported formats, LibreOffice export filters, and upload validation."""

import io
from zipfile import BadZipFile, ZipFile


OFFICE_PDF_FILTERS = {
    ".docx": "writer_pdf_Export",
    ".odt": "writer_pdf_Export",
    ".xls": "calc_pdf_Export",
    ".xlsx": "calc_pdf_Export",
    ".ods": "calc_pdf_Export",
    ".ppt": "impress_pdf_Export",
    ".pptx": "impress_pdf_Export",
    ".odp": "impress_pdf_Export",
}
SUPPORTED_EXTENSIONS = frozenset({".pdf", *OFFICE_PDF_FILTERS})

_OOXML_MAIN_PARTS = {
    ".docx": "word/document.xml",
    ".xlsx": "xl/workbook.xml",
    ".pptx": "ppt/presentation.xml",
}
_ODF_MEDIA_TYPES = {
    ".odt": b"application/vnd.oasis.opendocument.text",
    ".ods": b"application/vnd.oasis.opendocument.spreadsheet",
    ".odp": b"application/vnd.oasis.opendocument.presentation",
}
_OLE_SIGNATURE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"


def is_valid_upload(body: bytes, extension: str) -> bool:
    """Check that the uploaded container matches the requested document format."""
    if extension == ".pdf":
        return body.startswith(b"%PDF-")
    if extension in {".xls", ".ppt"}:
        return len(body) >= 512 and body.startswith(_OLE_SIGNATURE)

    try:
        with ZipFile(io.BytesIO(body)) as package:
            names = set(package.namelist())
            if extension in _OOXML_MAIN_PARTS:
                return {"[Content_Types].xml", _OOXML_MAIN_PARTS[extension]} <= names
            expected_type = _ODF_MEDIA_TYPES[extension]
            return (
                "content.xml" in names
                and package.getinfo("mimetype").file_size == len(expected_type)
                and package.read("mimetype") == expected_type
            )
    except (BadZipFile, KeyError, RuntimeError, NotImplementedError, OSError):
        return False
