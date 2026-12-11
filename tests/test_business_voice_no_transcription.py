"""Голосовые из business-чатов больше не расшифровываются (BUSINESS_VOICE_TRANSCRIPTION=0):
файл сохраняется (пересылка при удалении, мини-апп), Whisper не вызывается.
Голосовое, которое пользователь сам пересылает боту, расшифровывается как раньше."""
import asyncio
from datetime import datetime, timezone

import pytest
from aiogram.types import Message

import main  # noqa: F401 — порядок регистрации обработчиков
import storage
from handlers import business, profile

OWNER = "100"
CONN = "conn1"
CHAT_ID = 555


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "DB_PATH", tmp_path / "test.db")
    storage.init_db()
    with storage._conn() as c:
        c.execute(
            "INSERT INTO business_connections (connection_id, owner_user_id, can_reply, is_enabled, created_at) "
            "VALUES (?, ?, 1, 1, '2026-10-01T00:00:00+00:00')", (CONN, OWNER),
        )
    yield


def _voice_msg(**extra) -> Message:
    return Message.model_validate({
        "message_id": 10, "date": datetime(2026, 12, 11, tzinfo=timezone.utc),
        "chat": {"id": CHAT_ID, "type": "private", "first_name": "Лиза"},
        "from": {"id": CHAT_ID, "is_bot": False, "first_name": "Лиза"},
        "voice": {"file_id": "VO", "file_unique_id": "u_VO", "duration": 7},
        **extra,
    })


class NoDownloadBot:
    async def download(self, *_a, **_k):
        raise AssertionError("голосовое не должно скачиваться без расшифровки")


@pytest.fixture
def whisper(monkeypatch):
    calls = []

    async def fake(data, filename="voice.ogg"):
        calls.append(filename)
        return "расшифровка"
    monkeypatch.setattr(profile, "transcribe_audio", fake)
    return calls


def test_message_text_without_transcription_skips_whisper(whisper):
    text, is_voice = asyncio.run(profile._message_text(NoDownloadBot(), _voice_msg(), transcribe=False))
    assert (text, is_voice) == (None, True)
    assert whisper == []


def test_user_forwarded_voice_still_transcribed(whisper):
    class Bot:
        async def download(self, *_a, **_k):
            import io
            return io.BytesIO(b"ogg")
    assert asyncio.run(profile._message_text(Bot(), _voice_msg())) == ("расшифровка", True)
    assert whisper == ["voice.ogg"]


def test_business_voice_saved_as_file_without_whisper(db, whisper, monkeypatch):
    monkeypatch.setattr(business, "BUSINESS_VOICE_TRANSCRIPTION", False)
    monkeypatch.setattr(business, "_maybe_rebuild", lambda *a, **k: asyncio.sleep(0))
    monkeypatch.setattr(business, "_credit_referral_if_pending", lambda *a, **k: asyncio.sleep(0))
    monkeypatch.setattr(business, "_maybe_prompt_gender", lambda *a, **k: asyncio.sleep(0))
    asyncio.run(business.handle_business_message(_voice_msg(business_connection_id=CONN), NoDownloadBot()))
    assert whisper == []
    with storage._conn() as c:
        row = c.execute("SELECT text, voice_file_id, raw_meta FROM business_messages").fetchone()
    assert row["text"] is None
    assert row["voice_file_id"] == "VO"
    assert '"voice": true' in row["raw_meta"]
