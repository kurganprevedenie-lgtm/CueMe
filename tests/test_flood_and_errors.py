"""Инцидент 2026-12-14: flood control Telegram от пачек пересланных сообщений,
лишние уведомления из обработчика ошибок, гонка создания контакта."""
import asyncio
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.methods import SendMessage

import main  # noqa: F401 — порядок регистрации обработчиков
import app_state
import storage
import tg_flood
from handlers import reply

METHOD = SendMessage(chat_id=1, text="x")


def _flood(seconds):
    return TelegramRetryAfter(method=METHOD, message="Flood control exceeded", retry_after=seconds)


# ── FloodRetry ────────────────────────────────────────────────────────────────

def _run_middleware(outcomes):
    """outcomes — по одному на попытку: исключение или результат."""
    calls, slept = [], []

    async def make_request(bot, method):
        calls.append(method)
        item = outcomes[len(calls) - 1]
        if isinstance(item, Exception):
            raise item
        return item

    async def sleep(seconds):
        slept.append(seconds)

    mw = tg_flood.FloodRetry(sleep=sleep)
    result = asyncio.run(mw(make_request, None, METHOD))
    return result, len(calls), slept


def test_short_flood_is_waited_out_and_retried():
    assert _run_middleware([_flood(4), "ok"]) == ("ok", 2, [4])


def test_retries_are_bounded():
    with pytest.raises(TelegramRetryAfter):
        _run_middleware([_flood(1), _flood(1), _flood(1), "never"])


def test_long_flood_is_not_waited():
    with pytest.raises(TelegramRetryAfter):
        _run_middleware([_flood(60), "never"])


def test_other_errors_pass_through_without_retry():
    with pytest.raises(TelegramBadRequest):
        _run_middleware([TelegramBadRequest(method=METHOD, message="bad"), "never"])


# ── Глобальный обработчик ошибок ──────────────────────────────────────────────

class _Msg:
    def __init__(self):
        self.sent = []

    async def answer(self, text, **kw):
        self.sent.append(text)


def _event(exc):
    msg = _Msg()
    update = SimpleNamespace(callback_query=None, message=msg)
    return SimpleNamespace(exception=exc, update=update), msg


@pytest.mark.parametrize("exc", [
    _flood(4),
    TelegramForbiddenError(method=METHOD, message="Forbidden: bot was blocked by the user"),
    TelegramBadRequest(method=METHOD, message="Bad Request: message is not modified: same content"),
])
def test_error_handler_does_not_message_user_when_telegram_refuses(exc):
    event, msg = _event(exc)
    assert asyncio.run(app_state.on_unhandled_error(event)) is True
    assert msg.sent == []


def test_error_handler_still_notifies_on_regular_errors():
    event, msg = _event(RuntimeError("boom"))
    asyncio.run(app_state.on_unhandled_error(event))
    assert len(msg.sent) == 1


# ── Очередь входящих в режиме диалога ─────────────────────────────────────────

class _State:
    def __init__(self, value="ReplyHelp:waiting_for_incoming"):
        self.value = value

    async def get_state(self):
        return self.value


def _message(user_id=7):
    return SimpleNamespace(from_user=SimpleNamespace(id=user_id), forward_origin=None)


@pytest.fixture()
def queue(monkeypatch):
    monkeypatch.setattr(reply, "_incoming_busy", set())
    monkeypatch.setattr(reply, "_incoming_queue", {})


def test_burst_while_generating_becomes_one_follow_up_request(queue):
    processed = []

    async def run():
        state = _State()
        release = asyncio.Event()

        async def process(text):
            processed.append(text)
            if len(processed) == 1:
                await release.wait()

        first = asyncio.create_task(reply._serialize_incoming(_message(), state, "раз", process))
        await asyncio.sleep(0)
        for text in ("два", "три", "четыре"):
            await reply._serialize_incoming(_message(), state, text, process)
        assert processed == ["раз"]  # пачка ждёт, генераций не запускает
        release.set()
        await first

    asyncio.run(run())
    assert processed == ["раз", "Я: два\nЯ: три\nЯ: четыре"]
    assert reply._incoming_busy == set() and reply._incoming_queue == {}


def test_single_message_is_processed_immediately(queue):
    processed = []

    async def process(text):
        processed.append(text)

    asyncio.run(reply._serialize_incoming(_message(), _State(), "привет", process))
    assert processed == ["привет"]


def test_queue_dropped_when_user_left_the_mode(queue):
    processed = []

    async def run():
        state = _State()
        release = asyncio.Event()

        async def process(text):
            processed.append(text)
            await release.wait()

        first = asyncio.create_task(reply._serialize_incoming(_message(), state, "раз", process))
        await asyncio.sleep(0)
        await reply._serialize_incoming(_message(), state, "два", process)
        state.value = None  # нажал кнопку меню
        release.set()
        await first

    asyncio.run(run())
    assert processed == ["раз"]


def test_other_users_are_not_blocked(queue):
    processed = []

    async def run():
        release = asyncio.Event()

        async def slow(text):
            processed.append(text)
            await release.wait()

        async def fast(text):
            processed.append(text)

        first = asyncio.create_task(reply._serialize_incoming(_message(1), _State(), "a", slow))
        await asyncio.sleep(0)
        await reply._serialize_incoming(_message(2), _State(), "b", fast)
        assert processed == ["a", "b"]
        release.set()
        await first

    asyncio.run(run())


def test_error_in_processing_clears_the_queue(queue):
    async def boom(text):
        raise RuntimeError("x")

    with pytest.raises(RuntimeError):
        asyncio.run(reply._serialize_incoming(_message(), _State(), "раз", boom))
    assert reply._incoming_busy == set()


# ── Гонка создания контакта ───────────────────────────────────────────────────

@pytest.fixture()
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "DB_PATH", tmp_path / "test.db")
    storage.init_db()


def test_get_or_create_contact_survives_concurrent_insert(db, monkeypatch):
    """Другой поток успел создать контакт между нашим SELECT и INSERT."""
    first = storage.get_or_create_contact("owner", "user42", "Аня")
    real_conn = storage._conn

    @contextmanager
    def racing_conn():
        with real_conn() as conn:
            class Proxy:
                selects = 0

                def execute(self, sql, params=()):
                    if sql.lstrip().upper().startswith("SELECT") and Proxy.selects == 0:
                        Proxy.selects += 1
                        return conn.execute("SELECT 1 WHERE 0")  # «контакта ещё нет»
                    return conn.execute(sql, params)
            yield Proxy()

    monkeypatch.setattr(storage, "_conn", racing_conn)
    assert storage.get_or_create_contact("owner", "user42", "Аня") == first
    monkeypatch.setattr(storage, "_conn", real_conn)
    with storage._conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM contacts").fetchone()[0] == 1


def test_get_or_create_contact_creates_new(db):
    a = storage.get_or_create_contact("owner", "user1", "A")
    b = storage.get_or_create_contact("owner", "user2", "B")
    assert a != b and storage.get_or_create_contact("owner", "user1", "A") == a
