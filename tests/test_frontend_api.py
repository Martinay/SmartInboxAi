"""Tests for the web frontend hosting, REST API auth, corrections, and uploads."""

from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from src.models import DocumentMetadata
from src.store import StateStore
from src.webhook import create_webhook_app

AUTH_HEADER = {"Authorization": "Bearer test_secret"}


def _make_app(mock_settings):
    pending: dict[str, DocumentMetadata] = {}
    store = StateStore(
        mock_settings.data_dir / "state.json",
        mock_settings.data_dir / "previews",
        pending_decisions=pending,
    )
    app = create_webhook_app(mock_settings, pending, store=store)
    return TestClient(app), pending, store


def test_serves_frontend_and_static_assets(mock_settings) -> None:
    client, _, _ = _make_app(mock_settings)
    resp = client.get("/")
    assert resp.status_code == 200
    assert "SmartInboxAI" in resp.text

    css_resp = client.get("/static/styles.css")
    assert css_resp.status_code == 200
    js_resp = client.get("/static/app.js")
    assert js_resp.status_code == 200


def test_missing_or_invalid_token_returns_403(mock_settings) -> None:
    client, _, _ = _make_app(mock_settings)

    # POST /action with missing token MUST return 403 Forbidden (not 422)
    assert client.post("/action?action=create&file=x.pdf").status_code == 403
    assert client.post("/action?token=bad&action=create&file=x.pdf").status_code == 403

    # /api/* routes reject missing and invalid tokens
    for path in ("/api/dashboard", "/api/archive", "/api/learning/rules"):
        assert client.get(path).status_code == 403
        assert client.get(path, headers={"Authorization": "Bearer wrong"}).status_code == 403


def test_correct_archive_file_moves_and_teaches_rule(mock_settings) -> None:
    client, _, store = _make_app(mock_settings)

    wrong_dir = mock_settings.archive_dir / "Finance"
    wrong_dir.mkdir(parents=True)
    pdf = wrong_dir / "2025-02-01_Vattenfall_Bill.pdf"
    pdf.write_bytes(b"%PDF-1.4 fake content")

    with patch("src.webhook.extract_text", return_value="Vattenfall Stromrechnung Jahresabrechnung"):
        with patch(
            "src.webhook.synthesize_correction_rule",
            new=AsyncMock(
                return_value=(
                    "Vattenfall Stromrechnungen nach Housing/Utilities ablegen.",
                    ["vattenfall", "stromrechnung"],
                )
            ),
        ):
            resp = client.post(
                "/api/archive/correct",
                headers=AUTH_HEADER,
                json={
                    "current_category": "Finance",
                    "filename": pdf.name,
                    "target_category": "Housing/Utilities",
                    "new_filename": "2025-02-01_Vattenfall_Strom.pdf",
                    "user_note": "Stromrechnung gehört zu Utilities",
                    "learn": True,
                    "remove_empty_source": False,
                },
            )

    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "corrected"
    assert data["category"] == "Housing/Utilities"
    assert data["learned_rule"] is not None
    assert (mock_settings.archive_dir / "Housing" / "Utilities" / "2025-02-01_Vattenfall_Strom.pdf").is_file()
    assert not pdf.exists()
    # Empty source folder preserved when remove_empty_source is False
    assert wrong_dir.is_dir()
    assert len(store.rules) == 1

    # Verify AI Memory lists it and DELETE removes it
    rules_resp = client.get("/api/learning/rules", headers=AUTH_HEADER)
    assert rules_resp.status_code == 200
    assert rules_resp.json()["total"] == 1
    rule_id = rules_resp.json()["rules"][0]["id"]
    assert client.delete(f"/api/learning/rules/{rule_id}", headers=AUTH_HEADER).status_code == 200
    assert client.get("/api/learning/rules", headers=AUTH_HEADER).json()["total"] == 0


def test_path_traversal_is_rejected(mock_settings) -> None:
    client, _, _ = _make_app(mock_settings)

    bad_resp = client.post(
        "/api/archive/correct",
        headers=AUTH_HEADER,
        json={
            "current_category": "../etc",
            "filename": "passwd.pdf",
            "target_category": "Finance",
        },
    )
    assert bad_resp.status_code == 400

    bad_target = client.post(
        "/api/archive/correct",
        headers=AUTH_HEADER,
        json={
            "current_category": "",
            "filename": "a.pdf",
            "target_category": "../../escape",
        },
    )
    assert bad_target.status_code == 400

    bad_pdf = client.get("/api/files/pdf?source=archive&path=../../secret.pdf", headers=AUTH_HEADER)
    assert bad_pdf.status_code == 400


def test_upload_archive_search_and_error_actions(mock_settings) -> None:
    client, _, _ = _make_app(mock_settings)

    # Reject non-PDF payload
    bad = client.post(
        "/api/inbox/upload?filename=notes.pdf",
        headers=AUTH_HEADER,
        content=b"not a pdf",
    )
    assert bad.status_code == 400

    # Accept valid PDF payload
    ok = client.post(
        "/api/inbox/upload?filename=My Invoice.pdf",
        headers=AUTH_HEADER,
        content=b"%PDF-1.7 test bytes",
    )
    assert ok.status_code == 200
    assert (mock_settings.inbox_dir / ok.json()["filename"]).is_file()

    # Archive search
    tax_dir = mock_settings.archive_dir / "Finance" / "Taxes"
    tax_dir.mkdir(parents=True)
    (tax_dir / "2024_Steuerbescheid.pdf").write_bytes(b"%PDF-1.4 tax")

    arch = client.get("/api/archive?q=steuer", headers=AUTH_HEADER)
    assert arch.status_code == 200
    assert arch.json()["total"] == 1
    assert arch.json()["files"][0]["category"] == "Finance/Taxes"

    # Error retry moves file back to inbox and deletes .log
    err_pdf = mock_settings.error_dir / "failed.pdf"
    err_log = mock_settings.error_dir / "failed.log"
    err_pdf.write_bytes(b"%PDF-1.4 fail")
    err_log.write_text("OCR error")

    retry = client.post(
        "/api/errors/action",
        headers=AUTH_HEADER,
        json={"filename": "failed.pdf", "action": "retry"},
    )
    assert retry.status_code == 200
    assert (mock_settings.inbox_dir / "failed.pdf").is_file()
    assert not err_log.exists()


def test_pending_custom_decision_and_pdf_streaming(mock_settings) -> None:
    client, pending, store = _make_app(mock_settings)
    filename = "2025-03-01_Contract.pdf"
    pdf_path = mock_settings.pending_dir / filename
    pdf_path.write_bytes(b"%PDF-1.4 contract")
    pending[filename] = DocumentMetadata(
        year="2025",
        month="03",
        day="01",
        title="Contract",
        suggested_category="New/Contracts",
        is_new_category=True,
        alternative_1="Legal",
        alternative_2="Misc",
    )

    # Stream PDF inline via query token
    pdf_resp = client.get(f"/api/files/pdf?source=pending&path={filename}&token=test_secret")
    assert pdf_resp.status_code == 200
    assert pdf_resp.headers["content-type"] == "application/pdf"

    # Custom decision overriding suggestion learns a rule
    with patch("src.webhook.extract_text", return_value="Mietvertrag Wohnung"):
        resp = client.post(
            f"/api/pending/{filename}/decide",
            headers=AUTH_HEADER,
            json={
                "action": "custom",
                "target_category": "Housing/Contracts",
                "learn": True,
                "user_note": "Mietverträge nach Housing/Contracts",
            },
        )
    assert resp.status_code == 200
    assert (mock_settings.archive_dir / "Housing" / "Contracts" / filename).is_file()
    assert filename not in pending
    assert len(store.rules) == 1
