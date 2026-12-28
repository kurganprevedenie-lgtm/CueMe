import re
from collections import Counter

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
    assert "3–9 слов" in p and "до 5 слов" in p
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
