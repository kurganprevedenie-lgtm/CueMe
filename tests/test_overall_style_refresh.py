"""Общий портрет (overall_style) пересобирается фоном не после каждой
пересборки контакта, а не чаще OVERALL_STYLE_REFRESH_HOURS на пользователя."""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest

import main  # noqa: F401 — порядок регистрации обработчиков
import app_state
import storage
from handlers import cards


def _setup_rebuild(monkeypatch, updated_at):
    monkeypatch.setattr(cards, "_rebuilding", set())
    monkeypatch.setattr(cards, "_rebuild_checking", set())
    monkeypatch.setattr(app_state, "_rebuild_trial_jobs", set())
    monkeypatch.setattr(cards, "_background_rebuild_tier", lambda owner: "premium")
    monkeypatch.setattr(cards, "_rebuild_on_cooldown", lambda _: False)
    monkeypatch.setattr(cards, "get_my_style_last_rebuild_count", lambda _: 0)
    monkeypatch.setattr(cards, "count_biz_messages_for_contact", lambda *_: 1000)
    monkeypatch.setattr(cards, "get_my_style_per_contact", lambda _: "existing")
    monkeypatch.setattr(cards, "_refresh_samples", lambda *_: None)
    monkeypatch.setattr(cards, "get_style_card_updated_at", lambda _: updated_at)
    monkeypatch.setattr(cards, "get_all_per_contact_style_cards", lambda _: [{"card": "c"}])

    async def rebuild(owner, contact):
        return True
    monkeypatch.setattr(cards, "_rebuild_contact", rebuild)

    built, saved = [], []

    async def build(per_contact):
        built.append(per_contact)
        return "портрет"
    monkeypatch.setattr(cards, "build_overall_style", build)
    monkeypatch.setattr(cards, "save_style_card", lambda owner, text: saved.append((owner, text)))
    return built, saved


@pytest.mark.parametrize("age_hours, expected_builds", [(None, 1), (1, 0), (23.9, 0), (24.1, 1)])
def test_background_rebuild_refreshes_overall_style_at_most_daily(monkeypatch, age_hours, expected_builds):
    monkeypatch.setattr(cards, "OVERALL_STYLE_REFRESH_HOURS", 24.0)
    updated = None if age_hours is None else datetime.now(timezone.utc) - timedelta(hours=age_hours)
    built, saved = _setup_rebuild(monkeypatch, updated)
    asyncio.run(cards._maybe_rebuild("42", 7))
    assert len(built) == expected_builds
    assert len(saved) == expected_builds


def test_zero_refresh_hours_keeps_old_behaviour(monkeypatch):
    monkeypatch.setattr(cards, "OVERALL_STYLE_REFRESH_HOURS", 0.0)
    built, _ = _setup_rebuild(monkeypatch, datetime.now(timezone.utc))
    asyncio.run(cards._maybe_rebuild("42", 7))
    assert len(built) == 1


def test_style_card_updated_at_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "DB_PATH", tmp_path / "t.db")
    storage.init_db()
    assert storage.get_style_card_updated_at("u1") is None
    before = datetime.now(timezone.utc)
    storage.save_style_card("u1", "мой голос")
    got = storage.get_style_card_updated_at("u1")
    assert got is not None and got.tzinfo is not None
    assert before - timedelta(seconds=5) <= got <= datetime.now(timezone.utc) + timedelta(seconds=5)
