import asyncio
import re
from collections import Counter

import pytest

import main  # noqa: F401
import llm
from eval.situations import SITUATIONS


def _prompt(**kw):
    s = {**SITUATIONS[0], **kw}
    return llm._adaptive_reply_prompt(s["incoming"], s["style"], "", 3, s["gender"], recent_dialogue=s["recent"])


def test_situations_are_varied_and_unique():
    assert len(SITUATIONS) == 96
    assert set(Counter(s["mood"] for s in SITUATIONS).values()) == {8}
    assert len({s["incoming"] for s in SITUATIONS}) == 96
    assert {s["gender"] for s in SITUATIONS} == {"male", "female"}


def test_prompt_asks_for_short_messenger_replies():
    p = _prompt()
    assert "2–9 слов" in p and "до 5 слов" in p
    assert "8–18 слов" not in p and "одной длины" not in p
    assert "НЕ ПИШИ КАК СЛУЖБА ПОДДЕРЖКИ" in p


def test_refusal_and_format_rules_survive():
    p = _prompt(incoming="нет, без уговоров")
    assert "попыток переубедить" in p
    assert "собеседник прямо попросил оставить вопрос закрытым" in p
    assert len(re.findall(r"===ВАРИАНТ===\nНАЗВАНИЕ:", p)) == 3


def test_prompt_keeps_roles_and_examples_are_not_test_situations():
    p = _prompt()
    assert "КТО ГОВОРИТ" in p and "Не отвечай от лица собеседника" in p
    samples = re.findall(r"^«([^»]+)» →", p, re.M)
    assert len(samples) == 7
    assert not {s["incoming"] for s in SITUATIONS} & set(samples)


def test_reply_length_follows_incoming_length():
    assert "2–9 слов" in _prompt(incoming="скучаю")
    assert "6–16 слов" in _prompt(incoming="я обиделась что ты вчера ушёл и даже не попрощался со мной")
    long = _prompt(incoming="очень длинное сообщение " * 12)
    assert "15–35 слов" in long and "до 5 слов" not in long


def test_latin_letters_in_text_label_are_accepted():
    raw = "".join(f"===ВАРИАНТ===\nНАЗВАНИЕ: тепло\n{label}: ответ {i}\n"
                  for i, label in enumerate(("ТЕКСТ", "ТЕKCT", "ТЕKСТ")))
    assert [t for _, t in llm._parse_variants(raw, 3)] == ["ответ 0", "ответ 1", "ответ 2"]


class _P(llm.LLMProvider):
    def __init__(self, name, answer="", delay=0.0):
        self.name, self.answer, self.delay, self.calls = name, answer, delay, 0

    async def ask(self, prompt, max_tokens):
        self.calls += 1
        await asyncio.sleep(self.delay if self.calls == 1 else 0)
        if not self.answer:
            raise llm.ProviderError("нет")
        return self.answer


@pytest.mark.parametrize("fast,expected", [(True, "gemini"), (False, "groq")])
def test_gemini_first_only_for_replies(monkeypatch, fast, expected):
    monkeypatch.setattr(llm, "_ordered_providers", lambda: [_P("Groq", "groq"), _P("Gemini", "gemini")])
    assert asyncio.run(llm._ask("p", fast=fast)) == expected


def test_slow_gemini_yields_to_groq_and_returns_as_last_resort(monkeypatch):
    monkeypatch.setattr(llm, "VARIANTS_GEMINI_DEADLINE", 0.02)
    monkeypatch.setattr(llm, "_ordered_providers", lambda: [_P("Groq", "groq"), _P("Gemini", "gemini", 5)])
    assert asyncio.run(llm._ask("p", fast=True)) == "groq"
    monkeypatch.setattr(llm, "_ordered_providers", lambda: chain)
    chain = [_P("Groq"), _P("Gemini", "gemini", 5)]
    assert asyncio.run(llm._ask("p", fast=True)) == "gemini"
    assert chain[1].calls == 2
