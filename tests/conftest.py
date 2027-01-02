"""Shared pytest fixtures."""

from pathlib import Path
from io import BytesIO
import shutil
import subprocess
from zipfile import ZipFile
from unittest.mock import AsyncMock

import pytest

from src.config import Settings


@pytest.fixture
def docx_bytes() -> bytes:
    """Minimal real Word document with text and a table."""
    buffer = BytesIO()
    with ZipFile(buffer, "w") as package:
        package.writestr("[Content_Types].xml", """<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="xml" ContentType="application/xml"/>
  <Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
</Types>""")
        package.writestr("_rels/.rels", """<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>
</Relationships>""")
        package.writestr("word/document.xml", """<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
  <w:body>
    <w:p><w:r><w:t>Invoice for office supplies</w:t></w:r></w:p>
    <w:tbl><w:tblPr/><w:tblGrid><w:gridCol w:w="3000"/></w:tblGrid>
      <w:tr><w:tc><w:p><w:r><w:t>Amount 100 EUR</w:t></w:r></w:p></w:tc></w:tr>
    </w:tbl>
  </w:body>
</w:document>""")
    return buffer.getvalue()


@pytest.fixture
def office_document(request, tmp_path: Path, docx_bytes) -> tuple[str, bytes]:
    """Create real Office files using LibreOffice's import and export filters."""
    extension = request.param
    if extension == ".docx":
        return extension, docx_bytes

    executable = shutil.which("libreoffice") or shutil.which("soffice")
    if not executable:
        pytest.skip("LibreOffice is required to create Office test documents")

    import_options = []
    if extension in {".xls", ".xlsx", ".ods"}:
        source = tmp_path / "example.csv"
        source.write_text("Invoice for office supplies,Amount 100 EUR\n", encoding="utf-8")
        export_filter = {
            ".xls": "xls:MS Excel 97",
            ".xlsx": "xlsx:Calc MS Excel 2007 XML",
            ".ods": "ods:calc8",
        }[extension]
    elif extension in {".ppt", ".pptx", ".odp"}:
        source = tmp_path / "example.fodp"
        import_options = ["--infilter=OpenDocument Presentation Flat XML"]
        source.write_text("""<?xml version="1.0" encoding="UTF-8"?>
<office:document xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0"
    xmlns:style="urn:oasis:names:tc:opendocument:xmlns:style:1.0"
    xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0"
    xmlns:draw="urn:oasis:names:tc:opendocument:xmlns:drawing:1.0"
    xmlns:svg="urn:oasis:names:tc:opendocument:xmlns:svg-compatible:1.0"
    xmlns:fo="urn:oasis:names:tc:opendocument:xmlns:xsl-fo-compatible:1.0"
    office:version="1.2" office:mimetype="application/vnd.oasis.opendocument.presentation">
  <office:automatic-styles>
    <style:page-layout style:name="PageLayout">
      <style:page-layout-properties fo:page-width="28cm" fo:page-height="21cm"/>
    </style:page-layout>
  </office:automatic-styles>
  <office:master-styles>
    <style:master-page style:name="Default" style:page-layout-name="PageLayout"/>
  </office:master-styles>
  <office:body><office:presentation>
    <draw:page draw:name="Overview" draw:master-page-name="Default">
      <draw:frame svg:x="2cm" svg:y="2cm" svg:width="20cm" svg:height="8cm">
        <draw:text-box>
          <text:p>Invoice for office supplies</text:p>
          <text:p>Amount 100 EUR</text:p>
        </draw:text-box>
      </draw:frame>
    </draw:page>
  </office:presentation></office:body>
</office:document>""", encoding="utf-8")
        export_filter = {
            ".ppt": "ppt:MS PowerPoint 97",
            ".pptx": "pptx:Impress MS PowerPoint 2007 XML",
            ".odp": "odp:impress8",
        }[extension]
    else:
        source = tmp_path / "example.txt"
        source.write_text("Invoice for office supplies\nAmount 100 EUR\n", encoding="utf-8")
        export_filter = "odt:writer8"

    result = subprocess.run(
        [
            executable,
            f"-env:UserInstallation={(tmp_path / 'fixture-profile').as_uri()}",
            "--headless", *import_options, "--convert-to", export_filter,
            "--outdir", str(tmp_path), str(source),
        ],
        capture_output=True, text=True, timeout=120,
    )
    output = source.with_suffix(extension)
    assert result.returncode == 0 and output.is_file(), result.stderr + result.stdout
    return extension, output.read_bytes()


@pytest.fixture
def mock_settings(tmp_path: Path) -> Settings:
    """Provides a Settings instance pointing to temporary directories."""
    inbox = tmp_path / "inbox"
    archive = tmp_path / "archive"
    pending = tmp_path / "pending"
    error = tmp_path / "error"
    data = tmp_path / "data"

    for d in (inbox, archive, pending, error, data):
        d.mkdir(parents=True, exist_ok=True)

    return Settings(
        llm_api_key="test_key",
        ntfy_url="http://ntfy.test/test_topic",
        ntfy_token="",
        secret_token="test_secret",
        callback_base_url="http://localhost:8000",
        inbox_dir=inbox,
        archive_dir=archive,
        pending_dir=pending,
        error_dir=error,
        data_dir=data,
        user_blacklist=frozenset({"ignore_me"}),
        file_stable_seconds=0,  # Fast tests
        file_stable_checks=1,
    )
