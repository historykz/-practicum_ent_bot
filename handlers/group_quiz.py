"""
Хендлеры групповых квизов.

- callback "groupsend:{test_id}" → показать список групп где бот+админ
- callback "gqstart:{test_id}:{chat_id}" → запустить тест в выбранной группе
- callback "gq:join:{gq_id}" → игрок присоединяется к лобби
- /stop в группе → остановка
- chat_member events → отслеживание групп где бот
"""
import logging

from aiogram import Router, F, Bot
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command
from aiogram.types import (CallbackQuery, Message, ChatMemberUpdated,
                            InlineKeyboardMarkup, InlineKeyboardButton)
from aiogram.utils.keyboard import InlineKeyboardBuilder

import config
import database as db
import utils
from services import group_quiz_service, test_runner

router = Router(name="group_quiz")


# Служебное сообщение Telegram: обычная группа стала супергруппой (новый ID -100…).
# Обновляем ID во всех расписаниях, сериях и списках — до первой ошибки.
@router.message(F.migrate_to_chat_id)
async def on_chat_migrated_to(message: Message):
    import asyncio
    from services import chat_migration
    await asyncio.to_thread(chat_migration.migrate_chat, message.chat.id, message.migrate_to_chat_id)


@router.message(F.migrate_from_chat_id)
async def on_chat_migrated_from(message: Message):
    import asyncio
    from services import chat_migration
    await asyncio.to_thread(chat_migration.migrate_chat, message.migrate_from_chat_id, message.chat.id)
log = logging.getLogger(__name__)


# ============ Отслеживание групп ============

@router.my_chat_member()
async def on_my_chat_member(event: ChatMemberUpdated, bot: Bot):
    """Бот добавлен/удалён/повышен в группе."""
    chat = event.chat
    try:                    # обязательная подписка: права бота в группе и в обязательных каналах
        from services import sub_gate
        await sub_gate.on_bot_status(bot, event)
    except Exception as e:
        log.warning("обязательная подписка (статус бота): %s", e)
    if chat.type == "channel":
        # v111: бот стал админом канала — канал появится в списке для «доступа по каналу»
        try:
            from services import channel_tests as _ctc
            st = event.new_chat_member.status
            if st in ("administrator", "creator"):
                _ctc.upsert_channel(chat.id, chat.title or "", getattr(chat, "username", "") or "",
                                    event.from_user.id if event.from_user else None)
            elif st in ("left", "kicked", "member"):
                _ctc.forget_channel(chat.id)
        except Exception as e:
            log.warning("канал %s: %s", chat.id, e)
        return
    if chat.type == "private":
        # v109: человек заблокировал бота (kicked) или снова запустил (member) — Telegram сообщает сам
        try:
            from services import user_census as _uc
            st = event.new_chat_member.status
            if st == "kicked":
                _uc.set_status(chat.id, _uc.BLOCKED)
            elif st == "member":
                _uc.set_status(chat.id, _uc.OK)
        except Exception as e:
            log.warning("статус бота у пользователя %s: %s", chat.id, e)
        return
    if chat.type not in ("group", "supergroup"):
        return
    new_status = event.new_chat_member.status
    old_status = event.old_chat_member.status if event.old_chat_member else None
    actor_id = event.from_user.id if event.from_user else None

    if new_status in ("kicked", "left"):
        db.execute("DELETE FROM known_groups WHERE chat_id=?", (chat.id,))
        log.info("Бот удалён из группы %s (%s)", chat.id, chat.title)
        return

    is_admin = new_status == "administrator"

    existing = db.fetchone("SELECT chat_id FROM known_groups WHERE chat_id=?", (chat.id,))
    if existing:
        db.execute(
            "UPDATE known_groups SET title=?, type=?, is_bot_admin=?, seen_at=CURRENT_TIMESTAMP "
            "WHERE chat_id=?",
            (chat.title or "", chat.type, 1 if is_admin else 0, chat.id))
    else:
        db.execute(
            """INSERT INTO known_groups (chat_id, title, type, added_by, is_bot_admin)
               VALUES (?,?,?,?,?)""",
            (chat.id, chat.title or "", chat.type, actor_id, 1 if is_admin else 0))
    log.info("Группа известна: %s (%s), бот-админ: %s", chat.id, chat.title, is_admin)

    # Бот только что добавлен в группу. Если добавил админ бота — пишем
    # приветственное сообщение со ссылкой на /launch_X для последних тестов
    just_added = old_status in (None, "left", "kicked") and new_status in ("member", "administrator")
    if just_added and actor_id and utils.is_admin(actor_id):
        try:
            recent = db.fetchall(
                "SELECT id, title FROM tests WHERE status='active' "
                "AND COALESCE((SELECT c.is_private FROM test_categories c "
                "              WHERE c.id = tests.category_id), 0)=0 "
                "ORDER BY id DESC LIMIT 5")
            lines = [
                "👋 <b>Бот добавлен в группу!</b>\n",
                "Чтобы запустить тест в этой группе, отправьте команду:",
                "<code>/launch_&lt;test_id&gt;</code>\n",
            ]
            if recent:
                lines.append("Недавние тесты:")
                for r in recent:
                    title = (r['title'] or '—')[:50]
                    lines.append(f"• <code>/launch_{r['id']}</code> — {utils.escape_html(title)}")
            if not is_admin:
                lines.append(
                    "\n⚠️ Для корректной работы Quiz Poll сделайте бота "
                    "<b>администратором</b> в этой группе.")
            await bot.send_message(chat.id, "\n".join(lines), parse_mode="HTML")
        except Exception as e:
            log.warning("Не удалось отправить приветствие в %s: %s", chat.id, e)


# ============ /stop в группе ============

def _cancel_chat_series(chat_id) -> list:
    try:
        from services import autopub_service
        return autopub_service.cancel_series_in_chat(chat_id, "остановлена командой /stop в чате")
    except Exception as e:
        logging.getLogger(__name__).warning("/stop: серия: %s", e)
        return []


async def _is_group_admin(bot: Bot, chat_id, user_id) -> bool:
    try:
        m = await bot.get_chat_member(chat_id, user_id)
        return str(getattr(m.status, "value", m.status)) in ("creator", "administrator")
    except Exception:
        return False


async def _after_series_stop(bot: Bot, message: Message, stopped: list) -> None:
    if not stopped:
        return
    try:
        from services import autopub_service
        if any(s.get("chat_locked") for s in stopped):
            await autopub_service._unlock_chat(bot, message.chat.id)
        await message.reply(f"🛑 <b>Серия тестов остановлена</b> — следующие тесты серии не запустятся.",
                            parse_mode="HTML")
    except Exception as e:
        logging.getLogger(__name__).warning("/stop: после серии: %s", e)


@router.message(Command("stop"), F.chat.type.in_({"group", "supergroup"}))
async def cmd_stop_group(message: Message, bot: Bot):
    # Если сообщение от имени канала/чата — берём ID отправителя-юзера если есть
    # иначе разрешаем (это от имени самой группы)
    # Анонимный админ пишет «от имени группы»: в from Telegram ставит служебного
    # пользователя (GroupAnonymousBot) — сначала смотрим sender_chat
    requester_tg_id = None if utils.is_anonymous_chat_admin(message) else (
        message.from_user.id if message.from_user else None)
    if requester_tg_id is None and message.sender_chat:
        # Сообщение от имени чата — считаем что отправил админ группы
        requester_tg_id = 0  # placeholder, ниже разрешим если sender_chat == текущий чат
        if message.sender_chat.id == message.chat.id:
            # От имени той же группы → разрешаем сразу
            stopped = _cancel_chat_series(message.chat.id)
            ok, key = await group_quiz_service.stop_quiz(
                bot, message.chat.id, requester_tg_id=0)
            await _after_series_stop(bot, message, stopped)
            # force-stop: убираем проверку
            if not ok and key == "no_rights":
                # Принудительный стоп для anonymous group admin
                gq = __import__('database').fetchone(
                    "SELECT id FROM group_quizzes WHERE chat_id=? AND status IN ('lobby','running')",
                    (message.chat.id,))
                if gq:
                    await group_quiz_service._cancel_quiz_timers(gq['id'])
                    __import__('database').execute(
                        "UPDATE group_quizzes SET status='cancelled', finished_at=CURRENT_TIMESTAMP WHERE id=?",
                        (gq['id'],))
                    try:
                        await message.reply("🛑 Тест остановлен.")
                    except Exception:
                        pass
            return

    if requester_tg_id is None:
        return

    # Серия тестов этого чата останавливается ДО текущего теста: иначе его
    # завершение запустило бы следующий тест серии через 20–30 сек.
    stopped = []
    if utils.is_admin(requester_tg_id) or await _is_group_admin(bot, message.chat.id, requester_tg_id):
        stopped = _cancel_chat_series(message.chat.id)
    ok, key = await group_quiz_service.stop_quiz(bot, message.chat.id, requester_tg_id)
    await _after_series_stop(bot, message, stopped)
    if not ok:
        if key == "no_active":
            return  # молча игнорим — нет активного теста
        if key == "no_rights":
            try:
                await message.reply("⛔ Команду /stop может выполнить только админ группы, "
                                    "автор теста или администратор бота.")
            except Exception:
                pass


# ============ Пауза / продолжение теста ============

@router.message(Command("pause"), F.chat.type.in_({"group", "supergroup"}))
async def cmd_pause_group(message: Message, bot: Bot):
    requester = 0 if utils.is_anonymous_chat_admin(message) else (
        message.from_user.id if message.from_user else 0)
    if requester == 0 and message.sender_chat and \
            message.sender_chat.id == message.chat.id:
        requester = 0  # от имени группы — разрешаем
    ok, key = await group_quiz_service.pause_quiz(
        bot, message.chat.id, requester_tg_id=requester)
    try:
        await message.delete()
    except Exception:
        pass
    if ok:
        try:
            await bot.send_message(
                message.chat.id,
                "⏸ <b>Тест на паузе.</b>\n"
                "Чтобы продолжить — напишите <code>/resume</code>",
                parse_mode="HTML")
        except Exception:
            pass
    elif key == "no_rights":
        try:
            await bot.send_message(
                message.chat.id,
                "⛔ Паузу может поставить только админ или автор теста.")
        except Exception:
            pass
    # no_active — молча


@router.message(Command("resume"), F.chat.type.in_({"group", "supergroup"}))
async def cmd_resume_group(message: Message, bot: Bot):
    requester = 0 if utils.is_anonymous_chat_admin(message) else (
        message.from_user.id if message.from_user else 0)
    if requester == 0 and message.sender_chat and \
            message.sender_chat.id == message.chat.id:
        requester = 0
    ok, key = await group_quiz_service.resume_quiz(
        bot, message.chat.id, requester_tg_id=requester)
    try:
        await message.delete()
    except Exception:
        pass
    if ok:
        try:
            await bot.send_message(
                message.chat.id, "▶️ <b>Тест продолжается!</b>",
                parse_mode="HTML")
        except Exception:
            pass
    elif key == "no_rights":
        try:
            await bot.send_message(
                message.chat.id,
                "⛔ Продолжить может только админ или автор теста.")
        except Exception:
            pass
    # no_paused — молча


# ============ Запуск теста в группу ============

@router.callback_query(F.data.startswith("groupsend:"))
async def cb_group_send(call: CallbackQuery):
    """
    Админ нажал «Отправить в группу» в личке.
    Показываем инструкцию + кнопку «Добавить бота в группу».
    """
    log.info("cb_group_send triggered: callback_data=%s from user=%s",
             call.data, call.from_user.id if call.from_user else None)
    try:
        test_id = int(call.data.split(":")[1])
    except (ValueError, IndexError) as e:
        log.warning("groupsend parse error: %s", e)
        await call.answer("Ошибка callback.", show_alert=True)
        return

    if not utils.is_admin(call.from_user.id):
        await call.answer("⛔ Только администратор бота может отправлять тесты в группы.",
                          show_alert=True)
        return

    try:
        test = test_runner.get_test(test_id)
    except Exception as e:
        log.exception("groupsend get_test error: %s", e)
        await call.answer(f"Ошибка БД: {e}", show_alert=True)
        return

    if not test:
        await call.answer("Тест не найден.", show_alert=True)
        return

    try:
        bot_user = await call.bot.me()
        bot_username = bot_user.username
    except Exception as e:
        log.exception("groupsend get_me error: %s", e)
        await call.answer(f"Ошибка: {e}", show_alert=True)
        return

    title = utils.escape_html(test.get('title') or '—')
    text = (
        f"📤 <b>Запуск теста «{title}» в группе</b>\n\n"
        f"<b>Способ 1 — добавить бота:</b>\n"
        f"Нажмите кнопку ниже → выберите группу → бот добавится и сразу запустит тест.\n\n"
        f"<b>Способ 2 — бот уже в группе:</b>\n"
        f"Зайдите в группу и отправьте там команду:\n"
        f"<code>/launch_{test_id}</code>\n\n"
        f"⚠️ Запустить тест может только администратор бота. "
        f"Бот должен быть в группе администратором, иначе Quiz Poll "
        f"не сможет отслеживать ответы участников."
    )

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text="➕ Добавить бота в группу",
            url=f"https://t.me/{bot_username}?startgroup=launch_{test_id}",
        )],
        [InlineKeyboardButton(
            text="↩️ Назад к тесту",
            callback_data=f"opentest:{test_id}",
        )],
    ])

    try:
        await call.message.answer(text, reply_markup=kb,
                                    parse_mode="HTML", disable_web_page_preview=True)
    except Exception as e:
        log.exception("groupsend answer error: %s", e)
        await call.answer(f"Ошибка отправки: {e}", show_alert=True)
        return

    await call.answer()


@router.message(F.text.regexp(r"^/launch_(\d+)(@\w+)?$").as_("m"),
                 F.chat.type.in_({"group", "supergroup"}))
async def cmd_launch_test(message: Message, m):
    """
    /launch_<test_id> в группе — запуск теста.
    Может быть отправлено:
      • Лично админом бота (message.from_user.id ∈ admins)
      • От имени группы (anonymous admin) — разрешаем
      • Из связанного канала — разрешаем
    """
    # Определяем кто отправил
    from_user_id = message.from_user.id if message.from_user else None
    is_anonymous_admin = (message.sender_chat is not None
                           and message.sender_chat.id == message.chat.id)
    is_channel_repost = (message.sender_chat is not None
                          and message.sender_chat.id != message.chat.id)
    is_bot_admin = utils.is_admin(from_user_id) if from_user_id else False

    allowed = is_bot_admin or is_anonymous_admin or is_channel_repost

    if not allowed:
        try:
            warn = await message.reply(
                "⛔ Запустить тест может только администратор бота.")
            import asyncio
            async def _cleanup():
                await asyncio.sleep(5)
                try:
                    await message.delete()
                except Exception:
                    pass
                try:
                    await warn.delete()
                except Exception:
                    pass
            asyncio.create_task(_cleanup())
        except Exception:
            pass
        return

    # ID для started_by — если есть юзер, берём его, иначе ID чата
    starter_id = from_user_id if from_user_id else message.chat.id

    try:
        test_id = int(m.group(1))
    except (ValueError, AttributeError):
        return

    test = test_runner.get_test(test_id)
    if not test:
        await message.reply("❌ Тест не найден.")
        return

    # Тест из закрытого раздела в группе запускает только админ бота.
    # Анонимный админ группы или репост из канала — это ещё не основание
    # показать всей группе материал, закрытый для посторонних.
    if test.get('category_id') and not is_bot_admin:
        from services import category_service as _cs
        if not _cs.test_access_ok(test, from_user_id or 0):
            await message.reply("❌ Тест не найден.")
            return

    # Записываем группу
    db.execute(
        """INSERT OR IGNORE INTO known_groups (chat_id, title, type, added_by, seen_at)
           VALUES (?,?,?,?, CURRENT_TIMESTAMP)""",
        (message.chat.id, message.chat.title or "",
         message.chat.type, starter_id))

    ok, key, gq_id = await group_quiz_service.start_lobby(
        message.bot, dict(test), message.chat.id, starter_id)

    if not ok:
        if key == "already_running":
            try:
                await message.reply(
                    "⚠️ В этой группе уже идёт тест. Сначала /stop.")
            except Exception:
                pass
        else:
            try:
                await message.reply(f"❌ Не удалось запустить: {key}")
            except Exception:
                pass
        return

    # Удаляем команду /launch_X — она больше не нужна
    try:
        await message.delete()
    except Exception:
        pass


# ============ Игрок присоединяется ============

@router.callback_query(F.data.startswith("gqa:"))
async def cb_image_answer(call: CallbackQuery, bot: Bot):
    """v114: ответ кнопкой под вопросом-картинкой в чате — у каждого свой, видит только он."""
    text = await group_quiz_service.on_image_answer(bot, call)
    try:
        await call.answer(text or None)
    except Exception:
        pass


@router.callback_query(F.data.startswith("gq:join:"))
async def cb_gq_join(call: CallbackQuery):
    try:
        gq_id = int(call.data.split(":")[2])
    except (ValueError, IndexError):
        await call.answer()
        return

    ok, key = await group_quiz_service.join_player(call.bot, gq_id, call.from_user)
    if ok:
        await call.answer("✅ Вы в игре!")
    else:
        msgs = {
            "not_found": "Сессия не найдена.",
            "already_running": "Тест уже идёт — присоединиться нельзя.",
            "finished": "Тест уже завершён.",
            "already_in": "Вы уже в списке.",
        }
        await call.answer(msgs.get(key, "Не удалось присоединиться."), show_alert=False)


# ============ v120: быстрые нажатия теста в чате ============
# aiogram проверяет каждое простое условие кнопки (F.data.startswith(...)) в отдельном потоке. Нажатие
# «gqa:» шло мимо ~30 разделов бота и ~160 таких проверок, прежде чем дойти до своего обработчика,—
# при 1500+ учениках в чате (а на вопрос с несколькими правильными каждый жмёт 2–4 кнопки) нажатия
# не успевали за время вопроса. Этот роутер подключается в main.py ПЕРВЫМ, условие — без потока.
answer_router = Router(name="group_quiz_answers")


async def _is_gq_tap(call: CallbackQuery) -> bool:
    d = call.data or ""
    return d.startswith("gqa:") or d.startswith("gq:join:")


@answer_router.callback_query(_is_gq_tap)
async def cb_gq_fast(call: CallbackQuery, bot: Bot):
    if (call.data or "").startswith("gqa:"):
        await cb_image_answer(call, bot)
    else:
        await cb_gq_join(call)


# ============ Catch-all групповых сообщений (В САМОМ КОНЦЕ!) ============
# Идёт последним чтобы не перехватывать /stop, /launch_ и другие команды.

@router.message(F.chat.type.in_({"group", "supergroup"}))
async def on_group_message(message: Message, bot: Bot):
    """Любое прочее сообщение в группе — seen_at + антиссылки + антифлуд."""
    if not message.chat or message.chat.type not in ("group", "supergroup"):
        return
    chat = message.chat
    existing = db.fetchone("SELECT chat_id FROM known_groups WHERE chat_id=?", (chat.id,))
    if not existing:
        db.execute(
            """INSERT OR IGNORE INTO known_groups (chat_id, title, type, seen_at)
               VALUES (?,?,?, CURRENT_TIMESTAMP)""",
            (chat.id, chat.title or "", chat.type))
    else:
        db.execute(
            "UPDATE known_groups SET title=?, seen_at=CURRENT_TIMESTAMP WHERE chat_id=?",
            (chat.title or "", chat.id))

    # Запись активности для статистики планировщика
    try:
        from services import auto_schedule_service as _ass
        if message.from_user:
            _ass.record_chat_activity(chat.id, message.from_user.id)
    except Exception:
        pass

    # Блокировка ВСЕХ команд в группе, кроме запуска теста /launch_X.
    # /launch_X обрабатывается отдельным хендлером выше и сюда не доходит.
    # Все прочие команды (/start, /menu, /help, /admin и любые другие)
    # молча удаляются — бот на них не отвечает.
    txt = (message.text or "").strip()
    if txt.startswith("/"):
        if not txt.startswith("/launch_"):
            try:
                await bot.delete_message(chat.id, message.message_id)
            except Exception:
                pass
            return  # тихо игнорим любую команду кроме launch

    # Антифлуд
    try:
        from handlers.moderation import check_antiflood
        await check_antiflood(message, bot)
    except Exception as e:
        log.warning("antiflood check: %s", e)

    # Антиссылки
    try:
        from handlers.moderation import check_antilink
        await check_antilink(message, bot)
    except Exception as e:
        log.warning("antilink check: %s", e)
