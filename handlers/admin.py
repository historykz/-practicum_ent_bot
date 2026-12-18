"""Хендлеры админ-панели."""
import asyncio
import csv
import io
import json
import logging

from aiogram import Router, F, Bot
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import StatesGroup, State
from aiogram.types import (Message, CallbackQuery, BufferedInputFile, InlineKeyboardMarkup, InlineKeyboardButton,
                            Poll, ReplyKeyboardRemove)
from aiogram.utils.keyboard import InlineKeyboardBuilder

import config
import database as db
import utils
from filters import IsAdmin, IsOwner, MinLevel
from locales import t
from keyboards import (admin_menu_kb, admin_lang_kb, test_type_kb,
                        admin_tests_list_kb, admin_test_actions_kb,
                        import_done_kb, draft_fix_kb, note_access_kb,
                        note_pages_done_kb, yes_no_kb, back_kb, main_menu_kb,
                        cancel_kb)
from states import (TestCreateStates, TextImportStates, PollImportStates,
                     GrantAccessStates, PremiumStates, BlockStates,
                     ChannelStates, NoteCreateStates, DraftFixStates,
                     AdminMgmtStates)
from services import (text_import_service, quiz_importer, notes_service)

router = Router(name="admin")
log = logging.getLogger(__name__)


@router.message(Command("setlogchat"), IsAdmin())
async def cmd_set_log_chat(message: Message, user: dict):
    """Задать текущий чат как чат для логов действий админов."""
    from services import admin_log_service as _als
    chat_id = message.chat.id
    _als.set_log_chat(chat_id)
    try:
        await message.answer(
            f"✅ <b>Этот чат теперь получает логи действий админов.</b>\n"
            f"🆔 Chat ID: <code>{chat_id}</code>\n\n"
            f"Сюда будут приходить все действия: создание тестов, "
            f"добавление вопросов, выдача доступа, удаление.\n\n"
            f"Проверить — команда /testlog",
            parse_mode="HTML")
    except Exception:
        pass


@router.message(Command("testlog"), IsAdmin())
async def cmd_test_log(message: Message, user: dict):
    """Проверить работает ли лог-чат — отправить тестовое сообщение."""
    from services import admin_log_service as _als
    target = _als._log_chat_id()
    await message.answer(
        f"🔍 Текущий чат для логов: <code>{target}</code>\n"
        f"Отправляю тестовое сообщение туда…", parse_mode="HTML")
    try:
        await _als.log_action(
            message.bot, user.get('tg_id') or message.from_user.id,
            "🧪 Тест логирования",
            "Если ты видишь это сообщение в лог-чате — логи работают ✅")
        await message.answer(
            "✅ Отправлено. Проверь лог-чат.\n\n"
            "Если там ничего нет — значит бот не может писать в тот чат "
            "(не добавлен, не админ, или неверный ID).")
    except Exception as e:
        await message.answer(f"⚠️ Ошибка: {e}")


@router.message(Command("admin"), IsAdmin())
async def cmd_admin(message: Message, state: FSMContext, user: dict):
    await state.clear()
    lang = user.get('language') or 'ru'
    await message.answer(t("admin_menu", lang), reply_markup=admin_menu_kb(lang, user.get('tg_id')))


@router.message(Command("admin"))
async def cmd_admin_denied(message: Message, user: dict):
    lang = user.get('language') or 'ru'
    await message.answer(t("admin_no_rights", lang))


@router.callback_query(F.data == "m:admin", IsAdmin())
@router.callback_query(F.data == "adm:menu", IsAdmin())
async def cb_admin_menu(call: CallbackQuery, state: FSMContext, user: dict):
    await state.clear()
    lang = user.get('language') or 'ru'
    try:
        await call.message.edit_text(t("admin_menu", lang), reply_markup=admin_menu_kb(lang, user.get('tg_id')))
    except Exception:
        await call.message.answer(t("admin_menu", lang), reply_markup=admin_menu_kb(lang, user.get('tg_id')))
    await call.answer()


# =================================
# Создание теста (мастер)
# =================================

@router.callback_query(F.data == "adm:create_test", IsAdmin())
async def cb_create_test(call: CallbackQuery, state: FSMContext, user: dict):
    lang = user.get('language') or 'ru'
    await state.clear()
    await state.set_state(TestCreateStates.title)
    await call.message.answer(t("ask_test_title", lang), reply_markup=cancel_kb(lang))
    await call.answer()


@router.message(TestCreateStates.title, IsAdmin())
async def s_title(message: Message, state: FSMContext, user: dict):
    lang = user.get('language') or 'ru'
    await state.update_data(title=message.text.strip()[:200])
    # Сразу спрашиваем язык — описание, предмет, класс, категория, тип пропускаем
    await state.set_state(TestCreateStates.language)
    await message.answer(t("ask_test_lang", lang), reply_markup=admin_lang_kb("newtest_lang"))


@router.callback_query(TestCreateStates.language, F.data.startswith("newtest_lang:"), IsAdmin())
async def s_language(call: CallbackQuery, state: FSMContext, user: dict):
    lang = user.get('language') or 'ru'
    tl = call.data.split(":")[1]
    await state.update_data(language=tl)
    # Выбор раздела
    cats = db.fetchall("SELECT * FROM test_categories ORDER BY sort_order, id")
    await state.set_state(TestCreateStates.category_select)
    kb = InlineKeyboardBuilder()
    if cats:
        for c in cats[:20]:
            emoji = c.get('emoji') or '📚'
            kb.button(text=f"{emoji} {c['name']}", callback_data=f"newcat:{c['id']}")
    kb.button(text="📭 Без раздела", callback_data="newcat:none")
    kb.button(text=t("btn_cancel", lang), callback_data="cancel")
    kb.adjust(1)
    if not cats:
        await call.message.answer(
            "📂 <b>Выбор раздела</b>\n\n"
            "У вас пока нет ни одного раздела. Тест будет без раздела.\n\n"
            "<i>Чтобы добавить разделы — отмените создание теста и перейдите "
            "в /admin → 📂 Разделы.</i>",
            reply_markup=kb.as_markup(), parse_mode="HTML")
    else:
        await call.message.answer(
            "📂 <b>Выберите раздел для теста:</b>",
            reply_markup=kb.as_markup(), parse_mode="HTML")
    await call.answer()


@router.callback_query(TestCreateStates.category_select, F.data.startswith("newcat:"), IsAdmin())
async def s_category_choice(call: CallbackQuery, state: FSMContext, user: dict):
    lang = user.get('language') or 'ru'
    arg = call.data.split(":")[1]
    if arg == "none":
        await state.update_data(category_id=None)
    else:
        try:
            await state.update_data(category_id=int(arg))
        except ValueError:
            pass
    # Дальше — время
    await state.set_state(TestCreateStates.time_per_question)
    kb = InlineKeyboardBuilder()
    kb.button(text="⏱ 30 сек", callback_data="newtime:30")
    kb.button(text="⏱ 45 сек", callback_data="newtime:45")
    kb.button(text="⏱ 60 сек", callback_data="newtime:60")
    kb.button(text="⏱ 5 мин", callback_data="newtime:300")
    kb.button(text="✏️ Вручную", callback_data="newtime:custom")
    kb.button(text=t("btn_cancel", lang), callback_data="cancel")
    kb.adjust(2)
    await call.message.answer("⏱ Сколько секунд на каждый вопрос?",
                                reply_markup=kb.as_markup())
    await call.answer()


@router.callback_query(TestCreateStates.time_per_question, F.data.startswith("newtime:"), IsAdmin())
async def s_time_btn(call: CallbackQuery, state: FSMContext, user: dict):
    lang = user.get('language') or 'ru'
    arg = call.data.split(":")[1]
    if arg == "custom":
        await call.message.answer("Введите количество секунд (5–600):",
                                    reply_markup=cancel_kb(lang))
        await call.answer()
        return
    try:
        tpq = max(5, min(600, int(arg)))
    except ValueError:
        tpq = config.DEFAULT_TIME_PER_QUESTION
    await state.update_data(time_per_question=tpq)
    await _ask_shuffle_q(call.message, state)
    await call.answer()


@router.message(TestCreateStates.time_per_question, IsAdmin())
async def s_time_manual(message: Message, state: FSMContext, user: dict):
    lang = user.get('language') or 'ru'
    try:
        tpq = max(5, min(600, int(message.text.strip())))
    except ValueError:
        tpq = config.DEFAULT_TIME_PER_QUESTION
    await state.update_data(time_per_question=tpq)
    await _ask_shuffle_q(message, state)


# v123: порядок вопросов и вариантов — спрашиваем при создании (потом меняется в карточке теста)
async def _ask_shuffle_q(msg, state: FSMContext):
    from keyboards import shuffle_choice_kb
    await state.set_state(TestCreateStates.shuffle_questions)
    await msg.answer("🔀 <b>Вопросы в тесте — вразброс или по порядку?</b>\n\n"
                     "«По порядку» — как в списке вопросов. Действует в личке, в чатах, на сайте и в приложении.",
                     reply_markup=shuffle_choice_kb("newshuf_q"), parse_mode="HTML")


@router.callback_query(TestCreateStates.shuffle_questions, F.data.startswith("newshuf_q:"), IsAdmin())
async def s_shuffle_q(call: CallbackQuery, state: FSMContext, user: dict):
    from keyboards import shuffle_choice_kb
    await state.update_data(shuffle_questions=call.data.endswith(":1"))
    await state.set_state(TestCreateStates.shuffle_options)
    await call.message.answer("🔀 <b>Варианты ответа — вразброс или по порядку?</b>\n\n"
                              "«По порядку» — А, Б, С, Д как записаны в вопросе.",
                              reply_markup=shuffle_choice_kb("newshuf_o"), parse_mode="HTML")
    await call.answer()


@router.callback_query(TestCreateStates.shuffle_options, F.data.startswith("newshuf_o:"), IsAdmin())
async def s_shuffle_o(call: CallbackQuery, state: FSMContext, user: dict):
    await state.update_data(shuffle_options=call.data.endswith(":1"))
    await _ask_paid(call.message, state, user.get('language') or 'ru')
    await call.answer()


async def _ask_paid(msg, state: FSMContext, lang: str):
    await state.set_state(TestCreateStates.is_paid)
    await msg.answer(t("ask_test_paid", lang),
                       reply_markup=yes_no_kb("newtest_paid", lang))


@router.callback_query(TestCreateStates.is_paid, F.data.startswith("newtest_paid:"), IsAdmin())
async def s_paid(call: CallbackQuery, state: FSMContext, user: dict):
    lang = user.get('language') or 'ru'
    val = call.data.split(":")[1] == "1"
    await state.update_data(is_paid=val)
    if val:
        await state.set_state(TestCreateStates.price)
        await call.message.answer(t("ask_test_price", lang))
    else:
        await state.update_data(price=0)
        # Всё, финализируем — остальные настройки берём по умолчанию
        await _finish_create_test(call.bot, call.message.chat.id, state, user)
    await call.answer()


@router.message(TestCreateStates.price, IsAdmin())
async def s_price(message: Message, state: FSMContext, user: dict):
    lang = user.get('language') or 'ru'
    try:
        p = max(0, int(message.text.strip()))
    except ValueError:
        p = 0
    await state.update_data(price=p)
    await _finish_create_test(message.bot, message.chat.id, state, user)


async def _finish_create_test(bot: Bot, chat_id: int, state: FSMContext, user: dict):
    lang = user.get('language') or 'ru'
    data = await state.get_data()
    # Применяем дефолты для всего что не спрашивали
    data.setdefault('description', '')
    data.setdefault('subject', '')
    data.setdefault('grade', 0)
    data.setdefault('category', '')
    data.setdefault('test_type', 'regular')  # обычный тест
    data.setdefault('attempts_limit', None)
    data.setdefault('first_attempt_only', True)   # ← по умолчанию ДА
    data.setdefault('shuffle_questions', True)    # ← по умолчанию ДА
    data.setdefault('shuffle_options', True)      # ← по умолчанию ДА
    data.setdefault('show_correct', False)        # ← по умолчанию НЕТ
    data.setdefault('show_explanation', False)    # ← по умолчанию НЕТ
    data.setdefault('required_channel', None)
    data.setdefault('is_paid', False)
    data.setdefault('price', 0)
    db.execute(
        """INSERT INTO tests
           (title, description, subject, grade, category, category_id, language, test_type,
            time_per_question, attempts_limit, first_attempt_only, is_paid, price,
            shuffle_questions, shuffle_options, show_correct, show_explanation,
            required_channel, allow_duel, status, created_by, created_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,'active',?,?)""",
        (
         data['title'], data['description'], data['subject'], data['grade'],
         data['category'], data.get('category_id'),
         data['language'], data['test_type'],
         data['time_per_question'], data['attempts_limit'],
         1 if data['first_attempt_only'] else 0,
         1 if data['is_paid'] else 0, data['price'],
         1 if data['shuffle_questions'] else 0,
         1 if data['shuffle_options'] else 0,
         1 if data['show_correct'] else 0,
         1 if data['show_explanation'] else 0,
         data['required_channel'],
         user['id'], utils.now_iso())
    )
    test_id = db.fetchone("SELECT last_insert_rowid() AS id")['id']
    await state.clear()
    await bot.send_message(chat_id, t("test_created", lang, id=test_id),
                           reply_markup=admin_test_actions_kb(test_id, lang))
    # Лог действия админа
    try:
        from services import admin_log_service as _als
        admin_tg = user.get('tg_id')
        await _als.log_action(
            bot, admin_tg, "Создан тест (черновик)",
            f"📝 «{data['title']}»\n🆔 ID: {test_id}")
    except Exception:
        pass


# =================================
# Список тестов админа
# =================================

@router.callback_query(F.data == "adm:my_tests", IsAdmin())
async def cb_my_tests(call: CallbackQuery, user: dict):
    """Мои тесты — сначала разделы, потом тесты внутри."""
    lang = user.get('language') or 'ru'
    from aiogram.utils.keyboard import InlineKeyboardBuilder
    # Уровень 1 видит только СВОИ тесты; уровень 2+ и владелец — все
    mine_only = utils.admin_level(user.get('tg_id')) < 2
    own = " AND created_by=?" if mine_only else ""
    own_p = (user['id'],) if mine_only else ()
    cats = db.fetchall("SELECT * FROM test_categories ORDER BY sort_order, id")
    kb = InlineKeyboardBuilder()
    total_tests = 0
    for c in cats:
        cnt = db.fetchone(
            f"SELECT COUNT(*) AS c FROM tests WHERE category_id=?{own}",
            (c['id'], *own_p))['c']
        if cnt == 0:
            continue
        total_tests += cnt
        emoji = c.get('emoji') or '📚'
        mark = "⭐️" if c.get('is_required') else "🎓"
        kb.button(text=f"{mark} {emoji} {c['name']} ({cnt})",
                  callback_data=f"admcat:{c['id']}")
    # Тесты без раздела
    no_cat = db.fetchone(
        f"SELECT COUNT(*) AS c FROM tests WHERE category_id IS NULL AND COALESCE(status,'')<>'system'{own}", own_p)['c']
    if no_cat:
        kb.button(text=f"📭 Без раздела ({no_cat})", callback_data="admcat:none")
    kb.button(text="↩️ В админку", callback_data="m:admin")
    kb.adjust(1)

    total = db.fetchone(
        f"SELECT COUNT(*) AS c FROM tests WHERE COALESCE(status,'')<>'system'{own}", own_p)['c']
    if total == 0:
        await call.message.answer(t("no_admin_tests", lang),
                                  reply_markup=back_kb(lang, "m:admin"))
    else:
        text = (f"📚 <b>Мои тесты</b>\n\n"
                f"Всего тестов: <b>{total}</b>\n\n"
                f"Выбери раздел:")
        try:
            await call.message.edit_text(text, reply_markup=kb.as_markup(),
                                           parse_mode="HTML")
        except Exception:
            await call.message.answer(text, reply_markup=kb.as_markup(),
                                        parse_mode="HTML")
    await call.answer()


@router.callback_query(F.data.startswith("admcat:"), IsAdmin())
async def cb_admin_cat_tests(call: CallbackQuery, user: dict):
    """Тесты внутри раздела."""
    lang = user.get('language') or 'ru'
    arg = call.data.split(":")[1]
    from aiogram.utils.keyboard import InlineKeyboardBuilder
    mine_only = utils.admin_level(user.get('tg_id')) < 2
    own = " AND created_by=?" if mine_only else ""
    own_p = (user['id'],) if mine_only else ()
    if arg == "none":
        rows = db.fetchall(
            f"SELECT * FROM tests WHERE category_id IS NULL AND COALESCE(status,'')<>'system'{own} "
            f"ORDER BY id DESC", own_p)   # служебный тест «⭐️ Избранные вопросы» не показываем
        cat_title = "📭 Без раздела"
    else:
        cat_id = int(arg)
        cat = db.fetchone("SELECT * FROM test_categories WHERE id=?", (cat_id,))
        rows = db.fetchall(
            f"SELECT * FROM tests WHERE category_id=?{own} ORDER BY id DESC",
            (cat_id, *own_p))
        cat_title = f"{cat.get('emoji') or '📚'} {cat['name']}" if cat else "Раздел"
    kb = InlineKeyboardBuilder()
    for tst in rows:
        prefix = "🔐 " if tst.get('is_private') else ("💎 " if tst.get('is_paid') else "")
        kb.button(text=f"{prefix}{tst['title'][:40]}",
                  callback_data=f"admtest:{tst['id']}")
    kb.button(text="↩️ К разделам", callback_data="adm:my_tests")
    kb.adjust(1)
    text = f"📂 <b>{cat_title}</b>\n\nТестов: {len(rows)}\nВыбери тест:"
    try:
        await call.message.edit_text(text, reply_markup=kb.as_markup(),
                                       parse_mode="HTML")
    except Exception:
        await call.message.answer(text, reply_markup=kb.as_markup(),
                                    parse_mode="HTML")
    await call.answer()


async def _show_test_admin_card(bot, chat_id: int, test_id: int, lang: str = 'ru'):
    """Отправить карточку теста для админа в чат (используется из других модулей)."""
    test = db.fetchone("SELECT * FROM tests WHERE id=?", (test_id,))
    if not test:
        try:
            await bot.send_message(chat_id, "⚠️ Тест не найден.")
        except Exception:
            pass
        return
    qcount = 0
    try:
        r = db.fetchone("SELECT COUNT(*) AS c FROM questions WHERE test_id=?",
                         (test_id,))
        qcount = (r and r['c']) or 0
    except Exception:
        pass
    is_private = bool(test.get('is_private') or 0)
    title = test.get('title') or '—'
    title_safe = utils.escape_html(title)
    from services import stats_service as _sts
    st = _sts.test_stats(test_id)
    avg_line = f"{st['avg_percent']}%" if st['avg_percent'] is not None else "—"
    text = (
        f"<b>{title_safe}</b>\n\n"
        f"ID: {test_id}\n"
        f"Тип: {test.get('test_type') or '—'}\n"
        f"Язык: {test.get('language') or '—'}\n"
        f"Статус: {test.get('status') or '—'}\n"
        f"Вопросов: {qcount}\n"
        f"Платный: {'да' if test.get('is_paid') else 'нет'}\n"
        f"Приватный: {'🔐 ДА' if is_private else 'нет'}\n\n"
        f"📊 <b>Статистика</b>\n"
        f"Начали: {st['started']} · Дошли до конца: {st['finished']} "
        f"({st['completion_rate']}%)\n"
        f"Средний результат: {avg_line}\n"
        f"🟢 Проходят сейчас: {st['active']} · ⏸ На паузе: {st['paused']} · "
        f"Не завершили: {st['aborted']}"
    )
    kb = admin_test_actions_kb(test_id, lang, is_private=is_private, hide_author=bool(test.get('hide_author')))
    try:
        await bot.send_message(chat_id, text, reply_markup=kb, parse_mode="HTML")
    except Exception as e:
        log.warning("_show_test_admin_card: %s", e)


@router.callback_query(F.data.startswith("admtest:"), IsAdmin())
async def cb_admtest(call: CallbackQuery, user: dict):
    """Карточка теста для админа. Crash-proof."""
    lang = (user or {}).get('language') or 'ru'
    try:
        tid = int(call.data.split(":")[1])
    except (ValueError, IndexError):
        await call.answer()
        return

    # Получаем тест
    test_dict = {}
    try:
        row = db.fetchone("SELECT * FROM tests WHERE id=?", (tid,))
        if row:
            test_dict = dict(row)
    except Exception as e:
        log.warning("admtest fetch error: %s", e)

    if not test_dict:
        await call.answer("⚠️ Тест не найден.", show_alert=True)
        return

    # Подсчёт вопросов
    qcount = 0
    try:
        r = db.fetchone("SELECT COUNT(*) AS c FROM questions WHERE test_id=?", (tid,))
        qcount = (r and r['c']) or 0
    except Exception:
        pass

    # Статус (перевод не обязателен)
    status_raw = test_dict.get('status') or 'unknown'
    status_label = status_raw
    try:
        from locales import t as _t
        translated = _t(f"test_status_{status_raw}", lang)
        if translated and not translated.startswith("[?"):
            status_label = translated
    except Exception:
        pass

    is_private = bool(test_dict.get('is_private') or 0)
    title = test_dict.get('title') or '—'

    # Безопасный escape
    try:
        title_safe = utils.escape_html(title)
    except Exception:
        title_safe = str(title).replace("<", "&lt;").replace(">", "&gt;")

    text = (
        f"<b>{title_safe}</b>\n\n"
        f"ID: {tid}\n"
        f"Тип: {test_dict.get('test_type') or '—'}\n"
        f"Язык: {test_dict.get('language') or '—'}\n"
        f"Статус: {status_label}\n"
        f"Вопросов: {qcount}\n"
        f"Платный: {'да' if test_dict.get('is_paid') else 'нет'}\n"
        f"Приватный: {'🔐 ДА' if is_private else 'нет'}"
    )

    # Клавиатура — тоже crash-proof
    kb = None
    try:
        kb = admin_test_actions_kb(tid, lang, is_private=is_private,
                                   hide_author=bool(test_dict.get('hide_author')))
    except Exception as e:
        log.warning("admin_test_actions_kb error: %s", e)
        try:
            kb = admin_test_actions_kb(tid, lang)
        except Exception:
            pass

    # Отправляем (всё в try)
    sent = False
    try:
        await call.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
        sent = True
    except Exception as e1:
        log.info("admtest edit failed: %s", e1)
        try:
            await call.message.answer(text, reply_markup=kb, parse_mode="HTML")
            sent = True
        except Exception as e2:
            log.warning("admtest answer failed: %s", e2)
            try:
                # Последняя попытка — без HTML
                await call.message.answer(
                    f"Тест #{tid}: {title}\nСтатус: {status_label}\nВопросов: {qcount}",
                    reply_markup=kb)
                sent = True
            except Exception as e3:
                log.error("admtest TOTAL FAIL: %s", e3)

    try:
        await call.answer()
    except Exception:
        pass


@router.callback_query(F.data.startswith("admpriv:"), IsAdmin())
async def cb_admpriv(call: CallbackQuery, user: dict):
    """Переключение приватности теста."""
    try:
        parts = call.data.split(":")
        tid = int(parts[1])
        new_value = int(parts[2])
    except (ValueError, IndexError):
        await call.answer()
        return
    try:
        test = db.fetchone("SELECT * FROM tests WHERE id=?", (tid,))
    except Exception as e:
        await call.answer(f"Ошибка БД: {e}", show_alert=True)
        return
    if not test:
        await call.answer("Тест не найден.", show_alert=True)
        return
    try:
        db.execute("UPDATE tests SET is_private=? WHERE id=?", (new_value, tid))
    except Exception as e:
        await call.answer(
            f"⚠️ Колонка is_private отсутствует в БД. "
            f"Перезапустите сервис, чтобы применилась миграция. ({e})",
            show_alert=True)
        return
    if new_value:
        await call.answer(
            "✅ Тест теперь ПРИВАТНЫЙ. Видны только тем, кому выдали доступ через /opens",
            show_alert=True)
    else:
        await call.answer("✅ Приватный режим снят. Тест снова публичный.", show_alert=True)
    call.data = f"admtest:{tid}"
    await cb_admtest(call, user)


@router.callback_query(F.data.startswith("admexport_json:"), IsAdmin())
async def cb_export_test_json(call: CallbackQuery, user: dict):
    """Экспорт теста в JSON."""
    from services import test_export_service
    from aiogram.types import BufferedInputFile
    try:
        tid = int(call.data.split(":")[1])
    except (ValueError, IndexError):
        await call.answer()
        return
    content = test_export_service.export_test_to_json_bytes(tid)
    if not content:
        await call.answer("Тест не найден.", show_alert=True)
        return
    test = db.fetchone("SELECT title FROM tests WHERE id=?", (tid,))
    safe_title = (test.get('title') if test else 'test')[:40]
    safe_title = ''.join(c if c.isalnum() else '_' for c in safe_title)
    filename = f"test_{tid}_{safe_title}.json"
    await call.message.answer_document(
        BufferedInputFile(content, filename=filename),
        caption=f"📤 Экспорт теста #{tid} (JSON)\n\n"
                f"Этот файл можно загрузить обратно через "
                f"«📥 Импорт из файла» в админ-меню.")
    await call.answer("✅ Отправлено")


@router.callback_query(F.data.startswith("admexport_star:"), IsAdmin())
async def cb_export_test_star(call: CallbackQuery, user: dict):
    """Экспорт теста в .txt со звёздочкой возле правильного варианта."""
    from services import test_export_service
    from aiogram.types import BufferedInputFile
    try:
        tid = int(call.data.split(":")[1])
    except (ValueError, IndexError):
        await call.answer()
        return
    content = test_export_service.export_test_to_star_bytes(tid)
    if not content:
        await call.answer("Тест не найден.", show_alert=True)
        return
    test = db.fetchone("SELECT title FROM tests WHERE id=?", (tid,))
    safe_title = (test.get('title') if test else 'test')[:40]
    safe_title = ''.join(c if c.isalnum() else '_' for c in safe_title)
    filename = f"test_{tid}_{safe_title}.txt"
    await call.message.answer_document(
        BufferedInputFile(content, filename=filename),
        caption=(f"📤 Тест #{tid} в формате .txt\n\n"
                  f"Правильные ответы отмечены * после варианта.\n"
                  f"Этот же файл можно дописать новыми вопросами и "
                  f"загрузить обратно через «➕ Дописать вопросы из .txt»."))
    await call.answer("✅ Отправлено")


# ====== Дописать вопросы из .txt ======
class AppendStarStates(StatesGroup):
    waiting_file = State()


@router.callback_query(F.data.startswith("admappend_star:"), IsAdmin())
async def cb_append_star_ask(call: CallbackQuery, state: FSMContext):
    try:
        tid = int(call.data.split(":")[1])
    except (ValueError, IndexError):
        await call.answer()
        return
    await state.set_state(AppendStarStates.waiting_file)
    await state.update_data(append_test_id=tid)
    await call.message.answer(
        f"➕ <b>Дописать вопросы к тесту #{tid}</b>\n\n"
        f"Пришли .txt файл в формате:\n"
        f"<pre>1. Вопрос?\n"
        f"A) вариант\n"
        f"B) вариант *\n"
        f"C) вариант\n"
        f"D) вариант</pre>\n\n"
        f"где <b>*</b> — правильный ответ (несколько <b>*</b> — несколько правильных).\n\n"
        f"Или просто отправь текст таким же форматом сообщением.\n\n"
        f"/cancel для отмены.")
    await call.answer()


@router.message(AppendStarStates.waiting_file, IsAdmin())
async def msg_append_star(message: Message, state: FSMContext):
    if message.text and message.text.startswith('/cancel'):
        await state.clear()
        await message.answer("❌ Отменено.")
        return
    data = await state.get_data()
    test_id = data.get('append_test_id')
    if not test_id:
        await state.clear()
        await message.answer("⚠️ Сессия истекла.")
        return

    # Получим текст — из файла или из сообщения
    txt = None
    if message.document:
        fname = (message.document.file_name or "").lower()
        if not fname.endswith('.txt'):
            await message.answer("Нужен .txt файл (или просто текст сообщением).")
            return
        if message.document.file_size and message.document.file_size > 5 * 1024 * 1024:
            await message.answer("Файл слишком большой (макс 5 МБ).")
            return
        try:
            file = await message.bot.get_file(message.document.file_id)
            bio = await message.bot.download_file(file.file_path)
            txt = bio.read().decode('utf-8', errors='replace')
        except Exception as e:
            await message.answer(f"Не смог скачать файл: {e}")
            return
    elif message.text:
        txt = message.text

    if not txt:
        await message.answer("Пришли .txt файл или текст.")
        return

    from services import test_export_service
    qs = test_export_service.parse_star_format(txt)
    if not qs:
        await message.answer("⚠️ Не нашёл ни одного вопроса в формате со звёздочкой.")
        return
    added, skipped = test_export_service.append_questions_to_test(test_id, qs)
    await state.clear()
    msg_text = (f"✅ Добавлено вопросов: <b>{added}</b>\n"
                f"⚠️ Пропущено: {skipped}\n\n"
                f"Тест #{test_id} обновлён.")
    await message.answer(msg_text)
    await _show_test_admin_card(message.bot, message.chat.id, test_id)
    # Лог: вопросы добавлены — теперь тест виден юзерам, отправляем полную инфу
    try:
        from services import admin_log_service as _als
        total_q = db.fetchone(
            "SELECT COUNT(*) AS c FROM questions WHERE test_id=?", (test_id,))['c']
        admin_tg = message.from_user.id
        await _als.log_action(
            message.bot, admin_tg, "Добавлены вопросы в тест",
            f"➕ Добавлено: {added} (всего в тесте: {total_q})\n🆔 Тест ID: {test_id}")
        # Если это первые вопросы (тест стал видимым) — полный лог + txt
        if total_q == added:
            await _als.log_test_created(message.bot, admin_tg, test_id)
    except Exception:
        pass


# ====== Скрыть / показать автора теста ======
@router.callback_query(F.data.startswith("admhideauthor:"), IsAdmin())
async def cb_hide_author(call: CallbackQuery, user: dict):
    """Автор (@канал) не показывается в карточке при отправке друзьям, в канал и в лобби группы."""
    try:
        _, tid, val = call.data.split(":")
        tid, val = int(tid), 1 if val == "1" else 0
    except (ValueError, IndexError):
        await call.answer()
        return
    if not db.fetchone("SELECT id FROM tests WHERE id=?", (tid,)):
        await call.answer("Тест не найден.", show_alert=True)
        return
    db.execute("UPDATE tests SET hide_author=? WHERE id=?", (val, tid))
    await call.answer("🙈 Автор скрыт" if val else "👤 Автор снова показывается")
    await call.message.answer("🙈 Автор в этом тесте <b>скрыт</b>: его не будет в карточке теста при отправке "
                              "друзьям, в канал и в лобби группы." if val else
                              "👤 Автор в этом тесте <b>показывается</b>.", parse_mode="HTML")
    await _show_test_admin_card(call.bot, call.message.chat.id, tid, (user or {}).get('language') or 'ru')


# ====== Редактировать название теста ======
class EditTestFieldStates(StatesGroup):
    waiting_title = State()
    waiting_timer = State()


@router.callback_query(F.data.startswith("admedit_title:"), IsAdmin())
async def cb_edit_title_ask(call: CallbackQuery, state: FSMContext):
    try:
        tid = int(call.data.split(":")[1])
    except (ValueError, IndexError):
        await call.answer()
        return
    test = db.fetchone("SELECT title FROM tests WHERE id=?", (tid,))
    if not test:
        await call.answer("Тест не найден.", show_alert=True)
        return
    await state.set_state(EditTestFieldStates.waiting_title)
    await state.update_data(edit_test_id=tid)
    await call.message.answer(
        f"📝 <b>Введи новое название теста</b>\n\n"
        f"Текущее: <code>{utils.escape_html(test.get('title') or '')}</code>\n\n"
        f"Или /cancel для отмены.")
    await call.answer()


@router.message(EditTestFieldStates.waiting_title, IsAdmin())
async def msg_edit_title(message: Message, state: FSMContext):
    if message.text and message.text.startswith('/cancel'):
        await state.clear()
        await message.answer("❌ Отменено.")
        return
    new_title = (message.text or "").strip()
    if not new_title:
        await message.answer("Название не может быть пустым.")
        return
    if len(new_title) > 200:
        await message.answer("Слишком длинное (макс 200 символов).")
        return
    data = await state.get_data()
    tid = data.get('edit_test_id')
    db.execute("UPDATE tests SET title=? WHERE id=?", (new_title, tid))
    await state.clear()
    await message.answer(f"✅ Название обновлено на: <b>{utils.escape_html(new_title)}</b>")
    await _show_test_admin_card(message.bot, message.chat.id, tid)


@router.callback_query(F.data.startswith("admedit_timer:"), IsAdmin())
async def cb_edit_timer_ask(call: CallbackQuery, state: FSMContext):
    try:
        tid = int(call.data.split(":")[1])
    except (ValueError, IndexError):
        await call.answer()
        return
    test = db.fetchone("SELECT time_per_question FROM tests WHERE id=?", (tid,))
    if not test:
        await call.answer("Тест не найден.", show_alert=True)
        return
    cur = test.get('time_per_question') or 30
    await state.set_state(EditTestFieldStates.waiting_timer)
    await state.update_data(edit_test_id=tid)
    kb = InlineKeyboardBuilder()
    for sec in (15, 30, 45, 60, 90, 120, 180, 300):
        kb.button(text=f"{sec} сек", callback_data=f"settimer:{tid}:{sec}")
    kb.button(text="✏️ Ввести вручную", callback_data=f"settimer:{tid}:manual")
    kb.button(text="❌ Отмена", callback_data="cancel")
    kb.adjust(4, 4, 1, 1)
    await call.message.answer(
        f"⏱ <b>Изменить таймер вопроса</b>\n\n"
        f"Текущий: <b>{cur} сек</b>\n\n"
        f"Выбери из вариантов или введи своё число:",
        reply_markup=kb.as_markup())
    await call.answer()


@router.callback_query(F.data.startswith("settimer:"), IsAdmin())
async def cb_set_timer(call: CallbackQuery, state: FSMContext):
    try:
        _, tid, arg = call.data.split(":")
        tid = int(tid)
    except (ValueError, IndexError):
        await call.answer()
        return
    if arg == "manual":
        await state.set_state(EditTestFieldStates.waiting_timer)
        await state.update_data(edit_test_id=tid)
        await call.message.answer(
            "✏️ Введи число секунд (от 5 до 600):")
        await call.answer()
        return
    try:
        sec = int(arg)
    except ValueError:
        await call.answer()
        return
    if not 5 <= sec <= 600:
        await call.answer("Допустимо 5-600 сек.", show_alert=True)
        return
    db.execute("UPDATE tests SET time_per_question=? WHERE id=?", (sec, tid))
    await state.clear()
    await call.message.answer(f"✅ Таймер обновлён: <b>{sec} сек</b>")
    await _show_test_admin_card(call.bot, call.message.chat.id, tid)
    await call.answer()


@router.message(EditTestFieldStates.waiting_timer, IsAdmin())
async def msg_edit_timer_manual(message: Message, state: FSMContext):
    if message.text and message.text.startswith('/cancel'):
        await state.clear()
        await message.answer("❌ Отменено.")
        return
    txt = (message.text or "").strip()
    if not txt.isdigit():
        await message.answer("Введи число (от 5 до 600).")
        return
    sec = int(txt)
    if not 5 <= sec <= 600:
        await message.answer("Допустимо 5-600 сек.")
        return
    data = await state.get_data()
    tid = data.get('edit_test_id')
    db.execute("UPDATE tests SET time_per_question=? WHERE id=?", (sec, tid))
    await state.clear()
    await message.answer(f"✅ Таймер обновлён: <b>{sec} сек</b>")
    await _show_test_admin_card(message.bot, message.chat.id, tid)


# Импорт теста из JSON-файла
class ImportFileStates(StatesGroup):
    waiting_file = State()


@router.callback_query(F.data == "adm:import_file", IsOwner())
async def cb_import_file_ask(call: CallbackQuery, state: FSMContext):
    await state.set_state(ImportFileStates.waiting_file)
    await call.message.answer(
        "📥 <b>Импорт нового теста из файла</b>\n\n"
        "Пришли <b>.json</b> (тот что экспортировал) "
        "или <b>.txt</b> в формате со звёздочкой:\n\n"
        "<pre>1. Вопрос?\n"
        "A) вариант\n"
        "B) вариант *\n"
        "C) вариант</pre>\n\n"
        "где <b>*</b> — правильный ответ (несколько <b>*</b> — несколько правильных).\n\n"
        "/cancel для отмены.")
    await call.answer()


@router.message(ImportFileStates.waiting_file, IsAdmin())
async def msg_import_file(message: Message, state: FSMContext):
    if message.text and message.text.startswith('/cancel'):
        await state.clear()
        await message.answer("❌ Отменено.")
        return
    if not message.document:
        await message.answer("Отправь файл (.json или .txt) как документ.")
        return
    fname = (message.document.file_name or "").lower()
    if not (fname.endswith('.json') or fname.endswith('.txt')):
        await message.answer("Нужен .json или .txt файл.")
        return
    if message.document.file_size and message.document.file_size > 5 * 1024 * 1024:
        await message.answer("Файл слишком большой (макс 5 МБ).")
        return

    try:
        file = await message.bot.get_file(message.document.file_id)
        bio = await message.bot.download_file(file.file_path)
        content = bio.read()
    except Exception as e:
        await message.answer(f"Не смог скачать файл: {e}")
        return

    from services import test_export_service
    if fname.endswith('.json'):
        test_id, msg = test_export_service.import_test_from_json_bytes(
            content, message.from_user.id)
    else:
        # txt-формат со звёздочкой
        title = fname.replace('.txt', '').replace('_', ' ')[:100]
        test_id, msg = test_export_service.import_test_from_star_text(
            content.decode('utf-8', errors='replace'),
            message.from_user.id,
            title=title)

    await state.clear()
    await message.answer(msg)
    if test_id:
        await _show_test_admin_card(message.bot, message.chat.id, test_id)



class DeleteTestStates(StatesGroup):
    waiting_password = State()


DELETE_PASSWORD = "qwerty10"


@router.callback_query(F.data.startswith("admdel:"), IsAdmin())
async def cb_admdel(call: CallbackQuery, state: FSMContext, user: dict):
    lang = user.get('language') or 'ru'
    try:
        tid = int(call.data.split(":")[1])
    except (ValueError, IndexError):
        await call.answer()
        return
    test = db.fetchone("SELECT title FROM tests WHERE id=?", (tid,))
    tname = test['title'] if test else '—'
    await state.set_state(DeleteTestStates.waiting_password)
    await state.update_data(del_test_id=tid)
    await call.message.answer(
        f"🔒 <b>Удаление теста «{tname}»</b>\n\n"
        f"Переместить объект в корзину? Вы сможете восстановить его в течение 48 часов.\n\n"
        f"Введи пароль для подтверждения удаления:\n\n"
        f"/cancel — отмена",
        parse_mode="HTML")
    await call.answer()


@router.message(DeleteTestStates.waiting_password, IsAdmin())
async def msg_delete_password(message: Message, state: FSMContext, user: dict):
    lang = user.get('language') or 'ru'
    if message.text and message.text.startswith('/cancel'):
        await state.clear()
        await message.answer("❌ Удаление отменено.")
        return
    entered = (message.text or '').strip()
    data = await state.get_data()
    tid = data.get('del_test_id')
    if entered != DELETE_PASSWORD:
        await message.answer(
            "❌ Неверный пароль. Тест НЕ удалён.\n"
            "Попробуй ещё раз или /cancel для отмены.")
        return
    await state.clear()
    if not tid:
        await message.answer("⚠️ Тест не найден.")
        return
    # Получаем название до удаления для лога
    test_del = db.fetchone("SELECT title FROM tests WHERE id=?", (tid,))
    tname_del = test_del['title'] if test_del else '—'
    from services import trash as _trash
    if not _trash.can_delete(message.from_user.id):
        await message.answer("У вас нет права удалять материалы.")
        return
    await asyncio.to_thread(_trash.trash_test, tid, message.from_user.id, "bot")
    await message.answer("🗑 " + _trash.MOVED_MSG)
    try:
        from services import admin_log_service as _als
        await _als.log_test_deleted(
            message.bot, user.get('tg_id') or message.from_user.id,
            tname_del, tid)
    except Exception:
        pass


# =================================
# Импорт вопросов текстом
# =================================

@router.callback_query(F.data.startswith("admimport_text:"), IsAdmin())
async def cb_import_text(call: CallbackQuery, state: FSMContext, user: dict):
    lang = user.get('language') or 'ru'
    try:
        tid = int(call.data.split(":")[1])
    except (ValueError, IndexError):
        await call.answer()
        return
    await state.set_state(TextImportStates.waiting_questions)
    await state.update_data(import_test_id=tid)
    await call.message.answer(t("import_text_instruction", lang),
                              reply_markup=import_done_kb(lang))
    await call.answer()


@router.callback_query(F.data == "adm:import_text", MinLevel(2))
async def cb_import_text_root(call: CallbackQuery, user: dict):
    """Без выбранного теста — попросить выбрать тест."""
    lang = user.get('language') or 'ru'
    rows = db.fetchall(
        "SELECT * FROM tests WHERE (created_by=? OR ?=1) AND COALESCE(status,'')<>'system' "
        "ORDER BY id DESC LIMIT 30",
        (user['id'], 1))
    if not rows:
        await call.answer(t("no_admin_tests", lang), show_alert=True)
        return
    kb = InlineKeyboardBuilder()
    for r in rows:
        kb.button(text=f"{r['id']}. {r['title'][:40]}",
                  callback_data=f"admimport_text:{r['id']}")
    kb.button(text=t("btn_back", lang), callback_data="m:admin")
    kb.adjust(1)
    await call.message.answer("Выберите тест для импорта:", reply_markup=kb.as_markup())
    await call.answer()


@router.message(TextImportStates.waiting_questions, IsAdmin())
async def msg_import_text(message: Message, state: FSMContext, user: dict):
    """Накапливает текст. Сохранение — по кнопке «Сохранить»."""
    lang = user.get('language') or 'ru'
    data = await state.get_data()
    tid = data.get('import_test_id')
    if not tid:
        await state.clear()
        await message.answer(t("error_generic", lang))
        return
    raw = message.text or message.caption or ""
    if not raw.strip():
        return
    buf = data.get('text_buffer', '')
    if buf:
        buf += "\n\n" + raw
    else:
        buf = raw
    await state.update_data(text_buffer=buf)
    # Считаем приблизительно вопросы (по пустым строкам)
    chunks = [c for c in buf.split("\n\n") if c.strip()]
    await message.answer(
        f"📥 В буфере: <b>{len(chunks)}</b> вопросов.\n"
        f"Можете слать ещё. Когда закончите — нажмите «✅ Сохранить».",
        reply_markup=import_done_kb(lang)
    )


@router.callback_query(F.data == "import:done", TextImportStates.waiting_questions, IsAdmin())
async def cb_import_text_done(call: CallbackQuery, state: FSMContext, user: dict):
    """Финальное сохранение текстового импорта."""
    lang = user.get('language') or 'ru'
    data = await state.get_data()
    tid = data.get('import_test_id')
    buf = data.get('text_buffer', '')
    if not tid or not buf.strip():
        await state.clear()
        await call.message.answer("Нечего сохранять.", reply_markup=admin_menu_kb(lang, user.get('tg_id')))
        await call.answer()
        return
    added, errors = text_import_service.import_text_questions(tid, buf)
    err_text = "\n".join(errors[:10]) if errors else "—"
    await call.message.answer(
        t("import_report", lang, added=added, errors=err_text)
    )
    await state.clear()
    await call.message.answer(t("admin_menu", lang), reply_markup=admin_menu_kb(lang, user.get('tg_id')))
    await call.answer()


@router.callback_query(F.data == "import:done", IsAdmin())
async def cb_import_done(call: CallbackQuery, state: FSMContext, user: dict):
    """Общий fallback — если нажали кнопку без активного импорта."""
    lang = user.get('language') or 'ru'
    await state.clear()
    await call.message.answer(t("admin_menu", lang), reply_markup=admin_menu_kb(lang, user.get('tg_id')))
    await call.answer()


# =================================
# Импорт QuizPoll (v79): временный буфер, сохранение только по кнопке
# =================================
# Сценарий: 📥 Импорт QuizPoll → куда сохранить (раздел → раздел сайта → тема/тест,
# или новый тест) → шлём QuizPoll по одному → буфер (строка на админа в базе)
# → просмотр/удаление → «✅ Сохранить» → вопросы записываются в тест.

QP_PAGE = 10


def _qp_main_kb(n: int) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text=f"✅ Сохранить все ({n})" if n else "✅ Сохранить", callback_data="qp:save")
    kb.button(text="👁 Просмотреть", callback_data="qp:view:0")
    kb.button(text="↩️ Удалить последний", callback_data="qp:dellast")
    kb.button(text="🗑 Очистить", callback_data="qp:clear")
    kb.button(text="📍 Изменить место", callback_data="qp:target")
    kb.button(text="❌ Отмена", callback_data="qp:cancel")
    kb.adjust(2, 2, 2)
    return kb.as_markup()


def _qp_intro(target: dict, n: int) -> str:
    head = (f"📥 <b>Импорт QuizPoll</b>\nКуда: <b>{utils.escape_html(quiz_importer.target_label(target))}</b>\n\n"
            "Отправляйте QuizPoll-вопросы по одному (викторина с отмеченным правильным ответом).\n"
            "Несколько правильных ответов: поставьте <b>*</b> в конце каждого правильного варианта "
            "(например «Париж *»). Звёздочки уберутся, вопрос станет многовариантным. "
            "Со звёздочками подойдёт и обычный опрос.\n"
            "Все полученные вопросы будут временно сохранены — в тест они попадут "
            "только после кнопки «✅ Сохранить».")
    if n:
        head += f"\n\nВо временном списке уже: <b>{n}</b>"
    return head


async def _qp_status(bot: Bot, chat_id: int, state: FSMContext, text: str, kb=None):
    """Строка состояния импорта. Прошлую убираем, чтобы кнопки были под последним сообщением."""
    data = await state.get_data()
    old = data.get("qp_status_mid")
    if old:
        try:
            await bot.delete_message(chat_id, old)
        except Exception:
            pass
    try:
        m = await bot.send_message(chat_id, text, reply_markup=kb, parse_mode="HTML")
        await state.update_data(qp_status_mid=m.message_id)
    except Exception as e:
        log.warning("импорт QuizPoll: статус: %s", e)


async def _qp_begin(bot: Bot, chat_id: int, tg_id: int, state: FSMContext, target: dict):
    """Место выбрано — переходим к приёму вопросов (буфер сохраняется, если был)."""
    buf = quiz_importer.buffer_get(tg_id) or {"items": []}
    quiz_importer.buffer_set(tg_id, target, buf["items"])
    await state.set_state(PollImportStates.waiting_polls)
    await _qp_status(bot, chat_id, state, _qp_intro(target, len(buf["items"])), _qp_main_kb(len(buf["items"])))


async def _qp_choose_cat(obj, state: FSMContext, page: int = 0):
    """Шаг «куда сохранить»: раздел бота (= предмет) или без раздела."""
    cats = quiz_importer.categories_with_counts()
    pages = max(1, (len(cats) + QP_PAGE - 1) // QP_PAGE)
    page = max(0, min(page, pages - 1))
    kb = InlineKeyboardBuilder()
    for c in cats[page * QP_PAGE:(page + 1) * QP_PAGE]:
        kb.row(InlineKeyboardButton(text=f"{c.get('emoji') or '📚'} {c['name'][:36]} ({c['n']})",
                                    callback_data=f"qp:cat:{c['id']}:0"))
    if pages > 1:
        nav = []
        if page > 0:
            nav.append(InlineKeyboardButton(text="⬅️", callback_data=f"qp:cats:{page - 1}"))
        nav.append(InlineKeyboardButton(text=f"{page + 1}/{pages}", callback_data="qp:noop"))
        if page < pages - 1:
            nav.append(InlineKeyboardButton(text="➡️", callback_data=f"qp:cats:{page + 1}"))
        kb.row(*nav)
    kb.row(InlineKeyboardButton(text=f"📭 Без раздела ({quiz_importer.uncategorized_count()})", callback_data="qp:cat:none:0"))
    kb.row(InlineKeyboardButton(text="❌ Отмена", callback_data="qp:cancel"))
    await state.set_state(None)
    text = ("📍 <b>Куда сохранить вопросы?</b>\n\nВыберите предмет (раздел), затем раздел сайта и тему или тест. "
            "Можно и без раздела — сразу тест.")
    if isinstance(obj, CallbackQuery):
        try:
            await obj.message.edit_text(text, reply_markup=kb.as_markup(), parse_mode="HTML")
        except Exception as e:
            if "not modified" not in str(e):
                await obj.message.answer(text, reply_markup=kb.as_markup(), parse_mode="HTML")
        await obj.answer()
    else:
        await obj.answer(text, reply_markup=kb.as_markup(), parse_mode="HTML")


def _qp_cat_name(arg: str) -> str:
    if arg == "none":
        return "📭 Без раздела"
    c = db.fetchone("SELECT * FROM test_categories WHERE id=?", (int(arg),))
    return f"{(c or {}).get('emoji') or '📚'} {(c or {}).get('name') or ''}"


async def _qp_show_cat(call: CallbackQuery, arg: str, page: int):
    """Внутри предмета: разделы сайта (если есть) и тесты."""
    cat_id = None if arg == "none" else int(arg)
    sections = quiz_importer.category_sections(cat_id)
    tests = quiz_importer.category_tests(cat_id)
    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(text="➕ Новый тест здесь", callback_data=f"qp:new:{arg}"))
    if sections and page == 0:
        for s in sections[:20]:
            kb.row(InlineKeyboardButton(text=f"📂 {s['title'][:34]} ({s['n']})", callback_data=f"qp:sec:{s['id']}:0"))
    pages = max(1, (len(tests) + QP_PAGE - 1) // QP_PAGE)
    page = max(0, min(page, pages - 1))
    for t in tests[page * QP_PAGE:(page + 1) * QP_PAGE]:
        kb.row(InlineKeyboardButton(text=f"📝 {t['title'][:34]} ({t['n']} в.)", callback_data=f"qp:t:{t['test_id']}"))
    if pages > 1:
        nav = []
        if page > 0:
            nav.append(InlineKeyboardButton(text="⬅️", callback_data=f"qp:cat:{arg}:{page - 1}"))
        nav.append(InlineKeyboardButton(text=f"{page + 1}/{pages}", callback_data="qp:noop"))
        if page < pages - 1:
            nav.append(InlineKeyboardButton(text="➡️", callback_data=f"qp:cat:{arg}:{page + 1}"))
        kb.row(*nav)
    kb.row(InlineKeyboardButton(text="↩️ К предметам", callback_data="qp:cats:0"))
    text = (f"📍 <b>{utils.escape_html(_qp_cat_name(arg))}</b>\n\n"
            + ("📂 Разделы сайта — внутри темы с тестами.\n" if sections else "")
            + f"📝 Тесты предмета: {len(tests)}" + (f" · страница {page + 1}/{pages}" if pages > 1 else "")
            + "\n\nВыберите тест, куда добавить вопросы, или создайте новый.")
    try:
        await call.message.edit_text(text, reply_markup=kb.as_markup(), parse_mode="HTML")
    except Exception:
        await call.message.answer(text, reply_markup=kb.as_markup(), parse_mode="HTML")
    await call.answer()


async def _qp_show_section(call: CallbackQuery, section_id: int, page: int):
    sec = db.fetchone("SELECT sec.*, sub.title AS subject_title, sub.bot_category_id AS cat FROM sections sec "
                      "JOIN subjects sub ON sub.id=sec.subject_id WHERE sec.id=?", (section_id,))
    if not sec:
        await call.answer("Раздел не найден.", show_alert=True)
        return
    tests = quiz_importer.section_tests(section_id)
    pages = max(1, (len(tests) + QP_PAGE - 1) // QP_PAGE)
    page = max(0, min(page, pages - 1))
    kb = InlineKeyboardBuilder()
    for t in tests[page * QP_PAGE:(page + 1) * QP_PAGE]:
        lock = "🔒 " if (t.get("lesson_status") or "open") != "open" else ""
        kb.row(InlineKeyboardButton(text=f"{lock}{t['lesson_title'][:32]} ({t['n']} в.)", callback_data=f"qp:t:{t['test_id']}"))
    if pages > 1:
        nav = []
        if page > 0:
            nav.append(InlineKeyboardButton(text="⬅️", callback_data=f"qp:sec:{section_id}:{page - 1}"))
        nav.append(InlineKeyboardButton(text=f"{page + 1}/{pages}", callback_data="qp:noop"))
        if page < pages - 1:
            nav.append(InlineKeyboardButton(text="➡️", callback_data=f"qp:sec:{section_id}:{page + 1}"))
        kb.row(*nav)
    kb.row(InlineKeyboardButton(text="↩️ Назад", callback_data=f"qp:cat:{sec['cat'] or 'none'}:0"))
    text = (f"📍 <b>{utils.escape_html(sec['subject_title'])} → {utils.escape_html(sec['title'])}</b>\n\n"
            f"Темы с тестами: {len(tests)}. Выберите тему — вопросы добавятся в её тест.")
    try:
        await call.message.edit_text(text, reply_markup=kb.as_markup(), parse_mode="HTML")
    except Exception:
        await call.message.answer(text, reply_markup=kb.as_markup(), parse_mode="HTML")
    await call.answer()


@router.callback_query(F.data == "adm:import_poll", IsAdmin())
async def cb_import_poll_root(call: CallbackQuery, state: FSMContext, user: dict):
    """Точка входа из админ-меню. Незаконченный буфер — предлагаем продолжить."""
    buf = quiz_importer.buffer_get(call.from_user.id)
    if buf and buf["items"]:
        kb = InlineKeyboardBuilder()
        kb.button(text=f"▶️ Продолжить ({len(buf['items'])} вопросов)", callback_data="qp:resume")
        kb.button(text="🗑 Очистить и начать заново", callback_data="qp:clear:restart")
        kb.button(text="❌ Отмена", callback_data="qp:cancel")
        kb.adjust(1)
        await call.message.answer(
            f"📥 <b>Импорт QuizPoll</b>\n\nС прошлого раза во временном списке осталось "
            f"<b>{len(buf['items'])}</b> вопросов → {utils.escape_html(quiz_importer.target_label(buf.get('target')))}.\n"
            f"В тест они ещё не записаны.", reply_markup=kb.as_markup(), parse_mode="HTML")
        await call.answer()
        return
    await _qp_choose_cat(call, state)


@router.callback_query(F.data.startswith("admimport_poll:"), IsAdmin())
async def cb_import_poll(call: CallbackQuery, state: FSMContext, user: dict):
    """Точка входа с карточки теста: место уже известно."""
    try:
        tid = int(call.data.split(":")[1])
    except (ValueError, IndexError):
        await call.answer()
        return
    target = quiz_importer.test_target(tid)
    if not target:
        await call.answer("Тест не найден.", show_alert=True)
        return
    buf = quiz_importer.buffer_get(call.from_user.id)
    if buf and buf["items"] and (buf.get("target") or {}).get("test_id") != tid:
        kb = InlineKeyboardBuilder()
        kb.button(text=f"📍 Перенести {len(buf['items'])} вопросов сюда", callback_data=f"qp:t:{tid}")
        kb.button(text="▶️ Продолжить прежний импорт", callback_data="qp:resume")
        kb.button(text="🗑 Очистить и начать сюда", callback_data=f"qp:clearto:{tid}")
        kb.adjust(1)
        await call.message.answer(
            f"📥 Во временном списке уже <b>{len(buf['items'])}</b> вопросов → "
            f"{utils.escape_html(quiz_importer.target_label(buf.get('target')))}. Что с ними делать?",
            reply_markup=kb.as_markup(), parse_mode="HTML")
        await call.answer()
        return
    await _qp_begin(call.bot, call.message.chat.id, call.from_user.id, state, target)
    await call.answer()


@router.callback_query(F.data.startswith("qp:"), IsAdmin())
async def cb_qp(call: CallbackQuery, state: FSMContext, user: dict):
    parts = call.data.split(":")
    act = parts[1] if len(parts) > 1 else ""
    tg = call.from_user.id
    chat_id = call.message.chat.id
    lang = user.get('language') or 'ru'
    buf = quiz_importer.buffer_get(tg) or {"target": None, "items": []}
    items = buf["items"]

    if act == "noop":
        await call.answer()
        return
    if act == "cats":
        await _qp_choose_cat(call, state, int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0)
        return
    if act == "target":
        await _qp_choose_cat(call, state)
        return
    if act == "cat":
        await _qp_show_cat(call, parts[2], int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0)
        return
    if act == "sec":
        await _qp_show_section(call, int(parts[2]), int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0)
        return
    if act == "t":
        target = quiz_importer.test_target(int(parts[2]))
        if not target:
            await call.answer("Тест не найден.", show_alert=True)
            return
        await _qp_begin(call.bot, chat_id, tg, state, target)
        await call.answer()
        return
    if act == "new":
        cat = None if parts[2] == "none" else int(parts[2])
        await state.set_state(PollImportStates.waiting_title)
        await state.update_data(qp_new_cat=cat)
        await call.message.answer(
            f"➕ <b>Новый тест</b> в «{utils.escape_html(_qp_cat_name(parts[2]))}»\n\n"
            "Введите название теста. Сам тест появится только вместе с вопросами — "
            "когда нажмёте «✅ Сохранить». Или /cancel.", parse_mode="HTML")
        await call.answer()
        return
    if act == "lang":
        data = await state.get_data()
        title = data.get("qp_new_title")
        if not title:
            await call.answer("Сначала введите название.", show_alert=True)
            return
        cat = data.get("qp_new_cat")
        cat_name = _qp_cat_name(str(cat) if cat else "none")
        target = {"test_id": None, "new_title": title, "category_id": cat, "language": parts[2] if parts[2] in ("ru", "kz") else "ru",
                  "label": f"{cat_name} → «{title}» (новый тест)"}
        await _qp_begin(call.bot, chat_id, tg, state, target)
        await call.answer()
        return
    if act == "resume":
        if not buf.get("target"):
            await _qp_choose_cat(call, state)
            return
        await _qp_begin(call.bot, chat_id, tg, state, buf["target"])
        await call.answer()
        return
    if act == "clearto":
        target = quiz_importer.test_target(int(parts[2]))
        if not target:
            await call.answer("Тест не найден.", show_alert=True)
            return
        quiz_importer.buffer_set(tg, target, [])
        await _qp_begin(call.bot, chat_id, tg, state, target)
        await call.answer("🗑 Список очищен")
        return
    if act == "back":
        if not buf.get("target"):
            await _qp_choose_cat(call, state)
            return
        await state.set_state(PollImportStates.waiting_polls)
        await _qp_status(call.bot, chat_id, state, _qp_intro(buf["target"], len(items)), _qp_main_kb(len(items)))
        await call.answer()
        return
    if act == "clear":
        sub = parts[2] if len(parts) > 2 else ""
        if sub in ("yes", "restart"):
            quiz_importer.buffer_set(tg, buf.get("target"), [])
            if sub == "restart" or not buf.get("target"):
                await call.answer("🗑 Список очищен")
                await _qp_choose_cat(call, state)
                return
            await state.set_state(PollImportStates.waiting_polls)
            await _qp_status(call.bot, chat_id, state, "🗑 Временный список очищен. В тест ничего не записано — "
                                                       "можно отправлять вопросы заново.\n\n" + _qp_intro(buf["target"], 0),
                             _qp_main_kb(0))
            await call.answer()
            return
        if not items:
            await call.answer("Временный список и так пуст.", show_alert=True)
            return
        kb = InlineKeyboardBuilder()
        kb.button(text="Да, очистить", callback_data="qp:clear:yes")
        kb.button(text="Назад", callback_data="qp:back")
        kb.adjust(2)
        await call.message.answer(f"Удалить все <b>{len(items)}</b> временно добавленных вопросов?",
                                  reply_markup=kb.as_markup(), parse_mode="HTML")
        await call.answer()
        return
    if act == "cancel":
        quiz_importer.buffer_clear(tg)
        await state.clear()
        try:
            await call.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        await call.message.answer("❌ Импорт отменён. Временные вопросы удалены, в базе тестов ничего не изменилось.",
                                  reply_markup=admin_menu_kb(lang, user.get('tg_id')))
        await call.answer()
        return
    if act == "dellast":
        if not items:
            await call.answer("Временный список пуст.", show_alert=True)
            return
        last = items.pop()
        quiz_importer.buffer_set(tg, buf.get("target"), items)
        await state.set_state(PollImportStates.waiting_polls)
        await _qp_status(call.bot, chat_id, state,
                         f"↩️ Удалён последний вопрос: «{utils.escape_html(last['question'][:80])}»\n"
                         f"В буфере осталось: <b>{len(items)}</b>", _qp_main_kb(len(items)))
        await call.answer()
        return
    if act == "del":
        idx = int(parts[2]); page = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
        tag = parts[4] if len(parts) > 4 else ""
        if 0 <= idx < len(items) and quiz_importer.item_tag(items[idx]) == tag:
            gone = items.pop(idx)
            quiz_importer.buffer_set(tg, buf.get("target"), items)
            await call.answer(f"🗑 Удалён вопрос {idx + 1}: {gone['question'][:60]}", show_alert=True)
        else:
            # Кнопка со старого экрана: список с тех пор изменился — ничего не удаляем
            await call.answer("Список изменился — вот актуальный. Нажмите 🗑 ещё раз.", show_alert=True)
        await _qp_view(call, tg, page)
        return
    if act == "view":
        await _qp_view(call, tg, int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0)
        return
    if act == "dup":
        data = await state.get_data()
        pending = data.get("qp_pending")
        await state.update_data(qp_pending=None)
        await state.set_state(PollImportStates.waiting_polls)
        if parts[2] == "add" and pending:
            items.append(pending)
            quiz_importer.buffer_set(tg, buf.get("target"), items)
            await _qp_status(call.bot, chat_id, state, f"✅ Вопрос добавлен во временный список (как дубликат)\n"
                                                       f"Всего вопросов: <b>{len(items)}</b>", _qp_main_kb(len(items)))
        else:
            await _qp_status(call.bot, chat_id, state, f"⏭ Вопрос пропущен.\nВсего вопросов: <b>{len(items)}</b>",
                             _qp_main_kb(len(items)))
        await call.answer()
        return
    if act == "save":
        if not items:
            await call.answer("Временный список пуст. Сначала отправьте QuizPoll-вопросы.", show_alert=True)
            return
        if not buf.get("target"):
            await call.answer("Сначала выберите, куда сохранить.", show_alert=True)
            await _qp_choose_cat(call, state)
            return
        res = await asyncio.to_thread(quiz_importer.commit_buffer, tg, user["id"])
        if not res.get("ok"):
            msg = {"empty": "Временный список пуст. Сначала отправьте QuizPoll-вопросы.",
                   "test_missing": "Тест, куда сохраняли, удалён — выберите другое место.",
                   "no_target": "Сначала выберите, куда сохранить."}.get(res.get("error"), "Не получилось сохранить.")
            await call.answer(msg, show_alert=True)
            if res.get("error") in ("test_missing", "no_target"):
                await _qp_choose_cat(call, state)
            return
        await state.clear()
        try:
            await call.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        await call.message.answer(
            f"✅ <b>Импорт завершён</b>\n\nСохранено вопросов: <b>{res['saved']}</b>\n"
            f"Тест: «{utils.escape_html(res['title'])}» (ID {res['test_id']})"
            + ("\n🆕 Тест создан." if res.get("created") else ""), parse_mode="HTML")
        await _show_test_admin_card(call.bot, chat_id, res["test_id"], lang)
        try:
            from services import admin_log_service as _als
            total_q = db.fetchone("SELECT COUNT(*) AS c FROM questions WHERE test_id=?", (res["test_id"],))['c']
            await _als.log_action(call.bot, tg, "Импорт QuizPoll",
                                  f"➕ Добавлено: {res['saved']} (всего в тесте: {total_q})\n🆔 Тест ID: {res['test_id']}")
            if res.get("created"):
                await _als.log_test_created(call.bot, tg, res["test_id"])
        except Exception:
            pass
        await call.answer("✅ Сохранено")
        return
    await call.answer()


async def _qp_view(call: CallbackQuery, tg: int, page: int):
    buf = quiz_importer.buffer_get(tg) or {"target": None, "items": []}
    items = buf["items"]
    if not items:
        kb = InlineKeyboardBuilder(); kb.button(text="↩️ К импорту", callback_data="qp:back")
        try:
            await call.message.edit_text("👁 Временный список пуст.", reply_markup=kb.as_markup())
        except Exception:
            await call.message.answer("👁 Временный список пуст.", reply_markup=kb.as_markup())
        await call.answer()
        return
    pages = max(1, (len(items) + QP_PAGE - 1) // QP_PAGE)
    page = max(0, min(page, pages - 1))
    lines = [f"👁 <b>Импорт QuizPoll</b> → {utils.escape_html(quiz_importer.target_label(buf.get('target')))}", ""]
    start = page * QP_PAGE
    for i, it in enumerate(items[start:start + QP_PAGE], start + 1):
        opts = it.get("options") or []
        ca = quiz_importer.item_correct(it)
        corr = "; ".join(opts[k][:50] for k in ca) if ca else "?"
        many = f" (правильных: {len(ca)})" if len(ca) > 1 else ""
        lines.append(f"{i}. {utils.escape_html(it['question'][:90])}\n    ✅ {utils.escape_html(corr[:120])}{many} · вариантов: {len(opts)}")
    lines += ["", f"Всего: <b>{len(items)}</b>" + (f" · страница {page + 1}/{pages}" if pages > 1 else ""),
              "Кнопка 🗑 N удаляет вопрос N из списка."]
    kb = InlineKeyboardBuilder()
    row = [InlineKeyboardButton(text=f"🗑 {i}", callback_data=f"qp:del:{i - 1}:{page}:{quiz_importer.item_tag(items[i - 1])}")
           for i in range(start + 1, min(start + QP_PAGE, len(items)) + 1)]
    for k in range(0, len(row), 5):
        kb.row(*row[k:k + 5])
    if pages > 1:
        nav = []
        if page > 0:
            nav.append(InlineKeyboardButton(text="⬅️ Назад", callback_data=f"qp:view:{page - 1}"))
        nav.append(InlineKeyboardButton(text=f"{page + 1}/{pages}", callback_data="qp:noop"))
        if page < pages - 1:
            nav.append(InlineKeyboardButton(text="Далее ➡️", callback_data=f"qp:view:{page + 1}"))
        kb.row(*nav)
    kb.row(InlineKeyboardButton(text="✅ Сохранить все", callback_data="qp:save"),
           InlineKeyboardButton(text="↩️ К импорту", callback_data="qp:back"))
    text = "\n".join(lines)
    try:
        await call.message.edit_text(text, reply_markup=kb.as_markup(), parse_mode="HTML")
    except Exception as e:
        if "not modified" not in str(e):
            await call.message.answer(text, reply_markup=kb.as_markup(), parse_mode="HTML")
    await call.answer()


@router.message(PollImportStates.waiting_title, IsAdmin())
async def msg_qp_title(message: Message, state: FSMContext, user: dict):
    if message.text and message.text.startswith('/cancel'):
        await state.set_state(None)
        await message.answer("❌ Отменено.")
        return
    title = (message.text or "").strip()
    if not title:
        await message.answer("Введите название теста текстом.")
        return
    await state.update_data(qp_new_title=title[:200])
    kb = InlineKeyboardBuilder()
    kb.button(text="🇷🇺 Русский", callback_data="qp:lang:ru")
    kb.button(text="🇰🇿 Қазақша", callback_data="qp:lang:kz")
    kb.adjust(2)
    await message.answer(f"Язык теста «{utils.escape_html(title[:200])}»?", reply_markup=kb.as_markup(), parse_mode="HTML")


async def _qp_accept_poll(message: Message, state: FSMContext, tg: int):
    """Принять QuizPoll в буфер (проверки, дубликаты) и показать счётчик."""
    buf = quiz_importer.buffer_get(tg) or {"target": None, "items": []}
    items = buf["items"]
    if (await state.get_data()).get("qp_pending"):
        await state.update_data(qp_pending=None)      # на вопрос про дубликат не ответили — он пропущен
    item, err = quiz_importer.poll_to_item(message.poll)
    if err:
        text = {
            "not_quiz": "⚠️ Это обычный опрос, а не викторина (QuizPoll). Вопрос не был добавлен.\n"
                        "Создайте опрос в режиме «Викторина» и отметьте правильный ответ "
                        "или поставьте * в конце правильных вариантов (можно у нескольких).",
            "no_question": "⚠️ В этом QuizPoll нет текста вопроса. Вопрос не был добавлен.",
            "no_options": "⚠️ В этом QuizPoll меньше двух вариантов ответа. Вопрос не был добавлен.",
            "no_correct": "⚠️ Не удалось определить правильный ответ в этом QuizPoll.\nВопрос не был добавлен.\n\n"
                          "Так бывает у пересланных викторин: Telegram не передаёт правильный ответ. "
                          "Создайте викторину заново прямо в этом чате.",
        }.get(err, "⚠️ Это не QuizPoll. Вопрос не был добавлен.")
        await _qp_status(message.bot, message.chat.id, state,
                         text + f"\n\nВо временном списке: <b>{len(items)}</b>", _qp_main_kb(len(items)))
        return
    dup = quiz_importer.find_duplicate(items, item)
    if dup >= 0:
        await state.update_data(qp_pending=item)
        kb = InlineKeyboardBuilder()
        kb.button(text="Добавить всё равно", callback_data="qp:dup:add")
        kb.button(text="Пропустить", callback_data="qp:dup:skip")
        kb.adjust(2)
        await _qp_status(message.bot, message.chat.id, state,
                         f"⚠️ Такой вопрос уже есть во временном списке (№{dup + 1}):\n"
                         f"«{utils.escape_html(item['question'][:100])}»", kb.as_markup())
        return
    items.append(item)
    quiz_importer.buffer_set(tg, buf.get("target"), items)
    nc = len(quiz_importer.item_correct(item))
    many = f"\n☑️ Несколько правильных ответов: <b>{nc}</b>" if nc > 1 else ""
    await _qp_status(message.bot, message.chat.id, state,
                     f"✅ Вопрос добавлен во временный список{many}\nВсего вопросов: <b>{len(items)}</b>",
                     _qp_main_kb(len(items)))


@router.message(PollImportStates.waiting_polls, IsAdmin())
async def msg_import_poll(message: Message, state: FSMContext, user: dict):
    """Режим импорта: любой QuizPoll — в буфер; текст — подсказка."""
    tg = message.from_user.id
    if message.poll is not None:
        await _qp_accept_poll(message, state, tg)
        return
    if message.text and message.text.startswith('/cancel'):
        quiz_importer.buffer_clear(tg)
        await state.clear()
        await message.answer("❌ Импорт отменён. Временные вопросы удалены, в базе тестов ничего не изменилось.",
                             reply_markup=admin_menu_kb(user.get('language') or 'ru', user.get('tg_id')))
        return
    buf = quiz_importer.buffer_get(tg) or {"target": None, "items": []}
    n = len(buf["items"])
    await _qp_status(message.bot, message.chat.id, state,
                     f"📥 Идёт импорт QuizPoll → {utils.escape_html(quiz_importer.target_label(buf.get('target')))}.\n"
                     f"Во временном списке: <b>{n}</b>.\n\nОтправьте QuizPoll-вопрос (викторину) или нажмите кнопку.",
                     _qp_main_kb(n))


@router.message(F.poll, F.chat.type == "private", IsAdmin())
async def msg_poll_outside_import(message: Message, state: FSMContext, user: dict):
    """QuizPoll пришёл вне режима импорта (например, бот перезапустился):
    незаконченный импорт продолжаем, иначе подсказываем, где он включается."""
    tg = message.from_user.id
    buf = quiz_importer.buffer_get(tg)
    if buf and buf.get("target"):
        await state.set_state(PollImportStates.waiting_polls)
        await _qp_accept_poll(message, state, tg)
        return
    kb = InlineKeyboardBuilder()
    kb.button(text="📥 Импорт QuizPoll", callback_data="adm:import_poll")
    await message.answer("Чтобы добавить этот вопрос в тест, сначала включите «📥 Импорт QuizPoll» и выберите, "
                         "куда сохранять. Потом отправьте викторину ещё раз.", reply_markup=kb.as_markup())


# =================================
# Черновики (Quiz Poll без correct_option_id)
# =================================

@router.callback_query(F.data.startswith("admdrafts:"), IsAdmin())
async def cb_drafts(call: CallbackQuery, user: dict):
    lang = user.get('language') or 'ru'
    try:
        tid = int(call.data.split(":")[1])
    except (ValueError, IndexError):
        await call.answer()
        return
    drafts = quiz_importer.list_drafts(tid)
    if not drafts:
        await call.message.answer(t("drafts_empty", lang),
                                  reply_markup=back_kb(lang, f"admtest:{tid}"))
        await call.answer()
        return
    kb = InlineKeyboardBuilder()
    for d in drafts[:20]:
        kb.button(text=f"#{d['id']}: {d['question_text'][:40]}",
                  callback_data=f"draft:{d['id']}")
    kb.button(text=t("btn_back", lang), callback_data=f"admtest:{tid}")
    kb.adjust(1)
    await call.message.answer(t("drafts_list", lang), reply_markup=kb.as_markup())
    await call.answer()


@router.callback_query(F.data.startswith("draft:"), IsAdmin())
async def cb_draft(call: CallbackQuery, state: FSMContext, user: dict):
    lang = user.get('language') or 'ru'
    try:
        draft_id = int(call.data.split(":")[1])
    except (ValueError, IndexError):
        await call.answer()
        return
    draft = quiz_importer.get_draft(draft_id)
    if not draft:
        await call.answer(t("error_generic", lang), show_alert=True)
        return
    opts = json.loads(draft['raw_options'])
    qtext = (f"{draft['question_text']}\n\n" +
             "\n".join(f"{chr(ord('A')+i)}) {o}" for i, o in enumerate(opts)))
    await call.message.answer(
        t("draft_choose_correct", lang, q=utils.escape_html(qtext)),
        reply_markup=draft_fix_kb(draft_id, len(opts))
    )
    await call.answer()


@router.callback_query(F.data.startswith("draftpick:"), IsAdmin())
async def cb_draft_pick(call: CallbackQuery, user: dict):
    """draftpick:{draft_id}:{index}"""
    lang = user.get('language') or 'ru'
    parts = call.data.split(":")
    if len(parts) != 3:
        await call.answer()
        return
    try:
        draft_id = int(parts[1])
        idx = int(parts[2])
    except ValueError:
        await call.answer()
        return
    quiz_importer.finalize_draft(draft_id, idx)
    await call.answer(t("draft_saved", lang), show_alert=True)
    try:
        await call.message.delete()
    except Exception:
        pass


@router.callback_query(F.data.startswith("draftdel:"), IsAdmin())
async def cb_draft_del(call: CallbackQuery, user: dict):
    lang = user.get('language') or 'ru'
    try:
        draft_id = int(call.data.split(":")[1])
    except (ValueError, IndexError):
        await call.answer()
        return
    quiz_importer.delete_draft(draft_id)
    await call.answer(t("draft_deleted", lang), show_alert=True)
    try:
        await call.message.delete()
    except Exception:
        pass


# =================================
# Просмотр вопросов теста
# =================================

@router.callback_query(F.data.startswith("admquestions:"), IsAdmin())
async def cb_admquestions(call: CallbackQuery, user: dict):
    lang = user.get('language') or 'ru'
    try:
        tid = int(call.data.split(":")[1])
    except (ValueError, IndexError):
        await call.answer()
        return
    rows = db.fetchall(
        "SELECT * FROM questions WHERE test_id=? ORDER BY order_num LIMIT 30", (tid,))
    if not rows:
        await call.message.answer("Вопросов нет.", reply_markup=back_kb(lang, f"admtest:{tid}"))
    else:
        lines = []
        for r in rows:
            txt = r['text'][:60]
            lines.append(f"#{r['id']}. {utils.escape_html(txt)}")
        await call.message.answer(
            "<b>Вопросы:</b>\n\n" + "\n".join(lines),
            reply_markup=back_kb(lang, f"admtest:{tid}")
        )
    await call.answer()


# =================================
# Выдача доступа к платному тесту
# =================================

@router.callback_query(F.data == "adm:grant", IsAdmin())
async def cb_grant(call: CallbackQuery, state: FSMContext, user: dict):
    lang = user.get('language') or 'ru'
    await state.set_state(GrantAccessStates.waiting_user)
    await call.message.answer(t("grant_ask_user_id", lang), reply_markup=cancel_kb(lang))
    await call.answer()


@router.message(GrantAccessStates.waiting_user, IsAdmin())
async def s_grant_user(message: Message, state: FSMContext, user: dict):
    lang = user.get('language') or 'ru'
    target = utils.find_user_by_arg(message.text.strip())
    if not target:
        await message.answer(t("grant_user_not_found", lang))
        return
    await state.update_data(grant_user_id=target['id'])
    await state.set_state(GrantAccessStates.waiting_test)
    await message.answer(t("grant_ask_test_id", lang))


@router.message(GrantAccessStates.waiting_test, IsAdmin())
async def s_grant_test(message: Message, state: FSMContext, user: dict):
    lang = user.get('language') or 'ru'
    try:
        tid = int(message.text.strip())
    except ValueError:
        await message.answer(t("error_generic", lang))
        return
    data = await state.get_data()
    uid = data.get('grant_user_id')
    utils.grant_paid_access(uid, granted_by=user['id'], test_id=tid)
    await state.clear()
    await message.answer(t("grant_done", lang), reply_markup=admin_menu_kb(lang, user.get('tg_id')))


# =================================
# Premium
# =================================

@router.callback_query(F.data == "adm:premium", IsOwner())
async def cb_premium(call: CallbackQuery, state: FSMContext, user: dict):
    """Меню Premium-управления."""
    lang = user.get('language') or 'ru'
    from aiogram.utils.keyboard import InlineKeyboardBuilder
    kb = InlineKeyboardBuilder()
    kb.button(text="➕ Выдать Premium", callback_data="adm:premium:grant")
    kb.button(text="📋 Список Premium", callback_data="adm:premium:list")
    kb.button(text="🗑 Удалить Premium", callback_data="adm:premium:revoke")
    kb.button(text="⚙️ Цена и настройки подписки", callback_data="adm:premium_settings")
    kb.button(text="↩️ Назад", callback_data="adm:menu")
    kb.adjust(1)
    await call.message.answer(
        "👑 <b>Управление Premium</b>\n\nВыберите действие:",
        reply_markup=kb.as_markup(),
    )
    await call.answer()


@router.callback_query(F.data == "adm:premium:grant", IsAdmin())
async def cb_premium_grant(call: CallbackQuery, state: FSMContext, user: dict):
    """Начало выдачи Premium."""
    lang = user.get('language') or 'ru'
    await state.set_state(PremiumStates.waiting_user)
    await call.message.answer(t("premium_ask_user", lang), reply_markup=cancel_kb(lang))
    await call.answer()


@router.callback_query(F.data == "adm:premium:list", IsAdmin())
async def cb_premium_list(call: CallbackQuery, user: dict):
    """Список всех Premium-пользователей."""
    from datetime import datetime
    rows = db.fetchall("""
        SELECT p.user_id, p.granted_at, p.expires_at, p.granted_by_admin,
               u.tg_id, u.username, u.first_name
        FROM premium_users p
        JOIN users u ON u.id = p.user_id
        ORDER BY p.granted_at DESC
        LIMIT 100
    """)
    if not rows:
        await call.message.answer(
            "📋 Сейчас нет активных Premium-пользователей.",
            reply_markup=admin_menu_kb(user.get('language') or 'ru', user.get('tg_id')))
        await call.answer()
        return

    now = datetime.utcnow()
    active_lines = []
    expired_lines = []
    # Если utils.py на сервере старее этого файла, общего разбора сроков нет —
    # раньше это молча превращалось в «Статус: ?» у каждого ученика.
    describe = getattr(utils, "describe_deadline", None)
    if describe is None:
        await call.message.answer(
            "⚠️ <b>На сервере устаревший utils.py</b> — сроки Премиума посчитать "
            "нельзя. Замените папку проекта целиком из последнего архива и "
            "перезапустите бота.", parse_mode="HTML")
    for r in rows:
        uname = ("@" + r['username']) if r['username'] else (r['first_name'] or f"id{r['tg_id']}")
        granted = (r['granted_at'] or "")[:10]
        exp = r['expires_at']

        # Статус и оставшиеся дни — то же решение, что у проверки доступа
        d = describe(exp, now) if describe else None
        if d is None:
            status = "♾ бессрочно" if not exp else f"⚠️ {utils.escape_html(str(exp))}"
            days_left_str = "—"
            is_active = not exp
        elif d["forever"]:
            status = "♾ бессрочно"
            days_left_str = "—"
            is_active = True
        elif d["unreadable"]:
            status = (f"⚠️ дата не читается: «{utils.escape_html(str(exp))}» — "
                      f"доступ закрыт, выдайте заново")
            days_left_str = "—"
            is_active = False
        elif d["active"]:
            days_left_str = (f"{d['days_left']} дн." if d["days_left"] > 0
                             else f"{d['hours_left']} ч.")
            status = f"✅ до {d['until']} (Астана)"
            is_active = True
        else:
            status = f"❌ истёк {d['until']} (Астана)"
            days_left_str = "—"
            is_active = False

        # Сколько дней УЖЕ прошло с момента выдачи
        _parse = getattr(utils, "parse_utc_naive", None)
        granted_dt = _parse(r['granted_at']) if _parse else None
        passed_str = f"{(now - granted_dt).days} дн. назад" if granted_dt else "—"

        line = (f"<b>{uname}</b>  (tg_id: <code>{r['tg_id']}</code>)\n"
                f"  📅 Выдано: {granted} ({passed_str})\n"
                f"  ⏳ Осталось: {days_left_str}\n"
                f"  📌 Статус: {status}")
        if is_active:
            active_lines.append(line)
        else:
            expired_lines.append(line)

    parts = []
    if active_lines:
        parts.append(f"✅ <b>Активные ({len(active_lines)}):</b>\n\n" + "\n\n".join(active_lines))
    if expired_lines:
        parts.append(f"\n❌ <b>Истёкшие ({len(expired_lines)}):</b>\n\n" + "\n\n".join(expired_lines))

    # Делим на куски по ~3500 симв, чтобы Telegram не ругался
    full = "\n\n".join(parts) if parts else "Пусто."
    chunks = []
    cur = ""
    for line in full.split("\n\n"):
        if len(cur) + len(line) + 2 > 3500:
            chunks.append(cur)
            cur = line
        else:
            cur = (cur + "\n\n" + line) if cur else line
    if cur:
        chunks.append(cur)

    for chunk in chunks:
        await call.message.answer(chunk, parse_mode="HTML")

    await call.message.answer(
        f"Всего: <b>{len(rows)}</b> | активных: <b>{len(active_lines)}</b> | "
        f"истёкших: <b>{len(expired_lines)}</b>",
        reply_markup=admin_menu_kb(user.get('language') or 'ru', user.get('tg_id')),
    )
    await call.answer()


@router.callback_query(F.data == "adm:premium:revoke", IsAdmin())
async def cb_premium_revoke(call: CallbackQuery, state: FSMContext, user: dict):
    """Удаление Premium."""
    lang = user.get('language') or 'ru'
    await state.set_state(PremiumStates.waiting_revoke_user)
    await call.message.answer(
        "Введите @username или tg_id пользователя, у которого нужно убрать Premium:",
        reply_markup=cancel_kb(lang))
    await call.answer()


@router.message(PremiumStates.waiting_revoke_user, IsAdmin())
async def s_premium_revoke(message: Message, state: FSMContext, user: dict):
    lang = user.get('language') or 'ru'
    target = utils.find_user_by_arg(message.text.strip())
    if not target:
        await message.answer(t("premium_user_not_found", lang))
        return
    info = utils.get_premium_info(target['id'])
    if not info:
        await message.answer(
            f"❗️ У пользователя нет Premium — нечего удалять.",
            reply_markup=admin_menu_kb(lang, user.get('tg_id')))
        await state.clear()
        return
    from services import trash as _trash
    await asyncio.to_thread(_trash.trash_premium, target['id'], message.from_user.id, "bot")
    # Вознаграждение по предметам аннулируется, из рейтинга выбывает сразу
    import asyncio as _aio
    from services import reward_service as _rs
    await _aio.to_thread(_rs.check_user, target['tg_id'])
    uname = ("@" + target['username']) if target.get('username') else f"id{target['tg_id']}"
    await message.answer(
        f"✅ Premium удалён у пользователя <b>{uname}</b>.",
        reply_markup=admin_menu_kb(lang, user.get('tg_id')))
    await state.clear()


@router.message(PremiumStates.waiting_user, IsAdmin())
async def s_premium_user(message: Message, state: FSMContext, user: dict):
    """Шаг 1: ввели юзера для выдачи Premium."""
    lang = user.get('language') or 'ru'
    target = utils.find_user_by_arg(message.text.strip())
    if not target:
        await message.answer(t("premium_user_not_found", lang))
        return
    await state.update_data(premium_user_id=target['id'])

    # Покажем текущий статус
    info = utils.get_premium_info(target['id'])
    uname = ("@" + target['username']) if target.get('username') else f"id{target['tg_id']}"
    status_text = ""
    if info:
        exp = info.get('expires_at')
        from datetime import datetime
        now = datetime.utcnow()
        if not exp:
            status_text = f"⚠️ У <b>{uname}</b> уже есть <b>бессрочный Premium</b>.\nНовое значение перезапишет старое.\n\n"
        else:
            try:
                exp_dt = utils.parse_utc_naive(exp)
                if exp_dt is None:
                    raise ValueError(exp)
                if exp_dt > now:
                    days_left = (exp_dt - now).days
                    status_text = (
                        f"⚠️ У <b>{uname}</b> уже есть Premium до <b>{exp[:10]}</b> "
                        f"(осталось {days_left} дн.).\n"
                        f"Новый срок <b>перезапишет</b> старый (не прибавится к нему).\n\n"
                    )
                else:
                    status_text = f"ℹ️ У {uname} был Premium до {exp[:10]} — истёк. Можно выдать заново.\n\n"
            except Exception:
                pass

    await state.set_state(PremiumStates.waiting_days)
    await message.answer(
        f"{status_text}{t('premium_ask_days', lang)}",
        parse_mode="HTML")


@router.message(PremiumStates.waiting_days, IsAdmin())
async def s_premium_days(message: Message, state: FSMContext, user: dict):
    lang = user.get('language') or 'ru'
    try:
        days = int(message.text.strip())
    except ValueError:
        days = 30
    data = await state.get_data()
    uid = data.get('premium_user_id')
    utils.grant_premium(uid, days, message.from_user.id)
    await state.clear()

    # Информация для админа
    info = utils.get_premium_info(uid)
    target = db.fetchone("SELECT tg_id, username, language FROM users WHERE id=?", (uid,))
    uname = ("@" + target['username']) if target and target['username'] else f"id{target['tg_id'] if target else '?'}"
    if days == 0:
        result_text = f"✅ <b>{uname}</b> получил <b>бессрочный</b> Premium."
        until_str = "бессрочно"
    else:
        exp = info.get('expires_at') if info else None
        until_str = exp[:10] if exp else "—"
        result_text = (f"✅ <b>{uname}</b> получил Premium на <b>{days} дн.</b>\n"
                       f"📅 Действует до: <b>{until_str}</b>")
    await message.answer(result_text, parse_mode="HTML",
                         reply_markup=admin_menu_kb(lang, user.get('tg_id')))

    # ── Уведомление самому пользователю: поздравление, затем инструкция ──
    if target and target.get('tg_id'):
        from services import onboarding_service as _onb
        res = await _onb.notify_manual_grant(message.bot, target['tg_id'], days,
                                             source="admin_bot")
        if not res.get("congrats"):
            await message.answer("⚠️ Premium выдан, но уведомление не дошло: "
                                 "человек ещё не открывал бота или заблокировал его.")
        elif not res.get("instruction"):
            await message.answer("ℹ️ Поздравление ушло; инструкция не отправлена "
                                 "(выключена в настройках или уже уходила только что).")


# =================================
# Блокировка
# =================================

@router.callback_query(F.data == "adm:block", IsOwner())
async def cb_block(call: CallbackQuery, state: FSMContext, user: dict):
    lang = user.get('language') or 'ru'
    await state.set_state(BlockStates.waiting_user)
    await call.message.answer("Введите @username или tg_id для блокировки/разблокировки:",
                              reply_markup=cancel_kb(lang))
    await call.answer()


@router.message(BlockStates.waiting_user, IsAdmin())
async def s_block(message: Message, state: FSMContext, user: dict):
    lang = user.get('language') or 'ru'
    target = utils.find_user_by_arg(message.text.strip())
    if not target:
        await message.answer(t("premium_user_not_found", lang))
        return
    new_state = 0 if target.get('is_blocked') else 1
    utils.set_blocked(target['id'], bool(new_state))
    await state.clear()
    msg = "✅ Заблокирован." if new_state else "✅ Разблокирован."
    await message.answer(msg, reply_markup=admin_menu_kb(lang, user.get('tg_id')))


# =================================
# Каналы (обязательная подписка)
# =================================

@router.callback_query(F.data == "adm:channels", IsOwner())
async def cb_channels(call: CallbackQuery, state: FSMContext, user: dict):
    lang = user.get('language') or 'ru'
    rows = db.fetchall("SELECT * FROM required_channels WHERE is_global=1")
    cat_rows = db.fetchall(
        "SELECT rc.*, tc.name AS cat_name FROM required_channels rc "
        "LEFT JOIN test_categories tc ON tc.id=rc.category_id "
        "WHERE rc.category_id IS NOT NULL")
    lines = ["📢 <b>Обязательные каналы</b>\n"]
    lines.append("<b>Глобальные</b> (для всех тестов):")
    if rows:
        for r in rows:
            lines.append(f"• {r['channel_username']}")
    else:
        lines.append("<i>нет</i>")
    if cat_rows:
        lines.append("\n<b>По разделам:</b>")
        for r in cat_rows:
            lines.append(f"• {r['channel_username']} → {r.get('cat_name') or '?'}")
    text = "\n".join(lines)
    kb = InlineKeyboardBuilder()
    kb.button(text="➕ Добавить глобальный", callback_data="adm:channel_add")
    kb.button(text="➕ Добавить для раздела", callback_data="adm:channel_add_cat")
    if rows:
        for r in rows:
            kb.button(text=f"🗑 {r['channel_username']}", callback_data=f"chdel:{r['id']}")
    if cat_rows:
        for r in cat_rows:
            kb.button(text=f"🗑 {r['channel_username']} ({r.get('cat_name') or '?'})",
                      callback_data=f"chdel:{r['id']}")
    kb.button(text=t("btn_back", lang), callback_data="m:admin")
    kb.adjust(1)
    await call.message.answer(text, reply_markup=kb.as_markup(), parse_mode="HTML")
    await call.answer()


@router.callback_query(F.data == "adm:channel_add_cat", IsAdmin())
async def cb_channel_add_cat(call: CallbackQuery, state: FSMContext, user: dict):
    """Выбрать раздел для канала."""
    cats = db.fetchall("SELECT * FROM test_categories ORDER BY sort_order, name")
    if not cats:
        await call.answer("Сначала создай разделы.", show_alert=True)
        return
    kb = InlineKeyboardBuilder()
    for c in cats:
        kb.button(text=f"{c.get('emoji') or '📚'} {c['name']}",
                  callback_data=f"chcat:{c['id']}")
    kb.button(text="❌ Отмена", callback_data="adm:channels")
    kb.adjust(1)
    await call.message.answer("Для какого раздела добавить канал?",
                               reply_markup=kb.as_markup())
    await call.answer()


@router.callback_query(F.data.startswith("chcat:"), IsAdmin())
async def cb_channel_cat_chosen(call: CallbackQuery, state: FSMContext, user: dict):
    cat_id = int(call.data.split(":")[1])
    await state.set_state(ChannelStates.waiting_username)
    await state.update_data(channel_category_id=cat_id)
    cat = db.fetchone("SELECT name FROM test_categories WHERE id=?", (cat_id,))
    await call.message.answer(
        f"Введи @username канала для раздела «{cat['name'] if cat else ''}»:\n\n"
        f"(Бот должен быть админом этого канала)")
    await call.answer()


@router.callback_query(F.data == "adm:channel_add", IsAdmin())
async def cb_channel_add(call: CallbackQuery, state: FSMContext, user: dict):
    lang = user.get('language') or 'ru'
    await state.set_state(ChannelStates.waiting_username)
    await state.update_data(channel_category_id=None)
    await call.message.answer(t("channel_add_ask", lang), reply_markup=cancel_kb(lang))
    await call.answer()


@router.message(ChannelStates.waiting_username, IsAdmin())
async def s_channel(message: Message, state: FSMContext, user: dict):
    lang = user.get('language') or 'ru'
    ch = message.text.strip()
    if not ch:
        await message.answer(t("channel_invalid", lang))
        return
    if not ch.startswith("@") and not ch.startswith("http"):
        ch = "@" + ch.lstrip("@")
    data = await state.get_data()
    cat_id = data.get('channel_category_id')
    if cat_id:
        db.execute(
            """INSERT INTO required_channels
               (channel_username, category_id, is_global, is_active, created_at)
               VALUES (?, ?, 0, 1, ?)""", (ch, cat_id, utils.now_iso()))
        cat = db.fetchone("SELECT name FROM test_categories WHERE id=?", (cat_id,))
        await message.answer(
            f"✅ Канал {ch} добавлен для раздела «{cat['name'] if cat else ''}».\n"
            f"Теперь для прохождения тестов этого раздела нужна подписка.",
            reply_markup=admin_menu_kb(lang, user.get('tg_id')))
    else:
        db.execute(
            """INSERT INTO required_channels (channel_username, is_global, is_active, created_at)
               VALUES (?, 1, 1, ?)""", (ch, utils.now_iso()))
        await message.answer(t("channel_added", lang), reply_markup=admin_menu_kb(lang, user.get('tg_id')))
    await state.clear()


@router.callback_query(F.data.startswith("chdel:"), IsAdmin())
async def cb_chdel(call: CallbackQuery, user: dict):
    lang = user.get('language') or 'ru'
    try:
        cid = int(call.data.split(":")[1])
    except (ValueError, IndexError):
        await call.answer()
        return
    db.execute("DELETE FROM required_channels WHERE id=?", (cid,))
    await call.answer(t("channel_deleted", lang), show_alert=True)
    try:
        await call.message.delete()
    except Exception:
        pass


# =================================
# Конспекты — создание
# =================================

@router.callback_query(F.data == "adm:notes", IsAdmin())
async def cb_admin_notes(call: CallbackQuery, state: FSMContext, user: dict):
    lang = user.get('language') or 'ru'
    rows = db.fetchall("SELECT * FROM notes ORDER BY id DESC LIMIT 20")
    kb = InlineKeyboardBuilder()
    kb.button(text="➕ Новый конспект", callback_data="adm:note_new")
    for r in rows:
        kb.button(text=f"{r['id']}. {r['title'][:30]}",
                  callback_data=f"admnotedel:{r['id']}")
    kb.button(text=t("btn_back", lang), callback_data="m:admin")
    kb.adjust(1)
    await call.message.answer("📖 Управление конспектами:", reply_markup=kb.as_markup())
    await call.answer()


@router.callback_query(F.data == "adm:note_new", IsAdmin())
async def cb_admin_note_new(call: CallbackQuery, state: FSMContext, user: dict):
    lang = user.get('language') or 'ru'
    await state.set_state(NoteCreateStates.title)
    await call.message.answer(t("ask_note_title", lang), reply_markup=cancel_kb(lang))
    await call.answer()


@router.message(NoteCreateStates.title, IsAdmin())
async def n_title(message: Message, state: FSMContext, user: dict):
    lang = user.get('language') or 'ru'
    await state.update_data(note_title=message.text.strip()[:200])
    await state.set_state(NoteCreateStates.description)
    await message.answer(t("ask_note_descr", lang))


@router.message(NoteCreateStates.description, IsAdmin())
async def n_descr(message: Message, state: FSMContext, user: dict):
    lang = user.get('language') or 'ru'
    await state.update_data(note_description=message.text.strip()[:500])
    await state.set_state(NoteCreateStates.subject)
    await message.answer(t("ask_note_subject", lang))


@router.message(NoteCreateStates.subject, IsAdmin())
async def n_subject(message: Message, state: FSMContext, user: dict):
    lang = user.get('language') or 'ru'
    await state.update_data(note_subject=message.text.strip()[:100])
    await state.set_state(NoteCreateStates.category)
    await message.answer(t("ask_note_category", lang))


@router.message(NoteCreateStates.category, IsAdmin())
async def n_category(message: Message, state: FSMContext, user: dict):
    lang = user.get('language') or 'ru'
    await state.update_data(note_category=message.text.strip()[:100])
    await state.set_state(NoteCreateStates.language)
    await message.answer(t("ask_note_lang", lang), reply_markup=admin_lang_kb("note_lang"))


@router.callback_query(NoteCreateStates.language, F.data.startswith("note_lang:"), IsAdmin())
async def n_lang(call: CallbackQuery, state: FSMContext, user: dict):
    lang = user.get('language') or 'ru'
    l = call.data.split(":")[1]
    await state.update_data(note_language=l)
    await state.set_state(NoteCreateStates.access_type)
    await call.message.answer(t("ask_note_access", lang),
                              reply_markup=note_access_kb(lang))
    await call.answer()


@router.callback_query(NoteCreateStates.access_type, F.data.startswith("note_access:"), IsAdmin())
async def n_access(call: CallbackQuery, state: FSMContext, user: dict):
    lang = user.get('language') or 'ru'
    at = call.data.split(":")[1]
    await state.update_data(note_access=at)
    if at == 'paid':
        await state.set_state(NoteCreateStates.price)
        await call.message.answer(t("ask_note_price", lang))
    else:
        await state.update_data(note_price=0)
        await state.set_state(NoteCreateStates.pages)
        await call.message.answer(t("ask_note_page", lang),
                                  reply_markup=note_pages_done_kb(lang))
    await call.answer()


@router.message(NoteCreateStates.price, IsAdmin())
async def n_price(message: Message, state: FSMContext, user: dict):
    lang = user.get('language') or 'ru'
    try:
        p = max(0, int(message.text.strip()))
    except ValueError:
        p = 0
    await state.update_data(note_price=p)
    await state.set_state(NoteCreateStates.pages)
    await state.update_data(pages_collected=[])
    await message.answer(t("ask_note_page", lang),
                         reply_markup=note_pages_done_kb(lang))


@router.message(NoteCreateStates.pages, IsAdmin())
async def n_pages(message: Message, state: FSMContext, user: dict):
    lang = user.get('language') or 'ru'
    text = message.text or message.caption or ""
    image_file_id = None
    if message.photo:
        image_file_id = message.photo[-1].file_id
    if not text and not image_file_id:
        return
    data = await state.get_data()
    pages = data.get('pages_collected', [])
    pages.append({'content': text[:4000], 'image_file_id': image_file_id})
    await state.update_data(pages_collected=pages)
    await message.answer(t("note_page_saved", lang, n=len(pages)))


@router.callback_query(NoteCreateStates.pages, F.data == "note:pages_done", IsAdmin())
async def n_pages_done(call: CallbackQuery, state: FSMContext, user: dict):
    lang = user.get('language') or 'ru'
    data = await state.get_data()
    pages = data.get('pages_collected', [])
    if not pages:
        await call.answer(t("note_at_least_one_page", lang), show_alert=True)
        return
    note_id = notes_service.create_note(
        title=data.get('note_title', ''),
        description=data.get('note_description', ''),
        subject=data.get('note_subject', ''),
        category=data.get('note_category', ''),
        language=data.get('note_language', lang),
        access_type=data.get('note_access', 'free'),
        price=data.get('note_price', 0),
        created_by=user['id'],
    )
    for i, p in enumerate(pages, start=1):
        notes_service.add_page(note_id, p['content'], i, p['image_file_id'])
    await state.clear()
    await call.message.answer(t("note_created", lang, id=note_id),
                              reply_markup=admin_menu_kb(lang, user.get('tg_id')))
    await call.answer()


@router.callback_query(F.data.startswith("admnotedel:"), IsAdmin())
async def cb_admnote_del(call: CallbackQuery, user: dict):
    lang = user.get('language') or 'ru'
    try:
        nid = int(call.data.split(":")[1])
    except (ValueError, IndexError):
        await call.answer()
        return
    from services import trash as _trash
    await asyncio.to_thread(_trash.trash_note, nid, call.from_user.id, "bot")
    await call.answer(_trash.MOVED_MSG, show_alert=True)
    try:
        await call.message.delete()
    except Exception:
        pass


# =================================
# Статистика
# =================================

# (старый adm:stats удалён — полная статистика в handlers/backup.py)

# =================================
# Экспорт CSV
# =================================

@router.callback_query(F.data == "adm:export", IsOwner())
async def cb_export(call: CallbackQuery, user: dict):
    """Меню экспорта + удаления результатов."""
    lang = user.get('language') or 'ru'
    from aiogram.utils.keyboard import InlineKeyboardBuilder
    kb = InlineKeyboardBuilder()
    kb.button(text="👥 Список пользователей", callback_data="adm:export:users")
    kb.button(text="📊 Результаты тестов", callback_data="adm:export:results")
    kb.button(text="🔐 Результаты приватных тестов", callback_data="adm:export:privresults")
    kb.button(text="🗑 Удалить ВСЕ результаты", callback_data="adm:delresults:all")
    kb.button(text="🗑 Удалить результаты приватных", callback_data="adm:delresults:private")
    kb.button(text="↩️ Назад", callback_data="adm:menu")
    kb.adjust(1)
    await call.message.answer(
        "📤 <b>Экспорт и управление результатами</b>",
        reply_markup=kb.as_markup(), parse_mode="HTML")
    await call.answer()


@router.callback_query(F.data == "adm:export:privresults", IsAdmin())
async def cb_export_private_results(call: CallbackQuery, user: dict):
    """Экспорт только результатов приватных тестов."""
    import csv, io
    rows = db.fetchall("""
        SELECT ts.*, t.title AS test_title, u.username, u.first_name
        FROM test_statistics ts
        JOIN tests t ON t.id = ts.test_id
        LEFT JOIN users u ON u.tg_id = ts.tg_id
        WHERE t.is_private=1
        ORDER BY ts.finished_at DESC LIMIT 5000""")
    if not rows:
        await call.answer("Нет результатов по приватным тестам.", show_alert=True)
        return
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(['test_id', 'test_title', 'tg_id', 'username', 'first_name',
                 'score', 'correct', 'wrong', 'total_questions',
                 'time_seconds', 'finished_at'])
    for r in rows:
        w.writerow([r.get('test_id'), r.get('test_title'),
                     r.get('tg_id'), r.get('username') or '',
                     r.get('first_name') or '',
                     r.get('score'), r.get('correct'), r.get('wrong'),
                     r.get('total_questions'), r.get('total_time_seconds'),
                     r.get('finished_at')])
    from aiogram.types import BufferedInputFile
    file = BufferedInputFile(buf.getvalue().encode('utf-8'),
                               filename="private_results.csv")
    await call.message.answer_document(file,
                                          caption=f"🔐 Результаты приватных тестов: {len(rows)} строк")
    await call.answer()


@router.callback_query(F.data.startswith("adm:delresults:"), IsAdmin())
async def cb_del_results_confirm(call: CallbackQuery, user: dict):
    """Подтверждение удаления результатов."""
    scope = call.data.split(":")[2]  # all или private
    from aiogram.utils.keyboard import InlineKeyboardBuilder
    kb = InlineKeyboardBuilder()
    kb.button(text="✅ Да, удалить", callback_data=f"adm:delresults:confirm:{scope}")
    kb.button(text="❌ Отмена", callback_data="adm:export")
    kb.adjust(1)
    label = "ВСЕ результаты" if scope == "all" else "результаты приватных тестов"
    await call.message.answer(
        f"⚠️ Вы точно хотите удалить <b>{label}</b>?\n\n"
        f"Переместить объект в корзину? Вы сможете восстановить его в течение 48 часов.",
        reply_markup=kb.as_markup(), parse_mode="HTML")
    await call.answer()


@router.callback_query(F.data.startswith("adm:delresults:confirm:"), IsAdmin())
async def cb_del_results_apply(call: CallbackQuery, user: dict):
    """Выполняем удаление."""
    scope = call.data.split(":")[3]
    from services import trash as _trash
    if scope == "private":
        # Только статистика и попытки по приватным тестам
        res = await asyncio.to_thread(_trash.trash_results, "private", call.from_user.id, "bot")
        await call.message.answer(
            f"✅ <b>Результаты приватных тестов в корзине</b>\n\n"
            f"📊 Статистики: {res['stat']}\n"
            f"📝 Попыток: {res['att']}\n\n" + _trash.MOVED_MSG,
            parse_mode="HTML")
    else:
        res = await asyncio.to_thread(_trash.trash_results, "all", call.from_user.id, "bot")
        await call.message.answer(
            f"✅ <b>Все результаты в корзине</b>\n\n"
            f"📊 Статистики: {res['stat']}\n"
            f"📝 Попыток: {res['att']}\n"
            f"💬 Ответов: {res['ans']}\n\n" + _trash.MOVED_MSG,
            parse_mode="HTML")
    await call.answer("✅")


@router.callback_query(F.data == "adm:export:users", IsAdmin())
async def cb_export_users(call: CallbackQuery, user: dict):
    """Экспорт пользователей."""
    lang = user.get('language') or 'ru'
    rows = db.fetchall("""
        SELECT u.tg_id, u.username, u.first_name, u.language, u.school, u.city,
               u.current_streak, u.best_streak,
               (SELECT COUNT(*) FROM test_attempts a WHERE a.user_id=u.id AND a.status='finished'
                  AND a.cloned_from_attempt_id IS NULL) AS attempts,
               (SELECT COALESCE(SUM(score),0) FROM test_attempts a WHERE a.user_id=u.id AND a.is_counted=1) AS total_score
        FROM users u
    """)
    if not rows:
        await call.answer(t("export_no_data", lang), show_alert=True)
        return
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(['tg_id', 'username', 'first_name', 'language', 'school', 'city',
                'current_streak', 'best_streak', 'attempts', 'total_score'])
    for r in rows:
        w.writerow([r['tg_id'], r['username'] or '', r['first_name'] or '',
                    r['language'], r['school'] or '', r['city'] or '',
                    r['current_streak'], r['best_streak'],
                    r['attempts'], r['total_score']])
    data = buf.getvalue().encode('utf-8-sig')  # BOM для корректной открытия в Excel
    file = BufferedInputFile(data, filename="users.csv")
    await call.message.answer_document(file, caption=f"👥 Экспорт пользователей: {len(rows)} строк")
    await call.answer()


@router.callback_query(F.data == "adm:export:results", IsAdmin())
async def cb_export_results(call: CallbackQuery, user: dict):
    """
    Экспорт результатов тестов: ник, tg_id, тест, балл, правильные, неправильные,
    пропущенные, проценты, длительность, начало, конец.
    """
    rows = db.fetchall("""
        SELECT
            a.id AS attempt_id,
            u.tg_id,
            u.username,
            u.first_name,
            u.school,
            t.id AS test_id,
            t.title AS test_title,
            t.subject,
            t.language AS test_lang,
            t.is_paid,
            a.start_time,
            a.end_time,
            a.score,
            a.correct_answers,
            a.wrong_answers,
            a.skipped_answers,
            a.status,
            a.is_counted
        FROM test_attempts a
        JOIN users u ON u.id = a.user_id
        JOIN tests t ON t.id = a.test_id
        WHERE a.status IN ('finished', 'aborted') AND a.cloned_from_attempt_id IS NULL
        ORDER BY a.start_time DESC
        LIMIT 5000
    """)
    if not rows:
        await call.answer("Нет данных для экспорта", show_alert=True)
        return

    buf = io.StringIO()
    w = csv.writer(buf, delimiter=';')  # ; для русского Excel
    w.writerow([
        'attempt_id', 'tg_id', 'username', 'first_name', 'school',
        'test_id', 'test_title', 'subject', 'language', 'is_paid',
        'start_time', 'end_time', 'duration_seconds',
        'score', 'correct', 'wrong', 'skipped', 'total_questions',
        'percent', 'status', 'is_counted',
    ])

    from datetime import datetime as _dt

    for r in rows:
        # Длительность в секундах
        duration = ""
        if r['start_time'] and r['end_time']:
            try:
                st = _dt.fromisoformat(r['start_time'])
                en = _dt.fromisoformat(r['end_time'])
                duration = int((en - st).total_seconds())
            except Exception:
                duration = ""
        correct = r['correct_answers'] or 0
        wrong = r['wrong_answers'] or 0
        skipped = r['skipped_answers'] or 0
        total = correct + wrong + skipped
        percent = round(correct * 100 / total, 1) if total > 0 else 0

        w.writerow([
            r['attempt_id'],
            r['tg_id'],
            r['username'] or '',
            r['first_name'] or '',
            r['school'] or '',
            r['test_id'],
            r['test_title'] or '',
            r['subject'] or '',
            r['test_lang'] or '',
            'да' if r['is_paid'] else 'нет',
            r['start_time'] or '',
            r['end_time'] or '',
            duration,
            r['score'] or 0,
            correct,
            wrong,
            skipped,
            total,
            percent,
            r['status'] or '',
            'да' if r['is_counted'] else 'нет',
        ])

    data = buf.getvalue().encode('utf-8-sig')  # BOM для Excel
    file = BufferedInputFile(data, filename="test_results.csv")
    await call.message.answer_document(
        file,
        caption=(
            f"📊 <b>Результаты тестов</b>\n"
            f"Всего записей: <b>{len(rows)}</b>\n\n"
            f"Колонки: ник, tg_id, школа, тест, балл, %, правильные/неправильные/пропущенные, "
            f"длительность, время начала/конца."
        ),
        parse_mode="HTML")
    await call.answer()


# ============ Управление админами ============

def _is_super_admin(tg_id: int) -> bool:
    """Супер-админ = указанный в переменной ADMIN_IDS (config.py).
    Только супер-админ может добавлять/удалять других админов."""
    return tg_id in (config.ADMIN_IDS or [])


@router.callback_query(F.data == "adm:admins", IsOwner())
async def cb_admins_menu(call: CallbackQuery, state: FSMContext, user: dict):
    """Меню управления админами."""
    await state.clear()  # сбрасываем любой залипший FSM
    if not _is_super_admin(call.from_user.id):
        await call.answer(
            "⛔ Управлять админами может только главный администратор "
            "(указанный в настройках сервера).",
            show_alert=True)
        return

    from aiogram.utils.keyboard import InlineKeyboardBuilder
    kb = InlineKeyboardBuilder()
    kb.button(text="➕ Добавить админа", callback_data="adm:admins:add")
    kb.button(text="📋 Список админов", callback_data="adm:admins:list")
    kb.button(text="🗑 Убрать админа", callback_data="adm:admins:remove")
    kb.button(text="↩️ Назад", callback_data="adm:menu")
    kb.adjust(1)

    text = (
        "🛠 <b>Управление администраторами</b>\n\n"
        "Здесь можно выдавать и забирать админ-доступ другим пользователям. "
        "У всех админов одинаковые права: создание тестов, выдача Premium, "
        "запуск тестов в группах, статистика и т.д.\n\n"
        "ℹ️ Главный админ (вы) указан в настройках сервера и не может быть "
        "убран отсюда."
    )
    try:
        await call.message.edit_text(text, reply_markup=kb.as_markup(),
                                       parse_mode="HTML")
    except Exception:
        await call.message.answer(text, reply_markup=kb.as_markup(),
                                    parse_mode="HTML")
    await call.answer()


@router.callback_query(F.data == "adm:admins:list", IsAdmin())
async def cb_admins_list(call: CallbackQuery, state: FSMContext, user: dict):
    """Список всех админов: и из ADMIN_IDS, и из таблицы admins."""
    await state.clear()
    if not _is_super_admin(call.from_user.id):
        await call.answer("⛔", show_alert=True)
        return

    lines = ["🛠 <b>Список администраторов</b>\n"]

    # Супер-админы из ADMIN_IDS
    lines.append("👑 <b>Главные (из настроек сервера):</b>")
    if config.ADMIN_IDS:
        for tg_id in config.ADMIN_IDS:
            # Попробуем найти username/имя
            u = db.fetchone(
                "SELECT username, first_name FROM users WHERE tg_id=?", (tg_id,))
            label = f"<code>{tg_id}</code>"
            if u:
                if u['username']:
                    label = f"@{u['username']} ({tg_id})"
                elif u['first_name']:
                    label = f"{u['first_name']} ({tg_id})"
            lines.append(f"  • {label}")
    else:
        lines.append("  <i>(нет)</i>")

    # Рантайм-админы из таблицы
    rows = db.fetchall(
        """SELECT a.tg_id, a.granted_by, a.created_at, a.level, u.username, u.first_name
           FROM admins a
           LEFT JOIN users u ON u.tg_id = a.tg_id
           ORDER BY a.created_at DESC""")
    lines.append("\n🛠 <b>Добавленные через бот:</b> (нажми чтобы сменить уровень)")
    from aiogram.utils.keyboard import InlineKeyboardBuilder
    kb = InlineKeyboardBuilder()
    if rows:
        for r in rows:
            label = f"<code>{r['tg_id']}</code>"
            if r['username']:
                label = f"@{r['username']} ({r['tg_id']})"
            elif r['first_name']:
                label = f"{r['first_name']} ({r['tg_id']})"
            lvl = r.get('level') or 1
            lines.append(f"  • {label}  <i>· {lvl} ур.</i>")
            btn_label = (f"@{r['username']}" if r['username'] else str(r['tg_id']))[:20]
            kb.button(text=f"⚙️ {btn_label} — {lvl} ур.",
                      callback_data=f"admlvl:{r['tg_id']}:{2 if lvl == 1 else 1}")
    else:
        lines.append("  <i>(никого пока не добавляли)</i>")

    kb.button(text="↩️ Назад", callback_data="adm:admins")
    kb.adjust(1)

    await call.message.answer("\n".join(lines),
                                reply_markup=kb.as_markup(), parse_mode="HTML")
    await call.answer()


def _admin_level_kb(tg_id: int):
    """Кнопки выбора должности (уровня) админа."""
    from aiogram.utils.keyboard import InlineKeyboardBuilder
    kb = InlineKeyboardBuilder()
    cur = utils.admin_level(tg_id)
    kb.button(text=("✅ " if cur == 1 else "") + "1 ур. — только тесты",
              callback_data=f"admlvl:{tg_id}:1")
    kb.button(text=("✅ " if cur == 2 else "") + "2 ур. — тесты + импорт txt",
              callback_data=f"admlvl:{tg_id}:2")
    kb.button(text="↩️ К админам", callback_data="adm:admins")
    kb.adjust(1)
    return kb.as_markup()


@router.callback_query(F.data.startswith("admlvl:"), IsOwner())
async def cb_admin_set_level(call: CallbackQuery, user: dict):
    """Главный админ выбирает должность (уровень) бот-админа."""
    _, tg_s, lvl_s = call.data.split(":")
    tg_id, lvl = int(tg_s), int(lvl_s)
    if lvl not in (1, 2):
        await call.answer()
        return
    db.execute("UPDATE admins SET level=? WHERE tg_id=?", (lvl, tg_id))
    name = "тесты" if lvl == 1 else "тесты + импорт txt"
    try:
        await call.message.edit_text(
            f"✅ Должность обновлена: <b>{lvl} уровень</b> ({name})\n"
            f"tg_id: <code>{tg_id}</code>",
            reply_markup=_admin_level_kb(tg_id), parse_mode="HTML")
    except Exception:
        pass
    try:
        await call.bot.send_message(
            tg_id, f"🔔 Ваш уровень админа изменён на <b>{lvl}</b> ({name}).",
            parse_mode="HTML")
    except Exception:
        pass
    await call.answer("Готово")


@router.callback_query(F.data == "adm:admins:add", IsAdmin())
async def cb_admins_add(call: CallbackQuery, state: FSMContext, user: dict):
    """Начало добавления админа."""
    if not _is_super_admin(call.from_user.id):
        await call.answer("⛔", show_alert=True)
        return
    await state.set_state(AdminMgmtStates.waiting_add_user)
    await call.message.answer(
        "👤 Введите <b>@username</b> или <b>tg_id</b> пользователя, "
        "которому хотите дать админ-права.\n\n"
        "ℹ️ Пользователь должен <b>хотя бы раз написать</b> боту (/start), "
        "иначе мы не сможем его найти.",
        parse_mode="HTML")
    await call.answer()


@router.message(AdminMgmtStates.waiting_add_user, IsAdmin())
async def s_admin_add(message: Message, state: FSMContext, user: dict):
    if not _is_super_admin(message.from_user.id):
        await state.clear()
        return
    arg = (message.text or "").strip()
    target = utils.find_user_by_arg(arg)
    if not target:
        # Если ввели чистый tg_id — добавим даже если нет в users
        if arg.isdigit():
            tg_id = int(arg)
            existing_admin = db.fetchone(
                "SELECT id FROM admins WHERE tg_id=?", (tg_id,))
            if existing_admin:
                await message.answer(
                    f"ℹ️ Пользователь с tg_id <code>{tg_id}</code> уже админ.",
                    parse_mode="HTML")
                await state.clear()
                return
            if tg_id in (config.ADMIN_IDS or []):
                await message.answer(
                    f"ℹ️ <code>{tg_id}</code> уже главный админ (из настроек сервера).",
                    parse_mode="HTML")
                await state.clear()
                return
            db.execute(
                "INSERT INTO admins (tg_id, granted_by) VALUES (?,?)",
                (tg_id, message.from_user.id))
            await message.answer(
                f"✅ Админ-права выданы по tg_id <code>{tg_id}</code>.\n\n"
                f"Выберите <b>должность</b> (по умолчанию 1 уровень):",
                parse_mode="HTML",
                reply_markup=_admin_level_kb(tg_id))
            await state.clear()
            # Попробуем уведомить
            try:
                await message.bot.send_message(
                    tg_id,
                    "🎉 <b>Вам выдали права администратора в боте!</b>\n\n"
                    "Откройте админ-панель командой /admin",
                    parse_mode="HTML")
            except Exception:
                pass
            return

        await message.answer(
            "❌ Пользователь не найден.\n"
            "Убедитесь что он написал боту /start, "
            "либо введите его tg_id числом.")
        return

    # Пользователь найден в users
    if target['tg_id'] in (config.ADMIN_IDS or []):
        await message.answer(
            f"ℹ️ Этот пользователь уже главный админ (из настроек сервера).")
        await state.clear()
        return

    existing = db.fetchone(
        "SELECT id FROM admins WHERE tg_id=?", (target['tg_id'],))
    if existing:
        await message.answer(
            f"ℹ️ Пользователь уже админ.")
        await state.clear()
        return

    db.execute(
        "INSERT INTO admins (tg_id, granted_by) VALUES (?,?)",
        (target['tg_id'], message.from_user.id))

    uname = ("@" + target['username']) if target.get('username') else (
        target.get('first_name') or f"id{target['tg_id']}")
    await message.answer(
        f"✅ <b>{utils.escape_html(uname)}</b> теперь администратор бота.\n"
        f"tg_id: <code>{target['tg_id']}</code>\n\n"
        f"Выберите <b>должность</b> (по умолчанию 1 уровень):",
        parse_mode="HTML",
        reply_markup=_admin_level_kb(target['tg_id']))
    await state.clear()

    # Уведомление новому админу
    try:
        await message.bot.send_message(
            target['tg_id'],
            "🎉 <b>Вам выдали права администратора в боте!</b>\n\n"
            "Теперь вы можете:\n"
            "• Создавать тесты\n"
            "• Импортировать вопросы\n"
            "• Выдавать Premium-доступ\n"
            "• Запускать тесты в группах\n"
            "• Смотреть статистику\n"
            "• И многое другое\n\n"
            "Откройте админ-панель командой /admin",
            parse_mode="HTML")
    except Exception:
        pass


@router.callback_query(F.data == "adm:admins:remove", IsAdmin())
async def cb_admins_remove(call: CallbackQuery, state: FSMContext, user: dict):
    """Начало удаления админа."""
    if not _is_super_admin(call.from_user.id):
        await call.answer("⛔", show_alert=True)
        return
    await state.set_state(AdminMgmtStates.waiting_remove_user)
    await call.message.answer(
        "🗑 Введите <b>@username</b> или <b>tg_id</b> админа, "
        "которого хотите убрать.\n\n"
        "ℹ️ Главных админов (из настроек сервера) убрать нельзя.",
        parse_mode="HTML")
    await call.answer()


@router.message(AdminMgmtStates.waiting_remove_user, IsAdmin())
async def s_admin_remove(message: Message, state: FSMContext, user: dict):
    if not _is_super_admin(message.from_user.id):
        await state.clear()
        return
    arg = (message.text or "").strip()

    tg_id = None
    if arg.isdigit():
        tg_id = int(arg)
    else:
        target = utils.find_user_by_arg(arg)
        if target:
            tg_id = target['tg_id']

    if tg_id is None:
        await message.answer("❌ Не нашёл такого пользователя.")
        return

    if tg_id in (config.ADMIN_IDS or []):
        await message.answer(
            "⛔ Это главный админ (из настроек сервера) — его нельзя убрать здесь. "
            "Удалите его из переменной ADMIN_IDS на Railway.")
        await state.clear()
        return

    existing = db.fetchone(
        "SELECT id FROM admins WHERE tg_id=?", (tg_id,))
    if not existing:
        await message.answer(
            f"ℹ️ Пользователь <code>{tg_id}</code> и так не админ.",
            parse_mode="HTML")
        await state.clear()
        return

    db.execute("DELETE FROM admins WHERE tg_id=?", (tg_id,))
    await message.answer(
        f"✅ Админ-права у <code>{tg_id}</code> убраны.",
        parse_mode="HTML",
        reply_markup=admin_menu_kb(user.get('language') or 'ru', user.get('tg_id')))
    await state.clear()

    try:
        await message.bot.send_message(
            tg_id, "ℹ️ Ваши права администратора в боте были отозваны.")
    except Exception:
        pass


# ============ Fallback для admin callbacks ============
# Ловит любой adm:* callback который не отловлен НИКЕМ — снимает «загрузку».
# ВАЖНО: живёт в отдельном роутере, который подключается последним. Иначе он
# перехватывал бы adm:conspects и adm:premium_settings у их собственных
# хендлеров (они лежат в роутерах, идущих после admin) и выдавал бы
# «функция временно недоступна».

fallback_router = Router(name="admin_fallback")


@fallback_router.callback_query(F.data.startswith("adm:"))
async def cb_admin_fallback(call: CallbackQuery, state: FSMContext, user: dict):
    """Если ни один хендлер не отловил adm:* callback."""
    try:
        await state.clear()
    except Exception:
        pass
    log.warning("Unhandled admin callback: %s from %s",
                call.data, call.from_user.id)
    await call.answer(
        f"⚠️ Эта функция временно недоступна.\nДанные: {call.data}",
        show_alert=False)


@router.message(Command("pending"), IsAdmin())
async def cmd_pending(message: Message, user: dict):
    """Кто в ожидании отложенной выдачи (ещё не нажал /start)."""
    from services import pending_access_service as _pas
    items = _pas.list_pending(30)
    total = _pas.pending_count()
    if not items:
        await message.answer(
            "⏳ Никто не ждёт.\n\n"
            "Когда при выдаче доступа кто-то «не найден» — он попадает сюда "
            "и получает доступ автоматически при первом /start.")
        return
    lines = [f"⏳ <b>Ожидают первого запуска: {total} чел.</b>\n"]
    for it in items:
        what = f"тест «{it.get('title') or '?'}»" if it['kind'] == 'private' else "премиум"
        dur = "бессрочно" if not it.get('days') else f"{it['days']} дн."
        lines.append(f"• @{it['username']} — {what}, {dur}")
    if total > len(items):
        lines.append(f"… и ещё {total - len(items)}")
    await message.answer("\n".join(lines), parse_mode="HTML")


# ===================== v92: пароль владельца и корзина =====================

@router.message(Command("owner_password"), IsOwner())
async def cmd_owner_password(message: Message):
    """Восстановление пароля: ссылка приходит только владельцу, в его чат с ботом."""
    if message.chat.type != "private":
        await message.answer("Эта команда работает только в личном чате с ботом.")
        return
    from services import owner_security as _sec, trash as _trash
    from services.broadcast_service import site_url
    token = await asyncio.to_thread(_sec.issue_reset, message.from_user.id)
    await asyncio.to_thread(_trash.audit, message.from_user.id, "", "bot", "settings", "",
                            "Запрошена ссылка на новый пароль", None, "")
    await message.answer(
        f"🔑 Ссылка на новый пароль владельца. Действует {_sec.RESET_TTL_MIN} минут, сработает один раз. "
        f"Никому её не пересылайте.\n\n{site_url()}/owner/reset/{token}",
        disable_web_page_preview=True)


def _trash_screen(tg_id: int) -> tuple:
    from services import trash as _trash
    from services.broadcast_service import site_url
    items = _trash.list_items(tg_id, limit=2000)
    kb = InlineKeyboardBuilder()
    lines = [f"🗑 <b>Корзина</b>: {len(items)}", "Объекты хранятся 48 часов. Поиск и фильтры на сайте: "
             f"{site_url()}/admin/trash", ""]
    for it in items[:10]:
        lines.append(f"• {utils.escape_html(it['kind_title'])}: {utils.escape_html(it['title'][:60])} "
                     f"(осталось {it['left']})")
        if it["can_restore"]:
            kb.button(text=f"♻️ {it['title'][:28]}", callback_data=f"trash:r:{it['id']}")
    kb.button(text="↩️ В админку", callback_data="m:admin")
    kb.adjust(1)
    return "\n".join(lines), kb.as_markup()


@router.callback_query(F.data == "adm:trash", IsOwner())
async def cb_trash(call: CallbackQuery):
    text, kb = await asyncio.to_thread(_trash_screen, call.from_user.id)
    await call.message.answer(text, reply_markup=kb, parse_mode="HTML", disable_web_page_preview=True)
    await call.answer()


@router.callback_query(F.data.startswith("trash:r:"), IsOwner())
async def cb_trash_restore(call: CallbackQuery):
    from services import trash as _trash
    try:
        item_id = int(call.data.split(":")[2])
    except (ValueError, IndexError):
        await call.answer()
        return
    try:
        res = await asyncio.to_thread(_trash.restore, item_id, call.from_user.id, source="bot")
        await call.answer("♻️ Восстановлено: " + (res.get("title") or "")[:150], show_alert=True)
    except _trash.RestoreError as e:
        await call.answer(str(e)[:190], show_alert=True)
    text, kb = await asyncio.to_thread(_trash_screen, call.from_user.id)
    try:
        await call.message.edit_text(text, reply_markup=kb, parse_mode="HTML", disable_web_page_preview=True)
    except Exception:
        pass
