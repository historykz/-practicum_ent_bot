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
                               B("↩️ К тесту", f"admtest:{test_id}")))


@router.callback_query(F.data.startswith("ta:new:"), IsAdmin())
async def cb_new(call: CallbackQuery):
    test_id = int(call.data.split(":")[2])
    await call.answer()
    await _show(call, f"🔑 <b>Кому предоставить доступ к тестированию «{_test_title(test_id)}»?</b>",
                KB(B("👤 Конкретному пользователю", "opens:grant"),
                   B("📢 Подписчикам канала", f"ta:ch:{test_id}"),
                   B("👥 Всем пользователям (по ссылке)", f"ta:mk:{test_id}:all"),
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
                        "правильный (картинкой со знаком, если тест картинками).",
                KB(B("✅ Разрешить", f"ta:m:{acc_id}:allow"), B("❌ Запретить", f"ta:m:{acc_id}:deny"),
                   B("⏳ Ограничить время просмотра", f"ta:m:{acc_id}:timed"),
                   B("🔒 После окончания срока доступа", f"ta:m:{acc_id}:after_end"),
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
        await _show(call, "⏳ <b>Сколько времени после теста можно смотреть ошибки?</b>\nПотом сообщения удалятся.",
                    KB([InlineKeyboardButton(text=lab, callback_data=f"ta:mt:{acc_id}:{m}")
                        for lab, m in (("30 мин", 30), ("1 час", 60), ("3 часа", 180), ("24 часа", 1440))],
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
    await call.answer("🔒 Доступ закрыт. Незаконченные попытки завершаются, ответы сохраняются.", show_alert=True)
    for a in db.fetchall("SELECT id FROM test_attempts WHERE access_id=? AND status IN "
                         f"({','.join('?' * len(ct.ACTIVE))})", (acc["id"], *ct.ACTIVE)):
        await ct.end_attempt(bot, a["id"], "closed")
    await ct.mark_post_closed(bot, ct.get(acc["id"]))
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
    for a in db.fetchall("SELECT id FROM test_attempts WHERE access_id=? AND status IN "
                         f"({','.join('?' * len(ct.ACTIVE))})", (acc["id"], *ct.ACTIVE)):
        await ct.end_attempt(bot, a["id"], "closed")
    ct.update(acc["id"], status="deleted", closed_at=ct.iso(ct.now()))
    await call.answer("Удалено.")
    await _show(call, "🗑 Доступ удалён.", KB(B("↩️ К доступам теста", f"ta:menu:{acc['test_id']}")))


# ===================== ученик =====================

async def on_start(message: Message, code: str, user: dict) -> None:
    """/start ct_<код> — проверка доступа и кнопка «Начать тестирование»."""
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
    await call.answer("Готовлю разбор…")
    msg = await ct.send_mistakes(call.bot, int(call.data.split(":")[1]), call.from_user.id)
    if msg:
        await call.message.answer(msg)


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
