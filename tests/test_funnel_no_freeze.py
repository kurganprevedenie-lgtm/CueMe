"""Проход напоминаний не должен останавливать бота (инцидент 2026-12-28)."""
import asyncio
import random
import threading
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

import pytest

import main  # noqa: F401
import storage
from handlers import referrals_gate as rg

NOW = datetime(2026, 12, 28, 16, 30, tzinfo=timezone.utc)


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "DB_PATH", str(tmp_path / "t.db"))
    storage.init_db()
    rg._funnel_hour_cache.clear()
    yield storage
    rg._funnel_hour_cache.clear()


def _msg(owner, n, date, direction="out", chat="chat"):
    storage.save_business_message(
        connection_id=f"c{owner}", owner_user_id=owner, chat_ref=chat, direction=direction,
        text="x", date=date, tg_message_id=n, raw_meta="{}",
    )


def _row(tid, stage=None, count=0, sent=None, blocked=0, created=NOW - timedelta(days=5)):
    return {"telegram_id": tid, "created_at": created.isoformat(), "blocked_bot": blocked,
            "funnel_reminder_stage": stage, "funnel_reminder_count": count, "funnel_reminder_sent_at": sent}


def test_active_hour_same_as_python_count(db):
    rnd = random.Random(7)
    hours = [rnd.choice([3, 9, 21, 21, 22]) for _ in range(300)]
    for i, h in enumerate(hours):
        _msg("1", i, datetime(2026, 12, 1, h, i % 60, tzinfo=timezone.utc).isoformat())
    for i in range(400):  # входящие и битые даты не считаются
        _msg("1", 1000 + i, datetime(2026, 12, 1, 5, tzinfo=timezone.utc).isoformat(), "in")
        _msg("1", 2000 + i, "broken")
    assert storage.get_user_typical_active_hour_utc("1") == Counter(hours).most_common(1)[0][0]
    assert storage.get_user_typical_active_hour_utc("nobody") is None


def test_active_hour_is_cached_but_missing_one_expires_sooner(monkeypatch):
    rg._funnel_hour_cache.clear()
    calls, clock = [], [1000.0]
    monkeypatch.setattr(rg, "time", NS(monotonic=lambda: clock[0]))
    monkeypatch.setattr(rg, "get_user_typical_active_hour_utc", lambda t: calls.append(t) or (9 if t == "a" else None))
    for _ in range(3):
        assert rg._funnel_active_hour("a") == 9
        assert rg._funnel_active_hour("b") is None
    assert calls == ["a", "b"]
    clock[0] += rg._FUNNEL_HOUR_NONE_TTL_SEC + 1
    rg._funnel_active_hour("a"), rg._funnel_active_hour("b")
    assert calls == ["a", "b", "b"]
    clock[0] += rg._FUNNEL_HOUR_TTL_SEC + 1
    rg._funnel_active_hour("a")
    assert calls[-1] == "a"
    rg._funnel_hour_cache.clear()


def _patch_bond(monkeypatch, contact, hour):
    looked = []
    monkeypatch.setattr(rg, "get_latest_business_connection",
                        lambda t: {"is_enabled": 1, "created_at": (NOW - timedelta(days=9)).isoformat()})
    monkeypatch.setattr(rg, "get_trial_used", lambda t: 3)
    monkeypatch.setattr(rg, "_funnel_active_hour", lambda t: hour)
    monkeypatch.setattr(rg, "get_best_active_contact_for_funnel", lambda t, **k: looked.append(t) or contact)
    return looked


@pytest.mark.parametrize("sent_hours_ago", [None, 2, 30, 59, 61, 90])
@pytest.mark.parametrize("hour", [2, 10, 16, 17, None])
def test_only_due_sends_exactly_when_full_plan_does(monkeypatch, sent_hours_ago, hour):
    contact = {"contact_id": 1, "total": 50}
    looked = _patch_bond(monkeypatch, contact, hour)
    for tid in map(str, range(1, 40)):
        sent = None if sent_hours_ago is None else (NOW - timedelta(hours=sent_hours_ago)).isoformat()
        row = _row(tid, "bond" if sent else None, 2 if sent else 0, sent)
        full = rg._funnel_plan(row, NOW)
        looked.clear()
        due = rg._funnel_plan(row, NOW, True)
        if full["send_at"] <= NOW:
            assert due == full
        else:
            assert due["stage"] is None and not due["reset"] and looked == []


def test_broken_start_date_does_not_break_pass(monkeypatch):
    _patch_bond(monkeypatch, {"contact_id": 1, "total": 50}, 16)
    monkeypatch.setattr(rg, "get_latest_business_connection", lambda t: {"is_enabled": 1, "created_at": "broken"})
    plan = rg._funnel_plan(_row("1"), NOW, True)
    assert plan["stage"] is None and plan["skip"] == "битая дата начала стадии"


def test_pass_keeps_event_loop_responsive(db, monkeypatch):
    """Медленная база (0,05 с на юзера) не должна задерживать остальное."""
    for i in range(12):
        storage.upsert_user(str(i + 1), f"u{i}")
    storage.mark_bot_blocked("12")
    threads, seen = set(), []

    def slow_plan(row, now, only_due=False):
        assert only_due
        threads.add(threading.get_ident())
        seen.append(row["telegram_id"])
        time.sleep(0.05)
        return {"stage": None, "reset": False}

    monkeypatch.setattr(rg, "_funnel_plan", slow_plan)

    async def run():
        worst, stop = 0.0, False

        async def ticker():
            nonlocal worst
            while not stop:
                t = time.monotonic()
                await asyncio.sleep(0.005)
                worst = max(worst, time.monotonic() - t)

        task = asyncio.create_task(ticker())
        await asyncio.sleep(0)
        await rg._check_funnel_reminders(None)
        stop = True
        await task
        return worst

    worst = asyncio.run(run())
    assert sorted(seen, key=int) == [str(i) for i in range(1, 12)]  # заблокировавший пропущен
    assert threading.get_ident() not in threads
    assert worst < 0.3  # весь проход ≥ 0,55 с


def test_due_user_gets_reminder_and_state_saved(db, monkeypatch):
    storage.upsert_user("5", "u")
    sent = []
    monkeypatch.setattr(rg, "_funnel_plan", lambda row, now, only_due=False: {
        "stage": "trial", "reset": False, "send_at": now, "count": 0, "bond_contact": None})

    async def no_premium(bot, tid):
        return False

    class Bot:
        async def send_message(self, chat_id, text, **kw):
            sent.append(chat_id)

    monkeypatch.setattr(rg, "_is_premium", no_premium)
    asyncio.run(rg._check_funnel_reminders(Bot()))
    row = storage.get_users_for_funnel_scan()[0]
    assert sent == [5]
    assert (row["funnel_reminder_stage"], row["funnel_reminder_count"]) == ("trial", 1)


def _days_between_sends(monkeypatch, stage_of_day):
    """Гоняет план каждые 15 минут 20 суток, возвращает паузы между отправками (дни)."""
    contact = {"contact_id": 1, "total": 50}
    gaps = []
    for tid in map(str, range(1, 15)):
        _patch_bond(monkeypatch, contact, 16 if int(tid) % 2 else None)
        row, sends = _row(tid, created=NOW - timedelta(days=9)), []
        for step in range(20 * 96):
            t = NOW + timedelta(minutes=15 * step)
            monkeypatch.setattr(rg, "get_trial_used", lambda _, d=step // 96: stage_of_day(d))
            plan = rg._funnel_plan(row, t, True)
            if plan["stage"] and plan["send_at"] <= t:
                sends.append(t)
                row = {**row, "funnel_reminder_stage": plan["stage"],
                       "funnel_reminder_count": plan["count"] + 1, "funnel_reminder_sent_at": t.isoformat()}
        gaps += [(b.date() - a.date()).days for a, b in zip(sends, sends[1:])]
    return gaps


def test_reminders_come_every_three_days(monkeypatch):
    assert set(_days_between_sends(monkeypatch, lambda day: 3)) == {3}


def test_stage_change_does_not_shorten_the_pause(monkeypatch):
    # стадия меняется каждый день: триал ↔ разбор
    assert min(_days_between_sends(monkeypatch, lambda day: day % 2)) >= 3


def test_reset_keeps_time_of_last_reminder(db, monkeypatch):
    storage.upsert_user("5", "u")
    sent_at = (NOW - timedelta(days=1)).isoformat()
    storage.set_funnel_reminder_state("5", "bond", 4, sent_at)
    monkeypatch.setattr(rg, "_funnel_plan", lambda row, now, only_due=False: {"stage": None, "reset": True})
    asyncio.run(rg._check_funnel_reminders(None))
    row = storage.get_users_for_funnel_scan()[0]
    assert (row["funnel_reminder_stage"], row["funnel_reminder_count"], row["funnel_reminder_sent_at"]) == (None, 0, sent_at)
