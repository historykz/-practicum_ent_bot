"""
Middlewares:
- AntiSpamMiddleware - защита от слишком частых действий.
- UserContextMiddleware - upsert пользователя, проверка блока, кладёт user в data.
"""
import logging
import time
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware
from aiogram.types import CallbackQuery, Message, TelegramObject, Update

from config import ANTISPAM_COOLDOWN_SECONDS
from locales import t
from utils import get_or_create_user, get_user_if_current, is_blocked
import database as db

logger = logging.getLogger(__name__)


class AntiSpamMiddleware(BaseMiddleware):
    """Минимальная задержка между действиями одного пользователя."""

    def __init__(self) -> None:
        super().__init__()
        self._last: dict[int, float] = {}

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        user = data.get("event_from_user")
        if not user:
            return await handler(event, data)

        # Пропускаем без проверки: Poll-сообщения и пересланные.
        if isinstance(event, Message):
            if event.poll is not None:
                return await handler(event, data)
            if event.forward_origin is not None or event.forward_from is not None \
                    or event.forward_from_chat is not None:
                return await handler(event, data)

        # ВАЖНЫЕ callback'и пропускаем без anti-spam:
        # онбординг, выбор языка, отмена — иначе юзер не сможет пройти первый /start
        if isinstance(event, CallbackQuery) and event.data:
            # v114: «gqa:» — ответ кнопкой в тесте в чате: его нельзя глотать молча (повтор и так
            # не засчитывается — это проверяет база), иначе ответ, нажатый сразу после «Пройти тест», терялся
            critical_prefixes = ("onb:", "setlang:", "cancel",
                                  "tpz:", "tap:", "tps:", "apl:", "gqa:")
            if any(event.data.startswith(p) for p in critical_prefixes):
                return await handler(event, data)

        now = time.monotonic()
        last = self._last.get(user.id, 0)
        if now - last < ANTISPAM_COOLDOWN_SECONDS:
            # Пропускаем админов — у них могут быть массовые действия.
            # v121: проверяем (чтение базы) только когда человек жмёт слишком часто, а не на каждое нажатие
            try:
                from utils import is_admin
                if is_admin(user.id):
                    return await handler(event, data)
            except Exception:
                pass
            if isinstance(event, CallbackQuery):
                try:
                    await event.answer()
                except Exception:
                    pass
            return
        self._last[user.id] = now
        return await handler(event, data)


class SubscriptionGateMiddleware(BaseMiddleware):
    """Обязательная подписка в группах (services/sub_gate.py).

    Стоит ПЕРЕД всеми обработчиками: сообщение участника, который подписан не
    на все обязательные каналы, удаляется сразу и дальше никуда не идёт —
    ни в антифлуд, ни в тесты, ни в статистику активности. Всё остальное
    проходит как раньше; при любой ошибке проверки сообщение тоже пропускаем.
    """

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        if isinstance(event, Message) and event.chat is not None \
                and event.chat.type in ("group", "supergroup"):
            bot = data.get("bot")
            try:
                from services import sub_gate
                if bot is not None and not await sub_gate.guard_message(bot, event):
                    return None
            except Exception as e:
                # Сбой самой проверки (не Telegram): в лог со стеком и админу — молчать нельзя
                logger.exception("обязательная подписка: проверка сообщения упала: %s", e)
                try:
                    import asyncio as _aio
                    from services import sub_gate as _sg
                    if bot is not None:
                        _aio.create_task(_sg.notify_admins(
                            bot, "gate:internal", "⚠️ Обязательная подписка: внутренняя ошибка при проверке "
                            f"сообщения: {type(e).__name__}: {str(e)[:200]}", cooldown=1800))
                except Exception:
                    pass
        return await handler(event, data)


# v120: ответ кнопкой в тесте в чате («gqa:») — самое частое действие в конкурсе: на вопрос с несколькими
# правильными каждый ученик жмёт 2–4 кнопки. Раньше КАЖДОЕ нажатие запускало 3 записи в базу (ученик,
# активность, привязка аккаунта) и проверки блокировки/обслуживания — при 1800 учениках в чатах нажатия
# не успевали обработаться за время вопроса. Теперь полная проверка — при первом нажатии, дальше
# QUICK_TTL секунд ученика берём из памяти.
QUICK_PREFIXES = ("gqa:",)
QUICK_TTL = 600.0
_quick_users: "dict[int, tuple]" = {}


def _quick_user(event, tg_id: int):
    if not isinstance(event, CallbackQuery) or not (event.data or "").startswith(QUICK_PREFIXES):
        return None
    hit = _quick_users.get(tg_id)
    if hit and time.monotonic() - hit[0] < QUICK_TTL:
        return hit[1]
    return None


def _remember_quick(event, tg_id: int, user: dict) -> None:
    if isinstance(event, CallbackQuery) and (event.data or "").startswith(QUICK_PREFIXES) and user.get("id"):
        if len(_quick_users) > 50000:
            _quick_users.clear()
        _quick_users[tg_id] = (time.monotonic(), user)


# v121: отметка активности (users.last_activity_at) нужна автонапоминаниям, чтобы не писать
# человеку посреди дела. Точность в TOUCH_EVERY секунд для этого с запасом, а запись в базу
# на каждое нажатие стоила замка записи, общего с ответами учеников.
TOUCH_EVERY = 15.0
_touched: "dict[int, float]" = {}


def _touch_due(tg_id: int) -> bool:
    now = time.monotonic()
    last = _touched.get(tg_id)
    if last is not None and now - last < TOUCH_EVERY:
        return False
    if len(_touched) > 100000:
        _touched.clear()
    _touched[tg_id] = now
    return True


def _link_needed(user: dict, tg_username: str) -> bool:
    """Нужно ли звать account_service.link_telegram. Не нужно, если аккаунт уже привязан к этому
    Telegram и username тот же (без учёта регистра) — тогда link_telegram только читает базу."""
    if not user or not user.get("id") or not user.get("tg_linked"):
        return True
    from services.account_service import normalize_username
    uname = normalize_username(tg_username)
    return bool(uname) and (user.get("username") or "").lower() != uname


class UserContextMiddleware(BaseMiddleware):
    """
    Создаёт/обновляет пользователя в БД и кладёт в data:
      data['user'] - dict с пользователем (или None для каналов/сервисных)
      data['lang'] - язык пользователя
    """

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        tg_user = data.get("event_from_user")
        if tg_user is None:
            # Гарантируем что в data всегда есть user (пусть пустой)
            data.setdefault("user", {})
            data.setdefault("lang", "ru")
            return await handler(event, data)

        quick = _quick_user(event, tg_user.id)
        if quick is not None:
            data["user"] = quick
            data["lang"] = quick.get("language") or "ru"
            return await handler(event, data)

        user = None
        try:
            # В отдельном потоке: бот и сайт живут в одном event loop, и
            # синхронный запрос к базе здесь замораживал бы ВСЁ — каждое
            # сообщение боту останавливало обработку страниц мини-приложения
            # на время ожидания замка базы. При тысяче людей это и есть
            # «зависает».
            # v121: знакомый человек с тем же именем — одно чтение без потока (WAL: чтение не ждёт
            # записей). В поток — только новый человек или сменивший имя (там запись в базу).
            # Раньше КАЖДОЕ нажатие вставало в очередь пула потоков за чужими записями ответов.
            try:
                user = get_user_if_current(tg_user.id, tg_user.username, tg_user.first_name)
            except Exception:
                user = None
            if user is None:
                import asyncio as _asyncio
                user = await _asyncio.to_thread(
                    get_or_create_user,
                    tg_id=tg_user.id,
                    username=tg_user.username,
                    first_name=tg_user.first_name,
                    last_name=tg_user.last_name,
                )
        except Exception as e:
            logger.exception("Не удалось создать/обновить пользователя: %s", e)

        # Fallback — минимальный user dict если БД упала
        if not user:
            user = {
                'id': 0,
                'tg_id': tg_user.id,
                'username': tg_user.username or '',
                'first_name': tg_user.first_name or '',
                'language': 'ru',
            }

        data["user"] = user
        data["lang"] = user.get("language") or "ru"

        # Отметка активности: Bot API не сообщает, онлайн человек или нет,
        # поэтому «занят ли он» считаем по своим следам. Нужна автонапоминаниям,
        # чтобы не влезать в середину теста или диалога.
        # v121: не чаще раза в TOUCH_EVERY секунд на человека (раньше — запись в базу на каждое нажатие)
        try:
            if _touch_due(tg_user.id):
                import asyncio as _aio
                from services.reminder_service import touch_activity as _touch
                _aio.create_task(_aio.to_thread(_touch, tg_user.id))
        except Exception:
            pass
        # v109: действие в личке с ботом — значит, бот запущен и не заблокирован (честный подсчёт)
        try:
            _chat = getattr(event, "chat", None) or getattr(getattr(event, "message", None), "chat", None)
            if _chat is not None and getattr(_chat, "type", "") == "private" and user.get("id"):
                from services.user_census import OK as _OK
                # v121: уже отмечено — поток не нужен (mark_private_activity в этом случае ничего не делает)
                if not (user.get("bot_status") == _OK and user.get("pm_started_at")):
                    import asyncio as _aio2
                    from services.user_census import mark_private_activity as _mpa
                    _aio2.create_task(_aio2.to_thread(_mpa, user))
        except Exception:
            pass

        # Привязка Telegram к аккаунту с сайта и обновление сменившегося
        # username. Аккаунт при этом не задваивается: ищем сначала по
        # Telegram ID, и только потом — один раз — по username.
        # v121: уже привязан и username тот же — link_telegram ничего бы не сделал, поток не нужен
        try:
            if _link_needed(user, tg_user.username or ""):
                import asyncio as _aio2
                from services.account_service import link_telegram as _link
                _aio2.create_task(_aio2.to_thread(
                    _link, tg_user.id, tg_user.username or "",
                    tg_user.first_name or "", tg_user.last_name or ""))
        except Exception:
            pass

        # Блок (с защитой)
        try:
            # v121: is_blocked уже есть в прочитанной строке пользователя — второй запрос не нужен
            if (bool(user.get("is_blocked")) if (user.get("id") and "is_blocked" in user)
                    else is_blocked(tg_user.id)):
                if isinstance(event, Message):
                    try:
                        await event.answer(t("blocked", data["lang"]))
                    except Exception:
                        pass
                elif isinstance(event, CallbackQuery):
                    try:
                        await event.answer(t("blocked", data["lang"]), show_alert=True)
                    except Exception:
                        pass
                return
        except Exception:
            pass

        # Режим обслуживания — кроме админов никто не может пользоваться
        try:
            import utils as _utils
            # v121: сперва включено ли обслуживание, админа проверяем только тогда (было 2 чтения на нажатие)
            mrow = db.fetchone(
                "SELECT value FROM settings WHERE key='maintenance_mode'")
            if mrow and str(mrow.get('value')) == '1' and not _utils.is_admin(tg_user.id):
                msg_row = db.fetchone(
                    "SELECT value FROM settings WHERE key='maintenance_text'")
                mtext = (msg_row.get('value') if msg_row else None) or (
                    "🔧 Бот временно на обслуживании.\n\n"
                    "Мы устраняем неполадки и скоро вернёмся. "
                    "Спасибо за терпение! 🙏")
                if isinstance(event, Message):
                    try:
                        await event.answer(mtext)
                    except Exception:
                        pass
                elif isinstance(event, CallbackQuery):
                    try:
                        await event.answer(mtext, show_alert=True)
                    except Exception:
                        pass
                return
        except Exception:
            pass

        _remember_quick(event, tg_user.id, user)
        return await handler(event, data)
