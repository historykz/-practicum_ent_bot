"""
Тест по доступу: участникам закрытого канала или всем по ссылке (v111).

Админ: тест → «🔑 Доступ: канал / ссылка» → кому (канал / все / конкретный человек) → формат
вопросов (текст или защищённые картинки) → срок доступа → попытки → время на попытку →
просмотр ошибок → подтверждение → публикация в канале с кнопками «🚀 Начать тестирование» и
«📤 Поделиться» (или просто ссылка).

Ученик жмёт «Начать тестирование» → бот (/start ct_<код>) проверяет: состоит ли в канале
(бот обязан быть админом канала), открыт ли доступ, остались ли попытки. Ссылка сама по себе
доступа не даёт. Участие в канале и срок проверяются перед каждым вопросом; кто вышел из канала —
тест останавливается, ответы сохраняются. По окончании срока бот сам закрывает доступ и
завершает незаконченные попытки, время на попытку — так же.

Результат ученику — с местом в рейтинге (лучшая попытка каждого, при равных баллах — кто быстрее).
Время — по Казахстану (UTC+5). Все попытки и ответы остаются в базе (test_attempts, attempt_answers).
"""
import asyncio
import json
import logging
import re
import secrets
import time
from datetime import datetime, timedelta
from typing import Optional

import config
import database as db
import utils

log = logging.getLogger(__name__)

KZ = timedelta(hours=5)
ACTIVE = ("in_progress", "idle", "paused", "user_paused")
MEMBER_STATUSES = ("creator", "administrator", "member")
MEMBER_CACHE_SECONDS = 60          # перед стартом
MEMBER_CACHE_GUARD = 300           # во время теста: выход из канала и так приходит событием chat_member
NEVER = "9999-12-31T00:00:00"      # сообщение само не удаляется — только кнопкой «🧹 Удалить у всех»
DELETE_AFTER_HOURS = 24
PERIODS = {"1h": ("1 час", 1), "2h": ("2 часа", 2), "24h": ("24 часа", 24)}
MONTHS = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября",
          "ноября", "декабря"]

_member_cache: dict = {}


# ===================== время =====================

def now() -> datetime:
    return datetime.utcnow().replace(microsecond=0)


def iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat(timespec="seconds") if dt else None


def parse(v) -> Optional[datetime]:
    return utils.parse_utc_naive(v) if v else None


def kz(dt: Optional[datetime]) -> Optional[datetime]:
    return dt + KZ if dt else None


def hm(dt: Optional[datetime]) -> str:
    return kz(dt).strftime("%H:%M") if dt else ""


def when(dt: Optional[datetime], ref: Optional[datetime] = None) -> str:
    """«сегодня в 20:00», «завтра в 20:00», «6 декабря в 20:00» — по Казахстану."""
    if not dt:
        return ""
    d, r = kz(dt), kz(ref or now())
    if d.date() == r.date():
        return f"сегодня в {d:%H:%M}"
    if d.date() == (r + timedelta(days=1)).date():
        return f"завтра в {d:%H:%M}"
    return f"{d.day} {MONTHS[d.month - 1]} в {d:%H:%M}"


def span(start: Optional[datetime], end: Optional[datetime]) -> str:
    """«с 20:00 до 22:00» или «с 6 декабря 20:00 до 7 декабря 22:00»."""
    if not end:
        return "бессрочно"
    s, e = kz(start or now()), kz(end)
    if s.date() == e.date():
        return f"с {s:%H:%M} до {e:%H:%M}" + ("" if s.date() == kz(now()).date() else f" ({s.day} {MONTHS[s.month - 1]})")
    return f"с {s.day} {MONTHS[s.month - 1]} {s:%H:%M} до {e.day} {MONTHS[e.month - 1]} {e:%H:%M}"


def plural(n: int, one: str, few: str, many: str) -> str:
    n = abs(int(n))
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


def duration_text(seconds) -> str:
    s = int(seconds or 0)
    if s < 60:
        return f"{s} сек"
    m, s = divmod(s, 60)
    if m < 60:
        return f"{m} мин {s} сек" if s else f"{m} мин"
    h, m = divmod(m, 60)
    return f"{h} ч {m} мин"


def length_text(minutes: int) -> str:
    m = int(minutes or 0)
    if m % 1440 == 0 and m:
        d = m // 1440
        return f"{d} {plural(d, 'день', 'дня', 'дней')}"
    if m % 60 == 0 and m:
        h = m // 60
        return f"{h} {plural(h, 'час', 'часа', 'часов')}"
    return f"{m} мин"


# ===================== каналы =====================

def channels() -> list:
    return db.fetchall("SELECT * FROM access_channels ORDER BY added_at DESC")


def upsert_channel(chat_id: int, title: str = "", username: str = "", added_by: Optional[int] = None) -> None:
    db.execute("INSERT INTO access_channels (chat_id, title, username, added_by) VALUES (?,?,?,?) "
               "ON CONFLICT(chat_id) DO UPDATE SET title=excluded.title, username=excluded.username",
               (int(chat_id), title or "", username or "", added_by))


def forget_channel(chat_id: int) -> None:
    db.execute("DELETE FROM access_channels WHERE chat_id=?", (int(chat_id),))


async def bot_is_admin(bot, chat_id: int) -> bool:
    try:
        me = await bot.get_me()
        m = await bot.get_chat_member(chat_id, me.id)
        return getattr(m, "status", "") in ("administrator", "creator")
    except Exception as e:
        log.info("канал %s: бот не админ или нет доступа: %s", chat_id, e)
        return False


async def add_channel(bot, ref, added_by: int) -> tuple:
    """ref — id канала, @username, ссылка t.me/… или объект чата из пересланного поста.
    (True, чат) — добавлен; (False, причина)."""
    target = ref
    if isinstance(ref, str):
        r = ref.strip()
        m = re.search(r"(?:t\.me/|telegram\.me/)([A-Za-z0-9_]{4,})", r)
        if m:
            target = "@" + m.group(1)
        elif re.fullmatch(r"-?\d{5,}", r):
            target = int(r)
        elif re.fullmatch(r"@?[A-Za-z0-9_]{4,}", r):
            target = r if r.startswith("@") else "@" + r
        else:
            return False, "Не понял, какой это канал. Перешлите сюда любой пост из канала или пришлите @username канала."
    try:
        chat = await bot.get_chat(target.id if hasattr(target, "id") else target)
    except Exception as e:
        return False, f"Telegram не нашёл канал ({e}). Бота нужно добавить в канал администратором."
    if getattr(chat, "type", "") not in ("channel", "supergroup", "group"):
        return False, "Это не канал."
    if not await bot_is_admin(bot, chat.id):
        return False, ("Бот не администратор в этом канале. Добавьте бота в канал администратором — без этого "
                       "он не может проверить, кто подписан.")
    upsert_channel(chat.id, chat.title or "", getattr(chat, "username", "") or "", added_by)
    return True, chat


# ===================== доступ =====================

def get(access_id: int) -> Optional[dict]:
    return db.fetchone("SELECT * FROM test_access WHERE id=?", (int(access_id),))


def by_code(code: str) -> Optional[dict]:
    return db.fetchone("SELECT * FROM test_access WHERE code=?", (str(code),))


def for_test(test_id: int) -> list:
    return db.fetchall("SELECT * FROM test_access WHERE test_id=? AND status!='deleted' ORDER BY id DESC", (int(test_id),))


def create_draft(test_id: int, kind: str, channel_id: Optional[int], channel_title: str, admin_id: int) -> int:
    code = secrets.token_urlsafe(6).replace("-", "x").replace("_", "y")
    cur = db.execute("INSERT INTO test_access (test_id, kind, channel_id, channel_title, status, code, created_by) "
                     "VALUES (?,?,?,?,?,?,?)", (int(test_id), kind, channel_id, channel_title or "", "draft", code,
                                                admin_id))
    return cur.lastrowid


def update(access_id: int, **fields) -> None:
    if not fields:
        return
    cols = ", ".join(f"{k}=?" for k in fields)
    db.execute(f"UPDATE test_access SET {cols} WHERE id=?", (*fields.values(), int(access_id)))


def set_period(access_id: int, period: str, start: Optional[datetime] = None, end: Optional[datetime] = None) -> None:
    """Срок доступа. 1h/2h/24h — от момента подтверждения (или от сейчас, если доступ уже идёт),
    day — до 23:59 сегодня по Казахстану, custom — start/end заданы, forever — бессрочно."""
    acc = get(access_id)
    t0 = now()
    if period in PERIODS:
        start, end = t0, t0 + timedelta(hours=PERIODS[period][1])
    elif period == "day":
        local = kz(t0)
        start, end = t0, (local.replace(hour=23, minute=59, second=0) - KZ)
    elif period == "forever":
        start, end = t0, None
    if acc and acc.get("status") == "draft" and period != "custom":
        # черновик: точные границы посчитаем в момент подтверждения
        update(access_id, period=period, start_at=None, end_at=None)
        return
    update(access_id, period=period, start_at=iso(start), end_at=iso(end))


def parse_custom_period(text: str, ref: Optional[datetime] = None) -> tuple:
    """Текст админа → (start, end) в UTC или (None, ошибка).
    Понимает: «20:00-22:00» (сегодня; если уже прошло — завтра), «06.12 20:00 - 06.12 22:00»,
    «06.12.2026 20:00 - 07.12.2026 22:00», «3 часа», «2 дня», «90 минут»."""
    t0 = ref or now()
    s = (text or "").strip().lower().replace("–", "-").replace("—", "-")
    m = re.fullmatch(r"(\d+)\s*(ч|час|часа|часов|д|день|дня|дней|мин|минут|минуты)\.?", s)
    if m:
        n, unit = int(m.group(1)), m.group(2)
        if n <= 0:
            return None, "Нужно число больше нуля."
        delta = timedelta(days=n) if unit.startswith("д") else (timedelta(minutes=n) if unit.startswith("мин")
                                                               else timedelta(hours=n))
        return (t0, t0 + delta), None
    local_now = kz(t0)
    m = re.fullmatch(r"(\d{1,2})[:.](\d{2})\s*-\s*(\d{1,2})[:.](\d{2})", s)
    if m:
        h1, m1, h2, m2 = map(int, m.groups())
        if not (h1 < 24 and h2 < 24 and m1 < 60 and m2 < 60):
            return None, "Время указано неверно."
        st = local_now.replace(hour=h1, minute=m1, second=0)
        en = local_now.replace(hour=h2, minute=m2, second=0)
        if en <= st:
            en += timedelta(days=1)
        if en <= local_now:
            st, en = st + timedelta(days=1), en + timedelta(days=1)
        return (st - KZ, en - KZ), None
    part = r"(\d{1,2})\.(\d{1,2})(?:\.(\d{4}))?\s+(\d{1,2})[:.](\d{2})"
    m = re.fullmatch(part + r"\s*-\s*" + part, s)
    if m:
        g = m.groups()
        try:
            y1 = int(g[2] or local_now.year)
            y2 = int(g[7] or y1)
            st = datetime(y1, int(g[1]), int(g[0]), int(g[3]), int(g[4]))
            en = datetime(y2, int(g[6]), int(g[5]), int(g[8]), int(g[9]))
        except ValueError:
            return None, "Дата указана неверно."
        if en <= st:
            return None, "Конец должен быть позже начала."
        if en <= local_now:
            return None, "Это время уже прошло."
        return (st - KZ, en - KZ), None
    return None, ("Не понял. Примеры: «20:00-22:00», «06.12 20:00 - 06.12 22:00», «3 часа», «2 дня».")


def activate(access_id: int) -> None:
    """Подтверждение: черновик становится активным, относительный срок считается от сейчас."""
    acc = get(access_id)
    if not acc:
        return
    t0 = now()
    p = acc.get("period") or "forever"
    start, end = parse(acc.get("start_at")), parse(acc.get("end_at"))
    if p in PERIODS:
        start, end = t0, t0 + timedelta(hours=PERIODS[p][1])
    elif p == "day":
        start, end = t0, kz(t0).replace(hour=23, minute=59, second=0) - KZ
    elif p == "forever":
        start, end = t0, None
    update(access_id, status="active", start_at=iso(start or t0), end_at=iso(end), closed_at=None)


def close(access_id: int) -> None:
    t0 = now()
    acc = get(access_id)
    end = parse(acc.get("end_at")) if acc else None
    update(access_id, status="closed", closed_at=iso(t0), end_at=iso(t0 if not end or end > t0 else end))


def period_label(acc: dict) -> str:
    p = acc.get("period") or "forever"
    if p in PERIODS:
        return PERIODS[p][0]
    if p == "day":
        return "до конца дня"
    if p == "forever":
        return "бессрочно"
    st, en = parse(acc.get("start_at")), parse(acc.get("end_at"))
    if st and en:
        return length_text(int((en - st).total_seconds() // 60))
    return "своё время"


def window(acc: dict, t: Optional[datetime] = None) -> str:
    """before | open | after"""
    t = t or now()
    if acc.get("status") == "closed":
        return "after"
    st, en = parse(acc.get("start_at")), parse(acc.get("end_at"))
    if st and t < st:
        return "before"
    if en and t >= en:
        return "after"
    return "open"


def attempts_label(n) -> str:
    n = int(n or 0)
    return "без ограничений" if n <= 0 else f"{n}"


def minutes_label(n) -> str:
    n = int(n or 0)
    return "без ограничения" if n <= 0 else length_text(n)


def mistakes_label(acc: dict) -> str:
    m = acc.get("mistakes") or "allow"
    if m == "deny":
        return "запрещён"
    return f"1 раз, {length_text(mistakes_minutes(acc))} после теста, пока открыт доступ"


def question_count(test_id: int) -> int:
    return db.fetchone("SELECT COUNT(*) AS c FROM questions WHERE test_id=?", (int(test_id),))["c"]


def deep_link(acc: dict) -> str:
    bu = config.BOT_USERNAME or getattr(config, "WEB_BOT_USERNAME", "") or "bot"
    return f"https://t.me/{bu}?start=ct_{acc['code']}"


def summary_text(acc: dict) -> str:
    test = db.fetchone("SELECT id, title, is_private FROM tests WHERE id=?", (acc["test_id"],)) or {}
    who = (f"участникам канала «{utils.escape_html(acc.get('channel_title') or '')}»" if acc["kind"] == "channel"
           else "всем, у кого есть ссылка")
    st, en = parse(acc.get("start_at")), parse(acc.get("end_at"))
    if acc.get("status") == "draft":
        period = period_label(acc) if acc.get("period") != "custom" else span(st, en)
    else:
        period = f"{period_label(acc)} ({span(st, en)})" if en else "бессрочно"
    status = {"draft": "черновик", "active": "открыт", "closed": "закрыт"}.get(acc.get("status"), acc.get("status"))
    if acc.get("status") == "active" and window(acc) == "before":
        status = f"откроется {when(st)}"
    elif acc.get("status") == "active" and window(acc) == "after":
        status = "срок истёк"
    lines = [
        "📋 <b>Настройки тестирования</b>\n",
        f"Название: <b>{utils.escape_html(test.get('title') or '—')}</b>",
        f"Количество вопросов: {question_count(acc['test_id'])}",
        f"Доступ: {who}",
        f"Формат: {'🖼 защищённые изображения' if acc.get('fmt') == 'image' else '📝 текст'}",
        f"Персональные водяные знаки: {'включены' if acc.get('fmt') == 'image' else 'нет (текст)'}",
        f"Время доступа: {period}",
        f"Количество попыток: {attempts_label(acc.get('attempts'))}",
        f"Время прохождения: {minutes_label(acc.get('attempt_minutes'))}",
        f"Просмотр ошибок: {mistakes_label(acc)}",
        f"Автоудаление вопросов: {'через 24 часа' if acc.get('fmt') == 'image' else 'нет'}",
        f"Статус: <b>{status}</b>",
    ]
    if acc.get("status") != "draft":
        used = db.fetchone("SELECT COUNT(DISTINCT user_id) AS u, COUNT(*) AS a FROM test_attempts WHERE access_id=?",
                           (acc["id"],))
        lines.append(f"Участников: {used['u']} · попыток: {used['a']}")
    if not test.get("is_private"):
        lines.append("\n⚠️ Тест открыт в каталоге бота — там его можно пройти и без канала. "
                     "Чтобы проходили только по этому доступу, сделайте тест приватным.")
    return "\n".join(lines)


def post_text(acc: dict) -> str:
    test = db.fetchone("SELECT title FROM tests WHERE id=?", (acc["test_id"],)) or {}
    st, en = parse(acc.get("start_at")), parse(acc.get("end_at"))
    lines = [f"📚 <b>ТЕСТИРОВАНИЕ: {utils.escape_html((test.get('title') or '').upper())}</b>\n",
             f"📋 Количество вопросов: {question_count(acc['test_id'])}"]
    if en:
        lines.append(f"⏳ Срок доступа: {period_label(acc)}")
        lines.append(f"🕒 Время проведения: {span(st, en)}")
    else:
        lines.append("⏳ Доступ: бессрочно")
    lines.append(f"⏱ Время прохождения: {minutes_label(acc.get('attempt_minutes'))}")
    lines.append(f"🔄 Количество попыток: {attempts_label(acc.get('attempts'))}")
    if acc.get("kind") == "channel":
        lines.append("\n🔒 Тестирование доступно только участникам данного канала.")
    if en:
        lines.append("Успейте пройти тестирование до закрытия доступа!")
    return "\n".join(lines)


def post_kb(acc: dict):
    from urllib.parse import quote
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
    link = deep_link(acc)
    title = (db.fetchone("SELECT title FROM tests WHERE id=?", (acc["test_id"],)) or {}).get("title") or "Тестирование"
    share = f"https://t.me/share/url?url={quote(link)}&text={quote('📚 ' + title)}"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🚀 Начать тестирование", url=link)],
        [InlineKeyboardButton(text="📤 Поделиться тестированием", url=share)]])


async def publish(bot, acc: dict, chat_id: Optional[int] = None) -> tuple:
    target = chat_id or acc.get("channel_id")
    if not target:
        return False, "Не выбран канал."
    try:
        m = await bot.send_message(target, post_text(acc), parse_mode="HTML", reply_markup=post_kb(acc),
                                   disable_web_page_preview=True)
    except Exception as e:
        return False, f"Не получилось опубликовать: {e}. Проверьте, что бот — администратор канала с правом публикации."
    update(acc["id"], post_chat_id=int(target), post_message_id=m.message_id)
    return True, m


async def mark_post_closed(bot, acc: dict) -> None:
    """После окончания срока — пост в канале: «Доступ закрыт…», без кнопок."""
    if not acc.get("post_chat_id") or not acc.get("post_message_id"):
        return
    en = parse(acc.get("end_at")) or now()
    try:
        await bot.edit_message_text(post_text(acc) + f"\n\n🔒 <b>Доступ закрыт в {hm(en)}. Тестирование завершено.</b>",
                                    chat_id=acc["post_chat_id"], message_id=acc["post_message_id"],
                                    parse_mode="HTML", reply_markup=None, disable_web_page_preview=True)
    except Exception as e:
        log.info("пост теста %s: не обновил: %s", acc["id"], e)


# ===================== ученик =====================

async def is_member(bot, channel_id: int, tg_id: int, max_age: int = MEMBER_CACHE_SECONDS) -> Optional[bool]:
    """True — в канале, False — нет, None — Telegram сейчас не ответил (перегрузка, сбой сети).

    v113: раньше любой сбой проверки считался «не участник»: под нагрузкой честные ученики
    получали «нет доступа», а идущий тест останавливался как «вышел из канала»."""
    key = (int(channel_id), int(tg_id))
    hit = _member_cache.get(key)
    if hit and time.time() - hit[0] < max_age:
        return hit[1]
    from aiogram.exceptions import TelegramBadRequest
    try:
        m = await bot.get_chat_member(channel_id, tg_id)
        st = getattr(m, "status", "")
        ok = st in MEMBER_STATUSES or (st == "restricted" and bool(getattr(m, "is_member", False)))
    except TelegramBadRequest as e:
        low = str(e).lower()
        if "user not found" in low or "participant" in low or "user_not_participant" in low:
            ok = False
        else:
            log.warning("канал %s: не могу проверить участника %s: %s", channel_id, tg_id, e)
            return hit[1] if hit else None
    except Exception as e:
        log.info("канал %s, пользователь %s: %s", channel_id, tg_id, e)
        return hit[1] if hit else None
    set_member(channel_id, tg_id, ok)
    return ok


def set_member(channel_id: int, tg_id: int, ok: bool) -> None:
    """Событие chat_member (вступил/вышел) или свежая проверка."""
    now_t = time.time()
    _member_cache[(int(channel_id), int(tg_id))] = (now_t, bool(ok))
    if len(_member_cache) > 60000:
        for k in [k for k, v in _member_cache.items() if now_t - v[0] > MEMBER_CACHE_GUARD]:
            _member_cache.pop(k, None)


def user_attempts(access_id: int, user_id: int) -> list:
    return db.fetchall("SELECT * FROM test_attempts WHERE access_id=? AND user_id=? ORDER BY id", (int(access_id),
                                                                                                  int(user_id)))


def allowed_attempts(acc: dict, tg_id: int) -> int:
    """0 — без ограничений."""
    base = int(acc.get("attempts") or 0)
    if base <= 0:
        return 0
    row = db.fetchone("SELECT extra FROM test_access_extra WHERE access_id=? AND tg_id=?", (acc["id"], int(tg_id)))
    return base + int((row or {}).get("extra") or 0)


def give_extra(access_id: int, tg_id: int, n: int = 1) -> None:
    db.execute("INSERT INTO test_access_extra (access_id, tg_id, extra) VALUES (?,?,?) "
               "ON CONFLICT(access_id, tg_id) DO UPDATE SET extra=extra+excluded.extra", (int(access_id), int(tg_id), n))


NO_ACCESS = "🔒 У вас нет доступа к данному тестированию.\nДля получения доступа обратитесь к администратору."


async def check(bot, acc: Optional[dict], user: dict) -> tuple:
    """Можно ли этому человеку начать. (код, текст):
    ok | continue | no_access | before | after | no_tries | gone."""
    if not acc or acc.get("status") in ("draft", "deleted"):
        return "gone", "🔒 Это тестирование недоступно."
    if acc["kind"] == "channel":
        mem = await is_member(bot, acc["channel_id"], user["tg_id"])
        if mem is None:
            return "retry", ("⏳ Не получилось проверить доступ: Telegram сейчас перегружен.\n"
                             "Нажмите ещё раз через минуту.")
        if not mem:
            return "no_access", NO_ACCESS        # ни названия канала, ни кнопок
    w = window(acc)
    if w == "before":
        return "before", f"⏳ Тестирование ещё не началось.\nДоступ будет открыт {when(parse(acc['start_at']))}."
    if w == "after":
        en = parse(acc.get("end_at")) or parse(acc.get("closed_at")) or now()
        return "after", (f"🔒 Доступ закрыт.\nТестирование завершено в {hm(en)}. "
                         "Установленный срок доступа истёк.")
    tries = user_attempts(acc["id"], user["id"])
    if any(a["status"] in ACTIVE for a in tries):
        return "continue", "▶️ У вас есть незавершённая попытка — можно продолжить."
    limit = allowed_attempts(acc, user["tg_id"])
    if limit and len(tries) >= limit:
        return "no_tries", ("⚠️ Вы использовали все доступные попытки прохождения данного тестирования.\n"
                            "Повторное прохождение недоступно.")
    return "ok", ""


def welcome_text(acc: dict, user: dict) -> str:
    test = db.fetchone("SELECT title FROM tests WHERE id=?", (acc["test_id"],)) or {}
    tries = len(user_attempts(acc["id"], user["id"]))
    limit = allowed_attempts(acc, user["tg_id"])
    head = (f"✅ У вас есть доступ к данному тестированию, поскольку вы являетесь участником канала "
            f"«{utils.escape_html(acc.get('channel_title') or '')}»." if acc["kind"] == "channel"
            else "✅ У вас есть доступ к данному тестированию.")
    lines = [head, "", f"📚 Тест: <b>{utils.escape_html(test.get('title') or '')}</b>",
             f"📋 Вопросов: {question_count(acc['test_id'])}",
             f"⏱ Время на прохождение: {minutes_label(acc.get('attempt_minutes'))}",
             f"🔄 Попытка: {tries + 1} из {limit}" if limit else "🔄 Попыток: без ограничений"]
    en = parse(acc.get("end_at"))
    if en:
        lines.append(f"⏳ Доступ открыт до {hm(en)}" + ("" if kz(en).date() == kz(now()).date()
                                                        else f" ({kz(en).day} {MONTHS[kz(en).month - 1]})"))
    lines += ["", "Нажмите кнопку ниже, чтобы приступить к тестированию."]
    return "\n".join(lines)


async def start_attempt(bot, acc: dict, user: dict, chat_id: int) -> tuple:
    """Новая попытка по доступу. (True, attempt_id) или (False, текст)."""
    from services import test_runner as tr
    code, text = await check(bot, acc, user)
    if code == "continue":
        a = next(a for a in user_attempts(acc["id"], user["id"]) if a["status"] in ACTIVE)
        if a["status"] != "in_progress":
            db.execute("UPDATE test_attempts SET status='in_progress', pause_time=NULL, missed_questions_counter=0 "
                       "WHERE id=?", (a["id"],))
        await tr.send_current_question(bot, a["id"], chat_id)
        return True, a["id"]
    if code != "ok":
        return False, text
    aid = tr.create_attempt(user["id"], acc["test_id"], user.get("language") or "ru")
    if not aid:
        return False, "⚠️ Этот тест сейчас нельзя пройти в боте. Обратитесь к администратору."
    mins = int(acc.get("attempt_minutes") or 0)
    deadline = now() + timedelta(minutes=mins) if mins > 0 else None
    # конец срока доступа сюда не пишем: его проверяет guard/tick по самому доступу (его можно продлить)
    # v114: время удаления всех картинок попытки фиксируется в момент «Начать тестирование»
    db.execute("UPDATE test_attempts SET access_id=?, ct_deadline_at=?, media_delete_at=? WHERE id=?",
               (acc["id"], iso(deadline), iso(now() + timedelta(hours=DELETE_AFTER_HOURS)), aid))
    await tr.send_current_question(bot, aid, chat_id)
    return True, aid


def attempt_format(attempt: dict, test: dict) -> str:
    """text | image для этой попытки: по доступу, иначе настройка теста."""
    if attempt.get("access_id"):
        acc = get(attempt["access_id"])
        if acc:
            return acc.get("fmt") or "text"
    return (test or {}).get("question_format") or "text"


END_TEXTS = {
    "time": "⏱ Время на прохождение вышло — тестирование завершено. Ваши ответы сохранены.",
    "left": "🔒 Вы больше не участник канала — доступ к тестированию закрыт. Ваши ответы сохранены.",
    "closed_admin": "⏹ Администратор завершил тестирование. Ваши ответы сохранены.",
}


def closed_text(acc: dict) -> str:
    en = parse(acc.get("end_at")) or now()
    return f"🔒 Доступ закрыт.\nТестирование завершено в {hm(en)}. Установленный срок доступа истёк."


async def end_attempt(bot, attempt_id: int, reason: str) -> bool:
    """Завершить попытку не по воле ученика (время, срок, вышел из канала). Ответы сохраняются,
    неотвеченные — «без ответа». True — завершили."""
    from services import test_runner as tr
    a = db.fetchone("SELECT a.*, u.tg_id FROM test_attempts a JOIN users u ON u.id=a.user_id WHERE a.id=?",
                    (int(attempt_id),))
    if not a or a["status"] not in ACTIVE:
        return False
    db.execute("UPDATE test_attempts SET end_reason=? WHERE id=?", (reason, a["id"]))
    tr.cancel_timer(a["id"])
    try:
        await tr._stop_active_poll(bot, a["id"])
    except Exception:
        pass
    acc = get(a["access_id"]) if a.get("access_id") else None
    text = closed_text(acc) if reason == "closed" and acc else END_TEXTS.get(reason, "Тестирование завершено.")
    try:
        await bot.send_message(a["tg_id"], text)
    except Exception:
        pass
    await tr.finalize_attempt(bot, a["id"], a["tg_id"], aborted=False)
    return True


async def guard(bot, attempt: dict, chat_id: int) -> bool:
    """Перед каждым вопросом: срок, время на попытку, участие в канале. False — попытка завершена."""
    acc = get(attempt["access_id"])
    if not acc:
        return True
    dl = parse(attempt.get("ct_deadline_at"))
    if window(acc) == "after":
        await end_attempt(bot, attempt["id"], "closed")
        return False
    if dl and now() >= dl:
        await end_attempt(bot, attempt["id"], "time")
        return False
    if acc["kind"] == "channel":
        tg = db.fetchone("SELECT tg_id FROM users WHERE id=?", (attempt["user_id"],))
        # None (Telegram не ответил) — не выгоняем: тест идёт дальше, проверим на следующем вопросе
        if tg and await is_member(bot, acc["channel_id"], tg["tg_id"], max_age=MEMBER_CACHE_GUARD) is False:
            await end_attempt(bot, attempt["id"], "left")
            return False
    return True


# ===================== результат и рейтинг =====================

def _points(qids: list) -> dict:
    if not qids:
        return {}
    from services import typed_answers as _ta
    rows = db.fetchall(f"SELECT id, score FROM questions WHERE id IN ({','.join('?' * len(qids))})", tuple(qids))
    return {r["id"]: _ta.points_of(dict(r)) for r in rows}


def score_of(attempt: dict) -> dict:
    """Баллы попытки: {correct, wrong, skipped, total, score, max, percent, seconds}."""
    try:
        qids = json.loads(attempt.get("question_order") or "[]")
    except (ValueError, TypeError):
        qids = []
    pts = _points(qids)
    ans = db.fetchall("SELECT question_id, is_correct, skipped FROM attempt_answers WHERE attempt_id=?", (attempt["id"],))
    ok = {r["question_id"] for r in ans if r["is_correct"] and not r["skipped"]}
    wrong = {r["question_id"] for r in ans if not r["is_correct"] and not r["skipped"]}
    total = len(qids)
    sc = sum(pts.get(q, 1) for q in ok)
    mx = sum(pts.get(q, 1) for q in qids) or total
    st, en = parse(attempt.get("start_time")), parse(attempt.get("end_time"))
    secs = int((en - st).total_seconds()) if st and en else 0
    return {"correct": len(ok), "wrong": len(wrong), "skipped": max(0, total - len(ok) - len(wrong)), "total": total,
            "score": sc, "max": mx, "percent": round(100 * sc / mx, 1) if mx else 0.0, "seconds": max(0, secs)}


def store_score(attempt_id: int) -> dict:
    """v113: итог попытки по доступу — в саму попытку (ct_score, ct_max, ct_seconds, ct_net_seconds).
    Рейтинг потом считается одним запросом, а не пересчётом всех ответов всех учеников на каждого
    закончившего (при 2000 участниках это были миллионы запросов к базе).

    ct_net_seconds — «чистое» время: сумма времени от показа вопроса до ответа. Задержки самого
    бота и очереди Telegram в него не входят, поэтому при равных баллах место честное."""
    a = db.fetchone("SELECT * FROM test_attempts WHERE id=?", (int(attempt_id),))
    if not a:
        return {}
    sc = score_of(a)
    r = db.fetchone("SELECT SUM(response_time_ms) AS ms, COUNT(*) AS n FROM attempt_answers WHERE attempt_id=?",
                    (a["id"],)) or {}
    ms = int(r.get("ms") or 0)
    net = int(round(ms / 1000)) if ms > 0 else None
    db.execute("UPDATE test_attempts SET ct_score=?, ct_max=?, ct_seconds=?, ct_net_seconds=? WHERE id=?",
               (sc["score"], sc["max"], sc["seconds"], net, a["id"]))
    if a.get("access_id"):
        _lb_version[a["access_id"]] = _lb_version.get(a["access_id"], 0) + 1
    sc["net_seconds"] = net
    return sc


_lb_version: dict = {}
_lb_cache: dict = {}


def _backfill(access_id: int) -> None:
    for r in db.fetchall("SELECT id FROM test_attempts WHERE access_id=? AND status='finished' AND ct_score IS NULL",
                         (int(access_id),)):
        store_score(r["id"])


RANK_RULE = ("больше баллов — выше; при равных баллах — меньше время на ответы; при полном совпадении — "
             "кто раньше закончил")


def leaderboard(access_id: int) -> list:
    """Лучшая завершённая попытка каждого. Порядок (RANK_RULE): баллы ↓, время на ответы ↑
    (если его нет — время прохождения), время окончания ↑, номер попытки ↑ — мест «поровну» нет."""
    aid = int(access_id)
    ver = _lb_version.get(aid, 0)
    hit = _lb_cache.get(aid)
    if hit and hit[0] == ver and time.time() - hit[1] < 30:
        return hit[2]
    _backfill(aid)
    rows = db.fetchall(
        "SELECT x.*, u.tg_id, u.username, u.first_name, u.last_name FROM ("
        " SELECT t.*, ROW_NUMBER() OVER (PARTITION BY t.user_id ORDER BY t.ct_score DESC,"
        "   COALESCE(t.ct_net_seconds, t.ct_seconds) ASC, t.end_time ASC, t.id ASC) AS rn_,"
        "   COUNT(*) OVER (PARTITION BY t.user_id) AS tries_"
        " FROM test_attempts t WHERE t.access_id=? AND t.status='finished') x "
        "JOIN users u ON u.id=x.user_id WHERE x.rn_=1 "
        "ORDER BY x.ct_score DESC, COALESCE(x.ct_net_seconds, x.ct_seconds) ASC, x.end_time ASC, x.id ASC",
        (aid,))
    out = []
    for r in rows:
        mx = r.get("ct_max") or 0
        scv = r.get("ct_score") or 0
        sc = int(scv) if float(scv).is_integer() else scv
        mxv = int(mx) if float(mx).is_integer() else mx
        out.append({"attempt": r, "tries": int(r.get("tries_") or 1),
                    "s": {"score": sc, "max": mxv, "percent": round(100 * scv / mx, 1) if mx else 0.0,
                          "seconds": int(r.get("ct_seconds") or 0), "net_seconds": r.get("ct_net_seconds"),
                          "rank_seconds": int(r.get("ct_net_seconds") if r.get("ct_net_seconds") is not None
                                              else (r.get("ct_seconds") or 0)),
                          "correct": int(r.get("correct_answers") or 0), "wrong": int(r.get("wrong_answers") or 0),
                          "skipped": int(r.get("skipped_answers") or 0)}})
    _lb_cache[aid] = (ver, time.time(), out)
    return out


def rank(access_id: int, user_id: int) -> tuple:
    lb = leaderboard(access_id)
    for i, rec in enumerate(lb, 1):
        if rec["attempt"]["user_id"] == user_id:
            return i, len(lb)
    return None, len(lb)


MISTAKES_MINUTES = 10
MISTAKES_TEXT = {
    "deny": "🔒 Просмотр ошибок для этого тестирования закрыт администратором.",
    "used": "⚠️ Вы уже воспользовались просмотром ошибок. Повторный просмотр недоступен.",
    "expired": "🔒 Время просмотра ошибок истекло.",
    "closed": "🔒 Доступ к тестированию закрыт. Просмотр ошибок больше недоступен.",
    "wait": "Сначала завершите тестирование.",
}


def mistakes_minutes(acc: dict) -> int:
    return int(acc.get("mistakes_minutes") or MISTAKES_MINUTES) if acc.get("mistakes") == "timed" else MISTAKES_MINUTES


def mistakes_state(acc: dict, attempt: dict) -> tuple:
    """(состояние, до какого времени) — deny | closed | used | wait | open | expired.

    v114: разбор — ОДИН раз за попытку, в течение 10 минут после её окончания (или своего
    времени админа) и только пока открыт общий доступ к тестированию. Отметка об использовании —
    в базе (test_attempts.mistakes_used_at): перезапуск бота, повторная ссылка и другое
    устройство её не обнуляют."""
    m = acc.get("mistakes") or "allow"
    if m == "deny":
        return "deny", None
    if acc.get("status") in ("closed", "deleted") or window(acc) == "after":
        return "closed", None
    if attempt.get("mistakes_used_at"):
        return "used", None
    fin = parse(attempt.get("end_time"))
    if not fin or attempt.get("status") not in ("finished", "aborted"):
        return "wait", None
    until = fin + timedelta(minutes=mistakes_minutes(acc))
    en = parse(acc.get("end_at"))
    if en and en < until:
        until = en
    return ("open", until) if now() < until else ("expired", until)


def claim_mistakes(attempt_id: int, tg_id: int) -> tuple:
    """Проверить и сразу отметить использование. (True, '') — можно показывать; (False, текст)."""
    a = db.fetchone("SELECT a.*, u.tg_id FROM test_attempts a JOIN users u ON u.id=a.user_id WHERE a.id=?",
                    (int(attempt_id),))
    if not a or a["tg_id"] != tg_id:
        return False, "Это не ваша попытка."
    acc = get(a["access_id"]) if a.get("access_id") else None
    if not acc:
        return False, "Разбор недоступен."
    st, _until = mistakes_state(acc, a)
    if st != "open":
        return False, MISTAKES_TEXT.get(st, "Разбор недоступен.")
    cur = db.execute("UPDATE test_attempts SET mistakes_used_at=? WHERE id=? AND mistakes_used_at IS NULL",
                     (iso(now()), a["id"]))
    if getattr(cur, "rowcount", 1) != 1:
        return False, MISTAKES_TEXT["used"]
    return True, ""


def media_delete_at(attempt: dict) -> datetime:
    """v114: единое время удаления всех картинок попытки — начало попытки + 24 часа. Записывается
    один раз и потом не меняется (разбор ошибок, повторные нажатия, перезапуск его не продлевают)."""
    fixed = parse(attempt.get("media_delete_at"))
    if fixed:
        return fixed
    st = parse(attempt.get("start_time")) or now()
    at = st + timedelta(hours=DELETE_AFTER_HOURS)
    db.execute("UPDATE test_attempts SET media_delete_at=COALESCE(media_delete_at, ?) WHERE id=?",
               (iso(at), attempt["id"]))
    row = db.fetchone("SELECT media_delete_at FROM test_attempts WHERE id=?", (attempt["id"],))
    return parse((row or {}).get("media_delete_at")) or at


def _who(u: dict) -> str:
    if u.get("username"):
        return "@" + u["username"]
    return " ".join(x for x in (u.get("first_name"), u.get("last_name")) if x) or "—"


def result_text(attempt_id: int, aborted: bool = False) -> tuple:
    """(текст, клавиатура) итога попытки по доступу."""
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
    a = db.fetchone("SELECT a.*, u.tg_id, u.username, u.first_name, u.last_name FROM test_attempts a "
                    "JOIN users u ON u.id=a.user_id WHERE a.id=?", (int(attempt_id),))
    acc = get(a["access_id"])
    test = db.fetchone("SELECT title FROM tests WHERE id=?", (a["test_id"],)) or {}
    s = score_of(a)
    n_try = len(user_attempts(acc["id"], a["user_id"]))
    limit = allowed_attempts(acc, a["tg_id"])
    place, total = rank(acc["id"], a["user_id"])
    reason = a.get("end_reason")
    head = {"time": "⏱ Время вышло — тестирование завершено",
            "closed": "🔒 Доступ закрыт — тестирование завершено",
            "left": "🔒 Тестирование остановлено",
            "closed_admin": "⏹ Тестирование завершено администратором"}.get(reason) or ("⏹ Тестирование прервано" if aborted
                                                               else "🏆 Тестирование завершено!")
    lines = [f"<b>{head}</b>\n",
             f"📚 Тест: {utils.escape_html(test.get('title') or '')}",
             f"👤 Пользователь: {utils.escape_html(_who(a))}",
             f"🆔 Telegram ID: {a['tg_id']}",
             f"📋 Всего вопросов: {s['total']}",
             f"✅ Правильных ответов: {s['correct']}",
             f"❌ Неправильных ответов: {s['wrong']}"]
    if s["skipped"]:
        lines.append(f"⏭ Без ответа: {s['skipped']}")
    lines += [f"📊 Набранный балл: {s['score']} из {s['max']}",
              f"📈 Результат: {s['percent']:g}%",
              f"⏱ Время прохождения: {duration_text(s['seconds'])}",
              *([f"⏱ Время на ответы: {duration_text(a['ct_net_seconds'])} (по нему место при равных баллах)"]
                if a.get("ct_net_seconds") is not None and a.get("access_id") else []),
              f"🔄 Попытка: {n_try} из {limit}" if limit else f"🔄 Попытка: {n_try}"]
    if place:
        lines.append(f"🏆 Текущее место в рейтинге: {place} из {total} "
                     f"{plural(total, 'участника', 'участников', 'участников')}")
    rows = []
    st, _until = mistakes_state(acc, a)
    if s["wrong"] + s["skipped"] and st == "open":
        rows.append([InlineKeyboardButton(text=f"📝 Посмотреть ошибки (1 раз, до {hm(_until)})",
                                          callback_data=f"ctm:{a['id']}")])
    rows.append([InlineKeyboardButton(text="🔄 Обновить место в рейтинге", callback_data=f"ctr:{a['id']}")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


_result_sending: set = set()


async def send_result(bot, attempt_id: int, chat_id: int, aborted: bool = False) -> None:
    """Итог ученику. v113: доставку помечаем (result_sent_at) — если бот упал, пока итог ждал
    очереди Telegram, resend_missing_results дошлёт его после запуска."""
    _result_sending.add(int(attempt_id))
    try:
        text, kb = result_text(attempt_id, aborted)
        try:
            m = await bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=kb)
            db.execute("UPDATE test_attempts SET result_sent_at=?, result_msg_id=? WHERE id=?",
                       (iso(now()), getattr(m, "message_id", None), int(attempt_id)))
        except Exception as e:
            from aiogram.exceptions import TelegramForbiddenError
            if isinstance(e, TelegramForbiddenError):        # заблокировал бота — досылать некому
                db.execute("UPDATE test_attempts SET result_sent_at=? WHERE id=?", ("blocked", int(attempt_id)))
            log.warning("итог попытки %s: %s", attempt_id, e)
    finally:
        _result_sending.discard(int(attempt_id))


async def refresh_result(bot, attempt_id: int) -> None:
    """Балл изменился после итога (голос дошёл после таймера) — поправить уже отправленное сообщение."""
    a = db.fetchone("SELECT a.id, a.status, a.result_msg_id, u.tg_id FROM test_attempts a JOIN users u "
                    "ON u.id=a.user_id WHERE a.id=?", (int(attempt_id),))
    if not a or not a.get("result_msg_id"):
        return
    text, kb = result_text(a["id"], a["status"] == "aborted")
    try:
        await bot.edit_message_text(text, chat_id=a["tg_id"], message_id=a["result_msg_id"], parse_mode="HTML",
                                    reply_markup=kb)
    except Exception as e:
        log.info("правка итога %s: %s", attempt_id, e)


async def resend_missing_results(bot, min_age: int = 60) -> int:
    """Итог посчитан (finalized_at), а сообщение не ушло (бот упал / Telegram не принял) — дослать."""
    old = iso(now() - timedelta(seconds=min_age))
    fresh = iso(now() - timedelta(days=2))
    rows = db.fetchall("SELECT a.id, a.status, u.tg_id FROM test_attempts a JOIN users u ON u.id=a.user_id "
                       "WHERE a.access_id IS NOT NULL AND a.result_sent_at IS NULL AND a.finalized_at IS NOT NULL "
                       "AND a.finalized_at < ? AND a.finalized_at > ? AND a.status IN ('finished','aborted')",
                       (old, fresh))
    rows = [r for r in rows if r["id"] not in _result_sending]
    if not rows:
        return 0
    sem = asyncio.Semaphore(20)
    from services import tg_flow

    async def one(r):
        async with sem:
            with tg_flow.priority(tg_flow.HIGH):
                await send_result(bot, r["id"], r["tg_id"], aborted=r["status"] == "aborted")
    await asyncio.gather(*(one(r) for r in rows))
    log.warning("Дослано итогов после сбоя: %s", len(rows))
    return len(rows)


async def send_mistakes(bot, attempt_id: int, tg_id: int, claimed: bool = False) -> str:
    """Разбор ошибок: вопрос, свой ответ, правильный — картинками с водяным знаком ученика (v122: всегда,
    и после теста текстом), удаляются через 24 ч от начала попытки. Возвращает текст для всплывашки
    ('' — отправлено)."""
    from aiogram.types import BufferedInputFile
    from services import question_image as qi
    a = db.fetchone("SELECT a.*, u.tg_id, u.username FROM test_attempts a JOIN users u ON u.id=a.user_id WHERE a.id=?",
                    (int(attempt_id),))
    if not a or a["tg_id"] != tg_id:
        return "Это не ваша попытка."
    acc = get(a["access_id"]) if a.get("access_id") else None
    if not acc:
        return "Разбор недоступен."
    if not claimed:
        ok, why = claim_mistakes(attempt_id, tg_id)
        if not ok:
            return why
    a = db.fetchone("SELECT a.*, u.tg_id, u.username, u.first_name, u.last_name FROM test_attempts a "
                    "JOIN users u ON u.id=a.user_id WHERE a.id=?", (int(attempt_id),))
    test = db.fetchone("SELECT * FROM tests WHERE id=?", (a["test_id"],)) or {}
    fmt = attempt_format(a, test)
    try:
        qids = json.loads(a.get("question_order") or "[]")
    except (ValueError, TypeError):
        qids = []
    answers = {r["question_id"]: r for r in db.fetchall("SELECT * FROM attempt_answers WHERE attempt_id=?", (a["id"],))}
    try:
        order = json.loads(a.get("options_order") or "{}")
    except (ValueError, TypeError):
        order = {}
    sent, n_bad = [], 0
    # v114: разбор удаляется вместе с вопросами — начало попытки + 24 ч (не продлевается).
    # v122: и после теста текстом тоже (раньше — оставался навсегда); не раньше чем через час
    delete_at = media_delete_at(a)
    if delete_at < now() + timedelta(hours=1):
        delete_at = now() + timedelta(hours=1)
    from services.question_image import display_name as _dn
    wm_name = _dn("", a.get("first_name") or "", a.get("last_name") or "")
    from services import tg_flow as _tgf
    for n, qid in enumerate(qids, 1):
        ans = answers.get(qid)
        if ans and ans["is_correct"] and not ans["skipped"]:
            continue
        q = db.fetchone("SELECT * FROM questions WHERE id=?", (qid,))
        if not q:
            continue
        opts = db.fetchall("SELECT id, text, is_correct FROM question_options WHERE question_id=? "
                           "ORDER BY COALESCE(order_num, id), id", (qid,))
        ids = order.get(str(qid)) or [o["id"] for o in opts]
        by_id = {o["id"]: o for o in opts}
        shown = [by_id[i] for i in ids if i in by_id] + [o for o in opts if o["id"] not in ids]
        chosen_ids = set()
        if ans and not ans["skipped"]:
            try:
                chosen_ids = set(json.loads(ans.get("selected_option_ids") or "[]")) or {ans["selected_option_id"]}
            except (ValueError, TypeError):
                chosen_ids = {ans["selected_option_id"]}
        correct = {i for i, o in enumerate(shown) if o["is_correct"]}
        chosen = {i for i, o in enumerate(shown) if o["id"] in chosen_ids}
        n_bad += 1
        # v122: разбор всегда картинками с водяным знаком ученика (раньше после теста текстом — текстом)
        try:
            from services import web_photo as _wp
            if _wp.ref(q):
                try:
                    from services import watermark_service as _wm
                    raw = await _wm.download_photo(bot, _wp.ref(q))
                    pm = await bot.send_photo(tg_id, BufferedInputFile(await qi.watermark_photo_async(
                        raw, a["username"] or "", tg_id, wm_name), "c.jpg"), protect_content=True)
                    sent.append(pm.message_id)
                except Exception as e:
                    log.warning("разбор ошибки %s/%s: картинка вопроса: %s", attempt_id, qid, e)
            img = await qi.render_question_async(q.get("text") or "", [o["text"] for o in shown], n,
                                                 len(qids), a["username"] or "", tg_id,
                                                 {"correct": correct, "chosen": chosen},
                                                 f"Ошибка: вопрос {n} из {len(qids)}", name=wm_name)
            m = await bot.send_photo(tg_id, BufferedInputFile(img, "e.jpg"), protect_content=True)
            sent.append(m.message_id)
        except Exception as e:
            log.warning("разбор ошибки %s/%s: %s", attempt_id, qid, e)
            try:                                   # картинка не вышла — хотя бы текстом (тоже удалится)
                from services.question_image import letter
                your = ", ".join(f"{letter(i)}) {shown[i]['text']}" for i in sorted(chosen)) or "нет ответа"
                right = ", ".join(f"{letter(i)}) {shown[i]['text']}" for i in sorted(correct))
                m = await bot.send_message(tg_id, f"❌ <b>Вопрос {n} из {len(qids)}</b>\n{utils.escape_html(q['text'] or '')}\n\n"
                                                  f"Ваш ответ: {utils.escape_html(your)}\n"
                                                  f"✅ Правильный ответ: {utils.escape_html(right)}",
                                           parse_mode="HTML", protect_content=True)
                sent.append(m.message_id)
            except Exception:
                pass
        if sent:
            schedule_delete(tg_id, sent[-2:], delete_at, access_id=a.get("access_id"), attempt_id=a["id"],
                            test_id=a["test_id"])
        await asyncio.sleep(0.05)
    if not n_bad:
        return "Ошибок нет — все ответы верные."
    try:
        m = await bot.send_message(tg_id, (f"🕒 Разбор и вопросы удалятся из переписки {when(delete_at)}."
                                           if fmt == "image" else f"🕒 Разбор удалится из переписки {when(delete_at)}."))
        sent.append(m.message_id)
    except Exception:
        pass
    schedule_delete(tg_id, sent, delete_at, access_id=a.get("access_id"), attempt_id=a["id"], test_id=a["test_id"])
    return ""


# ===================== удаление сообщений и фоновая проверка сроков =====================

def schedule_delete(chat_id: int, message_ids: list, at: Optional[datetime], access_id: Optional[int] = None,
                    attempt_id: Optional[int] = None, test_id: Optional[int] = None,
                    group_quiz_id: Optional[int] = None) -> None:
    """Запомнить сообщения теста: удалить в at (None — только по кнопке «🧹 Удалить у всех»).
    v113: у каждого сообщения — доступ, тест и попытка, чтобы удалить у всех учеников сразу.
    v114: и тест в чате (group_quiz_id). Повторная запись того же сообщения срок не меняет."""
    rows = [(int(chat_id), int(mid), iso(at) if at else NEVER, access_id, attempt_id, test_id, group_quiz_id)
            for mid in (message_ids or []) if mid]
    if rows:
        db.executemany("INSERT OR IGNORE INTO bot_msg_cleanup (chat_id, message_id, delete_at, access_id, attempt_id, "
                       "test_id, group_quiz_id, state) VALUES (?,?,?,?,?,?,?,'wait')", rows)


# ---------- удаление: пачками по 100 сообщений на ученика, своей очередью ----------

DELETE_CHUNK = 100            # Telegram deleteMessages: до 100 сообщений одного чата за раз
DELETE_PARALLEL = 8
DELETE_TRIES = 5
_drain = {"task": None, "again": False}


def _mark(ids: list, state: str, note: str = "") -> None:
    if ids:
        t = iso(now())
        db.executemany("UPDATE bot_msg_cleanup SET state=?, done_at=?, note=? WHERE id=?",
                       [(state, t, note[:120] or None, i) for i in ids])


async def _delete_chat(bot, chat_id: int, rows: list) -> tuple:
    """Удалить сообщения одного ученика. (удалено, не удалось)."""
    from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
    done = fail = 0
    for k in range(0, len(rows), DELETE_CHUNK):
        part = rows[k:k + DELETE_CHUNK]
        ids = [r["id"] for r in part]
        mids = [r["message_id"] for r in part]
        try:
            if len(mids) == 1:
                await bot.delete_message(chat_id, mids[0])
            else:
                await bot.delete_messages(chat_id, mids)
            _mark(ids, "done")
            done += len(ids)
        except TelegramForbiddenError as e:          # ученик заблокировал бота
            _mark(ids, "fail", "бот заблокирован: " + str(e))
            fail += len(ids)
        except TelegramBadRequest as e:
            low = str(e).lower()
            if len(mids) == 1:
                if "not found" in low:
                    _mark(ids, "done", "уже удалено")
                    done += 1
                else:
                    _mark(ids, "fail", str(e))
                    fail += 1
                continue
            # пачку не приняли (например, одно сообщение старше 48 ч) — по одному
            for r in part:
                try:
                    await bot.delete_message(chat_id, r["message_id"])
                    _mark([r["id"]], "done")
                    done += 1
                except TelegramForbiddenError as e2:
                    _mark([r["id"]], "fail", "бот заблокирован: " + str(e2))
                    fail += 1
                except TelegramBadRequest as e2:
                    if "not found" in str(e2).lower():
                        _mark([r["id"]], "done", "уже удалено")
                        done += 1
                    else:
                        _mark([r["id"]], "fail", str(e2))
                        fail += 1
                except Exception as e2:
                    _retry_later([r], str(e2))
        except Exception as e:                       # сеть/429 после всех повторов — попробуем позже
            _retry_later(part, str(e))
    return done, fail


def _retry_later(rows: list, err: str) -> None:
    later = iso(now() + timedelta(seconds=60))
    for r in rows:
        if int(r.get("tries") or 0) + 1 >= DELETE_TRIES:
            _mark([r["id"]], "fail", err)
        else:
            db.execute("UPDATE bot_msg_cleanup SET tries=tries+1, delete_at=? WHERE id=?", (later, r["id"]))


async def run_deletions(bot, max_chats: int = 400) -> int:
    """Один проход: всё, чему пора удалиться. Ученики параллельно (DELETE_PARALLEL), темп держит
    tg_flow (своя очередь удаления). Возвращает, сколько сообщений обработано."""
    # v113: сначала ученики, потом ВСЕ их сообщения разом — один запрос deleteMessages на ученика.
    # Если брать просто первые N строк, сообщения 2000 учеников идут вперемешку, и на каждого
    # уходило 3–4 запроса вместо одного (в темпе Telegram — в 3 раза дольше).
    t_now = iso(now())
    chats = [r["chat_id"] for r in db.fetchall(
        "SELECT chat_id FROM bot_msg_cleanup WHERE state='wait' AND delete_at<=? GROUP BY chat_id "
        "ORDER BY MIN(delete_at) LIMIT ?", (t_now, int(max_chats)))]
    if not chats:
        return 0
    rows = db.fetchall(f"SELECT id, chat_id, message_id, tries FROM bot_msg_cleanup WHERE state='wait' AND delete_at<=? "
                       f"AND chat_id IN ({','.join('?' * len(chats))}) ORDER BY chat_id, id", (t_now, *chats))
    if not rows:
        return 0
    by_chat: dict = {}
    for r in rows:
        by_chat.setdefault(r["chat_id"], []).append(r)
    sem = asyncio.Semaphore(DELETE_PARALLEL)
    from services import tg_flow

    async def one(chat_id, items):
        async with sem:
            with tg_flow.priority(tg_flow.LOW):
                try:
                    await _delete_chat(bot, chat_id, items)
                except Exception as e:
                    log.warning("удаление у %s: %s", chat_id, e)
                    _retry_later(items, str(e))
    await asyncio.gather(*(one(c, it) for c, it in by_chat.items()))
    return len(rows)


async def _cleanup(bot) -> int:
    n = await run_deletions(bot)
    await _finish_purges(bot)
    return n


async def drain(bot) -> int:
    """Удалять, пока есть что удалять сейчас (кнопка «🧹 Удалить у всех» не ждёт фонового прохода)."""
    total = 0
    while True:
        _drain["again"] = False
        n = await run_deletions(bot)
        total += n
        await _finish_purges(bot)
        if not n and not _drain["again"]:
            return total


def kick(bot) -> None:
    """Запустить удаление сейчас (если уже идёт — оно пройдёт ещё круг)."""
    _drain["again"] = True
    t = _drain.get("task")
    if t is None or t.done():
        _drain["task"] = asyncio.ensure_future(drain(bot))


# ---------- «🧹 Удалить у всех сейчас» ----------

def _scope_sql(scope: str) -> str:
    return "access_id=?" if scope == "access" else "test_id=?"


def purge_counts(scope: str, ref_id: int) -> dict:
    """Сколько сообщений теста: ждут, удалены, не удалось; у скольких учеников."""
    w = _scope_sql(scope)
    r = db.fetchone(f"SELECT COUNT(*) AS total, SUM(state='wait') AS wait, SUM(state='done') AS done, "
                    f"SUM(state='fail') AS fail, COUNT(DISTINCT chat_id) AS people, "
                    f"COUNT(DISTINCT CASE WHEN state='wait' THEN chat_id END) AS people_wait, "
                    f"SUM(state='wait' AND delete_at<=?) AS due "
                    f"FROM bot_msg_cleanup WHERE {w}", (iso(now()), int(ref_id))) or {}
    act = db.fetchone(f"SELECT COUNT(*) AS n FROM test_attempts WHERE {'access_id' if scope == 'access' else 'test_id'}=? "
                      f"AND status IN ({','.join('?' * len(ACTIVE))})", (int(ref_id), *ACTIVE)) or {}
    return {k: int(r.get(k) or 0) for k in ("total", "wait", "done", "fail", "people", "people_wait", "due")} | \
        {"active": int(act.get("n") or 0)}


def _active_attempt_ids(scope: str, ref_id: int) -> list:
    col = "access_id" if scope == "access" else "test_id"
    return [r["id"] for r in db.fetchall(f"SELECT id FROM test_attempts WHERE {col}=? AND status IN "
                                         f"({','.join('?' * len(ACTIVE))})", (int(ref_id), *ACTIVE))]


async def request_purge(bot, scope: str, ref_id: int, admin_tg: int, include_active: bool = False,
                        notify_chat: Optional[int] = None) -> dict:
    """Удалить у всех учеников сообщения теста сейчас, не дожидаясь 24 часов. Результаты, ответы,
    рейтинг и сами вопросы в базе не трогаются — только сообщения в переписке.

    Кто ещё проходит: include_active=False — их сообщения удалятся сразу, как только они закончат
    (тест им не ломаем); True — их попытки завершаются сейчас (ответы сохраняются), потом удаление."""
    t0 = iso(now())
    active = _active_attempt_ids(scope, ref_id)
    if include_active and active:
        await finish_attempts(bot, active, "closed_admin")
        active = []
    w = _scope_sql(scope)
    if active:
        db.execute(f"UPDATE bot_msg_cleanup SET delete_at=? WHERE state='wait' AND {w} AND (attempt_id IS NULL OR "
                   f"attempt_id NOT IN ({','.join('?' * len(active))}))", (t0, int(ref_id), *active))
    else:
        db.execute(f"UPDATE bot_msg_cleanup SET delete_at=? WHERE state='wait' AND {w}", (t0, int(ref_id)))
    c = purge_counts(scope, ref_id)
    db.execute("INSERT INTO msg_purges (scope, ref_id, include_active, requested_by, requested_at, notify_chat, total) "
               "VALUES (?,?,?,?,?,?,?)", (scope, int(ref_id), 1 if include_active else 0, admin_tg, t0,
                                          notify_chat, c["due"]))
    try:
        from services import trash
        trash.audit(admin_tg, None, "bot", "purge_messages", scope, f"{scope} #{ref_id}", ref_id,
                    f"сообщений к удалению: {c['due']}, проходят сейчас: {len(active)}, "
                    f"завершить идущие: {'да' if include_active else 'нет'}")
    except Exception:
        pass
    kick(bot)
    return c


def on_attempt_finished(bot, attempt: dict) -> None:
    """После конца попытки: если админ уже нажал «🧹 Удалить у всех», пока она шла, — удалить её
    сообщения сразу."""
    st = attempt.get("start_time") or ""
    p = db.fetchone("SELECT id FROM msg_purges WHERE ((scope='access' AND ref_id=?) OR (scope='test' AND ref_id=?)) "
                    "AND requested_at >= ? LIMIT 1", (attempt.get("access_id") or -1, attempt.get("test_id") or -1,
                                                       (st or "").replace(" ", "T")[:19]))
    if not p:
        return
    db.execute("UPDATE bot_msg_cleanup SET delete_at=? WHERE attempt_id=? AND state='wait'", (iso(now()), attempt["id"]))
    kick(bot)


async def _finish_purges(bot) -> None:
    """Запрос удаления выполнен (сейчас удалять больше нечего) — написать админу итог (один раз)."""
    for p in db.fetchall("SELECT * FROM msg_purges WHERE finished_at IS NULL"):
        c = purge_counts(p["scope"], p["ref_id"])
        if c["due"]:
            continue
        claim = db.execute("UPDATE msg_purges SET finished_at=? WHERE id=? AND finished_at IS NULL",
                           (iso(now()), p["id"]))
        if getattr(claim, "rowcount", 1) == 1 and p.get("notify_chat"):
            await _safe_send(bot, p["notify_chat"], purge_report(p["scope"], p["ref_id"], c, final=True))


async def _safe_send(bot, chat_id: int, text: str) -> None:
    try:
        await bot.send_message(chat_id, text, parse_mode="HTML")
    except Exception as e:
        log.info("итог удаления: %s", e)


def purge_report(scope: str, ref_id: int, c: Optional[dict] = None, final: bool = False) -> str:
    c = c or purge_counts(scope, ref_id)
    lines = ["✅ <b>Удаление у всех завершено</b>" if final and not c["due"] else "🧹 <b>Удаление у всех</b>", "",
             f"🗑 Удалено сообщений: {c['done']}",
             f"⏳ Удаляется сейчас: {c['due']}"]
    later = c["wait"] - c["due"]
    if later > 0:
        lines.append(f"🕒 Удалятся позже: {later} (у тех, кто ещё проходит, — сразу после окончания; "
                     f"остальные — по сроку 24 часа)")
    if c["fail"]:
        lines.append(f"⚠️ Не удалось: {c['fail']} — ученик заблокировал бота или сообщению больше 48 часов "
                     f"(Telegram такие удалять не даёт)")
    lines.append(f"👥 Учеников с сообщениями теста: {c['people']}")
    if c["active"]:
        lines.append(f"▶️ Сейчас проходят: {c['active']}")
    lines += ["", "Результаты, ответы, рейтинг и сами вопросы в базе не удаляются."]
    return "\n".join(lines)


# ---------- завершение попыток пачкой (конец срока, закрытие, удаление) ----------

_ending: set = set()
END_PARALLEL = 25
TICK_WAIT = 15


async def finish_attempts(bot, attempt_ids: list, reason: str) -> int:
    """Завершить много попыток сразу: параллельно (END_PARALLEL), темп отправки держит tg_flow.
    Повторный вызов для тех же попыток ничего не задвоит (finalize — один раз)."""
    ids = [int(i) for i in attempt_ids if int(i) not in _ending]
    _ending.update(ids)
    sem = asyncio.Semaphore(END_PARALLEL)
    n = 0
    from services import tg_flow

    async def one(aid):
        nonlocal n
        async with sem:
            with tg_flow.priority(tg_flow.HIGH):
                try:
                    if await end_attempt(bot, aid, reason):
                        n += 1
                except Exception as e:
                    log.warning("завершение попытки %s: %s", aid, e)
                finally:
                    _ending.discard(aid)
    await asyncio.gather(*(one(a) for a in ids))
    return n


async def close_and_finish(bot, access_id: int, reason: str = "closed") -> int:
    """Закрытие доступа: завершить идущие попытки, обновить пост, сохранить итоговый рейтинг и
    отправить Excel тому, кто выдавал доступ."""
    ids = [r["id"] for r in db.fetchall("SELECT id FROM test_attempts WHERE access_id=? AND status IN "
                                        f"({','.join('?' * len(ACTIVE))})", (int(access_id), *ACTIVE))]
    n = await finish_attempts(bot, ids, reason)
    acc = get(access_id)
    try:
        await mark_post_closed(bot, acc)
    except Exception:
        pass
    try:
        save_final(access_id)
        await send_final_xlsx(bot, access_id)
    except Exception as e:
        log.warning("итог доступа %s: %s", access_id, e)
    return n


def save_final(access_id: int) -> int:
    """Итоговый рейтинг на момент закрытия — отдельно и навсегда (test_access_final)."""
    lb = leaderboard(access_id)
    rows = [{"place": i, "user_id": r["attempt"]["user_id"], "tg_id": r["attempt"]["tg_id"],
             "who": _who(r["attempt"]), "score": r["s"]["score"], "max": r["s"]["max"],
             "percent": r["s"]["percent"], "rank_seconds": r["s"]["rank_seconds"], "seconds": r["s"]["seconds"],
             "tries": r["tries"], "attempt_id": r["attempt"]["id"], "end_time": r["attempt"].get("end_time")}
            for i, r in enumerate(lb, 1)]
    db.execute("INSERT INTO test_access_final (access_id, saved_at, rows) VALUES (?,?,?) "
               "ON CONFLICT(access_id) DO UPDATE SET saved_at=excluded.saved_at, rows=excluded.rows",
               (int(access_id), iso(now()), json.dumps(rows, ensure_ascii=False)))
    return len(rows)


def final_rows(access_id: int) -> list:
    r = db.fetchone("SELECT rows FROM test_access_final WHERE access_id=?", (int(access_id),))
    try:
        return json.loads(r["rows"]) if r and r.get("rows") else []
    except (ValueError, TypeError):
        return []


async def send_final_xlsx(bot, access_id: int) -> None:
    acc = get(access_id)
    if not acc:
        return
    res = await asyncio.to_thread(results_xlsx, access_id)
    if not res:
        return
    from aiogram.types import BufferedInputFile
    blob, name, n = res
    to = acc.get("created_by") or (list(getattr(config, "ADMIN_IDS", []) or [None])[0])
    if not to:
        return
    try:
        await bot.send_document(to, BufferedInputFile(blob, filename=name),
                                caption=f"🏁 Доступ к тесту закрыт. Итоговый рейтинг сохранён: {n} учеников.\n"
                                        f"Порядок мест: {RANK_RULE}.")
    except Exception as e:
        log.info("итоговый Excel: %s", e)


# ---------- честное время: задержки бота и простой не съедают время ученика ----------

def credit_time(attempt_id: int, seconds: float) -> None:
    """Добавить ученику время на попытку (бот медлил по своей вине). Срок доступа не меняется."""
    if seconds < 1:
        return
    a = db.fetchone("SELECT ct_deadline_at FROM test_attempts WHERE id=?", (int(attempt_id),))
    dl = parse((a or {}).get("ct_deadline_at"))
    if not dl:
        return
    db.execute("UPDATE test_attempts SET ct_deadline_at=? WHERE id=? AND ct_deadline_at IS NOT NULL",
               (iso(dl + timedelta(seconds=int(round(seconds)))), int(attempt_id)))


def credit_downtime(prev_heartbeat: Optional[datetime], max_minutes: int = 180) -> int:
    """После перезапуска: сколько бот не работал — столько добавить к идущим попыткам с лимитом
    времени. Время окончания доступа (конкурса) не меняется. Возвращает число попыток."""
    if not prev_heartbeat:
        return 0
    gap = (now() - prev_heartbeat).total_seconds()
    if gap < 20:
        return 0
    gap = min(gap, max_minutes * 60)
    # только тем, у кого время ещё шло в момент остановки (истёкшее раньше не продлеваем)
    rows = db.fetchall("SELECT id FROM test_attempts WHERE access_id IS NOT NULL AND ct_deadline_at IS NOT NULL "
                       f"AND ct_deadline_at > ? AND status IN ({','.join('?' * len(ACTIVE))})",
                       (iso(prev_heartbeat), *ACTIVE))
    for r in rows:
        credit_time(r["id"], gap)
    if rows:
        log.warning("Бот не работал %s с — добавлено время %s попыткам", int(gap), len(rows))
    return len(rows)


async def tick(bot) -> dict:
    """Один проход: закрыть истёкшие доступы, завершить попытки по времени, удалить старые вопросы.
    v113: попытки завершаются параллельно и в фоне — 2000 закрытий не задерживают остальное."""
    out = {"closed": 0, "ended": 0, "deleted": 0}
    t0 = iso(now())
    jobs = []
    for acc in db.fetchall("SELECT * FROM test_access WHERE status='active' AND end_at IS NOT NULL AND end_at<=?", (t0,)):
        update(acc["id"], status="closed", closed_at=t0)
        out["closed"] += 1
        jobs.append(asyncio.ensure_future(close_and_finish(bot, acc["id"], "closed")))
    # попытки закрытого доступа, оставшиеся после перезапуска посреди закрытия
    left = [r["id"] for r in db.fetchall(
        "SELECT a.id FROM test_attempts a JOIN test_access t ON t.id=a.access_id WHERE t.status IN ('closed','deleted') "
        f"AND a.status IN ({','.join('?' * len(ACTIVE))})", ACTIVE)]
    late = [r["id"] for r in db.fetchall(
        "SELECT id FROM test_attempts WHERE access_id IS NOT NULL AND ct_deadline_at IS NOT NULL "
        f"AND ct_deadline_at<=? AND status IN ({','.join('?' * len(ACTIVE))})", (t0, *ACTIVE))]
    if left:
        jobs.append(asyncio.ensure_future(finish_attempts(bot, [i for i in left if i not in _ending], "closed")))
    if late:
        out["ended"] = len(late)
        jobs.append(asyncio.ensure_future(
            finish_attempts(bot, [i for i in late if i not in left and i not in _ending], "time")))
    if jobs:
        # немного подождать: обычно всё успевает за секунды; при тысячах учеников дорабатывает в фоне,
        # а следующий проход (сроки других попыток) не ждёт его
        await asyncio.wait(jobs, timeout=TICK_WAIT)
    try:
        from services import test_runner as _tr
        out["revived"] = await _tr.revive_stalled(bot)
        from services import group_runs as _grs
        out["group_runs"] = await _grs.tick(bot)          # v114: запланированные тесты в группах
        out["results"] = await resend_missing_results(bot)
    except Exception as e:
        log.warning("revive: %s", e)
    out["deleted"] = await _cleanup(bot)
    db.execute("DELETE FROM bot_msg_cleanup WHERE state IN ('done','fail') AND done_at < ?",
               (iso(now() - timedelta(days=14)),))
    return out


async def loop(bot) -> None:
    await asyncio.sleep(20)
    while True:
        try:
            await tick(bot)
        except Exception as e:
            log.warning("доступ к тестам (фон): %s", e)
        await asyncio.sleep(20)


# ===================== аналитика и Excel =====================

STATUS_RU = {"time": "время истекло", "closed": "доступ закрыт", "left": "вышел из канала",
             "closed_admin": "завершено администратором"}


def _status(a: dict) -> str:
    if a["status"] == "finished":
        return STATUS_RU.get(a.get("end_reason") or "", "завершено")
    if a["status"] == "aborted":
        return "прервано учеником"
    return "не завершено"


def analytics_text(access_id: int) -> str:
    acc = get(access_id)
    test = db.fetchone("SELECT title FROM tests WHERE id=?", (acc["test_id"],)) or {}
    atts = db.fetchall("SELECT * FROM test_attempts WHERE access_id=?", (acc["id"],))
    users = {a["user_id"] for a in atts}
    fin = [a for a in atts if a["status"] == "finished"]
    lb = leaderboard(acc["id"])
    lines = [f"📈 <b>Аналитика — {utils.escape_html(test.get('title') or '')}</b>\n",
             f"👥 Участников: {len(users)}",
             f"✅ Завершили: {len({a['user_id'] for a in fin})}",
             f"⏳ Не завершили: {len(users - {a['user_id'] for a in fin})}",
             f"🔄 Попыток всего: {len(atts)}"]
    if lb:
        scores = [r["s"]["score"] for r in lb]
        pcts = [r["s"]["percent"] for r in lb]
        secs = [r["s"]["seconds"] for r in lb]
        mx = lb[0]["s"]["max"]
        lines += [f"📊 Средний балл: {round(sum(scores) / len(scores), 1):g} / {mx}",
                  f"📈 Средний процент: {round(sum(pcts) / len(pcts), 1):g}%",
                  f"🔝 Максимум: {max(scores)} · минимум: {min(scores)}",
                  f"⏱ Среднее время: {duration_text(sum(secs) / len(secs))}"]
    hard = question_stats(acc["id"])[:5]
    if hard:
        lines.append("\n<b>Самые сложные вопросы</b>")
        for h in hard:
            lines.append(f"• №{h['n']} — верно {h['pct']}% ({h['answered']} отв.)"
                         + (f", частая ошибка: {utils.escape_html(h['common_wrong'][:40])}" if h["common_wrong"] else "")
                         + f"\n  {utils.escape_html((h['text'] or '')[:90])}")
    return "\n".join(lines)


def question_stats(access_id: int) -> list:
    """По каждому вопросу теста: сколько ответили, % верных, частый неверный вариант. Сложные — первыми."""
    acc = get(access_id)
    qs = db.fetchall("SELECT id, text FROM questions WHERE test_id=? ORDER BY COALESCE(order_num, id), id", (acc["test_id"],))
    out = []
    for n, q in enumerate(qs, 1):
        rows = db.fetchall("SELECT aa.is_correct, aa.skipped, aa.selected_option_id FROM attempt_answers aa "
                           "JOIN test_attempts a ON a.id=aa.attempt_id WHERE a.access_id=? AND aa.question_id=?",
                           (acc["id"], q["id"]))
        answered = [r for r in rows if not r["skipped"]]
        if not answered:
            continue
        ok = sum(1 for r in answered if r["is_correct"])
        wrong = {}
        for r in answered:
            if not r["is_correct"] and r["selected_option_id"]:
                wrong[r["selected_option_id"]] = wrong.get(r["selected_option_id"], 0) + 1
        common = ""
        if wrong:
            oid = max(wrong, key=wrong.get)
            o = db.fetchone("SELECT text FROM question_options WHERE id=?", (oid,))
            common = (o or {}).get("text") or ""
        out.append({"n": n, "text": q["text"], "answered": len(answered), "pct": round(100 * ok / len(answered)),
                    "common_wrong": common})
    out.sort(key=lambda x: (x["pct"], -x["answered"]))
    return out


def results_xlsx(access_id: int) -> Optional[tuple]:
    from services import xlsx_writer
    acc = get(access_id)
    test = db.fetchone("SELECT title FROM tests WHERE id=?", (acc["test_id"],)) or {}
    lb = leaderboard(acc["id"])
    rating = []
    for i, r in enumerate(lb, 1):
        a, s = r["attempt"], r["s"]
        rating.append([i, _who(a), a["tg_id"], " ".join(x for x in (a.get("first_name"), a.get("last_name")) if x),
                       s["score"], s["max"], s["percent"], duration_text(s["rank_seconds"]),
                       duration_text(s["seconds"]), r["tries"],
                       _local(a.get("start_time")), _local(a.get("end_time")), _status(a)])
    atts = db.fetchall("SELECT a.*, u.tg_id, u.username, u.first_name, u.last_name FROM test_attempts a "
                       "JOIN users u ON u.id=a.user_id WHERE a.access_id=? ORDER BY a.id", (acc["id"],))
    if not atts:
        return None
    nums: dict = {}
    all_rows = []
    for a in atts:
        nums[a["user_id"]] = nums.get(a["user_id"], 0) + 1
        s = score_of(a)
        all_rows.append([_who(a), a["tg_id"], nums[a["user_id"]], _local(a.get("start_time")), _local(a.get("end_time")),
                         duration_text(s["seconds"]) if a.get("end_time") else "", s["correct"], s["wrong"],
                         s["skipped"], s["score"], s["max"], s["percent"], _status(a)])
    qrows = [[h["n"], (h["text"] or "")[:200], h["answered"], h["pct"], h["common_wrong"]]
             for h in sorted(question_stats(acc["id"]), key=lambda x: x["n"])]
    blob = xlsx_writer.build_book([
        ("Рейтинг", ["Место", "Ученик", "Telegram ID", "Имя", "Баллы", "Макс", "%", "Время на ответы",
                     "Длительность", "Попыток", "Начало", "Окончание", "Статус"], rating),
        ("Все попытки", ["Ученик", "Telegram ID", "Попытка №", "Начало", "Окончание", "Длительность", "Верно",
                         "Неверно", "Без ответа", "Баллы", "Макс", "%", "Статус"], all_rows),
        ("Вопросы", ["№", "Вопрос", "Ответили", "Верно %", "Частый неверный ответ"], qrows)]
        + ([("Итог при закрытии", ["Место", "Ученик", "Telegram ID", "Баллы", "Макс", "%", "Время на ответы",
                                   "Попыток", "Попытка №"],
             [[r["place"], r["who"], r["tg_id"], r["score"], r["max"], r["percent"], duration_text(r["rank_seconds"]),
               r["tries"], r["attempt_id"]] for r in final_rows(acc["id"])])] if final_rows(acc["id"]) else [])
        + [("Правило мест", ["Как считается место"], [[RANK_RULE], ["Время на ответы — сумма времени от показа "
                                                                   "вопроса до ответа; задержки бота не входят."]])])
    safe = re.sub(r"[\\/:*?\"<>|\n\r\t]+", " ", test.get("title") or "тест").strip()[:50]
    return blob, f"Рейтинг — {safe}.xlsx", len(rating)


def _local(v) -> str:
    dt = parse(v)
    return kz(dt).strftime("%d.%m.%Y %H:%M:%S") if dt else ""
