import asyncio
import re
from types import SimpleNamespace as NS

import pytest
from aiogram.exceptions import TelegramBadRequest

import main  # noqa: F401
import storage
import ui_emoji
from handlers import giveaway as gw, start_menu


class Bot:
    def __init__(self, status="member"):
        self.sent, self.status, self.left = [], status, set()

    async def get_me(self):
        return NS(username="TestBot")

    async def get_chat_member(self, chat, uid):
        if self.status == "error":
            raise RuntimeError("telegram down")
        return NS(status="left" if str(uid) in self.left else self.status)

    async def send_message(self, chat_id, text, **kw):
        self.sent.append((chat_id, text, kw))

    async def send_photo(self, chat_id, photo, caption=None, **kw):
        if self.status == "no_rights":
            raise TelegramBadRequest(method=None, message="not enough rights")
        assert photo.path.is_file()
        self.sent.append((chat_id, caption, kw))
        return NS(message_id=77)


class Msg:
    def __init__(self, uid=5, text=""):
        self.from_user = NS(id=uid, username="u")
        self.text, self.out = text, []

    async def answer(self, text, **kw):
        self.out.append((text, kw))


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "DB_PATH", tmp_path / "bot.db")
    storage.init_db()
    monkeypatch.setattr(gw, "GIVEAWAY_START", "2026-01-01T00:00:00+00:00")
    monkeypatch.setattr(gw, "GIVEAWAY_END", "2099-01-01T00:00:00+00:00")
    monkeypatch.setattr(gw, "_is_admin", lambda uid: uid == 999)


def _friends(referrer, n):
    for i in range(n):
        storage.save_referral_pending(referrer, f"{referrer}0{i}")


def test_post_only_for_admin_with_button(monkeypatch):
    monkeypatch.setattr(ui_emoji, "UI_CUSTOM_EMOJI", True)
    bot = Bot()
    asyncio.run(gw.cmd_giveaway_post(Msg(5), bot))
    assert bot.sent == []
    asyncio.run(gw.cmd_giveaway_post(Msg(999), bot))
    chat, text, kw = bot.sent[0]
    assert chat == 999 and text.count("<tg-emoji ") >= 10
    assert len(re.sub(r"<[^>]+>", "", text).encode("utf-16-le")) // 2 <= 1024  # подпись к фото
    button = kw["reply_markup"].inline_keyboard[0][0]
    assert button.url == "https://t.me/TestBot?start=giveaway" and button.style == "success"
    assert bot.sent[1][2]["reply_markup"].inline_keyboard[0][0].callback_data == "gw:publish"


@pytest.mark.parametrize("uid,status,posted,note", [
    (5, "member", 0, None), (999, "member", 1, "CueMee/77"), (999, "no_rights", 0, "not enough rights"),
])
def test_publish_to_channel(uid, status, posted, note):
    edits = []

    async def edit_text(text, **kw):
        edits.append(text)

    async def answer(*a, **kw):
        pass
    bot = Bot(status)
    call = NS(from_user=NS(id=uid), message=NS(edit_text=edit_text), answer=answer)
    asyncio.run(gw.cb_giveaway_publish(call, bot))
    assert [c for c, *_ in bot.sent] == ["@CueMee"] * posted
    assert (note in edits[-1]) if note else edits == []


@pytest.mark.parametrize("status,joined", [("member", True), ("left", False), ("error", False)])
def test_entry_requires_subscription(status, joined):
    msg = Msg()
    asyncio.run(gw._show_giveaway(msg, Bot(status), "5"))
    assert ("ТЫ УЧАСТВУЕШЬ" in msg.out[0][0]) is joined
    assert len(storage.giveaway_standings(gw.GIVEAWAY_START, gw.GIVEAWAY_END)) == int(joined)


def test_tickets_count_only_friends_in_period(monkeypatch):
    storage.join_giveaway("5")
    _friends("5", 3)
    msg = Msg()
    asyncio.run(gw._show_giveaway(msg, Bot(), "5"))
    assert "Твои билеты: 4" in msg.out[0][0]
    assert storage.giveaway_friends("5", "2098-01-01T00:00:00+00:00", gw.GIVEAWAY_END) == 0


def test_start_payload_opens_giveaway_for_existing_and_new(monkeypatch):
    shown = []

    async def screen(message, bot, tid):
        shown.append("giveaway")

    async def menu(message, tid):
        shown.append("menu")

    monkeypatch.setattr(gw, "_show_giveaway", screen)
    monkeypatch.setattr(start_menu, "_send_start_menu", menu)
    monkeypatch.setattr(start_menu, "ADMIN_GROUP_CHAT_ID", "")

    async def noop(*a):
        pass
    state = NS(clear=noop, set_state=noop)
    for text in ("/start giveaway", "/start giveaway", "/start"):
        asyncio.run(start_menu.cmd_start(Msg(5, text), state, Bot()))
    assert shown == ["menu", "giveaway", "giveaway", "menu"]


def test_newcomer_sees_connect_screen_and_old_buttons_lead_there(monkeypatch):
    shown = []

    async def prompt(message, text, **kw):
        shown.append(text)

    async def steps(bot):
        return "steps"

    async def noop(*a, **kw):
        pass
    monkeypatch.setattr(start_menu, "_send_business_connect_prompt", prompt)
    monkeypatch.setattr(start_menu, "_connect_steps_blockquote", steps)
    msg = Msg(5)
    msg.bot = Bot()
    asyncio.run(start_menu._send_start_menu(msg, "5"))
    call = NS(from_user=NS(id=5), message=msg, answer=noop, data="onb:connect")
    asyncio.run(start_menu.cb_old_first_try_buttons(call, Bot()))
    assert shown == ["steps", "steps"]


def _draw(monkeypatch, bot, args=""):
    monkeypatch.setattr(gw, "_is_over", lambda: True)
    msg = Msg(999)
    asyncio.run(gw.cmd_giveaway_draw(msg, NS(args=args), bot))
    return re.findall(r"/gift_premium (\d+) (\d+)", msg.out[-1][0])


def test_draw_prizes_stable_and_exclusion(monkeypatch):
    for uid in range(100, 130):
        storage.join_giveaway(str(uid))
    storage.join_giveaway("999")  # админ не выигрывает
    _friends("100", 5)
    _friends("101", 4)
    bot = Bot()
    first = _draw(monkeypatch, bot)
    assert first[0] == ("100", "365")
    assert [d for _, d in first[1:]] == ["90"] * 3 + ["30"] * 10
    assert len({u for u, _ in first}) == 14 and "999" not in {u for u, _ in first}
    assert _draw(monkeypatch, bot) == first
    second = _draw(monkeypatch, bot, "id100")
    assert second[0] == ("101", "365") and "100" not in {u for u, _ in second}
    assert _draw(monkeypatch, bot) == second


def test_draw_skips_unsubscribed(monkeypatch):
    for uid in ("100", "101"):
        storage.join_giveaway(uid)
    _friends("100", 2)
    bot = Bot()
    bot.left = {"100"}
    assert _draw(monkeypatch, bot) == [("101", "90")]


def test_draw_refused_before_end():
    msg = Msg(999)
    asyncio.run(gw.cmd_giveaway_draw(msg, NS(args=""), Bot()))
    assert "ещё идёт" in msg.out[0][0] and storage.get_giveaway_draw() is None


def test_more_tickets_win_more_often():
    wins = sum(gw._ticket_rank(str(i), "a", 5) > gw._ticket_rank(str(i), "b", 1) for i in range(3000))
    assert 0.80 < wins / 3000 < 0.87  # 5/6
