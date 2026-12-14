"""Неделя Premium пригласившему за первую оплату приглашённого друга."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

import storage


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "DB_PATH", tmp_path / "bot.db")
    storage.init_db()
    return storage


@pytest.fixture
def env(db, monkeypatch):
    import main  # noqa: F401  регистрирует модули handlers.*
    from handlers import stars_tribute, business
    sent = []

    async def send(chat_id, text, **kw):
        sent.append((str(chat_id), text))

    async def noop(*a, **kw):
        return "invite_sent"

    monkeypatch.setattr(stars_tribute, "TRIBUTE_CHANNEL_ID", "")
    monkeypatch.setattr(stars_tribute, "ADMIN_TELEGRAM_IDS", set())
    monkeypatch.setattr(stars_tribute, "_grant_premium_channel_access", noop)
    monkeypatch.setattr(business, "_offer_pending_reveals", noop)
    return SimpleNamespace(bot=SimpleNamespace(send_message=send), sent=sent, handler=stars_tribute)


def _tribute(env, user, period):
    payload = dict(telegram_user_id=int(user), subscription_id=100, period_id=period,
                   expires_at=(datetime.now(timezone.utc) + timedelta(days=30)).isoformat())
    asyncio.run(env.handler._handle_tribute_subscription_event(env.bot, "new_subscription", payload))


def _days_left(db, user):
    until = db.get_stars_premium_until(user)
    return (until - datetime.now(timezone.utc)).days if until else None


def test_first_payment_gives_referrer_a_week_once(db, env):
    db.upsert_user("1", "user1")
    db.save_referral_pending("1", "2")
    _tribute(env, "2", 200)
    assert _days_left(db, "1") == 6  # 7 дней минус секунды
    assert db.get_latest_star_payment("1")["tier"] == "gift"
    assert any(uid == "1" and "оформил Premium" in text for uid, text in env.sent)
    assert db.count_paid_referrals("1") == 1
    # Продление того же друга награду не повторяет.
    _tribute(env, "2", 201)
    assert _days_left(db, "1") == 6


def test_reward_stacks_on_existing_window(db, env):
    db.upsert_user("1", "user1")
    db.set_stars_premium_until("1", datetime.now(timezone.utc) + timedelta(days=10))
    db.save_referral_pending("1", "2")
    db.save_referral_pending("1", "3")
    _tribute(env, "2", 200)
    _tribute(env, "3", 300)
    assert _days_left(db, "1") == 23


def test_no_referral_no_reward(db, env):
    _tribute(env, "2", 200)
    assert db.get_stars_premium_until("2") is None
    assert all("оформил Premium" not in text for _, text in env.sent)


def test_stars_subscription_status_is_kept(db, env):
    db.upsert_user("1", "user1")
    until = datetime.now(timezone.utc) + timedelta(days=5)
    db.record_star_payment("1", "month", 150, "c1", True, until)
    db.set_stars_premium_until("1", until)
    db.save_referral_pending("1", "2")
    _tribute(env, "2", 200)
    assert _days_left(db, "1") == 11
    assert db.get_latest_star_payment("1")["tier"] == "month"


def test_stars_payment_rewards_referrer(db, env):
    db.upsert_user("1", "user1")
    db.save_referral_pending("1", "2")
    sp = SimpleNamespace(currency="XTR", invoice_payload="stars:week:2:x", subscription_expiration_date=None,
                         total_amount=50, telegram_payment_charge_id="ch1")
    answers = []

    async def answer(text, **kw):
        answers.append(text)

    msg = SimpleNamespace(successful_payment=sp, from_user=SimpleNamespace(id=2), answer=answer)
    asyncio.run(env.handler.process_stars_successful_payment(msg, env.bot))
    assert _days_left(db, "1") == 6
