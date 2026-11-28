"""
Витрина (v104) в боте: заявки с чеком и управление витриной.

• Под чеком новой заявки — «✅ Дать доступ» / «❌ Отклонить». «Дать доступ» — два шага:
  с Premium или без (store:pr), затем галочками ещё предметы витрины (store:ex) или без них
  (store:go). Выбор лежит в самих кнопках — перезапуск бота посередине ничего не теряет.
  То же есть на сайте: Smart ENT → /admin/store. Кто нажал первым — доступ выдаётся один раз.
• Админ-панель → «🛒 Витрина» (stm:*): заявки, курсы на витрине, цены, разделы и уроки,
  показ на витрине, платный/бесплатный, реквизиты Kaspi, менеджер.

Цена одного урока задаётся на трёх уровнях: предмет → раздел → урок. Ниже стоящий
уровень, если задан, важнее: поставили цену разделу — все его уроки стоят столько же,
поставили уроку — только он. «Как у раздела/предмета» возвращает наследование.
Новые уроки, которые появляются в предмете на Smart ENT, на витрине видны сразу.
"""
import asyncio
import html
import logging

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

import database as db
from filters import IsAdmin, IsOwner
from services import store_service as st

router = Router(name="store_admin")
log = logging.getLogger(__name__)
PAGE = 15


class StoreStates(StatesGroup):
    value = State()          # ждём число или текст для поля (что именно — в data)
    photo = State()          # v107: ждём фото курса или раздела (что именно — в data)


def _e(s) -> str:
    return html.escape(str(s or ""))


def _cut(s: str, n: int = 40) -> str:
    s = str(s or "")
    return s if len(s) <= n else s[:n - 1] + "…"


async def _show(call: CallbackQuery, text: str, kb) -> None:
    """Показать экран: правим сообщение, а если это фото чека — шлём новое."""
    try:
        if call.message.photo or call.message.document:
            await call.message.answer(text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
        else:
            await call.message.edit_text(text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
    except Exception:
        await call.message.answer(text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
    try:
        await call.answer()
    except Exception:
        pass


# ===================== заявки: кнопки под чеком =====================

async def on_shop_start(message: Message, token: str) -> None:
    """Покупатель витрины открыл бота по своей ссылке («Мои курсы» → «Открыть бота»)."""
    u = await asyncio.to_thread(st.link_by_token, token, message.chat.id)
    site = st.store_url()
    kb = InlineKeyboardBuilder()
    if site:
        kb.button(text="📚 Мои курсы на сайте", url=f"{site}/my")
    if not u:
        await message.answer("⚠️ Ссылка не подошла. Откройте на сайте «Мои курсы» и нажмите кнопку бота ещё раз.",
                             reply_markup=kb.as_markup() if site else None)
        return

    def _summary():
        courses = st.my_courses(u["tg_id"])
        lessons = st.my_lessons(u["tg_id"])
        pending = [o for o in st.my_orders(u["tg_id"]) if o["status"] == "pending"]
        return courses, lessons, pending

    courses, lessons, pending = await asyncio.to_thread(_summary)
    lines = ["✅ <b>Готово! Этот Telegram привязан к аккаунту на сайте</b>",
             f"{_e(u['display'])} · {_e(u['phone_label'])}", "",
             "Сюда придёт сообщение, как только мы проверим оплату и откроем доступ."]
    if pending:
        lines += ["", "⏳ <b>На проверке:</b>"] + [f"• {_e(o['course_title'])} — {_e(o['what'])}, {o['amount_label']}" for o in pending]
    if courses or lessons:
        lines += ["", "📚 <b>Уже открыто:</b>"] + [f"• {_e(c['title'])} ({_e(c['label'])})" for c in courses]             + [f"• урок «{_e(l['title'])}» ({_e(l['label'])})" for l in lessons]
    lines += ["", "Учиться — на сайте, в «Мои курсы»: там конспекты, видео, задания и тесты."]
    await message.answer("\n".join(lines), parse_mode="HTML", reply_markup=kb.as_markup() if site else None,
                         disable_web_page_preview=True)


async def _mark(call: CallbackQuery, line: str) -> None:
    """Дописать итог под заявкой и убрать кнопки, чтобы не нажали второй раз."""
    msg = call.message
    try:
        if msg.caption is not None:
            await msg.edit_caption(caption=(msg.caption or "") + "\n\n" + line, reply_markup=None)
        else:
            await msg.edit_text((msg.text or "") + "\n\n" + line, reply_markup=None)
    except Exception as e:
        log.info("витрина: не смог обновить сообщение заявки: %s", e)


async def _step(call: CallbackQuery, order: dict, step: str, kb) -> None:
    """Шаг подтверждения: карточка заявки + вопрос, кнопки шага."""
    base, _ = st.order_card(order)
    text = base + "\n\n" + step
    msg = call.message
    try:
        if msg.caption is not None or msg.photo or msg.document:
            await msg.edit_caption(caption=text[:1024], parse_mode="HTML", reply_markup=kb)
        else:
            await msg.edit_text(text, parse_mode="HTML", reply_markup=kb)
    except Exception as e:
        log.info("витрина: шаг заявки: %s", e)
        await msg.answer(text, parse_mode="HTML", reply_markup=kb)


def _term(order: dict) -> str:
    return st.days_label(order.get("access_days") or 0)


async def _pending(call: CallbackQuery, order_id: int):
    o = await asyncio.to_thread(st.get_order, order_id)
    if not o:
        await call.answer("Заявка не найдена", show_alert=True)
        return None
    if o["status"] != "pending":
        await call.answer("Заявка уже закрыта: " + o["status_label"], show_alert=True)
        return None
    return o


@router.callback_query(F.data.startswith("store:ok:"), IsAdmin())
async def cb_approve(call: CallbackQuery):
    """«✅ Дать доступ» → шаг 1: с Premium или без."""
    order_id = int(call.data.split(":")[2])
    o = await _pending(call, order_id)
    if not o:
        return
    kb = InlineKeyboardBuilder()
    kb.button(text=f"💎 С Premium ({_term(o)})", callback_data=f"store:pr:{order_id}:1")
    kb.button(text="Без Premium", callback_data=f"store:pr:{order_id}:0")
    kb.button(text="⬅️ Назад", callback_data=f"store:back:{order_id}")
    kb.adjust(1)
    await _step(call, o, "👉 <b>Шаг 1 из 2. Выдать вместе с покупкой Premium?</b>\n"
                         "Premium открывает предметы по подписке (режим «Премиум») и задания Premium.", kb.as_markup())
    await call.answer()


def _extras_kb(order_id: int, prem: int, mask: int, cands: list):
    kb = InlineKeyboardBuilder()
    for i, c in enumerate(cands):
        on = bool(mask >> i & 1)
        kb.button(text=f"{'☑️' if on else '⬜'} {_cut(c['title'], 40)}", callback_data=f"store:ex:{order_id}:{prem}:{mask ^ (1 << i)}")
    n = bin(mask).count("1")
    kb.button(text=f"✅ Дать доступ{f' (+{n} предм.)' if n else ''}", callback_data=f"store:go:{order_id}:{prem}:{mask}")
    kb.button(text="Без дополнительных предметов", callback_data=f"store:go:{order_id}:{prem}:0")
    kb.button(text="⬅️ Назад", callback_data=f"store:ok:{order_id}")
    kb.adjust(1)
    return kb.as_markup()


def _extras_text(prem: int, order: dict) -> str:
    return (f"Premium: {'💎 да, ' + _term(order) if prem else 'нет'}\n\n"
            "👉 <b>Шаг 2 из 2. Открыть ещё предметы?</b>\n"
            f"Отметьте галочками, срок тот же ({_term(order)}). Или нажмите «Без дополнительных предметов».")


@router.callback_query(F.data.startswith("store:pr:"), IsAdmin())
async def cb_premium(call: CallbackQuery):
    _, _, order_id, prem = call.data.split(":")
    order_id, prem = int(order_id), int(prem)
    o = await _pending(call, order_id)
    if not o:
        return
    cands = await asyncio.to_thread(st.extra_candidates, o["subject_id"])
    if not cands:                             # других курсов на витрине нет — сразу выдаём
        await _finish(call, o, prem, [])
        return
    await _step(call, o, _extras_text(prem, o), _extras_kb(order_id, prem, 0, cands))
    await call.answer()


@router.callback_query(F.data.startswith("store:ex:"), IsAdmin())
async def cb_extra(call: CallbackQuery):
    _, _, order_id, prem, mask = call.data.split(":")
    order_id, prem, mask = int(order_id), int(prem), int(mask)
    o = await _pending(call, order_id)
    if not o:
        return
    cands = await asyncio.to_thread(st.extra_candidates, o["subject_id"])
    try:
        await call.message.edit_reply_markup(reply_markup=_extras_kb(order_id, prem, mask, cands))
    except Exception as e:
        log.info("витрина: галочки: %s", e)
    await call.answer()


@router.callback_query(F.data.startswith("store:go:"), IsAdmin())
async def cb_go(call: CallbackQuery):
    _, _, order_id, prem, mask = call.data.split(":")
    order_id, prem, mask = int(order_id), int(prem), int(mask)
    o = await asyncio.to_thread(st.get_order, order_id)
    if not o:
        await call.answer("Заявка не найдена", show_alert=True)
        return
    cands = await asyncio.to_thread(st.extra_candidates, o["subject_id"])
    extra = [c["id"] for i, c in enumerate(cands) if mask >> i & 1]
    await _finish(call, o, prem, extra)


async def _finish(call: CallbackQuery, o: dict, prem: int, extra: list) -> None:
    days = int(o.get("access_days") or 0)
    res = await asyncio.to_thread(st.approve, o["id"], call.from_user.id, days if prem else None, extra)
    if not res.get("ok"):
        await call.answer(res.get("error") or "Не получилось", show_alert=True)
        return
    done = res["order"]
    if res.get("already"):
        await call.answer("Доступ уже был открыт", show_alert=True)
    else:
        await call.answer("✅ Доступ открыт")
        asyncio.create_task(st.notify_buyer(done["id"]))
    base, kb = st.order_card(done)
    lines = [f"✅ <b>Доступ открыт</b>: {_e(done['what'])} ({_e(done['until_label'] or 'навсегда')})",
             f"💎 Premium: {_e('да, ' + done['premium_label']) if done.get('premium_label') else 'нет'}",
             f"➕ Ещё предметы: {_e(', '.join(done['extra_titles'])) if done.get('extra_titles') else 'нет'}",
             f"Открыл: {_e(call.from_user.full_name)}"]
    text = base + "\n\n" + "\n".join(lines)
    msg = call.message
    try:
        if msg.caption is not None or msg.photo or msg.document:
            await msg.edit_caption(caption=text[:1024], parse_mode="HTML", reply_markup=kb)
        else:
            await msg.edit_text(text, parse_mode="HTML", reply_markup=kb)
    except Exception as e:
        log.info("витрина: итог заявки: %s", e)


@router.callback_query(F.data.startswith("store:back:"), IsAdmin())
async def cb_back(call: CallbackQuery):
    order_id = int(call.data.split(":")[2])
    o = await asyncio.to_thread(st.get_order, order_id)
    if not o:
        await call.answer("Заявка не найдена", show_alert=True)
        return
    base, kb = st.order_card(o)
    try:
        if call.message.caption is not None or call.message.photo or call.message.document:
            await call.message.edit_caption(caption=base[:1024], parse_mode="HTML", reply_markup=kb)
        else:
            await call.message.edit_text(base, parse_mode="HTML", reply_markup=kb)
    except Exception as e:
        log.info("витрина: назад: %s", e)
    await call.answer()


@router.callback_query(F.data.startswith("store:no:"), IsAdmin())
async def cb_reject(call: CallbackQuery):
    order_id = int(call.data.split(":")[2])
    res = await asyncio.to_thread(st.reject, order_id, call.from_user.id, "Оплата не найдена")
    if not res.get("ok"):
        await call.answer(res.get("error") or "Не получилось", show_alert=True)
        return
    await call.answer("Заявка отклонена")
    asyncio.create_task(st.notify_buyer(order_id))
    tg_ok = bool(await asyncio.to_thread(st.buyer_chat, res["order"]["user_tg_id"]))
    await _mark(call, f"❌ Отклонено — {call.from_user.full_name}. Покупатель увидит это в «Мои курсы»"
                + (" и получит сообщение в боте." if tg_ok else "."))


# ===================== главное меню витрины =====================

def _home_sync() -> tuple:
    c = st.counts()
    k = st.kaspi()
    url = st.store_url()
    on = st.courses()
    text = ("🛒 <b>Витрина</b>\n\n"
            f"Адрес: {_e(url) if url else '❗ не указан — нажмите «🌐 Адрес витрины»'}\n"
            f"Курсов на витрине: <b>{len(on)}</b>\n"
            f"Заявок ждут проверки: <b>{c['pending']}</b>\n"
            f"Оплачено заявок: {c['approved']} · получено {c['money']} · покупателей {c['buyers']}\n"
            f"Kaspi: {'✅ реквизиты указаны' if k['any'] else '❗ реквизиты не указаны'}\n"
            f"Число видео и тестов на витрине: {'👁 показано' if st.show_counts() else '🙈 скрыто'}\n\n"
            "Новые уроки предметов на витрине появляются сами. Здесь — показ, цены и платность.")
    kb = InlineKeyboardBuilder()
    kb.button(text=f"📋 Заявки ({c['pending']})", callback_data="stm:orders")
    kb.button(text="📚 Курсы, разделы, уроки, цены", callback_data="stm:courses")
    kb.button(text="💳 Реквизиты Kaspi", callback_data="stm:pay")
    kb.button(text="💬 Менеджер", callback_data="stm:mgr")
    kb.button(text="🌐 Адрес витрины", callback_data="stm:set:sh:0")
    all_paid = bool(on) and all(c.get("no_free") for c in on)
    kb.button(text="🆓 Пробные как на Smart ENT (все курсы)" if all_paid else "🔒 Все уроки платные (все курсы)",
              callback_data="stm:nfa:0" if all_paid else "stm:nfa:1")
    kb.button(text="🙈 Скрыть число видео и тестов" if st.show_counts() else "👁 Показать число видео и тестов",
              callback_data="stm:cnt")
    if url:
        kb.button(text="🌐 Открыть витрину", url=url)
    kb.button(text="⬅️ Админ-панель", callback_data="m:admin")
    kb.adjust(1)
    return text, kb.as_markup()


@router.callback_query(F.data.startswith("stm:nfa:"), IsOwner())
async def cb_no_free_all(call: CallbackQuery, state: FSMContext):
    on = call.data.endswith(":1")
    n = await asyncio.to_thread(st.set_no_free_all, on)
    await call.answer(("🔒 Готово: на витрине все уроки платные, пробных нет. Курсов: " if on else
                       "🆓 Готово: пробные уроки снова как на Smart ENT. Курсов: ") + str(n), show_alert=True)
    await cb_home(call, state)


@router.callback_query(F.data == "stm:cnt", IsOwner())
async def cb_counts(call: CallbackQuery, state: FSMContext):
    on = not await asyncio.to_thread(st.show_counts)
    await asyncio.to_thread(st.save_settings, {"store_show_counts": "1" if on else ""})
    await call.answer("👁 Число видео и тестов показано на витрине" if on else "🙈 Число видео и тестов скрыто")
    await cb_home(call, state)


@router.callback_query(F.data == "stm:home", IsOwner())
async def cb_home(call: CallbackQuery, state: FSMContext):
    await state.clear()
    text, kb = await asyncio.to_thread(_home_sync)
    await _show(call, text, kb)


@router.message(Command("store"), IsOwner())
async def cmd_store(message: Message, state: FSMContext):
    await state.clear()
    text, kb = await asyncio.to_thread(_home_sync)
    await message.answer(text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)


# ===================== заявки =====================

@router.callback_query(F.data == "stm:orders", IsOwner())
async def cb_orders(call: CallbackQuery):
    orders = await asyncio.to_thread(st.orders, "pending", 10)
    if not orders:
        kb = InlineKeyboardBuilder()
        kb.button(text="⬅️ Витрина", callback_data="stm:home")
        await _show(call, "📋 Заявок, которые ждут проверки, нет.", kb.as_markup())
        return
    await call.answer()
    await call.message.answer(f"📋 Ждут проверки: {len(orders)}. Каждая — с чеком и кнопками ниже.")
    for o in orders:
        try:
            await st.send_order(call.bot, call.from_user.id, o)
        except Exception as e:
            log.warning("витрина: заявка %s в бота: %s", o["id"], e)
    kb = InlineKeyboardBuilder()
    kb.button(text="⬅️ Витрина", callback_data="stm:home")
    await call.message.answer("Это все заявки на проверке.", reply_markup=kb.as_markup())


# ===================== курсы =====================

def _courses_sync() -> tuple:
    rows = [c for c in st.admin_courses() if c["configured"]]
    text = ["📚 <b>Курсы витрины</b>\n", "✅ — на витрине, ⛔ — скрыт. Нажмите на курс, чтобы настроить цены, разделы и уроки.\n"]
    kb = InlineKeyboardBuilder()
    for c in rows:
        mark = "✅" if c["enabled"] else "⛔"
        kb.button(text=f"{mark} {_cut(c['title'], 34)} · {st.money(c['price'])}", callback_data=f"stm:c:{c['id']}")
    kb.button(text="➕ Добавить предмет на витрину", callback_data="stm:add")
    kb.button(text="⬅️ Витрина", callback_data="stm:home")
    kb.adjust(1)
    return "\n".join(text), kb.as_markup()


@router.callback_query(F.data == "stm:courses", IsOwner())
async def cb_courses(call: CallbackQuery, state: FSMContext):
    await state.clear()
    text, kb = await asyncio.to_thread(_courses_sync)
    await _show(call, text, kb)


@router.callback_query(F.data == "stm:add", IsOwner())
async def cb_add(call: CallbackQuery):
    rows = await asyncio.to_thread(st.admin_courses)
    kb = InlineKeyboardBuilder()
    for c in rows:
        if c["enabled"]:
            continue
        kb.button(text=f"➕ {_cut(c['title'], 36)} ({c['lessons_n']})", callback_data=f"stm:on:{c['id']}")
    kb.button(text="⬅️ Курсы", callback_data="stm:courses")
    kb.adjust(1)
    await _show(call, "➕ <b>Какой предмет показать на витрине?</b>\nВ скобках — сколько в нём уроков.", kb.as_markup())


@router.callback_query(F.data.startswith("stm:on:"), IsOwner())
async def cb_on(call: CallbackQuery):
    sid = int(call.data.split(":")[2])
    await asyncio.to_thread(st.set_course_field, sid, "enabled", True)
    await call.answer("Предмет на витрине. Укажите цену курса.", show_alert=False)
    await _course_screen(call, sid)


def _course_sync(sid: int) -> tuple:
    subj = db.fetchone("SELECT id, title FROM subjects WHERE id=?", (sid,))
    cr = st.course_row(sid) or {}
    secs = st._lesson_rows(sid, with_hidden=True)
    les = [l for s in secs for l in s["lessons"]]
    shown = [l for l in les if not l["hidden"]]
    text = (f"📘 <b>{_e(subj['title'] if subj else sid)}</b>\n\n"
            f"На витрине: {'✅ да' if cr.get('enabled') else '⛔ нет'}\n"
            f"Цена всего курса: <b>{st.money(cr.get('price'))}</b>\n"
            f"Цена одного урока (для всех уроков предмета): <b>{st.money(cr.get('lesson_price')) if cr.get('lesson_price') else 'не продаются поштучно'}</b>\n"
            f"Срок доступа: <b>{st.days_label(cr.get('access_days'))}</b>\n"
            f"Пробные уроки: <b>{'🔒 нет, все уроки платные' if cr.get('no_free') else '🆓 как на Smart ENT'}</b>\n"
            f"Фото курса: {'✅ есть' if cr.get('photo') else '— нет (на карточке цветной фон)'}\n\n"
            f"Разделов: {len(secs)} · уроков на витрине: {len(shown)} из {len(les)} · "
            f"пробных: {sum(1 for l in shown if l['trial'])}\n\n"
            "Цену урока можно поменять у раздела (тогда все уроки раздела стоят так) или у отдельного урока.")
    kb = InlineKeyboardBuilder()
    kb.button(text="⛔ Скрыть с витрины" if cr.get("enabled") else "✅ Показать на витрине", callback_data=f"stm:ce:{sid}")
    kb.button(text="💰 Цена всего курса", callback_data=f"stm:set:cp:{sid}")
    kb.button(text="🎯 Цена урока для всего предмета", callback_data=f"stm:set:cl:{sid}")
    kb.button(text="⏳ Срок доступа", callback_data=f"stm:set:cd:{sid}")
    kb.button(text="🆓 Пробные как на Smart ENT" if cr.get("no_free") else "🔒 Все уроки платные (без пробных)",
              callback_data=f"stm:nf:{sid}")
    kb.button(text="🖼 Фото курса", callback_data=f"stm:ph:c:{sid}")
    kb.button(text="🗂 Разделы и уроки", callback_data=f"stm:secs:{sid}")
    kb.button(text="⬅️ Курсы", callback_data="stm:courses")
    kb.adjust(1)
    return text, kb.as_markup()


async def _course_screen(call: CallbackQuery, sid: int):
    text, kb = await asyncio.to_thread(_course_sync, sid)
    await _show(call, text, kb)


@router.callback_query(F.data.startswith("stm:c:"), IsOwner())
async def cb_course(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await _course_screen(call, int(call.data.split(":")[2]))


@router.callback_query(F.data.startswith("stm:ce:"), IsOwner())
async def cb_course_enable(call: CallbackQuery):
    sid = int(call.data.split(":")[2])
    cr = await asyncio.to_thread(st.course_row, sid)
    await asyncio.to_thread(st.set_course_field, sid, "enabled", not (cr or {}).get("enabled"))
    await _course_screen(call, sid)


@router.callback_query(F.data.startswith("stm:nf:"), IsOwner())
async def cb_no_free(call: CallbackQuery):
    sid = int(call.data.split(":")[2])
    cr = await asyncio.to_thread(st.course_row, sid)
    on = not (cr or {}).get("no_free")
    left = await asyncio.to_thread(st.set_no_free, sid, on)
    await call.answer("🔒 Все уроки курса на витрине платные. На Smart ENT ничего не поменялось." if on else
                      f"🆓 Пробные уроки как на Smart ENT: {left}.", show_alert=True)
    await _course_screen(call, sid)


# ===================== разделы =====================

def _secs_sync(sid: int) -> tuple:
    subj = db.fetchone("SELECT title FROM subjects WHERE id=?", (sid,))
    secs = st._lesson_rows(sid, with_hidden=True)
    text = (f"🗂 <b>Разделы</b> · {_e((subj or {}).get('title'))}\n\n"
            "🙈 — раздел скрыт на витрине. Цена — за один урок раздела.")
    kb = InlineKeyboardBuilder()
    for s in secs:
        price = st.money(s["price"]) if s["price"] else "поштучно нет"
        own = "" if s["own_price"] is None else " ✏️"
        kb.button(text=f"{'🙈 ' if s['hidden'] else ''}{_cut(s['title'], 28)} · {len(s['lessons'])} ур. · {price}{own}",
                  callback_data=f"stm:s:{s['id']}")
    kb.button(text="⬅️ Курс", callback_data=f"stm:c:{sid}")
    kb.adjust(1)
    return text + "\n✏️ — у раздела своя цена.", kb.as_markup()


@router.callback_query(F.data.startswith("stm:secs:"), IsOwner())
async def cb_secs(call: CallbackQuery, state: FSMContext):
    await state.clear()
    text, kb = await asyncio.to_thread(_secs_sync, int(call.data.split(":")[2]))
    await _show(call, text, kb)


def _sec_sync(sec_id: int) -> tuple:
    sec = db.fetchone("SELECT * FROM sections WHERE id=?", (sec_id,))
    sid = sec["subject_id"]
    one = next((s for s in st._lesson_rows(sid, with_hidden=True) if s["id"] == sec_id), None) or {"lessons": [], "hidden": False,
                                                                                                    "price": 0, "own_price": None}
    cr = st.course_row(sid) or {}
    price_line = (f"своя: <b>{st.money(one['own_price'])}</b>" if one["own_price"] is not None
                  else f"как у предмета: <b>{st.money(cr.get('lesson_price')) if cr.get('lesson_price') else 'поштучно не продаются'}</b>")
    text = (f"🗂 <b>{_e(sec['title'])}</b>\n\n"
            f"На витрине: {'🙈 скрыт' if one['hidden'] else '👁 показан'}\n"
            f"Фото раздела: {'✅ есть' if one.get('photo_url') else '— нет'}\n"
            f"Цена одного урока в разделе: {price_line}\n"
            f"Уроков: {len(one['lessons'])}\n\n"
            "Цена раздела действует на все его уроки, кроме тех, у которых своя цена.")
    kb = InlineKeyboardBuilder()
    kb.button(text="👁 Показать раздел" if one["hidden"] else "🙈 Скрыть раздел с витрины", callback_data=f"stm:sh:{sec_id}")
    kb.button(text="💰 Цена урока в разделе", callback_data=f"stm:set:sp:{sec_id}")
    if one["own_price"] is not None:
        kb.button(text="↩️ Цена как у предмета", callback_data=f"stm:sr:{sec_id}")
    kb.button(text="📄 Уроки раздела", callback_data=f"stm:ls:{sec_id}:0")
    kb.button(text="🖼 Фото раздела", callback_data=f"stm:ph:s:{sec_id}")
    kb.button(text="⬅️ Разделы", callback_data=f"stm:secs:{sid}")
    kb.adjust(1)
    return text, kb.as_markup()


async def _sec_screen(call: CallbackQuery, sec_id: int):
    text, kb = await asyncio.to_thread(_sec_sync, sec_id)
    await _show(call, text, kb)


@router.callback_query(F.data.startswith("stm:s:"), IsOwner())
async def cb_sec(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await _sec_screen(call, int(call.data.split(":")[2]))


@router.callback_query(F.data.startswith("stm:sh:"), IsOwner())
async def cb_sec_hide(call: CallbackQuery):
    sec_id = int(call.data.split(":")[2])
    row = await asyncio.to_thread(db.fetchone, "SELECT hidden FROM store_section_cfg WHERE section_id=?", (sec_id,))
    await asyncio.to_thread(st.set_section_hidden, sec_id, not (row or {}).get("hidden"))
    await _sec_screen(call, sec_id)


@router.callback_query(F.data.startswith("stm:sr:"), IsOwner())
async def cb_sec_reset(call: CallbackQuery):
    sec_id = int(call.data.split(":")[2])
    await asyncio.to_thread(st.set_section_price, sec_id, None)
    await call.answer("Цена раздела теперь как у предмета")
    await _sec_screen(call, sec_id)


# ===================== уроки =====================

def _lessons_sync(sec_id: int, page: int) -> tuple:
    sec = db.fetchone("SELECT * FROM sections WHERE id=?", (sec_id,))
    one = next((s for s in st._lesson_rows(sec["subject_id"], with_hidden=True) if s["id"] == sec_id), None)
    lessons = (one or {}).get("lessons") or []
    pages = max(1, (len(lessons) + PAGE - 1) // PAGE)
    page = max(0, min(page, pages - 1))
    text = (f"📄 <b>Уроки</b> · {_e(sec['title'])}" + (f" · стр. {page + 1}/{pages}" if pages > 1 else "") + "\n\n"
            "🆓 бесплатный (пробный) · 💎 платный · 🙈 скрыт на витрине · ✏️ своя цена")
    kb = InlineKeyboardBuilder()
    for i, l in enumerate(lessons[page * PAGE:(page + 1) * PAGE], page * PAGE + 1):
        mark = "🙈" if l["hidden"] else ("🆓" if l["trial"] else "💎")
        price = "" if l["trial"] else (f" · {st.money(l['price'])}" if l["price"] else " · только в курсе")
        own = " ✏️" if l["price_src"] == "lesson" else ""
        kb.button(text=f"{i}. {mark} {_cut(l['title'], 30)}{price}{own}", callback_data=f"stm:l:{l['url_id']}")
    nav = []
    if page > 0:
        nav.append(("◀️", f"stm:ls:{sec_id}:{page - 1}"))
    if page < pages - 1:
        nav.append(("▶️", f"stm:ls:{sec_id}:{page + 1}"))
    for t, cbd in nav:
        kb.button(text=t, callback_data=cbd)
    kb.button(text="⬅️ Раздел", callback_data=f"stm:s:{sec_id}")
    kb.adjust(*([1] * len(lessons[page * PAGE:(page + 1) * PAGE])), *([len(nav)] if nav else []), 1)
    return text, kb.as_markup()


@router.callback_query(F.data.startswith("stm:ls:"), IsOwner())
async def cb_lessons(call: CallbackQuery, state: FSMContext):
    await state.clear()
    _, _, sec_id, page = call.data.split(":")
    text, kb = await asyncio.to_thread(_lessons_sync, int(sec_id), int(page))
    await _show(call, text, kb)


def _lesson_sync(lid: int) -> tuple:
    raw = db.fetchone("SELECT * FROM lessons WHERE id=?", (lid,))
    sec = db.fetchone("SELECT * FROM sections WHERE id=?", (raw["section_id"],))
    one = next((s for s in st._lesson_rows(sec["subject_id"], with_hidden=True) if s["id"] == sec["id"]), None)
    les = next((l for l in (one or {}).get("lessons", []) if l["url_id"] == lid), None)
    if not les:                              # урок закрыт на Smart ENT (не «открыт»)
        text = f"📄 <b>{_e(raw['title'])}</b>\n\nУрок закрыт на Smart ENT, на витрине его нет."
        kb = InlineKeyboardBuilder()
        kb.button(text="⬅️ Уроки", callback_data=f"stm:ls:{sec['id']}:0")
        return text, kb.as_markup()
    price = (f"<b>{st.money(les['price'])}</b> ({st.PRICE_SRC[les['price_src']]})" if les["price"]
             else f"поштучно не продаётся ({st.PRICE_SRC[les['price_src']]})")
    text = (f"📄 <b>{_e(les['title'])}</b>\n"
            f"Раздел: {_e(sec['title'])}\n\n"
            f"На витрине: {'🆓 пробный — открыт всем бесплатно' if les['trial'] else '💎 платный'}"
            + (" (отмечено здесь)" if les.get("trial_own") else "") + "\n"
            f"На Smart ENT: {'бесплатный' if les.get('smart_free') else 'платный'} — от кнопок здесь не меняется\n"
            f"Показ на витрине: {'🙈 скрыт' if les['hidden'] else '👁 показан'}"
            + (" (скрыт весь раздел)" if les["hidden"] and not les["own_hidden"] else "") + "\n"
            + ("" if les["trial"] else f"Цена урока: {price}\n"))
    kb = InlineKeyboardBuilder()
    kb.button(text="💎 Сделать платным на витрине" if les["trial"] else "🆓 Сделать пробным на витрине",
              callback_data=f"stm:lp:{lid}")
    if les.get("trial_own"):
        kb.button(text="↩️ Пробный или нет — как у курса", callback_data=f"stm:lt:{lid}")
    kb.button(text="👁 Показать на витрине" if les["own_hidden"] else "🙈 Скрыть с витрины", callback_data=f"stm:lh:{lid}")
    kb.button(text="💰 Своя цена урока", callback_data=f"stm:set:lp:{lid}")
    if les["price_src"] == "lesson":
        kb.button(text="↩️ Цена как у раздела", callback_data=f"stm:lr:{lid}")
    kb.button(text="⬅️ Уроки раздела", callback_data=f"stm:ls:{sec['id']}:0")
    kb.adjust(1)
    return text, kb.as_markup()


async def _lesson_screen(call: CallbackQuery, lid: int):
    text, kb = await asyncio.to_thread(_lesson_sync, lid)
    await _show(call, text, kb)


@router.callback_query(F.data.startswith("stm:l:"), IsOwner())
async def cb_lesson(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await _lesson_screen(call, int(call.data.split(":")[2]))


@router.callback_query(F.data.startswith("stm:lp:"), IsOwner())
async def cb_lesson_paid(call: CallbackQuery):
    lid = int(call.data.split(":")[2])
    trial = await asyncio.to_thread(st.lesson_trial, lid)
    await asyncio.to_thread(st.set_lesson_trial, lid, not trial)
    await call.answer("💎 На витрине урок платный" if trial else "🆓 На витрине урок пробный — открыт всем бесплатно")
    await _lesson_screen(call, lid)


@router.callback_query(F.data.startswith("stm:lt:"), IsOwner())
async def cb_lesson_trial_reset(call: CallbackQuery):
    lid = int(call.data.split(":")[2])
    await asyncio.to_thread(st.set_lesson_trial, lid, None)
    await call.answer("Пробный или нет — теперь как у всего курса")
    await _lesson_screen(call, lid)


@router.callback_query(F.data.startswith("stm:lh:"), IsOwner())
async def cb_lesson_hide(call: CallbackQuery):
    lid = int(call.data.split(":")[2])
    row = await asyncio.to_thread(db.fetchone, "SELECT hidden FROM store_lesson_cfg WHERE lesson_id=?", (lid,))
    await asyncio.to_thread(st.set_lesson_hidden, lid, not (row or {}).get("hidden"))
    await _lesson_screen(call, lid)


@router.callback_query(F.data.startswith("stm:lr:"), IsOwner())
async def cb_lesson_reset(call: CallbackQuery):
    lid = int(call.data.split(":")[2])
    await asyncio.to_thread(st.set_lesson_price, lid, None)
    await call.answer("Цена урока теперь как у раздела")
    await _lesson_screen(call, lid)


# ===================== фото курса и раздела (v107) =====================

_PHOTO_ASK = {
    "c": ("🖼 <b>Фото курса</b>\n\n"
          "Оно стоит на карточке курса на главной витрины и вверху страницы курса.\n\n"
          "📐 <b>Размер: 1200 × 600 пикселей</b> (ширина в 2 раза больше высоты).\n"
          "Подойдёт и больше, например 1600 × 800, главное — пропорция 2 к 1.\n"
          "Формат: JPG или PNG, до 8 МБ.\n"
          "Главное (лицо, надпись) держите в центре: на телефоне края чуть обрезаются.\n"
          "Крупный текст на фото не нужен: название курса витрина пишет сама под фото.\n\n"
          "Отправьте картинку сюда одним сообщением. Лучше «файлом» (без сжатия), но можно и обычным фото."),
    "s": ("🖼 <b>Фото раздела</b>\n\n"
          "Оно стоит полосой над темами раздела в программе курса.\n\n"
          "📐 <b>Размер: 1200 × 400 пикселей</b> (ширина в 3 раза больше высоты).\n"
          "Формат: JPG или PNG, до 8 МБ. Главное держите в центре.\n\n"
          "Отправьте картинку сюда одним сообщением. Лучше «файлом» (без сжатия), но можно и обычным фото."),
}


def _photo_back(kind: str, obj: int) -> str:
    return f"stm:c:{obj}" if kind == "c" else f"stm:s:{obj}"


@router.callback_query(F.data.startswith("stm:ph:"), IsOwner())
async def cb_photo(call: CallbackQuery, state: FSMContext):
    _, _, kind, obj = call.data.split(":")
    obj = int(obj)
    if kind not in _PHOTO_ASK:
        await call.answer()
        return
    has = await asyncio.to_thread(st._photo_name, kind, obj)
    await state.set_state(StoreStates.photo)
    await state.update_data(kind=kind, obj=obj)
    kb = InlineKeyboardBuilder()
    if has:
        kb.button(text="🗑 Убрать фото", callback_data=f"stm:phx:{kind}:{obj}")
    kb.button(text="✖️ Отмена", callback_data=_photo_back(kind, obj))
    kb.adjust(1)
    text = _PHOTO_ASK[kind] + ("\n\nСейчас фото уже стоит — новое его заменит." if has else "")
    await call.message.answer(text, parse_mode="HTML", reply_markup=kb.as_markup())
    await call.answer()


@router.callback_query(F.data.startswith("stm:phx:"), IsOwner())
async def cb_photo_drop(call: CallbackQuery, state: FSMContext):
    _, _, kind, obj = call.data.split(":")
    obj = int(obj)
    await state.clear()
    await asyncio.to_thread(st.delete_photo, kind, obj)
    await call.answer("🗑 Фото убрано")
    if kind == "c":
        await _course_screen(call, obj)
    else:
        await _sec_screen(call, obj)


@router.message(StoreStates.photo, IsOwner())
async def msg_photo(message: Message, state: FSMContext):
    data = await state.get_data()
    kind, obj = data.get("kind"), int(data.get("obj") or 0)
    file_id, size = None, 0
    if message.photo:
        ph = message.photo[-1]                  # самый крупный вариант
        file_id, size = ph.file_id, ph.file_size or 0
    elif message.document and (message.document.mime_type or "").startswith("image/"):
        file_id, size = message.document.file_id, message.document.file_size or 0
    if not file_id:
        await message.answer("⚠️ Нужна картинка: фото или файл JPG/PNG. Попробуйте ещё раз или нажмите «Отмена».")
        return
    if size > st.PHOTO_MAX_BYTES:
        await message.answer("⚠️ Файл больше 8 МБ. Сожмите картинку или отправьте её обычным фото.")
        return
    try:
        buf = await message.bot.download(file_id)
        raw = buf.read() if buf else b""
    except Exception as e:
        log.warning("витрина: фото не скачалось: %s", e)
        await message.answer("⚠️ Не получилось скачать картинку. Отправьте ещё раз.")
        return
    err = await asyncio.to_thread(st.save_photo, kind, obj, raw)
    if err:
        await message.answer(f"⚠️ {err}\nПопробуйте ещё раз или нажмите «Отмена».")
        return
    await state.clear()
    if kind == "c":
        text, kb = await asyncio.to_thread(_course_sync, obj)
    else:
        text, kb = await asyncio.to_thread(_sec_sync, obj)
    await message.answer("✅ Фото поставлено. Обновите витрину, чтобы увидеть.\n\n" + text, parse_mode="HTML",
                         reply_markup=kb, disable_web_page_preview=True)


# ===================== ввод чисел и текста =====================

_ASK = {
    "cp": "💰 Отправьте цену <b>всего курса</b> в тенге, только число. Например: 7490",
    "cl": "🎯 Отправьте цену <b>одного урока</b> для всех уроков предмета, в тенге. Например: 990\n0 — уроки поштучно не продаются.",
    "cd": "⏳ Отправьте срок доступа в днях. 30 — месяц, 365 — год, 0 — навсегда.",
    "sp": "💰 Отправьте цену <b>одного урока</b> для всех уроков этого раздела, в тенге. Например: 1490\n0 — уроки раздела поштучно не продаются.",
    "lp": "💰 Отправьте <b>свою цену этого урока</b> в тенге. Например: 1990\n0 — этот урок поштучно не продаётся.",
    "kc": "💳 Отправьте номер карты Kaspi Gold — 16 цифр. Например: 4400 4301 1234 5678\nЧтобы убрать — отправьте «-».",
    "kl": "🔗 Отправьте ссылку на оплату Kaspi (начинается с https://). Чтобы убрать — отправьте «-».",
    "mt": "💬 Отправьте Telegram менеджера: @имя или ссылку t.me. Чтобы убрать — отправьте «-».",
    "mw": "💬 Отправьте WhatsApp менеджера: номер или ссылку wa.me. Чтобы убрать — отправьте «-».",
    "sh": ("🌐 Отправьте адрес витрины — его даёт Railway у второго сервиса (Settings → Networking).\n"
           "Например: beneficial-determination-production-ebbe3e66.up.railway.app\n"
           "Адрес самого Smart ENT сюда не подходит. Чтобы убрать — отправьте «-»."),
}
_SETTING = {"kc": "store_kaspi_card", "kl": "store_kaspi_link",
            "mt": "store_manager_tg", "mw": "store_manager_wa", "sh": "store_host"}


@router.callback_query(F.data.startswith("stm:set:"), IsOwner())
async def cb_set(call: CallbackQuery, state: FSMContext):
    _, _, kind, obj = call.data.split(":")
    await state.set_state(StoreStates.value)
    await state.update_data(kind=kind, obj=int(obj))
    kb = InlineKeyboardBuilder()
    kb.button(text="✖️ Отмена", callback_data=_back_cb(kind, int(obj)))
    await call.message.answer(_ASK[kind], parse_mode="HTML", reply_markup=kb.as_markup())
    await call.answer()


def _back_cb(kind: str, obj: int) -> str:
    return {"cp": f"stm:c:{obj}", "cl": f"stm:c:{obj}", "cd": f"stm:c:{obj}", "sp": f"stm:s:{obj}",
            "lp": f"stm:l:{obj}", "sh": "stm:home"}.get(kind, "stm:pay" if kind.startswith("k") else "stm:mgr")


def _apply_sync(kind: str, obj: int, text: str) -> str:
    """Записать введённое. Пустая строка — готово; иначе текст ошибки."""
    t = (text or "").strip()
    if kind in ("cp", "cl", "cd", "sp", "lp"):
        digits = "".join(ch for ch in t if ch.isdigit())
        if not digits or len(digits) > 7:
            return "Нужно число, например 990."
        if kind == "cp":
            st.set_course_field(obj, "price", digits)
        elif kind == "cl":
            st.set_course_field(obj, "lesson_price", digits)
        elif kind == "cd":
            st.set_course_field(obj, "access_days", digits)
        elif kind == "sp":
            st.set_section_price(obj, digits)
        else:
            st.set_lesson_price(obj, digits)
        return ""
    key = _SETTING[kind]
    if t in ("-", "—"):
        t = ""
    elif kind == "kc" and st.card_problem(t):
        return st.card_problem(t)
    elif kind == "kl" and not t.startswith("https://"):
        return "Ссылка должна начинаться с https://"
    elif kind == "sh" and st.host_problem(t):
        return st.host_problem(t)
    st.save_settings({key: t})
    return ""


@router.message(StoreStates.value, IsOwner())
async def msg_value(message: Message, state: FSMContext):
    data = await state.get_data()
    kind, obj = data.get("kind"), int(data.get("obj") or 0)
    err = await asyncio.to_thread(_apply_sync, kind, obj, message.text or "")
    if err:
        await message.answer(f"⚠️ {err}\nПопробуйте ещё раз или нажмите «Отмена».")
        return
    await state.clear()
    if kind in ("cp", "cl", "cd"):
        text, kb = await asyncio.to_thread(_course_sync, obj)
    elif kind == "sp":
        text, kb = await asyncio.to_thread(_sec_sync, obj)
    elif kind == "lp":
        text, kb = await asyncio.to_thread(_lesson_sync, obj)
    elif kind == "sh":
        text, kb = await asyncio.to_thread(_home_sync)
    elif kind.startswith("k"):
        text, kb = await asyncio.to_thread(_pay_sync)
    else:
        text, kb = await asyncio.to_thread(_mgr_sync)
    await message.answer("✅ Сохранено.\n\n" + text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)


# ===================== реквизиты и менеджер =====================

def _pay_sync() -> tuple:
    k = st.kaspi()
    text = ("💳 <b>Реквизиты Kaspi</b>\n"
            "Их видит покупатель на странице оплаты: номер карты с кнопкой «Скопировать» и кнопка оплаты по ссылке.\n\n"
            f"Карта Kaspi Gold: <b>{_e(k['card_label']) or '—'}</b>\n"
            f"Ссылка на оплату: {_e(k['link']) or '—'}")
    kb = InlineKeyboardBuilder()
    kb.button(text="💳 Номер карты", callback_data="stm:set:kc:0")
    kb.button(text="🔗 Ссылка на оплату", callback_data="stm:set:kl:0")
    kb.button(text="⬅️ Витрина", callback_data="stm:home")
    kb.adjust(2, 1)
    return text, kb.as_markup()


@router.callback_query(F.data == "stm:pay", IsOwner())
async def cb_pay(call: CallbackQuery, state: FSMContext):
    await state.clear()
    text, kb = await asyncio.to_thread(_pay_sync)
    await _show(call, text, kb)


def _mgr_sync() -> tuple:
    cfg = st.settings()
    text = ("💬 <b>Менеджер</b>\nКнопки «Написать менеджеру» на всех курсах витрины.\n\n"
            f"Telegram: <b>{_e(cfg.get('store_manager_tg')) or '—'}</b>\n"
            f"WhatsApp: <b>{_e(cfg.get('store_manager_wa')) or '—'}</b>")
    kb = InlineKeyboardBuilder()
    kb.button(text="✈️ Telegram", callback_data="stm:set:mt:0")
    kb.button(text="🟢 WhatsApp", callback_data="stm:set:mw:0")
    kb.button(text="⬅️ Витрина", callback_data="stm:home")
    kb.adjust(2, 1)
    return text, kb.as_markup()


@router.callback_query(F.data == "stm:mgr", IsOwner())
async def cb_mgr(call: CallbackQuery, state: FSMContext):
    await state.clear()
    text, kb = await asyncio.to_thread(_mgr_sync)
    await _show(call, text, kb)
