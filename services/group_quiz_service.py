"""
Сервис групповых квизов (QuizBot-style).

Поток:
1. start_lobby(test, chat, admin_tg) → отправляет стартовую карточку, лобби
2. join_player(group_quiz_id, user) → +1 в Готовые. При ≥2 — countdown_and_start
3. countdown_and_start → редактируем лобби, шлём 3..2..1, удаляем, отправляем 1-й вопрос
4. send_next_question → следующий Quiz Poll с open_period
5. on_poll_answer → засчитываем ответ
6. on_question_timeout → следующий вопрос или финал
7. finalize → лидерборд + сохранение в test_statistics
"""
import asyncio
import json
import logging
import time
from datetime import datetime
from typing import Optional

from aiogram import Bot
from aiogram.exceptions import (TelegramBadRequest, TelegramForbiddenError, TelegramNetworkError,
                                TelegramRetryAfter, TelegramServerError)
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton

import config
import database as db
from utils import now_iso, escape_html

logger = logging.getLogger(__name__)

# Конфиг
MIN_PLAYERS = 2
COUNTDOWN_SECONDS = 3
LOBBY_TIMEOUT_SECONDS = 10 * 60  # 10 минут

# Активные таймеры на следующий вопрос: group_quiz_id -> Task
_question_timers: dict[int, asyncio.Task] = {}
# Активные таймеры лобби (5-мин авто-отмена): group_quiz_id -> Task
_lobby_timers: dict[int, asyncio.Task] = {}
# Активные countdown-таски
_countdown_tasks: dict[int, asyncio.Task] = {}
# Карта poll_id -> group_quiz_id (для on_poll_answer)
_poll_to_gq: dict[str, int] = {}
# v110: что за вопрос в этом опросе — {"gq", "qid", "correct", "sent_at"}. Держим ВСЕ опросы
# теста до конца (и 10 минут после), а копию — в базе (services/poll_routes). Раньше бот
# забывал опрос через секунду после его закрытия: ответ, нажатый вовремя, но доставленный
# Telegram с опозданием (при 100+ участниках это обычное дело), молча отбрасывался.
# И ответ сверялся с «текущим» вопросом теста, а не с вопросом своего опроса.
_poll_info: dict[str, dict] = {}
FINAL_GRACE_SECONDS = 3     # после закрытия последнего вопроса ждём опоздавшие ответы, потом итоги
KEEP_POLLS_AFTER_END = 600  # секунд: столько после итогов ещё принимаем опоздавшие ответы из памяти
# v109: карточку лобби правим не чаще раза в LOBBY_REFRESH_EVERY секунд. Раньше её правили
# на КАЖДОЕ нажатие «Пройти тест»: 100+ нажатий за секунды — 100 правок одного сообщения,
# Telegram отвечает «слишком часто, ждите N сек» на ВСЁ в этом чате, и отсчёт и вопросы не уходили.
LOBBY_REFRESH_EVERY = 3.0
_lobby_refresh_tasks: dict[int, asyncio.Task] = {}
_lobby_last_refresh: dict[int, float] = {}
# Сколько раз подряд не ушёл текущий вопрос (по сети / «ждите»): до SEND_RETRIES пробуем ещё
SEND_RETRIES = 6
_send_fails: dict[int, int] = {}
TG_WAIT_CAP = 120          # секунд: дольше ждать по «ждите N сек» не будем


async def _tg(fn, *args, **kwargs):
    """Вызов Telegram с ожиданием: «слишком часто, ждите N сек» (429) — ждём и повторяем,
    сбой сети или сервера Telegram — до 3 повторов. Ошибки самого запроса (400/403) — сразу наверх."""
    waited, net_fails = 0.0, 0
    while True:
        try:
            return await fn(*args, **kwargs)
        except TelegramRetryAfter as e:
            pause = float(getattr(e, "retry_after", 1) or 1) + 0.5
            if waited + pause > TG_WAIT_CAP:
                raise
            logger.warning("Telegram просит подождать %.1f с (%s)", pause, getattr(fn, "__name__", "?"))
            waited += pause
            await asyncio.sleep(pause)
        except (TelegramNetworkError, TelegramServerError, asyncio.TimeoutError) as e:
            net_fails += 1
            if net_fails > 3:
                raise
            logger.warning("Telegram: сбой связи (%s), повтор %s", e, net_fails)
            await asyncio.sleep(1.5 * net_fails)


def _mark_activity(chat_id, tg_id) -> None:
    """Участие в тесте — активность в чате для статистики автозапуска."""
    try:
        from services import auto_schedule_service as _ass
        _ass.record_chat_activity(chat_id, tg_id)
    except Exception:
        pass


# ============ ПУБЛИЧНЫЕ API ============

async def start_lobby(bot: Bot, test: dict, chat_id: int,
                      admin_tg_id: int, language: str = "ru", fmt: Optional[str] = None,
                      tpq: Optional[int] = None, mistakes: Optional[str] = None,
                      run_id: Optional[int] = None) -> tuple[bool, str, Optional[int]]:
    """
    Возвращает (ok, message_or_error, group_quiz_id).
    """
    # Защита: один активный тест на группу. Тест-«сирота» (остался от
    # процесса до перезапуска бота — таймеры потеряны, он никогда не
    # завершится) не считается: закрываем его и запускаем новый. Раньше такой
    # хвост молча блокировал чат навсегда: анонс уходил, а лобби не появлялось.
    for row in db.fetchall(
            "SELECT id FROM group_quizzes WHERE chat_id=? AND status IN ('lobby','running','paused')",
            (chat_id,)):
        if is_orphan(row["id"]):
            await cancel_orphan(bot, row["id"], "перезапуск бота")
            continue
        return False, "already_running", None

    try:
        from services import web_tests as _wt
        if _wt.requires_web(test["id"]):
            return False, "этот тест проходят только на сайте (в нём ввод ответа, сопоставление или последовательность)", None
    except Exception:
        pass

    # Создаём сессию
    # v124: в чатах тесты идут ТОЛЬКО квиз-опросами Telegram (просьба владельца). Режим «картинками с
    # кнопками А Б С Д» (v114) больше не включается: ни из мастера, ни из настройки теста, ни по расписанию.
    fmt = 'text'
    db.execute(
        """INSERT INTO group_quizzes (chat_id, test_id, started_by, status, language, fmt, tpq, mistakes, run_id)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        (chat_id, test['id'], admin_tg_id, 'lobby', language, fmt, tpq, mistakes or 'allow', run_id))
    gq_id = db.fetchone("SELECT last_insert_rowid() AS id")['id']

    # Считаем кол-во вопросов
    qcount_row = db.fetchone(
        "SELECT COUNT(*) AS c FROM questions WHERE test_id=?", (test['id'],))
    qcount = qcount_row['c'] if qcount_row else 0
    time_per_q = tpq or test.get('time_per_question') or 30

    author = config.SHARE_AUTHOR_LABEL or "—"
    title = escape_html(test.get('title') or '—')
    author_line = "" if test.get('hide_author') else f"Автор: {escape_html(author)}\n"

    text = (
        f"🎲 <b>Приготовьтесь пройти тест «{title}»</b>\n\n"
        f"{author_line}"
        f"🖊 {qcount} вопросов\n"
        f"⏱ {time_per_q} секунд на вопрос\n"
        + ("🖼 Вопросы картинками, ответ — кнопкой под картинкой (ваш выбор видите только вы)\n" if fmt == "image" else "")
        + "\n"
        f"🏁 Вопросы появятся, когда хотя бы {MIN_PLAYERS} человека нажмут «Пройти тест».\n"
        f"💡 <b>Важно:</b> отвечать может каждый! Даже если не нажал «Пройти тест» — "
        f"твои ответы засчитаются, и ты попадёшь в топ-20.\n\n"
        f"Чтобы остановить тест, отправьте /stop\n\n"
        f"👥 <b>Готовы: 0/{MIN_PLAYERS}</b>"
    )
    kb = _lobby_kb(gq_id, 0)

    try:
        msg = await bot.send_message(chat_id, text, reply_markup=kb, parse_mode="HTML")
    except (TelegramBadRequest, TelegramForbiddenError) as e:
        logger.warning("Не удалось отправить стартовую карточку в %s: %s", chat_id, e)
        db.execute("UPDATE group_quizzes SET status='cancelled' WHERE id=?", (gq_id,))
        return False, str(e), None
    except Exception:
        # Сеть/таймаут: строка не должна остаться «лобби» без карточки — она заняла бы чат
        db.execute("UPDATE group_quizzes SET status='cancelled' WHERE id=?", (gq_id,))
        raise

    db.execute("UPDATE group_quizzes SET lobby_message_id=? WHERE id=?",
                (msg.message_id, gq_id))

    # Запускаем 5-минутный таймер на авто-отмену
    _lobby_timers[gq_id] = asyncio.create_task(_lobby_timeout(bot, gq_id))

    return True, "ok", gq_id


async def join_player(bot: Bot, group_quiz_id: int, user) -> tuple[bool, str]:
    """
    Игрок нажал «Пройти тест». user — aiogram User.
    Возвращает (ok, message_key).
    """
    gq = db.fetchone("SELECT * FROM group_quizzes WHERE id=?", (group_quiz_id,))
    if not gq:
        return False, "not_found"
    if gq['status'] != 'lobby':
        if gq['status'] == 'running':
            return False, "already_running"
        return False, "finished"

    # Уже в списке?
    existing = db.fetchone(
        "SELECT id FROM group_quiz_players WHERE group_quiz_id=? AND tg_id=?",
        (group_quiz_id, user.id))
    if existing:
        return False, "already_in"

    full_name = " ".join(filter(None, [user.first_name, user.last_name])) or "Игрок"
    _mark_activity(gq['chat_id'], user.id)
    db.execute(
        """INSERT INTO group_quiz_players (group_quiz_id, tg_id, username, full_name)
           VALUES (?,?,?,?)""",
        (group_quiz_id, user.id, user.username or "", full_name))

    # Обновим карточку лобби — не чаще раза в LOBBY_REFRESH_EVERY секунд (см. выше)
    _schedule_lobby_refresh(bot, group_quiz_id)

    # Проверяем достаточно ли игроков
    cnt = _count_players(group_quiz_id)
    if cnt >= MIN_PLAYERS and gq['status'] == 'lobby':
        # Перепроверим — вдруг countdown уже запущен
        cur = db.fetchone("SELECT status FROM group_quizzes WHERE id=?", (group_quiz_id,))
        if cur and cur['status'] == 'lobby' and group_quiz_id not in _countdown_tasks:
            _countdown_tasks[group_quiz_id] = asyncio.create_task(
                _countdown_and_start(bot, group_quiz_id))

    return True, "joined"


async def stop_quiz(bot: Bot, chat_id: int, requester_tg_id: int) -> tuple[bool, str]:
    """
    /stop — остановить тест в группе.
    Возвращает (ok, key).
    """
    gq = db.fetchone(
        "SELECT * FROM group_quizzes WHERE chat_id=? AND status IN ('lobby','running','paused')",
        (chat_id,))
    if not gq:
        return False, "no_active"

    # Проверка прав: админ бота (хардкод + рантайм) или тот, кто запускал
    import utils as _utils
    is_admin_bot = _utils.is_admin(requester_tg_id)
    is_starter = gq['started_by'] == requester_tg_id

    can_stop = is_admin_bot or is_starter
    if not can_stop:
        # Запрос от имени канала/чата — requester_tg_id может быть None или ID канала.
        # Разрешаем если сообщение пришло из самого чата (sender_chat).
        # Проверим, админ ли в группе
        try:
            member = await bot.get_chat_member(chat_id, requester_tg_id)
            if member.status in ("creator", "administrator"):
                can_stop = True
        except Exception:
            pass

    if not can_stop:
        return False, "no_rights"

    await _cancel_quiz_timers(gq['id'])

    if gq['status'] == 'lobby':
        # Тест ещё не начался — просто отмена
        db.execute("UPDATE group_quizzes SET status='cancelled', finished_at=? WHERE id=?",
                    (now_iso(), gq['id']))
        try:
            await bot.send_message(chat_id, "⏹ <b>Тест отменён администратором.</b>",
                                    parse_mode="HTML")
        except Exception:
            pass
        # Расписание: запуск не состоялся — отметить и двинуть очередь слота
        try:
            from services import auto_schedule_service as _ass
            await _ass.on_quiz_done(bot, gq['id'], cancelled=True)
        except Exception as e:
            logger.warning("scheduler stop hook: %s", e)
        return True, "cancelled"

    # Идёт тест — финализируем
    await _finalize(bot, gq['id'], aborted=True)
    return True, "stopped"


# ============ ВНУТРЕННИЕ ============

def _lobby_kb(gq_id: int, ready_count: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text=f"▶️ Пройти тест ({ready_count})",
            callback_data=f"gq:join:{gq_id}",
        )
    ]])


def _schedule_lobby_refresh(bot: Bot, gq_id: int) -> None:
    """Одна отложенная правка карточки на пачку нажатий: следующее нажатие в течение 3 сек
    ничего не шлёт в Telegram, правка уже стоит в очереди и покажет всех сразу."""
    task = _lobby_refresh_tasks.get(gq_id)
    if task and not task.done():
        return
    delay = max(0.0, LOBBY_REFRESH_EVERY - (time.monotonic() - _lobby_last_refresh.get(gq_id, 0.0)))

    async def _run():
        try:
            if delay:
                await asyncio.sleep(delay)
            _lobby_last_refresh[gq_id] = time.monotonic()
            await _refresh_lobby_card(bot, gq_id)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.warning("лобби #%s: правка карточки: %s", gq_id, e)
        finally:
            if _lobby_refresh_tasks.get(gq_id) is asyncio.current_task():
                _lobby_refresh_tasks.pop(gq_id, None)

    _lobby_refresh_tasks[gq_id] = asyncio.create_task(_run())


def _stop_lobby_refresh(gq_id: int) -> None:
    task = _lobby_refresh_tasks.pop(gq_id, None)
    if task and not task.done() and task is not asyncio.current_task():
        task.cancel()
    _lobby_last_refresh.pop(gq_id, None)


def _count_players(gq_id: int) -> int:
    row = db.fetchone(
        "SELECT COUNT(*) AS c FROM group_quiz_players WHERE group_quiz_id=?", (gq_id,))
    return row['c'] if row else 0


async def _refresh_lobby_card(bot: Bot, gq_id: int) -> None:
    gq = db.fetchone("SELECT * FROM group_quizzes WHERE id=?", (gq_id,))
    if not gq or gq['status'] != 'lobby':
        return
    test = db.fetchone("SELECT * FROM tests WHERE id=?", (gq['test_id'],))
    if not test:
        return
    qcount = db.fetchone(
        "SELECT COUNT(*) AS c FROM questions WHERE test_id=?", (test['id'],))['c']
    players = db.fetchall(
        "SELECT username, full_name FROM group_quiz_players WHERE group_quiz_id=? ORDER BY id",
        (gq_id,))
    cnt = len(players)
    title = escape_html(test['title'] or '—')
    author = escape_html(config.SHARE_AUTHOR_LABEL or "—")
    author_line = "" if test.get('hide_author') else f"Автор: {author}\n"
    time_per_q = test.get('time_per_question') or 30

    players_list = ""
    if players:
        rendered = []
        for p in players[:10]:
            if p['username']:
                rendered.append(f"• @{p['username']}")
            else:
                rendered.append(f"• {escape_html(p['full_name'] or 'Игрок')}")
        players_list = "\n" + "\n".join(rendered)
        if len(players) > 10:
            players_list += f"\n• …ещё {len(players) - 10}"

    text = (
        f"🎲 <b>Приготовьтесь пройти тест «{title}»</b>\n\n"
        f"{author_line}"
        f"🖊 {qcount} вопросов\n"
        f"⏱ {time_per_q} секунд на вопрос\n"
        f"📄 Ответы видны участникам группы и автору теста\n\n"
        f"🏁 Вопросы появятся, когда хотя бы {MIN_PLAYERS} человека будут готовы. "
        f"Чтобы остановить — /stop\n\n"
        f"👥 <b>Готовы: {cnt}/{MIN_PLAYERS}</b>"
        f"{players_list}"
    )
    try:
        await bot.edit_message_text(
            text,
            chat_id=gq['chat_id'],
            message_id=gq['lobby_message_id'],
            reply_markup=_lobby_kb(gq_id, cnt),
            parse_mode="HTML",
        )
    except TelegramRetryAfter as e:
        # Чат перегружен: пропускаем эту правку, отсчёт и вопросы важнее
        logger.warning("лобби #%s: Telegram просит подождать %s с, правка пропущена", gq_id, e.retry_after)
    except Exception:
        pass


async def _lobby_timeout(bot: Bot, gq_id: int):
    """Если за 10 мин не набралось игроков — отмена + открыть чат."""
    try:
        await asyncio.sleep(LOBBY_TIMEOUT_SECONDS)
        gq = db.fetchone("SELECT * FROM group_quizzes WHERE id=?", (gq_id,))
        if not gq or gq['status'] != 'lobby':
            return
        db.execute("UPDATE group_quizzes SET status='cancelled', finished_at=? WHERE id=?",
                    (now_iso(), gq_id))
        try:
            await bot.delete_message(gq['chat_id'], gq['lobby_message_id'])
        except Exception:
            pass
        try:
            await bot.send_message(
                gq['chat_id'],
                f"😴 Тест отменён — за {LOBBY_TIMEOUT_SECONDS // 60} мин не набралось "
                f"≥{MIN_PLAYERS} игроков.")
        except Exception:
            pass
        # Открываем чат если был закрыт сериями + двигаем серию
        try:
            from services import autopub_service
            await autopub_service.on_series_test_finished(
                bot, gq['test_id'], gq['chat_id'], gq_id=gq_id, cancelled=True)
        except Exception as e:
            logger.warning("cancel open chat: %s", e)
        # Расписание: отметить запуск как несостоявшийся и двинуть очередь слота
        try:
            from services import auto_schedule_service as _ass
            await _ass.set_chat_slowmode(bot, gq['chat_id'], _ass.SLOWMODE_NORMAL)
            await _ass.on_quiz_done(bot, gq_id, cancelled=True)
        except Exception as e:
            logger.warning("scheduler cancel hook: %s", e)
    except asyncio.CancelledError:
        pass
    finally:
        _lobby_timers.pop(gq_id, None)


async def _cancel_quiz_timers(gq_id: int):
    # Свою задачу не отменяем. Тест, дошедший до конца сам, завершает таймер
    # последнего вопроса: раньше он здесь отменял сам себя, и на следующем же
    # await (отправка итогов) задача обрывалась — ТОП-20 не приходил, хотя тест
    # помечался завершённым. После /stop итоги были, потому что /stop работает
    # в другой задаче. Отсюда и «в одних тестах результаты есть, в других нет».
    me = asyncio.current_task()
    _stop_lobby_refresh(gq_id)
    _send_fails.pop(gq_id, None)
    for d in (_lobby_timers, _question_timers, _countdown_tasks):
        task = d.pop(gq_id, None)
        if task and not task.done() and task is not me:
            task.cancel()


ORPHAN_MIN_AGE = 120     # секунд: моложе — возможно, таймер ещё не успел записаться
# Сирота — только сессия, созданная ДО запуска этого процесса. Живой тест между
# вопросами на долю секунды остаётся без таймера (идёт отправка опроса) — раньше
# его принимали за сироту и закрывали посреди прохождения.
_PROCESS_STARTED_AT = datetime.utcnow()


def _created_age(gq: dict) -> float:
    """Сколько секунд назад создана сессия (created_at пишет SQLite, UTC)."""
    raw = str(gq.get("created_at") or "").replace("T", " ")[:19]
    try:
        created = datetime.strptime(raw, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return 10 ** 9
    return (datetime.utcnow() - created).total_seconds()


def is_orphan(gq_id: int) -> bool:
    """Сессия lobby/running без единого живого таймера в этом процессе —
    осталась от прошлого запуска бота и сама уже не двинется."""
    gq = db.fetchone("SELECT * FROM group_quizzes WHERE id=?", (gq_id,))
    if not gq or gq["status"] not in ("lobby", "running"):
        return False
    if gq_id in _lobby_timers or gq_id in _question_timers or gq_id in _countdown_tasks \
            or gq_id in _poll_to_gq.values():
        return False
    age = _created_age(dict(gq))
    if age >= 10 ** 9 or datetime.utcnow() - _PROCESS_STARTED_AT >= __import__("datetime").timedelta(seconds=age):
        return False          # создана этим процессом (или дата не читается) — не сирота
    return age > ORPHAN_MIN_AGE


def cancel_orphan_sync(gq_id: int, why: str = "") -> bool:
    cur = db.execute("UPDATE group_quizzes SET status='cancelled', finished_at=? WHERE id=? "
                     "AND status IN ('lobby','running')", (now_iso(), gq_id))
    if cur.rowcount:
        logger.warning("Групповой тест #%s закрыт как сирота (%s)", gq_id, why or "без причины")
    return bool(cur.rowcount)


async def cancel_orphan(bot: Bot, gq_id: int, why: str = "") -> bool:
    """Закрыть сессию-сироту и убрать её мёртвое лобби из чата."""
    gq = db.fetchone("SELECT * FROM group_quizzes WHERE id=?", (gq_id,))
    if not gq or not cancel_orphan_sync(gq_id, why):
        return False
    if gq["status"] == "lobby" and gq["lobby_message_id"]:
        try:
            await bot.delete_message(gq["chat_id"], gq["lobby_message_id"])
        except Exception:
            pass
    try:
        await bot.send_message(
            gq["chat_id"],
            "⚠️ Прошлый тест был прерван перезапуском бота и закрыт. "
            "Следующий тест придёт по расписанию.")
    except Exception:
        pass
    return True


async def cleanup_orphans(bot: Bot) -> int:
    """При старте бота: закрыть все сессии, оставшиеся от прошлого процесса."""
    n = 0
    for row in db.fetchall("SELECT id FROM group_quizzes WHERE status IN ('lobby','running')"):
        if is_orphan(row["id"]) and await cancel_orphan(bot, row["id"], "перезапуск бота"):
            n += 1
    if n:
        logger.warning("Закрыто групповых тестов-сирот после перезапуска: %d", n)
    return n


async def _countdown_and_start(bot: Bot, gq_id: int):
    """Обратный отсчёт и старт первого вопроса."""
    try:
        gq = db.fetchone("SELECT * FROM group_quizzes WHERE id=?", (gq_id,))
        if not gq or gq['status'] != 'lobby':
            return

        # Отменяем lobby timeout
        lobby_task = _lobby_timers.pop(gq_id, None)
        if lobby_task and not lobby_task.done():
            lobby_task.cancel()

        chat_id = gq['chat_id']
        _stop_lobby_refresh(gq_id)            # правки лобби больше не нужны: идёт отсчёт

        # Шлём countdown (с ожиданием, если Telegram просит подождать)
        countdown_msgs = []
        for n in range(COUNTDOWN_SECONDS, 0, -1):
            try:
                m = await _tg(bot.send_message, chat_id, f"⏳ <b>{n}...</b>", parse_mode="HTML")
                countdown_msgs.append(m.message_id)
            except Exception as e:
                logger.warning("тест #%s: отсчёт не ушёл: %s", gq_id, e)
                break
            await asyncio.sleep(1)

        # Удаляем лобби и countdown
        try:
            await bot.delete_message(chat_id, gq['lobby_message_id'])
        except Exception:
            pass
        for mid in countdown_msgs:
            try:
                await bot.delete_message(chat_id, mid)
            except Exception:
                pass

        # Сообщение о старте
        try:
            await _tg(bot.send_message,
                      chat_id,
                      f"🚀 <b>Тест начался!</b> Удачи всем участникам.",
                      parse_mode="HTML")
        except Exception as e:
            logger.warning("тест #%s: «Тест начался» не ушло: %s", gq_id, e)

        # Переводим в running, обнуляем индекс
        from datetime import timedelta as _tdl
        db.execute(
            "UPDATE group_quizzes SET status='running', started_at=?, current_question_index=0, "
            "media_delete_at=COALESCE(media_delete_at, ?) WHERE id=?",
            (now_iso(), (datetime.utcnow() + _tdl(hours=24)).isoformat(timespec="seconds"), gq_id))

        await _send_question(bot, gq_id)
    except asyncio.CancelledError:
        pass
    finally:
        _countdown_tasks.pop(gq_id, None)


def _list_question_ids(test_id: int) -> list[int]:
    rows = db.fetchall(
        "SELECT id FROM questions WHERE test_id=? ORDER BY COALESCE(order_num, id)",
        (test_id,))
    return [r['id'] for r in rows]


# ===================== v123: порядок вопросов и вариантов в чате =====================
# По настройке теста «Вопросы: вразброс / по порядку» и «Варианты ответа: вразброс / по порядку» —
# как в личке, на сайте и в приложении. В чате порядок один на всех и запоминается в group_quizzes
# (question_order, options_order): повторная отправка, перезапуск бота и разбор ошибок видят тот же
# порядок. Тест, начатый до v123 (порядок не записан, а вопросы уже шли), доигрывается по порядку.

def _json_load(raw, default):
    try:
        v = json.loads(raw) if raw else default
        return v if isinstance(v, type(default)) else default
    except (ValueError, TypeError):
        return default


def _quiz_qids(gq: dict, create: bool = True) -> list[int]:
    """Вопросы теста в чате в том порядке, в каком их показываем."""
    stored = _json_load(gq.get('question_order'), [])
    if stored:
        return [int(x) for x in stored]
    base = _list_question_ids(gq['test_id'])
    if not create:
        return base
    import random as _rnd
    fresh = int(gq.get('current_question_index') or 0) == 0 and not gq.get('current_poll_id')
    test = db.fetchone("SELECT shuffle_questions, shuffle_options FROM tests WHERE id=?", (gq['test_id'],)) or {}
    order = list(base)
    if fresh and test.get('shuffle_questions'):
        _rnd.shuffle(order)
    opts0 = "{}" if fresh else json.dumps({"_legacy": 1})   # начат до v123 — варианты тоже не трогаем
    db.execute("UPDATE group_quizzes SET question_order=COALESCE(question_order, ?), "
               "options_order=COALESCE(options_order, ?) WHERE id=?", (json.dumps(order), opts0, gq['id']))
    row = db.fetchone("SELECT question_order, options_order FROM group_quizzes WHERE id=?", (gq['id'],)) or {}
    gq['question_order'], gq['options_order'] = row.get('question_order'), row.get('options_order')
    _gq_cache.pop(gq['id'], None)
    return [int(x) for x in _json_load(row.get('question_order'), [])] or order


def _quiz_options(gq: dict, qid: int, create: bool = True) -> list[dict]:
    """Варианты вопроса в порядке показа в этом тесте (id, text, is_correct)."""
    rows = [dict(r) for r in db.fetchall(
        "SELECT id, text, is_correct FROM question_options WHERE question_id=? ORDER BY COALESCE(order_num, id)",
        (qid,))]
    orders = _json_load(gq.get('options_order'), {})
    saved = orders.get(str(qid))
    if saved:
        by_id = {r['id']: r for r in rows}
        out = [by_id.pop(int(i)) for i in saved if int(i) in by_id]
        return out + [r for r in rows if r['id'] in by_id]       # добавленные после старта — в конец
    if not create or orders.get("_legacy"):
        return rows
    test = db.fetchone("SELECT shuffle_options FROM tests WHERE id=?", (gq['test_id'],)) or {}
    if not test.get('shuffle_options') or len(rows) < 2:
        return rows
    import random as _rnd
    _rnd.shuffle(rows)
    orders[str(qid)] = [r['id'] for r in rows]
    db.execute("UPDATE group_quizzes SET options_order=? WHERE id=?", (json.dumps(orders), gq['id']))
    gq['options_order'] = json.dumps(orders)
    _gq_cache.pop(gq['id'], None)
    return rows


async def _send_question(bot: Bot, gq_id: int):
    """Отправить текущий вопрос как Quiz Poll."""
    gq = db.fetchone("SELECT * FROM group_quizzes WHERE id=?", (gq_id,))
    if not gq or gq['status'] != 'running':
        return

    test = db.fetchone("SELECT * FROM tests WHERE id=?", (gq['test_id'],))
    if not test:
        return

    gq = dict(gq)
    qids = _quiz_qids(gq)                  # v123: по настройке теста — вразброс или по порядку
    idx = gq['current_question_index']

    if idx >= len(qids):
        # Последний опрос только что закрылся: даём Telegram донести опоздавшие ответы
        await asyncio.sleep(FINAL_GRACE_SECONDS)
        await _finalize(bot, gq_id, aborted=False)
        return

    qid = qids[idx]
    question = db.fetchone("SELECT * FROM questions WHERE id=?", (qid,))
    if not question:
        # Пропуск битого вопроса
        db.execute(
            "UPDATE group_quizzes SET current_question_index=current_question_index+1 WHERE id=?",
            (gq_id,))
        await _send_question(bot, gq_id)
        return

    options_rows = _quiz_options(gq, qid)  # v123: варианты вразброс или по порядку (один порядок на весь чат)
    options = [o['text'] for o in options_rows]
    # v120: правильных может быть несколько (несколько «*» при импорте). Викторина Telegram
    # (Quiz Poll) умеет только один — такой вопрос уходит обычным опросом с выбором нескольких
    # вариантов, а проверяем сами: засчитан, только если выбраны все правильные и ни одного лишнего.
    correct_all = [i for i, o in enumerate(options_rows) if o['is_correct']]
    correct_idx = correct_all[0] if correct_all else 0
    multi = len(correct_all) > 1

    time_per_q = gq.get('tpq') or test['time_per_question'] or 30
    open_period = max(5, min(600, time_per_q))

    total = len(qids)
    if (gq.get('fmt') or 'text') == 'image':
        await _send_image_question(bot, gq, qids, idx, question, options_rows, correct_idx, open_period,
                                   correct_all=correct_all if multi else None)
        return
    qtext = (question['text'] or "")[:290]
    if len(qtext) > 290:
        qtext = qtext[:287] + "..."

    poll_question = f"[{idx + 1}/{total}] {qtext}"
    if len(poll_question) > 300:
        poll_question = poll_question[:297] + "..."

    # Telegram лимиты: вопрос ≤ 300, варианты ≤ 100
    if any(len(o) > 100 for o in options) or not (2 <= len(options) <= 10):
        # Этот вопрос нельзя отправить как Quiz Poll — пропускаем
        try:
            await bot.send_message(
                gq['chat_id'],
                f"⚠️ Вопрос {idx + 1}/{total} пропущен (не подходит под формат Quiz Poll).")
        except Exception:
            pass
        db.execute(
            "UPDATE group_quizzes SET current_question_index=current_question_index+1 WHERE id=?",
            (gq_id,))
        await _send_question(bot, gq_id)
        return

    # Фото вопроса (если есть) — перед Quiz Poll
    from services import web_photo as _wp
    _gphoto = _wp.ref(question)          # v119: и картинка с сайта
    if _gphoto:
        try:
            _pm = await _tg(bot.send_photo, chat_id=gq['chat_id'], photo=_wp.input_file(_gphoto))
            _wp.remember(_gphoto, _pm)
        except Exception:
            pass
    else:
        # Авто-рендер математики
        try:
            from services import formula_service as _fs
            qtext = question.get('text') or ''
            if _fs.has_math(qtext):
                cached = _fs.get_cached_file_id(qtext)
                if cached:
                    await bot.send_photo(chat_id=gq['chat_id'], photo=cached)
                else:
                    import time as _t
                    out = f"/tmp/gq_math_{_t.time_ns()}.png"
                    if _fs.render_question_image(qtext, out):
                        from aiogram.types import FSInputFile
                        m = await bot.send_photo(chat_id=gq['chat_id'],
                                                  photo=FSInputFile(out))
                        if m.photo:
                            _fs.set_cached_file_id(qtext, m.photo[-1].file_id)
                        import os as _os
                        try: _os.remove(out)
                        except Exception: pass
        except Exception as e:
            logger.warning("group math render: %s", e)

    if multi:
        # обычный опрос: галочки у вариантов и кнопка «Проголосовать»; пояснение и правильные
        # ответы бот пишет в чат, когда время вопроса выйдет (_reveal_multi_poll)
        poll_kw = {"type": "regular", "allows_multiple_answers": True}
    else:
        poll_kw = {"type": "quiz", "correct_option_id": correct_idx,
                   "explanation": (question.get('explanation') or "")[:200] or None}
    try:
        msg = await _tg(
            bot.send_poll,
            chat_id=gq['chat_id'],
            question=poll_question,
            options=options,
            is_anonymous=False,
            open_period=open_period,
            **poll_kw,
        )
    except TelegramBadRequest as e:
        # Telegram не принял сам вопрос (формат) — этот вопрос пропускаем
        logger.warning("Тест #%s: вопрос %s не принят Telegram: %s — пропуск", gq_id, idx + 1, e)
        _send_fails.pop(gq_id, None)
        db.execute(
            "UPDATE group_quizzes SET current_question_index=current_question_index+1 WHERE id=?",
            (gq_id,))
        await _send_question(bot, gq_id)
        return
    except Exception as e:
        # Чат перегружен или сбой связи — тот же вопрос ещё раз через несколько секунд.
        # Раньше вопрос пропускался сразу, следующий тоже не уходил — и тест «пролетал»
        # без единого вопроса в чате.
        n = _send_fails.get(gq_id, 0) + 1
        _send_fails[gq_id] = n
        if n > SEND_RETRIES:
            logger.error("Тест #%s: вопрос %s так и не ушёл (%s) — останавливаю тест", gq_id, idx + 1, e)
            _send_fails.pop(gq_id, None)
            await _finalize(bot, gq_id, aborted=True)
            return
        logger.warning("Тест #%s: вопрос %s не ушёл (%s), повтор %s через %s с", gq_id, idx + 1, e, n, 5 * n)
        _question_timers[gq_id] = asyncio.create_task(_resend_question(bot, gq_id, 5 * n))
        return
    _send_fails.pop(gq_id, None)

    poll_id = msg.poll.id
    _poll_to_gq[poll_id] = gq_id
    _poll_info[poll_id] = {"gq": gq_id, "qid": qid, "correct": correct_idx, "sent_at": now_iso()}
    if multi:
        _poll_info[poll_id].update({"correct_all": correct_all, "n": idx + 1, "total": total})
    from services import poll_routes as _pr
    _pr.save(poll_id, "group", _poll_info[poll_id])

    db.execute(
        """UPDATE group_quizzes SET
              current_poll_id=?,
              current_poll_message_id=?,
              current_poll_correct_index=?,
              current_poll_options=?,
              current_question_started_at=?,
              current_question_id=?
           WHERE id=?""",
        (poll_id, msg.message_id, correct_idx,
         json.dumps(options, ensure_ascii=False),
         now_iso(), qid, gq_id))

    # Запускаем таймер на следующий вопрос
    existing = _question_timers.pop(gq_id, None)
    if existing and not existing.done() and existing is not asyncio.current_task():
        existing.cancel()
    _question_timers[gq_id] = asyncio.create_task(
        _question_timeout(bot, gq_id, open_period + 1))


async def _resend_question(bot: Bot, gq_id: int, sleep_seconds: int):
    """Повтор текущего вопроса после сбоя отправки (номер вопроса не меняется)."""
    try:
        await asyncio.sleep(sleep_seconds)
        await _send_question(bot, gq_id)
    except asyncio.CancelledError:
        pass
    finally:
        if _question_timers.get(gq_id) is asyncio.current_task():
            _question_timers.pop(gq_id, None)


async def _question_timeout(bot: Bot, gq_id: int, sleep_seconds: int):
    """После open_period шлём следующий вопрос."""
    try:
        await asyncio.sleep(sleep_seconds)
        gq = db.fetchone("SELECT * FROM group_quizzes WHERE id=?", (gq_id,))
        if not gq or gq['status'] != 'running':
            return
        # Старый опрос НЕ забываем (v110): ответ на него мог быть нажат вовремя,
        # а дойти от Telegram позже — его тоже надо засчитать
        if (gq.get('fmt') or 'text') == 'image':
            await _close_image_question(bot, gq, gq['current_question_index'])
        else:
            await _reveal_multi_poll(bot, gq)
        # Следующий
        db.execute(
            "UPDATE group_quizzes SET current_question_index=current_question_index+1 WHERE id=?",
            (gq_id,))
        await _send_question(bot, gq_id)
    except asyncio.CancelledError:
        pass
    finally:
        # Убираем только СВОЙ таймер: _send_question уже поставил таймер следующего
        # вопроса, и раньше этот finally его стирал — тест выглядел «без таймера»
        if _question_timers.get(gq_id) is asyncio.current_task():
            _question_timers.pop(gq_id, None)


async def _reveal_multi_poll(bot: Bot, gq: dict) -> None:
    """v120: время вопроса с несколькими правильными вышло — правильные ответы, сколько ответили
    и пояснение одним сообщением (обычный опрос Telegram сам правильные не показывает)."""
    info = _poll_route(gq.get('current_poll_id') or "") if gq.get('current_poll_id') else None
    ca = (info or {}).get("correct_all") or []
    if len(ca) < 2 or info.get("revealed"):
        return
    info["revealed"] = True
    try:
        opts = json.loads(gq.get('current_poll_options') or "[]")
    except (ValueError, TypeError):
        opts = []
    q = db.fetchone("SELECT explanation FROM questions WHERE id=?", (info.get("qid"),)) or {}
    r = db.fetchone("SELECT COUNT(*) AS n, SUM(is_correct) AS ok FROM group_quiz_poll_answers "
                    "WHERE group_quiz_id=? AND question_id=?", (gq['id'], info.get("qid"))) or {}
    cnt, ok = int(r.get("n") or 0), int(r.get("ok") or 0)
    right = "\n".join(f"• {escape_html(str(opts[i]))}" for i in ca if 0 <= i < len(opts))
    text = (f"✅ <b>Вопрос {info.get('n', '')}/{info.get('total', '')}</b> — правильные ответы:\n{right}\n"
            f"👥 Ответили: {cnt}" + (f" · верно {round(100 * ok / cnt)}%" if cnt else ""))
    expl = (q.get("explanation") or "").strip()
    if expl:
        text += f"\n💡 {escape_html(expl[:600])}"
    from services import tg_flow
    try:
        with tg_flow.priority(tg_flow.HIGH):
            await _tg(bot.send_message, gq['chat_id'], text, parse_mode="HTML")
    except Exception as e:
        logger.info("тест #%s: ответы вопроса %s: %s", gq['id'], info.get('n'), e)


def _forget_polls(gq_id: int) -> None:
    for pid, g in list(_poll_to_gq.items()):
        if g == gq_id:
            _poll_to_gq.pop(pid, None)
    for pid, info in list(_poll_info.items()):
        if info.get("gq") == gq_id:
            _poll_info.pop(pid, None)


def _forget_polls_later(gq_id: int) -> None:
    try:
        asyncio.get_running_loop().call_later(KEEP_POLLS_AFTER_END, _forget_polls, gq_id)
    except RuntimeError:
        _forget_polls(gq_id)


def _poll_route(poll_id: str) -> Optional[dict]:
    """Опрос теста в чате: из памяти, а после перезапуска бота — из базы."""
    info = _poll_info.get(poll_id)
    if info is not None:
        return info
    from services import poll_routes as _pr
    info = _pr.get(poll_id, "group")
    if info:
        _poll_info[poll_id] = info
    return info


async def on_poll_answer(bot: Bot, poll_id: str, option_ids: list[int],
                          user) -> bool:
    """
    Обработка poll_answer для групповых квизов. True — это опрос теста в чате
    (дальше его искать не надо), False — не наш.
    Игрок засчитывается АВТОМАТИЧЕСКИ при первом ответе,
    даже если не нажимал «Пройти тест».
    v110: ответ сверяется с вопросом СВОЕГО опроса и принимается, даже если Telegram
    доставил его после того, как бот перешёл к следующему вопросу или подвёл итоги
    (проголосовать в закрытом опросе Telegram не даёт — значит, ответ был вовремя).
    Один человек — один ответ на вопрос.
    """
    info = _poll_route(poll_id)
    if not info:
        return False
    gq_id = int(info.get("gq") or 0)
    gq = db.fetchone("SELECT * FROM group_quizzes WHERE id=?", (gq_id,))
    if not gq or gq['status'] == 'lobby':
        return True
    if not option_ids:
        # Сняли голос — игнор
        return True
    correct_idx = info.get("correct")
    if correct_idx is None:
        correct_idx = gq['current_poll_correct_index']
    qid = info.get("qid") or gq.get('current_question_id')
    ca = info.get("correct_all")
    # v120: вопрос с несколькими правильными — берём ВСЕ отмеченные варианты
    chosen = sorted({int(x) for x in option_ids}) if ca and len(ca) > 1 else option_ids[0]
    _record_answer(gq, user, qid, chosen, correct_idx, started_raw=info.get("sent_at") or gq['current_question_started_at'],
                   correct_all=ca)
    return True


def _record_answer(gq: dict, user, qid, chosen, correct_idx, started_raw: Optional[str] = None,
                   started_ts: Optional[float] = None, correct_all=None) -> str:
    """Ответ одного участника на вопрос теста в чате (опрос или кнопка под картинкой).
    'ok' — засчитан; 'dup' — на этот вопрос уже отвечал (второй балл не даём); 'err'.
    v114: общая для опросов и кнопок — один и тот же учёт, рейтинг и Excel.
    v120: chosen — номер варианта или список номеров (вопрос с несколькими правильными,
    correct_all): верно, только если выбраны все правильные и ни одного лишнего."""
    gq_id = gq['id']
    _mark_activity(gq['chat_id'], user.id)
    # Игрок зарегистрирован? Если нет — регистрируем на лету
    player = db.fetchone(
        "SELECT * FROM group_quiz_players WHERE group_quiz_id=? AND tg_id=?",
        (gq_id, user.id))
    if not player:
        # Авто-регистрация на лету с правильными полями
        fname = getattr(user, 'first_name', None) or ''
        lname = getattr(user, 'last_name', None) or ''
        full_name = " ".join(filter(None, [fname, lname])) or "Игрок"
        uname = getattr(user, 'username', None) or ""
        try:
            db.execute(
                "INSERT OR IGNORE INTO group_quiz_players "
                "(group_quiz_id, tg_id, username, full_name) VALUES (?,?,?,?)",
                (gq_id, user.id, uname, full_name))
        except Exception as e:
            logger.warning("auto-register player: %s", e)
        player = db.fetchone(
            "SELECT * FROM group_quiz_players WHERE group_quiz_id=? AND tg_id=?",
            (gq_id, user.id))
        if not player:
            return "err"

    if isinstance(chosen, (list, tuple, set)):
        picked = sorted({int(x) for x in chosen})
    else:
        picked = [int(chosen)]
    if not picked:
        return "err"
    multi = bool(correct_all) and len(correct_all) > 1
    if multi:
        is_ok = set(picked) == {int(x) for x in correct_all}
    else:
        is_ok = len(picked) == 1 and picked[0] == correct_idx
    ids_json = json.dumps(picked) if multi or len(picked) > 1 else None

    # Время ответа — от отправки СВОЕГО вопроса
    answer_time = 0
    if started_ts:
        answer_time = max(0, int(time.time() - started_ts))
    elif started_raw:
        try:
            started = datetime.fromisoformat(started_raw)
            answer_time = max(0, int((datetime.utcnow() - started).total_seconds()))
        except Exception:
            pass

    # Ответ на этот вопрос (для экспорта по темам). Повтор того же вопроса
    # (после «пауза → продолжить» он уходит новым опросом) второй балл не даёт.
    # v114: ответ и счётчик игрока — одной транзакцией
    with db.transaction() as _c:
        if qid:
            cur = _c.execute("INSERT OR IGNORE INTO group_quiz_poll_answers (group_quiz_id, tg_id, question_id, "
                             "option_index, is_correct, option_ids) VALUES (?,?,?,?,?,?)",
                             (gq_id, user.id, int(qid), picked[0], 1 if is_ok else 0, ids_json))
            if getattr(cur, "rowcount", 1) == 0:
                return "dup"
        _c.execute(
            "UPDATE group_quiz_players SET " + ("correct_answers=correct_answers+1" if is_ok
                                                else "wrong_answers=wrong_answers+1") +
            ", total_time_seconds=total_time_seconds+? WHERE id=?",
            (answer_time, player['id']))
    if gq['status'] == 'finished':
        # Итоги уже подведены, а ответ дошёл позже — поправим статистику теста (рейтинг)
        try:
            _restat_late(dict(gq), user.id)
        except Exception as e:
            logger.warning("опоздавший ответ #%s: статистика: %s", gq_id, e)
    return "ok"


def _restat_late(gq: dict, tg_id: int) -> None:
    p = db.fetchone("SELECT * FROM group_quiz_players WHERE group_quiz_id=? AND tg_id=?", (gq['id'], tg_id))
    if not p:
        return
    qcount = db.fetchone("SELECT COUNT(*) AS c FROM questions WHERE test_id=?", (gq['test_id'],))['c']
    row = db.fetchone("SELECT id FROM test_statistics WHERE group_quiz_id=? AND tg_id=?", (gq['id'], tg_id))
    if row:
        pct = round(p['correct_answers'] * 100 / qcount, 1) if qcount else 0
        db.execute("UPDATE test_statistics SET score=?, correct_answers=?, wrong_answers=?, percentage=? WHERE id=?",
                   (p['correct_answers'], p['correct_answers'], p['wrong_answers'], pct, row['id']))
    else:
        _save_to_statistics(gq, [dict(p)], qcount, source_type='group')


async def _finalize(bot: Bot, gq_id: int, aborted: bool = False):
    """Завершить групповой тест: лидерборд + сохранение в test_statistics."""
    gq = db.fetchone("SELECT * FROM group_quizzes WHERE id=?", (gq_id,))
    if not gq or gq['status'] == 'finished':
        return

    # Чистим таймеры. Опросы теста помним ещё KEEP_POLLS_AFTER_END секунд — для опоздавших ответов
    await _cancel_quiz_timers(gq_id)
    _forget_polls_later(gq_id)
    if (gq.get('fmt') or 'text') == 'image' and aborted:
        try:
            await _close_image_question(bot, gq, gq['current_question_index'])
        except Exception as e:
            logger.warning("тест #%s: закрыть вопрос: %s", gq_id, e)

    db.execute(
        "UPDATE group_quizzes SET status='finished', finished_at=? WHERE id=?",
        (now_iso(), gq_id))

    test = db.fetchone("SELECT * FROM tests WHERE id=?", (gq['test_id'],))
    title = escape_html((test['title'] if test else '—'))
    qids_count = db.fetchone(
        "SELECT COUNT(*) AS c FROM questions WHERE test_id=?", (gq['test_id'],))['c']

    # Считаем skipped для всех игроков (qids - answered)
    answered_count = gq['current_question_index']
    players = db.fetchall(
        """SELECT * FROM group_quiz_players
           WHERE group_quiz_id=?
           ORDER BY correct_answers DESC, total_time_seconds ASC""",
        (gq_id,))

    # Записываем skipped
    for p in players:
        ans = p['correct_answers'] + p['wrong_answers']
        skipped = max(0, answered_count - ans)
        if skipped != p['skipped_answers']:
            db.execute("UPDATE group_quiz_players SET skipped_answers=? WHERE id=?",
                        (skipped, p['id']))

    # Сохраняем в test_statistics. Сбой записи не должен лишать чат итогов
    try:
        _save_to_statistics(gq, players, qids_count, source_type='group')
    except Exception as e:
        logger.exception("Групповой тест #%s: статистика не сохранена: %s", gq_id, e)

    # Лидерборд: ТОП-20, при равенстве правильных — кто ответил быстрее
    text = _build_leaderboard_text(title, qids_count, players, aborted=aborted)
    kb = _final_kb(test['id'] if test else None, gq)
    await _send_leaderboard(bot, gq_id, gq['chat_id'], text, kb)
    # v110: следом — Excel со всеми участниками (если включено у раздела теста)
    await _send_results_file(bot, gq_id, gq['chat_id'], dict(test) if test else None)

    # Реклама после итогов (в тот же чат, один раз на тест; см. announce_service)
    if not aborted:
        try:
            from services import announce_service as _an
            run = db.fetchone("SELECT schedule_id FROM auto_schedule_runs WHERE group_quiz_id=?", (gq_id,))
            await _an.after_quiz(bot, gq_id, gq['chat_id'], run["schedule_id"] if run else None)
        except Exception as e:
            logger.warning("реклама после теста #%s: %s", gq_id, e)

    # Возвращаем обычный интервал сообщений (5 сек) + обновляем статистику
    try:
        from services import auto_schedule_service as _ass
        # Slow mode обратно на 5 секунд (чат не закрываем)
        await _ass.set_chat_slowmode(bot, gq['chat_id'], _ass.SLOWMODE_NORMAL)
        # Итоги запуска в историю расписания + следующий тест слота, если есть
        await _ass.on_quiz_done(bot, gq_id, cancelled=False)
    except Exception as e:
        logger.warning("scheduler post-test: %s", e)

    # Хук: уведомляем автопубликацию что тест из серии завершён —
    # чтобы СРАЗУ запустить следующий тест серии или открыть чат.
    try:
        from services import autopub_service
        # По id группового теста: двигается ТОЛЬКО серия, которой он принадлежит
        await autopub_service.on_series_test_finished(bot, gq['test_id'], gq['chat_id'],
                                                       gq_id=gq_id, cancelled=aborted)
    except Exception as e:
        logger.warning("autopub hook: %s", e)


async def _send_results_file(bot: Bot, gq_id: int, chat_id, test: Optional[dict]) -> bool:
    """После ТОП-20 — файл Excel со ВСЕМИ участниками: ученик, баллы, время, во сколько, где, итог %.
    Включается у раздела теста («📂 Разделы» → раздел → «📎 Excel после теста в чате»), по умолчанию выкл."""
    try:
        from services import results_export as _rx
        if not await asyncio.to_thread(_rx.chat_file_enabled, test):
            return False
        res = await asyncio.to_thread(_rx.chat_quiz_xlsx, gq_id)
        if not res:
            return False
        blob, name, n = res
        from aiogram.types import BufferedInputFile
        await _tg(bot.send_document, chat_id, BufferedInputFile(blob, filename=name),
                  caption=f"📎 Результаты всех участников: {n}.\nБаллы, время в секундах, во сколько ответил последний "
                          f"вопрос и итог в %.")
        return True
    except Exception as e:
        logger.warning("Групповой тест #%s: файл с итогами не отправлен: %s", gq_id, e)
        return False


async def _send_leaderboard(bot: Bot, gq_id: int, chat_id, text: str, kb) -> bool:
    """Итоги в чат теста. Сбой сети — ещё две попытки; не принял HTML — простым текстом."""
    import re as _re
    for attempt in range(3):
        try:
            await _tg(bot.send_message, chat_id, text, reply_markup=kb, parse_mode="HTML",
                      disable_web_page_preview=True)
            logger.info("Групповой тест #%s: итоги отправлены в %s", gq_id, chat_id)
            return True
        except TelegramBadRequest as e:
            logger.warning("Групповой тест #%s: итоги не приняты (%s) — отправляю без разметки", gq_id, e)
            try:
                await bot.send_message(chat_id, _re.sub(r"<[^>]+>", "", text), reply_markup=kb,
                                       disable_web_page_preview=True)
                return True
            except Exception as e2:
                logger.warning("Групповой тест #%s: итоги не отправлены: %s", gq_id, e2)
                return False
        except TelegramForbiddenError as e:
            logger.warning("Групповой тест #%s: бот не может писать в чат %s: %s", gq_id, chat_id, e)
            return False
        except Exception as e:
            logger.warning("Групповой тест #%s: итоги, попытка %s: %s", gq_id, attempt + 1, e)
            await asyncio.sleep(2 * (attempt + 1))
    return False


def _build_leaderboard_text(title: str, qcount: int, players: list[dict],
                              aborted: bool = False, limit: int = 20) -> str:
    lines = []
    if aborted:
        lines.append(f"⏹ Тест <b>«{title}»</b> остановлен.")
    else:
        lines.append(f"🏁 Тест <b>«{title}»</b> завершён!")
    lines.append("")
    lines.append(f"📚 {qcount} вопросов · 👥 Участников: {len(players)}")
    lines.append("")

    medals = ["🥇", "🥈", "🥉"]
    for i, p in enumerate(players[:limit]):
        if i < 3:
            prefix = medals[i]
        else:
            prefix = f"{i + 1}."
        name = ("@" + p['username']) if p['username'] else (p['full_name'] or 'Игрок')
        name = escape_html(name)
        time_str = _format_time(p['total_time_seconds'])
        lines.append(f"{prefix} {name} — <b>{p['correct_answers']}</b> ({time_str})")

    lines.append("")
    if players:
        lines.append("🏆 <b>Поздравляем победителей!</b>")
    else:
        lines.append("Никто не успел ответить.")
    return "\n".join(lines)


def _final_kb(test_id: Optional[int], gq: Optional[dict] = None) -> InlineKeyboardMarkup:
    bu = config.BOT_USERNAME or "bot"
    rows = []
    if gq and (gq.get('mistakes') or 'allow') != 'deny':
        # v114: свои ошибки — только в личке, чтобы не раскрывать ответы в чате; 1 раз, 10 минут
        rows.append([InlineKeyboardButton(
            text=f"📝 Мои ошибки картинками — в личке (1 раз, {GROUP_MISTAKES_MINUTES} мин)",
            url=f"https://t.me/{bu}?start=gqm_{gq['id']}",
        )])
    if test_id:
        rows.append([InlineKeyboardButton(
            text="▶️ Пройти тест в ЛС",
            url=f"https://t.me/{bu}?start=test_{test_id}",
        )])
        rows.append([InlineKeyboardButton(
            text="📤 Поделиться тестом",
            switch_inline_query=f"test:{test_id}",
        )])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _format_time(seconds: int) -> str:
    if not seconds or seconds <= 0:
        return "0 сек"
    mins, secs = divmod(int(seconds), 60)
    if mins > 0:
        return f"{mins} мин {secs} сек"
    return f"{secs} сек"


def _save_to_statistics(gq: dict, players: list[dict], qcount: int, source_type: str):
    """Сохраняет результат каждого игрока в test_statistics."""
    for p in players:
        user_row = db.fetchone("SELECT id FROM users WHERE tg_id=?", (p['tg_id'],))
        if not user_row:
            continue
        user_id = user_row['id']
        total_answered = p['correct_answers'] + p['wrong_answers'] + p['skipped_answers']
        if total_answered == 0:
            continue  # не учитываем тех, кто не ответил
        percentage = round(p['correct_answers'] * 100 / qcount, 1) if qcount else 0
        avg_time = round(p['total_time_seconds'] / total_answered, 2) if total_answered else 0

        # is_first_attempt: первая ли это попытка по этому тесту?
        prev = db.fetchone(
            "SELECT id FROM test_statistics WHERE test_id=? AND user_id=?",
            (gq['test_id'], user_id))
        is_first = 0 if prev else 1

        db.execute(
            """INSERT INTO test_statistics
                (test_id, user_id, tg_id, username, full_name, score,
                 total_questions, correct_answers, wrong_answers, skipped_answers,
                 percentage, total_time_seconds, average_answer_time,
                 source_type, group_chat_id, group_quiz_id,
                 started_at, finished_at, is_first_attempt)
               VALUES (?,?,?,?,?,?, ?,?,?,?, ?,?,?, ?,?,?, ?,?,?)""",
            (gq['test_id'], user_id, p['tg_id'], p['username'], p['full_name'],
             p['correct_answers'],
             qcount, p['correct_answers'], p['wrong_answers'], p['skipped_answers'],
             percentage, p['total_time_seconds'], avg_time,
             source_type, gq['chat_id'], gq['id'],
             gq['started_at'], gq['finished_at'] or now_iso(), is_first))


def save_private_attempt_to_statistics(test_id: int, user_id: int, tg_id: int,
                                         username: str, full_name: str,
                                         correct: int, wrong: int, skipped: int,
                                         total_questions: int,
                                         total_time_seconds: int,
                                         started_at: str, finished_at: str):
    """Внешний API: сохранить результат личного прохождения."""
    if (correct + wrong + skipped) == 0:
        return
    percentage = round(correct * 100 / total_questions, 1) if total_questions else 0
    avg_time = round(total_time_seconds / max(1, correct + wrong + skipped), 2)
    prev = db.fetchone(
        "SELECT id FROM test_statistics WHERE test_id=? AND user_id=?",
        (test_id, user_id))
    is_first = 0 if prev else 1
    db.execute(
        """INSERT INTO test_statistics
            (test_id, user_id, tg_id, username, full_name, score,
             total_questions, correct_answers, wrong_answers, skipped_answers,
             percentage, total_time_seconds, average_answer_time,
             source_type, started_at, finished_at, is_first_attempt)
           VALUES (?,?,?,?,?,?, ?,?,?,?, ?,?,?, ?,?,?,?)""",
        (test_id, user_id, tg_id, username or "", full_name or "",
         correct,
         total_questions, correct, wrong, skipped,
         percentage, total_time_seconds, avg_time,
         'private', started_at, finished_at, is_first))


# ============ ПАГИНАЦИЯ ЛИДЕРБОРДА ============

PAGE_SIZE = 20


def get_leaderboard_page(test_id: int, page: int = 1) -> tuple[list[dict], int, int]:
    """
    Возвращает (rows, total_users, total_pages).
    Только first_attempt, отсортировано по score DESC, total_time ASC.
    """
    total_row = db.fetchone(
        "SELECT COUNT(*) AS c FROM test_statistics "
        "WHERE test_id=? AND is_first_attempt=1",
        (test_id,))
    total = total_row['c'] if total_row else 0
    total_pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    page = max(1, min(page, total_pages))
    offset = (page - 1) * PAGE_SIZE

    rows = db.fetchall(
        """SELECT username, full_name, score, total_time_seconds, finished_at
           FROM test_statistics
           WHERE test_id=? AND is_first_attempt=1
           ORDER BY score DESC, total_time_seconds ASC
           LIMIT ? OFFSET ?""",
        (test_id, PAGE_SIZE, offset))
    return [dict(r) for r in rows], total, total_pages


def build_stats_text(test: dict, page: int = 1) -> tuple[str, InlineKeyboardMarkup]:
    """Собирает текст и клавиатуру для страницы статистики."""
    rows, total_users, total_pages = get_leaderboard_page(test['id'], page)
    qcount_row = db.fetchone(
        "SELECT COUNT(*) AS c FROM questions WHERE test_id=?", (test['id'],))
    qcount = qcount_row['c'] if qcount_row else 0

    title = escape_html(test.get('title') or '—')
    time_per_q = test.get('time_per_question') or 30

    lines = [
        f"🏆 <b>Список лучших результатов для теста «{title}»</b>",
        "",
        f"🖊 {qcount} вопросов",
        f"⏱ {time_per_q} секунд на вопрос",
        f"🤓 тест прошли {total_users} человек",
        "",
    ]

    medals = ["🥇", "🥈", "🥉"]
    offset = (page - 1) * PAGE_SIZE
    for i, r in enumerate(rows):
        rank = offset + i + 1
        if rank <= 3:
            prefix = medals[rank - 1]
        else:
            prefix = f"{rank}."
        name = ("@" + r['username']) if r['username'] else (r['full_name'] or 'Игрок')
        name = escape_html(name)
        t_str = _format_time(r['total_time_seconds'])
        lines.append(f"{prefix} {name} — <b>{r['score']}</b> ({t_str})")

    if not rows:
        lines.append("<i>Пока никто не проходил тест.</i>")

    text = "\n".join(lines)

    # Пагинация
    kb_rows = []
    if total_pages > 1:
        nav = _build_pagination_buttons(test['id'], page, total_pages)
        kb_rows.append(nav)
    kb_rows.append([InlineKeyboardButton(
        text="« К тесту", callback_data=f"opentest:{test['id']}")])
    return text, InlineKeyboardMarkup(inline_keyboard=kb_rows)


def _build_pagination_buttons(test_id: int, page: int, total: int) -> list[InlineKeyboardButton]:
    """Pagination: <prev> 1 ·2· 3 4 last>"""
    buttons = []
    # Стрелка влево
    if page > 1:
        buttons.append(InlineKeyboardButton(
            text="«", callback_data=f"stats:{test_id}:{page - 1}"))
    # Номера страниц — показываем максимум 5
    if total <= 5:
        page_nums = list(range(1, total + 1))
    else:
        if page <= 3:
            page_nums = [1, 2, 3, 4, 5]
        elif page >= total - 2:
            page_nums = list(range(total - 4, total + 1))
        else:
            page_nums = [page - 2, page - 1, page, page + 1, page + 2]

    for p in page_nums:
        text = f"·{p}·" if p == page else str(p)
        buttons.append(InlineKeyboardButton(
            text=text, callback_data=f"stats:{test_id}:{p}"))

    if page < total:
        buttons.append(InlineKeyboardButton(
            text="»", callback_data=f"stats:{test_id}:{total}"))
    return buttons


# ===================== ПАУЗА / ПРОДОЛЖЕНИЕ =====================

async def _can_control(bot: Bot, chat_id: int, gq: dict,
                        requester_tg_id: int) -> bool:
    """Может ли юзер управлять тестом (админ бота, автор или админ чата)."""
    import utils as _utils
    if requester_tg_id and _utils.is_admin(requester_tg_id):
        return True
    if gq and gq.get('started_by') == requester_tg_id:
        return True
    try:
        member = await bot.get_chat_member(chat_id, requester_tg_id)
        if member.status in ("creator", "administrator"):
            return True
    except Exception:
        pass
    return False


async def pause_quiz(bot: Bot, chat_id: int, requester_tg_id: int = 0) -> tuple:
    """
    Поставить активный тест в группе на паузу.
    Возвращает (ok, key). Останавливает таймер и текущий poll.
    """
    gq = db.fetchone(
        "SELECT * FROM group_quizzes WHERE chat_id=? AND status='running'",
        (chat_id,))
    if not gq:
        return False, "no_active"
    if requester_tg_id and not await _can_control(bot, chat_id, gq, requester_tg_id):
        return False, "no_rights"
    t = _question_timers.pop(gq['id'], None)
    if t and not t.done():
        t.cancel()
    try:
        if (gq.get('fmt') or 'text') == 'image':
            await _close_image_question(bot, gq, gq['current_question_index'], paused=True)
        elif gq.get('current_poll_message_id'):
            await bot.stop_poll(chat_id, gq['current_poll_message_id'])
    except Exception:
        pass
    db.execute("UPDATE group_quizzes SET status='paused' WHERE id=?", (gq['id'],))
    return True, "ok"


async def resume_quiz(bot: Bot, chat_id: int, requester_tg_id: int = 0) -> tuple:
    """Продолжить тест с текущего вопроса."""
    gq = db.fetchone(
        "SELECT * FROM group_quizzes WHERE chat_id=? AND status='paused'",
        (chat_id,))
    if not gq:
        return False, "no_paused"
    if requester_tg_id and not await _can_control(bot, chat_id, gq, requester_tg_id):
        return False, "no_rights"
    # v124: тест, начатый картинками до обновления, после паузы продолжается квиз-опросами
    db.execute("UPDATE group_quizzes SET status='running', fmt='text' WHERE id=?", (gq['id'],))
    _gq_cache.pop(gq['id'], None)
    # Тот же вопрос уйдёт новым опросом. Кто уже ответил на него до паузы, второй раз
    # балл не получит: ответ на вопрос засчитывается один раз (group_quiz_poll_answers)
    await _send_question(bot, gq['id'])
    return True, "ok"


# ===================== v114: тест в чате картинками =====================
# Вопрос — одна общая картинка на всех (без персонального знака, рисуется один раз), под ней кнопки
# «А Б С Д». Каждое нажатие — ответ ЭТОГО человека: засчитывается первый, во всплывашке видит только он
# сам; кнопки остаются для остальных. Когда время вышло — кнопки убираются, под картинкой правильный
# ответ и сколько ответили. Ответы идут в те же таблицы, что и опросы (рейтинг, Excel, статистика).

IMG_GRACE_SECONDS = 3          # запас на доставку нажатия от Telegram
GROUP_MISTAKES_MINUTES = 10
_img_q: dict = {}              # (gq_id, idx) -> данные вопроса-картинки
_gq_cache: dict = {}           # gq_id -> (момент, строка) — 2000 нажатий не читают базу 2000 раз


def _gq_row(gq_id: int, ttl: float = 1.0) -> Optional[dict]:
    hit = _gq_cache.get(gq_id)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    row = db.fetchone("SELECT * FROM group_quizzes WHERE id=?", (gq_id,))
    _gq_cache[gq_id] = (time.time(), row)
    if len(_gq_cache) > 500:
        _gq_cache.clear()
    return row


def _gq_media_at(gq: dict):
    from services import channel_tests as _ct
    at = _ct.parse(gq.get('media_delete_at'))
    if at:
        return at
    st = _ct.parse(gq.get('started_at')) or _ct.now()
    from datetime import timedelta as _td
    at = st + _td(hours=24)
    db.execute("UPDATE group_quizzes SET media_delete_at=COALESCE(media_delete_at, ?) WHERE id=?",
               (_ct.iso(at), gq['id']))
    return at


def _image_kb(gq_id: int, idx: int, n: int, multi: bool = False) -> InlineKeyboardMarkup:
    from services.question_image import letter
    btns = [InlineKeyboardButton(text=letter(i), callback_data=f"gqa:{gq_id}:{idx}:{i}") for i in range(n)]
    rows = [btns[k:k + 5] for k in range(0, len(btns), 5)]
    if multi:
        # v120: несколько правильных — отметить буквы (у каждого свой выбор), потом «Готово»
        rows.append([InlineKeyboardButton(text="✅ Готово", callback_data=f"gqa:{gq_id}:{idx}:ok")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _send_image_question(bot: Bot, gq: dict, qids: list, idx: int, question: dict, options_rows: list,
                               correct_idx: int, open_period: int, correct_all: Optional[list] = None) -> None:
    from aiogram.types import BufferedInputFile
    from services import channel_tests as _ct
    from services import question_image as qi
    from services import tg_flow
    gq_id, chat_id = gq['id'], gq['chat_id']
    total, n, qid = len(qids), idx + 1, qids[idx]
    options = [o['text'] or "" for o in options_rows]
    sent = []
    key = None
    try:
        with tg_flow.priority(tg_flow.HIGH):
            from services import web_photo as _wp
            photo = _wp.ref(question)          # v119: и картинка с сайта
            if photo:
                try:
                    pm = await _tg(bot.send_photo, chat_id=chat_id, photo=_wp.input_file(photo),
                                   protect_content=True)
                    _wp.remember(photo, pm)
                    sent.append(pm.message_id)
                except TelegramBadRequest as e:
                    logger.warning("тест #%s: картинка-контекст не ушла: %s", gq_id, e)
            key, fid, data = await qi.shared_question(question.get('text') or "", options, n, total)
            multi = bool(correct_all) and len(correct_all) > 1
            caption = (f"<b>Вопрос {n}/{total}</b> · ⏱ {open_period} сек\n" +
                       ("☑️ Отметьте <b>все</b> правильные ответы и нажмите «✅ Готово»:" if multi
                        else "Выберите правильный ответ:"))
            msg = await _tg(bot.send_photo, chat_id=chat_id,
                            photo=fid or BufferedInputFile(data, filename="q.jpg"),
                            caption=caption, parse_mode="HTML",
                            reply_markup=_image_kb(gq_id, idx, len(options), multi=multi),
                            protect_content=True)
    except TelegramBadRequest as e:
        if key:
            qi.upload_done(key)
        logger.warning("Тест #%s: вопрос-картинка %s не принят Telegram: %s — пропуск", gq_id, n, e)
        _send_fails.pop(gq_id, None)
        db.execute("UPDATE group_quizzes SET current_question_index=current_question_index+1 WHERE id=?", (gq_id,))
        await _send_question(bot, gq_id)
        return
    except Exception as e:
        if key:
            qi.upload_done(key)
        k = _send_fails.get(gq_id, 0) + 1
        _send_fails[gq_id] = k
        if k > SEND_RETRIES:
            logger.error("Тест #%s: вопрос %s так и не ушёл (%s) — останавливаю тест", gq_id, n, e)
            _send_fails.pop(gq_id, None)
            await _finalize(bot, gq_id, aborted=True)
            return
        logger.warning("Тест #%s: вопрос %s не ушёл (%s), повтор %s через %s с", gq_id, n, e, k, 5 * k)
        _question_timers[gq_id] = asyncio.create_task(_resend_question(bot, gq_id, 5 * k))
        return
    _send_fails.pop(gq_id, None)
    if not fid:
        qi.remember_file_id(key, msg.photo[-1].file_id if getattr(msg, "photo", None) else "")  # другим — без загрузки
    sent.append(msg.message_id)
    info = {"gq": gq_id, "qid": qid, "correct": correct_idx, "sent_at": now_iso(), "sent_at_ts": time.time(),
            "msg_id": msg.message_id, "n_opts": len(options), "tpq": open_period, "idx": idx, "n": n, "total": total}
    if correct_all and len(correct_all) > 1:
        info["correct_all"] = list(correct_all)
    if len(_img_q) > 5000:              # v122: не копить вечно — старые вопросы перечитаются из poll_routes
        for _k in list(_img_q)[:2500]:
            _img_q.pop(_k, None)
    _img_q[(gq_id, idx)] = info
    from services import poll_routes as _pr
    _pr.save(f"gimg:{gq_id}:{idx}", "gimg", info)
    db.execute(
        """UPDATE group_quizzes SET current_poll_id=?, current_poll_message_id=?, current_poll_correct_index=?,
              current_poll_options=?, current_question_started_at=?, current_question_id=? WHERE id=?""",
        (f"gimg:{gq_id}:{idx}", msg.message_id, correct_idx, json.dumps(options, ensure_ascii=False), now_iso(),
         qid, gq_id))
    _gq_cache.pop(gq_id, None)
    try:
        # все картинки теста удаляются в одно время: старт теста + 24 ч (нажатия срок не продлевают)
        _ct.schedule_delete(chat_id, sent, _gq_media_at(gq), test_id=gq['test_id'], group_quiz_id=gq_id)
    except Exception as e:
        logger.warning("тест #%s: запись картинок к удалению: %s", gq_id, e)
    existing = _question_timers.pop(gq_id, None)
    if existing and not existing.done() and existing is not asyncio.current_task():
        existing.cancel()
    _question_timers[gq_id] = asyncio.create_task(_question_timeout(bot, gq_id, open_period + 1))


def _img_route(gq_id: int, idx: int) -> Optional[dict]:
    info = _img_q.get((gq_id, idx))
    if info is not None:
        return info
    from services import poll_routes as _pr
    info = _pr.get(f"gimg:{gq_id}:{idx}", "gimg")
    if info:
        if len(_img_q) > 5000:
            for _k in list(_img_q)[:2500]:
                _img_q.pop(_k, None)
        _img_q[(gq_id, idx)] = info
    return info


async def _close_image_question(bot: Bot, gq: dict, idx: int, paused: bool = False) -> None:
    """Время вышло: убрать кнопки, под картинкой — правильный ответ и сколько ответили."""
    info = _img_route(gq['id'], idx)
    if not info or info.get("closed"):
        return
    info["closed"] = True
    from services.question_image import letter
    ca = info.get("correct_all") or []
    # v120: кто отметил буквы, но не успел нажать «Готово», — засчитываем отмеченное
    for key in [k for k in list(_img_sel) if k[0] == gq['id'] and k[1] == idx]:
        sel = _img_sel.pop(key, None)
        if sel and sel.get("opts") and not paused:
            try:
                _record_answer(gq, sel["user"], info['qid'], sorted(sel["opts"]), int(info['correct']),
                               started_ts=info.get("sent_at_ts"), correct_all=ca)
            except Exception as e:
                logger.warning("тест #%s: незавершённый выбор %s: %s", gq['id'], key[2], e)
    if paused:
        caption = f"<b>Вопрос {info['n']}/{info['total']}</b>\n⏸ Тест на паузе — вопрос придёт снова."
    else:
        r = db.fetchone("SELECT COUNT(*) AS n, SUM(is_correct) AS ok FROM group_quiz_poll_answers "
                        "WHERE group_quiz_id=? AND question_id=?", (gq['id'], info['qid'])) or {}
        cnt, ok = int(r.get("n") or 0), int(r.get("ok") or 0)
        right = (f"✅ Правильные ответы: <b>{', '.join(letter(int(i)) for i in ca)}</b>" if len(ca) > 1
                 else f"✅ Правильный ответ: <b>{letter(int(info['correct']))}</b>")
        caption = (f"<b>Вопрос {info['n']}/{info['total']}</b>\n{right}\n"
                   f"👥 Ответили: {cnt}" + (f" · верно {round(100 * ok / cnt)}%" if cnt else ""))
    from services import tg_flow
    try:
        with tg_flow.priority(tg_flow.HIGH):
            await _tg(bot.edit_message_caption, chat_id=gq['chat_id'], message_id=info['msg_id'], caption=caption,
                      parse_mode="HTML", reply_markup=None)
    except Exception as e:
        logger.info("тест #%s: подпись вопроса %s: %s", gq['id'], info.get('n'), e)


async def on_image_answer(bot: Bot, call) -> str:
    """Нажатие «А/Б/С/Д» под картинкой. Возвращает текст всплывашки (видит только нажавший)."""
    from services.question_image import letter
    try:
        _, gq_s, idx_s, opt_s = call.data.split(":")
        gq_id, idx = int(gq_s), int(idx_s)
        opt = -1 if opt_s == "ok" else int(opt_s)
    except (ValueError, AttributeError):
        return ""
    info = _img_route(gq_id, idx)
    if not info:
        return "⏱ Этот вопрос уже закрыт."
    multi = len(info.get("correct_all") or []) > 1
    if opt_s == "ok" and not multi:
        return ""
    if opt_s != "ok" and not (0 <= opt < int(info.get("n_opts") or 0)):
        return ""
    if time.time() > float(info.get("sent_at_ts") or 0) + int(info.get("tpq") or 30) + IMG_GRACE_SECONDS:
        return "⏱ Время на этот вопрос вышло."
    gq = _gq_row(gq_id)
    if not gq or gq['status'] not in ('running',):
        return "⏸ Тест на паузе." if gq and gq['status'] == 'paused' else "Тест уже завершён."
    if multi:
        return _multi_tap(gq, info, call.from_user, opt)
    res = _record_answer(gq, call.from_user, info['qid'], opt, int(info['correct']), started_ts=info.get("sent_at_ts"))
    if res == "dup":
        return f"Ваш ответ уже принят: {_given_letters(gq_id, call.from_user.id, info['qid'])}. Изменить нельзя."
    if res != "ok":
        return "⚠️ Не получилось принять ответ, нажмите ещё раз."
    return f"✅ Ответ принят: {letter(opt)}"


_img_sel: dict = {}            # v120: (gq_id, idx, tg_id) -> {"opts": set, "user": ...} — отмечено до «Готово»


def _given_letters(gq_id: int, tg_id: int, qid) -> str:
    """Какие варианты этот человек уже отправил на вопрос («А, С»), или «—»."""
    from services.question_image import letter
    prev = db.fetchone("SELECT option_index, option_ids FROM group_quiz_poll_answers WHERE group_quiz_id=? "
                       "AND tg_id=? AND question_id=?", (gq_id, tg_id, qid))
    if not prev:
        return "—"
    ids = []
    if prev.get("option_ids"):
        from services import answer_check as _ac
        ids = _ac.normalize(prev["option_ids"])
    if not ids and prev.get("option_index") is not None:
        ids = [int(prev["option_index"])]
    return ", ".join(letter(int(i)) for i in sorted(ids)) or "—"


def _multi_tap(gq: dict, info: dict, user, opt: int) -> str:
    """v120: вопрос-картинка с несколькими правильными. Буква — отметить/снять (выбор у каждого
    свой, кнопки общие), «✅ Готово» (opt = -1) — отправить. Не успел нажать «Готово» — при
    закрытии вопроса засчитается то, что отмечено."""
    from types import SimpleNamespace
    from services.question_image import letter
    gq_id, qid = gq['id'], info['qid']
    key = (gq_id, int(info.get("idx", 0)), user.id)
    if db.fetchone("SELECT 1 AS x FROM group_quiz_poll_answers WHERE group_quiz_id=? AND tg_id=? AND question_id=?",
                   (gq_id, user.id, qid)):
        _img_sel.pop(key, None)
        return f"Ваш ответ уже принят: {_given_letters(gq_id, user.id, qid)}. Изменить нельзя."
    sel = _img_sel.get(key)
    if opt < 0:
        if not sel or not sel["opts"]:
            return "Сначала отметьте правильные варианты (буквы), потом «✅ Готово»."
        res = _record_answer(gq, sel["user"], qid, sorted(sel["opts"]), int(info['correct']),
                             started_ts=info.get("sent_at_ts"), correct_all=info.get("correct_all"))
        if res == "dup":
            _img_sel.pop(key, None)
            return f"Ваш ответ уже принят: {_given_letters(gq_id, user.id, qid)}. Изменить нельзя."
        if res != "ok":
            return "⚠️ Не получилось принять ответ, нажмите «✅ Готово» ещё раз."
        _img_sel.pop(key, None)
        return f"✅ Ответ принят: {', '.join(letter(i) for i in sorted(sel['opts']))}"
    if sel is None:
        sel = _img_sel[key] = {"opts": set(), "user": SimpleNamespace(
            id=user.id, first_name=getattr(user, "first_name", None), last_name=getattr(user, "last_name", None),
            username=getattr(user, "username", None))}
    if opt in sel["opts"]:
        sel["opts"].discard(opt)
    else:
        sel["opts"].add(opt)
    if not sel["opts"]:
        return "Выбор снят. Отметьте правильные варианты и нажмите «✅ Готово»."
    return (f"Отмечено: {', '.join(letter(i) for i in sorted(sel['opts']))}. "
            f"Отметьте все правильные и нажмите «✅ Готово». Повторное нажатие буквы снимает отметку.")


# ---------- разбор ошибок теста в чате — в личке, 1 раз, 10 минут ----------

def claim_group_mistakes(gq_id: int, tg_id: int) -> tuple:
    from services import channel_tests as _ct
    gq = db.fetchone("SELECT * FROM group_quizzes WHERE id=?", (int(gq_id),))
    if not gq or (gq.get('mistakes') or 'allow') == 'deny':
        return False, _ct.MISTAKES_TEXT["deny"]
    if gq['status'] != 'finished':
        return False, "Разбор откроется, когда тест в чате закончится."
    fin = _ct.parse(gq.get('finished_at'))
    from datetime import timedelta as _td
    if not fin or _ct.now() > fin + _td(minutes=GROUP_MISTAKES_MINUTES):
        return False, _ct.MISTAKES_TEXT["expired"]
    if not db.fetchone("SELECT id FROM group_quiz_players WHERE group_quiz_id=? AND tg_id=?", (gq['id'], tg_id)):
        return False, "Вы не отвечали в этом тесте."
    cur = db.execute("INSERT OR IGNORE INTO group_quiz_mistakes (group_quiz_id, tg_id, used_at) VALUES (?,?,?)",
                     (gq['id'], tg_id, _ct.iso(_ct.now())))
    if getattr(cur, "rowcount", 1) != 1:
        return False, _ct.MISTAKES_TEXT["used"]
    return True, ""


def mistakes_delete_at(media_at):
    """v122: когда удалить разбор — как вопросы теста (начало + 24 ч), но не раньше чем через час."""
    from services import channel_tests as _ct
    from datetime import timedelta as _td
    floor = _ct.now() + _td(hours=1)
    return media_at if media_at and media_at > floor else floor


async def send_group_mistakes(bot: Bot, gq_id: int, tg_id: int) -> str:
    """Ошибки участника теста в чате — ему в личку картинками с его водяным знаком (v122: всегда, и после
    теста опросами). Удаляются вместе с вопросами — начало теста + 24 ч."""
    from aiogram.types import BufferedInputFile
    from services import channel_tests as _ct
    from services import question_image as qi
    gq = db.fetchone("SELECT * FROM group_quizzes WHERE id=?", (int(gq_id),))
    u = db.fetchone("SELECT username, first_name, last_name FROM users WHERE tg_id=?", (tg_id,)) or {}
    qids = _quiz_qids(dict(gq), create=False)[:max(0, int(gq['current_question_index'] or 0) + 1)]
    ans = {r["question_id"]: r for r in db.fetchall(
        "SELECT question_id, option_index, option_ids, is_correct FROM group_quiz_poll_answers "
        "WHERE group_quiz_id=? AND tg_id=?",
        (gq['id'], tg_id))}
    # v122: разбор всегда картинками и всегда удаляется через 24 ч (раньше после теста опросами — текстом и навсегда)
    at = mistakes_delete_at(_gq_media_at(gq))
    name = qi.display_name("", u.get("first_name") or "", u.get("last_name") or "")
    sent, n_bad = [], 0
    for n, qid in enumerate(qids, 1):
        a = ans.get(qid)
        if a and a["is_correct"]:
            continue
        q = db.fetchone("SELECT * FROM questions WHERE id=?", (qid,))
        if not q:
            continue
        opts = _quiz_options(gq, qid, create=False)   # v123: в том порядке, в каком ученик их видел
        correct = {i for i, o in enumerate(opts) if o["is_correct"]}
        chosen = {int(a["option_index"])} if a and a.get("option_index") is not None else set()
        if a and a.get("option_ids"):          # v120: вопрос с несколькими правильными
            from services import answer_check as _ac
            chosen = set(_ac.normalize(a["option_ids"])) or chosen
        n_bad += 1
        try:
            # картинка самого вопроса (если есть) — тоже с его знаком
            from services import web_photo as _wp
            if _wp.ref(q):
                try:
                    from services import watermark_service as _wm
                    raw = await _wm.download_photo(bot, _wp.ref(q))
                    pm = await bot.send_photo(tg_id, BufferedInputFile(await qi.watermark_photo_async(
                        raw, u.get("username") or "", tg_id, name), "c.jpg"), protect_content=True)
                    sent.append(pm.message_id)
                except Exception as e:
                    logger.warning("разбор теста в чате #%s: картинка вопроса %s: %s", gq_id, qid, e)
            data = await qi.render_question_async(q.get("text") or "", [o["text"] for o in opts], n, len(qids),
                                                  u.get("username") or "", tg_id,
                                                  {"correct": correct, "chosen": chosen},
                                                  f"Ошибка: вопрос {n} из {len(qids)}", name=name)
            m = await bot.send_photo(tg_id, BufferedInputFile(data, "e.jpg"), protect_content=True)
            sent.append(m.message_id)
        except Exception as e:
            logger.warning("разбор теста в чате #%s для %s: %s", gq_id, tg_id, e)
            try:                               # картинка не вышла — хотя бы текстом (тоже удалится)
                your = ", ".join(f"{qi.letter(i)}) {opts[i]['text']}" for i in sorted(chosen)) or "нет ответа"
                right = ", ".join(f"{qi.letter(i)}) {opts[i]['text']}" for i in sorted(correct))
                m = await bot.send_message(tg_id, f"❌ <b>Вопрос {n} из {len(qids)}</b>\n{escape_html(q['text'] or '')}\n\n"
                                                  f"Ваш ответ: {escape_html(your)}\n✅ Правильный ответ: {escape_html(right)}",
                                           parse_mode="HTML", protect_content=True)
                sent.append(m.message_id)
            except Exception:
                pass
        if sent:
            _ct.schedule_delete(tg_id, sent[-2:], at, test_id=gq['test_id'], group_quiz_id=gq['id'])
    if not n_bad:
        return "Ошибок нет — все ответы верные."
    try:
        m = await bot.send_message(tg_id, f"🕒 Разбор удалится из переписки {_ct.when(at)}.")
        sent.append(m.message_id)
    except Exception:
        pass
    _ct.schedule_delete(tg_id, sent, at, test_id=gq['test_id'], group_quiz_id=gq['id'])
    return ""
