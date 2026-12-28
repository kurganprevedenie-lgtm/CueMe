from __future__ import annotations

import json
import secrets
import sqlite3
import string
import uuid
from collections import Counter
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from pathlib import Path

DB_PATH = Path("bot.db")


@contextmanager
def _conn() -> Iterator[sqlite3.Connection]:
    # timeout=30 — ждать снятия блокировки до 30 с вместо мгновенного "database is locked"
    # (актуально при живом Business-потоке + фоновых пересборках).
    # Контекст sqlite3 завершает транзакцию, но не закрывает соединение.
    with closing(sqlite3.connect(DB_PATH, timeout=30)) as conn:
        conn.row_factory = sqlite3.Row
        # WAL — параллельные чтения не блокируются записью.
        conn.execute("PRAGMA journal_mode=WAL")
        # Оставляем штатный автоконтроль WAL по размеру. Иначе при закрытии
        # последнего соединения SQLite синхронизирует WAL после каждого запроса.
        conn.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
        with conn:
            yield conn


def _add_column_if_missing(conn: sqlite3.Connection, table: str, column: str, definition: str) -> None:
    existing = [row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()]
    if column not in existing:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def _create_index_if_missing(
    conn: sqlite3.Connection, name: str, table: str, columns: str, unique: bool = False
) -> None:
    """Идемпотентно создаёт индекс. CREATE INDEX IF NOT EXISTS сам по себе безопасен,
    обёртка — для единообразия с _add_column_if_missing и читаемости миграций."""
    kind = "UNIQUE INDEX" if unique else "INDEX"
    conn.execute(f"CREATE {kind} IF NOT EXISTS {name} ON {table} ({columns})")


def _migrate_tribute_payment_identity(conn: sqlite3.Connection) -> None:
    """Тариф Tribute общий для покупателей, period_id не идентификатор платежа.

    Старая таблица сохраняется целиком для аудита. SAVEPOINT делает замену
    атомарной, включая DDL, и допускает вызов внутри init_db-транзакции.
    """
    old_constraint = False
    for index in conn.execute("PRAGMA index_list(tribute_payments)").fetchall():
        name = index[1].replace('"', '""')
        columns = [r[2] for r in conn.execute(f'PRAGMA index_info("{name}")').fetchall()]
        if index[2] and columns == ["subscription_id", "period_id"]:
            old_constraint = True
    if not old_constraint:
        return
    conn.execute("SAVEPOINT tribute_identity")
    try:
        conn.execute("ALTER TABLE tribute_payments RENAME TO tribute_payments_legacy_20261110")
        conn.execute("""CREATE TABLE tribute_payments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            telegram_id TEXT NOT NULL, subscription_id INTEGER NOT NULL,
            period_id INTEGER NOT NULL, event_name TEXT NOT NULL,
            amount INTEGER NOT NULL, currency TEXT NOT NULL,
            expires_at TEXT NOT NULL, created_at TEXT NOT NULL,
            UNIQUE(telegram_id, subscription_id, period_id, expires_at)
        )""")
        conn.execute("INSERT INTO tribute_payments SELECT * FROM tribute_payments_legacy_20261110")
        conn.execute("RELEASE SAVEPOINT tribute_identity")
    except Exception:
        conn.execute("ROLLBACK TO SAVEPOINT tribute_identity")
        conn.execute("RELEASE SAVEPOINT tribute_identity")
        raise


def init_db() -> None:
    with _conn() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS users (
                telegram_id TEXT PRIMARY KEY,
                my_id       TEXT NOT NULL,
                created_at  TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS contacts (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                user_telegram_id TEXT NOT NULL,
                contact_alias    TEXT NOT NULL,
                original_from_id TEXT NOT NULL,
                display_name     TEXT,
                UNIQUE(user_telegram_id, original_from_id)
            );

            CREATE TABLE IF NOT EXISTS style_cards (
                user_telegram_id TEXT PRIMARY KEY,
                card_text        TEXT NOT NULL,
                updated_at       TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS interaction_cards (
                contact_id INTEGER PRIMARY KEY,
                card_text  TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS message_samples (
                contact_id           INTEGER PRIMARY KEY,
                my_sample            TEXT NOT NULL,
                contact_sample       TEXT NOT NULL,
                features_summary     TEXT NOT NULL DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS business_connections (
                connection_id TEXT PRIMARY KEY,
                owner_user_id TEXT NOT NULL,
                can_reply     INTEGER NOT NULL DEFAULT 0,
                is_enabled    INTEGER NOT NULL DEFAULT 1,
                created_at    TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS business_messages (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                connection_id TEXT NOT NULL,
                owner_user_id TEXT NOT NULL,
                chat_ref      TEXT NOT NULL,
                direction     TEXT NOT NULL,
                text          TEXT,
                date          TEXT NOT NULL,
                tg_message_id INTEGER,
                raw_meta      TEXT NOT NULL DEFAULT '{}'
            );

            CREATE TABLE IF NOT EXISTS imported_messages (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                contact_id INTEGER NOT NULL,
                direction  TEXT NOT NULL,
                text       TEXT NOT NULL,
                date       TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS business_chat_refs (
                owner_user_id TEXT NOT NULL,
                chat_ref      TEXT NOT NULL,
                contact_id    INTEGER NOT NULL,
                PRIMARY KEY (owner_user_id, chat_ref)
            );

            CREATE TABLE IF NOT EXISTS my_style_per_contact (
                contact_id         INTEGER PRIMARY KEY,
                card_text          TEXT NOT NULL,
                updated_at         TEXT NOT NULL,
                last_rebuild_count INTEGER NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS deep_analysis (
                contact_id         INTEGER PRIMARY KEY,
                compatibility_text TEXT NOT NULL,
                history_text       TEXT NOT NULL,
                swot_text          TEXT NOT NULL,
                gifts_text         TEXT NOT NULL,
                updated_at         TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS deep_style_analysis (
                user_telegram_id TEXT PRIMARY KEY,
                profile_text     TEXT NOT NULL,
                history_text     TEXT NOT NULL,
                swot_text        TEXT NOT NULL,
                tips_text        TEXT NOT NULL,
                updated_at       TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS ideal_date (
                contact_id INTEGER PRIMARY KEY,
                date_idea  TEXT NOT NULL,
                gift_ideas TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS llm_cache (
                cache_key  TEXT PRIMARY KEY,
                result     TEXT NOT NULL,   -- JSON-сериализованный результат
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS events (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                ts               TEXT NOT NULL,        -- когда (UTC ISO)
                user_telegram_id TEXT,                -- кто (может быть NULL для системных)
                event_type       TEXT NOT NULL,       -- что: gen_reply, gen_rewrite, ...
                meta             TEXT                  -- произвольный контекст (стиль, kind)
            );

            CREATE TABLE IF NOT EXISTS running_notes (
                contact_id    INTEGER PRIMARY KEY,
                notes_text    TEXT NOT NULL,
                message_count INTEGER NOT NULL DEFAULT 0,
                updated_at    TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS referrals (
                referrer_telegram_id TEXT NOT NULL,
                referred_telegram_id TEXT NOT NULL,   -- один друг = одна запись
                created_at           TEXT NOT NULL,
                credited             INTEGER NOT NULL DEFAULT 0,  -- 0 = награда ещё не начислена
                PRIMARY KEY (referred_telegram_id)
            );

            CREATE TABLE IF NOT EXISTS star_payments (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                telegram_id      TEXT NOT NULL,
                tier             TEXT NOT NULL,   -- 'day' | 'week' | 'month'
                stars_amount     INTEGER NOT NULL,
                charge_id        TEXT NOT NULL UNIQUE,  -- telegram_payment_charge_id: идемпотентность + возвраты
                is_subscription  INTEGER NOT NULL DEFAULT 0,
                expires_at       TEXT NOT NULL,   -- окно Premium ПОСЛЕ этого платежа (UTC ISO)
                created_at       TEXT NOT NULL
            );

            -- События Tribute-вебхука (main.py: handle_tribute_webhook) —
            -- new_subscription/renewed_subscription. UNIQUE(subscription_id,
            -- period_id) — идемпотентность: Tribute ретраит доставку при
            -- таймауте/5xx на нашей стороне, тот же period_id придёт снова.
            CREATE TABLE IF NOT EXISTS tribute_payments (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                telegram_id      TEXT NOT NULL,
                subscription_id  INTEGER NOT NULL,
                period_id        INTEGER NOT NULL,
                event_name       TEXT NOT NULL,   -- 'new_subscription' | 'renewed_subscription'
                amount           INTEGER NOT NULL,
                currency         TEXT NOT NULL,
                expires_at       TEXT NOT NULL,   -- окно Premium ПОСЛЕ этого платежа (UTC ISO)
                created_at       TEXT NOT NULL,
                -- Было UNIQUE(subscription_id, period_id): подавляло покупки
                -- других пользователей и продления того же тарифа.
                UNIQUE(telegram_id, subscription_id, period_id, expires_at)
            );

            -- Скрытые от не-премиум удалённые сообщения (main.py:
            -- handle_deleted_business_messages → тизер «@user удалил(а)
            -- сообщение» с кнопкой «👀 Показать»). Хранит не сам текст, а
            -- id строк business_messages (там уже всё есть) — по кнопке
            -- после оформления Premium показываем ровно то, что было скрыто.
            CREATE TABLE IF NOT EXISTS deleted_reveals (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                owner_user_id   TEXT NOT NULL,
                contact_label   TEXT NOT NULL,   -- как подписать: @username или имя
                message_row_ids TEXT NOT NULL,   -- JSON-список business_messages.id
                created_at      TEXT NOT NULL,
                revealed_at     TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_deleted_reveals_owner ON deleted_reveals(owner_user_id);

            -- Исчезающие медиа собеседника, уже отправленные владельцу копией
            -- (main.py: _save_ephemeral_reply_media) — чтобы второй ответ
            -- на то же сообщение не прислал дубликат.
            -- Что повторить после «👀 Показать» на экране «подпишись на канал»
            -- (main.py: _quota_gate / cb_unlock_reveal). Раньше лежало только в
            -- памяти процесса и терялось при каждом перезапуске бота — юзер
            -- подписывался и получал «пришли ещё раз» вместо ответа.
            CREATE TABLE IF NOT EXISTS pending_unlock (
                user_telegram_id TEXT PRIMARY KEY,
                payload          TEXT NOT NULL,   -- JSON: kind + входящее + снимок диалога
                created_at       TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS saved_ephemeral (
                connection_id TEXT NOT NULL,
                chat_ref      TEXT NOT NULL,
                tg_message_id INTEGER NOT NULL,
                saved_at      TEXT NOT NULL,
                PRIMARY KEY (connection_id, chat_ref, tg_message_id)
            );

            -- Каждый вариант ответа, который бот РЕАЛЬНО показал пользователю
            -- (после генерации, до отправки — считаем и неиспользованные, нужно
            -- для % использования). contact_id может быть NULL (скриншот без
            -- ещё созданного контакта). matched — засчитана ли уже в одно из
            -- исходящих сообщений (см. suggestion_matches), чтобы не отдать её
            -- повторно как кандидата на сопоставление.
            CREATE TABLE IF NOT EXISTS suggestions (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                telegram_id      TEXT NOT NULL,
                contact_id       INTEGER,
                suggestion_text  TEXT NOT NULL,
                suggestion_type  TEXT NOT NULL,   -- 'reply' | 'screenshot' | 'live'
                created_at       TEXT NOT NULL,
                matched          INTEGER NOT NULL DEFAULT 0
            );

            -- Сопоставление реального исходящего business-сообщения с подсказкой,
            -- которую бот показал ранее (см. main._match_outgoing_to_suggestion).
            -- UNIQUE на business_message_id — одно исходящее засчитывается максимум
            -- в одну подсказку (берём лучший ratio при генерации, см. вызывающий код).
            CREATE TABLE IF NOT EXISTS suggestion_matches (
                id                   INTEGER PRIMARY KEY AUTOINCREMENT,
                business_message_id  INTEGER NOT NULL UNIQUE,
                suggestion_id        INTEGER NOT NULL,
                ratio                REAL NOT NULL,
                match_kind           TEXT NOT NULL,   -- 'exact' (ratio>=0.85) | 'edited' (0.5-0.85)
                created_at           TEXT NOT NULL
            );

            -- Расход нейронок по пользователям (с 2026-12-14): сколько
            -- HTTP-вызовов и токенов ушло на пользователя за день. origin —
            -- 'user' (его собственные действия) или 'background'
            -- (авто-пересборка его карточек). Пишет app_state._flush_user_llm_usage
            -- раз в минуту из llm_usage.drain_user_usage. cost_usd — расчёт по
            -- тарифу llm_pricing (0 для бесплатных/неизвестных), не списание.
            CREATE TABLE IF NOT EXISTS giveaway_entries (
                telegram_id TEXT PRIMARY KEY,
                joined_at   TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS giveaway_meta (
                key   TEXT PRIMARY KEY,   -- 'draw' — JSON: seed, excluded, verified
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS user_llm_usage (
                telegram_id       TEXT NOT NULL,
                day               TEXT NOT NULL,   -- UTC, YYYY-MM-DD
                origin            TEXT NOT NULL,
                api_calls         INTEGER NOT NULL DEFAULT 0,
                ok_calls          INTEGER NOT NULL DEFAULT 0,
                input_tokens      INTEGER NOT NULL DEFAULT 0,
                output_tokens     INTEGER NOT NULL DEFAULT 0,
                reasoning_tokens  INTEGER NOT NULL DEFAULT 0,
                cost_usd          REAL NOT NULL DEFAULT 0,
                PRIMARY KEY (telegram_id, day, origin)
            );
        """)
        _migrate_tribute_payment_identity(conn)
        _create_index_if_missing(
            conn, "idx_suggestions_lookup", "suggestions",
            "telegram_id, contact_id, matched, created_at",
        )
        _add_column_if_missing(conn, "users", "auto_mode", "INTEGER DEFAULT 0")
        _add_column_if_missing(conn, "users", "auto_contact_id", "INTEGER")
        _add_column_if_missing(conn, "users", "trial_used", "INTEGER NOT NULL DEFAULT 0")
        _add_column_if_missing(conn, "users", "gender", "TEXT")
        # Откуда узнал о боте — спрашивается только на Business-пути (Автоматизация
        # чатов), сразу после подключения. NULL = не спрашивали/не завершили Business.
        _add_column_if_missing(conn, "users", "acquisition_source", "TEXT")
        # Заблокировал ли юзер бота — узнаём не активной проверкой (такого API у
        # Telegram нет), а пассивно: ставим 1, когда любая отправка ловит
        # TelegramForbiddenError; сбрасываем в 0 при следующем /start. "Последний
        # известный статус", не гарантированно live.
        _add_column_if_missing(conn, "users", "blocked_bot", "INTEGER NOT NULL DEFAULT 0")
        _add_column_if_missing(conn, "users", "demo_trial_used", "INTEGER NOT NULL DEFAULT 0")
        # Старая persistent reply-клавиатура (main_kb(), убрана из кода) у части
        # юзеров ещё физически видна на устройстве — Telegram её не скрывает
        # сам, нужен явный reply_markup=ReplyKeyboardRemove() в чат. 0 (default)
        # = ещё не чистили, разово отправим при следующем визите в главное меню
        # (см. main.py: _send_main_menu). Новым юзерам ставится сразу 1 при
        # /start (cmd_start, is_new) — они эту клавиатуру никогда не видели.
        _add_column_if_missing(conn, "users", "legacy_kb_cleared", "INTEGER NOT NULL DEFAULT 0")
        # Разовая рассылка про снижение цены Premium (main.py:
        # /broadcast_price_drop) — повторный запуск команды должен уходить
        # ТОЛЬКО тем, кто ещё не получал именно эту рассылку (новым юзерам с
        # прошлого раза), а не всем заново. 0 (default) — ещё не отправляли.
        _add_column_if_missing(conn, "users", "price_drop_broadcast_sent", "INTEGER NOT NULL DEFAULT 0")
        # Funnel-напоминания (main.py: _check_funnel_reminders) — на каком
        # шаге воронки последний раз напоминали
        # ('connect'|'trial'|'bond'|NULL), сколько раз подряд по этой же
        # стадии, когда последний раз. Сбрасывается при премиуме и при
        # смене стадии.
        _add_column_if_missing(conn, "users", "funnel_reminder_stage", "TEXT")
        _add_column_if_missing(conn, "users", "funnel_reminder_count", "INTEGER NOT NULL DEFAULT 0")
        _add_column_if_missing(conn, "users", "funnel_reminder_sent_at", "TEXT")
        # Реферальная награда: до какого момента (UTC ISO) у пригласившего
        # активна полная Premium-подписка (имя колонки историческое — раньше
        # награда покрывала только «Анализ собеседника»). NULL = награды нет.
        _add_column_if_missing(conn, "users", "deep_analysis_free_until", "TEXT")
        # Награда за подписку на промо-канал (PROMO_CHANNEL_USERNAME — ПУБЛИЧНЫЙ
        # канал, не путать с приватным PREMIUM_CHANNEL_ID/Tribute). until — окно
        # текущей награды; claimed — разовый флаг НАВСЕГДА, отписка-подписка
        # заново повторную награду не даёт (anti-abuse).
        _add_column_if_missing(conn, "users", "promo_channel_premium_until", "TEXT")
        _add_column_if_missing(conn, "users", "promo_channel_reward_claimed", "INTEGER NOT NULL DEFAULT 0")
        # Пауза промо-Premium при отписке от канала (см. main.py:
        # on_promo_channel_membership_change): remaining_seconds — сколько
        # оставалось на момент отписки, paused_at — когда поставлено на паузу.
        # Оба NULL, если пауза не активна. Возобновление (повторная подписка)
        # переносит remaining_seconds обратно в promo_channel_premium_until и
        # чистит оба поля — claimed-флаг выше НЕ трогается, новая награда не
        # начисляется, просто досчитывается уже выданная.
        _add_column_if_missing(conn, "users", "promo_channel_remaining_seconds", "INTEGER")
        _add_column_if_missing(conn, "users", "promo_channel_paused_at", "TEXT")
        # Личный реферальный код — друг вводит его вручную через /redeem.
        _add_column_if_missing(conn, "users", "referral_code", "TEXT")
        _create_index_if_missing(conn, "idx_users_referral_code", "users", "referral_code", unique=True)
        _add_column_if_missing(conn, "contacts", "username", "TEXT")
        # Ручной диалог («💬 Ответ с CueMe», юзер прислал username вместо
        # простого имени) автослит с реальным Business-контактом того же
        # username, см. main.py: find_unlinked_manual_contact_by_username +
        # merge_manual_contact_into. archived_into_contact_id != NULL — эта
        # запись «архивная» (данные перенесены туда), не удалена физически;
        # list_contacts её больше не отдаёт.
        _add_column_if_missing(conn, "contacts", "archived_into_contact_id", "INTEGER")
        _add_column_if_missing(conn, "message_samples", "contact_label", "TEXT")
        # user_features_summary — подмножество features_summary, убираем дубль
        ms_cols = [r[1] for r in conn.execute("PRAGMA table_info(message_samples)").fetchall()]
        if "user_features_summary" in ms_cols:
            conn.execute("ALTER TABLE message_samples DROP COLUMN user_features_summary")
        # deep_analysis: переход на 4-блочную структуру (совместимость/как писать/
        # длина-ритм-регистр/флаги) — «история по периодам» и «подарки» убраны из
        # фичи. Старый кэш по прежним колонкам структурно несовместим с новым
        # форматом (он же ЛЕНИВЫЙ кэш, не пользовательские данные) — чистим и
        # перегенерируем при следующем открытии «Анализ собеседника».
        da_cols = [r[1] for r in conn.execute("PRAGMA table_info(deep_analysis)").fetchall()]
        if "history_text" in da_cols:
            conn.execute("DELETE FROM deep_analysis")
            conn.execute("ALTER TABLE deep_analysis DROP COLUMN history_text")
            conn.execute("ALTER TABLE deep_analysis DROP COLUMN swot_text")
            conn.execute("ALTER TABLE deep_analysis DROP COLUMN gifts_text")
        _add_column_if_missing(conn, "deep_analysis", "howto_text", "TEXT NOT NULL DEFAULT ''")
        _add_column_if_missing(conn, "deep_analysis", "flags_text", "TEXT NOT NULL DEFAULT ''")
        # 5-й блок «готовое сообщение» — старый 4-блочный кэш структурно неполон,
        # чистим и перегенерируем при следующем открытии.
        if "message_text" not in da_cols:
            conn.execute("DELETE FROM deep_analysis")
        _add_column_if_missing(conn, "deep_analysis", "message_text", "TEXT NOT NULL DEFAULT ''")
        # Блок «Длина/ритм/язык» (style_text) убран целиком по фидбеку — не
        # добавлял интереса к чтению. Старый кэш с этой колонкой структурно
        # неполон под новый 4-блочный формат — чистим и перегенерируем.
        if "style_text" in da_cols:
            conn.execute("DELETE FROM deep_analysis")
            conn.execute("ALTER TABLE deep_analysis DROP COLUMN style_text")
        # 4 разрозненных блока (совместимость/как_писать/флаги/готовое_сообщение)
        # → ЕДИНЫЙ блок из 5 осей с обоснованием — «как писать» и «флаги» на
        # практике пересказывали то же самое, что показывают оси; «готовое
        # сообщение» дублировало отдельную функцию «Ответить за меня».
        # compatibility_text переиспользован под весь единый текст — новых
        # колонок не нужно, howto/flags/message больше не используются.
        if "howto_text" in da_cols:
            conn.execute("DELETE FROM deep_analysis")
            conn.execute("ALTER TABLE deep_analysis DROP COLUMN howto_text")
            conn.execute("ALTER TABLE deep_analysis DROP COLUMN flags_text")
            conn.execute("ALTER TABLE deep_analysis DROP COLUMN message_text")
        # 5 осей + медаль → детерминированные метрики (compatibility_metrics.py,
        # без LLM) + LLM только для интерпретации уже посчитанных фактов —
        # compatibility_text (единый текст под старую 5-осевую систему) больше
        # не пишется, новые данные идут в metrics_json/advice_text. Старый кэш
        # структурно несовместим (там был текст «Название: N/5», тут JSON с
        # интерпретациями) — чистим. last_rebuild_count — тот же паттерн
        # авто-инвалидации по REBUILD_THRESHOLD, что у my_style_per_contact.
        if "metrics_json" not in da_cols:
            conn.execute("DELETE FROM deep_analysis")
        _add_column_if_missing(conn, "deep_analysis", "metrics_json", "TEXT NOT NULL DEFAULT ''")
        _add_column_if_missing(conn, "deep_analysis", "advice_text", "TEXT NOT NULL DEFAULT ''")
        _add_column_if_missing(conn, "deep_analysis", "last_rebuild_count", "INTEGER NOT NULL DEFAULT 0")
        # v2 метрик: добавлена динамика переписки (адаптивная группировка
        # день/неделя/месяц) отдельным блоком + ВЫВОД-синтез всех метрик,
        # раньше был только advice_text. Старый кэш без этих полей неполон —
        # чистим при первом появлении новых колонок.
        if "dynamics_text" not in da_cols:
            conn.execute("DELETE FROM deep_analysis")
        _add_column_if_missing(conn, "deep_analysis", "dynamics_text", "TEXT NOT NULL DEFAULT ''")
        _add_column_if_missing(conn, "deep_analysis", "synthesis_text", "TEXT NOT NULL DEFAULT ''")
        # «Готовое сообщение» возвращено в карточку по фидбеку — колонка та же,
        # что была до 6d58335 (выпилена там вместе с howto/flags как дубль
        # «Ответить с CueMe»), переиспользуем имя. На этот раз рендерится НЕ
        # отдельным tap-to-copy сообщением, а моноширинным блоком внизу той же
        # карточки (см. main.py: _build_rich_analysis_html/_format_deep_analysis_text).
        if "message_text" not in da_cols:
            conn.execute("DELETE FROM deep_analysis")
        _add_column_if_missing(conn, "deep_analysis", "message_text", "TEXT NOT NULL DEFAULT ''")
        # Секция «Тепло» заменена на «Кто чаще задаёт вопросы» — изменилась не
        # схема таблицы, а СОДЕРЖИМОЕ metrics_json (ключ warmth_conflict вместо
        # questions), а карточка рендерит ровно то, что лежит в JSON. Поэтому
        # чистим не по колонкам, а по самому JSON — иначе юзер с уже собранным
        # анализом видел бы удалённую секцию до накопления REBUILD_THRESHOLD
        # новых сообщений. Идемпотентно: пересобранные строки этого ключа уже
        # не содержат, повторный запуск никого не трогает.
        conn.execute("DELETE FROM deep_analysis WHERE metrics_json LIKE '%warmth_conflict%'")
        # deep_style_analysis: переход на компактную 3-блочную карточку (архетип/
        # факты/совет) — «история по периодам» и SWOT убраны, совместимость с
        # лучшим контактом теперь отдельный вычисляемый блок без LLM (не хранится
        # тут). profile_text переиспользован (был «голос и манера», стал «архетип»
        # — тот же по смыслу первый блок). Старый кэш несовместим — чистим.
        dsa_cols = [r[1] for r in conn.execute("PRAGMA table_info(deep_style_analysis)").fetchall()]
        if "history_text" in dsa_cols:
            conn.execute("DELETE FROM deep_style_analysis")
            conn.execute("ALTER TABLE deep_style_analysis DROP COLUMN history_text")
            conn.execute("ALTER TABLE deep_style_analysis DROP COLUMN swot_text")
            conn.execute("ALTER TABLE deep_style_analysis DROP COLUMN tips_text")
        _add_column_if_missing(conn, "deep_style_analysis", "facts_text", "TEXT NOT NULL DEFAULT ''")
        _add_column_if_missing(conn, "deep_style_analysis", "tip_text", "TEXT NOT NULL DEFAULT ''")
        # 4-й блок «пример сообщения» — старый 3-блочный кэш структурно неполон,
        # чистим и перегенерируем при следующем открытии.
        if "message_text" not in dsa_cols:
            conn.execute("DELETE FROM deep_style_analysis")
        _add_column_if_missing(conn, "deep_style_analysis", "message_text", "TEXT NOT NULL DEFAULT ''")
        # Stars-подписка: независимое окно Premium, без привязки к членству в
        # приватном канале Tribute (это отдельный, параллельный способ оплаты,
        # тот же паттерн *_until, что у реферальной и промо-наград выше).
        _add_column_if_missing(conn, "users", "stars_premium_until", "TEXT")
        # Окно Premium, подтверждённое Tribute-вебхуком (main.py:
        # handle_tribute_webhook) — до этой правки Tribute-источник вообще не
        # хранил дату окончания (until всегда был None, см. _premium_expiry_info
        # в main.py: "tribute" источник — дата окончания неизвестна, только
        # факт членства в канале). Теперь, когда вебхук реально приходит,
        # используется как быстрый путь в _is_premium (без похода в Telegram
        # API за get_chat_member) и как источник until для напоминания об
        # истечении (_check_premium_expiry_reminders) — раньше Tribute было
        # структурно невозможно туда включить. Membership-проверка через
        # get_chat_member остаётся как фолбэк для юзеров без этой колонки
        # (оплатили до вебхука, ещё не было renewed_subscription).
        _add_column_if_missing(conn, "users", "tribute_premium_until", "TEXT")
        # Срок (until), про который юзеру уже отправили суточное напоминание об
        # истечении Premium (main._check_premium_expiry_reminders) — сравнение
        # с ТЕКУЩИМ until нужного источника вместо простого boolean-флага: при
        # новом продлении/оплате until меняется сам, повторного явного сброса
        # флага в местах продления не нужно (см. get_premium_expiry_reminder_until).
        _add_column_if_missing(conn, "users", "premium_expiry_reminder_until", "TEXT")
        # Одноразовый бесплатный пробник на «Анализ собеседника» и отдельно на
        # «Идеальное свидание» — НЕ то же самое, что users.trial_used (это
        # счётчик «Ответ с CueMe» из FREE_TRIAL_REQUESTS попыток). Каждая из
        # этих двух фич даёт РОВНО ОДИН бесплатный успешный запуск без
        # Premium, см. main.py: _require_premium_or_free_trial.
        _add_column_if_missing(conn, "users", "analysis_trial_used", "INTEGER NOT NULL DEFAULT 0")
        _add_column_if_missing(conn, "users", "date_trial_used", "INTEGER NOT NULL DEFAULT 0")
        # Фото из Business-переписки (только они несут реальный Telegram
        # file_id, который бот может скачать — фото из JSON-экспорта на
        # диске пользователя, не у нас, поэтому imported_messages не трогаем).
        # text у такого сообщения обычно NULL (нет подписи к фото) — само
        # сообщение уже сохранялось и раньше, просто file_id нигде не
        # оседал и был потерян навсегда.
        _add_column_if_missing(conn, "business_messages", "photo_file_id", "TEXT")
        # То же самое, что photo_file_id выше, но для остальных типов медиа —
        # обычное видео, видеосообщение-кружок, голосовое (main.py:
        # handle_business_message/handle_deleted_business_messages: пересылка
        # владельцу самого файла при удалении собеседником, не только текста/
        # транскрипта). voice_file_id — сырое аудио ОТДЕЛЬНО от text (там уже
        # лежит расшифровка Whisper, см. _message_text) — оба поля нужны
        # одновременно: текст для карточек стиля, file_id для пересылки.
        _add_column_if_missing(conn, "business_messages", "video_file_id", "TEXT")
        _add_column_if_missing(conn, "business_messages", "video_note_file_id", "TEXT")
        _add_column_if_missing(conn, "business_messages", "voice_file_id", "TEXT")
        # Все типы сообщений Business API, не только 4 медиа выше (main.py:
        # _extract_business_content — сохранение, _send_deleted_content —
        # показ при удалении). content_type: text/photo/video/video_note/
        # voice/audio/document/sticker/animation/location/venue/contact/poll/
        # dice/other. media_json — метаданные по типу (file_id,
        # file_unique_id, имя, mime, размер, длительность, координаты,
        # вопрос опроса и т.д.; байты файлов не храним). entities_json —
        # форматирование текста/подписи (жирный, ссылки, custom_emoji…).
        # У старых строк content_type = NULL — тип вычисляется на лету по
        # 4 колонкам *_file_id (main._row_content_type), они не удаляются.
        _add_column_if_missing(conn, "business_messages", "content_type", "TEXT")
        _add_column_if_missing(conn, "business_messages", "media_json", "TEXT")
        _add_column_if_missing(conn, "business_messages", "entities_json", "TEXT")
        _add_column_if_missing(conn, "business_messages", "reply_to_tg_message_id", "INTEGER")
        _add_column_if_missing(conn, "business_messages", "media_group_id", "TEXT")
        _add_column_if_missing(conn, "business_messages", "forward_info", "TEXT")
        # Разовая рассылка про уведомления об удалённых сообщениях (main.py:
        # /broadcast_deleted_messages) — тот же паттерн, что
        # price_drop_broadcast_sent выше: повторный запуск уходит только
        # тем, кто ещё не получал именно эту рассылку.
        _add_column_if_missing(conn, "users", "deleted_messages_broadcast_sent", "INTEGER NOT NULL DEFAULT 0")
        # Разовая рассылка «удалённые сообщения теперь только по Premium»
        # (main.py: /broadcast_deleted_paywall) — тот же паттерн.
        _add_column_if_missing(conn, "users", "deleted_paywall_broadcast_sent", "INTEGER NOT NULL DEFAULT 0")
        # Бонусные попытки к базовому бесплатному лимиту (FREE_TRIAL_REQUESTS/1/1)
        # — замена рефералки/промо-канала, раньше выдававших временное окно
        # полного Premium (deep_analysis_free_until/promo_channel_premium_until
        # выше). Суммируются из обоих источников (подписка на канал разово,
        # рефералка за каждого друга) — не нужно помнить, откуда взялся бонус.
        _add_column_if_missing(conn, "users", "reply_trial_bonus", "INTEGER NOT NULL DEFAULT 0")
        _add_column_if_missing(conn, "users", "analysis_trial_bonus", "INTEGER NOT NULL DEFAULT 0")
        _add_column_if_missing(conn, "users", "date_trial_bonus", "INTEGER NOT NULL DEFAULT 0")
        # Настройки раздела «🗑 Удалённые сообщения» (main.py: _watch_settings_*)
        # — присылать ли удалённые/изменённые собеседником и сохранять ли
        # исчезающие медиа. 1 = включено, по умолчанию всё включено.
        _add_column_if_missing(conn, "users", "watch_deleted", "INTEGER NOT NULL DEFAULT 1")
        _add_column_if_missing(conn, "users", "watch_edited", "INTEGER NOT NULL DEFAULT 1")
        _add_column_if_missing(conn, "users", "watch_ephemeral", "INTEGER NOT NULL DEFAULT 1")
        _add_column_if_missing(conn, "business_messages", "deleted_at", "TEXT")
        # Последнее действие юзера В БОТЕ (кнопка/команда/сообщение боту, не
        # сообщения собеседников) — пишет LastActionMiddleware в main.py, для
        # блока «Где уходят» в /users. NULL — с момента появления колонки
        # юзер ничего не делал (история до этого не восстанавливается).
        _add_column_if_missing(conn, "users", "last_action", "TEXT")
        _add_column_if_missing(conn, "users", "last_action_at", "TEXT")
        _add_column_if_missing(conn, "users", "telegram_username", "TEXT")
        # Награда пригласившему за ПЕРВУЮ оплату друга (неделя Premium) —
        # момент выдачи; NULL = ещё не выдавали. Одна награда на друга.
        _add_column_if_missing(conn, "referrals", "paid_reward_at", "TEXT")

        # Индексы под горячие выборки (пересборка карточек, чтение истории)
        _create_index_if_missing(
            conn, "idx_biz_msgs_lookup", "business_messages",
            "owner_user_id, chat_ref, direction, date",
        )
        _create_index_if_missing(
            conn, "idx_imported_lookup", "imported_messages",
            "contact_id, direction",
        )
        # Было: полный DELETE/GROUP BY на КАЖДОМ старте, даже при готовом
        # UNIQUE. На большой базе это блокировало записи и запуск на минуты.
        # Очистка нужна только до первой установки уникальности; NULL-id
        # по-прежнему не трогаем. Сама старая миграция оставлена ниже.
        dedup_ready = False
        for index in conn.execute("PRAGMA index_list(business_messages)").fetchall():
            if not index[2]:
                continue
            name = index[1].replace('"', '""')
            columns = [r[2] for r in conn.execute(f'PRAGMA index_info("{name}")').fetchall()]
            if columns == ["connection_id", "chat_ref", "tg_message_id"]:
                dedup_ready = True
        if not dedup_ready:
            conn.execute(
                """
                DELETE FROM business_messages
                WHERE tg_message_id IS NOT NULL
                  AND id NOT IN (
                      SELECT MIN(id) FROM business_messages
                      WHERE tg_message_id IS NOT NULL
                      GROUP BY connection_id, chat_ref, tg_message_id
                  )
                """
            )
        _create_index_if_missing(
            conn, "idx_biz_msg_unique", "business_messages",
            "connection_id, chat_ref, tg_message_id", unique=True,
        )


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ── users ─────────────────────────────────────────────────────────────────────

def get_user(telegram_id: str) -> sqlite3.Row | None:
    with _conn() as conn:
        return conn.execute(
            "SELECT * FROM users WHERE telegram_id = ?", (telegram_id,)
        ).fetchone()


def users_report_snapshot() -> dict:
    """Пакетный снимок тяжёлых метрик /users вместо запросов на каждый контакт."""
    with _conn() as conn:
        conn.execute("BEGIN")
        contacts = {}
        for row in conn.execute("SELECT * FROM contacts WHERE archived_into_contact_id IS NULL"):
            contacts.setdefault(row["user_telegram_id"], []).append(dict(row))
        messages = {}
        # Сначала группируем сообщения; соединение сырых таблиц умножило бы строки.
        for row in conn.execute("""
            SELECT c.user_telegram_id AS tid, SUM(b.n) AS n
            FROM contacts c JOIN business_chat_refs r ON r.contact_id=c.id
                AND r.owner_user_id=c.user_telegram_id
            JOIN (SELECT owner_user_id, chat_ref, COUNT(*) n FROM business_messages
                  GROUP BY owner_user_id, chat_ref) b
                ON b.owner_user_id=r.owner_user_id AND b.chat_ref=r.chat_ref
            WHERE c.archived_into_contact_id IS NULL GROUP BY c.user_telegram_id
        """):
            messages[row["tid"]] = row["n"]
        for row in conn.execute("""
            SELECT c.user_telegram_id AS tid, COUNT(*) AS n
            FROM imported_messages m JOIN contacts c ON c.id=m.contact_id
            WHERE c.archived_into_contact_id IS NULL GROUP BY c.user_telegram_id
        """):
            messages[row["tid"]] = messages.get(row["tid"], 0) + row["n"]
        latest = {}
        for row in conn.execute("SELECT * FROM business_connections ORDER BY created_at DESC"):
            latest.setdefault(row["owner_user_id"], dict(row))
        events = {r[0]: r[1] for r in conn.execute(
            "SELECT user_telegram_id, MAX(ts) FROM events "
            "WHERE event_type NOT IN ('bot_blocked', 'business_disconnected') GROUP BY user_telegram_id")}
        incoming = {r[0]: r[1] for r in conn.execute(
            "SELECT owner_user_id, MAX(date) FROM business_messages WHERE direction='in' GROUP BY owner_user_id")}
        stars = {r["telegram_id"]: dict(r) for r in conn.execute("""
            SELECT telegram_id, COUNT(*) AS stars_payments_count,
                   SUM(stars_amount) AS stars_paid_total, MAX(created_at) AS stars_last_paid_at
            FROM star_payments WHERE tier != 'gift' AND stars_amount > 0 GROUP BY telegram_id
        """)}
        premium = {r["telegram_id"]: dict(r) for r in conn.execute(
            "SELECT telegram_id, stars_premium_until, tribute_premium_until FROM users")}
        last_payment = {}
        for row in conn.execute("SELECT * FROM star_payments ORDER BY created_at DESC, id DESC"):
            last_payment.setdefault(row["telegram_id"], dict(row))
    return dict(contacts=contacts, messages=messages, latest=latest,
                events=events, incoming=incoming, stars=stars,
                premium=premium, last_payment=last_payment)


def list_all_users() -> list[sqlite3.Row]:
    """Все пользователи (для админ-отчётов /users, /sources) — старые первыми."""
    with _conn() as conn:
        return conn.execute(
            "SELECT telegram_id, gender, created_at, trial_used, "
            "deep_analysis_free_until, promo_channel_premium_until, "
            "acquisition_source, blocked_bot, last_action, last_action_at, "
            "reply_trial_bonus, analysis_trial_bonus, date_trial_bonus "
            "FROM users ORDER BY created_at"
        ).fetchall()


def _set_blocked(telegram_id: str, blocked: int, reason: str) -> None:
    """Меняет blocked_bot и пишет событие с датой — только при реальной смене."""
    with _conn() as conn:
        changed = conn.execute(
            "UPDATE users SET blocked_bot = ? WHERE telegram_id = ? AND COALESCE(blocked_bot, 0) != ?",
            (blocked, telegram_id, blocked),
        ).rowcount
        if changed:
            conn.execute(
                "INSERT INTO events (ts, user_telegram_id, event_type, meta) VALUES (?, ?, ?, ?)",
                (_now(), telegram_id, "bot_blocked" if blocked else "bot_unblocked", reason),
            )


def mark_bot_blocked(telegram_id: str, reason: str = "send_failed") -> None:
    """Ставит blocked_bot=1 — при TelegramForbiddenError на отправке или
    когда Telegram сам сообщил о блокировке (reason='kicked')."""
    _set_blocked(telegram_id, 1, reason)


def mark_bot_unblocked(telegram_id: str, reason: str = "start") -> None:
    """Сбрасывает blocked_bot — при живом /start или разблокировке."""
    _set_blocked(telegram_id, 0, reason)


def is_legacy_kb_cleared(telegram_id: str) -> bool:
    """True — либо уже чистили старую reply-клавиатуру этому юзеру, либо он
    новый и никогда её не видел (см. _add_column_if_missing выше)."""
    with _conn() as conn:
        row = conn.execute(
            "SELECT legacy_kb_cleared FROM users WHERE telegram_id = ?", (telegram_id,)
        ).fetchone()
    return bool(row and row["legacy_kb_cleared"])


def mark_legacy_kb_cleared(telegram_id: str) -> None:
    with _conn() as conn:
        conn.execute(
            "UPDATE users SET legacy_kb_cleared = 1 WHERE telegram_id = ?", (telegram_id,)
        )


def get_users_without_price_drop_broadcast() -> list[sqlite3.Row]:
    """Юзеры, которым ещё НЕ уходила рассылка про снижение цены Premium —
    повторный /broadcast_price_drop шлёт только им (новым с прошлого раза),
    не всем заново."""
    with _conn() as conn:
        return conn.execute(
            "SELECT telegram_id FROM users WHERE price_drop_broadcast_sent = 0",
        ).fetchall()


def mark_price_drop_broadcast_sent(telegram_id: str) -> None:
    with _conn() as conn:
        conn.execute(
            "UPDATE users SET price_drop_broadcast_sent = 1 WHERE telegram_id = ?", (telegram_id,)
        )


def get_users_for_funnel_scan() -> list[sqlite3.Row]:
    """Все юзеры для ежедневного прохода funnel-напоминаний — Business-
    подключение и премиум проверяются отдельно на каждого в main.py, как и
    в _check_premium_expiry_reminders."""
    with _conn() as conn:
        return conn.execute(
            "SELECT telegram_id, created_at, blocked_bot, "
            "funnel_reminder_stage, funnel_reminder_count, funnel_reminder_sent_at "
            "FROM users"
        ).fetchall()


def set_funnel_reminder_state(
    telegram_id: str, stage: str | None, count: int, sent_at: str | None,
) -> None:
    with _conn() as conn:
        conn.execute(
            "UPDATE users SET funnel_reminder_stage = ?, funnel_reminder_count = ?, "
            "funnel_reminder_sent_at = ? WHERE telegram_id = ?",
            (stage, count, sent_at, telegram_id),
        )


def count_business_messages_for_owner(owner_user_id: str) -> int:
    """Сколько сообщений уже накопилось в Business-потоке юзера — для
    персонализации funnel-напоминания стадии 'trial' реальной цифрой."""
    with _conn() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM business_messages WHERE owner_user_id = ?",
            (owner_user_id,),
        ).fetchone()
    return row["n"] if row else 0


def get_best_active_contact_for_funnel(
    owner_user_id: str, min_total: int = 12, min_in: int = 4, max_days_since_last: int = 14,
) -> sqlite3.Row | None:
    """Контакт с самой активной перепиской — для funnel-напоминания стадии
    'bond' (использовал триал). Честный порог, без вердикта о качестве
    отношений (факт, не оценка):
    - min_total сообщений суммарно (не пустая переписка на 2 слова)
    - min_in входящих от собеседника (не монолог юзера в один конец)
    - последнее сообщение не старше max_days_since_last дней (не мёртвая
      переписка)
    Ни один контакт не проходит порог → None, стадия 'bond' для этого
    юзера молчит (тишина лучше вранья про "связь", которой не видно).
    bm.date и cutoff — оба ISO в UTC с "+00:00" (event.date.isoformat()),
    поэтому строковое сравнение в HAVING корректно."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=max_days_since_last)).isoformat()
    with _conn() as conn:
        rows = conn.execute(
            """
            SELECT bcr.contact_id AS contact_id,
                   c.display_name AS display_name,
                   c.username AS username,
                   COUNT(*) AS total,
                   SUM(CASE WHEN bm.direction = 'in' THEN 1 ELSE 0 END) AS in_count,
                   MAX(bm.date) AS last_date
            FROM business_messages bm
            JOIN business_chat_refs bcr
                ON bm.chat_ref = bcr.chat_ref AND bm.owner_user_id = bcr.owner_user_id
            JOIN contacts c ON c.id = bcr.contact_id
            WHERE bm.owner_user_id = ?
            GROUP BY bcr.contact_id
            HAVING total >= ? AND in_count >= ? AND last_date >= ?
            ORDER BY total DESC
            LIMIT 1
            """,
            (owner_user_id, min_total, min_in, cutoff),
        ).fetchall()
    return rows[0] if rows else None


def get_user_typical_active_hour_utc(owner_user_id: str) -> int | None:
    """Самый частый час (UTC, 0-23) реальной активности юзера по его
    business-сообщениям — прокси для часового пояса без явного его
    хранения: у бота нет данных о часовом поясе, но есть факт, когда
    человек реально пишет. None, если сообщений ещё нет (см. main.py —
    там для этого случая дефолт "вечер по МСК"). Только direction='out' —
    входящие показывают, когда пишет собеседник, а не сам юзер."""
    # Было: в Python приезжали даты ВСЕХ исходящих и разбирались по одной
    # (десятки тысяч строк на активного юзера). Час — символы 12-13 ISO-даты,
    # считает сама SQLite; битые даты отсеивает GLOB.
    with _conn() as conn:
        row = conn.execute(
            "SELECT substr(date, 12, 2) AS hour, COUNT(*) AS n FROM business_messages "
            "WHERE owner_user_id = ? AND direction = 'out' "
            "AND substr(date, 11, 4) GLOB 'T[0-2][0-9]:' "
            "GROUP BY hour ORDER BY n DESC, hour LIMIT 1",
            (owner_user_id,),
        ).fetchone()
    return int(row["hour"]) if row else None


def get_users_without_deleted_messages_broadcast() -> list[sqlite3.Row]:
    """Юзеры, которым ещё НЕ уходила рассылка про уведомления об удалённых
    сообщениях — повторный /broadcast_deleted_messages шлёт только им (новым
    с прошлого раза), не всем заново. Тот же паттерн, что
    get_users_without_price_drop_broadcast выше."""
    with _conn() as conn:
        return conn.execute(
            "SELECT telegram_id FROM users WHERE deleted_messages_broadcast_sent = 0",
        ).fetchall()


def mark_deleted_messages_broadcast_sent(telegram_id: str) -> None:
    with _conn() as conn:
        conn.execute(
            "UPDATE users SET deleted_messages_broadcast_sent = 1 WHERE telegram_id = ?", (telegram_id,)
        )


def get_users_without_deleted_paywall_broadcast() -> list[sqlite3.Row]:
    """Юзеры, которым ещё НЕ уходила рассылка «удалённые сообщения теперь
    только по Premium» (/broadcast_deleted_paywall). Премиум отсеивается в
    main.py на отправке — тут без него, это не поле users."""
    with _conn() as conn:
        return conn.execute(
            "SELECT telegram_id FROM users WHERE deleted_paywall_broadcast_sent = 0",
        ).fetchall()


def mark_deleted_paywall_broadcast_sent(telegram_id: str) -> None:
    with _conn() as conn:
        conn.execute(
            "UPDATE users SET deleted_paywall_broadcast_sent = 1 WHERE telegram_id = ?", (telegram_id,)
        )


def upsert_user(telegram_id: str, my_id: str) -> None:
    with _conn() as conn:
        conn.execute(
            """
            INSERT INTO users (telegram_id, my_id, created_at)
            VALUES (?, ?, ?)
            ON CONFLICT(telegram_id) DO UPDATE SET my_id = excluded.my_id
            """,
            (telegram_id, my_id, _now()),
        )


def get_trial_used(telegram_id: str) -> int:
    with _conn() as conn:
        row = conn.execute(
            "SELECT trial_used FROM users WHERE telegram_id = ?", (telegram_id,)
        ).fetchone()
    return row["trial_used"] if row else 0


def increment_trial_used(telegram_id: str) -> None:
    with _conn() as conn:
        conn.execute(
            "UPDATE users SET trial_used = trial_used + 1 WHERE telegram_id = ?",
            (telegram_id,),
        )


# get_analysis_trial_used/get_date_trial_used — было флагом 0/1 (одна
# бесплатная попытка на весь аккаунт), заменено на счётчик использований
# (get_analysis_trial_count/get_date_trial_count), т.к. лимит теперь
# "1 + бонус" (см. REFERRAL_*_BONUS/PROMO_CHANNEL_*_BONUS в config.py) —
# колонки те же (тип уже был INTEGER), просто другая семантика значения.
# Оставлено закомментированным на случай отката.
# def get_analysis_trial_used(telegram_id: str) -> bool:
#     with _conn() as conn:
#         row = conn.execute(
#             "SELECT analysis_trial_used FROM users WHERE telegram_id = ?", (telegram_id,)
#         ).fetchone()
#     return bool(row["analysis_trial_used"]) if row else False


def get_analysis_trial_count(telegram_id: str) -> int:
    """Сколько раз уже использован бесплатный «Анализ собеседника» (база —
    1 попытка, + бонус за рефералку/промо-канал, см. get_analysis_trial_bonus)."""
    with _conn() as conn:
        row = conn.execute(
            "SELECT analysis_trial_used FROM users WHERE telegram_id = ?", (telegram_id,)
        ).fetchone()
    return row["analysis_trial_used"] if row else 0


def mark_analysis_trial_used(telegram_id: str) -> None:
    with _conn() as conn:
        conn.execute(
            "UPDATE users SET analysis_trial_used = analysis_trial_used + 1 WHERE telegram_id = ?",
            (telegram_id,),
        )


# def get_date_trial_used(telegram_id: str) -> bool:
#     with _conn() as conn:
#         row = conn.execute(
#             "SELECT date_trial_used FROM users WHERE telegram_id = ?", (telegram_id,)
#         ).fetchone()
#     return bool(row["date_trial_used"]) if row else False


def get_date_trial_count(telegram_id: str) -> int:
    """Сколько раз уже использовано бесплатное «Идеальное свидание» (база —
    1 попытка, + бонус за рефералку/промо-канал, см. get_date_trial_bonus)."""
    with _conn() as conn:
        row = conn.execute(
            "SELECT date_trial_used FROM users WHERE telegram_id = ?", (telegram_id,)
        ).fetchone()
    return row["date_trial_used"] if row else 0


def mark_date_trial_used(telegram_id: str) -> None:
    with _conn() as conn:
        conn.execute(
            "UPDATE users SET date_trial_used = date_trial_used + 1 WHERE telegram_id = ?",
            (telegram_id,),
        )


# Бонусные попытки (рефералка/промо-канал) — суммируются поверх базового
# бесплатного лимита (FREE_TRIAL_REQUESTS/1/1), не дают полный Premium (как
# было раньше через deep_analysis_free_until/promo_channel_premium_until).
def add_reply_trial_bonus(telegram_id: str, amount: int) -> None:
    with _conn() as conn:
        conn.execute(
            """
            INSERT INTO users (telegram_id, my_id, created_at, reply_trial_bonus)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(telegram_id) DO UPDATE SET reply_trial_bonus = reply_trial_bonus + excluded.reply_trial_bonus
            """,
            (telegram_id, f"user{telegram_id}", _now(), amount),
        )


def get_reply_trial_bonus(telegram_id: str) -> int:
    with _conn() as conn:
        row = conn.execute(
            "SELECT reply_trial_bonus FROM users WHERE telegram_id = ?", (telegram_id,)
        ).fetchone()
    return row["reply_trial_bonus"] if row else 0


def add_analysis_trial_bonus(telegram_id: str, amount: int) -> None:
    with _conn() as conn:
        conn.execute(
            """
            INSERT INTO users (telegram_id, my_id, created_at, analysis_trial_bonus)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(telegram_id) DO UPDATE SET analysis_trial_bonus = analysis_trial_bonus + excluded.analysis_trial_bonus
            """,
            (telegram_id, f"user{telegram_id}", _now(), amount),
        )


def get_analysis_trial_bonus(telegram_id: str) -> int:
    with _conn() as conn:
        row = conn.execute(
            "SELECT analysis_trial_bonus FROM users WHERE telegram_id = ?", (telegram_id,)
        ).fetchone()
    return row["analysis_trial_bonus"] if row else 0


def add_date_trial_bonus(telegram_id: str, amount: int) -> None:
    with _conn() as conn:
        conn.execute(
            """
            INSERT INTO users (telegram_id, my_id, created_at, date_trial_bonus)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(telegram_id) DO UPDATE SET date_trial_bonus = date_trial_bonus + excluded.date_trial_bonus
            """,
            (telegram_id, f"user{telegram_id}", _now(), amount),
        )


def get_date_trial_bonus(telegram_id: str) -> int:
    with _conn() as conn:
        row = conn.execute(
            "SELECT date_trial_bonus FROM users WHERE telegram_id = ?", (telegram_id,)
        ).fetchone()
    return row["date_trial_bonus"] if row else 0


def get_gender(telegram_id: str) -> str | None:
    with _conn() as conn:
        row = conn.execute(
            "SELECT gender FROM users WHERE telegram_id = ?", (telegram_id,)
        ).fetchone()
    return row["gender"] if row else None


def set_gender(telegram_id: str, gender: str) -> None:
    """Ставит пол; создаёт строку users, если её ещё нет (пол спрашивается в
    самом начале, до upsert_user из остального онбординга)."""
    with _conn() as conn:
        conn.execute(
            """
            INSERT INTO users (telegram_id, my_id, created_at, gender)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(telegram_id) DO UPDATE SET gender = excluded.gender
            """,
            (telegram_id, f"user{telegram_id}", _now(), gender),
        )


def get_acquisition_source(telegram_id: str) -> str | None:
    with _conn() as conn:
        row = conn.execute(
            "SELECT acquisition_source FROM users WHERE telegram_id = ?", (telegram_id,)
        ).fetchone()
    return row["acquisition_source"] if row else None


def set_acquisition_source(telegram_id: str, source: str) -> None:
    """Ставит источник привлечения; создаёт строку users, если её ещё нет
    (спрашивается сразу после подключения Business, до upsert_user из
    остального онбординга)."""
    with _conn() as conn:
        conn.execute(
            """
            INSERT INTO users (telegram_id, my_id, created_at, acquisition_source)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(telegram_id) DO UPDATE SET acquisition_source = excluded.acquisition_source
            """,
            (telegram_id, f"user{telegram_id}", _now(), source),
        )


# ── contacts ──────────────────────────────────────────────────────────────────

def get_or_create_contact(
    user_telegram_id: str, original_from_id: str, display_name: str
) -> int:
    with _conn() as conn:
        row = conn.execute(
            "SELECT id FROM contacts WHERE user_telegram_id = ? AND original_from_id = ?",
            (user_telegram_id, original_from_id),
        ).fetchone()
        if row:
            return row["id"]
        alias = str(uuid.uuid4())
        # Было: простой INSERT. Два бизнес-сообщения от нового собеседника
        # почти одновременно (потоки asyncio.to_thread) оба не находили
        # контакт, второй INSERT падал на UNIQUE(user_telegram_id,
        # original_from_id) — и его сообщение не сохранялось (32 за 14.12).
        # Теперь проигравший гонку берёт уже созданную строку.
        cur = conn.execute(
            """
            INSERT INTO contacts
                (user_telegram_id, contact_alias, original_from_id, display_name)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_telegram_id, original_from_id) DO NOTHING
            """,
            (user_telegram_id, alias, original_from_id, display_name),
        )
        if cur.rowcount:
            return cur.lastrowid
        return conn.execute(
            "SELECT id FROM contacts WHERE user_telegram_id = ? AND original_from_id = ?",
            (user_telegram_id, original_from_id),
        ).fetchone()["id"]


def list_contacts(user_telegram_id: str) -> list[sqlite3.Row]:
    # archived_into_contact_id IS NULL — заархивированные автослиянием
    # ручные диалоги (см. merge_manual_contact_into) больше не показываем,
    # их данные уже перенесены на реальный контакт.
    with _conn() as conn:
        return conn.execute(
            "SELECT * FROM contacts WHERE user_telegram_id = ? AND archived_into_contact_id IS NULL",
            (user_telegram_id,),
        ).fetchall()


def contact_last_message_at(owner_user_id: str) -> dict[int, str]:
    """contact_id → время последнего сообщения (ISO, UTC с поясом) по всем
    контактам юзера — одним запросом, без похода в базу на каждый контакт.
    Для сортировки списков контактов «сначала недавние». Считает и живое
    подключение (business_messages), и JSON-экспорт (imported_messages);
    у JSON даты без пояса, поэтому MAX берётся по каждому источнику отдельно
    и сводится в Python через _normalize_msg_date. Контактов без сообщений
    в ответе нет."""
    with _conn() as conn:
        rows = conn.execute(
            """
            SELECT bcr.contact_id AS contact_id, 'biz' AS src, MAX(bm.date) AS last_date
            FROM business_messages bm
            JOIN business_chat_refs bcr
                ON bm.chat_ref = bcr.chat_ref AND bm.owner_user_id = bcr.owner_user_id
            WHERE bm.owner_user_id = ?
            GROUP BY bcr.contact_id
            UNION ALL
            SELECT im.contact_id, 'imp', MAX(im.date)
            FROM imported_messages im
            JOIN contacts c ON c.id = im.contact_id
            WHERE c.user_telegram_id = ?
            GROUP BY im.contact_id
            """,
            (owner_user_id, owner_user_id),
        ).fetchall()
    out: dict[int, str] = {}
    for r in rows:
        d = _normalize_msg_date(r["last_date"], timezone.utc if r["src"] == "biz" else _IMPORT_TZ)
        if d and (r["contact_id"] not in out or d > out[r["contact_id"]]):
            out[r["contact_id"]] = d
    return out


def get_contact_by_id(contact_id: int) -> sqlite3.Row | None:
    with _conn() as conn:
        return conn.execute(
            "SELECT * FROM contacts WHERE id = ?", (contact_id,)
        ).fetchone()


def update_contact_username(contact_id: int, username: str) -> None:
    with _conn() as conn:
        conn.execute(
            "UPDATE contacts SET username = ? WHERE id = ?",
            (username, contact_id),
        )


def find_unlinked_manual_contact_by_username(user_telegram_id: str, username: str) -> sqlite3.Row | None:
    """Ручной диалог этого юзера бота («💬 Ответ с CueMe» → LiveDialogue,
    original_from_id = "live_<uuid>", т.е. БЕЗ привязки к реальному
    telegram_id) с сохранённым username, совпадающим (без учёта регистра и
    "@") с указанным. Уже заархивированные (см. merge_manual_contact_into)
    не возвращаются. Для автослияния с реальным Business-контактом того же
    username, см. main._persist_business_message."""
    norm = username.lstrip("@").lower()
    with _conn() as conn:
        rows = conn.execute(
            """
            SELECT * FROM contacts
            WHERE user_telegram_id = ?
              AND username IS NOT NULL AND LOWER(username) = ?
              AND archived_into_contact_id IS NULL
            """,
            (user_telegram_id, norm),
        ).fetchall()
    for row in rows:
        if row["original_from_id"].startswith("live_"):
            return row
    return None


# Таблицы, где contact_id — PRIMARY KEY (максимум одна строка на контакт) —
# для них перенос при слиянии безопасен без риска конфликта PK ТОЛЬКО если
# у контакта-приёмника такой строки ещё нет (гарантировано в
# merge_manual_contact_into: реальный контакт там всегда только что создан).
_MERGE_TABLES_SINGLE_ROW = (
    "interaction_cards", "message_samples", "my_style_per_contact",
    "deep_analysis", "ideal_date", "running_notes",
)
# Таблицы, где на контакт может быть много строк — переносим их все.
_MERGE_TABLES_MULTI_ROW = ("imported_messages", "suggestions")


def merge_manual_contact_into(manual_contact_id: int, real_contact_id: int) -> None:
    """Переносит все накопленные по ручному диалогу данные (сообщения,
    карточки стиля/собеседника, заметки живого коучинга, готовые разборы) на
    настоящий Business-контакт и архивирует исходную запись (не удаляет —
    archived_into_contact_id, см. list_contacts/find_unlinked_manual_contact_by_username)."""
    with _conn() as conn:
        for table in _MERGE_TABLES_SINGLE_ROW + _MERGE_TABLES_MULTI_ROW:
            conn.execute(
                f"UPDATE {table} SET contact_id = ? WHERE contact_id = ?",
                (real_contact_id, manual_contact_id),
            )
        conn.execute(
            "UPDATE contacts SET archived_into_contact_id = ? WHERE id = ?",
            (real_contact_id, manual_contact_id),
        )


# ── style cards ───────────────────────────────────────────────────────────────

def save_style_card(user_telegram_id: str, card_text: str) -> None:
    with _conn() as conn:
        conn.execute(
            """
            INSERT INTO style_cards (user_telegram_id, card_text, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(user_telegram_id) DO UPDATE SET
                card_text  = excluded.card_text,
                updated_at = excluded.updated_at
            """,
            (user_telegram_id, card_text, _now()),
        )


def get_style_card(user_telegram_id: str) -> str | None:
    with _conn() as conn:
        row = conn.execute(
            "SELECT card_text FROM style_cards WHERE user_telegram_id = ?",
            (user_telegram_id,),
        ).fetchone()
        return row["card_text"] if row else None


def get_style_card_updated_at(user_telegram_id: str) -> datetime | None:
    """Когда общий портрет последний раз сохранён (UTC); None — портрета нет."""
    with _conn() as conn:
        row = conn.execute(
            "SELECT updated_at FROM style_cards WHERE user_telegram_id = ?",
            (user_telegram_id,),
        ).fetchone()
    if not row or not row["updated_at"]:
        return None
    try:
        dt = datetime.fromisoformat(row["updated_at"])
    except (TypeError, ValueError):
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


def delete_style_card(user_telegram_id: str) -> None:
    with _conn() as conn:
        conn.execute(
            "DELETE FROM style_cards WHERE user_telegram_id = ?", (user_telegram_id,)
        )


# ── interaction cards ─────────────────────────────────────────────────────────

def save_interaction_card(contact_id: int, card_text: str) -> None:
    with _conn() as conn:
        conn.execute(
            """
            INSERT INTO interaction_cards (contact_id, card_text, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(contact_id) DO UPDATE SET
                card_text  = excluded.card_text,
                updated_at = excluded.updated_at
            """,
            (contact_id, card_text, _now()),
        )


def get_interaction_card(contact_id: int) -> str | None:
    with _conn() as conn:
        row = conn.execute(
            "SELECT card_text FROM interaction_cards WHERE contact_id = ?",
            (contact_id,),
        ).fetchone()
        return row["card_text"] if row else None


# ── running notes («Живой диалог» — накопительные заметки без порога) ─────────

def get_running_notes(contact_id: int) -> dict | None:
    with _conn() as conn:
        row = conn.execute(
            "SELECT notes_text, message_count, updated_at FROM running_notes WHERE contact_id = ?",
            (contact_id,),
        ).fetchone()
        return dict(row) if row else None


def save_running_notes(contact_id: int, notes_text: str, message_count: int) -> None:
    with _conn() as conn:
        conn.execute(
            """
            INSERT INTO running_notes (contact_id, notes_text, message_count, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(contact_id) DO UPDATE SET
                notes_text    = excluded.notes_text,
                message_count = excluded.message_count,
                updated_at    = excluded.updated_at
            """,
            (contact_id, notes_text, message_count, _now()),
        )


# ── message samples (для ленивой генерации карточек) ──────────────────────────

def save_message_samples(
    contact_id: int,
    my_sample: list[str],
    contact_sample: list[str],
    features_summary: str,
    contact_label: str = "",
) -> None:
    with _conn() as conn:
        conn.execute(
            """
            INSERT INTO message_samples
                (contact_id, my_sample, contact_sample, features_summary, contact_label)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(contact_id) DO UPDATE SET
                my_sample        = excluded.my_sample,
                contact_sample   = excluded.contact_sample,
                features_summary = excluded.features_summary,
                contact_label    = excluded.contact_label
            """,
            (
                contact_id,
                json.dumps(my_sample, ensure_ascii=False),
                json.dumps(contact_sample, ensure_ascii=False),
                features_summary,
                contact_label,
            ),
        )


def get_message_samples(contact_id: int) -> dict | None:
    with _conn() as conn:
        row = conn.execute(
            "SELECT * FROM message_samples WHERE contact_id = ?", (contact_id,)
        ).fetchone()
    if not row:
        return None
    return {
        "my_sample":        json.loads(row["my_sample"]),
        "contact_sample":   json.loads(row["contact_sample"]),
        "features_summary": row["features_summary"],
    }


def get_any_user_samples(user_telegram_id: str) -> dict | None:
    """Первые доступные семплы для генерации style_card пользователя."""
    with _conn() as conn:
        row = conn.execute(
            """
            SELECT ms.my_sample, ms.features_summary
            FROM message_samples ms
            JOIN contacts c ON ms.contact_id = c.id
            WHERE c.user_telegram_id = ?
            LIMIT 1
            """,
            (user_telegram_id,),
        ).fetchone()
    if not row:
        return None
    return {
        "my_sample":        json.loads(row["my_sample"]),
        "features_summary": row["features_summary"],
    }


# ── imported messages (полный архив из JSON-экспорта) ─────────────────────────

def save_imported_messages(contact_id: int, messages: list[dict]) -> None:
    """messages: [{"direction": "in"/"out", "text": str, "date": str}]"""
    with _conn() as conn:
        conn.execute(
            "DELETE FROM imported_messages WHERE contact_id = ?", (contact_id,)
        )
        conn.executemany(
            "INSERT INTO imported_messages (contact_id, direction, text, date) VALUES (?, ?, ?, ?)",
            [(contact_id, m["direction"], m["text"], m["date"]) for m in messages],
        )


def get_imported_messages(contact_id: int, direction: str, limit: int = 0) -> list[str]:
    """limit=0 → все сообщения."""
    with _conn() as conn:
        if limit:
            rows = conn.execute(
                "SELECT text FROM imported_messages WHERE contact_id = ? AND direction = ? ORDER BY date DESC LIMIT ?",
                (contact_id, direction, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT text FROM imported_messages WHERE contact_id = ? AND direction = ? ORDER BY date DESC",
                (contact_id, direction),
            ).fetchall()
    return [row["text"] for row in rows]


def count_imported_messages(contact_id: int) -> int:
    with _conn() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM imported_messages WHERE contact_id = ?",
            (contact_id,),
        ).fetchone()
    return row["cnt"] if row else 0


# ── contacts (extra lookup) ───────────────────────────────────────────────────

def find_contact_by_original_id(
    user_telegram_id: str, original_from_id: str
) -> sqlite3.Row | None:
    with _conn() as conn:
        return conn.execute(
            "SELECT * FROM contacts WHERE user_telegram_id = ? AND original_from_id = ?",
            (user_telegram_id, original_from_id),
        ).fetchone()


# ── business chat ref mapping ─────────────────────────────────────────────────

def upsert_chat_ref_mapping(owner_user_id: str, chat_ref: str, contact_id: int) -> None:
    with _conn() as conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO business_chat_refs (owner_user_id, chat_ref, contact_id)
            VALUES (?, ?, ?)
            """,
            (owner_user_id, chat_ref, contact_id),
        )


def get_contact_id_for_chat_ref(owner_user_id: str, chat_ref: str) -> int | None:
    with _conn() as conn:
        row = conn.execute(
            "SELECT contact_id FROM business_chat_refs WHERE owner_user_id = ? AND chat_ref = ?",
            (owner_user_id, chat_ref),
        ).fetchone()
    return row["contact_id"] if row else None


# ── my style per contact ──────────────────────────────────────────────────────

def save_my_style_per_contact(
    contact_id: int, card_text: str, rebuild_count: int
) -> None:
    with _conn() as conn:
        conn.execute(
            """
            INSERT INTO my_style_per_contact
                (contact_id, card_text, updated_at, last_rebuild_count)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(contact_id) DO UPDATE SET
                card_text          = excluded.card_text,
                updated_at         = excluded.updated_at,
                last_rebuild_count = excluded.last_rebuild_count
            """,
            (contact_id, card_text, _now(), rebuild_count),
        )


def get_my_style_per_contact(contact_id: int) -> str | None:
    with _conn() as conn:
        row = conn.execute(
            "SELECT card_text FROM my_style_per_contact WHERE contact_id = ?",
            (contact_id,),
        ).fetchone()
    return row["card_text"] if row else None


def get_my_style_last_rebuild_count(contact_id: int) -> int:
    with _conn() as conn:
        row = conn.execute(
            "SELECT last_rebuild_count FROM my_style_per_contact WHERE contact_id = ?",
            (contact_id,),
        ).fetchone()
    return row["last_rebuild_count"] if row else 0


def get_all_per_contact_style_cards(owner_user_id: str) -> list[dict]:
    """Все per-contact карточки пользователя — для сборки агрегата."""
    with _conn() as conn:
        rows = conn.execute(
            """
            SELECT ms.card_text, c.display_name, c.contact_alias, c.original_from_id
            FROM my_style_per_contact ms
            JOIN contacts c ON ms.contact_id = c.id
            WHERE c.user_telegram_id = ?
            """,
            (owner_user_id,),
        ).fetchall()
    return [
        {
            "card_text":       row["card_text"],
            "display_name":    row["display_name"] or row["contact_alias"],
            "original_from_id": row["original_from_id"],
        }
        for row in rows
    ]


# ── deep analysis (кэш анализа собеседника, пара) ─────────────────────────────

# v1 (совместимость/история по периодам/swot-или-флаги/подарки) — оставлено для
# отката. Заменено 4-блочной структурой (совместимость/как писать/длина-ритм-
# регистр/флаги) — см. миграцию в init_db, дропающую history_text/swot_text/
# gifts_text.
# def save_deep_analysis(
#     contact_id: int,
#     compatibility_text: str,
#     history_text: str,
#     swot_text: str,
#     gifts_text: str,
# ) -> None:
#     with _conn() as conn:
#         conn.execute(
#             """
#             INSERT INTO deep_analysis
#                 (contact_id, compatibility_text, history_text, swot_text, gifts_text, updated_at)
#             VALUES (?, ?, ?, ?, ?, ?)
#             ON CONFLICT(contact_id) DO UPDATE SET
#                 compatibility_text = excluded.compatibility_text,
#                 history_text       = excluded.history_text,
#                 swot_text          = excluded.swot_text,
#                 gifts_text         = excluded.gifts_text,
#                 updated_at         = excluded.updated_at
#             """,
#             (contact_id, compatibility_text, history_text, swot_text, gifts_text, _now()),
#         )
#
#
# def get_deep_analysis(contact_id: int) -> dict | None:
#     with _conn() as conn:
#         row = conn.execute(
#             "SELECT * FROM deep_analysis WHERE contact_id = ?", (contact_id,)
#         ).fetchone()
#     if not row:
#         return None
#     return {
#         "compatibility_text": row["compatibility_text"],
#         "history_text":       row["history_text"],
#         "swot_text":          row["swot_text"],
#         "gifts_text":         row["gifts_text"],
#     }


# v-5axis (единый текст «Название: N/5» под старую систему медалей) —
# оставлено для отката. Заменено метриками (metrics_json/advice_text), см.
# новые версии ниже.
# def save_deep_analysis(contact_id: int, compatibility_text: str) -> None:
#     with _conn() as conn:
#         conn.execute(
#             """
#             INSERT INTO deep_analysis (contact_id, compatibility_text, updated_at)
#             VALUES (?, ?, ?)
#             ON CONFLICT(contact_id) DO UPDATE SET
#                 compatibility_text = excluded.compatibility_text,
#                 updated_at         = excluded.updated_at
#             """,
#             (contact_id, compatibility_text, _now()),
#         )
#
#
# def get_deep_analysis(contact_id: int) -> dict | None:
#     with _conn() as conn:
#         row = conn.execute(
#             "SELECT * FROM deep_analysis WHERE contact_id = ?", (contact_id,)
#         ).fetchone()
#     if not row:
#         return None
#     return {"compatibility_text": row["compatibility_text"]}


# v2-без-динамики (только metrics_json/advice_text) — оставлено для отката.
# Заменено на версию с dynamics_text (динамика переписки, адаптивная
# группировка) и synthesis_text (ВЫВОД-синтез) — см. новую версию ниже.
# def save_deep_analysis(
#     contact_id: int, metrics_json: str, advice_text: str, rebuild_count: int,
# ) -> None:
#     with _conn() as conn:
#         conn.execute(
#             """
#             INSERT INTO deep_analysis
#                 (contact_id, compatibility_text, metrics_json, advice_text, last_rebuild_count, updated_at)
#             VALUES (?, '', ?, ?, ?, ?)
#             ON CONFLICT(contact_id) DO UPDATE SET
#                 metrics_json       = excluded.metrics_json,
#                 advice_text        = excluded.advice_text,
#                 last_rebuild_count = excluded.last_rebuild_count,
#                 updated_at         = excluded.updated_at
#             """,
#             (contact_id, metrics_json, advice_text, rebuild_count, _now()),
#         )
#
#
# def get_deep_analysis(contact_id: int) -> dict | None:
#     with _conn() as conn:
#         row = conn.execute(
#             "SELECT * FROM deep_analysis WHERE contact_id = ?", (contact_id,)
#         ).fetchone()
#     if not row or not row["metrics_json"]:
#         return None
#     return {
#         "metrics_json":       row["metrics_json"],
#         "advice_text":        row["advice_text"],
#         "last_rebuild_count": row["last_rebuild_count"],
#     }


def save_deep_analysis(
    contact_id: int, metrics_json: str, dynamics_text: str, synthesis_text: str,
    advice_text: str, message_text: str, rebuild_count: int,
) -> None:
    """metrics_json — сериализованный dict {key: {"label","short","fact","interpretation"}}
    (см. compatibility_metrics.py + build_compatibility_interpretation в llm.py).
    dynamics_text — интерпретация динамики переписки (адаптивная группировка
    день/неделя/месяц), synthesis_text — ВЫВОД (синтез всех метрик разом),
    message_text — готовое сообщение (моноширинный блок внизу карточки).
    rebuild_count — общее число сообщений контакта на момент сохранения, для
    авто-инвалидации по REBUILD_THRESHOLD (тот же паттерн, что my_style_per_contact)."""
    with _conn() as conn:
        conn.execute(
            """
            INSERT INTO deep_analysis
                (contact_id, compatibility_text, metrics_json, dynamics_text,
                 synthesis_text, advice_text, message_text, last_rebuild_count, updated_at)
            VALUES (?, '', ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(contact_id) DO UPDATE SET
                metrics_json       = excluded.metrics_json,
                dynamics_text      = excluded.dynamics_text,
                synthesis_text     = excluded.synthesis_text,
                advice_text        = excluded.advice_text,
                message_text       = excluded.message_text,
                last_rebuild_count = excluded.last_rebuild_count,
                updated_at         = excluded.updated_at
            """,
            (contact_id, metrics_json, dynamics_text, synthesis_text, advice_text, message_text, rebuild_count, _now()),
        )


def get_deep_analysis(contact_id: int) -> dict | None:
    with _conn() as conn:
        row = conn.execute(
            "SELECT * FROM deep_analysis WHERE contact_id = ?", (contact_id,)
        ).fetchone()
    if not row or not row["metrics_json"]:
        return None
    return {
        "metrics_json":       row["metrics_json"],
        "dynamics_text":      row["dynamics_text"],
        "synthesis_text":     row["synthesis_text"],
        "advice_text":        row["advice_text"],
        "message_text":       row["message_text"],
        "last_rebuild_count": row["last_rebuild_count"],
    }


def delete_deep_analysis(contact_id: int) -> None:
    with _conn() as conn:
        conn.execute("DELETE FROM deep_analysis WHERE contact_id = ?", (contact_id,))


# ── ideal date (кэш «Идеальное свидание», пара) ──────────────────────────────

def save_ideal_date(contact_id: int, date_idea: str, gift_ideas: str) -> None:
    with _conn() as conn:
        conn.execute(
            """
            INSERT INTO ideal_date (contact_id, date_idea, gift_ideas, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(contact_id) DO UPDATE SET
                date_idea  = excluded.date_idea,
                gift_ideas = excluded.gift_ideas,
                updated_at = excluded.updated_at
            """,
            (contact_id, date_idea, gift_ideas, _now()),
        )


def get_ideal_date(contact_id: int) -> dict | None:
    with _conn() as conn:
        row = conn.execute(
            "SELECT * FROM ideal_date WHERE contact_id = ?", (contact_id,)
        ).fetchone()
    if not row:
        return None
    return {"date_idea": row["date_idea"], "gift_ideas": row["gift_ideas"]}


def delete_ideal_date(contact_id: int) -> None:
    with _conn() as conn:
        conn.execute("DELETE FROM ideal_date WHERE contact_id = ?", (contact_id,))


# ── рефералы (пригласи друга → 3 дня безлимитного «Анализ собеседника») ───────

_REFERRAL_CODE_ALPHABET = string.ascii_uppercase + string.digits
_REFERRAL_CODE_LEN = 8


def get_or_create_referral_code(telegram_id: str) -> str:
    """Личный код для /redeem — генерируется один раз и закрепляется навсегда.
    Ретраит при коллизии (уникальный индекс на users.referral_code)."""
    with _conn() as conn:
        row = conn.execute(
            "SELECT referral_code FROM users WHERE telegram_id = ?", (telegram_id,)
        ).fetchone()
        if row and row["referral_code"]:
            return row["referral_code"]

        for _ in range(10):
            code = "".join(secrets.choice(_REFERRAL_CODE_ALPHABET) for _ in range(_REFERRAL_CODE_LEN))
            try:
                conn.execute(
                    """
                    INSERT INTO users (telegram_id, my_id, created_at, referral_code)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(telegram_id) DO UPDATE SET referral_code = excluded.referral_code
                    """,
                    (telegram_id, f"user{telegram_id}", _now(), code),
                )
                return code
            except sqlite3.IntegrityError:
                continue  # код уже занят — пробуем другой
        raise RuntimeError("не удалось сгенерировать уникальный referral_code за 10 попыток")


def get_referrer_by_code(code: str) -> str | None:
    """telegram_id владельца кода, или None если код не найден."""
    with _conn() as conn:
        row = conn.execute(
            "SELECT telegram_id FROM users WHERE referral_code = ?", (code,)
        ).fetchone()
    return row["telegram_id"] if row else None


def save_referral_pending(referrer_telegram_id: str, referred_telegram_id: str) -> None:
    """Фиксирует связь «кто кого пригласил», credited=0. INSERT OR IGNORE —
    один друг = одна запись (PRIMARY KEY referred_telegram_id), повторный клик
    по ссылке ничего не перезаписывает."""
    with _conn() as conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO referrals
                (referrer_telegram_id, referred_telegram_id, created_at, credited)
            VALUES (?, ?, ?, 0)
            """,
            (referrer_telegram_id, referred_telegram_id, _now()),
        )


def get_pending_referral(referred_telegram_id: str) -> str | None:
    """referrer_id, если по этому другу есть НЕзачтённая (credited=0) запись."""
    with _conn() as conn:
        row = conn.execute(
            "SELECT referrer_telegram_id FROM referrals "
            "WHERE referred_telegram_id = ? AND credited = 0",
            (referred_telegram_id,),
        ).fetchone()
    return row["referrer_telegram_id"] if row else None


def mark_referral_credited(referred_telegram_id: str) -> None:
    with _conn() as conn:
        conn.execute(
            "UPDATE referrals SET credited = 1 WHERE referred_telegram_id = ?",
            (referred_telegram_id,),
        )


def set_deep_analysis_free_until(telegram_id: str, until: datetime) -> None:
    """Ставит окно реферальной Premium-награды до until (UTC datetime).
    Создаёт строку users, если её ещё нет (реферер — точно существующий юзер,
    но на всякий случай безопасно)."""
    with _conn() as conn:
        conn.execute(
            """
            INSERT INTO users (telegram_id, my_id, created_at, deep_analysis_free_until)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(telegram_id) DO UPDATE SET
                deep_analysis_free_until = excluded.deep_analysis_free_until
            """,
            (telegram_id, f"user{telegram_id}", _now(), until.isoformat()),
        )


def get_deep_analysis_free_until(telegram_id: str) -> datetime | None:
    """Момент окончания реферальной Premium-награды (tz-aware UTC) или None."""
    with _conn() as conn:
        row = conn.execute(
            "SELECT deep_analysis_free_until FROM users WHERE telegram_id = ?",
            (telegram_id,),
        ).fetchone()
    if not row or not row["deep_analysis_free_until"]:
        return None
    try:
        return datetime.fromisoformat(row["deep_analysis_free_until"])
    except ValueError:
        return None


def set_promo_channel_reward(telegram_id: str, until: datetime) -> None:
    """Начисляет награду за подписку на промо-канал: ставит окно (until) И
    НАВСЕГДА поднимает claimed-флаг — вызывать РОВНО ОДИН РАЗ, после
    реальной проверки подписки через bot.get_chat_member. Создаёт строку
    users, если её ещё нет."""
    with _conn() as conn:
        conn.execute(
            """
            INSERT INTO users
                (telegram_id, my_id, created_at, promo_channel_premium_until, promo_channel_reward_claimed)
            VALUES (?, ?, ?, ?, 1)
            ON CONFLICT(telegram_id) DO UPDATE SET
                promo_channel_premium_until = excluded.promo_channel_premium_until,
                promo_channel_reward_claimed = 1
            """,
            (telegram_id, f"user{telegram_id}", _now(), until.isoformat()),
        )


def mark_promo_reward_claimed(telegram_id: str) -> None:
    """Ставит разовый anti-abuse claimed-флаг БЕЗ окна until — промо-награда
    теперь выдаёт бонус попытками (см. main.py: add_reply_trial_bonus и
    соседние), а не временное окно полного Premium, поэтому
    promo_channel_premium_until больше не нужен при выдаче. Старая
    set_promo_channel_reward (выше) не удалена физически, просто больше не
    вызывается."""
    with _conn() as conn:
        conn.execute(
            """
            INSERT INTO users (telegram_id, my_id, created_at, promo_channel_reward_claimed)
            VALUES (?, ?, ?, 1)
            ON CONFLICT(telegram_id) DO UPDATE SET promo_channel_reward_claimed = 1
            """,
            (telegram_id, f"user{telegram_id}", _now()),
        )


def has_claimed_promo_reward(telegram_id: str) -> bool:
    """Разовый anti-abuse флаг — True навсегда после первого начисления,
    отписка-подписка заново повторную награду не даёт."""
    with _conn() as conn:
        row = conn.execute(
            "SELECT promo_channel_reward_claimed FROM users WHERE telegram_id = ?",
            (telegram_id,),
        ).fetchone()
    return bool(row and row["promo_channel_reward_claimed"])


def get_promo_channel_premium_until(telegram_id: str) -> datetime | None:
    """Момент окончания текущего окна промо-награды (tz-aware UTC) или None."""
    with _conn() as conn:
        row = conn.execute(
            "SELECT promo_channel_premium_until FROM users WHERE telegram_id = ?",
            (telegram_id,),
        ).fetchone()
    if not row or not row["promo_channel_premium_until"]:
        return None
    try:
        return datetime.fromisoformat(row["promo_channel_premium_until"])
    except ValueError:
        return None


def pause_promo_channel_premium(telegram_id: str, remaining_seconds: int) -> None:
    """Ставит промо-Premium на паузу при отписке от канала: сохраняет остаток
    времени и снимает активное окно (promo_channel_premium_until = NULL), так
    что _has_promo_channel_premium сразу перестаёт считать Premium активным.
    Остаток восстанавливается resume_promo_channel_premium при повторной
    подписке — см. main.py: on_promo_channel_membership_change /
    _reconcile_promo_channel_premium."""
    with _conn() as conn:
        conn.execute(
            """
            UPDATE users
            SET promo_channel_premium_until = NULL,
                promo_channel_remaining_seconds = ?,
                promo_channel_paused_at = ?
            WHERE telegram_id = ?
            """,
            (remaining_seconds, _now(), telegram_id),
        )


def get_promo_channel_pause(telegram_id: str) -> tuple[int | None, datetime | None]:
    """(остаток в секундах, момент постановки на паузу) или (None, None),
    если промо-Premium сейчас не на паузе."""
    with _conn() as conn:
        row = conn.execute(
            "SELECT promo_channel_remaining_seconds, promo_channel_paused_at "
            "FROM users WHERE telegram_id = ?",
            (telegram_id,),
        ).fetchone()
    if not row or row["promo_channel_remaining_seconds"] is None:
        return None, None
    paused_at = None
    if row["promo_channel_paused_at"]:
        try:
            paused_at = datetime.fromisoformat(row["promo_channel_paused_at"])
        except ValueError:
            paused_at = None
    return row["promo_channel_remaining_seconds"], paused_at


def resume_promo_channel_premium(telegram_id: str, until: datetime) -> None:
    """Возобновляет промо-Premium с сохранённого остатка (until = сейчас +
    remaining_seconds, считает вызывающий код) и чистит поля паузы."""
    with _conn() as conn:
        conn.execute(
            """
            UPDATE users
            SET promo_channel_premium_until = ?,
                promo_channel_remaining_seconds = NULL,
                promo_channel_paused_at = NULL
            WHERE telegram_id = ?
            """,
            (until.isoformat(), telegram_id),
        )


def get_users_with_active_promo_premium() -> list[str]:
    """telegram_id всех юзеров с активным (не на паузе) окном промо-Premium —
    вход для суточной сверки членства в канале
    (main._reconcile_promo_channel_premium), подстраховка на случай
    пропущенного chat_member-события."""
    with _conn() as conn:
        rows = conn.execute(
            "SELECT telegram_id FROM users WHERE promo_channel_premium_until IS NOT NULL",
        ).fetchall()
    return [row["telegram_id"] for row in rows]


def get_users_with_known_premium_expiry() -> list[str]:
    """telegram_id юзеров хотя бы с одним окном Premium, у которого известна
    дата окончания — реферал/промо-канал/Stars/Tribute-с-вебхуком. Грубый
    префильтр для суточного напоминания об истечении
    (main._check_premium_expiry_reminders), точный источник/срок по
    приоритету считает _premium_expiry_info в main.py. Tribute БЕЗ
    tribute_premium_until (оплатил до появления вебхука) сюда не попадает —
    для него дата окончания так и остаётся неизвестной (только live-факт
    членства в канале через get_chat_member)."""
    with _conn() as conn:
        rows = conn.execute(
            """
            SELECT telegram_id FROM users
            WHERE deep_analysis_free_until IS NOT NULL
               OR promo_channel_premium_until IS NOT NULL
               OR stars_premium_until IS NOT NULL
               OR tribute_premium_until IS NOT NULL
            """,
        ).fetchall()
    return [row["telegram_id"] for row in rows]


def get_premium_expiry_reminder_until(telegram_id: str) -> datetime | None:
    """Срок (until), про который юзеру уже отправили напоминание об истечении
    — сравнивается с ТЕКУЩИМ until нужного источника: если они совпадают,
    напоминание уже было именно про этот срок (не слать повторно за тот же
    период подписки); если различаются (новое продление/оплата дало новый
    until) — считается, что напоминания ещё не было, шлём заново."""
    with _conn() as conn:
        row = conn.execute(
            "SELECT premium_expiry_reminder_until FROM users WHERE telegram_id = ?",
            (telegram_id,),
        ).fetchone()
    if not row or not row["premium_expiry_reminder_until"]:
        return None
    try:
        return datetime.fromisoformat(row["premium_expiry_reminder_until"])
    except ValueError:
        return None


def set_premium_expiry_reminder_until(telegram_id: str, until: datetime) -> None:
    with _conn() as conn:
        conn.execute(
            "UPDATE users SET premium_expiry_reminder_until = ? WHERE telegram_id = ?",
            (until.isoformat(), telegram_id),
        )


# ── Stars-подписка (Telegram Stars, независимо от канала-пропуска Tribute) ────

def set_stars_premium_until(telegram_id: str, until: datetime) -> None:
    """Ставит окно Stars-Premium до until (UTC datetime). Создаёт строку users,
    если её ещё нет."""
    with _conn() as conn:
        conn.execute(
            """
            INSERT INTO users (telegram_id, my_id, created_at, stars_premium_until)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(telegram_id) DO UPDATE SET
                stars_premium_until = excluded.stars_premium_until
            """,
            (telegram_id, f"user{telegram_id}", _now(), until.isoformat()),
        )


def get_stars_premium_until(telegram_id: str) -> datetime | None:
    """Момент окончания текущего окна Stars-Premium (tz-aware UTC) или None."""
    with _conn() as conn:
        row = conn.execute(
            "SELECT stars_premium_until FROM users WHERE telegram_id = ?",
            (telegram_id,),
        ).fetchone()
    if not row or not row["stars_premium_until"]:
        return None
    try:
        return datetime.fromisoformat(row["stars_premium_until"])
    except ValueError:
        return None


def set_tribute_premium_until(telegram_id: str, until: datetime) -> None:
    """Ставит окно Tribute-Premium (подтверждено вебхуком) до until (UTC
    datetime). Создаёт строку users, если её ещё нет."""
    with _conn() as conn:
        conn.execute(
            """
            INSERT INTO users (telegram_id, my_id, created_at, tribute_premium_until)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(telegram_id) DO UPDATE SET
                tribute_premium_until = excluded.tribute_premium_until
            """,
            (telegram_id, f"user{telegram_id}", _now(), until.isoformat()),
        )


def get_tribute_premium_until(telegram_id: str) -> datetime | None:
    """Момент окончания текущего окна Tribute-Premium (tz-aware UTC) или
    None — либо юзер не платил через Tribute, либо платил ДО того, как
    появился вебхук (тогда актуальна только live-проверка членства в
    канале, см. main._is_premium)."""
    with _conn() as conn:
        row = conn.execute(
            "SELECT tribute_premium_until FROM users WHERE telegram_id = ?",
            (telegram_id,),
        ).fetchone()
    if not row or not row["tribute_premium_until"]:
        return None
    try:
        return datetime.fromisoformat(row["tribute_premium_until"])
    except ValueError:
        return None


def record_tribute_payment(
    telegram_id: str, subscription_id: int, period_id: int, event_name: str,
    amount: int, currency: str, expires_at: datetime,
) -> bool:
    """Повтор — тот же покупатель, тариф и срок, а не просто тот же тариф.
    Было UNIQUE(subscription_id, period_id), что подавляло чужие покупки и
    продления. Тот же expires_at с другим UTC offset нормализуется.
    """
    expires_at = expires_at.replace(tzinfo=timezone.utc) if expires_at.tzinfo is None else expires_at.astimezone(timezone.utc)
    with _conn() as conn:
        try:
            conn.execute(
                """
                INSERT INTO tribute_payments
                    (telegram_id, subscription_id, period_id, event_name, amount, currency, expires_at, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (telegram_id, subscription_id, period_id, event_name, amount, currency, expires_at.isoformat(), _now()),
            )
        except sqlite3.IntegrityError:
            return False
    return True


def record_star_payment(
    telegram_id: str, tier: str, stars_amount: int, charge_id: str,
    is_subscription: bool, expires_at: datetime,
) -> bool:
    """Логирует платёж Stars (нужен для будущих возвратов через
    bot.refund_star_payment по charge_id и для истории). charge_id UNIQUE —
    Telegram может задублировать доставку successful_payment, поэтому это
    ещё и идемпотентность: возвращает False (ничего не сделал), если такой
    charge_id уже записан, иначе True. Окно Premium ставится в той же
    транзакции: раньше — отдельным вызовом после, и перезапуск между ними
    оставлял оплату без Premium, а повтор доставки отбрасывался как дубль."""
    with _conn() as conn:
        try:
            conn.execute(
                """
                INSERT INTO star_payments
                    (telegram_id, tier, stars_amount, charge_id, is_subscription, expires_at, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (telegram_id, tier, stars_amount, charge_id, int(is_subscription), expires_at.isoformat(), _now()),
            )
        except sqlite3.IntegrityError:
            return False
        conn.execute(
            """
            INSERT INTO users (telegram_id, my_id, created_at, stars_premium_until)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(telegram_id) DO UPDATE SET stars_premium_until = excluded.stars_premium_until
            """,
            (telegram_id, f"user{telegram_id}", _now(), expires_at.isoformat()),
        )
    return True


def record_gift_premium(telegram_id: str, expires_at: datetime) -> None:
    """Подарочный Premium (/gift_premium) — строка в star_payments с
    tier='gift', 0 звёзд, без автопродления. Нужна, чтобы по последнему
    платежу (get_latest_star_payment) было видно, что текущее окно
    stars_premium_until — подарок: напоминание об окончании и строка статуса
    для него свои (main._premium_expiry_info → источник "gift")."""
    with _conn() as conn:
        conn.execute(
            """
            INSERT INTO star_payments
                (telegram_id, tier, stars_amount, charge_id, is_subscription, expires_at, created_at)
            VALUES (?, 'gift', 0, ?, 0, ?, ?)
            """,
            (telegram_id, f"gift:{telegram_id}:{uuid.uuid4().hex[:12]}", expires_at.isoformat(), _now()),
        )


def get_latest_star_payment(telegram_id: str) -> sqlite3.Row | None:
    """Последний по времени Stars-платёж юзера (по created_at) — нужен, чтобы
    понять, откуда взялось ТЕКУЩЕЕ окно stars_premium_until: тариф 'month' —
    нативная Stars-подписка с автопродлением (is_subscription=1), 'day'/'week' —
    разовая покупка. None, если платежей не было вовсе."""
    with _conn() as conn:
        return conn.execute(
            """
            SELECT * FROM star_payments
            WHERE telegram_id = ?
            ORDER BY created_at DESC
            LIMIT 1
            """,
            (telegram_id,),
        ).fetchone()


def add_user_llm_usage(rows) -> None:
    """Прибавить расход (строки llm_usage.drain_user_usage) к user_llm_usage."""
    if not rows:
        return
    with _conn() as conn:
        conn.executemany(
            """
            INSERT INTO user_llm_usage
                (telegram_id, day, origin, api_calls, ok_calls,
                 input_tokens, output_tokens, reasoning_tokens, cost_usd)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(telegram_id, day, origin) DO UPDATE SET
                api_calls        = api_calls        + excluded.api_calls,
                ok_calls         = ok_calls         + excluded.ok_calls,
                input_tokens     = input_tokens     + excluded.input_tokens,
                output_tokens    = output_tokens    + excluded.output_tokens,
                reasoning_tokens = reasoning_tokens + excluded.reasoning_tokens,
                cost_usd         = cost_usd         + excluded.cost_usd
            """,
            rows,
        )


def get_user_llm_usage(telegram_id: str, since_day: str | None = None) -> dict:
    """Сумма расхода пользователя (с since_day включительно, иначе за всё
    время): {"api_calls", "ok_calls", "input_tokens", "output_tokens",
    "reasoning_tokens", "total_tokens", "cost_usd"}."""
    with _conn() as conn:
        row = conn.execute(
            """
            SELECT COALESCE(SUM(api_calls), 0), COALESCE(SUM(ok_calls), 0),
                   COALESCE(SUM(input_tokens), 0), COALESCE(SUM(output_tokens), 0),
                   COALESCE(SUM(reasoning_tokens), 0), COALESCE(SUM(cost_usd), 0)
            FROM user_llm_usage WHERE telegram_id = ? AND day >= ?
            """,
            (telegram_id, since_day or ""),
        ).fetchone()
    calls, ok, i, o, r, cost = row
    return dict(api_calls=calls, ok_calls=ok, input_tokens=i, output_tokens=o,
                reasoning_tokens=r, total_tokens=i + o, cost_usd=cost)


def top_llm_users(since_day: str, limit: int = 20) -> list[sqlite3.Row]:
    """Самые «прожорливые» пользователи с since_day: telegram_id, username,
    вызовы, токены (всего и фоновые — пересборка его карточек)."""
    with _conn() as conn:
        return conn.execute(
            """
            SELECT u.telegram_id, users.telegram_username AS username,
                   SUM(u.api_calls) AS api_calls, SUM(u.ok_calls) AS ok_calls,
                   SUM(u.input_tokens) AS input_tokens, SUM(u.output_tokens) AS output_tokens,
                   SUM(u.input_tokens + u.output_tokens) AS total_tokens,
                   SUM(CASE WHEN u.origin = 'background'
                            THEN u.input_tokens + u.output_tokens ELSE 0 END) AS background_tokens,
                   SUM(u.cost_usd) AS cost_usd
            FROM user_llm_usage u LEFT JOIN users ON users.telegram_id = u.telegram_id
            WHERE u.day >= ?
            GROUP BY u.telegram_id ORDER BY total_tokens DESC LIMIT ?
            """,
            (since_day, limit),
        ).fetchall()


def llm_usage_totals(since_day: str) -> dict:
    """Итог по всем пользователям с since_day: пользователей, вызовов, токенов."""
    with _conn() as conn:
        row = conn.execute(
            """
            SELECT COUNT(DISTINCT telegram_id), COALESCE(SUM(api_calls), 0),
                   COALESCE(SUM(input_tokens + output_tokens), 0)
            FROM user_llm_usage WHERE day >= ?
            """,
            (since_day,),
        ).fetchone()
    return dict(users=row[0], api_calls=row[1], total_tokens=row[2])


def claim_referral_paid_reward(referred_telegram_id: str) -> str | None:
    """Атомарно «забирает» награду за первую оплату друга: ставит
    paid_reward_at и возвращает referrer_id, если друг пришёл по ссылке/коду
    и награду за него ещё не выдавали; иначе None. Повторные оплаты и
    продления того же друга вернут None."""
    with _conn() as conn:
        cur = conn.execute(
            "UPDATE referrals SET paid_reward_at = ? "
            "WHERE referred_telegram_id = ? AND paid_reward_at IS NULL "
            "AND referrer_telegram_id != referred_telegram_id",
            (_now(), referred_telegram_id),
        )
        if cur.rowcount == 0:
            return None
        row = conn.execute(
            "SELECT referrer_telegram_id FROM referrals WHERE referred_telegram_id = ?",
            (referred_telegram_id,),
        ).fetchone()
    return row["referrer_telegram_id"] if row else None


def count_paid_referrals(telegram_id: str) -> int:
    """Сколько приглашённых друзей оформили Premium (награда выдана)."""
    with _conn() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM referrals "
            "WHERE referrer_telegram_id = ? AND paid_reward_at IS NOT NULL",
            (telegram_id,),
        ).fetchone()
    return row["cnt"] if row else 0


def join_giveaway(telegram_id: str) -> None:
    with _conn() as conn:
        conn.execute("INSERT OR IGNORE INTO giveaway_entries VALUES (?, ?)", (telegram_id, _now()))


def giveaway_friends(telegram_id: str, start: str, end: str) -> int:
    """Друзья, впервые запустившие бота по ссылке/коду за время розыгрыша."""
    with _conn() as conn:
        return conn.execute(
            "SELECT COUNT(*) FROM referrals WHERE referrer_telegram_id = ? "
            "AND created_at >= ? AND created_at < ?", (telegram_id, start, end),
        ).fetchone()[0]


def giveaway_standings(start: str, end: str) -> list[sqlite3.Row]:
    """Участники (нажали кнопку до конца розыгрыша): friends — друзья за
    период, active — сколько из них сделали в боте что-то кроме /start."""
    with _conn() as conn:
        return conn.execute(
            """
            SELECT g.telegram_id, g.joined_at, u.telegram_username AS username,
                   COUNT(r.referred_telegram_id) AS friends,
                   COALESCE(SUM(f.last_action IS NOT NULL AND f.last_action != 'cmd:/start'), 0) AS active
            FROM giveaway_entries g
            LEFT JOIN users u ON u.telegram_id = g.telegram_id
            LEFT JOIN referrals r ON r.referrer_telegram_id = g.telegram_id
                 AND r.created_at >= ? AND r.created_at < ?
            LEFT JOIN users f ON f.telegram_id = r.referred_telegram_id
            WHERE g.joined_at < ?
            GROUP BY g.telegram_id ORDER BY friends DESC, g.joined_at
            """, (start, end, end),
        ).fetchall()


def get_giveaway_draw() -> dict | None:
    with _conn() as conn:
        row = conn.execute("SELECT value FROM giveaway_meta WHERE key = 'draw'").fetchone()
    return json.loads(row[0]) if row else None


def save_giveaway_draw(draw: dict) -> None:
    with _conn() as conn:
        conn.execute("INSERT OR REPLACE INTO giveaway_meta VALUES ('draw', ?)", (json.dumps(draw),))


def count_successful_referrals(telegram_id: str) -> int:
    """Сколько друзей реально начали пользоваться ботом (credited=1) — для /myref."""
    with _conn() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM referrals WHERE referrer_telegram_id = ? AND credited = 1",
            (telegram_id,),
        ).fetchone()
    return row["cnt"] if row else 0


# deep style analysis («Анализ своего стиля») убран совсем по запросу —
# функции save/get/delete_deep_style_analysis удалены. Таблица
# deep_style_analysis в схеме (init_db ниже) намеренно НЕ дропнута —
# разрушительная миграция не была нужна, просто больше не пишем/не читаем.

# ── LLM cache (контент-адресный кэш ответов генерации) ────────────────────────

def get_llm_cache(cache_key: str, max_age_sec: int) -> str | None:
    """Кэшированный результат по ключу или None (нет записи / протухла по TTL)."""
    with _conn() as conn:
        row = conn.execute(
            "SELECT result, created_at FROM llm_cache WHERE cache_key = ?", (cache_key,)
        ).fetchone()
    if not row:
        return None
    try:
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(row["created_at"])).total_seconds()
    except (ValueError, TypeError):
        return None
    if age > max_age_sec:
        return None
    return row["result"]


def set_llm_cache(cache_key: str, result: str) -> None:
    with _conn() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO llm_cache (cache_key, result, created_at) VALUES (?, ?, ?)",
            (cache_key, result, _now()),
        )


# ── события / метрики исходов ─────────────────────────────────────────────────
# Фундамент продуктовой аналитики: воронка триал→оплата, что генерят, доходят ли
# до встречи. Провайдер событий провязывается в main.py по мере надобности.

def record_event(user_telegram_id: str | None, event_type: str, meta: str = "") -> None:
    """Пишет одно событие. Телеметрия best-effort — вызывать из-под try, чтобы
    сбой записи не ломал пользовательский флоу."""
    with _conn() as conn:
        conn.execute(
            "INSERT INTO events (ts, user_telegram_id, event_type, meta) VALUES (?, ?, ?, ?)",
            (_now(), user_telegram_id, event_type, meta),
        )


def count_events(event_type: str, user_telegram_id: str | None = None) -> int:
    """Сколько раз произошло событие (опционально по конкретному юзеру)."""
    with _conn() as conn:
        if user_telegram_id is None:
            row = conn.execute(
                "SELECT COUNT(*) n FROM events WHERE event_type = ?", (event_type,)
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT COUNT(*) n FROM events WHERE event_type = ? AND user_telegram_id = ?",
                (event_type, user_telegram_id),
            ).fetchone()
    return row["n"]


def event_funnel() -> dict[str, int]:
    """Сводка по типам событий {event_type: count} — простой обзор воронки."""
    with _conn() as conn:
        rows = conn.execute(
            "SELECT event_type, COUNT(*) n FROM events GROUP BY event_type"
        ).fetchall()
    return {r["event_type"]: r["n"] for r in rows}


# ── пакетные метрики для отчёта /users ────────────────────────────────────────
# Одним запросом на ВСЕХ юзеров вместо запроса на каждого: отчёт и так делает
# тяжёлый проход (get_chat + подсчёт сообщений по контактам), добавлять к нему
# ещё N×5 обращений к БД незачем.

def event_counts_by_user() -> dict[str, dict[str, int]]:
    """{telegram_id: {event_type: count}} по всем юзерам разом."""
    with _conn() as conn:
        rows = conn.execute(
            "SELECT user_telegram_id, event_type, COUNT(*) n FROM events "
            "WHERE user_telegram_id IS NOT NULL "
            "GROUP BY user_telegram_id, event_type"
        ).fetchall()
    out: dict[str, dict[str, int]] = {}
    for r in rows:
        out.setdefault(r["user_telegram_id"], {})[r["event_type"]] = r["n"]
    return out


def users_with_deep_analysis() -> set[str]:
    """Кто хоть раз доходил до «Анализа собеседника» — есть кэш хотя бы по
    одному своему контакту (deep_analysis живёт по contact_id, поэтому джойн)."""
    with _conn() as conn:
        rows = conn.execute(
            "SELECT DISTINCT c.user_telegram_id AS tid "
            "FROM deep_analysis da JOIN contacts c ON c.id = da.contact_id"
        ).fetchall()
    return {r["tid"] for r in rows}


def users_with_style_card() -> set[str]:
    """У кого построена «модель себя» (style_cards). Строится ЛЕНИВО при первой
    генерации, поэтому по смыслу это «дошёл хотя бы до одной генерации», а не
    «пользовался анализом стиля»."""
    with _conn() as conn:
        rows = conn.execute(
            "SELECT user_telegram_id AS tid FROM style_cards "
            "WHERE COALESCE(card_text, '') != ''"
        ).fetchall()
    return {r["tid"] for r in rows}


def referral_counts_by_user() -> dict[str, int]:
    """{telegram_id: сколько друзей реально начали пользоваться} — то же, что
    count_successful_referrals, но на всех разом."""
    with _conn() as conn:
        rows = conn.execute(
            "SELECT referrer_telegram_id AS tid, COUNT(*) n FROM referrals "
            "WHERE credited = 1 GROUP BY referrer_telegram_id"
        ).fetchall()
    return {r["tid"]: r["n"] for r in rows}


def set_last_action(telegram_id: str, action: str, username: str | None) -> None:
    """Одна UPDATE на действие (LastActionMiddleware). Строки users может ещё
    не быть (самый первый /start до upsert_user) — тогда просто 0 строк,
    следующее действие запишется уже нормально."""
    with _conn() as conn:
        conn.execute(
            "UPDATE users SET last_action = ?, last_action_at = ?, telegram_username = ? "
            "WHERE telegram_id = ?",
            (action, _now(), username, telegram_id),
        )


def find_user_ids_by_username(username: str) -> list[str]:
    """Кандидаты по профилю юзера и существующим контактам. Ник надо сверить с Telegram."""
    with _conn() as conn:
        rows = conn.execute(
            """
            SELECT telegram_id FROM users WHERE telegram_username = ? COLLATE NOCASE
            UNION
            SELECT u.telegram_id FROM contacts c
            JOIN users u ON c.original_from_id = 'user' || u.telegram_id
            WHERE c.username = ? COLLATE NOCASE
            """,
            (username, username),
        ).fetchall()
    return [row["telegram_id"] for row in rows]


def get_last_gate_event(telegram_id: str) -> sqlite3.Row | None:
    """Последнее событие гейта юзера (gate_*) — чтобы не писать одно и то же
    событие дважды подряд при повторных нажатиях на тот же экран."""
    with _conn() as conn:
        return conn.execute(
            "SELECT event_type, meta FROM events WHERE user_telegram_id = ? "
            "AND event_type LIKE 'gate\\_%' ESCAPE '\\' ORDER BY id DESC LIMIT 1",
            (telegram_id,),
        ).fetchone()


def gate_events_by_user() -> tuple[dict[str, set[str]], str | None]:
    """({telegram_id: {gate_shown, gate_check_ok, ...}}, ts самого первого
    gate-события вообще). Второе — с какого момента события гейта вообще
    пишутся: про юзеров, неактивных с тех пор, сказать «гейт не видел»
    нельзя, история до этого момента неизвестна."""
    with _conn() as conn:
        rows = conn.execute(
            "SELECT user_telegram_id AS tid, event_type, MIN(ts) AS first_ts FROM events "
            "WHERE event_type LIKE 'gate\\_%' ESCAPE '\\' AND user_telegram_id IS NOT NULL "
            "GROUP BY user_telegram_id, event_type"
        ).fetchall()
    out: dict[str, set[str]] = {}
    first: str | None = None
    for r in rows:
        out.setdefault(r["tid"], set()).add(r["event_type"])
        if first is None or r["first_ts"] < first:
            first = r["first_ts"]
    return out, first


def gate_check_fail_without_ok() -> set[str]:
    """Кто нажимал «Я подписался» без подписки и ПОСЛЕ этого ни разу не
    получил подтверждение — порядок важен, поэтому отдельным запросом."""
    with _conn() as conn:
        rows = conn.execute(
            "SELECT f.tid FROM ("
            "  SELECT user_telegram_id AS tid, MIN(ts) AS first_fail FROM events "
            "  WHERE event_type = 'gate_check_fail' AND user_telegram_id IS NOT NULL "
            "  GROUP BY user_telegram_id"
            ") f WHERE NOT EXISTS (SELECT 1 FROM events o WHERE o.user_telegram_id = f.tid "
            "AND o.event_type = 'gate_check_ok' AND o.ts >= f.first_fail)"
        ).fetchall()
    return {r["tid"] for r in rows}


def get_last_event_time(telegram_id: str) -> str | None:
    """Когда юзер последний раз реально что-то сделал в боте (MAX(ts) из
    events — record_event пишется на /start и на успешную генерацию).
    Для отсева неактивных в /users."""
    with _conn() as conn:
        row = conn.execute(
            "SELECT MAX(ts) AS last_ts FROM events WHERE user_telegram_id = ? "
            "AND event_type NOT IN ('bot_blocked', 'business_disconnected')",
            (telegram_id,),
        ).fetchone()
    return row["last_ts"] if row else None


def get_last_incoming_message_time(telegram_id: str) -> str | None:
    """Когда юзеру последний раз ПРИХОДИЛО сообщение от собеседника
    (direction='in', любой из его контактов) — по business_messages.
    Не считает imported (JSON) — это исторический разовый снимок, а не
    признак недавней активности."""
    with _conn() as conn:
        row = conn.execute(
            "SELECT MAX(date) AS last_date FROM business_messages "
            "WHERE owner_user_id = ? AND direction = 'in'",
            (telegram_id,),
        ).fetchone()
    return row["last_date"] if row else None


def get_all_dated_my_messages(owner_user_id: str) -> list[dict]:
    """Все исходящие сообщения пользователя (business + imported) по ВСЕМ его
    контактам, с датами — для агрегатного анализа собственного стиля."""
    with _conn() as conn:
        biz_rows = conn.execute(
            """
            SELECT date, text, 'out' AS direction
            FROM business_messages
            WHERE owner_user_id = ? AND direction = 'out'
              AND text IS NOT NULL AND text != ''
            """,
            (owner_user_id,),
        ).fetchall()
        imp_rows = conn.execute(
            """
            SELECT im.date, im.text, 'out' AS direction
            FROM imported_messages im
            JOIN contacts c ON im.contact_id = c.id
            WHERE c.user_telegram_id = ? AND im.direction = 'out'
              AND im.text IS NOT NULL AND im.text != ''
            """,
            (owner_user_id,),
        ).fetchall()

    seen: set[tuple[str, str]] = set()
    out: list[dict] = []
    for row in list(biz_rows) + list(imp_rows):
        key = (row["date"], row["text"])
        if key in seen:
            continue
        seen.add(key)
        out.append({"date": row["date"], "direction": row["direction"], "text": row["text"]})
    return out


# ── business messages — аналитика ─────────────────────────────────────────────

def get_biz_messages_for_contact(
    owner_user_id: str, contact_id: int, direction: str, limit: int
) -> list[str]:
    """Тексты сообщений по контакту (date DESC), через маппинг chat_refs."""
    # Сначала chat_ref'ы контакта, потом сообщения только по ним — так SQLite
    # идёт по idx_biz_msgs_lookup (owner, chat_ref, direction). Вариант с JOIN
    # перебирал ВСЕ сообщения владельца по всем чатам и забивал диск.
    with _conn() as conn:
        rows = conn.execute(
            """
            SELECT bm.text
            FROM business_messages bm
            WHERE bm.owner_user_id = ?
              AND bm.direction = ?
              AND bm.chat_ref IN (
                  SELECT chat_ref FROM business_chat_refs
                  WHERE owner_user_id = ? AND contact_id = ?
              )
              AND bm.text IS NOT NULL
              AND bm.text != ''
            ORDER BY bm.date DESC
            LIMIT ?
            """,
            (owner_user_id, direction, owner_user_id, contact_id, limit),
        ).fetchall()
    return [row["text"] for row in rows]


def get_all_dated_messages(owner_user_id: str, contact_id: int) -> list[dict]:
    """Все сообщения контакта (business + imported) с датами — для анализа
    собеседника (совместимость, история по периодам). Без сортировки — сортировка
    и семплирование на стороне вызывающего."""
    with _conn() as conn:
        biz_rows = conn.execute(
            """
            SELECT bm.date, bm.direction, bm.text
            FROM business_messages bm
            JOIN business_chat_refs bcr
                ON bm.chat_ref = bcr.chat_ref
               AND bm.owner_user_id = bcr.owner_user_id
            WHERE bcr.contact_id = ?
              AND bm.owner_user_id = ?
              AND bm.text IS NOT NULL
              AND bm.text != ''
            """,
            (contact_id, owner_user_id),
        ).fetchall()
        imp_rows = conn.execute(
            """
            SELECT date, direction, text
            FROM imported_messages
            WHERE contact_id = ? AND text IS NOT NULL AND text != ''
            """,
            (contact_id,),
        ).fetchall()

    # Было: даты отдавались как есть — у business с поясом («…+00:00»), у
    # JSON-экспорта без пояса (Telegram Desktop пишет локальное время). Как
    # только у контакта были оба источника, метрики вычитали «с поясом» из
    # «без пояса» и падали TypeError (инцидент 2026-10-14: «Анализ
    # собеседника» ломался после загрузки JSON). А повтор одного сообщения из
    # двух источников не склеивался — даты в разном виде — и считался дважды.
    # Теперь всё приводится к UTC с поясом, текст — к строке. Пояс JSON-дат
    # угадывается по пересечению с business (_guess_import_tz).
    import_tz = _guess_import_tz(biz_rows, imp_rows)
    seen: set[tuple] = set()
    out: list[dict] = []
    for row, assume_tz in [(r, timezone.utc) for r in biz_rows] + [(r, import_tz) for r in imp_rows]:
        date = _normalize_msg_date(row["date"], assume_tz)
        text = row["text"] if isinstance(row["text"], str) else str(row["text"] or "")
        key = (date, row["direction"], text.strip())
        if key in seen:
            continue
        seen.add(key)
        out.append({"date": date, "direction": row["direction"], "text": text})
    return out


# JSON-экспорт Telegram Desktop пишет время БЕЗ пояса — локальное время
# компьютера, где делали экспорт. Если пересечься не с чем — считаем
# московскими (основная аудитория).
_IMPORT_TZ = ZoneInfo("Europe/Moscow")
_GUESS_MIN_MATCHES = 5


def _guess_import_tz(biz_rows, imp_rows):
    """Пояс компьютера, где делали JSON-экспорт: сдвиг (шаг 15 мин, от −12 до
    +14 ч), при котором больше всего сообщений из JSON совпало с business по
    тексту, направлению и времени до секунды. Было: всегда Москва — у юзера
    в UTC+2 одни и те же сообщения не склеивались (сдвиг ровно час) и
    считались в анализе дважды (2026-10-14, контакт с 194 повторами).
    Совпадений меньше _GUESS_MIN_MATCHES — Москва. Сдвиг фиксированный: если
    экспорт захватил переход на зимнее время, старая часть уедет на час — для
    метрик это терпимо, склейка повторов важнее."""
    # Один проход: для каждой пары «одинаковый текст и направление» считаем
    # разницу «время в JSON как будто UTC» − «время в business» — у настоящих
    # повторов она равна смещению пояса и повторяется много раз.
    biz: dict[tuple, list[int]] = {}
    for r in biz_rows:
        d = _normalize_msg_date(r["date"], timezone.utc)
        if d:
            biz.setdefault((r["direction"], str(r["text"] or "").strip()), []).append(
                int(datetime.fromisoformat(d).timestamp()))
    if not biz:
        return _IMPORT_TZ
    diffs: Counter = Counter()
    for r in imp_rows:
        ts_list = biz.get((r["direction"], str(r["text"] or "").strip()))
        if not ts_list or len(ts_list) > 20:  # «ок»/«да» по 100 раз — не улика
            continue
        try:
            dt = datetime.fromisoformat(str(r["date"]))
        except (TypeError, ValueError):
            continue
        if dt.tzinfo is not None:
            continue
        local_ts = int(dt.replace(tzinfo=timezone.utc).timestamp())
        for ts in ts_list:
            diff = local_ts - ts
            if diff % 900 == 0 and -12 * 3600 <= diff <= 14 * 3600:
                diffs[diff] += 1
    if not diffs:
        return _IMPORT_TZ
    best_diff, best_n = diffs.most_common(1)[0]
    moscow_diff = 3 * 3600
    if best_n < _GUESS_MIN_MATCHES or diffs.get(moscow_diff, 0) >= best_n:
        return _IMPORT_TZ  # Москва при равенстве — в приоритете
    return timezone(timedelta(seconds=best_diff))


def _normalize_msg_date(value, assume_tz) -> str | None:
    """Дата сообщения → ISO в UTC с поясом, до секунд. Без пояса — assume_tz.
    Не разобралась — None (такая строка в метриках по датам не участвует)."""
    try:
        dt = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=assume_tz)
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def get_all_dated_messages_for_export(owner_user_id: str, contact_id: int) -> list[dict]:
    """Как get_all_dated_messages, но ТАКЖЕ включает business-сообщения без
    текста, у которых есть photo_file_id (чистое фото без подписи) — иначе
    отфильтровываются наравне с пустыми. Только для /export (tools/export.py):
    анализ/карточки (get_all_dated_messages) фото не должны видеть — там
    нечего скармливать LLM без подписи. imported_messages фото не несут
    (JSON-экспорт Telegram Desktop хранит фото файлами на диске юзера, у
    бота нет к ним доступа и Telegram file_id для них)."""
    with _conn() as conn:
        biz_rows = conn.execute(
            """
            SELECT bm.date, bm.direction, bm.text, bm.photo_file_id
            FROM business_messages bm
            JOIN business_chat_refs bcr
                ON bm.chat_ref = bcr.chat_ref
               AND bm.owner_user_id = bcr.owner_user_id
            WHERE bcr.contact_id = ?
              AND bm.owner_user_id = ?
              AND ((bm.text IS NOT NULL AND bm.text != '') OR bm.photo_file_id IS NOT NULL)
            """,
            (contact_id, owner_user_id),
        ).fetchall()
        imp_rows = conn.execute(
            """
            SELECT date, direction, text
            FROM imported_messages
            WHERE contact_id = ? AND text IS NOT NULL AND text != ''
            """,
            (contact_id,),
        ).fetchall()

    seen: set[tuple[str, str, str | None]] = set()
    out: list[dict] = []
    for row in list(biz_rows) + list(imp_rows):
        photo_file_id = row["photo_file_id"] if "photo_file_id" in row.keys() else None
        key = (row["date"], row["direction"], row["text"] or photo_file_id)
        if key in seen:
            continue
        seen.add(key)
        out.append({
            "date": row["date"], "direction": row["direction"],
            "text": row["text"], "photo_file_id": photo_file_id,
        })
    return out


def count_biz_messages_for_contact(owner_user_id: str, contact_id: int) -> int:
    """Всего сообщений (в обе стороны) для контакта через маппинг."""
    with _conn() as conn:
        row = conn.execute(
            """
            SELECT COUNT(*) AS cnt
            FROM business_messages bm
            JOIN business_chat_refs bcr
                ON bm.chat_ref = bcr.chat_ref
               AND bm.owner_user_id = bcr.owner_user_id
            WHERE bcr.contact_id = ?
              AND bm.owner_user_id = ?
            """,
            (contact_id, owner_user_id),
        ).fetchone()
    return row["cnt"] if row else 0


# ── business connections ──────────────────────────────────────────────────────

def upsert_business_connection(
    connection_id: str,
    owner_user_id: str,
    can_reply: bool,
    is_enabled: bool,
) -> None:
    with _conn() as conn:
        conn.execute(
            """
            INSERT INTO business_connections
                (connection_id, owner_user_id, can_reply, is_enabled, created_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(connection_id) DO UPDATE SET
                can_reply  = excluded.can_reply,
                is_enabled = excluded.is_enabled
            """,
            (
                connection_id,
                owner_user_id,
                1 if can_reply else 0,
                1 if is_enabled else 0,
                _now(),
            ),
        )


def get_business_connection(connection_id: str) -> sqlite3.Row | None:
    with _conn() as conn:
        return conn.execute(
            "SELECT * FROM business_connections WHERE connection_id = ?",
            (connection_id,),
        ).fetchone()


def get_business_message_by_tg_id(
    connection_id: str, chat_ref: str, tg_message_id: int,
) -> sqlite3.Row | None:
    """Достаёт уже сохранённое business-сообщение по тому же ключу, что и
    idx_biz_msg_unique (connection_id, chat_ref, tg_message_id) — используется
    для показа текста удалённого собеседником сообщения (main.py:
    handle_deleted_business_messages). Отдельного кэша под это не заводим:
    business_messages УЖЕ хранит текст каждого сообщения с этим самым
    уникальным ключом, дублировать хранилище незачем. None — сообщения нет
    в базе (например, пришло до того, как бот его сохранил, или это не
    текстовое сообщение без caption)."""
    with _conn() as conn:
        return conn.execute(
            """
            SELECT * FROM business_messages
            WHERE connection_id = ? AND chat_ref = ? AND tg_message_id = ?
            """,
            (connection_id, chat_ref, tg_message_id),
        ).fetchone()


def get_business_message_by_row_id(row_id: int) -> sqlite3.Row | None:
    with _conn() as conn:
        return conn.execute("SELECT * FROM business_messages WHERE id = ?", (row_id,)).fetchone()


WATCH_SETTINGS = ("watch_deleted", "watch_edited", "watch_ephemeral")


def get_watch_setting(telegram_id: str, key: str) -> bool:
    """Включена ли настройка раздела «Удалённые сообщения». Нет строки
    users — считаем включённой (тот же дефолт, что у колонки)."""
    assert key in WATCH_SETTINGS
    with _conn() as conn:
        row = conn.execute(f"SELECT {key} FROM users WHERE telegram_id = ?", (telegram_id,)).fetchone()
    return bool(row[key]) if row else True


def toggle_watch_setting(telegram_id: str, key: str) -> bool:
    """Переключает настройку, возвращает новое значение."""
    assert key in WATCH_SETTINGS
    with _conn() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO users (telegram_id, my_id, created_at) VALUES (?, ?, ?)",
            (telegram_id, f"user{telegram_id}", _now()),
        )
        conn.execute(f"UPDATE users SET {key} = 1 - {key} WHERE telegram_id = ?", (telegram_id,))
        row = conn.execute(f"SELECT {key} FROM users WHERE telegram_id = ?", (telegram_id,)).fetchone()
    return bool(row[key])


def update_business_message_text(row_id: int, text: str) -> None:
    """Новый текст после правки сообщения (main.py:
    handle_edited_business_message) — следующая правка сравнивается уже с
    ним, и карточки стиля берут актуальную версию."""
    with _conn() as conn:
        conn.execute("UPDATE business_messages SET text = ? WHERE id = ?", (text, row_id))


def save_pending_unlock(telegram_id: str, payload: dict) -> None:
    with _conn() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO pending_unlock (user_telegram_id, payload, created_at) VALUES (?, ?, ?)",
            (telegram_id, json.dumps(payload, ensure_ascii=False, default=str), _now()),
        )


def get_pending_unlock(telegram_id: str, max_age_hours: int = 24) -> dict | None:
    """Сохранённый контекст гейта или None (нет / старше max_age_hours)."""
    with _conn() as conn:
        row = conn.execute(
            "SELECT payload, created_at FROM pending_unlock WHERE user_telegram_id = ?", (telegram_id,)
        ).fetchone()
    if not row:
        return None
    try:
        created = datetime.fromisoformat(row["created_at"])
        if datetime.now(timezone.utc) - created > timedelta(hours=max_age_hours):
            return None
        return json.loads(row["payload"])
    except (ValueError, TypeError):
        return None


def delete_pending_unlock(telegram_id: str) -> None:
    with _conn() as conn:
        conn.execute("DELETE FROM pending_unlock WHERE user_telegram_id = ?", (telegram_id,))


def claim_saved_ephemeral(connection_id: str, chat_ref: str, tg_message_id: int) -> bool:
    """Помечает исчезающее медиа как сохранённое. True — первый раз (надо
    отправить копию), False — уже сохраняли раньше. Атомарно, через PRIMARY
    KEY: два почти одновременных ответа на одно сообщение не пришлют две копии."""
    with _conn() as conn:
        cur = conn.execute(
            "INSERT OR IGNORE INTO saved_ephemeral (connection_id, chat_ref, tg_message_id, saved_at) "
            "VALUES (?, ?, ?, ?)",
            (connection_id, chat_ref, tg_message_id, _now()),
        )
        return cur.rowcount == 1


def create_deleted_reveal(owner_user_id: str, contact_label: str, message_row_ids: list[int]) -> int:
    with _conn() as conn:
        cur = conn.execute(
            "INSERT INTO deleted_reveals (owner_user_id, contact_label, message_row_ids, created_at) "
            "VALUES (?, ?, ?, ?)",
            (owner_user_id, contact_label, json.dumps(message_row_ids), _now()),
        )
        return cur.lastrowid


def get_deleted_reveal(reveal_id: int) -> sqlite3.Row | None:
    with _conn() as conn:
        return conn.execute("SELECT * FROM deleted_reveals WHERE id = ?", (reveal_id,)).fetchone()


def get_unrevealed_deleted_reveals(owner_user_id: str) -> list[sqlite3.Row]:
    """Ещё не показанные скрытые удаления юзера — для подстраховки на случай,
    если сам тизер с кнопкой «👀 Показать» потерялся (main.py:
    _offer_pending_reveals)."""
    with _conn() as conn:
        return conn.execute(
            "SELECT * FROM deleted_reveals WHERE owner_user_id = ? AND revealed_at IS NULL ORDER BY id",
            (owner_user_id,),
        ).fetchall()


def mark_deleted_reveal_revealed(reveal_id: int) -> None:
    with _conn() as conn:
        conn.execute("UPDATE deleted_reveals SET revealed_at = ? WHERE id = ?", (_now(), reveal_id))


def get_latest_business_connection(owner_user_id: str) -> sqlite3.Row | None:
    """Самое свежее подключение Business API у юзера (может переподключаться
    несколько раз — connection_id новый каждый раз). is_enabled=0 значит
    юзер отключил Автоматизацию чатов в настройках Telegram. Для /users —
    отдельный от blocked_bot сигнал отвала (можно отключить автоматизацию,
    не блокируя самого бота)."""
    with _conn() as conn:
        return conn.execute(
            "SELECT * FROM business_connections WHERE owner_user_id = ? "
            "ORDER BY created_at DESC LIMIT 1",
            (owner_user_id,),
        ).fetchone()


def get_business_connections_history(owner_user_id: str) -> list[sqlite3.Row]:
    """Все подключения юзера (может переподключаться много раз) — свежие
    первыми. Для диагностики "когда реально отвалилось"."""
    with _conn() as conn:
        return conn.execute(
            "SELECT connection_id, can_reply, is_enabled, created_at "
            "FROM business_connections WHERE owner_user_id = ? ORDER BY created_at DESC",
            (owner_user_id,),
        ).fetchall()


def get_contact_last_messages(owner_user_id: str, contact_id: int) -> dict:
    """Последняя входящая/исходящая дата business-сообщения для контакта —
    отличить "этот собеседник замолчал" от "исходящие тоже не идут"."""
    with _conn() as conn:
        row = conn.execute(
            """
            SELECT
                MAX(CASE WHEN bm.direction = 'in'  THEN bm.date END) AS last_in,
                MAX(CASE WHEN bm.direction = 'out' THEN bm.date END) AS last_out
            FROM business_messages bm
            JOIN business_chat_refs bcr
                ON bm.chat_ref = bcr.chat_ref AND bm.owner_user_id = bcr.owner_user_id
            WHERE bcr.contact_id = ? AND bm.owner_user_id = ?
            """,
            (contact_id, owner_user_id),
        ).fetchone()
    return {"last_in": row["last_in"], "last_out": row["last_out"]}


# ── business messages ─────────────────────────────────────────────────────────

def save_business_message(
    connection_id: str,
    owner_user_id: str,
    chat_ref: str,
    direction: str,
    text: str | None,
    date: str,
    tg_message_id: int | None,
    raw_meta: dict,
    photo_file_id: str | None = None,
    video_file_id: str | None = None,
    video_note_file_id: str | None = None,
    voice_file_id: str | None = None,
    content_type: str | None = None,
    media: dict | None = None,
    entities: list | None = None,
    reply_to_tg_message_id: int | None = None,
    media_group_id: str | None = None,
    forward_info: dict | None = None,
) -> int | None:
    """Сохраняет business-сообщение. Возвращает id вставленного ряда, или None,
    если это дубль (повторная доставка того же connection_id+chat_ref+tg_message_id) —
    id нужен вызывающему коду, чтобы привязать к сообщению результат сопоставления
    с подсказкой (см. suggestion_matches/mark_suggestion_matched).
    photo_file_id/video_file_id/video_note_file_id/voice_file_id — Telegram
    file_id соответствующего медиа (если сообщение им является), для
    просмотра в /export (photo_file_id, см. tools/export.py) и для пересылки
    владельцу при удалении собеседником (main.py:
    handle_deleted_business_messages). voice_file_id — сырое аудио отдельно
    от text (там расшифровка Whisper, см. main._message_text).
    content_type/media/entities/reply_to_tg_message_id/media_group_id/
    forward_info — полное описание сообщения любого типа (см. миграцию
    business_messages.content_type и main._extract_business_content);
    media/entities/forward_info пишутся как JSON."""
    with _conn() as conn:
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO business_messages
                (connection_id, owner_user_id, chat_ref, direction,
                 text, date, tg_message_id, raw_meta, photo_file_id,
                 video_file_id, video_note_file_id, voice_file_id,
                 content_type, media_json, entities_json,
                 reply_to_tg_message_id, media_group_id, forward_info)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                connection_id,
                owner_user_id,
                chat_ref,
                direction,
                text,
                date,
                tg_message_id,
                json.dumps(raw_meta, ensure_ascii=False),
                photo_file_id,
                video_file_id,
                video_note_file_id,
                voice_file_id,
                content_type,
                _json_or_none(media),
                _json_or_none(entities),
                reply_to_tg_message_id,
                media_group_id,
                _json_or_none(forward_info),
            ),
        )
        return cur.lastrowid if cur.rowcount > 0 else None


def _json_or_none(value) -> str | None:
    return json.dumps(value, ensure_ascii=False, default=str) if value else None


_LEGACY_FILE_COLUMNS = {
    "photo": "photo_file_id", "video": "video_file_id",
    "video_note": "video_note_file_id", "voice": "voice_file_id",
}


def update_business_message_content(
    row_id: int, content_type: str, media: dict | None, entities: list | None,
) -> None:
    """Новое медиа/подпись/форматирование после правки сообщения (main.py:
    handle_edited_business_message). Старые колонки *_file_id тоже
    обновляются — /export берёт фото из photo_file_id."""
    legacy = {col: None for col in _LEGACY_FILE_COLUMNS.values()}
    col = _LEGACY_FILE_COLUMNS.get(content_type)
    if col and media and media.get("file_id"):
        legacy[col] = media["file_id"]
    with _conn() as conn:
        conn.execute(
            "UPDATE business_messages SET content_type = ?, media_json = ?, entities_json = ?, "
            "photo_file_id = ?, video_file_id = ?, video_note_file_id = ?, voice_file_id = ? "
            "WHERE id = ?",
            (
                content_type, _json_or_none(media), _json_or_none(entities),
                legacy["photo_file_id"], legacy["video_file_id"],
                legacy["video_note_file_id"], legacy["voice_file_id"], row_id,
            ),
        )


def get_business_media_group(connection_id: str, chat_ref: str, media_group_id: str) -> list[sqlite3.Row]:
    """Все сохранённые сообщения одного альбома — чтобы понять, удалён ли
    альбом целиком (тогда показываем одним альбомом, main._send_deleted_batch)."""
    with _conn() as conn:
        return conn.execute(
            "SELECT * FROM business_messages WHERE connection_id = ? AND chat_ref = ? "
            "AND media_group_id = ? ORDER BY tg_message_id",
            (connection_id, chat_ref, media_group_id),
        ).fetchall()


# ── suggestions (использование подсказок бота в реальной переписке) ───────────

def save_suggestions(
    telegram_id: str, contact_id: int | None, suggestion_type: str, texts: list[str],
) -> None:
    """Сохраняет каждый вариант, который бот показал пользователю — ДО того,
    использует он его или нет (нужно для % использования, см.
    suggestion_stats_by_user)."""
    if not texts:
        return
    now = _now()
    with _conn() as conn:
        conn.executemany(
            """
            INSERT INTO suggestions (telegram_id, contact_id, suggestion_text, suggestion_type, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            [(telegram_id, contact_id, t, suggestion_type, now) for t in texts],
        )


def get_recent_unmatched_suggestions(
    telegram_id: str, contact_id: int | None, since: str,
) -> list[sqlite3.Row]:
    """Ещё не засчитанные подсказки этого юзера (+ контакта, если задан) не
    старше `since` (UTC ISO) — кандидаты для сопоставления с новым исходящим
    business-сообщением."""
    with _conn() as conn:
        if contact_id is None:
            return conn.execute(
                """
                SELECT * FROM suggestions
                WHERE telegram_id = ? AND contact_id IS NULL AND matched = 0 AND created_at >= ?
                """,
                (telegram_id, since),
            ).fetchall()
        return conn.execute(
            """
            SELECT * FROM suggestions
            WHERE telegram_id = ? AND contact_id = ? AND matched = 0 AND created_at >= ?
            """,
            (telegram_id, contact_id, since),
        ).fetchall()


def mark_suggestion_matched(
    suggestion_id: int, business_message_id: int, ratio: float, match_kind: str,
) -> None:
    """Помечает подсказку использованной (больше не попадёт в get_recent_
    unmatched_suggestions — не даёт засчитаться дважды на разные исходящие)
    и привязывает результат сопоставления к конкретному business-сообщению."""
    with _conn() as conn:
        conn.execute("UPDATE suggestions SET matched = 1 WHERE id = ?", (suggestion_id,))
        conn.execute(
            """
            INSERT INTO suggestion_matches
                (business_message_id, suggestion_id, ratio, match_kind, created_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(business_message_id) DO UPDATE SET
                suggestion_id = excluded.suggestion_id,
                ratio = excluded.ratio,
                match_kind = excluded.match_kind,
                created_at = excluded.created_at
            """,
            (business_message_id, suggestion_id, ratio, match_kind, _now()),
        )


def get_business_message_matches_for_contact(
    owner_user_id: str, contact_id: int,
) -> dict[tuple[str, str], dict]:
    """{(date, text): {"ratio", "match_kind"}} для всех исходящих business-
    сообщений этого контакта, засчитанных как использование подсказки —
    экспорт (tools/export.py) сверяет по тому же (date, text), что уже
    отдаёт get_all_dated_messages (тот же необработанный date/text из
    business_messages, без переформатирования)."""
    with _conn() as conn:
        rows = conn.execute(
            """
            SELECT bm.date, bm.text, sm.ratio, sm.match_kind
            FROM suggestion_matches sm
            JOIN business_messages bm ON bm.id = sm.business_message_id
            JOIN business_chat_refs bcr
                ON bm.chat_ref = bcr.chat_ref AND bm.owner_user_id = bcr.owner_user_id
            WHERE bcr.contact_id = ? AND bm.owner_user_id = ?
            """,
            (contact_id, owner_user_id),
        ).fetchall()
    return {(r["date"], r["text"]): {"ratio": r["ratio"], "match_kind": r["match_kind"]} for r in rows}


def suggestion_stats_by_user() -> list[sqlite3.Row]:
    """На каждого telegram_id: всего подсказок показано, сколько использовано
    как есть (ratio>=0.85) и с правками (0.5<=ratio<0.85) — для /suggestion_stats."""
    with _conn() as conn:
        return conn.execute(
            """
            SELECT s.telegram_id AS telegram_id,
                   COUNT(*) AS total,
                   SUM(CASE WHEN sm.ratio >= 0.85 THEN 1 ELSE 0 END) AS exact_n,
                   SUM(CASE WHEN sm.ratio >= 0.5 AND sm.ratio < 0.85 THEN 1 ELSE 0 END) AS edited_n
            FROM suggestions s
            LEFT JOIN suggestion_matches sm ON sm.suggestion_id = s.id
            GROUP BY s.telegram_id
            ORDER BY total DESC
            """
        ).fetchall()


# ── auto mode ─────────────────────────────────────────────────────────────────

def get_auto_mode(telegram_id: str) -> tuple[bool, int | None]:
    with _conn() as conn:
        row = conn.execute(
            "SELECT auto_mode, auto_contact_id FROM users WHERE telegram_id = ?",
            (telegram_id,),
        ).fetchone()
    if not row:
        return False, None
    return bool(row["auto_mode"]), row["auto_contact_id"]


def set_auto_mode(telegram_id: str, enabled: bool, contact_id: int | None = None) -> None:
    with _conn() as conn:
        conn.execute(
            "UPDATE users SET auto_mode = ?, auto_contact_id = ? WHERE telegram_id = ?",
            (1 if enabled else 0, contact_id, telegram_id),
        )


# ── удаление данных (152-ФЗ: пользователь может стереть свои данные) ───────────

def delete_contact_data(telegram_id: str, contact_id: int) -> None:
    """Полностью удаляет один контакт и все производные данные."""
    with _conn() as conn:
        # business-сообщения этого контакта — через привязанные chat_ref
        refs = [
            r["chat_ref"] for r in conn.execute(
                "SELECT chat_ref FROM business_chat_refs WHERE owner_user_id = ? AND contact_id = ?",
                (telegram_id, contact_id),
            ).fetchall()
        ]
        for ref in refs:
            conn.execute(
                "DELETE FROM business_messages WHERE owner_user_id = ? AND chat_ref = ?",
                (telegram_id, ref),
            )
        conn.execute(
            "DELETE FROM business_chat_refs WHERE owner_user_id = ? AND contact_id = ?",
            (telegram_id, contact_id),
        )
        conn.execute("DELETE FROM interaction_cards    WHERE contact_id = ?", (contact_id,))
        conn.execute("DELETE FROM my_style_per_contact WHERE contact_id = ?", (contact_id,))
        conn.execute("DELETE FROM deep_analysis        WHERE contact_id = ?", (contact_id,))
        conn.execute("DELETE FROM ideal_date           WHERE contact_id = ?", (contact_id,))
        conn.execute("DELETE FROM message_samples      WHERE contact_id = ?", (contact_id,))
        conn.execute("DELETE FROM imported_messages    WHERE contact_id = ?", (contact_id,))
        conn.execute("DELETE FROM running_notes        WHERE contact_id = ?", (contact_id,))
        conn.execute("DELETE FROM contacts             WHERE id = ?",         (contact_id,))
        # сбрасываем агрегатные портреты — пересоберутся без удалённого контакта
        conn.execute("DELETE FROM style_cards         WHERE user_telegram_id = ?", (telegram_id,))
        conn.execute("DELETE FROM deep_style_analysis WHERE user_telegram_id = ?", (telegram_id,))
        # если контакт был активным для авто-режима — снимаем привязку
        conn.execute(
            "UPDATE users SET auto_contact_id = NULL WHERE telegram_id = ? AND auto_contact_id = ?",
            (telegram_id, contact_id),
        )


def delete_all_user_data(telegram_id: str) -> None:
    """Полностью стирает все данные пользователя — как будто он никогда не
    пользовался ботом (используется и в /delete для себя, и в /wipe админом
    для произвольного telegram_id)."""
    with _conn() as conn:
        cids = [
            r["id"] for r in conn.execute(
                "SELECT id FROM contacts WHERE user_telegram_id = ?", (telegram_id,)
            ).fetchall()
        ]
        if cids:
            inlist = ",".join("?" * len(cids))
            conn.execute(f"DELETE FROM interaction_cards    WHERE contact_id IN ({inlist})", cids)
            conn.execute(f"DELETE FROM my_style_per_contact WHERE contact_id IN ({inlist})", cids)
            conn.execute(f"DELETE FROM deep_analysis        WHERE contact_id IN ({inlist})", cids)
            conn.execute(f"DELETE FROM ideal_date           WHERE contact_id IN ({inlist})", cids)
            conn.execute(f"DELETE FROM message_samples      WHERE contact_id IN ({inlist})", cids)
            conn.execute(f"DELETE FROM imported_messages    WHERE contact_id IN ({inlist})", cids)
            conn.execute(f"DELETE FROM running_notes        WHERE contact_id IN ({inlist})", cids)
        conn.execute("DELETE FROM contacts             WHERE user_telegram_id = ?", (telegram_id,))
        conn.execute("DELETE FROM style_cards          WHERE user_telegram_id = ?", (telegram_id,))
        conn.execute("DELETE FROM deep_style_analysis  WHERE user_telegram_id = ?", (telegram_id,))
        conn.execute("DELETE FROM business_messages    WHERE owner_user_id = ?",    (telegram_id,))
        conn.execute("DELETE FROM business_chat_refs   WHERE owner_user_id = ?",    (telegram_id,))
        conn.execute("DELETE FROM business_connections WHERE owner_user_id = ?",    (telegram_id,))
        conn.execute("DELETE FROM events               WHERE user_telegram_id = ?", (telegram_id,))
        conn.execute(
            "DELETE FROM referrals WHERE referrer_telegram_id = ? OR referred_telegram_id = ?",
            (telegram_id, telegram_id),
        )
        conn.execute("DELETE FROM users                WHERE telegram_id = ?",      (telegram_id,))
