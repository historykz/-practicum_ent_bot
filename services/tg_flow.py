"""
Поток запросов к Telegram под большой нагрузкой (v113).

Telegram пропускает от одного бота около 30 сообщений в секунду. Когда 2000 человек проходят тест
одновременно, бот хочет отправить больше. Раньше каждая часть кода слала «как получится»: при
отказе 429 (Too Many Requests) сообщение терялось, вопрос не приходил, тест у ученика вставал.

Этот слой стоит между ботом и Telegram (bot.session.middleware) и для КАЖДОГО запроса:
  • ставит отправку сообщений в общую очередь с темпом SEND_RATE в секунду;
  • пропускает вперёд вопросы теста (HIGH), потом обычные ответы (NORMAL), потом рассылки и
    уборку (LOW) — рассылка больше не задерживает вопросы конкурса;
  • при 429 ставит на паузу всю очередь на время, которое назвал Telegram, и повторяет запрос;
  • при сбое сети или ошибке сервера Telegram повторяет до 3 раз;
  • считает: сколько ушло, сколько ждали, сколько было 429 и ошибок (services/load_monitor).

Удаление сообщений идёт своей очередью (DELETE_RATE), чтобы «🧹 Удалить у всех» не тормозило вопросы.

«⚡ Платное ускорение» (allow_paid_broadcast, Bot API 7.11): если владелец включил и очередь
вопросов не успевает, вопросы теста уходят сверх лимита за 0,1 звезды Telegram за сообщение.
Звёзд на балансе бота нет — ускорение само выключается, владелец получает сообщение.
"""
import asyncio
import contextlib
import contextvars
import logging
import random
import time
from collections import deque

from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.exceptions import (TelegramBadRequest, TelegramNetworkError, TelegramRetryAfter,
                                TelegramServerError)

log = logging.getLogger(__name__)

HIGH, NORMAL, LOW = 0, 1, 2
PRIORITY: contextvars.ContextVar = contextvars.ContextVar("tg_priority", default=NORMAL)

SEND_RATE = 30.0          # сообщений в секунду на всех (официальный ориентир Telegram)
SEND_BURST = 30
DELETE_RATE = 25.0
DELETE_BURST = 25
NET_TRIES = {HIGH: 9, NORMAL: 3, LOW: 3}   # сбой сети / 5xx: попыток всего (вопрос теста — ~1 минута)
MAX_WAIT = {HIGH: 900.0, NORMAL: 300.0, LOW: 180.0}   # сколько всего ждать по 429, потом сдаться
BOOST_BACKLOG = 40        # ждущих вопросов больше этого — включается платное ускорение (если разрешено)

SEND_METHODS = {
    "sendMessage", "sendPhoto", "sendPoll", "sendDocument", "sendVideo", "sendAnimation", "sendAudio",
    "sendVoice", "sendVideoNote", "sendMediaGroup", "sendSticker", "sendLocation", "sendContact",
    "sendDice", "copyMessage", "copyMessages", "forwardMessage", "forwardMessages", "sendInvoice",
    "editMessageText", "editMessageCaption", "editMessageMedia", "editMessageReplyMarkup", "stopPoll",
    "pinChatMessage", "unpinChatMessage",
}
BOOSTABLE = {"sendMessage", "sendPhoto", "sendPoll", "sendDocument", "sendMediaGroup", "copyMessage"}
DELETE_METHODS = {"deleteMessage", "deleteMessages"}
# Эти идут мимо очередей: опрос обновлений, мгновенные ответы на кнопки, служебные
NO_RETRY = {"getUpdates", "answerCallbackQuery", "answerInlineQuery", "answerPreCheckoutQuery",
            "logOut", "close", "deleteWebhook", "setWebhook"}

stats = {
    "sent": 0, "retry_429": 0, "net_retry": 0, "failed": 0, "boosted": 0,
    "wait_max": 0.0, "since": time.time(),
}
_waits = deque(maxlen=500)          # (момент, сколько ждали в очереди, приоритет)
_errors = deque(maxlen=200)         # (момент, метод, текст)
_boost = {"on": None, "checked": 0.0}


@contextlib.contextmanager
def priority(level: int):
    """with tg_flow.priority(tg_flow.HIGH): ... — все запросы внутри с этим приоритетом."""
    tok = PRIORITY.set(level)
    try:
        yield
    finally:
        PRIORITY.reset(tok)


def set_priority(level: int) -> None:
    """Для фоновых задач целиком (рассылка, уборка): приоритет до конца задачи."""
    PRIORITY.set(level)


class Lane:
    """Ведро жетонов с очередью по приоритетам и общей паузой после 429."""

    def __init__(self, name: str, rate: float, burst: int):
        self.name, self.rate, self.burst = name, float(rate), int(burst)
        self.tokens = float(burst)
        self.t = time.monotonic()
        self.paused_until = 0.0
        self.queues = (deque(), deque(), deque())
        self._runner = None
        self._since = {NORMAL: 0, LOW: 0}

    def waiting(self, level: int = None) -> int:
        if level is not None:
            return sum(1 for f in self.queues[level] if not f.done())
        return sum(1 for q in self.queues for f in q if not f.done())

    def _refill(self) -> None:
        now = time.monotonic()
        self.tokens = min(self.burst, self.tokens + (now - self.t) * self.rate)
        self.t = now

    def pause(self, seconds: float) -> None:
        self.paused_until = max(self.paused_until, time.monotonic() + max(0.0, seconds))
        self.tokens = 0.0

    async def acquire(self, level: int) -> float:
        """Дождаться своей очереди. Возвращает, сколько ждали (сек)."""
        t0 = time.monotonic()
        self._refill()
        if not any(self.queues) and t0 >= self.paused_until and self.tokens >= 1:
            self.tokens -= 1
            return 0.0
        fut = asyncio.get_running_loop().create_future()
        self.queues[max(HIGH, min(LOW, level))].append(fut)
        if self._runner is None or self._runner.done():
            self._runner = asyncio.ensure_future(self._run())
        await fut
        return time.monotonic() - t0

    def _pop(self, level):
        q = self.queues[level]
        while q:
            f = q.popleft()
            if not f.done():
                return f
        return None

    # Вопросы теста идут первыми, но без «голодания» остальных: при очереди каждое FAIR_EVERY[уровень]-е
    # место отдаётся ждущим этого уровня — приветствие, «Стоп», экраны админа не стоят минутами.
    FAIR_EVERY = {NORMAL: 4, LOW: 10}

    def _next(self):
        for lv in (NORMAL, LOW):
            self._since[lv] += 1
        for lv in (LOW, NORMAL):
            if self._since[lv] >= self.FAIR_EVERY[lv]:
                f = self._pop(lv)
                if f is not None:
                    self._since[lv] = 0
                    return f
        for lv in (HIGH, NORMAL, LOW):
            f = self._pop(lv)
            if f is not None:
                if lv != HIGH:
                    self._since[lv] = 0
                return f
        return None

    async def _run(self) -> None:
        while any(self.queues):
            now = time.monotonic()
            if now < self.paused_until:
                await asyncio.sleep(self.paused_until - now)
                continue
            self._refill()
            if self.tokens < 1:
                await asyncio.sleep(max(0.005, (1 - self.tokens) / self.rate))
                continue
            f = self._next()
            if f is None:
                break
            self.tokens -= 1
            f.set_result(None)
            await asyncio.sleep(0)


send_lane = Lane("send", SEND_RATE, SEND_BURST)
delete_lane = Lane("delete", DELETE_RATE, DELETE_BURST)


def configure(send_rate: float = None, delete_rate: float = None) -> None:
    if send_rate:
        send_lane.rate = float(send_rate)
        send_lane.burst = max(1, int(send_rate))
    if delete_rate:
        delete_lane.rate = float(delete_rate)
        delete_lane.burst = max(1, int(delete_rate))


def _boost_allowed() -> bool:
    """Платное ускорение разрешено владельцем? (settings tg_paid_boost = 1). Кэш 10 с."""
    now = time.time()
    if _boost["on"] is None or now - _boost["checked"] > 10:
        try:
            import database as db
            row = db.fetchone("SELECT value FROM settings WHERE key='tg_paid_boost'")
            _boost["on"] = bool(row and str(row.get("value")) == "1")
        except Exception:
            _boost["on"] = False
        _boost["checked"] = now
    return bool(_boost["on"])


def set_boost(on: bool) -> None:
    import database as db
    db.execute("INSERT INTO settings (key, value) VALUES ('tg_paid_boost', ?) "
               "ON CONFLICT(key) DO UPDATE SET value=excluded.value", ("1" if on else "0",))
    _boost["on"], _boost["checked"] = bool(on), time.time()


def _boost_failed(err: str) -> None:
    """Звёзд не хватило или Telegram не принял ускорение — выключаем и говорим владельцу."""
    try:
        set_boost(False)
    except Exception:
        pass
    try:
        from services import load_monitor
        load_monitor.alert("boost", "⚡ Платное ускорение выключено: Telegram не принял его "
                                    f"({err[:120]}). Вопросы идут в обычной очереди.")
    except Exception:
        pass


def _record_error(name: str, e: Exception) -> None:
    _errors.append((time.time(), name, f"{type(e).__name__}: {str(e)[:160]}"))


class FlowMiddleware(BaseRequestMiddleware):
    async def __call__(self, make_request, bot, method):
        name = getattr(method, "__api_method__", type(method).__name__)
        if name == "answerCallbackQuery":
            # Ответ на нажатие кнопки лишь убирает «часики». Его отказ (сбой Telegram, «query is too old»
            # после перезапуска) не должен обрывать само действие кнопки — раньше обработчик падал.
            try:
                return await make_request(bot, method)
            except (TelegramNetworkError, TelegramServerError, TelegramRetryAfter, TelegramBadRequest) as e:
                _record_error(name, e)
                return True
        if name in NO_RETRY:
            return await make_request(bot, method)
        level = PRIORITY.get()
        lane = send_lane if name in SEND_METHODS else delete_lane if name in DELETE_METHODS else None
        waited_429 = 0.0
        net_fail = 0
        boosted = False
        while True:
            if lane is not None and not boosted:
                if (level == HIGH and lane is send_lane and name in BOOSTABLE
                        and lane.waiting(HIGH) >= BOOST_BACKLOG and _boost_allowed()):
                    boosted = True
                    try:
                        setattr(method, "allow_paid_broadcast", True)
                    except Exception:
                        boosted = False
                if not boosted:
                    w = await lane.acquire(level)
                    _waits.append((time.time(), w, level))
                    if w > stats["wait_max"]:
                        stats["wait_max"] = w
            try:
                res = await make_request(bot, method)
                stats["sent"] += 1
                if boosted:
                    stats["boosted"] += 1
                return res
            except TelegramRetryAfter as e:
                stats["retry_429"] += 1
                ra = float(getattr(e, "retry_after", 1) or 1)
                if lane is not None and not boosted:
                    lane.pause(ra)
                if waited_429 + ra > MAX_WAIT.get(level, 300.0):
                    stats["failed"] += 1
                    _record_error(name, e)
                    raise
                waited_429 += ra
                await asyncio.sleep(ra + random.uniform(0.05, 0.4))
            except TelegramBadRequest as e:
                if boosted and any(k in str(e).upper() for k in ("PAID", "STAR", "BALANCE", "BROADCAST")):
                    _boost_failed(str(e))
                    boosted = False
                    try:
                        delattr(method, "allow_paid_broadcast")
                    except Exception:
                        try:
                            setattr(method, "allow_paid_broadcast", None)
                        except Exception:
                            pass
                    continue
                raise
            except (TelegramNetworkError, TelegramServerError) as e:
                net_fail += 1
                stats["net_retry"] += 1
                if net_fail >= NET_TRIES.get(level, 3):
                    stats["failed"] += 1
                    _record_error(name, e)
                    raise
                await asyncio.sleep(min(8.0, 0.6 * (2 ** (net_fail - 1))) + random.uniform(0, 0.3))


def snapshot() -> dict:
    now = time.time()
    recent = [w for (t, w, _l) in _waits if now - t < 60]
    recent_hi = [w for (t, w, lv) in _waits if now - t < 60 and lv == HIGH]
    return {
        **{k: v for k, v in stats.items()},
        "queue_send": send_lane.waiting(), "queue_send_high": send_lane.waiting(HIGH),
        "queue_delete": delete_lane.waiting(),
        "paused": max(0.0, send_lane.paused_until - time.monotonic()),
        "wait_avg_60s": (sum(recent) / len(recent)) if recent else 0.0,
        "wait_max_60s": max(recent) if recent else 0.0,
        "wait_high_avg_60s": (sum(recent_hi) / len(recent_hi)) if recent_hi else 0.0,
        "errors_60s": sum(1 for (t, _n, _e) in _errors if now - t < 60),
        "last_errors": [e for (_t, _n, e) in list(_errors)[-5:]],
        "send_rate": send_lane.rate, "boost": _boost_allowed(),
    }
