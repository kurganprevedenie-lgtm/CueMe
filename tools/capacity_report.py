"""Сервер: python -m tools.capacity_report --days 14 [--db bot.db]

Сколько нейро-вызовов, токенов и живых пользователей даёт CueMe, и влезает ли это
в бесплатные лимиты. Читает только агрегаты: usage.jsonl (llm_usage.py) и таблицу
events в bot.db (только чтение). Тексты, промпты и ключи не читает и не печатает.
Telegram ID в вывод не попадают, только счётчики.

Лог большой (~100 МБ/сутки), а на сервере мало памяти, поэтому читаем построчно:
файлы старше периода пропускаем по дате в имени, из строк храним только нужные поля.
"""
import argparse
import json
import sqlite3
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

from llm_usage import usage_dir

# Строки пишутся json.dumps с разделителями по умолчанию: так можно отсеять лишнее до разбора.
MARKERS = {"api": '"type": "api"', "action": '"type": "action"'}


def log_files(directory, since):
    """usage.jsonl и ротированные usage.jsonl.YYYY-MM-DD (ротация в полночь UTC,
    суффикс = дата событий в файле), кроме тех, что целиком раньше периода."""
    first = (since - timedelta(days=1)).strftime("%Y-%m-%d")
    for path in sorted(directory.glob("usage.jsonl*")):
        suffix = path.name[len("usage.jsonl."):]
        if path.is_file() and not (len(suffix) == 10 and suffix < first):
            yield path


def stream(directory, since, kind):
    """События одного типа (schema 1) по одному, без накопления в памяти."""
    marker = MARKERS[kind]
    for path in log_files(directory, since):
        with path.open(encoding="utf-8") as f:
            for line in f:
                if marker not in line:
                    continue
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if isinstance(e, dict) and e.get("schema") == 1 and e.get("type") == kind:
                    yield e


def successful_actions(directory, since):
    """Проход 1: id успешных действий пользователей (16 байт на id вместо строки)."""
    ids = set()
    for e in stream(directory, since, "action"):
        if e.get("origin") == "user" and e.get("outcome") == "ok" and e.get("action_id"):
            ids.add(_key(e["action_id"]))
    return ids


def _key(action_id):
    try:
        return bytes.fromhex(action_id)
    except (TypeError, ValueError):
        return action_id

# Лимиты бесплатного тарифа Groq с 14.12.2026 (по рассылке Groq, в доках на 11.12 их ещё нет)
GROQ_NEW = dict(rpd=100, rpm=10)
GROQ_OLD = dict(rpd=1000, rpm=30, tpd=200_000)


def day(ts):
    return datetime.fromisoformat(ts).astimezone(timezone.utc).strftime("%Y-%m-%d")


def pct(values, p):
    values = sorted(values)
    return values[min(len(values) - 1, int(len(values) * p))] if values else 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=14)
    ap.add_argument("--db", default="bot.db")
    ap.add_argument("--logs-dir", type=Path)
    a = ap.parse_args()

    since = datetime.now(timezone.utc) - timedelta(days=a.days)
    logs = a.logs_dir or usage_dir()
    actions = successful_actions(logs, since)

    # Проход 2: API-вызовы сразу суммируются, сами вызовы не хранятся.
    # Каждый вызов пишется в лог один раз (request_end), поэтому без дедупликации.
    total = 0
    per = defaultdict(lambda: dict(calls=0, tok=0, err=0, r429=0))
    minute = defaultdict(lambda: defaultdict(int))
    by_fn = defaultdict(lambda: dict(n=set(), tok=0, c=0))
    for r in stream(logs, since, "api"):
        if r.get("origin") == "benchmark":
            continue
        try:
            started = r["started_at"]
            if datetime.fromisoformat(started).astimezone(timezone.utc) < since:
                continue
        except (KeyError, ValueError, TypeError):
            continue
        total += 1
        tok = (r.get("input_tokens") or 0) + (r.get("output_tokens") or 0)
        d = per[(day(started), r.get("provider"), r.get("model"))]
        d["calls"] += 1
        d["tok"] += tok
        if r.get("outcome") == "http_or_network_error":
            d["err"] += 1
        if r.get("http_status") == 429:
            d["r429"] += 1
        minute[(r.get("provider"), r.get("model"))][started[:16]] += 1
        aid = r.get("action_id")
        if aid and _key(aid) in actions:
            f = by_fn[r.get("function")]
            f["n"].add(_key(aid))
            f["c"] += 1
            f["tok"] += tok

    print(f"Период: {a.days} дн., API-вызовов в логе: {total}")
    if not total:
        print("Лог пуст: проверь LLM_USAGE_DIR / LLM_USAGE_ENABLED")
        return

    # 1) по дням и моделям
    print("\nДЕНЬ | провайдер | модель | вызовов | токенов | ошибок | 429")
    for (dy, pv, md), d in sorted(per.items()):
        print(f"{dy} | {pv} | {md} | {d['calls']} | {d['tok']} | {d['err']} | {d['r429']}")

    # 2) пики и сравнение с лимитами
    print("\nГРОК: сравнение с лимитами (по каждой модели отдельно)")
    for (pv, md), m in sorted(minute.items(), key=lambda x: str(x[0])):
        if pv != "Groq":
            continue
        days = defaultdict(int)
        for (dy, _p, mm), d in per.items():
            if _p == pv and mm == md:
                days[dy] = d["calls"]
        peak_day = max(days.values())
        peak_min = max(m.values())
        over_new = sum(1 for v in days.values() if v > GROQ_NEW["rpd"])
        print(f"{md}: пик {peak_day} вызовов/сутки (лимит с 14.12: {GROQ_NEW['rpd']}), "
              f"пик {peak_min}/мин (лимит {GROQ_NEW['rpm']}), дней сверх нового лимита: {over_new} из {len(days)}")

    # 3) стоимость одного действия пользователя
    print("\nНА ОДНО УСПЕШНОЕ ДЕЙСТВИЕ: функция | действий | вызовов API/действие | токенов/действие")
    for fn, d in sorted(by_fn.items(), key=lambda x: -len(x[1]["n"])):
        n = len(d["n"])
        print(f"{fn} | {n} | {d['c'] / n:.2f} | {d['tok'] // n}")

    # 4) люди (только счётчики, без ID)
    try:
        con = sqlite3.connect(f"file:{a.db}?mode=ro", uri=True)
        cut = since.strftime("%Y-%m-%d")
        dau = defaultdict(set)
        for ts, uid in con.execute("select ts, user_telegram_id from events where ts >= ?", (cut,)):
            dau[str(ts)[:10]].add(uid)
        counts = [len(v) for v in dau.values()]
        total_calls = total
        print(f"\nАКТИВНЫХ ЛЮДЕЙ В ДЕНЬ (по events): среднее {sum(counts) / max(1, len(counts)):.0f}, "
              f"макс {max(counts, default=0)}, p90 {pct(counts, 0.9)}")
        users_period = set().union(*dau.values()) if dau else set()
        if users_period:
            print(f"Уникальных людей за период: {len(users_period)}; "
                  f"вызовов API на человека за период: {total_calls / len(users_period):.1f}")
    except sqlite3.Error as exc:
        print("\nbot.db не прочитан:", type(exc).__name__)


if __name__ == "__main__":
    main()
