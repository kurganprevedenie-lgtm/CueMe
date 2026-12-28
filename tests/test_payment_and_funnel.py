import asyncio
import sqlite3
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from aiogram import Bot
from aiogram.types import Update

import funnel
import main
import storage
from handlers import stars_tribute, subscription


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "DB_PATH", tmp_path / "bot.db")
    storage.init_db()
    return storage


@pytest.fixture
def sent(monkeypatch):
    """Настоящий диспетчер, вместо Telegram — список отправленных методов."""
    out = []

    async def call(self, method, request_timeout=None):
        out.append(method)
        return True
    monkeypatch.setattr(Bot, "__call__", call)
    return out


def _events(db, *types):
    with db._conn() as conn:
        rows = conn.execute("SELECT event_type, meta FROM events ORDER BY id").fetchall()
    return [(r[0], r[1]) for r in rows if not types or r[0] in types]


def _feed(uid=1, **event):
    now = int(datetime.now(timezone.utc).timestamp())
    chat = {"id": uid, "type": "private"}
    user = {"id": uid, "is_bot": False, "first_name": "A"}
    if "my_chat_member" in event:
        raw = {"my_chat_member": {"chat": chat, "from": user, "date": now, **event["my_chat_member"]}}
    else:
        raw = {"message": {"message_id": 5, "date": now, "chat": chat, "from": user, **event}}

    async def run():
        bot = Bot("123:TEST")
        await main.dp.feed_update(bot, Update.model_validate({"update_id": 1, **raw}, context={"bot": bot}))
    asyncio.run(run())


def _payment(charge="ch1"):
    return {"currency": "XTR", "total_amount": 50, "invoice_payload": "stars:week:1:x",
            "telegram_payment_charge_id": charge, "provider_payment_charge_id": ""}


def test_payment_survives_missing_gender(db, sent):
    db.upsert_user("1", "user1")
    db.get_or_create_contact("1", "from1", "Аня")
    assert db.get_gender("1") is None and db.list_contacts("1")
    _feed(successful_payment=_payment())
    assert db.get_stars_premium_until("1") > datetime.now(timezone.utc) + timedelta(days=6)
    assert ("stars_payment", "week:50") in _events(db)


def test_payment_and_premium_are_saved_together(db):
    until = datetime.now(timezone.utc) + timedelta(days=7)
    assert db.record_star_payment("7", "week", 50, "c", False, until)
    assert db.get_stars_premium_until("7") == until  # без отдельного вызова
    assert not db.record_star_payment("7", "week", 50, "c", False, until + timedelta(days=7))
    assert db.get_stars_premium_until("7") == until


def test_failed_premium_write_rolls_back_payment(db):
    with db._conn() as conn:
        conn.execute("CREATE TRIGGER t BEFORE INSERT ON users BEGIN SELECT RAISE(FAIL, 'сбой'); END")
    until = datetime.now(timezone.utc) + timedelta(days=7)
    with pytest.raises(sqlite3.Error):
        db.record_star_payment("8", "week", 50, "c8", False, until)
    with db._conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM star_payments").fetchone()[0] == 0
        conn.execute("DROP TRIGGER t")
    assert db.record_star_payment("8", "week", 50, "c8", False, until)  # повтор доставки спасает оплату


def test_block_and_unblock_are_dated_once(db, sent):
    db.upsert_user("1", "user1")
    member = {"user": {"id": 123, "is_bot": True, "first_name": "B"}}
    ok, kicked = {**member, "status": "member"}, {**member, "status": "kicked", "until_date": 0}
    _feed(my_chat_member={"old_chat_member": ok, "new_chat_member": kicked})
    db.mark_bot_blocked("1")  # следующая неудачная отправка — уже не событие
    assert _events(db, "bot_blocked", "bot_unblocked") == [("bot_blocked", "kicked")]
    assert db.get_last_event_time("1") is None  # блокировка — не активность в боте
    _feed(my_chat_member={"old_chat_member": kicked, "new_chat_member": ok})
    assert _events(db, "bot_blocked", "bot_unblocked")[-1] == ("bot_unblocked", "unblocked")


def test_silent_message_is_recorded_without_its_text(db, sent):
    db.upsert_user("1", "user1")
    _feed(text="секретный текст переписки")
    assert _events(db, "msg_unhandled") == [("msg_unhandled", "text")]
    assert "секретный" not in str(_events(db))


def test_first_start_source_only_for_new_people(db, sent):
    entities = [{"type": "bot_command", "offset": 0, "length": 6}]
    _feed(text="/start tt", entities=entities)
    _feed(text="/start other", entities=entities)
    assert _events(db, "first_start") == [("first_start", "tt")]


@pytest.mark.parametrize("payload,source", [("", "direct"), ("refABC123", "ref"), ("giveaway", "giveaway"), ("а б", "other")])
def test_start_source(payload, source):
    assert funnel.start_source(payload) == source


def test_paywall_and_clicks(db, monkeypatch):
    monkeypatch.setattr(subscription, "_start_payment_watch", lambda *a: None)

    async def noop(*a, **kw):
        pass
    msg = SimpleNamespace(answer=noop, edit_text=noop, bot=object(), chat=SimpleNamespace(id=1))
    asyncio.run(subscription._send_paywall(msg, "t", kind="quota"))
    call = SimpleNamespace(answer=noop, message=msg, from_user=SimpleNamespace(id=1), data="stars_menu")
    asyncio.run(stars_tribute.cb_stars_menu(call))
    assert _events(db) == [("paywall_shown", "quota"), ("pay_click", "stars_menu")]


def test_event_failure_does_not_break_the_bot(monkeypatch):
    def boom(*a):
        raise sqlite3.OperationalError("locked")
    monkeypatch.setattr(storage, "record_event", boom)
    asyncio.run(funnel.track(1, "paywall_shown"))


def test_polling_asks_for_block_updates():
    import inspect
    assert '"my_chat_member"' in inspect.getsource(main._start_polling)
