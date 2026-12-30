"""Tests for StateStore persistence, rule ranking, and preview cache."""

import pytest
from pathlib import Path

from src.models import DocumentMetadata
from src.store import StateStore


def _sample_metadata(suggested: str = "NewFolder") -> DocumentMetadata:
    return DocumentMetadata(
        year="2025",
        month="03",
        day="15",
        title="Sample_Doc",
        suggested_category=suggested,
        is_new_category=True,
        alternative_1="Finance",
        alternative_2="Misc",
    )


@pytest.mark.asyncio
async def test_persistence_and_restore_pending(tmp_path: Path) -> None:
    pending_dir = tmp_path / "pending"
    pending_dir.mkdir()
    real_pdf = pending_dir / "2025-03-15_Sample_Doc.pdf"
    real_pdf.write_bytes(b"%PDF-1.4 sample")

    state_path = tmp_path / "data" / "state.json"
    previews_dir = tmp_path / "data" / "previews"

    store1 = StateStore(state_path, previews_dir)
    await store1.add_pending(
        real_pdf.name,
        _sample_metadata(),
        original_filename="scan.pdf",
        text_excerpt="Rechnung Vattenfall Strom",
    )
    await store1.add_pending("missing.pdf", _sample_metadata())
    await store1.record_activity(
        filename="2025-01-01_Bill.pdf",
        status="auto_filed",
        category="Utilities",
        text_excerpt="Vattenfall Abschlag",
    )
    rule = await store1.add_rule(
        correct_category="Finance/Energy",
        wrong_category="Utilities",
        rule="Vattenfall Rechnungen nach Finance/Energy ablegen.",
        keywords=["vattenfall", "strom"],
        source_filename="2025-01-01_Bill.pdf",
    )

    # Reload from disk into a fresh store
    restored_pending: dict[str, DocumentMetadata] = {}
    store2 = StateStore(state_path, previews_dir, pending_decisions=restored_pending)
    count = store2.restore_persisted_pending(pending_dir)

    assert count == 1
    assert real_pdf.name in restored_pending
    assert "missing.pdf" not in store2.pending_meta
    assert len(store2.activities) == 1
    assert len(store2.rules) == 1
    assert store2.rules[0].id == rule.id


@pytest.mark.asyncio
async def test_rule_deduplication_and_deletion(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.json", tmp_path / "previews")
    r1 = await store.add_rule(
        correct_category="Taxes",
        wrong_category="Misc",
        rule="Finanzamt Bescheide nach Taxes.",
        keywords=["finanzamt"],
    )
    r2 = await store.add_rule(
        correct_category="Taxes",
        wrong_category="Misc",
        rule="Finanzamt Bescheide nach Taxes.",
        keywords=["steuerbescheid", "finanzamt"],
    )
    assert r1.id == r2.id
    assert len(store.rules) == 1
    assert set(store.rules[0].keywords) == {"finanzamt", "steuerbescheid"}

    assert await store.delete_rule(r1.id) is True
    assert await store.delete_rule("nonexistent") is False
    assert store.rules == []


@pytest.mark.asyncio
async def test_select_relevant_rules_ranking(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.json", tmp_path / "previews")
    await store.add_rule(
        correct_category="Health",
        rule="Zahnarzt Rechnungen nach Health.",
        keywords=["zahnarzt", "dental"],
        source_filename="dentist.pdf",
    )
    energy_rule = await store.add_rule(
        correct_category="Housing/Energy",
        wrong_category="Finance",
        rule="Vattenfall Stromrechnungen nach Housing/Energy.",
        keywords=["vattenfall", "stromverbrauch"],
        source_filename="vattenfall.pdf",
    )

    selected = store.select_relevant_rules(
        "Ihre aktuelle Vattenfall Jahresabrechnung über Stromverbrauch",
        ["Finance", "Housing/Energy", "Health"],
        limit=1,
    )
    assert len(selected) == 1
    assert selected[0].id == energy_rule.id


@pytest.mark.asyncio
async def test_preview_cache_roundtrip(tmp_path: Path) -> None:
    pdf_path = tmp_path / "doc.pdf"
    pdf_path.write_bytes(b"%PDF-1.4 dummy")
    store = StateStore(tmp_path / "state.json", tmp_path / "previews")

    store.cache_preview_bytes(pdf_path, b"\xff\xd8\xff\xe0cached")
    loaded = await store.get_or_create_preview(pdf_path)
    assert loaded == b"\xff\xd8\xff\xe0cached"


@pytest.mark.asyncio
async def test_pubsub_notify_without_disk_io_and_close(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    store = StateStore(state_path, tmp_path / "previews")
    q = store.subscribe()

    new_version = store.notify_change("inbox")
    assert new_version == 2
    assert not state_path.exists()

    event = q.get_nowait()
    assert event == {"version": 2, "reason": "inbox"}

    # Bounded queue drops oldest entry on overflow instead of raising
    for i in range(40):
        store.notify_change(f"burst-{i}")
    assert q.qsize() == 32
    oldest = q.get_nowait()
    assert oldest is not None
    assert oldest["reason"] == "burst-8"

    # Closing wakes active subscribers with None and immediately marks new ones closed
    store.close_subscribers()
    items = []
    while not q.empty():
        items.append(q.get_nowait())
    assert items[-1] is None

    late_q = store.subscribe()
    assert late_q.get_nowait() is None
    store.unsubscribe(q)
    store.unsubscribe(late_q)
