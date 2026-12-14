"""Кулдаун (circuit breaker) по тройке (провайдер, модель, ключ) после 429/404:
пауза по Retry-After, бэкофф на повторных 429, пропуск без HTTP-запроса —
во всех провайдерах каскада (инцидент 2026-12: ~98k вызовов/сутки, 80% — 429)."""
import asyncio
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

import httpx
import pytest

import llm

OK_TEXT = "Привет, давай встретимся в субботу у фонтана."
G120 = "openai/gpt-oss-120b"


@pytest.fixture()
def clock(monkeypatch):
    state = {"now": 1000.0}
    monkeypatch.setattr(llm, "_cooldown_clock", lambda: state["now"])
    monkeypatch.setattr(llm, "_llm_cooldown", {})
    monkeypatch.setattr(llm, "_llm_strikes", {})
    monkeypatch.setattr(llm, "_groq_model_stats", {})
    monkeypatch.setattr(llm, "_forced", None)
    monkeypatch.setattr(llm, "_background_calls", __import__("collections").deque())
    monkeypatch.setattr(llm, "GROQ_PAID_PRIORITY_ENABLED", False)
    return state


def _resp(status, text="rate limit", headers=None):
    return httpx.Response(status, text=text, headers=headers or {})


# ── Разбор паузы ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("resp, expected", [
    (_resp(429, headers={"retry-after": "12"}), 12),
    (_resp(429, headers={"retry-after": "0.5"}), 0.5),
    (_resp(429, text='{"error": {"details": [{"retryDelay": "37s"}]}}'), 37),
    (_resp(429, text="Rate limit reached. Please try again in 2m5.5s. Visit"), 125.5),
    (_resp(429, text="Please try again in 520ms."), 0.52),
    (_resp(429, text="Please try again in 1h2m3s."), 3723),
    (_resp(429), None),
    (_resp(429, headers={"retry-after": "garbage"}), None),
])
def test_retry_after_parsing(resp, expected):
    got = llm._retry_after_seconds(resp)
    assert got == (pytest.approx(expected) if expected is not None else None)


def test_retry_after_http_date():
    when = datetime.now(timezone.utc) + timedelta(seconds=120)
    got = llm._retry_after_seconds(_resp(429, headers={"retry-after": format_datetime(when, usegmt=True)}))
    assert 110 <= got <= 121


def test_retry_after_is_respected(clock):
    llm._note_http_error("Groq", G120, "k1", _resp(429, headers={"retry-after": "42"}))
    assert llm._cooldown_left("Groq", G120, "k1") == pytest.approx(42)
    assert not llm._try_acquire("Groq", G120, "k1")
    # Другая модель и другой ключ — не затронуты.
    assert llm._try_acquire("Groq", "openai/gpt-oss-20b", "k1")
    assert llm._try_acquire("Groq", G120, "k2")
    clock["now"] += 43
    assert llm._try_acquire("Groq", G120, "k1")


def test_consecutive_429_back_off_and_success_resets(clock):
    k = ("Groq", G120, "k1")
    pauses = []
    for _ in range(8):
        pauses.append(llm._note_http_error(*k, _resp(429)))
    assert pauses == [60, 120, 240, 300, 300, 300, 300, 300]
    llm._note_ok(*k)
    assert llm._cooldown_left(*k) <= 0
    assert llm._note_http_error(*k, _resp(429)) == 60


def test_short_retry_after_does_not_defeat_backoff(clock):
    """Провайдер просит 2 с, но модель 429-ит подряд — пауза растёт."""
    k = ("Groq", G120, "k1")
    r = lambda: _resp(429, headers={"retry-after": "2"})
    assert [llm._note_http_error(*k, r()) for _ in range(4)] == [2, 60, 120, 240]


def test_daily_quota_long_pause(clock):
    body = '{"error": {"message": "Quota exceeded for GenerateRequestsPerDayPerProjectPerModel-FreeTier"}}'
    assert llm._note_http_error("Gemini", "gemini-3.7-flash", "k1", _resp(429, text=body)) == 1800
    assert llm._note_http_error(
        "Gemini", "gemini-3.8-flash", "k1", _resp(429, text=body, headers={"retry-after": "99999"})) == 1800
    assert llm._note_http_error(
        "Gemini", "gemini-3.6-flash", "k1", _resp(429, text=body, headers={"retry-after": "20"})) == 300


def test_half_open_lets_one_probe_through(clock):
    k = ("Gemini", "gemma-4-31b-it", "k1")
    llm._note_http_error(*k, _resp(429))
    clock["now"] += 61
    assert llm._try_acquire(*k)       # пробный запрос
    assert not llm._try_acquire(*k)   # конкурентный — ждёт исхода пробы
    llm._note_ok(*k)
    assert llm._try_acquire(*k) and llm._try_acquire(*k)


@pytest.mark.parametrize("status, text", [
    (404, "models/gemini-x is not found for API version v1beta"),
    (400, '{"error": {"code": "model_decommissioned", "message": "The model has been decommissioned"}}'),
    (400, "This model is no longer available to new users."),
])
def test_gone_model_is_skipped_for_a_day(clock, status, text):
    k = ("Gemini", "gemini-2.5-flash", "k1")
    assert llm._note_http_error(*k, _resp(status, text=text)) == 24 * 3600
    clock["now"] += 23 * 3600
    assert not llm._try_acquire(*k)
    assert llm._try_acquire("Gemini", "gemini-3.7-flash", "k1")


def test_other_400_sets_no_pause(clock):
    assert llm._note_http_error("Gemini", "m", "k1", _resp(400, text="invalid argument")) is None
    assert llm._llm_cooldown == {}


def test_bad_key_pauses_all_models_of_that_key(clock):
    llm._note_http_error("Groq", G120, "k1", _resp(401, text="invalid api key"))
    assert not llm._try_acquire("Groq", "openai/gpt-oss-20b", "k1")
    assert llm._try_acquire("Groq", G120, "k2")


def test_snapshot_and_groq_stats(clock):
    llm._note_http_error("Groq", G120, "k1", _resp(429))
    llm._note_http_error("Groq", G120, "k2", _resp(429))
    llm._note_http_error("Gemini", "m", "k1", _resp(429))
    assert llm.get_cooldown_snapshot() == {("Groq", G120): 2, ("Gemini", "m"): 1}
    assert llm.get_groq_model_stats()["gpt-oss-120b"]["cooldown_keys"] == 2


# ── Провайдеры: на паузе — ни одного HTTP-запроса ─────────────────────────────

@pytest.fixture()
def http(clock, monkeypatch):
    """limited — множество (провайдер, модель) с ответом 429 (или status из
    codes); calls — (провайдер, модель, ключ) каждого HTTP-запроса."""
    state = {"limited": set(), "codes": {}, "calls": []}
    monkeypatch.setattr(llm, "_groq_keys_rotated", lambda: ["gk1", "gk2"])
    monkeypatch.setattr(llm, "_gemini_keys_rotated", lambda: ["ek1", "ek2"])
    monkeypatch.setattr(llm.GeminiProvider, "_MODEL_CASCADE", ["gm-a", "gm-b"])
    monkeypatch.setattr(llm, "OPENROUTER_API_KEY", "ork")

    async def fake_post(provider, key, client, url, **kw):
        if "/models/" in url:
            model = url.split("/models/", 1)[1].split(":", 1)[0]
        else:
            model = (kw.get("json") or kw.get("data") or {}).get("model")
        state["calls"].append((provider, model, key))
        if (provider, model) in state["limited"]:
            return httpx.Response(state["codes"].get((provider, model), 429), text="rate limit")
        if provider == "Gemini":
            return httpx.Response(200, json={"candidates": [
                {"content": {"parts": [{"text": OK_TEXT}]}, "finishReason": "STOP"}]})
        if url == llm._WHISPER_URL:
            return httpx.Response(200, json={"text": "расшифровка"})
        return httpx.Response(200, json={"choices": [
            {"message": {"content": OK_TEXT}, "finish_reason": "stop"}]})
    monkeypatch.setattr(llm, "_tracked_post", fake_post)
    return state


def _run(coro):
    return asyncio.run(coro)


def test_groq_main_path_storm_is_bounded(http, clock, monkeypatch):
    """Было: каждый _ask бил во все ключи Groq на 429. Теперь за минуту
    паузы 50 вызовов дают ровно по одному запросу на ключ."""
    monkeypatch.setattr(llm, "_ordered_providers", lambda: [llm.GroqProvider()])
    http["limited"] = {("Groq", G120)}
    for _ in range(50):
        with pytest.raises(llm.RateLimitError):
            _run(llm._ask("p", 100, tag="compat"))
        clock["now"] += 1
    assert http["calls"] == [("Groq", G120, "gk1"), ("Groq", G120, "gk2")]
    clock["now"] += 11  # пауза 60 с истекла — по одной пробе на ключ
    with pytest.raises(llm.RateLimitError):
        _run(llm._ask("p", 100, tag="compat"))
    assert len(http["calls"]) == 4
    # Повторный 429 — пауза удвоилась.
    assert llm._cooldown_left("Groq", G120, "gk1") == pytest.approx(120)


def test_gemini_skips_limited_pair_and_raises_without_http_when_all_paused(http):
    http["limited"] = {("Gemini", "gm-a")}
    assert _run(llm.GeminiProvider().ask("p", 100)) == OK_TEXT
    assert http["calls"] == [("Gemini", "gm-a", "ek1"), ("Gemini", "gm-b", "ek1")]
    http["calls"].clear()
    assert _run(llm.GeminiProvider().ask("p", 100)) == OK_TEXT
    assert http["calls"] == [("Gemini", "gm-b", "ek1")]  # gm-a на ek1 — на паузе

    http["limited"] = {("Gemini", "gm-a"), ("Gemini", "gm-b")}
    http["calls"].clear()
    with pytest.raises(llm.RateLimitError):
        _run(llm.GeminiProvider().ask("p", 100))
    # ek1/gm-a уже на паузе; остальные три пары — по одному запросу.
    assert sorted(http["calls"]) == [
        ("Gemini", "gm-a", "ek2"), ("Gemini", "gm-b", "ek1"), ("Gemini", "gm-b", "ek2")]
    http["calls"].clear()
    with pytest.raises(llm.RateLimitError):
        _run(llm.GeminiProvider().ask("p", 100))
    assert http["calls"] == []


def test_gemini_404_model_is_skipped(http, clock):
    http["limited"] = {("Gemini", "gm-a")}
    http["codes"] = {("Gemini", "gm-a"): 404}
    _run(llm.GeminiProvider().ask("p", 100))
    clock["now"] += 3 * 3600
    http["calls"].clear()
    _run(llm.GeminiProvider().ask("p", 100))
    assert ("Gemini", "gm-a", "ek1") not in http["calls"]


def test_gemini_5xx_sets_no_pause(http):
    http["limited"] = {("Gemini", "gm-a")}
    http["codes"] = {("Gemini", "gm-a"): 503}
    _run(llm.GeminiProvider().ask("p", 100))
    assert llm._llm_cooldown == {}


def test_openrouter_429_pauses(http):
    http["limited"] = {("OpenRouter", "openrouter/free")}
    for _ in range(3):
        with pytest.raises(llm.RateLimitError):
            _run(llm.OpenRouterProvider().ask("p", 100))
    assert len(http["calls"]) == 1


def test_whole_cascade_makes_no_calls_while_everything_is_paused(http, monkeypatch):
    monkeypatch.setattr(llm, "_ordered_providers", lambda: [
        llm.GroqProvider(), llm.GeminiProvider(), llm.OpenRouterProvider()])
    http["limited"] = {("Groq", G120), ("Gemini", "gm-a"), ("Gemini", "gm-b"),
                       ("OpenRouter", "openrouter/free")}
    with pytest.raises(llm.RateLimitError):
        _run(llm._ask("p", 100, tag="compat"))
    assert len(http["calls"]) == 2 + 4 + 1
    http["calls"].clear()
    with pytest.raises(llm.RateLimitError):
        _run(llm._ask("p", 100, tag="compat"))
    assert http["calls"] == []


def test_whisper_skips_paused_key(http):
    http["limited"] = {("Groq", llm._WHISPER_MODEL)}
    assert _run(llm._groq_transcribe(b"x", "v.ogg")) == ""
    assert len(http["calls"]) == 2
    http["calls"].clear()
    assert _run(llm._groq_transcribe(b"x", "v.ogg")) == ""
    assert http["calls"] == []


# ── Фон (origin=background): первый HTTP 429 обрывает весь каскад ────────────

def _all_providers(monkeypatch):
    monkeypatch.setattr(llm, "_ordered_providers", lambda: [
        llm.GroqProvider(), llm.GeminiProvider(), llm.OpenRouterProvider()])


def _background_ask():
    import llm_usage

    async def run():
        with llm_usage.action_scope("background", "test"):
            return await llm._ask("p", 100, tag="overall_style")
    return asyncio.run(run())


def test_background_one_429_per_provider_then_next_provider(http, monkeypatch):
    """Фон: первый 429 бросает провайдера (второй ключ Groq не трогаем), но
    ответ всё равно берётся у следующего провайдера."""
    _all_providers(monkeypatch)
    http["limited"] = {("Groq", G120)}
    assert _background_ask() == OK_TEXT
    assert http["calls"] == [("Groq", G120, "gk1"), ("Gemini", "gm-a", "ek1")]


def test_background_all_providers_429(http, monkeypatch):
    _all_providers(monkeypatch)
    http["limited"] = {("Groq", G120), ("Gemini", "gm-a"), ("Gemini", "gm-b"),
                       ("OpenRouter", "openrouter/free")}
    with pytest.raises(llm.RateLimitError):
        _background_ask()
    assert http["calls"] == [("Groq", G120, "gk1"), ("Gemini", "gm-a", "ek1"),
                             ("OpenRouter", "openrouter/free", "ork")]


def test_background_skips_paused_pairs_and_moves_on_after_429(http, monkeypatch):
    _all_providers(monkeypatch)
    http["limited"] = {("Groq", G120), ("Gemini", "gm-a")}
    for key in ("gk1", "gk2"):  # Groq уже на паузе — без запросов
        llm._note_http_error("Groq", G120, key, _resp(429))
    assert _background_ask() == OK_TEXT
    assert http["calls"] == [("Gemini", "gm-a", "ek1"), ("OpenRouter", "openrouter/free", "ork")]


def test_background_falls_through_non_429_errors(http, monkeypatch):
    """5xx в фоне — как раньше, к следующей модели (это не лимит)."""
    _all_providers(monkeypatch)
    http["limited"] = {("Gemini", "gm-a")}
    http["codes"] = {("Gemini", "gm-a"): 503}
    llm._note_http_error("Groq", G120, "gk1", _resp(429))
    llm._note_http_error("Groq", G120, "gk2", _resp(429))
    assert _background_ask() == OK_TEXT
    assert http["calls"] == [("Gemini", "gm-a", "ek1"), ("Gemini", "gm-b", "ek1")]


def test_user_call_still_walks_the_cascade_on_429(http, monkeypatch):
    _all_providers(monkeypatch)
    http["limited"] = {("Groq", G120)}
    assert _run(llm._ask("p", 100, tag="interaction_card")) == OK_TEXT
    assert http["calls"] == [("Groq", G120, "gk1"), ("Groq", G120, "gk2"), ("Gemini", "gm-a", "ek1")]


def test_maybe_rebuild_defers_after_single_429(http, monkeypatch):
    """Авто-пересборка: по одному HTTP 429 на провайдера → RateLimitError →
    пауза пересборок 30 мин (было: ~48 HTTP-вызовов на одну пересборку)."""
    import main  # noqa: F401 — порядок регистрации обработчиков
    import app_state
    from handlers import cards

    _all_providers(monkeypatch)
    http["limited"] = {("Groq", G120), ("Gemini", "gm-a"), ("Gemini", "gm-b"),
                       ("OpenRouter", "openrouter/free")}
    monkeypatch.setattr(cards, "_rebuilding", set())
    monkeypatch.setattr(cards, "_rebuild_checking", set())
    monkeypatch.setattr(app_state, "_rebuild_trial_jobs", set())
    monkeypatch.setattr(app_state, "_rebuild_premium_cooldown_until", 0.0)
    monkeypatch.setattr(cards, "_background_rebuild_tier", lambda owner: "premium")
    monkeypatch.setattr(cards, "_rebuild_on_cooldown", lambda _: False)
    monkeypatch.setattr(cards, "get_my_style_last_rebuild_count", lambda _: 0)
    monkeypatch.setattr(cards, "count_biz_messages_for_contact", lambda *_: 1000)
    monkeypatch.setattr(cards, "get_my_style_per_contact", lambda _: "existing")
    monkeypatch.setattr(cards, "_refresh_samples", lambda *_: None)

    async def rebuild(owner, contact):
        await llm.build_my_style_for_contact(["привет", "как дела"], "stats")
        return True
    monkeypatch.setattr(cards, "_rebuild_contact", rebuild)

    asyncio.run(cards._maybe_rebuild("42", 7))
    assert len(http["calls"]) == 3  # Groq, Gemini, OpenRouter — по одному
    assert app_state._rebuild_premium_cooldown_until > 0


# ── Часовой бюджет фоновых вызовов ────────────────────────────────────────────

def test_background_hourly_budget(http, clock, monkeypatch):
    _all_providers(monkeypatch)
    monkeypatch.setattr(llm, "BACKGROUND_LLM_CALLS_PER_HOUR", 2)
    monkeypatch.setattr(llm, "_background_calls", __import__("collections").deque())
    assert _background_ask() == OK_TEXT
    assert _background_ask() == OK_TEXT
    http["calls"].clear()
    with pytest.raises(llm.RateLimitError):
        _background_ask()
    assert http["calls"] == []  # сверх бюджета — ни одного запроса
    # Пользователей бюджет не касается.
    assert _run(llm._ask("p", 100, tag="interaction_card")) == OK_TEXT
    clock["now"] += 3601
    assert _background_ask() == OK_TEXT


def test_background_budget_zero_means_unlimited(http, monkeypatch):
    _all_providers(monkeypatch)
    monkeypatch.setattr(llm, "BACKGROUND_LLM_CALLS_PER_HOUR", 0)
    for _ in range(5):
        assert _background_ask() == OK_TEXT
