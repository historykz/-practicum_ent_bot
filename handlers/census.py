"""
Честный подсчёт пользователей в боте (v109): Админ-панель → 📊 Статистика → «👥 Пользователи: честный подсчёт».
Кнопка «🔍 Проверить всех» спрашивает у Telegram про каждого (невидимое «печатает…», сообщений нет):
живой, заблокировал, не запускал, удалил аккаунт. Логика — services/user_census.
"""
import asyncio
import logging

from aiogram import Bot, F, Router
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup

from filters import IsOwner
from services import user_census as uc

router = Router(name="census")
log = logging.getLogger(__name__)


def _kb() -> InlineKeyboardMarkup:
    rows = []
    if uc.running():
        rows.append([InlineKeyboardButton(text="⏹ Остановить проверку", callback_data="cen:stop")])
    else:
        rows.append([InlineKeyboardButton(text=f"🔍 Проверить всех (≈{uc.eta_minutes()} мин)", callback_data="cen:run")])
    rows.append([InlineKeyboardButton(text="🔄 Обновить", callback_data="cen:show"),
                 InlineKeyboardButton(text="↩️ К статистике", callback_data="adm:stats")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _show(call: CallbackQuery) -> None:
    text = await asyncio.to_thread(uc.report_text)
    kb = await asyncio.to_thread(_kb)
    try:
        await call.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except Exception:
        await call.message.answer(text, reply_markup=kb, parse_mode="HTML")


@router.callback_query(F.data == "cen:show", IsOwner())
async def cb_show(call: CallbackQuery):
    await call.answer()
    await _show(call)


@router.callback_query(F.data == "cen:run", IsOwner())
async def cb_run(call: CallbackQuery, bot: Bot):
    started = uc.start(bot)
    await call.answer("🔍 Проверка запущена. Люди ничего не получат — бот только спрашивает Telegram."
                      if started else "Проверка уже идёт.", show_alert=True)
    await _show(call)


@router.callback_query(F.data == "cen:stop", IsOwner())
async def cb_stop(call: CallbackQuery):
    uc.stop()
    await call.answer("Проверка остановлена. «Проверить всех» продолжит с того же места.", show_alert=True)
    await asyncio.sleep(0.3)
    await _show(call)
