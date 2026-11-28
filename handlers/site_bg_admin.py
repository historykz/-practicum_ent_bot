"""
Свой фон сайта (v105) в боте: Админ-панель → «🎨 Фон сайта» (sbg:*).
Код фона (HTML или CSS от ChatGPT/Claude) — текстом или файлом .html/.css/.txt.
Логика и хранение — services/site_bg.py; то же есть на сайте: /admin/design.
"""
import asyncio
import html
import logging

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from filters import IsOwner
from services import site_bg as bg

router = Router(name="site_bg_admin")
log = logging.getLogger(__name__)


class BgStates(StatesGroup):
    code = State()


def _home_sync() -> tuple:
    text = ("🎨 <b>Фон сайта</b>\n\n"
            f"🎓 Smart ENT (сайт и мини-приложение): {bg.status_line('main')}\n"
            f"🛒 Витрина: {bg.status_line('store')}\n\n"
            "Как сделать свой фон: отправьте скриншот в ChatGPT или Claude вместе с запросом "
            "(кнопка «📋 Запрос для ChatGPT»), а полученный код пришлите сюда.")
    kb = InlineKeyboardBuilder()
    kb.button(text="🎓 Фон Smart ENT", callback_data="sbg:s:main")
    kb.button(text="🛒 Фон витрины", callback_data="sbg:s:store")
    kb.button(text="📋 Запрос для ChatGPT", callback_data="sbg:prompt")
    kb.button(text="⬅️ Админ-панель", callback_data="m:admin")
    kb.adjust(2, 1, 1)
    return text, kb.as_markup()


def _slot_sync(slot: str) -> tuple:
    m = bg.meta(slot)
    text = (f"🎨 <b>{html.escape(bg.SLOTS[slot])}</b>\n\n"
            f"Сейчас: {'✅ свой фон' if m['on'] else 'обычный фон (как было)'}\n"
            + (f"Где: {'только на главной' if m['scope'] == 'home' else 'на всех страницах'}\n"
               f"Затемнение поверх фона: {m['fade']}% (больше — текст читается легче)\n"
               f"Размер кода: {m['size']} знаков\n" if m["on"] else "")
            + "\nВ админке фона нет никогда — она всегда читается.")
    kb = InlineKeyboardBuilder()
    kb.button(text="✏️ Прислать код фона", callback_data=f"sbg:code:{slot}")
    if m["on"]:
        kb.button(text="📍 Только на главной" if m["scope"] != "home" else "📍 На всех страницах", callback_data=f"sbg:scope:{slot}")
        nxt = next((f for f in bg.FADES if f > m["fade"]), 0)
        kb.button(text=f"🌓 Затемнение: {m['fade']}% → {nxt}%", callback_data=f"sbg:fade:{slot}:{nxt}")
        kb.button(text="🗑 Убрать фон (как было)", callback_data=f"sbg:clear:{slot}")
    for key, p in bg.PRESETS.items():
        kb.button(text=f"🖼 Готовый: {p[0]}", callback_data=f"sbg:p:{slot}:{key}")
    kb.button(text="⬅️ Фон сайта", callback_data="sbg:home")
    kb.adjust(1)
    return text, kb.as_markup()


async def _show(call: CallbackQuery, text: str, kb) -> None:
    try:
        await call.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
    except Exception:
        await call.message.answer(text, parse_mode="HTML", reply_markup=kb)
    try:
        await call.answer()
    except Exception:
        pass


@router.callback_query(F.data == "sbg:home", IsOwner())
async def cb_home(call: CallbackQuery, state: FSMContext):
    await state.clear()
    text, kb = await asyncio.to_thread(_home_sync)
    await _show(call, text, kb)


@router.callback_query(F.data.startswith("sbg:s:"), IsOwner())
async def cb_slot(call: CallbackQuery, state: FSMContext):
    await state.clear()
    text, kb = await asyncio.to_thread(_slot_sync, call.data.split(":")[2])
    await _show(call, text, kb)


@router.callback_query(F.data == "sbg:prompt", IsOwner())
async def cb_prompt(call: CallbackQuery):
    await call.message.answer("📋 Скопируйте этот текст и отправьте в ChatGPT или Claude вместе со скриншотом:\n\n"
                              f"<code>{html.escape(bg.PROMPT)}</code>", parse_mode="HTML")
    await call.answer()


@router.callback_query(F.data.startswith("sbg:scope:"), IsOwner())
async def cb_scope(call: CallbackQuery):
    slot = call.data.split(":")[2]
    m = await asyncio.to_thread(bg.meta, slot)
    await asyncio.to_thread(bg.set_scope, slot, "all" if m["scope"] == "home" else "home")
    text, kb = await asyncio.to_thread(_slot_sync, slot)
    await _show(call, text, kb)


@router.callback_query(F.data.startswith("sbg:fade:"), IsOwner())
async def cb_fade(call: CallbackQuery):
    _, _, slot, f = call.data.split(":")
    await asyncio.to_thread(bg.set_fade, slot, int(f))
    text, kb = await asyncio.to_thread(_slot_sync, slot)
    await _show(call, text, kb)


@router.callback_query(F.data.startswith("sbg:clear:"), IsOwner())
async def cb_clear(call: CallbackQuery):
    slot = call.data.split(":")[2]
    await asyncio.to_thread(bg.clear, slot)
    await call.answer("Фон убран — всё как было")
    text, kb = await asyncio.to_thread(_slot_sync, slot)
    await _show(call, text, kb)


@router.callback_query(F.data.startswith("sbg:p:"), IsOwner())
async def cb_preset(call: CallbackQuery):
    _, _, slot, name = call.data.split(":")
    err = await asyncio.to_thread(bg.apply_preset, slot, name)
    await call.answer(err or "Готовый фон включён")
    text, kb = await asyncio.to_thread(_slot_sync, slot)
    await _show(call, text, kb)


@router.callback_query(F.data.startswith("sbg:code:"), IsOwner())
async def cb_code(call: CallbackQuery, state: FSMContext):
    slot = call.data.split(":")[2]
    await state.set_state(BgStates.code)
    await state.update_data(slot=slot)
    kb = InlineKeyboardBuilder()
    kb.button(text="✖️ Отмена", callback_data=f"sbg:s:{slot}")
    await call.message.answer("✏️ Пришлите код фона: текстом (если короткий) или файлом .html / .css / .txt.\n"
                              "Это то, что выдал ChatGPT или Claude. Можно вместе с ```html.",
                              reply_markup=kb.as_markup())
    await call.answer()


@router.message(BgStates.code, IsOwner())
async def msg_code(message: Message, state: FSMContext):
    data = await state.get_data()
    slot = data.get("slot") or "main"
    text = message.text or ""
    if message.document:
        doc = message.document
        if (doc.file_size or 0) > bg.MAX_LEN:
            await message.answer("⚠️ Файл слишком большой. Попросите ChatGPT сделать код короче.")
            return
        try:
            buf = await message.bot.download(doc)
            text = buf.read().decode("utf-8", "replace")
        except Exception as e:
            log.warning("фон: не скачал файл: %s", e)
            await message.answer("⚠️ Не получилось прочитать файл. Пришлите код текстом.")
            return
    err = await asyncio.to_thread(bg.save, slot, text)
    if err:
        await message.answer(f"⚠️ {err}")
        return
    await state.clear()
    t, kb = await asyncio.to_thread(_slot_sync, slot)
    await message.answer("✅ Фон сохранён. Откройте сайт и обновите страницу.\n\n" + t, parse_mode="HTML", reply_markup=kb)
