"""Shared pytest fixtures."""

from pathlib import Path
from io import BytesIO
from zipfile import ZipFile
from unittest.mock import AsyncMock

import pytest

from src.config import Settings


@pytest.fixture
def docx_bytes() -> bytes:
    """Minimal real Word document with text and a table."""
    buffer = BytesIO()
    with ZipFile(buffer, "w") as package:
        package.writestr("[Content_Types].xml", """+<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="xml" ContentType="application/xml"/>
  <Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
</Types>""")
        package.writestr("_rels/.rels", """+<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>
</Relationships>""")
        package.writestr("word/document.xml", """+<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
  <w:body>
    <w:p><w:r><w:t>Invoice for office supplies</w:t></w:r></w:p>
    <w:tbl><w:tblPr/><w:tblGrid><w:gridCol w:w="3000"/></w:tblGrid>
      <w:tr><w:tc><w:p><w:r><w:t>Amount 100 EUR</w:t></w:r></w:p></w:tc></w:tr>
    </w:tbl>
  </w:body>
</w:document>""")
    return buffer.getvalue()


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
