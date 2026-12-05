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
MEMBER_CACHE_SECONDS = 60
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
    if m == "timed":
        return f"разрешён {length_text(acc.get('mistakes_minutes') or 60)} после теста"
    if m == "after_end":
        return "после окончания срока доступа"
    return "разрешён"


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

async def is_member(bot, channel_id: int, tg_id: int) -> bool:
    key = (int(channel_id), int(tg_id))
    hit = _member_cache.get(key)
    if hit and time.time() - hit[0] < MEMBER_CACHE_SECONDS:
        return hit[1]
    ok = False
    try:
        m = await bot.get_chat_member(channel_id, tg_id)
        st = getattr(m, "status", "")
        ok = st in MEMBER_STATUSES or (st == "restricted" and bool(getattr(m, "is_member", False)))
    except Exception as e:
        log.info("канал %s, пользователь %s: %s", channel_id, tg_id, e)
        ok = False
    _member_cache[key] = (time.time(), ok)
    return ok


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
    if acc["kind"] == "channel" and not await is_member(bot, acc["channel_id"], user["tg_id"]):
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
    db.execute("UPDATE test_attempts SET access_id=?, ct_deadline_at=? WHERE id=?", (acc["id"], iso(deadline), aid))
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
        if tg and not await is_member(bot, acc["channel_id"], tg["tg_id"]):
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


def leaderboard(access_id: int) -> list:
    """Лучшая завершённая попытка каждого: больше баллов выше, при равных — быстрее."""
    rows = db.fetchall("SELECT a.*, u.tg_id, u.username, u.first_name, u.last_name FROM test_attempts a "
                       "JOIN users u ON u.id=a.user_id WHERE a.access_id=? AND a.status='finished' ORDER BY a.id",
                       (int(access_id),))
    best, tries = {}, {}
    for r in rows:
        s = score_of(r)
        tries[r["user_id"]] = tries.get(r["user_id"], 0) + 1
        cur = best.get(r["user_id"])
        if cur is None or (s["score"], -s["seconds"]) > (cur["s"]["score"], -cur["s"]["seconds"]):
            best[r["user_id"]] = {"attempt": r, "s": s}
    for uid, rec in best.items():
        rec["tries"] = tries[uid]
    return sorted(best.values(), key=lambda x: (-x["s"]["score"], x["s"]["seconds"]))


def rank(access_id: int, user_id: int) -> tuple:
    lb = leaderboard(access_id)
    for i, rec in enumerate(lb, 1):
        if rec["attempt"]["user_id"] == user_id:
            return i, len(lb)
    return None, len(lb)


def mistakes_state(acc: dict, attempt: dict) -> tuple:
    """(состояние, когда) — deny | open | wait | expired."""
    m = acc.get("mistakes") or "allow"
    if m == "deny":
        return "deny", None
    if m == "after_end":
        en = parse(acc.get("end_at"))
        if acc.get("status") == "closed" or (en and now() >= en):
            return "open", None
        return "wait", en
    if m == "timed":
        fin = parse(attempt.get("end_time")) or now()
        until = fin + timedelta(minutes=int(acc.get("mistakes_minutes") or 60))
        return ("open", until) if now() < until else ("expired", until)
    return "open", None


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
            "left": "🔒 Тестирование остановлено"}.get(reason) or ("⏹ Тестирование прервано" if aborted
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
              f"🔄 Попытка: {n_try} из {limit}" if limit else f"🔄 Попытка: {n_try}"]
    if place:
        lines.append(f"🏆 Текущее место в рейтинге: {place} из {total} "
                     f"{plural(total, 'участника', 'участников', 'участников')}")
    rows = []
    st, _until = mistakes_state(acc, a)
    if s["wrong"] + s["skipped"] and st != "deny":
        rows.append([InlineKeyboardButton(text="📝 Посмотреть ошибки", callback_data=f"ctm:{a['id']}")])
    rows.append([InlineKeyboardButton(text="🔄 Обновить место в рейтинге", callback_data=f"ctr:{a['id']}")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


async def send_result(bot, attempt_id: int, chat_id: int, aborted: bool = False) -> None:
    text, kb = result_text(attempt_id, aborted)
    try:
        await bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=kb)
    except Exception as e:
        log.warning("итог попытки %s: %s", attempt_id, e)


async def send_mistakes(bot, attempt_id: int, tg_id: int) -> str:
    """Разбор ошибок: вопрос, свой ответ, правильный. Картинками с водяным знаком, если тест шёл
    картинками. Возвращает текст для всплывашки ('' — отправлено)."""
    from aiogram.types import BufferedInputFile
    from services import question_image as qi
    a = db.fetchone("SELECT a.*, u.tg_id, u.username FROM test_attempts a JOIN users u ON u.id=a.user_id WHERE a.id=?",
                    (int(attempt_id),))
    if not a or a["tg_id"] != tg_id:
        return "Это не ваша попытка."
    acc = get(a["access_id"]) if a.get("access_id") else None
    if not acc:
        return "Разбор недоступен."
    st, until = mistakes_state(acc, a)
    if st == "deny":
        return "Просмотр ошибок для этого теста закрыт."
    if st == "wait":
        return f"Ошибки откроются после окончания тестирования — {when(until)}."
    if st == "expired":
        return "Время просмотра ошибок истекло."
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
    delete_at = until or (now() + timedelta(hours=DELETE_AFTER_HOURS) if fmt == "image" else None)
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
        try:
            if fmt == "image":
                if q.get("photo_file_id") or q.get("image_file_id"):
                    from services import watermark_service as _wm
                    raw = await _wm.download_photo(bot, q.get("photo_file_id") or q.get("image_file_id"))
                    pm = await bot.send_photo(tg_id, BufferedInputFile(qi.watermark_photo(raw, a["username"] or "",
                                                                                          tg_id), "c.jpg"),
                                              protect_content=True)
                    sent.append(pm.message_id)
                img = await asyncio.to_thread(qi.render_question, q.get("text") or "", [o["text"] for o in shown], n,
                                              len(qids), a["username"] or "", tg_id,
                                              {"correct": correct, "chosen": chosen}, f"Ошибка: вопрос {n} из {len(qids)}")
                m = await bot.send_photo(tg_id, BufferedInputFile(img, "e.jpg"), protect_content=True)
            else:
                from services.question_image import letter
                your = ", ".join(f"{letter(i)}) {shown[i]['text']}" for i in sorted(chosen)) or "нет ответа"
                right = ", ".join(f"{letter(i)}) {shown[i]['text']}" for i in sorted(correct))
                m = await bot.send_message(tg_id, f"❌ <b>Вопрос {n} из {len(qids)}</b>\n{utils.escape_html(q['text'] or '')}\n\n"
                                                  f"Ваш ответ: {utils.escape_html(your)}\n"
                                                  f"✅ Правильный ответ: {utils.escape_html(right)}",
                                           parse_mode="HTML", protect_content=True)
            sent.append(m.message_id)
        except Exception as e:
            log.warning("разбор ошибки %s/%s: %s", attempt_id, qid, e)
        await asyncio.sleep(0.05)
    if not n_bad:
        return "Ошибок нет — все ответы верные."
    if until:
        try:
            m = await bot.send_message(tg_id, f"🕒 Разбор доступен до {hm(until)}, потом сообщения удалятся.")
            sent.append(m.message_id)
        except Exception:
            pass
    if delete_at:
        schedule_delete(tg_id, sent, delete_at)
    return ""


# ===================== удаление сообщений и фоновая проверка сроков =====================

def schedule_delete(chat_id: int, message_ids: list, at: datetime) -> None:
    for mid in message_ids or []:
        if mid:
            db.execute("INSERT INTO bot_msg_cleanup (chat_id, message_id, delete_at) VALUES (?,?,?)",
                       (int(chat_id), int(mid), iso(at)))


async def _cleanup(bot) -> int:
    rows = db.fetchall("SELECT * FROM bot_msg_cleanup WHERE delete_at<=? ORDER BY id LIMIT 300", (iso(now()),))
    for r in rows:
        try:
            await bot.delete_message(r["chat_id"], r["message_id"])
        except Exception:
            pass
        db.execute("DELETE FROM bot_msg_cleanup WHERE id=?", (r["id"],))
        await asyncio.sleep(0.04)
    return len(rows)


async def tick(bot) -> dict:
    """Один проход: закрыть истёкшие доступы, завершить попытки по времени, удалить старые вопросы."""
    out = {"closed": 0, "ended": 0, "deleted": 0}
    t0 = iso(now())
    for acc in db.fetchall("SELECT * FROM test_access WHERE status='active' AND end_at IS NOT NULL AND end_at<=?", (t0,)):
        update(acc["id"], status="closed", closed_at=t0)
        out["closed"] += 1
        for a in db.fetchall("SELECT id FROM test_attempts WHERE access_id=? AND status IN "
                             f"({','.join('?' * len(ACTIVE))})", (acc["id"], *ACTIVE)):
            if await end_attempt(bot, a["id"], "closed"):
                out["ended"] += 1
        await mark_post_closed(bot, get(acc["id"]))
    for a in db.fetchall("SELECT id FROM test_attempts WHERE access_id IS NOT NULL AND ct_deadline_at IS NOT NULL "
                         f"AND ct_deadline_at<=? AND status IN ({','.join('?' * len(ACTIVE))})", (t0, *ACTIVE)):
        if await end_attempt(bot, a["id"], "time"):
            out["ended"] += 1
    out["deleted"] = await _cleanup(bot)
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

STATUS_RU = {"time": "время истекло", "closed": "доступ закрыт", "left": "вышел из канала"}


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
                       s["score"], s["max"], s["percent"], duration_text(s["seconds"]), r["tries"],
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
        ("Рейтинг", ["Место", "Ученик", "Telegram ID", "Имя", "Баллы", "Макс", "%", "Время", "Попыток", "Начало",
                     "Окончание", "Статус"], rating),
        ("Все попытки", ["Ученик", "Telegram ID", "Попытка №", "Начало", "Окончание", "Длительность", "Верно",
                         "Неверно", "Без ответа", "Баллы", "Макс", "%", "Статус"], all_rows),
        ("Вопросы", ["№", "Вопрос", "Ответили", "Верно %", "Частый неверный ответ"], qrows)])
    safe = re.sub(r"[\\/:*?\"<>|\n\r\t]+", " ", test.get("title") or "тест").strip()[:50]
    return blob, f"Рейтинг — {safe}.xlsx", len(rating)


def _local(v) -> str:
    dt = parse(v)
    return kz(dt).strftime("%d.%m.%Y %H:%M:%S") if dt else ""
