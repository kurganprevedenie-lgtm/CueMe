"""Карточки контакта: фон пересобирает раз в BACKGROUND_REBUILD_THRESHOLD (150)
сообщений, а при обращении пользователя — сразу, если накопилось
ON_DEMAND_REBUILD_THRESHOLD (30)+ новых. При лимите остаются прежние карточки."""
import asyncio

import pytest

import main  # noqa: F401 — порядок регистрации обработчиков
import app_state
from handlers import cards
from llm import RateLimitError


@pytest.fixture
def contact(monkeypatch):
    state = {"last": 100, "total": 100, "card": "старая карточка", "rebuilds": 0, "notified": 0}
    monkeypatch.setattr(cards, "_rebuilding", set())
    monkeypatch.setattr(cards, "_rebuild_checking", set())
    monkeypatch.setattr(cards, "ON_DEMAND_REBUILD_THRESHOLD", 30)
    monkeypatch.setattr(cards, "BACKGROUND_REBUILD_THRESHOLD", 150)
    monkeypatch.setattr(cards, "get_my_style_per_contact", lambda _: state["card"])
    monkeypatch.setattr(cards, "get_my_style_last_rebuild_count", lambda _: state["last"])
    monkeypatch.setattr(cards, "count_biz_messages_for_contact", lambda *_: state["total"])

    async def rebuild(owner, contact_id):
        state["rebuilds"] += 1
        state["last"] = state["total"]
        return True
    monkeypatch.setattr(cards, "_rebuild_contact", rebuild)
    return state


def _notify(state):
    async def notify():
        state["notified"] += 1
    return notify


@pytest.mark.parametrize("new, expected", [(0, False), (29, False), (30, True), (149, True)])
def test_on_demand_rebuild_only_when_stale(contact, new, expected):
    contact["total"] = contact["last"] + new
    assert asyncio.run(cards.refresh_contact_cards_if_stale("42", 7, notify=_notify(contact))) is expected
    assert contact["rebuilds"] == int(expected)
    assert contact["notified"] == int(expected)  # «обновляю…» только если правда пересобираем


def test_on_demand_skips_first_build_and_running_rebuild(contact, monkeypatch):
    contact["total"] = contact["last"] + 100
    contact["card"] = None  # первой сборкой занимаются _gen_* и фон
    assert asyncio.run(cards.refresh_contact_cards_if_stale("42", 7)) is False
    contact["card"] = "есть"
    cards._rebuilding.add(7)  # фон уже пересобирает — не дублируем
    assert asyncio.run(cards.refresh_contact_cards_if_stale("42", 7)) is False
    assert contact["rebuilds"] == 0


def test_on_demand_keeps_old_cards_on_rate_limit(contact, monkeypatch):
    contact["total"] = contact["last"] + 40

    async def limited(owner, contact_id):
        raise RateLimitError("429")
    monkeypatch.setattr(cards, "_rebuild_contact", limited)
    assert asyncio.run(cards.refresh_contact_cards_if_stale("42", 7)) is False
    assert 7 not in cards._rebuilding  # слот освобождён


def test_on_demand_disabled_with_zero(contact, monkeypatch):
    monkeypatch.setattr(cards, "ON_DEMAND_REBUILD_THRESHOLD", 0)
    contact["total"] = contact["last"] + 500
    assert asyncio.run(cards.refresh_contact_cards_if_stale("42", 7)) is False


@pytest.mark.parametrize("new, expected_rebuilds", [(50, 0), (149, 0), (150, 1)])
def test_background_waits_for_150_new_messages(contact, monkeypatch, new, expected_rebuilds):
    contact["total"] = contact["last"] + new
    monkeypatch.setattr(app_state, "_rebuild_trial_jobs", set())
    monkeypatch.setattr(cards, "_background_rebuild_tier", lambda owner: "premium")
    monkeypatch.setattr(cards, "_rebuild_on_cooldown", lambda _: False)
    monkeypatch.setattr(cards, "_refresh_samples", lambda *_: None)
    monkeypatch.setattr(cards, "_overall_style_due", lambda _: False)
    asyncio.run(cards._maybe_rebuild("42", 7))
    assert contact["rebuilds"] == expected_rebuilds
