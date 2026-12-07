"""
Умные напоминания об учёбе.

Бот смотрит не на календарь, а на то, что человек делал. Один и тот же
третий день без занятий выглядит по-разному: кто-то вообще не заходил,
кто-то читает конспекты и не сдаёт ДЗ, кто-то начал задание и бросил.
Тексты для каждого случая свои, и пишет их админ.

Тон нарастает: сначала мягко, потом настойчивее, потом строго — но без
грубости. Как только человек возвращается к занятиям, цепочка сбрасывается
и он получает короткую похвалу, а не очередное «ты ничего не делаешь».
"""
import asyncio
import logging
from datetime import datetime, timedelta, timezone

import database as db
import utils
from services import motivation_service as ms
from services import study_settings as ss
from services import study_subjects as sj
from services import study_tracker as st

log = logging.getLogger(__name__)

ALMATY = timezone(timedelta(hours=5))
CHECK_EVERY = 30 * 60          # как часто просыпаемся, секунды


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def _local_hour() -> int:
    return _now().astimezone(ALMATY).hour


# ---------- Кого вообще трогаем ----------

def candidates() -> list:
    """Ученики, за которыми следим.

    Если подключены предметы под контролем — это их ученики (доступ выдан
    именно на предмет или общий Премиум, который предмет принимает). Пока
    ни один предмет не подключён — как раньше: все с активным Премиумом.
    """
    st.ensure_schema()
    premium_only = ss.get_bool("study_premium_only")
    ids = []
    if sj.tracked():
        sj.sync_all(max_age_seconds=1200)      # новые Премиумы попадают сами
        ids = sj.tracked_tg_ids()
    elif premium_only:
        rows = db.fetchall(
            "SELECT DISTINCT u.tg_id FROM users u "
            "JOIN premium_users p ON p.user_id = u.id "
            "WHERE u.tg_id IS NOT NULL "
            "AND (p.expires_at IS NULL OR p.expires_at = '' "
            "     OR datetime(p.expires_at) > datetime('now'))")
        ids = [r["tg_id"] for r in rows]
    if not premium_only:
        rows = db.fetchall("SELECT tg_id FROM users WHERE tg_id IS NOT NULL")
        seen = set(ids)
        ids += [r["tg_id"] for r in rows if r["tg_id"] not in seen]
    return ids


# ---------- Что именно написать ----------

def _plan_reminder_due(tg_id: int) -> bool:
    """Про отставание от плана напоминаем не чаще, чем задал админ."""
    days = ss.get_int("study_plan_repeat_days", 3)
    try:
        row = db.fetchone(
            "SELECT sent_at FROM study_notifications WHERE tg_id=? AND kind='behind_plan' "
            "ORDER BY id DESC LIMIT 1", (tg_id,))
    except Exception:
        return True
    if not row:
        return True
    passed = st.days_since(row["sent_at"])
    return passed is None or passed >= days


def decide(data: dict) -> tuple:
    """Решает, писать ли человеку и каким текстом.

    Возвращает (ключ шаблона, ступень строгости) или (None, 0), если писать
    не нужно. Ступень нужна, чтобы не повторять одно и то же письмо.

    Сначала — лестница «сколько дней не занимается». Если по ней писать
    нечего, но по учебному плану предмета человек отстаёт (занимается, но
    медленно), уходит письмо про план.
    """
    key, level = _decide_idle(data)
    if key:
        return key, level
    plan = data.get("plan") or {}
    if plan.get("status") in ("behind", "far") and plan.get("lag", 0) > 0 \
            and data.get("tg_id") and _plan_reminder_due(data["tg_id"]):
        return "behind_plan", data.get("warn_level") or 0
    return None, 0


def _decide_idle(data: dict) -> tuple:
    idle = data.get("days_idle")
    warn_level = data.get("warn_level") or 0
    d1 = ss.get_int("study_warn1_days", 2)
    d2 = ss.get_int("study_warn2_days", 3)
    d3 = ss.get_int("study_warn3_days", 4)
    case = data.get("case")

    # Ни разу не занимался, хотя доступ есть — мягко зовём начать
    if idle is None:
        if warn_level >= 1:
            return None, 0
        return "never_started", 1

    # Человек читает конспекты, но не сдаёт задания — это не «безделье»,
    # и писать ему «ты ничего не делаешь» было бы неправдой.
    if case in ("reading_no_hw", "hw_unfinished") and idle < d2:
        if warn_level >= 1:
            return None, 0
        return ("reading_no_hw" if case == "reading_no_hw" else "hw_unfinished"), 1

    if idle >= d3:
        if warn_level >= 3:
            return None, 0            # строже уже некуда, повторяться не будем
        return "warn3", 3
    if idle >= d2:
        if warn_level >= 2:
            return None, 0
        # На третий день учитываем, что именно человек делает
        if case in ("reading_no_hw", "hw_unfinished"):
            return "hw_unfinished", 2
        return "warn2", 2
    if idle >= d1:
        if warn_level >= 1:
            return None, 0
        if case == "reading_no_hw":
            return "reading_no_hw", 1
        return "warn1", 1

    # Занимается — ничего не пишем. Разве что хвостов много.
    if data.get("unfinished_count", 0) >= 3 and warn_level == 0 and idle >= 1:
        return "many_unfinished", 1
    return None, 0


# ---------- Ограничения, чтобы не спамить ----------

def window_open() -> bool:
    """Можно ли сейчас вообще кому-то писать: не ночь и идёт окно отправки."""
    hour = _local_hour()
    quiet_from = ss.get_int("study_quiet_from", 22)
    quiet_to = ss.get_int("study_quiet_to", 9)
    if quiet_from <= hour or hour < quiet_to:
        return False                   # ночью не тревожим
    start = ss.get_int("study_send_hour", 18)
    until = ss.get_int("study_send_until", 21)
    return start <= hour <= until      # шлём в отведённое админом окно


def may_send(tg_id: int, data: dict) -> bool:
    if not window_open():
        return False

    gap = ss.get_int("study_min_gap_hours", 20)
    last = st.get_state(tg_id).get("last_notify_at")
    if last:
        passed = st.days_since(last)
        if passed is not None and passed * 24 < gap:
            return False               # недавно уже писали
    return True


# ---------- Отправка ----------

def _prepare_send(tg_id: int):
    """Решение по одному ученику: (ключ, уровень, текст) или None. Выполняется
    в рабочем потоке — расчёт профиля не должен останавливать бота и сайт."""
    data = st.profile(tg_id)
    key, level = decide(data)
    if not key:
        return None
    if not may_send(tg_id, data):
        return None
    text = ss.render(ss.template(key), data)
    if not text.strip():
        return None                    # админ выключил или очистил шаблон
    return key, level, text


async def send_one(bot, tg_id: int) -> bool:
    """Разобраться с одним учеником: надо ли писать и что именно."""
    from services import broadcast_service as _bcs
    if _bcs.is_muted(tg_id):              # v117: в списке «Кому не отправлять»
        return False
    plan = await asyncio.to_thread(_prepare_send, tg_id)
    if not plan:
        return False
    key, level, text = plan

    try:
        await bot.send_message(tg_id, text)
    except Exception as e:
        log.info("напоминание %s: %s", tg_id, e)
        return False

    stamp = _iso(_now())
    await asyncio.to_thread(lambda: st.set_state(tg_id, warn_level=level, last_warn_at=stamp,
                                                 last_notify_at=stamp))
    motivation_id = None

    # Мотивашку добавляем к строгим письмам — чтобы после «нажима» человек
    # получал ещё и поддержку, а не только упрёк.
    if level >= 2 and await asyncio.to_thread(ss.get_bool, "study_motivation_enabled"):
        item = await asyncio.to_thread(ms.pick_for, tg_id)
        if item:
            await asyncio.sleep(1.0)
            if await ms.send(bot, tg_id, item):
                motivation_id = item["id"]
                await asyncio.to_thread(lambda: st.set_state(tg_id, last_motivation_at=stamp))

    await asyncio.to_thread(_log_notification, tg_id, key, text, motivation_id)
    return True


def _log_notification(tg_id: int, kind: str, text: str,
                      motivation_id=None) -> None:
    try:
        db.execute(
            "INSERT INTO study_notifications (tg_id, kind, text, motivation_id, sent_at) "
            "VALUES (?,?,?,?,?)",
            (tg_id, kind, (text or "")[:800], motivation_id, _iso(_now())))
    except Exception:
        pass


def _needs_praise(tg_id: int) -> bool:
    """Стоит ли похвалить: человека ругали, он вернулся, и мы ещё не хвалили.

    Сдача ДЗ сама снимает ступень строгости, поэтому ориентируемся на метку
    последнего предупреждения и на то, что после него похвалы ещё не было.
    """
    state = st.get_state(tg_id)
    warned = state.get("last_warn_at")
    if not warned:
        return False
    try:
        row = db.fetchone(
            "SELECT id FROM study_notifications WHERE tg_id=? AND kind='returned' "
            "AND datetime(sent_at) >= datetime(?) LIMIT 1", (tg_id, warned))
        return row is None
    except Exception:
        return False


def _prepare_praise(tg_id: int):
    """Текст похвалы или None — считается в рабочем потоке."""
    if not _needs_praise(tg_id):
        return None
    data = st.profile(tg_id)
    if not may_send(tg_id, data):
        return None
    text = ss.render(ss.template("returned"), data)
    return text if text.strip() else None


async def praise_returned(bot, tg_id: int) -> bool:
    """Похвалить того, кто вернулся к занятиям после предупреждений.

    Похвала — тоже автоматическое сообщение, и она обязана соблюдать те же
    правила, что и обычное напоминание: не ночью, только в отведённое окно,
    не сразу вслед за другим авто-письмом. Без этой проверки поздравление
    «вот, другое дело» могло прилететь в три часа ночи или через 10 минут
    после только что отправленного строгого предупреждения.
    """
    from services import broadcast_service as _bcs
    if _bcs.is_muted(tg_id):              # v117: в списке «Кому не отправлять»
        return False
    text = await asyncio.to_thread(_prepare_praise, tg_id)
    if not text:
        return False
    try:
        await bot.send_message(tg_id, text)
    except Exception:
        return False
    stamp = _iso(_now())

    def _done():
        st.set_state(tg_id, warn_level=0, last_notify_at=stamp, returned_at=stamp)
        _log_notification(tg_id, "returned", text)
    await asyncio.to_thread(_done)
    return True


def _returned_recently(tg_id: int) -> bool:
    idle = st.days_without_study(tg_id)
    return idle is not None and idle < 1 and _needs_praise(tg_id)


async def run_once(bot) -> dict:
    """Один проход по всем ученикам. Возвращает сводку — её видно в логах.

    Все расчёты идут в рабочих потоках. Раньше профиль каждого ученика
    считался прямо в общем цикле бота и сайта, без единой паузы: пока шёл
    проход (а он шёл каждые полчаса по всем ученикам), не отвечали ни бот,
    ни сайт — страницы не открывались, кнопки «не нажимались».
    """
    if not await asyncio.to_thread(ss.get_bool, "study_enabled"):
        return {"skipped": True}
    sent = 0
    praised = 0
    # Предметы под контролем: подтянуть новых Премиум-учеников и пересчитать
    # прогресс до того, как решать, кому писать
    try:
        await asyncio.to_thread(sj.sync_all, 1200)
    except Exception as e:
        log.warning("синхронизация предметов: %s", e)
    # Вне окна отправки (ночь, не те часы) никому ничего не уйдёт — и считать
    # профили сотен учеников незачем
    if not await asyncio.to_thread(window_open):
        return {"checked": 0, "sent": 0, "praised": 0, "window": "closed"}
    people = await asyncio.to_thread(candidates)
    for tg_id in people:
        try:
            # Сначала — вернувшиеся: им похвала вместо нового упрёка
            if await asyncio.to_thread(_returned_recently, tg_id):
                if await praise_returned(bot, tg_id):
                    praised += 1
                    continue
            if await send_one(bot, tg_id):
                sent += 1
                await asyncio.sleep(0.3)      # бережём лимиты Telegram
        except Exception as e:
            log.warning("контроль обучения, ученик %s: %s", tg_id, e)
    return {"checked": len(people), "sent": sent, "praised": praised}


# ---------- Сводка для админа ----------

def summary() -> dict:
    """Кто отстаёт — цифрами. Этим же пользуется экран «Отстающие»."""
    groups = {"d2": [], "d3": [], "d4": [], "reading_no_hw": [], "never": [], "plan": []}
    d1 = ss.get_int("study_warn1_days", 2)
    d2 = ss.get_int("study_warn2_days", 3)
    d3 = ss.get_int("study_warn3_days", 4)
    for tg_id in candidates():
        data = st.profile(tg_id)
        if data.get("plan_status") in ("behind", "far"):
            groups["plan"].append(data)
        idle = data.get("days_idle")
        if idle is None:
            groups["never"].append(data)
            continue
        if data.get("case") == "reading_no_hw":
            groups["reading_no_hw"].append(data)
        if idle >= d3:
            groups["d4"].append(data)
        elif idle >= d2:
            groups["d3"].append(data)
        elif idle >= d1:
            groups["d2"].append(data)
    return groups


def summary_text(groups: dict = None) -> str:
    groups = groups if groups is not None else summary()
    d1 = ss.get_int("study_warn1_days", 2)
    d2 = ss.get_int("study_warn2_days", 3)
    d3 = ss.get_int("study_warn3_days", 4)
    return (
        "📊 <b>Отстающие ученики</b>\n\n"
        f"🟡 {d1} дня без учёбы — <b>{len(groups['d2'])}</b>\n"
        f"🟠 {d2} дня — <b>{len(groups['d3'])}</b>\n"
        f"🔴 {d3}+ дней — <b>{len(groups['d4'])}</b>\n"
        f"📚 Открыли конспект, но не сделали ДЗ — <b>{len(groups['reading_no_hw'])}</b>\n"
        f"💤 Ни разу не начинали — <b>{len(groups['never'])}</b>\n"
        f"📉 Отстают от учебного плана — <b>{len(groups.get('plan') or [])}</b>"
        + _subjects_line()
    )


def _subjects_line() -> str:
    try:
        tot = sj.totals()
    except Exception:
        return ""
    if not tot.get("subjects"):
        return ("\n\n<i>Предметы под контролем не подключены — слежение идёт "
                "по общему Премиуму. Подключите предмет по ссылке платформы.</i>")
    return (f"\n\n📚 Предметов под контролем: <b>{tot['subjects']}</b> · "
            f"учеников: <b>{tot['students']}</b>")


async def send_admin_report(bot) -> bool:
    if not ss.get_bool("study_report_enabled"):
        return False
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
    # Сводка по всем ученикам — в рабочем потоке: это самый тяжёлый расчёт раздела
    text = await asyncio.to_thread(summary_text)
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="👀 Посмотреть учеников",
                             callback_data="lag:list:all:0")]])
    ok = False
    for admin_id in _admin_ids():
        try:
            await bot.send_message(admin_id, text, parse_mode="HTML",
                                   reply_markup=kb)
            ok = True
        except Exception:
            pass
    return ok


def _admin_ids() -> list:
    ids = set()
    try:
        for x in (getattr(utils, "ADMIN_IDS", None) or []):
            ids.add(int(x))
    except Exception:
        pass
    try:
        import config
        for x in (getattr(config, "ADMIN_IDS", None) or []):
            ids.add(int(x))
        owner = getattr(config, "OWNER_ID", None)
        if owner:
            ids.add(int(owner))
    except Exception:
        pass
    return list(ids)


# ---------- Фоновый цикл ----------

async def loop(bot) -> None:
    """Просыпается раз в полчаса: рассылает напоминания и дневной отчёт."""
    from services import tg_flow as _tgf
    _tgf.set_priority(_tgf.LOW)        # v113: фоновые рассылки — после вопросов конкурса
    await asyncio.sleep(60)          # даём боту спокойно подняться
    last_report_date = ""
    while True:
        try:
            if await asyncio.to_thread(ss.get_bool, "study_enabled"):
                res = await run_once(bot)
                if res.get("sent") or res.get("praised"):
                    log.info("контроль обучения: %s", res)

            hour = _local_hour()
            today = _now().astimezone(ALMATY).strftime("%Y-%m-%d")
            if (ss.get_bool("study_report_enabled")
                    and hour == ss.get_int("study_report_hour", 20)
                    and last_report_date != today):
                await send_admin_report(bot)
                last_report_date = today
        except Exception as e:
            log.warning("цикл контроля обучения: %s", e)
        await asyncio.sleep(CHECK_EVERY)
