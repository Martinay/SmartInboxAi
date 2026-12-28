"""Tests for self-improving correction rule synthesis & prompt enrichment."""

import json
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from src.llm import analyze_with_llm, synthesize_correction_rule
from src.models import CorrectionRule, DocumentMetadata
from src.pipeline import process_file
from src.notifier import NtfyNotifier
from src.store import StateStore


@pytest.mark.asyncio
async def test_synthesize_correction_rule_offline_fallback() -> None:
    rule_text, keywords = await synthesize_correction_rule(
        "2025-02-10_Vattenfall_Jahresabrechnung.pdf",
        "Vattenfall Europe Sales GmbH Stromverbrauch 3200 kWh Jahresabrechnung",
        "Misc",
        "Housing/Utilities",
        user_note="Stromrechnung Vattenfall",
        api_key="",
    )
    assert "Housing/Utilities" in rule_text
    assert "Misc" in rule_text
    assert "vattenfall" in keywords
    assert len(keywords) >= 2


@pytest.mark.asyncio
@patch("src.llm.litellm.acompletion")
async def test_synthesize_correction_rule_with_llm(mock_acompletion) -> None:
    mock_resp = MagicMock()
    mock_resp.choices = [MagicMock()]
    mock_resp.choices[0].message.content = json.dumps(
        {
            "rule": "Stromrechnungen von Vattenfall immer nach Housing/Utilities sortieren.",
            "keywords": ["Vattenfall", "Stromrechnung", "Abschlag"],
        }
    )
    mock_acompletion.return_value = mock_resp

    rule_text, keywords = await synthesize_correction_rule(
        "2025-02-10_Vattenfall.pdf",
        "Vattenfall Stromrechnung",
        "Finance",
        "Housing/Utilities",
        api_key="sk-test",
    )
    assert "Vattenfall" in rule_text
    assert keywords == ["vattenfall", "stromrechnung", "abschlag"]


@pytest.mark.asyncio
@patch("src.llm.litellm.acompletion")
async def test_synthesize_correction_rule_llm_failure_falls_back(mock_acompletion) -> None:
    mock_acompletion.side_effect = RuntimeError("API offline")
    rule_text, keywords = await synthesize_correction_rule(
        "2025-01-01_TK_Beitragsbescheid.pdf",
        "Techniker Krankenkasse Beitragsbescheid",
        "Finance",
        "Health",
        api_key="sk-test",
    )
    assert "Health" in rule_text
    assert len(keywords) >= 1


@pytest.mark.asyncio
@patch("src.llm.litellm.acompletion")
async def test_analyze_with_llm_injects_learned_rules_and_fixes_is_new(mock_acompletion) -> None:
    mock_resp = MagicMock()
    mock_resp.choices = [MagicMock()]
    mock_resp.choices[0].message.content = json.dumps(
        {
            "year": "2025",
            "month": "04",
            "day": "01",
            "title": "Strom_Abschlag",
            "suggested_category": "housing/utilities",
            "is_new_category": True,  # LLM mistakenly marked existing folder as new
            "alternative_1": "Finance",
            "alternative_2": "Misc",
        }
    )
    mock_acompletion.return_value = mock_resp

    rule = CorrectionRule(
        id="r1",
        created_at="2025-01-01T00:00:00+00:00",
        wrong_category="Finance",
        correct_category="Housing/Utilities",
        rule="Vattenfall Rechnungen nach Housing/Utilities ablegen.",
        keywords=["vattenfall", "strom"],
    )

    meta = await analyze_with_llm(
        "Vattenfall Strom Abschlag",
        ["Finance", "Housing/Utilities", "Misc"],
        api_key="test-key",
        learned_rules=[rule],
    )
    assert meta.suggested_category == "Housing/Utilities"
    assert meta.is_new_category is False

    sent_user_msg = mock_acompletion.call_args.kwargs["messages"][1]["content"]
    assert "Gelernte Regeln" in sent_user_msg
    assert "Housing/Utilities" in sent_user_msg
    assert "vattenfall" in sent_user_msg


@pytest.mark.asyncio
@patch("src.pipeline.wait_for_stable_file", return_value=True)
@patch("src.pipeline.has_text", return_value=True)
@patch("src.pipeline.extract_text", return_value="Vattenfall Stromrechnung Jahresabrechnung")
@patch("src.pipeline.generate_preview", return_value=b"\xff\xd8\xff\xe0jpeg")
@patch("src.pipeline.scan_categories", return_value=["Finance", "Housing/Utilities"])
@patch("src.pipeline.analyze_with_llm")
async def test_pipeline_passes_relevant_learned_rules_to_llm(
    mock_llm, mock_scan, mock_preview, mock_extract, mock_has_text, mock_wait,
    mock_settings,
) -> None:
    store = StateStore(
        mock_settings.data_dir / "state.json",
        mock_settings.data_dir / "previews",
    )
    await store.add_rule(
        correct_category="Housing/Utilities",
        wrong_category="Finance",
        rule="Vattenfall Dokumente gehören nach Housing/Utilities.",
        keywords=["vattenfall", "stromrechnung"],
    )

    mock_llm.return_value = DocumentMetadata(
        year="2025",
        month="05",
        day="10",
        title="Vattenfall_Bill",
        suggested_category="Housing/Utilities",
        is_new_category=False,
        alternative_1="Finance",
        alternative_2="Housing/Utilities",
    )

    notifier = NtfyNotifier(mock_settings)
    notifier.send_auto_filed = AsyncMock()
    notifier.send_decision_request = AsyncMock()
    notifier.send_error = AsyncMock()

    pdf_path = mock_settings.inbox_dir / "scan.pdf"
    pdf_path.write_bytes(b"%PDF-1.4 content")

    await process_file(pdf_path, mock_settings, notifier, {}, store=store)

    assert "learned_rules" in mock_llm.call_args.kwargs
    assert mock_llm.call_args.kwargs["learned_rules"][0].correct_category == "Housing/Utilities"
    assert len(store.activities) == 1
    assert store.activities[0].status == "auto_filed"
