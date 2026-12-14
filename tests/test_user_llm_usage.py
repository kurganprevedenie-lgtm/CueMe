"""Учёт расхода нейронок по каждому пользователю (таблица user_llm_usage)."""
import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

import llm_usage
import storage


@pytest.fixture(autouse=True)
def clean_totals():
    llm_usage.drain_user_usage()
    yield
    llm_usage.drain_user_usage()


def _call(status=200, usage=None):
    req = llm_usage.request_start("Groq", "openai/gpt-oss-120b", "variants")
    default = {"prompt_tokens": 100, "completion_tokens": 40,
               "completion_tokens_details": {"reasoning_tokens": 15},
               "prompt_tokens_details": {"cached_tokens": 0}}
    body = {"model": "openai/gpt-oss-120b", "usage": default if usage is None else usage}
    llm_usage.request_end(req, 12.0, response=httpx.Response(status, json=body))


def test_tokens_are_attributed_to_user(tmp_path):
    with llm_usage.action_scope("user", "telegram_update", user_id=42):
        _call()
        _call(status=429, usage={})
    rows = llm_usage.drain_user_usage()
    assert len(rows) == 1
    user, day, origin, calls, ok, i, o, r, cost = rows[0]
    assert (user, origin, calls, ok, i, o, r) == ("42", "user", 2, 1, 100, 40, 15)
    assert cost == pytest.approx((100 * 0.15 + 40 * 0.60) / 1e6)
    assert llm_usage.drain_user_usage() == []


def test_journal_still_has_no_user_id(tmp_path):
    with llm_usage.action_scope("user", "telegram_update", user_id=424242):
        _call()
    path = llm_usage.usage_dir() / "usage.jsonl"
    text = path.read_text()
    assert "424242" not in text and "user_id" not in text


def test_no_user_no_accounting():
    with llm_usage.action_scope("unattributed", "direct_llm_call"):
        _call()
    _call()  # вообще без действия
    assert llm_usage.drain_user_usage() == []


def test_background_attributed_to_owner():
    @llm_usage.background_usage
    async def rebuild(owner):
        llm_usage.set_action_user(owner)
        _call()

    asyncio.run(rebuild("77"))
    assert [(r[0], r[2]) for r in llm_usage.drain_user_usage()] == [("77", "background")]


def test_middleware_takes_user_from_event():
    seen = []

    async def handler(event, data):
        _call()
        seen.append(1)

    event = SimpleNamespace(from_user=SimpleNamespace(id=9))
    asyncio.run(llm_usage.UsageActionMiddleware()(handler, event, {}))
    assert [r[0] for r in llm_usage.drain_user_usage()] == ["9"]


def test_restore_adds_back():
    with llm_usage.action_scope("user", "x", user_id=1):
        _call()
    rows = llm_usage.drain_user_usage()
    llm_usage.restore_user_usage(rows)
    llm_usage.restore_user_usage(rows)
    assert llm_usage.drain_user_usage()[0][3] == 2


# ── bot.db ────────────────────────────────────────────────────────────────────

@pytest.fixture()
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "DB_PATH", tmp_path / "test.db")
    storage.init_db()


def test_storage_accumulates_and_sums(db):
    storage.add_user_llm_usage([("1", "2026-12-13", "user", 3, 2, 100, 50, 10, 0.001)])
    storage.add_user_llm_usage([("1", "2026-12-14", "user", 1, 1, 10, 5, 0, 0.0),
                                ("1", "2026-12-14", "background", 2, 2, 200, 80, 0, 0.0),
                                ("2", "2026-12-14", "user", 1, 1, 5, 5, 0, 0.0)])
    storage.add_user_llm_usage([("1", "2026-12-14", "user", 1, 0, 0, 0, 0, 0.0)])
    total = storage.get_user_llm_usage("1")
    assert total["api_calls"] == 7 and total["input_tokens"] == 310 and total["total_tokens"] == 445
    assert storage.get_user_llm_usage("1", since_day="2026-12-14")["api_calls"] == 4
    assert storage.get_user_llm_usage("nobody")["api_calls"] == 0
    top = storage.top_llm_users("2026-12-14")
    assert [r["telegram_id"] for r in top] == ["1", "2"] and top[0]["total_tokens"] == 295


def test_flush_writes_and_keeps_rows_on_failure(db, monkeypatch):
    import app_state
    with llm_usage.action_scope("user", "x", user_id=5):
        _call()
    app_state._flush_user_llm_usage_once()
    assert storage.get_user_llm_usage("5")["input_tokens"] == 100

    with llm_usage.action_scope("user", "x", user_id=5):
        _call()
    def broken(rows):
        raise RuntimeError("db locked")
    monkeypatch.setattr(storage, "add_user_llm_usage", broken)
    app_state._flush_user_llm_usage_once()
    assert llm_usage.drain_user_usage()[0][5] == 100  # строка вернулась в память


# ── /tokens ───────────────────────────────────────────────────────────────────

def test_tokens_table_format(db):
    from handlers import admin_tools
    storage.upsert_user("1", "user1")
    storage.add_user_llm_usage([
        ("1", "2026-12-14", "user", 10, 9, 30_000, 10_000, 0, 0.0),
        ("1", "2026-12-14", "background", 4, 4, 50_000, 10_000, 0, 0.0),
        ("2", "2026-12-14", "user", 3, 3, 2_000, 500, 0, 0.0),
    ])
    rows = storage.top_llm_users("2026-12-14")
    totals = storage.llm_usage_totals("2026-12-14")
    assert totals == {"users": 2, "api_calls": 17, "total_tokens": 102_500}
    text = admin_tools._format_tokens_table(rows, totals, 1)
    assert "<pre>" in text and "100.0k" in text and " 60%" in text and "2.5k" in text
    assert "данных пока нет" in admin_tools._format_tokens_table([], totals, 7)
