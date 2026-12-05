"""
«🎨 Цвета кнопок» в админке (v111). Логика — services/button_colors.
Кнопки — с приставкой btc: (bc: занята рассылкой — в v111 «Цвета кнопок» открывали рассылку).

Админ пишет текст кнопки (или его часть) и выбирает цвет: 🔴 красный, 🟢 зелёный, 🔵 синий
или ⚪️ обычный. Бот красит такие кнопки во всех своих сообщениях. Жёлтого цвета у Telegram нет.
"""
import logging

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

import utils
from filters import IsOwner
from services import button_colors as bc

router = Router(name="button_colors_admin")
log = logging.getLogger(__name__)


class BCStates(StatesGroup):
    text = State()


def _b(text, data, style=None):
    if style:
        return InlineKeyboardButton(text=text, callback_data=data, style=style)
    return InlineKeyboardButton(text=text, callback_data=data)


async def _show(call: CallbackQuery, text: str, rows: list) -> None:
    kb = InlineKeyboardMarkup(inline_keyboard=rows)
    try:
        await call.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except Exception:
        await call.message.answer(text, reply_markup=kb, parse_mode="HTML")


def _home():
    rules = bc.rules()
    text = ("🎨 <b>Цвета кнопок</b>\n\n"
            "Напишите текст кнопки (или его часть) и выберите цвет — бот покрасит такие кнопки во всех "
            "своих сообщениях: меню, конспекты, тесты, напоминания.\n\n"
            "Цвета Telegram: 🔴 красный, 🟢 зелёный, 🔵 синий. Жёлтого у Telegram нет. "
            "У кого Telegram не обновлён (старше февраля 2026), кнопки будут обычными.")
    text += "\n\n<b>Правила:</b>" if rules else "\n\nПравил пока нет."
    rows = [[_b("🔴 Так", "btc:noop", "danger"), _b("🟢 выглядят", "btc:noop", "success"),
             _b("🔵 цвета", "btc:noop", "primary")]]
    for i, r in enumerate(rules):
        rows.append([_b(f"{bc.DOT[r['style']]} «{r['match']}»", f"btc:r:{i}")])
    rows.append([_b("➕ Покрасить кнопку", "btc:add")])
    rows.append([_b("✨ Готовый набор (купить — зелёные, удалить — красные)", "btc:preset")])
    if rules:
        rows.append([_b("🧹 Убрать все цвета", "btc:clear")])
    rows.append([_b("↩️ В админку", "m:admin")])
    return text, rows


@router.callback_query(F.data == "btc:home", IsOwner())
async def cb_home(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await call.answer()
    text, rows = _home()
    await _show(call, text, rows)


@router.callback_query(F.data == "btc:noop")
async def cb_noop(call: CallbackQuery):
    await call.answer("Это образец цвета")


@router.callback_query(F.data == "btc:add", IsOwner())
async def cb_add(call: CallbackQuery, state: FSMContext):
    await state.set_state(BCStates.text)
    rows = []
    try:
        from services import main_menu as mm
        for b in mm.all_buttons()[:12]:
            lab = mm.label(b, "ru")
            if lab and len(lab.encode()) <= 40:
                rows.append([_b(lab, f"btc:pick:{b['id']}")])
    except Exception as e:
        log.debug("кнопки меню: %s", e)
    rows.append([_b("❌ Отмена", "btc:home")])
    await call.answer()
    await _show(call, "➕ <b>Какую кнопку покрасить?</b>\n\nНапишите её текст или часть текста, например "
                      "<code>Купить</code>, <code>ПАКЕТ</code> или <code>Выбрать конспект</code>. "
                      "Подойдут все кнопки, где есть эти слова.\n\nИли выберите кнопку главного меню:", rows)


async def _ask_color(target, match: str):
    rows = [[_b("🔴 Красный", "btc:c:danger", "danger"), _b("🟢 Зелёный", "btc:c:success", "success")],
            [_b("🔵 Синий", "btc:c:primary", "primary"), _b("⚪️ Обычный", "btc:c:none")],
            [_b("❌ Отмена", "btc:home")]]
    text = f"🎨 Каким цветом сделать кнопки с текстом «<b>{utils.escape_html(match)}</b>»?"
    if not hasattr(target, "data"):            # это сообщение админа, а не нажатие кнопки
        await target.answer(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), parse_mode="HTML")
    else:
        await _show(target, text, rows)


@router.callback_query(F.data.startswith("btc:pick:"), IsOwner())
async def cb_pick(call: CallbackQuery, state: FSMContext):
    from services import main_menu as mm
    b = mm.get_button(int(call.data.split(":")[2]))
    if not b:
        await call.answer("Кнопка не найдена.", show_alert=True)
        return
    match = mm.label(b, "ru")
    await state.update_data(bc_match=match)
    await call.answer()
    await _ask_color(call, match)


@router.message(BCStates.text, IsOwner())
async def msg_text(message: Message, state: FSMContext):
    match = " ".join((message.text or "").split())
    if not match or len(match) > 64:
        await message.answer("⚠️ Пришлите текст кнопки (до 64 символов).")
        return
    await state.update_data(bc_match=match)
    await _ask_color(message, match)


@router.callback_query(F.data.startswith("btc:c:"), IsOwner())
async def cb_color(call: CallbackQuery, state: FSMContext):
    match = (await state.get_data()).get("bc_match")
    await state.clear()
    if not match:
        await call.answer("Начните заново: «➕ Покрасить кнопку».", show_alert=True)
        return
    style = call.data.split(":")[2]
    bc.set_rule(match, style)
    await call.answer(f"Готово: «{match}» — {bc.COLORS.get(style, style)}", show_alert=True)
    text, rows = _home()
    await _show(call, text, rows)


@router.callback_query(F.data.startswith("btc:r:"), IsOwner())
async def cb_rule(call: CallbackQuery):
    i = int(call.data.split(":")[2])
    rules = bc.rules()
    if not 0 <= i < len(rules):
        await call.answer()
        return
    r = rules[i]
    rows = [[_b("🔴 Красный", f"btc:s:{i}:danger", "danger"), _b("🟢 Зелёный", f"btc:s:{i}:success", "success")],
            [_b("🔵 Синий", f"btc:s:{i}:primary", "primary"), _b("⚪️ Обычный", f"btc:s:{i}:none")],
            [_b("🗑 Удалить правило", f"btc:d:{i}")], [_b("↩️ Назад", "btc:home")]]
    await call.answer()
    await _show(call, f"Кнопки с текстом «<b>{utils.escape_html(r['match'])}</b>» сейчас: {bc.COLORS[r['style']]}.\n"
                      "Выберите другой цвет или удалите правило.", rows)


@router.callback_query(F.data.startswith("btc:s:"), IsOwner())
async def cb_set(call: CallbackQuery):
    _, _, i, style = call.data.split(":")
    rules = bc.rules()
    if 0 <= int(i) < len(rules):
        bc.set_rule(rules[int(i)]["match"], style)
    await call.answer("Цвет изменён")
    text, rows = _home()
    await _show(call, text, rows)


@router.callback_query(F.data.startswith("btc:d:"), IsOwner())
async def cb_del(call: CallbackQuery):
    bc.delete_rule(int(call.data.split(":")[2]))
    await call.answer("Правило удалено")
    text, rows = _home()
    await _show(call, text, rows)


@router.callback_query(F.data == "btc:preset", IsOwner())
async def cb_preset(call: CallbackQuery):
    n = bc.add_preset()
    await call.answer(f"Добавлено правил: {n}. Их можно поменять или удалить." if n else "Набор уже добавлен.",
                      show_alert=True)
    text, rows = _home()
    await _show(call, text, rows)


@router.callback_query(F.data == "btc:clear", IsOwner())
async def cb_clear(call: CallbackQuery):
    await call.answer()
    await _show(call, "🧹 Убрать все цвета? Все кнопки станут обычными.",
                [[_b("🧹 Да, убрать", "btc:clearok", "danger")], [_b("↩️ Нет", "btc:home")]])


@router.callback_query(F.data == "btc:clearok", IsOwner())
async def cb_clear_ok(call: CallbackQuery):
    bc.clear()
    await call.answer("Все кнопки снова обычные")
    text, rows = _home()
    await _show(call, text, rows)
