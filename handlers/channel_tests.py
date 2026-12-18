"""
Доступ к тесту по каналу или по ссылке — экраны в боте (v111). Логика — services/channel_tests.

Админ: карточка теста → «🔑 Доступ: канал / ссылка» (ta:menu:<test>) → «➕ Предоставить доступ» →
кому → канал → формат → срок → попытки → время → ошибки → подтверждение → публикация.
Управление уже выданным доступом — ta:open:<id>.
Ученик: /start ct_<код> (handlers/common.py → on_start), «🚀 Начать тестирование» (ctgo:<id>),
«📝 Посмотреть ошибки» (ctm:<попытка>), «🔄 Обновить место» (ctr:<попытка>).
В карточке теста ещё «🖼 Вопросы картинками: вкл/выкл» (qfmt:<test>) — для обычного прохождения.
"""
import asyncio
import logging
import time
from datetime import timedelta

from aiogram import Bot, F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (BufferedInputFile, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup,
                           Message)

import database as db
import utils
from filters import IsAdmin
from services import channel_tests as ct

router = Router(name="channel_tests")
log = logging.getLogger(__name__)
_start_locks: dict = {}


class CTStates(StatesGroup):
    group_start = State()
    channel = State()
    period = State()
    attempts = State()
    minutes = State()
    mistakes_minutes = State()
    extra = State()


def B(text: str, data: str = None, url: str = None) -> list:
    return [InlineKeyboardButton(text=text, url=url) if url else InlineKeyboardButton(text=text, callback_data=data)]


def KB(*rows) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[r for r in rows if r])


async def _show(target, text: str, kb: InlineKeyboardMarkup = None) -> None:
    """Правим сообщение с кнопками, а если нельзя — шлём новое."""
    is_call = hasattr(target, "data") and hasattr(target, "message")     # нажатие кнопки, а не сообщение
    msg = target.message if is_call else target
    if is_call:
        try:
            await msg.edit_text(text, reply_markup=kb, parse_mode="HTML", disable_web_page_preview=True)
            return
        except Exception:
            pass
    await msg.answer(text, reply_markup=kb, parse_mode="HTML", disable_web_page_preview=True)


def _test_title(test_id: int) -> str:
    t = db.fetchone("SELECT title FROM tests WHERE id=?", (int(test_id),)) or {}
    return utils.escape_html(t.get("title") or f"тест #{test_id}")


def _acc_line(acc: dict) -> str:
    who = f"📢 {acc.get('channel_title') or 'канал'}" if acc["kind"] == "channel" else "👥 по ссылке"
    st = {"draft": "черновик", "active": "открыт", "closed": "закрыт"}.get(acc["status"], acc["status"])
    if acc["status"] == "active":
        w = ct.window(acc)
        en = ct.parse(acc.get("end_at"))
        st = ("откроется " + ct.when(ct.parse(acc.get("start_at")))) if w == "before" else (
            "срок истёк" if w == "after" else (f"до {ct.hm(en)}" if en else "бессрочно"))
    return f"{who} · {st}"


# ===================== формат вопросов у теста (карточка теста) =====================

@router.callback_query(F.data.startswith("qfmt:"), IsAdmin())
async def cb_qfmt(call: CallbackQuery):
    test_id = int(call.data.split(":")[1])
    t = db.fetchone("SELECT * FROM tests WHERE id=?", (test_id,))
    if not t:
        await call.answer("Тест не найден.", show_alert=True)
        return
    new = "text" if (t.get("question_format") or "text") == "image" else "image"
    db.execute("UPDATE tests SET question_format=? WHERE id=?", (new, test_id))
    await call.answer("🖼 Теперь вопросы приходят картинками с водяным знаком ученика" if new == "image"
                      else "📝 Теперь вопросы приходят обычным текстом", show_alert=True)
    from keyboards import admin_test_actions_kb
    try:
        await call.message.edit_reply_markup(reply_markup=admin_test_actions_kb(
            test_id, "ru", is_private=bool(t.get("is_private")), hide_author=bool(t.get("hide_author"))))
    except Exception:
        pass


@router.callback_query(F.data.startswith("gfmt:"), IsAdmin())
async def cb_gfmt(call: CallbackQuery):
    """v114: как тест идёт в групповом чате — опросами или картинками с кнопками А Б С Д."""
    test_id = int(call.data.split(":")[1])
    t = db.fetchone("SELECT * FROM tests WHERE id=?", (test_id,))
    if not t:
        await call.answer("Тест не найден.", show_alert=True)
        return
    # v124: кнопка из старого сообщения — в чатах только квиз-опросы, переключать некуда
    db.execute("UPDATE tests SET group_format='text' WHERE id=?", (test_id,))
    await call.answer("📊 В чатах тесты идут только квиз-опросами Telegram. Режима картинками больше нет.",
                      show_alert=True)
    from keyboards import admin_test_actions_kb
    try:
        await call.message.edit_reply_markup(reply_markup=admin_test_actions_kb(
            test_id, "ru", is_private=bool(t.get("is_private")), hide_author=bool(t.get("hide_author"))))
    except Exception:
        pass


@router.callback_query(F.data.startswith("shuf:"), IsAdmin())
async def cb_shuffle(call: CallbackQuery):
    """v123: «🔀 Вопросы: вразброс / 🔢 по порядку» и то же для вариантов ответа — в карточке теста.
    Действует везде: в личке, в чатах, на сайте и в приложении (с новой попытки / нового теста в чате)."""
    parts = call.data.split(":")
    if len(parts) != 3 or parts[1] not in ("q", "o") or not parts[2].isdigit():
        await call.answer()
        return
    what, test_id = parts[1], int(parts[2])
    t = db.fetchone("SELECT * FROM tests WHERE id=?", (test_id,))
    if not t:
        await call.answer("Тест не найден.", show_alert=True)
        return
    col = "shuffle_questions" if what == "q" else "shuffle_options"
    new = 0 if t.get(col) else 1
    db.execute(f"UPDATE tests SET {col}=? WHERE id=?", (new, test_id))
    try:
        from services import trash
        trash.audit(call.from_user.id, None, "bot", "test_settings", "test", t.get("title") or f"тест #{test_id}",
                    test_id, f"{'вопросы' if what == 'q' else 'варианты'}: {'вразброс' if new else 'по порядку'}")
    except Exception:
        pass
    name = "Вопросы" if what == "q" else "Варианты ответа"
    await call.answer(f"{'🔀' if new else '🔢'} {name} теперь {'вразброс' if new else 'по порядку'} — в личке, "
                      f"в чатах, на сайте и в приложении. Начатые попытки доигрываются как были.", show_alert=True)
    from keyboards import admin_test_actions_kb
    try:
        await call.message.edit_reply_markup(reply_markup=admin_test_actions_kb(
            test_id, "ru", is_private=bool(t.get("is_private")), hide_author=bool(t.get("hide_author"))))
    except Exception:
        pass


# ===================== список доступов теста =====================

@router.callback_query(F.data.startswith("ta:menu:"), IsAdmin())
async def cb_menu(call: CallbackQuery, state: FSMContext):
    await state.clear()
    test_id = int(call.data.split(":")[2])
    rows = [B(_acc_line(a), f"ta:open:{a['id']}") for a in ct.for_test(test_id) if a["status"] != "draft"]
    text = (f"🔑 <b>Доступ к тесту «{_test_title(test_id)}»</b>\n\n"
            "Здесь доступ участникам закрытого канала (бот проверяет подписку) или всем по ссылке: срок, "
            "попытки, время на попытку, вопросы картинками, публикация в канал.")
    if not rows:
        text += "\n\nДоступов пока нет."
    await call.answer()
    await _show(call, text, KB(*rows, B("➕ Предоставить доступ", f"ta:new:{test_id}"),
                               B("🧹 Удалить вопросы этого теста у всех", f"ta:tpurge:{test_id}"),
                               B("↩️ К тесту", f"admtest:{test_id}")))


@router.callback_query(F.data.startswith("ta:new:"), IsAdmin())
async def cb_new(call: CallbackQuery):
    test_id = int(call.data.split(":")[2])
    await call.answer()
    await _show(call, f"🔑 <b>Кому предоставить доступ к тестированию «{_test_title(test_id)}»?</b>",
                KB(B("👤 Конкретному пользователю", "opens:grant"),
                   B("📢 Подписчикам канала", f"ta:ch:{test_id}"),
                   B("👥 Всем пользователям (по ссылке)", f"ta:mk:{test_id}:all"),
                   B("💬 Провести в групповом чате", f"gr:new:{test_id}"),
                   B("↩️ Назад", f"ta:menu:{test_id}")))


@router.callback_query(F.data.startswith("ta:ch:"), IsAdmin())
async def cb_channels(call: CallbackQuery, state: FSMContext):
    await state.clear()
    test_id = int(call.data.split(":")[2])
    chans = ct.channels()
    rows = [B(f"📢 {c['title'] or c['chat_id']}", f"ta:mk:{test_id}:{c['chat_id']}") for c in chans]
    text = ("📢 <b>Выберите канал</b>, участникам которого открыть тест.\n\n"
            "Бот должен быть администратором канала — иначе он не может проверить, кто подписан.")
    if not chans:
        text += "\n\nКаналов пока нет: нажмите «➕ Добавить канал»."
    await call.answer()
    await _show(call, text, KB(*rows, B("➕ Добавить канал", f"ta:addch:{test_id}"), B("↩️ Назад", f"ta:new:{test_id}")))


@router.callback_query(F.data.startswith("ta:addch:"), IsAdmin())
async def cb_add_channel(call: CallbackQuery, state: FSMContext):
    test_id = int(call.data.split(":")[2])
    await state.set_state(CTStates.channel)
    await state.update_data(ct_test=test_id)
    await call.answer()
    await _show(call, "➕ <b>Добавить канал</b>\n\n1. Добавьте бота в канал <b>администратором</b>.\n"
                      "2. Перешлите сюда любой пост из канала или пришлите @username / ссылку на канал / его ID.",
                KB(B("❌ Отмена", f"ta:ch:{test_id}")))


@router.message(CTStates.channel, IsAdmin())
async def msg_channel(message: Message, state: FSMContext, bot: Bot):
    data = await state.get_data()
    test_id = data.get("ct_test")
    ref = getattr(message, "forward_from_chat", None)
    if ref is None:
        origin = getattr(message, "forward_origin", None)
        ref = getattr(origin, "chat", None)
    ok, res = await ct.add_channel(bot, ref if ref is not None else (message.text or ""), message.from_user.id)
    if not ok:
        await message.answer(f"⚠️ {res}", reply_markup=KB(B("❌ Отмена", f"ta:ch:{test_id}")))
        return
    await state.clear()
    chans = ct.channels()
    rows = [B(f"📢 {c['title'] or c['chat_id']}", f"ta:mk:{test_id}:{c['chat_id']}") for c in chans]
    await message.answer(f"✅ Канал «{utils.escape_html(res.title or '')}» добавлен. Выберите канал:",
                         reply_markup=KB(*rows, B("↩️ Назад", f"ta:new:{test_id}")), parse_mode="HTML")


@router.callback_query(F.data.startswith("ta:mk:"), IsAdmin())
async def cb_make(call: CallbackQuery, bot: Bot):
    _, _, test_id, target = call.data.split(":")
    test_id = int(test_id)
    if target == "all":
        acc_id = ct.create_draft(test_id, "all", None, "", call.from_user.id)
    else:
        ch = db.fetchone("SELECT * FROM access_channels WHERE chat_id=?", (int(target),))
        if not ch:
            await call.answer("Канал не найден.", show_alert=True)
            return
        if not await ct.bot_is_admin(bot, ch["chat_id"]):
            await call.answer("⚠️ Бот не администратор в этом канале — без этого он не проверит подписку. "
                              "Сделайте бота админом и попробуйте снова.", show_alert=True)
            return
        acc_id = ct.create_draft(test_id, "channel", ch["chat_id"], ch["title"], call.from_user.id)
    await call.answer()
    await step_format(call, acc_id)


# ===================== шаги мастера =====================

def _acc(call_data: str) -> dict:
    return ct.get(int(call_data.split(":")[2]))


async def step_format(target, acc_id: int):
    await _show(target, "🖼 <b>В каком формате отправлять вопросы?</b>\n\nКартинками — вопрос и варианты на "
                        "изображении с водяным знаком ученика (@username и ID по диагонали), под ним опрос с буквами "
                        "А, Б, С, Д. Пересылка и сохранение запрещены, вопросы удаляются через 24 часа.",
                KB(B("📝 В текстовом формате", f"ta:f:{acc_id}:text"),
                   B("🖼 В виде защищённых изображений", f"ta:f:{acc_id}:image"),
                   B("❌ Отменить", f"ta:cancel:{acc_id}")))


async def step_period(target, acc_id: int):
    await _show(target, "⏳ <b>На какой срок открыть доступ?</b>\n\nВремя — по Казахстану. «1 час», «24 часа» "
                        "считаются с момента подтверждения.",
                KB(B("⏳ 1 час", f"ta:p:{acc_id}:1h"), B("⏳ 2 часа", f"ta:p:{acc_id}:2h"),
                   B("⏳ 24 часа", f"ta:p:{acc_id}:24h"), B("📅 До конца дня", f"ta:p:{acc_id}:day"),
                   B("🕒 Указать дату и время", f"ta:p:{acc_id}:custom"), B("♾ Бессрочный доступ", f"ta:p:{acc_id}:forever"),
                   B("↩️ К настройкам", f"ta:back:{acc_id}")))


async def step_attempts(target, acc_id: int):
    await _show(target, "🔄 <b>Сколько попыток дать каждому?</b>",
                KB([InlineKeyboardButton(text="1", callback_data=f"ta:a:{acc_id}:1"),
                    InlineKeyboardButton(text="2", callback_data=f"ta:a:{acc_id}:2"),
                    InlineKeyboardButton(text="3", callback_data=f"ta:a:{acc_id}:3")],
                   B("✏️ Указать количество", f"ta:a:{acc_id}:c"), B("♾ Без ограничений", f"ta:a:{acc_id}:0"),
                   B("↩️ К настройкам", f"ta:back:{acc_id}")))


async def step_minutes(target, acc_id: int):
    await _show(target, "⏱ <b>Сколько времени на одну попытку?</b>\n\nКогда время выйдет, бот сам завершит "
                        "попытку, ответы сохранятся.",
                KB([InlineKeyboardButton(text=f"{m} мин", callback_data=f"ta:t:{acc_id}:{m}") for m in (10, 20, 30, 60)],
                   B("✏️ Указать время", f"ta:t:{acc_id}:c"), B("♾ Без ограничений", f"ta:t:{acc_id}:0"),
                   B("↩️ К настройкам", f"ta:back:{acc_id}")))


async def step_mistakes(target, acc_id: int):
    await _show(target, "📝 <b>Разрешить смотреть свои ошибки?</b>\n\nУченик увидит вопрос, свой ответ и "
                        "правильный (картинкой со знаком, если тест картинками).\n\n"
                        "Разбор можно открыть <b>один раз</b>, в течение 10 минут после теста и только пока открыт "
                        "доступ. Картинки удаляются через 24 часа после начала попытки — разбор этот срок не продлевает.",
                KB(B("✅ Разрешить: 1 раз, 10 минут", f"ta:m:{acc_id}:allow"),
                   B("⏳ Разрешить: 1 раз, своё время", f"ta:m:{acc_id}:timed"),
                   B("❌ Запретить", f"ta:m:{acc_id}:deny"),
                   B("↩️ К настройкам", f"ta:back:{acc_id}")))


async def step_summary(target, acc_id: int):
    acc = ct.get(acc_id)
    rows = [B("✅ Подтвердить настройки", f"ta:ok:{acc_id}"), B("✏️ Изменить настройки", f"ta:edit:{acc_id}")]
    test = db.fetchone("SELECT is_private FROM tests WHERE id=?", (acc["test_id"],)) or {}
    if not test.get("is_private"):
        rows.append(B("🔐 Сделать тест приватным", f"ta:priv:{acc_id}"))
    rows.append(B("❌ Отменить", f"ta:cancel:{acc_id}"))
    await _show(target, ct.summary_text(acc), KB(*rows))


async def after_step(target, acc_id: int, nxt):
    """Черновик — следующий шаг мастера, уже выданный доступ — обратно в управление."""
    acc = ct.get(acc_id)
    if acc and acc["status"] == "draft":
        await nxt(target, acc_id)
    else:
        await show_open(target, acc_id)


@router.callback_query(F.data.startswith("ta:f:"), IsAdmin())
async def cb_fmt(call: CallbackQuery):
    _, _, acc_id, v = call.data.split(":")
    ct.update(int(acc_id), fmt="image" if v == "image" else "text")
    await call.answer()
    await after_step(call, int(acc_id), step_period)


@router.callback_query(F.data.startswith("ta:p:"), IsAdmin())
async def cb_period(call: CallbackQuery, state: FSMContext):
    _, _, acc_id, v = call.data.split(":")
    acc_id = int(acc_id)
    if v == "custom":
        await state.set_state(CTStates.period)
        await state.update_data(ct_acc=acc_id)
        await call.answer()
        await _show(call, "🕒 <b>Напишите время доступа</b> (по Казахстану). Например:\n"
                          "• <code>20:00-22:00</code> — сегодня (если уже прошло — завтра)\n"
                          "• <code>06.12 20:00 - 06.12 22:00</code>\n"
                          "• <code>3 часа</code> или <code>2 дня</code> — от сейчас",
                    KB(B("❌ Отмена", f"ta:back:{acc_id}")))
        return
    _reopen_if_closed(acc_id)
    ct.set_period(acc_id, v)
    await call.answer()
    await after_step(call, acc_id, step_attempts)


def _reopen_if_closed(acc_id: int) -> None:
    acc = ct.get(acc_id)
    if acc and acc["status"] == "closed":
        ct.update(acc_id, status="active", closed_at=None)


@router.message(CTStates.period, IsAdmin())
async def msg_period(message: Message, state: FSMContext):
    acc_id = (await state.get_data()).get("ct_acc")
    res, err = ct.parse_custom_period(message.text or "")
    if err:
        await message.answer(f"⚠️ {err}", reply_markup=KB(B("❌ Отмена", f"ta:back:{acc_id}")))
        return
    await state.clear()
    _reopen_if_closed(acc_id)
    ct.update(acc_id, period="custom", start_at=ct.iso(res[0]), end_at=ct.iso(res[1]))
    await message.answer(f"✅ Доступ: {ct.span(res[0], res[1])}.")
    await after_step(message, acc_id, step_attempts)


@router.callback_query(F.data.startswith("ta:a:"), IsAdmin())
async def cb_attempts(call: CallbackQuery, state: FSMContext):
    _, _, acc_id, v = call.data.split(":")
    acc_id = int(acc_id)
    if v == "c":
        await state.set_state(CTStates.attempts)
        await state.update_data(ct_acc=acc_id)
        await call.answer()
        await _show(call, "✏️ Напишите число попыток (например, 5).", KB(B("❌ Отмена", f"ta:back:{acc_id}")))
        return
    ct.update(acc_id, attempts=int(v))
    await call.answer()
    await after_step(call, acc_id, step_minutes)


@router.message(CTStates.attempts, IsAdmin())
async def msg_attempts(message: Message, state: FSMContext):
    acc_id = (await state.get_data()).get("ct_acc")
    txt = (message.text or "").strip()
    if not txt.isdigit() or not 1 <= int(txt) <= 100:
        await message.answer("⚠️ Нужно число от 1 до 100.", reply_markup=KB(B("❌ Отмена", f"ta:back:{acc_id}")))
        return
    await state.clear()
    ct.update(acc_id, attempts=int(txt))
    await after_step(message, acc_id, step_minutes)


@router.callback_query(F.data.startswith("ta:t:"), IsAdmin())
async def cb_minutes(call: CallbackQuery, state: FSMContext):
    _, _, acc_id, v = call.data.split(":")
    acc_id = int(acc_id)
    if v == "c":
        await state.set_state(CTStates.minutes)
        await state.update_data(ct_acc=acc_id)
        await call.answer()
        await _show(call, "✏️ Напишите время на попытку в минутах (например, 45).",
                    KB(B("❌ Отмена", f"ta:back:{acc_id}")))
        return
    ct.update(acc_id, attempt_minutes=int(v))
    await call.answer()
    await after_step(call, acc_id, step_mistakes)


@router.message(CTStates.minutes, IsAdmin())
async def msg_minutes(message: Message, state: FSMContext):
    acc_id = (await state.get_data()).get("ct_acc")
    txt = (message.text or "").strip()
    if not txt.isdigit() or not 1 <= int(txt) <= 10000:
        await message.answer("⚠️ Нужно число минут от 1 до 10000.", reply_markup=KB(B("❌ Отмена", f"ta:back:{acc_id}")))
        return
    await state.clear()
    ct.update(acc_id, attempt_minutes=int(txt))
    await after_step(message, acc_id, step_mistakes)


@router.callback_query(F.data.startswith("ta:m:"), IsAdmin())
async def cb_mistakes(call: CallbackQuery):
    _, _, acc_id, v = call.data.split(":")
    acc_id = int(acc_id)
    if v == "timed":
        await call.answer()
        await _show(call, "⏳ <b>Сколько минут после теста можно один раз открыть разбор?</b>\n"
                          "Пока открыт доступ; после конца доступа разбор закрывается.",
                    KB([InlineKeyboardButton(text=lab, callback_data=f"ta:mt:{acc_id}:{m}")
                        for lab, m in (("5 мин", 5), ("15 мин", 15), ("30 мин", 30), ("1 час", 60))],
                       B("✏️ Указать минуты", f"ta:mt:{acc_id}:c"), B("↩️ Назад", f"ta:back:{acc_id}")))
        return
    ct.update(acc_id, mistakes=v if v in ("allow", "deny", "after_end") else "allow")
    await call.answer()
    await after_step(call, acc_id, step_summary)


@router.callback_query(F.data.startswith("ta:mt:"), IsAdmin())
async def cb_mistakes_minutes(call: CallbackQuery, state: FSMContext):
    _, _, acc_id, v = call.data.split(":")
    acc_id = int(acc_id)
    if v == "c":
        await state.set_state(CTStates.mistakes_minutes)
        await state.update_data(ct_acc=acc_id)
        await call.answer()
        await _show(call, "✏️ Сколько минут после теста можно смотреть ошибки?", KB(B("❌ Отмена", f"ta:back:{acc_id}")))
        return
    ct.update(acc_id, mistakes="timed", mistakes_minutes=int(v))
    await call.answer()
    await after_step(call, acc_id, step_summary)


@router.message(CTStates.mistakes_minutes, IsAdmin())
async def msg_mistakes_minutes(message: Message, state: FSMContext):
    acc_id = (await state.get_data()).get("ct_acc")
    txt = (message.text or "").strip()
    if not txt.isdigit() or not 1 <= int(txt) <= 100000:
        await message.answer("⚠️ Нужно число минут.", reply_markup=KB(B("❌ Отмена", f"ta:back:{acc_id}")))
        return
    await state.clear()
    ct.update(acc_id, mistakes="timed", mistakes_minutes=int(txt))
    await after_step(message, acc_id, step_summary)


@router.callback_query(F.data.startswith("ta:back:"), IsAdmin())
async def cb_back(call: CallbackQuery, state: FSMContext):
    await state.clear()
    acc = _acc(call.data)
    await call.answer()
    if acc and acc["status"] == "draft":
        await step_summary(call, acc["id"]) if acc.get("period") else await step_format(call, acc["id"])
    elif acc:
        await show_open(call, acc["id"])


@router.callback_query(F.data.startswith("ta:edit:"), IsAdmin())
async def cb_edit(call: CallbackQuery):
    acc = _acc(call.data)
    await call.answer()
    await step_format(call, acc["id"])


@router.callback_query(F.data.startswith("ta:priv:"), IsAdmin())
async def cb_make_private(call: CallbackQuery):
    acc = _acc(call.data)
    db.execute("UPDATE tests SET is_private=1 WHERE id=?", (acc["test_id"],))
    await call.answer("🔐 Тест стал приватным: в каталоге его не видно, пройти можно только по доступу.", show_alert=True)
    if acc["status"] == "draft":
        await step_summary(call, acc["id"])
    else:
        await show_open(call, acc["id"])


@router.callback_query(F.data.startswith("ta:cancel:"), IsAdmin())
async def cb_cancel(call: CallbackQuery, state: FSMContext):
    await state.clear()
    acc = _acc(call.data)
    if acc and acc["status"] == "draft":
        db.execute("DELETE FROM test_access WHERE id=? AND status='draft'", (acc["id"],))
    await call.answer("Отменено.")
    if acc:
        await _show(call, "❌ Настройка доступа отменена.", KB(B("↩️ К доступам теста", f"ta:menu:{acc['test_id']}")))


@router.callback_query(F.data.startswith("ta:ok:"), IsAdmin())
async def cb_ok(call: CallbackQuery):
    acc = _acc(call.data)
    if not acc:
        await call.answer()
        return
    if acc["status"] == "draft":
        ct.activate(acc["id"])
    await call.answer("✅ Доступ открыт")
    acc = ct.get(acc["id"])
    rows = [B("📢 Опубликовать в канале", f"ta:pub:{acc['id']}"), B("🔗 Получить ссылку на тест", f"ta:link:{acc['id']}"),
            B("💾 Сохранить без публикации", f"ta:open:{acc['id']}")]
    await _show(call, ct.summary_text(acc) + "\n\n✅ <b>Настройки сохранены.</b> Что дальше?", KB(*rows))


# ===================== управление выданным доступом =====================

async def show_open(target, acc_id: int):
    acc = ct.get(acc_id)
    if not acc:
        return
    a = acc["id"]
    rows = [B("📢 Опубликовать в канале", f"ta:pub:{a}"), B("🔗 Ссылка на тест", f"ta:link:{a}"),
            B("📝 Формат: текст → сделать картинками" if acc.get("fmt") != "image"
              else "🖼 Формат: картинки → сделать текстом", f"ta:sf:{a}"),
            B("⏳ Срок доступа: продлить / изменить", f"ta:sp:{a}"),
            B(f"🔄 Попытки: {ct.attempts_label(acc.get('attempts'))}", f"ta:sa:{a}"),
            B(f"⏱ Время на попытку: {ct.minutes_label(acc.get('attempt_minutes'))}", f"ta:st:{a}"),
            B(f"📝 Ошибки: {ct.mistakes_label(acc)}", f"ta:sm:{a}"),
            B("➕ Доп. попытка ученику", f"ta:extra:{a}")]
    if acc["status"] == "active" and ct.window(acc) != "after":
        rows.append(B("🔒 Закрыть доступ досрочно", f"ta:close:{a}"))
    else:
        rows.append(B("🔓 Открыть снова", f"ta:sp:{a}"))
    rows += [B("📊 Результаты и рейтинг (Excel)", f"ta:xls:{a}"), B("📈 Аналитика", f"ta:stat:{a}"),
             B("🧹 Удалить вопросы у всех сейчас", f"ta:purge:{a}"),
             B("📟 Нагрузка сейчас", f"ld:show:{a}"),
             B("🗑 Удалить доступ", f"ta:del:{a}"), B("↩️ К доступам теста", f"ta:menu:{acc['test_id']}")]
    await _show(target, ct.summary_text(acc), KB(*rows))


@router.callback_query(F.data.startswith("ta:open:"), IsAdmin())
async def cb_open(call: CallbackQuery, state: FSMContext):
    await state.clear()
    acc = _acc(call.data)
    if acc and acc["status"] == "draft":
        ct.activate(acc["id"])
    await call.answer()
    await show_open(call, int(call.data.split(":")[2]))


@router.callback_query(F.data.startswith("ta:sf:"), IsAdmin())
async def cb_switch_fmt(call: CallbackQuery):
    acc = _acc(call.data)
    ct.update(acc["id"], fmt="text" if acc.get("fmt") == "image" else "image")
    await call.answer("Формат вопросов изменён — со следующего вопроса.")
    await show_open(call, acc["id"])


@router.callback_query(F.data.startswith("ta:sp:"), IsAdmin())
async def cb_set_period(call: CallbackQuery):
    await call.answer()
    await step_period(call, int(call.data.split(":")[2]))


@router.callback_query(F.data.startswith("ta:sa:"), IsAdmin())
async def cb_set_attempts(call: CallbackQuery):
    await call.answer()
    await step_attempts(call, int(call.data.split(":")[2]))


@router.callback_query(F.data.startswith("ta:st:"), IsAdmin())
async def cb_set_minutes(call: CallbackQuery):
    await call.answer()
    await step_minutes(call, int(call.data.split(":")[2]))


@router.callback_query(F.data.startswith("ta:sm:"), IsAdmin())
async def cb_set_mistakes(call: CallbackQuery):
    await call.answer()
    await step_mistakes(call, int(call.data.split(":")[2]))


@router.callback_query(F.data.startswith("ta:close:"), IsAdmin())
async def cb_close(call: CallbackQuery, bot: Bot):
    acc = _acc(call.data)
    ct.close(acc["id"])
    await call.answer("🔒 Доступ закрыт. Незаконченные попытки завершаются, ответы сохраняются. "
                      "Итоговый рейтинг придёт файлом.", show_alert=True)
    _audit(call, "close", acc)
    # v113: в фоне и параллельно — при 2000 участниках закрытие не держит кнопку минутами
    asyncio.ensure_future(ct.close_and_finish(bot, acc["id"], "closed"))
    await show_open(call, acc["id"])


@router.callback_query(F.data.startswith("ta:pub:"), IsAdmin())
async def cb_publish(call: CallbackQuery, bot: Bot):
    acc = _acc(call.data)
    if acc["status"] == "draft":
        ct.activate(acc["id"])
        acc = ct.get(acc["id"])
    if acc["kind"] != "channel":
        rows = [B(f"📢 {c['title'] or c['chat_id']}", f"ta:pubto:{acc['id']}:{c['chat_id']}") for c in ct.channels()]
        await call.answer()
        await _show(call, "📢 В какой канал опубликовать?" if rows else
                    "Каналов нет. Добавьте канал через «➕ Предоставить доступ» → «📢 Подписчикам канала».",
                    KB(*rows, B("↩️ Назад", f"ta:open:{acc['id']}")))
        return
    ok, res = await ct.publish(bot, acc)
    await call.answer("✅ Опубликовано в канале" if ok else res, show_alert=True)
    await show_open(call, acc["id"])


@router.callback_query(F.data.startswith("ta:pubto:"), IsAdmin())
async def cb_publish_to(call: CallbackQuery, bot: Bot):
    _, _, acc_id, chat = call.data.split(":")
    ok, res = await ct.publish(bot, ct.get(int(acc_id)), int(chat))
    await call.answer("✅ Опубликовано" if ok else res, show_alert=True)
    await show_open(call, int(acc_id))


@router.callback_query(F.data.startswith("ta:link:"), IsAdmin())
async def cb_link(call: CallbackQuery):
    acc = _acc(call.data)
    if acc["status"] == "draft":
        ct.activate(acc["id"])
        acc = ct.get(acc["id"])
    await call.answer()
    note = ("Ссылка сама доступа не даёт: бот пустит только участников канала."
            if acc["kind"] == "channel" else "По этой ссылке тест откроется любому.")
    await call.message.answer(f"🔗 Ссылка на тест:\n{ct.deep_link(acc)}\n\n{note}", disable_web_page_preview=True,
                              reply_markup=KB(B("↩️ К доступу", f"ta:open:{acc['id']}")))


@router.callback_query(F.data.startswith("ta:extra:"), IsAdmin())
async def cb_extra(call: CallbackQuery, state: FSMContext):
    acc = _acc(call.data)
    await state.set_state(CTStates.extra)
    await state.update_data(ct_acc=acc["id"])
    await call.answer()
    await _show(call, "➕ Кому дать ещё одну попытку? Пришлите @username или Telegram ID ученика.",
                KB(B("❌ Отмена", f"ta:open:{acc['id']}")))


@router.message(CTStates.extra, IsAdmin())
async def msg_extra(message: Message, state: FSMContext):
    acc_id = (await state.get_data()).get("ct_acc")
    txt = (message.text or "").strip().lstrip("@")
    u = (db.fetchone("SELECT tg_id, username, first_name FROM users WHERE tg_id=?", (int(txt),)) if txt.isdigit()
         else db.fetchone("SELECT tg_id, username, first_name FROM users WHERE LOWER(username)=LOWER(?)", (txt,)))
    if not u:
        await message.answer("⚠️ Такого ученика нет в боте. Пришлите @username или ID.",
                             reply_markup=KB(B("❌ Отмена", f"ta:open:{acc_id}")))
        return
    await state.clear()
    ct.give_extra(acc_id, u["tg_id"], 1)
    acc = ct.get(acc_id)
    await message.answer(f"✅ {utils.escape_html('@' + u['username'] if u.get('username') else u.get('first_name') or '')} "
                         f"получил ещё одну попытку (всего: {ct.allowed_attempts(acc, u['tg_id']) or 'без ограничений'}).",
                         reply_markup=KB(B("↩️ К доступу", f"ta:open:{acc_id}")))


@router.callback_query(F.data.startswith("ta:xls:"), IsAdmin())
async def cb_xls(call: CallbackQuery):
    acc = _acc(call.data)
    res = await asyncio.to_thread(ct.results_xlsx, acc["id"])
    if not res:
        await call.answer("Пока никто не проходил.", show_alert=True)
        return
    blob, name, n = res
    await call.answer("Готовлю файл…")
    await call.message.answer_document(BufferedInputFile(blob, filename=name),
                                       caption=f"📊 Рейтинг: {n} учеников. Листы: «Рейтинг» (лучшая попытка, при равных "
                                               f"баллах — кто быстрее), «Все попытки», «Вопросы».")


@router.callback_query(F.data.startswith("ta:stat:"), IsAdmin())
async def cb_stat(call: CallbackQuery):
    acc = _acc(call.data)
    text = await asyncio.to_thread(ct.analytics_text, acc["id"])
    await call.answer()
    await call.message.answer(text, parse_mode="HTML", reply_markup=KB(B("↩️ К доступу", f"ta:open:{acc['id']}")))


@router.callback_query(F.data.startswith("ta:del:"), IsAdmin())
async def cb_del(call: CallbackQuery):
    acc = _acc(call.data)
    await call.answer()
    await _show(call, "🗑 Удалить этот доступ? Ссылка перестанет работать. Результаты учеников останутся в базе.",
                KB(B("🗑 Да, удалить", f"ta:delok:{acc['id']}"), B("↩️ Нет", f"ta:open:{acc['id']}")))


@router.callback_query(F.data.startswith("ta:delok:"), IsAdmin())
async def cb_delok(call: CallbackQuery, bot: Bot):
    acc = _acc(call.data)
    ct.update(acc["id"], status="deleted", closed_at=ct.iso(ct.now()))
    _audit(call, "delete", acc)
    asyncio.ensure_future(ct.close_and_finish(bot, acc["id"], "closed"))
    await call.answer("Удалено.")
    await _show(call, "🗑 Доступ удалён.", KB(B("↩️ К доступам теста", f"ta:menu:{acc['test_id']}")))


# ===================== ученик =====================

async def on_start(message: Message, code: str, user: dict) -> None:
    """/start ct_<код> — проверка доступа и кнопка «Начать тестирование»."""
    # v113: под нагрузкой ответ приходит не сразу, и ученик жмёт /start снова и снова — отвечаем один раз
    key = (code, message.from_user.id)
    t_prev = _welcome_pending.get(key)
    if t_prev and time.time() - t_prev < 120:
        return
    _welcome_pending[key] = time.time()
    try:
        await _on_start(message, code, user)
    finally:
        _welcome_pending.pop(key, None)


_welcome_pending: dict = {}


async def _on_start(message: Message, code: str, user: dict) -> None:
    acc = ct.by_code(code)
    state, text = await ct.check(message.bot, acc, user)
    if state == "ok":
        await message.answer(ct.welcome_text(acc, user), parse_mode="HTML",
                             reply_markup=KB(B("🚀 Начать тестирование", f"ctgo:{acc['id']}")))
    elif state == "continue":
        await message.answer(text, reply_markup=KB(B("▶️ Продолжить тестирование", f"ctgo:{acc['id']}")))
    else:
        await message.answer(text)          # без кнопок и без названия канала


@router.callback_query(F.data.startswith("ctgo:"))
async def cb_go(call: CallbackQuery, user: dict):
    acc = ct.get(int(call.data.split(":")[1]))
    key = (acc["id"] if acc else 0, call.from_user.id)
    lock = _start_locks.setdefault(key, asyncio.Lock())
    if lock.locked():
        await call.answer()
        return
    async with lock:
        u = utils.get_user_by_tg(call.from_user.id) or user
        ok, res = await ct.start_attempt(call.bot, acc, u, call.message.chat.id)
        if not ok:
            await call.answer()
            await call.message.answer(res)
            return
        await call.answer("🚀 Поехали!")
        try:
            await call.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass


@router.callback_query(F.data.startswith("ctm:"))
async def cb_mistakes_show(call: CallbackQuery):
    """v114: разбор — один раз, 10 минут после теста, пока открыт доступ. Отметка ставится сразу,
    до отправки: двойное нажатие и вторая вкладка второй раз ничего не пришлют."""
    aid = int(call.data.split(":")[1])
    ok, why = ct.claim_mistakes(aid, call.from_user.id)
    if not ok:
        await call.answer(why, show_alert=True)
        await _drop_mistakes_button(call, aid)
        return
    await call.answer("Готовлю разбор…")
    await _drop_mistakes_button(call, aid)
    msg = await ct.send_mistakes(call.bot, aid, call.from_user.id, claimed=True)
    if msg:
        await call.message.answer(msg)


async def _drop_mistakes_button(call, attempt_id: int) -> None:
    """Кнопка «📝 Посмотреть ошибки» исчезает из итога после использования или конца срока."""
    try:
        kb = call.message.reply_markup
        if not kb:
            return
        rows = [[b for b in row if not (b.callback_data or "").startswith("ctm:")] for row in kb.inline_keyboard]
        rows = [r for r in rows if r]
        await call.message.edit_reply_markup(reply_markup=InlineKeyboardMarkup(inline_keyboard=rows) if rows else None)
    except Exception:
        pass


@router.callback_query(F.data.startswith("ctr:"))
async def cb_rank(call: CallbackQuery):
    aid = int(call.data.split(":")[1])
    a = db.fetchone("SELECT a.id, u.tg_id FROM test_attempts a JOIN users u ON u.id=a.user_id WHERE a.id=?", (aid,))
    if not a or a["tg_id"] != call.from_user.id:
        await call.answer()
        return
    text, kb = ct.result_text(aid)
    await call.answer("Место обновлено")
    try:
        await call.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
    except Exception:
        pass


# ===================== v113: удалить у всех сейчас =====================

def _audit(call, action: str, acc: dict, details: str = "") -> None:
    try:
        from services import trash
        trash.audit(call.from_user.id, None, "bot", f"access_{action}", "test_access",
                    f"доступ #{acc['id']} к тесту #{acc['test_id']}", acc["id"], details)
    except Exception:
        pass


def _purge_screen(scope: str, ref_id: int) -> tuple:
    c = ct.purge_counts(scope, ref_id)
    back = f"ta:open:{ref_id}" if scope == "access" else f"ta:menu:{ref_id}"
    go = "ta:pgo" if scope == "access" else "ta:tpgo"
    text = ["🧹 <b>Удалить вопросы теста у всех учеников сейчас?</b>", "",
            "Бот удалит из переписки с каждым учеником вопросы, картинки, опросы и разбор ошибок этого теста — "
            "не дожидаясь 24 часов.", "",
            f"📨 Сообщений теста в переписках: {c['wait']}",
            f"👥 У учеников: {c['people_wait']}"]
    if c["done"]:
        text.append(f"🗑 Уже удалено раньше: {c['done']}")
    rows = []
    if c["active"]:
        text += ["", f"▶️ Сейчас проходят: <b>{c['active']}</b>. Их тест не прерываем: их сообщения удалятся "
                     "сразу, как только они закончат. Или можно завершить их попытки сейчас (ответы сохранятся)."]
    text += ["", "✅ Результаты, ответы, рейтинг и сами вопросы в базе остаются."]
    if c["wait"] or c["active"]:
        rows.append(B("🧹 Да, удалить у всех", f"{go}:{ref_id}:0"))
        if c["active"]:
            rows.append(B(f"⏹ Завершить {c['active']} идущих и удалить у всех", f"{go}:{ref_id}:1"))
    else:
        text += ["", "Удалять нечего."]
    rows.append(B("↩️ Назад", back))
    return "\n".join(text), KB(*rows)


@router.callback_query(F.data.startswith("ta:purge:"), IsAdmin())
async def cb_purge(call: CallbackQuery):
    acc = _acc(call.data)
    await call.answer()
    text, kb = await asyncio.to_thread(_purge_screen, "access", acc["id"])
    await _show(call, text, kb)


@router.callback_query(F.data.startswith("ta:tpurge:"), IsAdmin())
async def cb_tpurge(call: CallbackQuery):
    test_id = int(call.data.split(":")[2])
    await call.answer()
    text, kb = await asyncio.to_thread(_purge_screen, "test", test_id)
    await _show(call, text, kb)


@router.callback_query(F.data.startswith("ta:pgo:") | F.data.startswith("ta:tpgo:"), IsAdmin())
async def cb_purge_go(call: CallbackQuery, bot: Bot):
    parts = call.data.split(":")
    scope = "access" if parts[1] == "pgo" else "test"
    ref_id, include_active = int(parts[2]), parts[3] == "1"
    await call.answer("🧹 Удаляю у всех…")
    _purge_busy[(scope, ref_id)] = True

    async def run():
        try:
            await ct.request_purge(bot, scope, ref_id, call.from_user.id, include_active,
                                   notify_chat=call.message.chat.id)
        except Exception as e:
            log.warning("удаление у всех %s %s: %s", scope, ref_id, e)
        finally:
            _purge_busy.pop((scope, ref_id), None)
    asyncio.ensure_future(run())
    await asyncio.sleep(1.0)
    await _purge_progress(call, scope, ref_id)


_purge_busy: dict = {}


async def _purge_progress(call, scope: str, ref_id: int) -> None:
    text = await asyncio.to_thread(ct.purge_report, scope, ref_id)
    if _purge_busy.get((scope, ref_id)):
        text += "\n\n⏳ Идёт подготовка (завершение попыток)…"
    back = f"ta:open:{ref_id}" if scope == "access" else f"ta:menu:{ref_id}"
    await _show(call, text + "\n\nКогда закончу — пришлю итог отдельным сообщением.",
                KB(B("🔄 Обновить", f"ta:pst:{scope[0]}:{ref_id}"), B("↩️ Назад", back)))


@router.callback_query(F.data.startswith("ta:pst:"), IsAdmin())
async def cb_purge_status(call: CallbackQuery):
    parts = call.data.split(":")
    scope = "access" if parts[2] == "a" else "test"
    await call.answer()
    await _purge_progress(call, scope, int(parts[3]))


# ===================== v113: нагрузка сейчас =====================

@router.callback_query(F.data.startswith("ld:"), IsAdmin())
async def cb_load(call: CallbackQuery):
    """«📟 Нагрузка сейчас». ld:show|boost|trim:<доступ или 0>; v122: ld:mute|unmute:<вид тревоги>."""
    from services import load_monitor, tg_flow
    parts = call.data.split(":")
    act = parts[1] if len(parts) > 1 else "show"
    back = parts[2] if len(parts) > 2 and act not in ("mute", "unmute") else "0"
    if act == "boost":
        if not utils.is_owner(call.from_user.id):
            await call.answer("Только владелец.", show_alert=True)
            return
        on = not tg_flow._boost_allowed()
        tg_flow.set_boost(on)
        try:
            from services import trash
            trash.audit(call.from_user.id, None, "bot", "paid_boost", "settings", "платное ускорение", None,
                        "включено" if on else "выключено")
        except Exception:
            pass
        await call.answer("⚡ Платное ускорение включено" if on else "Платное ускорение выключено", show_alert=True)
    elif act == "trim":
        res = await load_monitor.trim_memory()
        await call.answer(f"🧹 Память: было {res.get('before')} МБ, стало {res.get('after')} МБ.", show_alert=True)
    elif act in ("mute", "unmute"):
        kind = parts[2] if len(parts) > 2 else "mem"
        name = load_monitor.KIND_NAMES.get(kind, kind)
        if act == "mute":
            await asyncio.to_thread(load_monitor.set_mute, kind, None if kind == "mem" else 24)
            await call.answer(f"🔕 Тревоги {name} больше не придут" if kind == "mem"
                              else f"🔕 Тревоги {name} не придут сутки", show_alert=True)
        else:
            await asyncio.to_thread(load_monitor.unmute, kind)
            await call.answer(f"🔔 Тревоги {name} снова включены", show_alert=True)
        try:
            from services import trash
            trash.audit(call.from_user.id, None, "bot", "load_alert_" + act, "settings", f"тревоги {name}", None,
                        "выключены" if act == "mute" else "включены")
        except Exception:
            pass
    else:
        await call.answer()
    text = await asyncio.to_thread(load_monitor.status_text)
    text += ("\n\n<i>⚡ Платное ускорение: когда вопросов в очереди больше 40, Telegram пропускает их сверх лимита "
             "~30 сообщений/с за 0,1 звезды Telegram за сообщение (звёзды — на балансе бота). Нет звёзд — "
             "выключится само.</i>")
    rows = [B("🔄 Обновить", f"ld:show:{back}"), B("🧹 Освободить память", f"ld:trim:{back}")]
    mem_muted = await asyncio.to_thread(load_monitor.is_muted, "mem")
    rows.append(B("🔔 Снова присылать тревоги о памяти" if mem_muted else "🔕 Не присылать тревоги о памяти",
                  "ld:unmute:mem" if mem_muted else "ld:mute:mem"))
    others = [k for k in load_monitor.KIND_NAMES if k != "mem"]
    for k in others:
        if await asyncio.to_thread(load_monitor.is_muted, k):
            rows.append(B(f"🔔 Снова присылать тревоги {load_monitor.KIND_NAMES[k]}", f"ld:unmute:{k}"))
    if utils.is_owner(call.from_user.id):
        rows.append(B("⚡ Выключить платное ускорение" if tg_flow._boost_allowed() else "⚡ Включить платное ускорение",
                      f"ld:boost:{back}"))
    if back != "0":
        rows.append(B("↩️ К доступу", f"ta:open:{back}"))
    else:
        rows.append(B("↩️ В админ-панель", "m:admin"))
    await _show(call, text, KB(*rows))


# ===================== v114: «👥 Провести в групповом чате» =====================

def _gr(call_data: str) -> dict:
    from services import group_runs as grs
    return grs.get(int(call_data.split(":")[2])) or {}


@router.callback_query(F.data.startswith("gr:new:"), IsAdmin())
async def gr_new(call: CallbackQuery, state: FSMContext):
    from services import group_runs as grs
    await state.clear()
    test_id = int(call.data.split(":")[2])
    run_id = grs.create(test_id, call.from_user.id)
    groups = grs.known_groups()
    rows = [B(f"💬 {(g.get('title') or str(g['chat_id']))[:40]}", f"gr:g:{run_id}:{g['chat_id']}") for g in groups]
    text = (f"👥 <b>Где провести тестирование «{_test_title(test_id)}»?</b>\n\nВыберите группу. Здесь группы, где "
            "есть бот. Нужной нет — добавьте бота в группу (лучше администратором) и напишите там любое сообщение.")
    plan = grs.planned(test_id)
    if plan:
        text += "\n\n<b>Уже запланировано:</b>"
        for r in plan:
            text += f"\n• {utils.escape_html(r.get('chat_title') or str(r['chat_id']))} — {ct.when(ct.parse(r['start_at']))}"
            rows.append(B(f"❌ Отменить: {(r.get('chat_title') or '')[:25]} {ct.hm(ct.parse(r['start_at']))}",
                          f"gr:x:{r['id']}"))
    if not groups:
        text += "\n\n⚠️ Бот пока не видел ни одной группы."
    rows.append(B("👤 В личке с ботом (доступ по каналу / ссылке)", f"ta:new:{test_id}"))
    rows.append(B("↩️ К тесту", f"admtest:{test_id}"))
    await call.answer()
    await _show(call, text, KB(*rows))


@router.callback_query(F.data.startswith("gr:g:"), IsAdmin())
async def gr_group(call: CallbackQuery, bot: Bot):
    from services import group_runs as grs
    run = _gr(call.data)
    chat_id = int(call.data.split(":")[3])
    g = db.fetchone("SELECT title FROM known_groups WHERE chat_id=?", (chat_id,)) or {}
    present, admin, note = await grs.bot_rights(bot, chat_id)
    grs.update(run["id"], chat_id=chat_id, chat_title=g.get("title") or "")
    await call.answer()
    if not present:
        await _show(call, note, KB(B("🔄 Проверить снова", call.data), B("↩️ Назад", f"gr:new:{run['test_id']}")))
        return
    # v124: вопроса «картинками или опросами» больше нет — в чатах всегда квиз-опросы Telegram
    grs.update(run["id"], fmt="text")
    await _ask_tpq(call, run, f"{note}\n\n📊 Вопросы придут квиз-опросами Telegram.\n\n")


async def _ask_tpq(call: CallbackQuery, run: dict, head: str = "") -> None:
    cur = int(run.get("tpq") or 30)
    opts = sorted({10, 15, 20, 30, 45, 60, cur})
    await _show(call, f"{head}⏱ <b>Сколько секунд на каждый вопрос?</b>",
                KB([InlineKeyboardButton(text=(f"✅ {v}" if v == cur else str(v)), callback_data=f"gr:t:{run['id']}:{v}")
                    for v in opts[:4]],
                   [InlineKeyboardButton(text=(f"✅ {v}" if v == cur else str(v)), callback_data=f"gr:t:{run['id']}:{v}")
                    for v in opts[4:]],
                   B("↩️ Назад", f"gr:new:{run['test_id']}")))


@router.callback_query(F.data.startswith("gr:f:"), IsAdmin())
async def gr_fmt(call: CallbackQuery):
    """Кнопка из старого сообщения (до v124): формат всегда «опросы»."""
    from services import group_runs as grs
    run = _gr(call.data)
    grs.update(run["id"], fmt="text")
    await call.answer("📊 В чатах тесты идут только квиз-опросами Telegram")
    await _ask_tpq(call, run)


@router.callback_query(F.data.startswith("gr:t:"), IsAdmin())
async def gr_tpq(call: CallbackQuery):
    from services import group_runs as grs
    run = _gr(call.data)
    grs.update(run["id"], tpq=max(5, min(600, int(call.data.split(":")[3]))))
    await call.answer()
    await _show(call, "📝 <b>Разрешить участникам посмотреть свои ошибки?</b>\n\nТолько в личке с ботом (в чате ответы "
                      "не раскрываются), один раз, в течение 10 минут после окончания теста.",
                KB(B("✅ Разрешить", f"gr:m:{run['id']}:allow"), B("❌ Запретить", f"gr:m:{run['id']}:deny")))


@router.callback_query(F.data.startswith("gr:m:"), IsAdmin())
async def gr_mistakes(call: CallbackQuery):
    from services import group_runs as grs
    run = _gr(call.data)
    grs.update(run["id"], mistakes="deny" if call.data.endswith(":deny") else "allow")
    await call.answer()
    r = run["id"]
    await _show(call, "🚀 <b>Когда начать?</b>\n\nВ это время бот откроет в группе лобби теста.",
                KB([InlineKeyboardButton(text="Сейчас", callback_data=f"gr:s:{r}:0"),
                    InlineKeyboardButton(text="через 5 мин", callback_data=f"gr:s:{r}:5"),
                    InlineKeyboardButton(text="через 15 мин", callback_data=f"gr:s:{r}:15")],
                   [InlineKeyboardButton(text="через 30 мин", callback_data=f"gr:s:{r}:30"),
                    InlineKeyboardButton(text="через 1 час", callback_data=f"gr:s:{r}:60")],
                   B("✏️ Указать время (например 20:00 или 06.12 20:00)", f"gr:s:{r}:c")))


async def _gr_summary(target, run_id: int):
    from services import group_runs as grs
    run = grs.get(run_id)
    st = ct.parse(run.get("start_at"))
    now_ = st is None or st <= ct.now() + timedelta(seconds=5)
    await _show(target, grs.summary(run) + "\n\nВсё верно?",
                KB(B("🚀 Запустить сейчас" if now_ else "✅ Запланировать", f"gr:ok:{run_id}"),
                   B("✏️ Изменить формат и время", f"gr:g:{run_id}:{run['chat_id']}"),
                   B("❌ Отмена", f"gr:x:{run_id}")))


@router.callback_query(F.data.startswith("gr:s:"), IsAdmin())
async def gr_start(call: CallbackQuery, state: FSMContext):
    from services import group_runs as grs
    run = _gr(call.data)
    v = call.data.split(":")[3]
    await call.answer()
    if v == "c":
        await state.set_state(CTStates.group_start)
        await state.update_data(gr_run=run["id"])
        await _show(call, "✏️ Напишите время старта по Казахстану: <code>20:00</code> (сегодня, а если уже прошло — "
                          "завтра) или <code>06.12 20:00</code>.", KB(B("❌ Отмена", f"gr:x:{run['id']}")))
        return
    grs.update(run["id"], start_at=ct.iso(ct.now() + timedelta(minutes=int(v))) if int(v) else None)
    await _gr_summary(call, run["id"])


@router.message(CTStates.group_start, IsAdmin())
async def gr_start_text(message: Message, state: FSMContext):
    from services import group_runs as grs
    run_id = (await state.get_data()).get("gr_run")
    at = grs.parse_start(message.text or "")
    if not at:
        await message.answer("⚠️ Не понял время. Пример: 20:00 или 06.12 20:00")
        return
    await state.clear()
    grs.update(run_id, start_at=ct.iso(at))
    await _gr_summary(message, run_id)


@router.callback_query(F.data.startswith("gr:ok:"), IsAdmin())
async def gr_ok(call: CallbackQuery, bot: Bot):
    from services import group_runs as grs
    run = _gr(call.data)
    st = ct.parse(run.get("start_at"))
    try:
        from services import trash
        trash.audit(call.from_user.id, None, "bot", "group_run", "test", f"тест #{run['test_id']} в чате {run['chat_id']}",
                    run["id"], f"формат {run.get('fmt')}, {run.get('tpq')} с, старт {run.get('start_at') or 'сразу'}")
    except Exception:
        pass
    if st and st > ct.now() + timedelta(seconds=5):
        grs.update(run["id"], status="planned")
        await call.answer("✅ Запланировано", show_alert=False)
        await _show(call, f"✅ Запланировано: {ct.when(st)} бот откроет тест в группе "
                          f"«{utils.escape_html(run.get('chat_title') or '')}». Перед стартом ничего делать не нужно.",
                    KB(B("↩️ К тесту", f"admtest:{run['test_id']}")))
        return
    await call.answer("Запускаю…")
    ok, text = await grs.start_run(bot, run)
    if not ok and (grs.get(run["id"]) or {}).get("status") == "draft":
        grs.update(run["id"], status="planned", start_at=ct.iso(ct.now()))     # группа занята — запустим, когда освободится
    await _show(call, text, KB(B("↩️ К тесту", f"admtest:{run['test_id']}")))


@router.callback_query(F.data.startswith("gr:x:"), IsAdmin())
async def gr_cancel(call: CallbackQuery):
    from services import group_runs as grs
    run = _gr(call.data)
    if run and run.get("status") in ("draft", "planned"):
        grs.update(run["id"], status="cancelled")
    await call.answer("Отменено")
    await _show(call, "❌ Запуск в группе отменён.", KB(B("↩️ К тесту", f"admtest:{run.get('test_id')}")))
