"""Сравнение старого и нового промпта «Ответа с CueMe» на eval/situations.py.

  python -m eval.compare_prompts build --old <git-ref> > jobs.json   # без сети
  python -m eval.compare_prompts score answers.jsonl                 # цифры
Ответы (jsonl: id, version, model, text) собирает отдельный запуск с ключом нейронки."""
import json
import re
import subprocess
import sys
from collections import Counter, defaultdict

import llm
from eval.checks import has_exotic_script, has_latin, opener_word, word_count
from eval.situations import LONG_SITUATIONS, SITUATIONS

SERVICE = re.compile(r"дай(те)? (мне )?знать|нужна помощь|готова? помочь|давай обсудим|звучит интересно|"
                     r"вс[её] будет хорошо|без лишних драм|уточним детали")


def _old_builder(ref: str):
    src = subprocess.run(["git", "show", f"{ref}:llm.py"], capture_output=True, text=True, check=True).stdout
    start = src.index("def _adaptive_reply_prompt(")
    ns = dict(vars(llm))
    exec(src[start:src.index("\nasync def suggest_reply_variants(", start)], ns)
    return ns["_adaptive_reply_prompt"]


def build(ref: str) -> list[dict]:
    versions = {"old": _old_builder(ref), "new": llm._adaptive_reply_prompt}
    return [{"id": s["id"], "version": v,
             "prompt": f(s["incoming"], s["style"], "", 3, s["gender"], recent_dialogue=s["recent"])}
            for s in SITUATIONS + LONG_SITUATIONS for v, f in versions.items()]


def score(rows: list[dict]) -> dict:
    out, genders = {}, {s["id"]: s["gender"] for s in SITUATIONS + LONG_SITUATIONS}
    groups = defaultdict(list)
    for r in rows:
        groups[(r["model"], r["version"])].append(r)
    for key, items in sorted(groups.items()):
        c, words = Counter(), []
        for r in items:
            texts = [t for _, t in llm._parse_variants(r["text"], 3, genders[r["id"]])]
            if len(texts) != 3:
                c["bad_format"] += 1
                continue
            c["sets"] += 1
            n = [word_count(t) for t in texts]
            words += n
            c["has_short"] += min(n) <= 5
            c["same_opener"] += len({opener_word(t) for t in texts}) < 3
            c["all_questions"] += all("?" in t for t in texts)
            c["service"] += any(SERVICE.search(t.lower()) for t in texts)
            c["latin"] += any(has_latin(t) or has_exotic_script(t) for t in texts)
        k = max(c["sets"], 1)
        words.sort()
        out[" / ".join(key)] = {
            "подборок": c["sets"], "сломан формат": c["bad_format"],
            "слов, медиана": words[len(words) // 2] if words else None,
            "до 5 слов, %": round(100 * sum(w <= 5 for w in words) / max(len(words), 1)),
            "10+ слов, %": round(100 * sum(w >= 10 for w in words) / max(len(words), 1)),
            **{name: round(100 * c[f] / k) for name, f in (
                ("есть короткий, %", "has_short"), ("одинаковое начало, %", "same_opener"),
                ("три вопроса, %", "all_questions"), ("служебный тон, %", "service"), ("латиница, %", "latin"))},
        }
    return out


if __name__ == "__main__":
    if sys.argv[1] == "build":
        json.dump(build(sys.argv[sys.argv.index("--old") + 1]), sys.stdout, ensure_ascii=False)
    else:
        with open(sys.argv[2], encoding="utf-8") as f:
            print(json.dumps(score([json.loads(x) for x in f if x.strip()]), ensure_ascii=False, indent=1))
