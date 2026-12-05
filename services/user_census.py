"""
Честный подсчёт пользователей (v109).

В таблицу users попадает любой, кто что-то сделал рядом с ботом: ответил на тест
в группе, нажал кнопку в чате, открыл мини-приложение. Поэтому «всего пользователей»
раньше было завышено: туда шли и те, кто бота ни разу не запускал, и заблокировавшие.

Состояние человека для бота — users.bot_status:
  ok           — бот может ему написать (запускал бота и не блокировал);
  blocked      — заблокировал бота;
  not_started  — ни разу не запускал бота в личке (Telegram не даёт написать первым);
  deactivated  — удалил аккаунт Telegram;
  NULL         — ещё не проверяли.
Источники: проверка «🔍 Проверить всех» (невидимое «печатает…» каждому, сообщений нет),
событие Telegram «заблокировал/разблокировал бота» (my_chat_member в личке),
любое действие человека в личке с ботом, итоги рассылок.
"""
import asyncio
import json
import logging
from datetime import datetime, timedelta
from typing import Optional

import database as db

log = logging.getLogger(__name__)

OK, BLOCKED, NOT_STARTED, DEACTIVATED = "ok", "blocked", "not_started", "deactivated"
RATE = 15                      # проверок в секунду: ниже общего лимита Telegram (~30/с на бота)
BUSY_RATE = 4                  # пока в группах идёт тест — медленнее, чтобы вопросы уходили без «ждите»
STATE_KEY = "census_state"
_task: Optional[asyncio.Task] = None


def _now() -> str:
    return datetime.utcnow().isoformat(timespec="seconds")


def set_status(tg_id: int, status: str, checked: bool = False) -> None:
    """Записать, может ли бот писать человеку. Заодно старый флаг bot_blocked (его смотрят рассылки
    и напоминания): blocked/deactivated — 1, ok — 0; «не запускал» флаг не трогает, как и рассылка."""
    if not tg_id or int(tg_id) <= 0:
        return
    sets, args = ["bot_status=?"], [status]
    if status in (BLOCKED, DEACTIVATED, OK):
        sets.append("bot_blocked=?")
        args.append(0 if status == OK else 1)
    if checked:
        sets.append("bot_checked_at=?")
        args.append(_now())
    db.execute(f"UPDATE users SET {', '.join(sets)} WHERE tg_id=?", (*args, int(tg_id)))
    if status == OK:
        db.execute("UPDATE users SET pm_started_at=COALESCE(pm_started_at, ?) WHERE tg_id=?", (_now(), int(tg_id)))


def mark_private_activity(user: dict) -> None:
    """Человек что-то сделал в личке с ботом: значит, бот запущен и не заблокирован."""
    if not user or int(user.get("tg_id") or 0) <= 0:
        return
    if user.get("bot_status") == OK and user.get("pm_started_at"):
        return                                      # уже отмечено — лишней записи в базу не делаем
    set_status(int(user["tg_id"]), OK)


def classify(err: Exception) -> Optional[str]:
    """Ответ Telegram на попытку написать → состояние. None — непонятная ошибка (не меняем)."""
    msg = str(err).lower()
    if "blocked" in msg:
        return BLOCKED
    if "deactivated" in msg:
        return DEACTIVATED
    if "initiate" in msg or "chat not found" in msg or "user not found" in msg:
        return NOT_STARTED
    return None


# ===================== цифры =====================

def _c(sql: str, args=()) -> int:
    row = db.fetchone(sql, args)
    return int((row or {}).get("c") or 0)


def _since(days: int) -> str:
    return (datetime.utcnow() - timedelta(days=days)).isoformat(timespec="seconds")


def counts() -> dict:
    tg = "tg_id > 0"
    out = {
        "people": _c(f"SELECT COUNT(*) AS c FROM users WHERE {tg}"),
        "ok": _c(f"SELECT COUNT(*) AS c FROM users WHERE {tg} AND bot_status='ok'"),
        "blocked": _c(f"SELECT COUNT(*) AS c FROM users WHERE {tg} AND bot_status='blocked'"),
        "not_started": _c(f"SELECT COUNT(*) AS c FROM users WHERE {tg} AND bot_status='not_started'"),
        "deactivated": _c(f"SELECT COUNT(*) AS c FROM users WHERE {tg} AND bot_status='deactivated'"),
        "unknown": _c(f"SELECT COUNT(*) AS c FROM users WHERE {tg} AND bot_status IS NULL"),
        "active_1": _c(f"SELECT COUNT(*) AS c FROM users WHERE {tg} AND last_activity_at >= ?", (_since(1),)),
        "active_7": _c(f"SELECT COUNT(*) AS c FROM users WHERE {tg} AND last_activity_at >= ?", (_since(7),)),
        "active_30": _c(f"SELECT COUNT(*) AS c FROM users WHERE {tg} AND last_activity_at >= ?", (_since(30),)),
        "site_only": _c("SELECT COUNT(*) AS c FROM users WHERE tg_id < 0"),
    }
    out["started"] = out["ok"] + out["blocked"] + out["deactivated"]
    # Сайт и мини-приложение — по журналу устройств (с v96: каждый вход с пометкой «сайт» или
    # «мини-приложение»). Старая запись web_login не различает сайт и мини-приложение — она идёт
    # только в общий счёт «сайт или мини-приложение за всё время».
    out["site_all"] = _c("SELECT COUNT(DISTINCT user_tg) AS c FROM user_sessions WHERE source IN ('site','owner')")
    out["web_any"] = _c("SELECT COUNT(*) AS c FROM (SELECT user_tg AS t FROM user_sessions "
                        "UNION SELECT tg_id FROM auth_events WHERE event='web_login' AND tg_id IS NOT NULL)")
    row = db.fetchone("SELECT MIN(created_at) AS m FROM user_sessions")
    out["journal_since"] = (row or {}).get("m") or ""
    out["site_30"] = _c("SELECT COUNT(DISTINCT user_tg) AS c FROM user_sessions WHERE source='site' "
                        "AND COALESCE(last_seen_at, created_at) >= ?", (_since(30),))
    out["site_7"] = _c("SELECT COUNT(DISTINCT user_tg) AS c FROM user_sessions WHERE source='site' "
                       "AND COALESCE(last_seen_at, created_at) >= ?", (_since(7),))
    out["app_all"] = _c("SELECT COUNT(DISTINCT user_tg) AS c FROM user_sessions WHERE source='miniapp'")
    out["app_30"] = _c("SELECT COUNT(DISTINCT user_tg) AS c FROM user_sessions WHERE source='miniapp' "
                       "AND COALESCE(last_seen_at, created_at) >= ?", (_since(30),))
    try:
        out["store_users"] = _c("SELECT COUNT(*) AS c FROM users WHERE store_user=1")
        out["store_buyers"] = _c("SELECT COUNT(DISTINCT user_tg_id) AS c FROM store_orders WHERE status='approved'")
    except Exception:
        out["store_users"] = out["store_buyers"] = 0
    return out


def state() -> dict:
    row = db.fetchone("SELECT value FROM settings WHERE key=?", (STATE_KEY,))
    try:
        return json.loads(row["value"]) if row and row.get("value") else {}
    except ValueError:
        return {}


def _save_state(st: dict) -> None:
    db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (STATE_KEY, json.dumps(st)))


def _quiz_busy() -> bool:
    """Идёт ли сейчас тест в каком-нибудь чате (за последние 3 часа)."""
    try:
        return bool(_c("SELECT COUNT(*) AS c FROM group_quizzes WHERE status IN ('lobby','running') "
                       "AND REPLACE(COALESCE(started_at, created_at), ' ', 'T') >= ?", (_since(0.125),)))
    except Exception:
        return False


def running() -> bool:
    return _task is not None and not _task.done()


def _local(iso: Optional[str]) -> str:
    try:
        return (datetime.fromisoformat(iso) + timedelta(hours=5)).strftime("%d.%m.%Y %H:%M")
    except (TypeError, ValueError):
        return ""


def _n(x) -> str:
    return f"{int(x):,}".replace(",", " ")


def report_text() -> str:
    c = counts()
    st = state()
    lines = ["👥 <b>Пользователи — честный подсчёт</b>\n"]
    if running():
        lines.append(f"🔍 Идёт проверка: {_n(st.get('done', 0))} из {_n(st.get('total', 0))}…\n")
    elif st.get("finished_at"):
        lines.append(f"Последняя полная проверка: {_local(st['finished_at'])}\n")
    else:
        lines.append("Полной проверки ещё не было — в боте: Админ-панель → 📊 Статистика → "
                     "«👥 Пользователи: честный подсчёт» → «🔍 Проверить всех».\n")
    lines += [
        "<b>🤖 Бот</b>",
        f"✅ Бот может написать (живые): <b>{_n(c['ok'])}</b>",
        f"🚫 Заблокировали бота: <b>{_n(c['blocked'])}</b>",
        f"🗑 Удалили аккаунт Telegram: <b>{_n(c['deactivated'])}</b>",
        f"👀 Ни разу не запускали бота в личке: <b>{_n(c['not_started'])}</b>",
        "   (отвечали на тесты в группах или открывали только мини-приложение)",
    ]
    if c["unknown"]:
        lines.append(f"❔ Ещё не проверены: <b>{_n(c['unknown'])}</b>")
    lines += [
        f"Всего людей из Telegram в базе: {_n(c['people'])}",
        f"Пользовались ботом: сегодня {_n(c['active_1'])} · 7 дней {_n(c['active_7'])} · 30 дней {_n(c['active_30'])}",
        "",
        "<b>🌐 Сайт</b>",
        f"Входили на сайт в браузере: <b>{_n(c['site_all'])}</b> (за 30 дней {_n(c['site_30'])}, за 7 дней {_n(c['site_7'])})",
        f"Открывали мини-приложение: <b>{_n(c['app_all'])}</b> (за 30 дней {_n(c['app_30'])})",
        f"Сайт или мини-приложение хоть раз, за всё время: {_n(c['web_any'])}",
        f"Аккаунты только сайта, без Telegram: {_n(c['site_only'])}",
        f"Витрина: зарегистрировались {_n(c['store_users'])}, купили {_n(c['store_buyers'])}",
        "",
        "<i>Живые, заблокировавшие и удалившие — по ответу Telegram при проверке, по событию "
        "«заблокировал/разблокировал» и по действиям в личке. Сайт и мини-приложение по отдельности — по журналу "
        "устройств" + (f" (ведётся с {_local(c['journal_since'])[:10]})" if c.get("journal_since") else "") + ".</i>",
    ]
    return "\n".join(lines)


# ===================== полная проверка =====================

async def _check_all(bot) -> None:
    from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
    st = state()
    if st.get("finished_at") or not st.get("cursor"):
        st = {"started_at": _now(), "cursor": 0, "done": 0}
    st["total"] = _c("SELECT COUNT(*) AS c FROM users WHERE tg_id > 0")
    st.pop("finished_at", None)
    st["running"] = True
    _save_state(st)
    cursor = int(st.get("cursor") or 0)
    try:
        while True:
            batch = db.fetchall("SELECT tg_id FROM users WHERE tg_id > ? ORDER BY tg_id LIMIT 200", (cursor,))
            if not batch:
                break
            pause = 1 / (BUSY_RATE if await asyncio.to_thread(_quiz_busy) else RATE)
            for r in batch:
                tg = int(r["tg_id"])
                for _attempt in range(4):
                    try:
                        await bot.send_chat_action(tg, "typing")
                        await asyncio.to_thread(set_status, tg, OK, True)
                        break
                    except TelegramRetryAfter as e:
                        await asyncio.sleep(float(e.retry_after) + 0.5)
                    except (TelegramForbiddenError, TelegramBadRequest) as e:
                        kind = classify(e)
                        if kind:
                            await asyncio.to_thread(set_status, tg, kind, True)
                        break
                    except Exception as e:
                        log.warning("проверка %s: %s", tg, e)
                        await asyncio.sleep(2)
                cursor = tg
                st["done"] = int(st.get("done") or 0) + 1
                await asyncio.sleep(pause)
            st["cursor"] = cursor
            await asyncio.to_thread(_save_state, st)
        st["finished_at"] = _now()
        st["cursor"] = 0
    finally:
        st["running"] = False
        await asyncio.to_thread(_save_state, st)


def start(bot) -> bool:
    """Запустить полную проверку в фоне. False — уже идёт."""
    global _task
    if running():
        return False
    _task = asyncio.create_task(_check_all(bot))
    return True


def stop() -> bool:
    if running():
        _task.cancel()
        return True
    return False


def eta_minutes() -> int:
    total = _c("SELECT COUNT(*) AS c FROM users WHERE tg_id > 0")
    return max(1, round(total / RATE / 60))
