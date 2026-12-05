"""
Экспорт результатов в Excel из бота (v109, v110: два листа — первая и лучшая попытка).

• Под тестом (меню теста в админке бота) — «📊 Результаты в Excel (по темам)»: rexp:t:<test_id>.
• В разделе (Админ-панель → 📂 Разделы → раздел) — «📊 Результаты раздела в Excel»: rexp:c:<category_id>.
Сам файл собирает services/results_export.
"""
import asyncio
import logging

from aiogram import F, Router
from aiogram.types import BufferedInputFile, CallbackQuery

from filters import IsAdmin
from services import results_export as rx

router = Router(name="results_export")
log = logging.getLogger(__name__)


async def _send(call: CallbackQuery, res, empty: str, caption: str) -> None:
    if not res:
        await call.answer(empty, show_alert=True)
        return
    blob, name, n = res
    await call.answer("Готовлю файл…")
    try:
        await call.message.answer_document(BufferedInputFile(blob, filename=name), caption=caption.format(n=n))
    except Exception as e:
        log.warning("экспорт результатов: %s", e)
        await call.message.answer(f"⚠️ Не получилось отправить файл: {e}")


@router.callback_query(F.data.startswith("rexp:t:"), IsAdmin())
async def cb_test(call: CallbackQuery):
    test_id = int(call.data.split(":")[2])
    res = await asyncio.to_thread(rx.test_xlsx, test_id)
    await _send(call, res, "По этому тесту ещё нет результатов.",
                "📊 Результаты теста: {n} учеников. Колонки — темы вопросов: баллы и %.\n"
                "Два листа: «Первая попытка» (первое завершённое прохождение) и «Лучшая попытка». "
                "Учтены бот, сайт и тест в чате; «Попыток» — сколько раз проходил.")


@router.callback_query(F.data.startswith("rexp:c:"), IsAdmin())
async def cb_section(call: CallbackQuery):
    cat_id = int(call.data.split(":")[2])
    res = await asyncio.to_thread(rx.section_xlsx, cat_id)
    await _send(call, res, "По тестам этого раздела ещё нет результатов.",
                "📊 Результаты раздела: {n} учеников. Колонки — тесты раздела: баллы и %.\n"
                "Два листа: «Первая попытка» (первое завершённое прохождение) и «Лучшая попытка». "
                "«нет» — ученик этот тест не проходил (это не 0 баллов).")
