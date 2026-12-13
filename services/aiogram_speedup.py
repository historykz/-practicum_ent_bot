"""v121: ускорение всех кнопок и сообщений бота.

Что было. aiogram 3.7 выполняет КАЖДЫЙ синхронный фильтр через пул потоков
(`loop.run_in_executor`): `F.data.startswith("...")`, `F.text == "..."`, шаг анкеты
(`SomeStates.waiting_x`). Таких проверок у бота 866 (727 кнопок/текстов и 139 шагов),
и любое нажатие проходит десятки или сотни из них, пока не найдёт свой обработчик.
Каждая проверка — переход в поток и обратно (~50–100 мкс работы и очередь к пулу
из нескольких потоков). При сотнях учеников нажатия вставали в эту очередь:
кнопки отвечали с задержкой, а ответы в тесте в чате не успевали за время вопроса.

Что стало. Синхронные фильтры считаются сразу, в том же потоке. Все они у нас
мгновенные и без обращения к базе или сети (сравнение строк, regexp, шаг анкеты из
памяти) — это проверяет harness/t_v121.py по всем роутерам. Асинхронные фильтры
(Command, StateFilter, ChatTypeFilter, свои `async def`) и сами обработчики работают
как раньше.

Выключить (вернуть как было) можно переменной окружения AIOGRAM_INLINE_FILTERS=0.
"""
import logging
import os

log = logging.getLogger(__name__)

_installed = False


def install() -> bool:
    """Включить быстрые фильтры. Повторный вызов ничего не делает. True — включено."""
    global _installed
    if _installed:
        return True
    if os.getenv("AIOGRAM_INLINE_FILTERS", "1").strip() == "0":
        log.warning("v121: быстрые фильтры aiogram выключены (AIOGRAM_INLINE_FILTERS=0)")
        return False
    try:
        from aiogram.dispatcher.event.handler import CallableObject, FilterObject
    except Exception as e:                      # другая версия aiogram — оставляем как есть
        log.warning("v121: быстрые фильтры не включены: %s", e)
        return False
    if not hasattr(CallableObject, "_prepare_kwargs") or "call" in vars(FilterObject):
        log.warning("v121: быстрые фильтры не включены: устройство aiogram не то, что ожидали")
        return False

    async def call(self, *args, **kwargs):
        kw = self._prepare_kwargs(kwargs)
        if self.awaitable:
            return await self.callback(*args, **kw)
        # Синхронный фильтр: сразу, без пула потоков (раньше — loop.run_in_executor)
        return self.callback(*args, **kw)

    call.__qualname__ = "FilterObject.call"
    call.__doc__ = "v121 (services/aiogram_speedup): синхронные фильтры без пула потоков."
    FilterObject.call = call
    _installed = True
    log.info("v121: быстрые фильтры aiogram включены")
    return True


def installed() -> bool:
    return _installed
