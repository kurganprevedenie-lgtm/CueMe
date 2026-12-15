"""«Первый ответ» новичку: перешли сообщение → подтекст + 3 варианта."""
import asyncio
from types import SimpleNamespace

import pytest

import storage


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "DB_PATH", tmp_path / "bot.db")
    storage.init_db()
    import main  # noqa: F401
    from handlers import reply
    calls = {"variants": 0, "subtext": 0, "charged": 0, "gate": 0}

    async def variants(incoming, style, inter, previous_variants=None, user_gender=None, **kw):
        calls["variants"] += 1
        return [("Игриво", "привет 😏"), ("Тепло", "рад тебя слышать"), ("Смело", "пойдём гулять?")]

    async def subtext(incoming, gender=None):
        calls["subtext"] += 1
        return "Она скучала и проверяет интерес."

    async def charge(bot, tid):
        calls["charged"] += 1

    async def gate(bot, target, tid, **kw):
        calls["gate"] += 1
        return False

    async def anim(bot, chat_id, mid, coro, cycle_seconds=0):
        return await coro

    monkeypatch.setattr(reply, "suggest_reply_variants", variants)
    monkeypatch.setattr(reply, "read_subtext", subtext)
    monkeypatch.setattr(reply, "_charge_trial_if_needed", charge)
    monkeypatch.setattr(reply, "_quota_gate", gate)
    monkeypatch.setattr(reply, "with_progress_animation", anim)
    return SimpleNamespace(reply=reply, calls=calls)


class Msg:
    def __init__(self):
        self.out = []
        self.chat = SimpleNamespace(id=1)
        self.message_id = 1

    async def answer(self, text, **kw):
        m = Msg()
        self.out.append(m)
        m.text = text
        return m

    async def edit_text(self, text, **kw):
        self.text = text
        self.kb = kw.get("reply_markup")


def test_first_reply_is_free_then_uses_quota(env):
    storage.upsert_user("7", "user7")
    msg = Msg()
    asyncio.run(env.reply._run_first_try(msg, None, "ахах ты пропал", 7))
    result = msg.out[0]
    assert "Между строк" in result.text and "Она скучала" in result.text
    assert "<code>привет 😏</code>" in result.text and "Подключи за минуту" in result.text
    assert env.calls["charged"] == 0 and env.calls["gate"] == 0
    assert not storage.first_try_available("7")
    # Второй раз — через обычную квоту (тут гейт закрыт → генерации нет).
    asyncio.run(env.reply._run_first_try(Msg(), None, "ещё", 7))
    assert env.calls["gate"] == 1 and env.calls["variants"] == 1


def test_subtext_failure_still_shows_variants(env, monkeypatch):
    async def boom(*a, **kw):
        raise RuntimeError("x")
    monkeypatch.setattr(env.reply, "read_subtext", boom)
    storage.upsert_user("8", "user8")
    msg = Msg()
    asyncio.run(env.reply._run_first_try(msg, None, "привет", 8))
    assert "Между строк" not in msg.out[0].text and "<code>привет 😏</code>" in msg.out[0].text


def test_llm_failure_keeps_free_try(env, monkeypatch):
    async def boom(*a, **kw):
        raise RuntimeError("x")
    monkeypatch.setattr(env.reply, "suggest_reply_variants", boom)
    storage.upsert_user("9", "user9")
    msg = Msg()
    asyncio.run(env.reply._run_first_try(msg, None, "привет", 9))
    assert "Не получилось" in msg.out[0].text
    assert storage.first_try_available("9")


def test_example_and_welcome_render():
    import main  # noqa: F401
    from handlers import reply, start_menu
    assert "<code>" in reply.FIRST_TRY_EXAMPLE_HTML
    assert "Перешли мне сообщение" in start_menu.FIRST_TRY_WELCOME
    datas = [b.callback_data for row in start_menu.first_try_kb().inline_keyboard for b in row]
    assert "onb:example" in datas and "onb:connect" in datas


def test_welcome_sent_with_logo(monkeypatch, tmp_path):
    import main  # noqa: F401
    from handlers import start_menu
    sent = {}

    class M:
        async def answer_photo(self, photo, caption=None, **kw):
            sent["photo"], sent["caption"] = photo, caption

        async def answer(self, text, **kw):
            sent["text"] = text

    monkeypatch.setattr(start_menu, "list_contacts", lambda tid: [])
    monkeypatch.setattr(start_menu, "_main_menu_logo", lambda: "LOGO_FILE_ID")
    asyncio.run(start_menu._send_start_menu(M(), "1"))
    assert sent["photo"] == "LOGO_FILE_ID" and "Перешли мне сообщение" in sent["caption"]
    assert len(sent["caption"]) < 1024  # лимит подписи к фото
    monkeypatch.setattr(start_menu, "_main_menu_logo", lambda: None)
    asyncio.run(start_menu._send_start_menu(M(), "1"))
    assert "Перешли мне сообщение" in sent["text"]
