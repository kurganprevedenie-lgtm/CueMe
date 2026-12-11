"""Сервер: python -m tools.capacity_report --days 14 [--db bot.db]

Сколько нейро-вызовов, токенов и живых пользователей даёт CueMe, и влезает ли это
в бесплатные лимиты. Читает только агрегаты: usage.jsonl (llm_usage.py) и таблицу
events в bot.db (только чтение). Тексты, промпты и ключи не читает и не печатает.
Telegram ID в вывод не попадают, только счётчики.
"""
import argparse
import json
import sqlite3
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

from llm_usage_report import read_events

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
    events, _ = read_events(a.logs_dir)
    api = {}
    for e in events:
        if e.get("type") != "api" or e.get("origin") == "benchmark":
            continue
        try:
            if datetime.fromisoformat(e["started_at"]).astimezone(timezone.utc) >= since:
                api[e["request_id"]] = e
        except (KeyError, ValueError):
            pass
    rows = list(api.values())
    print(f"Период: {a.days} дн., API-вызовов в логе: {len(rows)}")
    if not rows:
        print("Лог пуст: проверь LLM_USAGE_DIR / LLM_USAGE_ENABLED")
        return

    # 1) по дням и моделям
    per = defaultdict(lambda: dict(calls=0, tok=0, err=0, r429=0))
    minute = defaultdict(lambda: defaultdict(int))
    for r in rows:
        k = (day(r["started_at"]), r.get("provider"), r.get("model"))
        d = per[k]
        d["calls"] += 1
        d["tok"] += (r.get("input_tokens") or 0) + (r.get("output_tokens") or 0)
        if r.get("outcome") == "http_or_network_error":
            d["err"] += 1
        if r.get("http_status") == 429:
            d["r429"] += 1
        minute[(r.get("provider"), r.get("model"))][r["started_at"][:16]] += 1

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
    actions = {e["action_id"]: e for e in events if e.get("type") == "action" and e.get("origin") == "user"
               and e.get("outcome") == "ok"}
    calls = [r for r in rows if r.get("action_id") in actions]
    by_fn = defaultdict(lambda: dict(n=set(), tok=0, c=0))
    for r in calls:
        d = by_fn[r.get("function")]
        d["n"].add(r["action_id"])
        d["c"] += 1
        d["tok"] += (r.get("input_tokens") or 0) + (r.get("output_tokens") or 0)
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
        total_calls = len(rows)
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
