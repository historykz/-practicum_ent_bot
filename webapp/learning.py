"""
Раздел "Начать обучение": предметы -> разделы -> уроки -> тест.

Студенческая и админская части в одном файле — держим раздел
компактным и самодостаточным, не размазывая по многим файлам.

Импорт теста (текст/ZIP) двухшаговый: сначала парсим и показываем
администратору предпросмотр (черновик в lesson_test_drafts), реальный
тест создаётся в базе только после нажатия "Подтвердить".
"""
import asyncio
import glob
import json
import shutil
import logging
import os
import random
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import aiohttp_jinja2
from aiohttp import web

import config
import database as db
import utils
from webapp import auth
from webapp import shortcuts as sc, lesson_import, video, watermark
from services import stop_override_service as _so

logger = logging.getLogger(__name__)

ALMATY = timezone(timedelta(hours=5))


# === Хелперы доступа ===

async def _require_login(request: web.Request):
    tg_id = await auth.get_logged_in_tg_id(request)
    if tg_id is None:
        raise web.HTTPFound("/?error=login_required")
    return tg_id


def _setting_sync(key: str, default: str = "") -> str:
    row = db.fetchone("SELECT value FROM settings WHERE key=?", (key,))
    return row["value"] if row and row["value"] else default


def _premium_days_sync() -> int:
    """Срок Премиума в днях — тот же, что настроен в боте."""
    raw = _setting_sync("premium_days", "")
    try:
        return int(raw)
    except (TypeError, ValueError):
        return int(getattr(config, "PREMIUM_DAYS", 30) or 30)


def _premium_price_sync() -> int:
    raw = _setting_sync("premium_price_stars", "")
    try:
        return int(raw)
    except (TypeError, ValueError):
        return int(getattr(config, "PREMIUM_PRICE_STARS", 0) or 0)


def _plural_days(n: int) -> str:
    n = int(n)
    if 11 <= n % 100 <= 14:
        return f"{n} дней"
    return f"{n} " + {1: "день", 2: "дня", 3: "дня", 4: "дня"}.get(n % 10, "дней")


def _site_url_sync() -> str:
    """Публичный адрес сайта — для ссылок, которые уходят наружу."""
    url = (_setting_sync("site_public_url", "")
           or getattr(config, "SITE_URL", "") or "").strip().rstrip("/")
    return url or "https://practicumentbot-production.up.railway.app"


def _manager_link_sync(text: str) -> str:
    """Ссылка на менеджера с уже подставленным сообщением о покупке."""
    from urllib.parse import quote
    contact = _setting_sync("site_contact_username", "").lstrip("@").strip()
    if not contact:
        return ""
    return f"https://t.me/{contact}?text={quote(text)}"


def _paywall_context_sync() -> dict:
    days = _premium_days_sync()
    contact = _setting_sync("site_contact_username", "").lstrip("@")
    pay_url = _setting_sync("premium_pay_url", "").strip()
    if not pay_url and contact:
        pay_url = f"https://t.me/{contact}"
    price_money = _setting_sync("premium_price_money", "0")
    return {
        "site_contact_username": contact,
        "premium_pay_url": pay_url,
        "premium_price_money": price_money,
        "premium_currency": _setting_sync("premium_currency", "₸"),
        "premium_benefits_text": _setting_sync(
            "premium_benefits_text",
            "Доступ ко всем тестам, карточкам, режиму заучивания и всем платным конспектам.",
        ),
        "premium_days": days,
        "premium_days_text": _plural_days(days),
        "premium_price_stars": _premium_price_sync(),
        "premium_stars_enabled": _setting_sync("premium_stars_enabled", "1") == "1",
    }


def get_ent_countdown_context_sync() -> dict:
    """Дата ЕНТ для живого отсчёта (админ задаёт в настройках, время Астаны)."""
    return {"ent_exam_date": _setting_sync("ent_exam_date", "")}


def _is_premium_tg_sync(tg_id: Optional[int]) -> bool:
    """Есть ли у ученика активный Премиум."""
    if tg_id is None:
        return False
    user = utils.get_user_by_tg(tg_id)
    return bool(user and utils.is_premium(user["id"]))


def _lesson_premium_ignored_sync(lesson: dict) -> bool:
    """Продаётся ли этот урок отдельно от общего Премиума.

    Смотрим все предметы урока — и тот, где лежит карточка, и предмет
    оригинала: иначе Премиум открывал бы отдельно продаваемый предмет
    через копию-витрину.
    """
    for sid in _lesson_subject_ids_sync(lesson):
        for real in {sid, sc.orig_subject_id(sid)}:
            subj = db.fetchone("SELECT * FROM subjects WHERE id=?", (real,))
            if subj and sc.premium_ignored(dict(subj)):
                return True
    return False


def _has_lesson_paid_access_sync(lesson: dict, tg_id: Optional[int]) -> bool:
    if not lesson.get("is_paid"):
        return True
    if tg_id is None:
        return False
    user = utils.get_user_by_tg(tg_id)
    if user and utils.is_premium(user["id"]) \
            and not _lesson_premium_ignored_sync(lesson):
        return True
    row = db.fetchone(
        "SELECT expires_at FROM lesson_access WHERE lesson_id=? AND user_tg_id=?",
        (sc.orig_lesson_id(lesson["id"]), tg_id),
    )
    if row is not None and utils.deadline_active(row["expires_at"]):
        return True
    # Куплен весь раздел — открыты все его уроки
    row = db.fetchone(
        "SELECT sa.id FROM section_access sa JOIN lessons l ON l.section_id=sa.section_id "
        "WHERE l.id=? AND sa.user_tg_id=?",
        (sc.orig_lesson_id(lesson["id"]), tg_id))
    if row is not None:
        return True
    # Доступ к предмету открывает его платные уроки. Проверяем и предмет,
    # где лежит эта карточка, и предмет НАСТОЯЩЕГО урока — чтобы доступ,
    # выданный на оригинал, открывал платный урок и в копии-витрине.
    for sid in _lesson_subject_ids_sync(lesson):
        if _has_subject_access_sync(sid, tg_id):
            return True
    return False


def _lesson_subject_ids_sync(lesson: dict) -> list:
    """Предметы, доступ к которым открывает этот урок: свой и оригинала.

    Урок сюда приходит и сырым, и уже развёрнутым: у развёрнутой копии `id`
    подменён на оригинал, а собственный id лежит в `copy_id` — берём оба,
    иначе предмет самой копии-витрины выпадал бы из проверки.
    """
    ids = []
    # legacy_lesson_id — урок, из ярлыка которого сделан этот урок (v69): доступ
    # к предмету того урока открывал его и до перевода — открывает и после
    for lid in {lesson.get("id"), lesson.get("copy_id"), lesson.get("legacy_lesson_id"),
                sc.orig_lesson_id(lesson.get("id"))} - {None}:
        row = db.fetchone(
            "SELECT s.subject_id FROM lessons l JOIN sections s ON s.id=l.section_id "
            "WHERE l.id=?", (lid,))
        if row and row["subject_id"] not in ids:
            ids.append(row["subject_id"])
    return ids


def _watermark_svg_sync(tg_id: int) -> str:
    """Водяной знак на уроках и тестах. Пустая строка — знака нет (шаблоны его не рисуют).

    Админ на сайте видит материалы без знака. Каждому ученику админ может выключить знак
    на сайте, в мини-приложении или везде (users.watermark_mode). Права доступа это не меняет."""
    user = utils.get_user_by_tg(tg_id)
    in_app = auth.current_source() == "miniapp"
    if not in_app and utils.is_site_admin(tg_id):
        return ""
    mode = (user or {}).get("watermark_mode") or "on"
    if mode == "off" or (mode == "off_site" and not in_app) or (mode == "off_app" and in_app):
        return ""
    username = user.get("username") if user else None
    if user and user.get("store_user") and user.get("phone"):
        # Покупатель витрины: в знаке его номер телефона — по снимку экрана видно, чья копия
        from services import store_service as _store
        return watermark.build_watermark_data_uri(tg_id, None, watermark.opacity(), label=_store.phone_label(user["phone"]))
    return watermark.build_watermark_data_uri(tg_id, username, watermark.opacity())


async def _require_admin(request: web.Request):
    tg_id = await _require_login(request)
    is_adm = await asyncio.to_thread(utils.is_site_admin, tg_id)
    if not is_adm:
        raise web.HTTPForbidden(text="Доступ только для администраторов")
    return tg_id


def _subject_gate_ok_sync(subject_id: int, tg_id: int) -> bool:
    """Пускать ли вообще внутрь предмета. В режимах «открыт» и «премиум»
    внутрь пускаем всех — платность решается на уровне урока."""
    subj = db.fetchone("SELECT * FROM subjects WHERE id=?", (subject_id,))
    if subj and not sc.needs_subject_access(dict(subj)):
        return True
    return _has_subject_access_sync(subject_id, tg_id)


def _has_subject_access_sync(subject_id: int, tg_id: int) -> bool:
    """Доступ считается на ОРИГИНАЛЕ: копия-витрина и настоящий предмет
    делят один и тот же выданный доступ."""
    subject_id = sc.orig_subject_id(subject_id)
    subj = db.fetchone("SELECT * FROM subjects WHERE id=?", (subject_id,))
    if not subj:
        return False
    mode = sc.subject_mode(dict(subj))
    if mode == sc.OPEN:
        return True
    row = db.fetchone(
        "SELECT expires_at FROM subject_access WHERE subject_id=? AND user_tg_id=?",
        (subject_id, tg_id),
    )
    if not row:
        return False
    if not row["expires_at"]:
        return True
    return utils.deadline_active(row["expires_at"])


# === Студент: список предметов ===

def _list_subjects_public_sync(tg_id: Optional[int]) -> list:
    subjects = db.fetchall(
        "SELECT * FROM subjects WHERE status='active' "
        "ORDER BY COALESCE(is_pinned,0) DESC, sort_order, id"
    )
    is_adm = bool(tg_id) and utils.is_site_admin(tg_id)
    user = utils.get_user_by_tg(tg_id) if tg_id else None
    user_id = user["id"] if user else None
    state = _completion_state_sync(user_id, tg_id)
    result = []
    for s in subjects:
        s = dict(s)
        s["has_access"] = bool(tg_id) and _has_subject_access_sync(s["id"], tg_id)
        s["mode"] = sc.subject_mode(s)
        s["is_copy"] = bool(s.get("original_id"))
        if sc.hidden_from_catalog(s) and not s["has_access"] and not is_adm:
            continue  # приватный предмет — не показываем в каталоге тем, у кого нет доступа
        # Прогресс: сколько уроков предмета пройдено (открыт+просмотрен / тест сдан)
        lessons = _flatten_subject_lessons_sync(s["id"])
        total = len(lessons)
        done = 0
        if user_id and total:
            pass_pct = s.get("pass_percent") or 0
            for l in lessons:
                if _lesson_completed_sync(user_id, tg_id, l, pass_pct, state):
                    done += 1
        s["lessons_total"] = total
        s["lessons_done"] = done
        s["progress_percent"] = round(done / total * 100) if total else 0
        # Прогресс и игровые элементы — часть Премиума. Тому, кому предмет не
        # открыт, показываем только витрину, без цифр «пройдено / осталось».
        try:
            from services import gamification as _g
            s["show_progress"] = bool(user_id) and _g.has_access(tg_id, user_id, s["id"])
        except Exception:
            s["show_progress"] = False
        # Сразу видно, есть ли с чего начать бесплатно — без захода внутрь
        s["free_count"] = sum(1 for l in lessons
                              if not l.get("is_paid") and l.get("status") == "open")
        s["paid_count"] = sum(1 for l in lessons
                              if l.get("is_paid") and l.get("status") == "open")
        result.append(s)
    return result


async def learn_index(request: web.Request) -> web.Response:
    tg_id = await auth.get_logged_in_tg_id(request)
    subjects = await asyncio.to_thread(_list_subjects_public_sync, tg_id)
    context = await auth.nav_context(request)
    context["subjects"] = subjects
    context.update(await asyncio.to_thread(get_ent_countdown_context_sync))

    def _fav_lessons_count() -> int:
        # Счётчик «⭐️ Избранные уроки». Главная страница от него не зависит:
        # любая ошибка (например, таблица ещё не создана) даёт 0, а не 500.
        try:
            from services import favorites as _fav
            user = utils.get_user_by_tg(tg_id) if tg_id else None
            return _fav.lesson_count(user["id"], tg_id) if user else 0
        except Exception as e:
            logger.warning("счётчик избранных уроков: %s", e)
            return 0
    context["fav_lessons_count"] = await asyncio.to_thread(_fav_lessons_count)
    if tg_id:
        try:
            from services import study_accounts as _sa
            context["my_classes_count"] = len(await asyncio.to_thread(_sa.my_classes, tg_id))
        except Exception:
            context["my_classes_count"] = 0
    return aiohttp_jinja2.render_template("learn_subjects.html", request, context)


# === Студент: предмет (разделы + уроки) ===

# === Стоп-уроки: прогрессия обучения ===

# Кэш структуры курса: уроки предмета меняются редко (админ правит их
# раз в день), а читаются на каждой странице каждым учеником. Держим готовый
# список 30 секунд — это снимает с базы и с процессора самую частую работу.
# Личные данные (прогресс, доступ) сюда НЕ попадают — они считаются отдельно
# на каждого человека.
_CATALOG_TTL = 30
_lessons_cache: dict = {}        # subject_id -> (expires_at, [lessons])


def invalidate_catalog_cache() -> None:
    """Вызывается после правок уроков/разделов в админке."""
    _lessons_cache.clear()


def _flatten_subject_lessons_sync(subject_id: int) -> list:
    """Все уроки предмета по порядку (секции по sort_order, внутри — уроки).
    Именно этот порядок определяет последовательность прохождения."""
    import time as _time
    now = _time.time()
    hit = _lessons_cache.get(subject_id)
    if hit and hit[0] > now:
        return [dict(l) for l in hit[1]]      # копии: вызывающий код может менять поля
    rows = db.fetchall(
        "SELECT l.* FROM lessons l JOIN sections s ON s.id = l.section_id "
        "WHERE s.subject_id=? ORDER BY s.sort_order, s.id, l.sort_order, l.id",
        (subject_id,),
    )
    lessons = [sc.resolve_lesson(r) for r in rows]
    if len(_lessons_cache) > 500:             # на всякий случай не растём бесконечно
        _lessons_cache.clear()
    _lessons_cache[subject_id] = (now + _CATALOG_TTL, lessons)
    return [dict(l) for l in lessons]


def _lesson_best_percent_sync(user_id: int, test_id: int):
    """Лучший % за завершённую попытку теста урока (None если не проходил)."""
    row = db.fetchone(
        "SELECT correct_answers, wrong_answers FROM test_attempts "
        "WHERE user_id=? AND test_id=? AND status='finished' "
        "AND COALESCE(publication_id, 0)=0 "   # подборка из канала — не сдача урока
        "AND COALESCE(attempt_num, 1) <> 999 "  # повтор ошибок — тоже не сдача
        "ORDER BY (CASE WHEN (correct_answers+wrong_answers)>0 "
        "THEN correct_answers*1.0/(correct_answers+wrong_answers) ELSE 0 END) DESC LIMIT 1",
        (user_id, test_id),
    )
    if not row:
        return None
    total = row["correct_answers"] + row["wrong_answers"]
    return round(row["correct_answers"] / total * 100, 1) if total else 0.0


def _completion_state_sync(user_id, tg_id) -> dict:
    """Всё, что нужно знать о прогрессе ученика, — тремя запросами на страницу.

    Раньше каталог для вошедшего человека спрашивал базу отдельно про КАЖДЫЙ
    урок каждого предмета (лучший результат теста, просмотрен ли, сдан ли
    зачёт) — сотни запросов на один показ. При наплыве людей именно это
    выстраивало всех в очередь. Теперь три выборки — и дальше всё в памяти.
    """
    state = {"best": {}, "viewed": set(), "zachet": set()}
    if not tg_id:
        return state
    if user_id:
        for r in db.fetchall(
                "SELECT test_id, MAX(CASE WHEN (correct_answers+wrong_answers)>0 "
                "THEN correct_answers*100.0/(correct_answers+wrong_answers) "
                "ELSE 0 END) AS pct FROM test_attempts "
                "WHERE user_id=? AND status='finished' "
                "AND COALESCE(publication_id, 0)=0 "
                # Повтор ошибок (attempt_num=999) содержит только заваленные
                # вопросы: сдать его на 100% легко, и урок закрывался бы им.
                "AND COALESCE(attempt_num, 1) <> 999 GROUP BY test_id", (user_id,)):
            state["best"][r["test_id"]] = round(r["pct"] or 0.0, 1)
    state["viewed"] = {r["lesson_id"] for r in db.fetchall(
        "SELECT lesson_id FROM lesson_progress WHERE user_tg_id=?", (tg_id,))}
    state["zachet"] = {r["lesson_id"] for r in db.fetchall(
        "SELECT DISTINCT lesson_id FROM zachet_attempts WHERE user_tg_id=? AND passed=1",
        (tg_id,))}
    return state


def _lesson_completed_sync(user_id: int, tg_id: int, lesson: dict, pass_percent: int,
                           state: dict = None) -> bool:
    """Урок считается пройденным (для разблокировки следующего):
    - зачёт → сдан на свой проходной балл;
    - есть тест → сдан с процентом >= порога (0 = любой завершённый результат);
    - нет теста → урок просто просмотрен.

    Если передано готовое состояние (_completion_state_sync), в базу не ходим.
    """
    if state is not None:
        if lesson.get("is_zachet"):
            return lesson["id"] in state["zachet"]
        if lesson.get("test_id"):
            pct = state["best"].get(lesson["test_id"])
            return pct is not None and pct >= (pass_percent or 0)
        return lesson["id"] in state["viewed"]
    if lesson.get("is_zachet"):
        row = db.fetchone(
            "SELECT 1 FROM zachet_attempts WHERE lesson_id=? AND user_tg_id=? AND passed=1 LIMIT 1",
            (lesson["id"], tg_id))
        return bool(row)
    if lesson.get("test_id"):
        pct = _lesson_best_percent_sync(user_id, lesson["test_id"])
        if pct is None:
            return False
        return pct >= (pass_percent or 0)
    viewed = db.fetchone(
        "SELECT 1 FROM lesson_progress WHERE user_tg_id=? AND lesson_id=?",
        (tg_id, lesson["id"]))
    return bool(viewed)


def _stop_relief_sync(subject: dict, lesson_id, tg_id) -> dict:
    """Что админ разрешил этому ученику вручную (services/stop_override_service).

    off         — стоп-уроки в предмете для него выключены целиком;
    passed      — этот урок считается пройденным (входит в «открыто до …»):
                  таймер чтения на нём не нужен;
    prev_passed — предыдущий урок считается пройденным: этот открыт без сдачи.
    """
    out = {"off": False, "passed": False, "prev_passed": False, "unlock_to": 0}
    if not tg_id or not subject:
        return out
    st = _so.state(tg_id, subject["id"])
    out["off"] = st["off"]
    out["unlock_to"] = st["unlock_to"]
    if st["unlock_to"] and lesson_id:
        ids = [l["id"] for l in _flatten_subject_lessons_sync(subject["id"])]
        real = sc.orig_lesson_id(lesson_id)
        if real in ids and st["unlock_to"] in ids:
            idx, upto = ids.index(real), ids.index(st["unlock_to"])
            out["passed"] = idx <= upto
            out["prev_passed"] = idx - 1 <= upto
    return out


def _progression_active_sync(subject: dict, tg_id) -> bool:
    """Работает ли на этом человеке пошаговое прохождение.

    Порядок уроков — часть платного обучения. Пока человек не купил, он
    просто смотрит витрину: показывать ему «сначала сдайте предыдущий»
    бессмысленно и отпугивает — особенно на бесплатных уроках, которые как
    раз и должны пробовать первыми. Включаем после покупки.
    """
    if not subject.get("require_sequential"):
        return False
    if tg_id is None:
        return False
    if utils.is_site_admin(tg_id):
        return False
    if _so.state(tg_id, subject["id"])["off"]:
        return False        # админ снял стоп-уроки с этого ученика
    return bool(_has_subject_access_sync(subject["id"], tg_id)
                or _is_premium_tg_sync(tg_id))


def _prev_lesson_gate_sync(subject: dict, lesson_id: int, user_id: int, tg_id: int) -> Optional[dict]:
    """Если у предмета включена последовательность и предыдущий урок не пройден —
    возвращает инфо о блокировке, иначе None."""
    if not _progression_active_sync(subject, tg_id):
        return None
    ordered = _flatten_subject_lessons_sync(subject["id"])
    idx = next((i for i, l in enumerate(ordered) if l["id"] == lesson_id), None)
    if idx is None or idx == 0:
        return None  # первый урок всегда доступен
    if _stop_relief_sync(subject, lesson_id, tg_id)["prev_passed"]:
        return None  # админ открыл ученику уроки до этого — сдавать предыдущий не нужно
    prev = ordered[idx - 1]
    if _lesson_completed_sync(user_id, tg_id, prev, subject.get("pass_percent") or 0):
        return None
    return {
        "prev_title": prev["title"],
        "pass_percent": subject.get("pass_percent") or 0,
        "prev_has_test": bool(prev.get("test_id")),
    }


def _subject_detail_sync(subject_id: int, tg_id: Optional[int]) -> Optional[dict]:
    subject = db.fetchone("SELECT * FROM subjects WHERE id=? AND status='active'", (subject_id,))
    if not subject:
        return None
    subject = dict(subject)
    has_access = bool(tg_id) and _has_subject_access_sync(subject_id, tg_id)
    is_adm = bool(tg_id) and utils.is_site_admin(tg_id)
    subject["mode"] = sc.subject_mode(subject)
    if sc.hidden_from_catalog(subject) and not has_access and not is_adm:
        return None  # приватный предмет полностью скрыт от тех, у кого нет доступа
    sections = db.fetchall(
        "SELECT * FROM sections WHERE subject_id=? ORDER BY sort_order, id", (subject_id,)
    )
    viewed = set()
    user_id = None
    if tg_id:
        viewed = {r["lesson_id"] for r in db.fetchall(
            "SELECT lesson_id FROM lesson_progress WHERE user_tg_id=?", (tg_id,)
        )}
        u = utils.get_user_by_tg(tg_id)
        user_id = u["id"] if u else None

    # Прогрессия: считаем какой урок заблокирован (предыдущий не пройден)
    # Стоп-уроки — это порядок ОБУЧЕНИЯ, а не витрина. Пока ученик не купил,
    # он должен видеть простой ценник «платно», а не замок «сдайте предыдущий»:
    # иначе непонятно, что вообще продаётся. Порядок включается после покупки.
    # У предмета, который продаётся отдельно, Премиум покупкой не считается.
    premium_counts = _is_premium_tg_sync(tg_id) and not sc.premium_ignored(subject)
    paid_ok = is_adm or has_access or premium_counts
    relief = _stop_relief_sync(subject, None, tg_id) if tg_id else {"off": False, "unlock_to": 0}
    sequential = (bool(subject.get("require_sequential")) and not is_adm and paid_ok
                  and not relief["off"])
    ordered = _flatten_subject_lessons_sync(subject_id) if sequential else []
    locked_ids = set()
    if sequential and user_id:
        pass_pct = subject.get("pass_percent") or 0
        prev_done = True
        state = _completion_state_sync(user_id, tg_id)
        # «Открыто до …» от админа: эти уроки считаем пройденными для цепочки
        unlock_idx = next((i for i, l in enumerate(ordered)
                           if l["id"] == relief.get("unlock_to")), -1)
        for i, l in enumerate(ordered):
            if not prev_done:
                locked_ids.add(l["id"])
            prev_done = (i <= unlock_idx
                         or _lesson_completed_sync(user_id, tg_id, l, pass_pct, state))
    elif sequential and not user_id:
        for i, l in enumerate(ordered):
            if i > 0:
                locked_ids.add(l["id"])

    result_sections = []
    for sec in sections:
        lessons = db.fetchall(
            "SELECT * FROM lessons WHERE section_id=? ORDER BY sort_order, id", (sec["id"],)
        )
        lessons_out = []
        for lesson in lessons:
            raw_id = lesson["id"]
            lesson = sc.resolve_lesson(lesson)
            lesson["viewed"] = lesson["id"] in viewed
            lesson["locked"] = raw_id in locked_ids or lesson["id"] in locked_ids
            lesson["url_id"] = raw_id
            # Замок платного урока виден сразу в списке
            lesson["needs_purchase"] = bool(lesson.get("is_paid")) and not (
                is_adm or _has_lesson_paid_access_sync(lesson, tg_id))
            if lesson["needs_purchase"]:
                lesson["locked"] = False   # ценник важнее порядка прохождения
            lessons_out.append(lesson)
        sec_out = dict(sec)
        # Счётчики раздела: сколько уроков, сколько платных и бесплатных,
        # и сколько уже пройдено. Их видно на карточке раздела — чтобы было
        # понятно, куда заходить и сколько осталось, ещё до открытия.
        sec_out["lessons_total"] = len(lessons_out)
        sec_out["free_count"] = sum(1 for l in lessons_out if not l.get("is_paid"))
        sec_out["paid_count"] = sum(1 for l in lessons_out if l.get("is_paid"))
        done = 0
        if user_id:
            pass_pct = subject.get("pass_percent") or 0
            for l in lessons_out:
                if _lesson_completed_sync(user_id, tg_id, l, pass_pct):
                    done += 1
        sec_out["done_count"] = done
        sec_out["percent"] = round(done * 100 / len(lessons_out)) if lessons_out else 0
        sec_out["locked_count"] = sum(1 for l in lessons_out if l.get("needs_purchase"))
        result_sections.append({"section": sec_out, "lessons": lessons_out})

    # Итог по предмету — для полосы прогресса и «уровня» ученика
    all_lessons = [l for it in result_sections for l in it["lessons"]]
    total = len(all_lessons)
    done_all = sum(it["section"]["done_count"] for it in result_sections)
    return {
        "subject": subject,
        "sections": result_sections,
        "has_access": has_access,
        "subject_total": total,
        "subject_done": done_all,
        "subject_percent": round(done_all * 100 / total) if total else 0,
        "subject_free": sum(1 for l in all_lessons if not l.get("is_paid")),
        "subject_paid": sum(1 for l in all_lessons if l.get("is_paid")),
        "rank": _rank_for(done_all, total),
        # Игровая часть — только тем, кому предмет реально открыт. Остальные
        # не видят ни баллов, ни прогресса: пустых карточек тоже не показываем.
        "game": _game_card_sync(tg_id, user_id, subject_id, done_all, total),
    }


def _game_card_sync(tg_id, user_id, subject_id: int, done: int, total: int):
    """Баллы, место, серия и мотивация по предмету. None — если не Премиум."""
    if not tg_id or not user_id:
        return None
    try:
        from services import gamification as g
        return g.subject_card(tg_id, user_id, subject_id,
                              lessons_done=done, lessons_total=total)
    except Exception as e:
        logger.warning("геймификация предмета %s: %s", subject_id, e)
        return None


# Лёгкая геймификация: ранг зависит от доли пройденного. Не игра ради игры —
# ученику нужен ориентир «сколько я уже сделал» крупнее, чем проценты.
RANKS = [
    (0,   "🌱", "Новичок"),
    (10,  "📗", "Начал путь"),
    (30,  "📘", "Втянулся"),
    (50,  "🔥", "Половина позади"),
    (70,  "⚡️", "На финишной прямой"),
    (90,  "🏆", "Почти мастер"),
    (100, "👑", "Предмет закрыт"),
]


def _rank_for(done: int, total: int) -> dict:
    pct = round(done * 100 / total) if total else 0
    cur = RANKS[0]
    nxt = None
    for i, r in enumerate(RANKS):
        if pct >= r[0]:
            cur = r
            nxt = RANKS[i + 1] if i + 1 < len(RANKS) else None
    need = 0
    if nxt and total:
        need = max(0, -(-nxt[0] * total // 100) - done)   # сколько уроков до ранга
    return {"icon": cur[1], "title": cur[2], "percent": pct,
            "next_title": nxt[2] if nxt else "", "next_icon": nxt[1] if nxt else "",
            "need": need}


# === Обязательная подписка на каналы (глобальные + по предмету) ===

# Кэш проверок подписки: (tg_id, channel) -> (подписан, ts). Чтобы не дёргать
# Telegram API на каждый просмотр страницы.
_sub_cache: dict = {}
# 20 секунд: отписавшийся теряет доступ почти сразу. Мгновенно его закрывает
# событие chat_member (handlers/subscription_watch.py) — этот кэш лишь подстраховка
# на случай, если бот не админ канала и события не приходят.
SUB_CACHE_TTL = 20


def _subject_skips_channels_sync(subject_id: Optional[int]) -> bool:
    """Админ вручную отключил обязательную подписку в этом предмете."""
    if not subject_id:
        return False
    row = db.fetchone("SELECT COALESCE(skip_required_channels,0) AS skip FROM subjects WHERE id=?",
                      (subject_id,))
    return bool(row and row["skip"])


def _subject_required_channels_sync(subject_id: Optional[int]) -> list:
    """Каналы, обязательные для предмета: глобальные (is_global=1) + привязанные
    к этому предмету (subject_id). Только активные. Если админ отключил подписку
    у предмета (subjects.skip_required_channels), не требуем ничего: ни глобальные
    каналы, ни привязанные."""
    if _subject_skips_channels_sync(subject_id):
        return []
    rows = db.fetchall(
        "SELECT * FROM required_channels "
        "WHERE COALESCE(is_active,1)=1 AND (is_global=1 OR subject_id=?) "
        "ORDER BY is_global DESC, id",
        (subject_id,),
    )
    seen = set()
    out = []
    for r in rows:
        uname = (r["channel_username"] or "").lstrip("@").strip()
        if not uname or uname.lower() in seen:
            continue
        seen.add(uname.lower())
        r = dict(r)
        r["channel_username"] = uname
        out.append(r)
    return out


async def _is_subscribed(tg_id: int, channel_username: str, force: bool = False) -> bool:
    """Проверка подписки через Bot API getChatMember. Бот должен быть админом канала.
    При сбое проверки (бот не в канале и т.п.) доступ НЕ блокируем — только логируем."""
    import time as _time
    import aiohttp as _aiohttp
    key = (tg_id, channel_username.lower())
    now = _time.time()
    if not force:
        cached = _sub_cache.get(key)
        if cached and now - cached[1] < SUB_CACHE_TTL:
            return cached[0]
    ok = True
    try:
        url = f"https://api.telegram.org/bot{config.BOT_TOKEN}/getChatMember"
        params = {"chat_id": f"@{channel_username}", "user_id": tg_id}
        async with _aiohttp.ClientSession() as sess:
            async with sess.get(url, params=params,
                                 timeout=_aiohttp.ClientTimeout(total=10)) as resp:
                data = await resp.json()
        if data.get("ok"):
            status = ((data.get("result") or {}).get("status")) or ""
            ok = status in ("member", "administrator", "creator")
        else:
            # Бот не может проверить канал (не добавлен админом туда) — пропускаем,
            # иначе заблокировали бы всех. Админу нужно добавить бота в канал.
            logger.warning("getChatMember @%s не удался: %s", channel_username,
                            data.get("description"))
            ok = True
    except Exception as e:
        logger.warning("Проверка подписки @%s: %s", channel_username, e)
        ok = True
    # Кэш не должен расти бесконечно вместе с числом учеников: при 100 000
    # пользователей это утечка памяти. Переполнился — выбрасываем устаревшее.
    if len(_sub_cache) > 5000:
        for k in [k for k, v in _sub_cache.items() if now - v[1] >= SUB_CACHE_TTL]:
            _sub_cache.pop(k, None)
        if len(_sub_cache) > 5000:
            _sub_cache.clear()
    # Кэш не должен расти бесконечно: при 100 000 учеников он съел бы память.
    # Когда записей много — выбрасываем протухшие.
    if len(_sub_cache) > 5000:
        for k in [k for k, v in _sub_cache.items() if now - v[1] >= SUB_CACHE_TTL]:
            _sub_cache.pop(k, None)
    _sub_cache[key] = (ok, now)
    return ok


async def _check_subject_subscription(request: web.Request, subject_id: int,
                                       tg_id: Optional[int]):
    """Если у предмета есть обязательные каналы и юзер не подписан — возвращает
    Response со страницей подписки. Иначе None (можно продолжать)."""
    if tg_id is None:
        return None
    if await asyncio.to_thread(utils.is_site_admin, tg_id):
        return None
    channels = await asyncio.to_thread(_subject_required_channels_sync, subject_id)
    if not channels:
        return None
    force = request.query.get("recheck") == "1"
    missing = []
    for ch in channels:
        if not await _is_subscribed(tg_id, ch["channel_username"], force=force):
            missing.append(ch)
    if not missing:
        return None
    context = await auth.nav_context(request)
    context["channels"] = missing
    context["recheck_url"] = f"{request.path}?recheck=1"
    return aiohttp_jinja2.render_template("subject_subscribe.html", request, context)


async def learn_subject(request: web.Request) -> web.Response:
    """Экран предмета: список РАЗДЕЛОВ. Уроки — на следующем экране.

    Раньше все уроки валились одним полотном: у предмета на 50 уроков
    страница превращалась в бесконечную ленту, где непонятно, куда нажимать.
    """
    tg_id = await auth.get_logged_in_tg_id(request)
    subject_id = int(request.match_info["subject_id"])
    data = await asyncio.to_thread(_subject_detail_sync, subject_id, tg_id)
    if data is None:
        raise web.HTTPNotFound(text="Предмет не найден")
    sub_page = await _check_subject_subscription(request, subject_id, tg_id)
    if sub_page is not None:
        return sub_page
    # Вознаграждения, рейтинг и кнопка «✨ НАЧАТЬ ОБУЧЕНИЕ ✨» (None — нет Премиума)
    from services import reward_service as _rs
    # В предмете без кнопки обучение начинается само (уже при открытии предмета)
    data["need_start"] = await asyncio.to_thread(_needs_start_sync, subject_id, tg_id)
    data["reward"] = await asyncio.to_thread(_rs.subject_view, tg_id, subject_id)
    data["start_flag"] = request.query.get("start")     # required — пришёл с урока без старта
    # Предмет продаётся отдельно: цена, доступ, что входит — и только потом кнопки покупки
    from services import unit_sales as _us
    data["offer"] = await asyncio.to_thread(_us.subject_offer, subject_id, tg_id)
    data.update(await auth.nav_context(request))
    return aiohttp_jinja2.render_template("learn_sections.html", request, data)


async def learn_section(request: web.Request) -> web.Response:
    """Экран раздела: его уроки и кнопка назад к разделам предмета."""
    tg_id = await auth.get_logged_in_tg_id(request)
    subject_id = int(request.match_info["subject_id"])
    section_id = int(request.match_info["section_id"])
    data = await asyncio.to_thread(_subject_detail_sync, subject_id, tg_id)
    if data is None:
        raise web.HTTPNotFound(text="Предмет не найден")
    sub_page = await _check_subject_subscription(request, subject_id, tg_id)
    if sub_page is not None:
        return sub_page
    item = next((it for it in data["sections"]
                 if it["section"]["id"] == section_id), None)
    if item is None:
        raise web.HTTPFound(f"/learn/{subject_id}")
    # Соседние разделы — чтобы после последнего урока идти дальше, а не назад
    ids = [it["section"]["id"] for it in data["sections"]]
    pos = ids.index(section_id)
    data["section"] = item["section"]
    data["lessons"] = item["lessons"]
    data["section_pos"] = pos + 1
    data["section_count"] = len(ids)
    from services import unit_sales as _us
    data["offer"] = await asyncio.to_thread(_us.subject_offer, subject_id, tg_id)
    data["prev_section"] = data["sections"][pos - 1]["section"] if pos > 0 else None
    data["next_section"] = (data["sections"][pos + 1]["section"]
                            if pos + 1 < len(ids) else None)

    # Покупка раздела: показываем, только если админ включил продажу,
    # раздел ещё не куплен и в нём есть платные уроки без доступа.
    def _section_offer():
        from services import unit_sales as us
        if not tg_id:
            has = False
        else:
            has = us.has_section_access(section_id, tg_id)
        paid_left = any(l.get("needs_purchase") for l in data["lessons"])
        if has or not paid_left or not us.sale_enabled_for_section(section_id):
            return {}
        return {"section_sale": True,
                "section_price": us.section_price(section_id),
                "section_buy_link":
                    f"https://t.me/{config.WEB_BOT_USERNAME}?start=buysec_{section_id}",
                "manager_link": _manager_link_sync(
                    us.manager_text("section", section_id))}
    data.update(await asyncio.to_thread(_section_offer))
    data.update(await auth.nav_context(request))
    return aiohttp_jinja2.render_template("learn_section.html", request, data)


# === Студент: урок ===

def _start_auto_sync(subject_id: int) -> bool:
    """Предмет без кнопки «Начать обучение»: смотрим и на сам предмет, и на оригинал копии."""
    ids = {int(subject_id), int(sc.orig_subject_id(subject_id))}
    row = db.fetchone(f"SELECT 1 FROM subjects WHERE id IN ({','.join('?' * len(ids))}) AND COALESCE(start_auto,0)=1",
                      tuple(ids))
    return row is not None


def _needs_start_sync(subject_id: int, tg_id) -> bool:
    """«✨ Начать обучение» — обязательная точка входа: без неё ученика нет в
    общем рейтинге предмета, поэтому уроки открываются только после неё.
    Касается тех, кому предмет открыт (Премиум или выданный доступ): гостю
    на бесплатном уроке кнопка недоступна, его не трогаем. Копии предмета —
    один рейтинг: нажал в одной из них — открыто везде."""
    if not tg_id or utils.is_site_admin(tg_id):
        return False
    try:
        from services import reward_service as rs, gamification as gm
        user = utils.get_user_by_tg(tg_id)
        if not user:
            return False
        real = rs.real_subject_id(subject_id)
        if not rs.eligible(tg_id, user["id"], real, here=True):
            return False
        group = gm.rating_group(real)
        row = db.fetchone(
            f"SELECT 1 FROM subject_participants WHERE user_id=? AND is_active=1 "
            f"AND subject_id IN ({','.join('?' * len(group))}) LIMIT 1", (user["id"], *group))
        if row is None and _start_auto_sync(subject_id):
            # В предмете кнопка убрана: начинаем обучение за ученика, тем же способом, что и кнопка
            res = rs.start(tg_id, user["id"], subject_id)
            return not res.get("ok")
        return row is None
    except Exception as e:
        logger.warning("проверка «Начать обучение» tg=%s предмет=%s: %s", tg_id, subject_id, e)
        return False


def _lesson_free_sync(raw, lesson: dict, subject: dict) -> bool:
    """Бесплатный урок открытого предмета: без доступа к предмету, без оплаты, на этой платформе."""
    from services import platforms as _pf
    if sc.needs_subject_access(subject) or lesson.get("is_paid") or raw["is_paid"]:
        return False
    return _pf.ok(raw["platforms"] if "platforms" in raw.keys() else "all")


def lesson_open_for_guest_sync(lesson_id: int) -> bool:
    data = _lesson_detail_sync(int(lesson_id), None)
    return bool(data) and data.get("access_state") == "full"


def _lesson_detail_sync(lesson_id: int, tg_id: Optional[int]) -> Optional[dict]:
    """Урок для страницы и для всех его частей (страницы конспекта, задания, видео, тест).
    На адресе витрины (v104) действует её правило: пробный урок открыт всем, остальные — купившим курс."""
    from services import store_service as _store
    if _store.active():
        return _store.lesson_detail(lesson_id, tg_id)
    return _lesson_detail_core(lesson_id, tg_id)


def _guest_full_fill(base: dict, lesson: dict, subject: dict, lesson_id: int) -> dict:
    """Бесплатный урок гостю: конспект, задания, видео и тест без сохранения результата."""
    base.update({"access_state": "full", "guest": True, "free_view": True, "prev_gate": None,
                 "min_read_min": 0, "read_seconds_left": 0, "pass_percent": subject.get("pass_percent") or 0,
                 "lesson_images": _lesson_images_sync(sc.orig_lesson_id(lesson_id))})
    base["test_info"] = None
    if lesson.get("test_id"):
        qc = db.fetchone("SELECT COUNT(*) AS c FROM questions WHERE test_id=?", (lesson["test_id"],))["c"]
        if qc:
            base["test_info"] = {"test_id": lesson["test_id"], "questions_count": qc, "attempts_used": 0,
                                 "attempts_limit": 0, "attempts_left": None, "blocked": False, "guest": True}
    return base


def lesson_guest_full_sync(lesson_id: int) -> Optional[dict]:
    """Витрина: пробный урок гостю целиком, в каком бы режиме ни был предмет на Smart ENT.
    Что урок пробный, решает витрина (store_service.lesson_detail), здесь только сборка страницы."""
    from services import platforms as _pf
    raw = db.fetchone("SELECT * FROM lessons WHERE id=?", (lesson_id,))
    if not raw or raw["status"] != "open":
        return None
    section = db.fetchone("SELECT * FROM sections WHERE id=?", (raw["section_id"],))
    subject = db.fetchone("SELECT * FROM subjects WHERE id=? AND status='active'", (section["subject_id"],)) if section else None
    if not subject:
        return None
    subject = dict(subject)
    subject["mode"] = sc.subject_mode(subject)
    lesson = sc.resolve_lesson(raw)
    lesson["url_id"] = lesson_id
    base = {"lesson": lesson, "section": dict(section), "subject": subject}
    base.update(_paywall_context_sync())
    if not _pf.ok(raw["platforms"] if "platforms" in raw.keys() else "all"):
        base["access_state"] = "wrong_platform"
        base["platform_msg"] = _pf.why(raw["platforms"])
        return base
    return _guest_full_fill(base, lesson, subject, lesson_id)


def _lesson_detail_core(lesson_id: int, tg_id: Optional[int]) -> Optional[dict]:
    raw = db.fetchone("SELECT * FROM lessons WHERE id=?", (lesson_id,))
    if not raw or raw["status"] != "open":
        return None
    section = db.fetchone("SELECT * FROM sections WHERE id=?", (raw["section_id"],))
    if not section:
        return None
    subject = db.fetchone("SELECT * FROM subjects WHERE id=? AND status='active'", (section["subject_id"],))
    if not subject:
        return None
    subject = dict(subject)
    subject["mode"] = sc.subject_mode(subject)
    is_adm = bool(tg_id) and utils.is_site_admin(tg_id)
    from services import lesson_links as _ll, platforms as _pf
    by_link = bool(tg_id) and not is_adm and _ll.link_access(lesson_id, tg_id)
    if sc.hidden_from_catalog(subject) and not is_adm and not by_link:
        if tg_id is None or not _has_subject_access_sync(section["subject_id"], tg_id):
            return None  # приватный урок полностью скрыт от тех, у кого нет доступа
    # Копия-ярлык: обложка своя, содержимое и прогресс — у оригинала
    lesson = sc.resolve_lesson(raw)
    lesson["url_id"] = lesson_id

    base = {"lesson": lesson, "section": dict(section), "subject": subject}
    base.update(_paywall_context_sync())

    if tg_id is None and _lesson_free_sync(raw, lesson, subject):
        # v98: бесплатный урок открытого предмета гость смотрит прямо на сайте:
        # конспект, задания, видео и тест (без сохранения результата). Учёт
        # просмотров и прогресса — только у вошедших, поэтому здесь его нет.
        return _guest_full_fill(base, lesson, subject, lesson_id)

    if tg_id is None:
        # Гостю на сайте вход не нужен: конспект он открывает в Telegram,
        # а бот уже сам решает по его Telegram ID — выдать материал или
        # предложить Премиум. Никаких форм входа и проверок сессии здесь,
        # именно они раньше и роняли страницу в перезагрузки.
        base["access_state"] = "guest"
        base["paid_questions_count"] = (db.fetchone(
            "SELECT COUNT(*) AS c FROM questions WHERE test_id=?",
            (lesson.get("test_id"),)) or {"c": 0})["c"] if lesson.get("test_id") else 0
        return base

    # В режиме «Премиум» предмет открыт всем: бесплатные уроки читаются
    # сразу, а платные упираются в проверку ниже.
    if sc.needs_subject_access(subject) and not is_adm and not by_link \
            and not _has_subject_access_sync(section["subject_id"], tg_id):
        base["access_state"] = "need_subject_access"
        return base

    if not is_adm and not _has_lesson_paid_access_sync(lesson, tg_id):
        qcount = 0
        if lesson["test_id"]:
            qcount = db.fetchone(
                "SELECT COUNT(*) AS c FROM questions WHERE test_id=?", (lesson["test_id"],)
            )["c"]
        base["access_state"] = "need_payment"
        from services import unit_sales as us
        real_l = sc.orig_lesson_id(lesson["id"])
        base["unit_sale"] = us.sale_enabled_for_lesson(real_l)
        base["unit_price"] = us.lesson_price(real_l) if base["unit_sale"] else 0
        base["unit_buy_link"] = (
            f"https://t.me/{config.WEB_BOT_USERNAME}?start=buyles_{real_l}")
        base["paid_questions_count"] = qcount
        return base

    if not is_adm and not by_link and _needs_start_sync(section["subject_id"], tg_id):
        base["access_state"] = "need_start"
        return base

    # Урок открыт только на одной платформе (сайт или мини-приложение): проверка здесь,
    # поэтому и задания, и видео, и тест урока на другой платформе не откроются
    if not is_adm and not _pf.ok(raw["platforms"] if "platforms" in raw.keys() else "all"):
        base["access_state"] = "wrong_platform"
        base["platform_msg"] = _pf.why(raw["platforms"])
        return base

    base["access_state"] = "full"
    # Бесплатный урок: конспект прямо на странице, без перехода в Telegram
    base["free_view"] = _lesson_free_sync(raw, lesson, subject)

    # Просмотр отмечаем на ОРИГИНАЛЕ урока: прогресс, доступ и статистика
    # у копии-витрины общие с ним. Раньше здесь стоял id копии, и урок без
    # теста, прочитанный через витрину, навсегда оставался «не пройденным».
    # Первое открытие — новое учебное действие; повторные только считаются
    # (open_count, last_opened_at): не приносят денег и не сбрасывают пропуски
    from services import study_tracker as _stt_open
    _first_view = _stt_open.mark_lesson_opened(tg_id, lesson["id"])
    # Урок без теста и без зачёта считается пройденным, когда прочитан:
    # начисляем вознаграждение за него при первом открытии.
    if _first_view and not lesson.get("test_id") and not lesson.get("is_zachet"):
        from services import reward_service as _rs
        _rs.on_learning_event(tg_id, None, lesson_id=lesson["id"])
    # Открытие темы — учебное действие. Раньше в приложении оно нигде не
    # отмечалось: lesson_progress пишется один раз за всю жизнь, поэтому
    # «сколько раз открывал тему» посчитать было нечем, а ученик, который
    # читает конспекты в приложении и не сдаёт ДЗ, выглядел бездельником.
    if not is_adm:
        _track_lesson_open_sync(tg_id, lesson["id"])
    # Стоп-урок: засекаем момент первого открытия для отсчёта времени чтения
    if not is_adm:
        db.execute(
            "UPDATE lesson_progress SET read_started_at=? "
            "WHERE user_tg_id=? AND lesson_id=? AND read_started_at IS NULL",
            (datetime.utcnow().isoformat(timespec="seconds"), tg_id, lesson["id"]),
        )

    user = utils.get_user_by_tg(tg_id)
    user_id = user["id"] if user else None

    # 1) Последовательность: предыдущий урок должен быть пройден
    base["prev_gate"] = None
    if not is_adm and user_id:
        gate = _prev_lesson_gate_sync(dict(subject), lesson_id, user_id, tg_id)
        base["prev_gate"] = gate

    # 2) Время чтения до открытия теста
    min_read = (subject["min_read_min"] or 0) if not is_adm else 0
    if min_read:
        _rel = _stop_relief_sync(subject, lesson_id, tg_id)
        if _rel["off"] or _rel["passed"]:
            min_read = 0            # админ снял ограничение с этого ученика
    base["min_read_min"] = min_read
    read_left = 0
    if min_read and lesson["test_id"]:
        row = db.fetchone(
            "SELECT read_started_at FROM lesson_progress WHERE user_tg_id=? AND lesson_id=?",
            (tg_id, lesson_id))
        if row and row["read_started_at"]:
            try:
                started = datetime.fromisoformat(row["read_started_at"])
                elapsed = (datetime.utcnow() - started).total_seconds()
                read_left = max(0, int(min_read * 60 - elapsed))
            except ValueError:
                read_left = min_read * 60
        else:
            read_left = min_read * 60
    base["read_seconds_left"] = read_left
    base["pass_percent"] = (subject["pass_percent"] or 0) if not is_adm else 0

    test_info = None
    if lesson["test_id"]:
        test = db.fetchone("SELECT * FROM tests WHERE id=?", (lesson["test_id"],))
        qcount = db.fetchone(
            "SELECT COUNT(*) AS c FROM questions WHERE test_id=?", (lesson["test_id"],)
        )["c"]
        if test:
            user = utils.get_user_by_tg(tg_id)
            attempts_used = db.fetchone(
                "SELECT COUNT(*) AS c FROM test_attempts "
                "WHERE user_id=? AND test_id=? AND status='finished' "
                "AND COALESCE(publication_id, 0)=0",
                (user["id"], lesson["test_id"]),
            )["c"]
            limit = test["attempts_limit"] or 0
            test_info = {
                "test_id": lesson["test_id"],
                "questions_count": qcount,
                "attempts_used": attempts_used,
                "attempts_limit": limit,
                "attempts_left": (limit - attempts_used) if limit else None,
                "blocked": bool(limit) and attempts_used >= limit,
            }
    base["test_info"] = test_info
    # У копии-ярлыка своего конспекта нет — страницы лежат у оригинала.
    # Иначе ученик, купивший доступ через витрину, не увидел бы кнопку
    # «ОТКРЫТЬ КОНСПЕКТ» и получил бы только тесты и карточки.
    base["lesson_images"] = _lesson_images_sync(sc.orig_lesson_id(lesson_id))
    return base


async def lesson_link(request: web.Request) -> web.Response:
    """Специальная ссылка на урок: /l/<код>. Без входа — сначала вход, потом обратно сюда."""
    code = request.match_info["code"]
    tg_id = await auth.get_logged_in_tg_id(request)
    if tg_id is None:
        from urllib.parse import quote as _q
        raise web.HTTPFound("/login?next=" + _q(f"/l/{code}"))
    from services import lesson_links as _ll
    res = await asyncio.to_thread(_ll.open_link, code, tg_id)
    if res.get("error"):
        ctx = await auth.nav_context(request)
        ctx["link_error"] = res["error"]
        resp = aiohttp_jinja2.render_template("lesson_link_error.html", request, ctx)
        resp.set_status(403)
        return resp
    invalidate_catalog_cache()
    raise web.HTTPFound(f"/learn/lesson/{res['lesson_id']}")


async def learn_lesson(request: web.Request) -> web.Response:
    tg_id = await auth.get_logged_in_tg_id(request)
    lesson_id = int(request.match_info["lesson_id"])
    # Урок-зачёт открывается на своей странице
    is_z = await asyncio.to_thread(
        db.fetchone, "SELECT is_zachet FROM lessons WHERE id=?", (lesson_id,))
    if is_z and is_z["is_zachet"]:
        raise web.HTTPFound(f"/learn/lesson/{lesson_id}/zachet")
    data = await asyncio.to_thread(_lesson_detail_sync, lesson_id, tg_id)
    from services import store_service as _store
    in_store = _store.active()
    if data is None:
        if in_store:
            raise web.HTTPFound("/")
        raise web.HTTPNotFound(text="Урок не найден")
    if in_store and data["access_state"] not in ("full", "wrong_platform"):
        # Витрина: закрытый урок — на страницу курса, к кнопке покупки
        raise web.HTTPFound(f"/course/{data.get('store_course_id') or data['subject']['id']}?locked={lesson_id}#buy")
    if data["access_state"] == "need_start":
        # Сначала «Начать обучение» на странице предмета — там же и подсказка
        raise web.HTTPFound(f"/learn/{data['subject']['id']}?start=required#start")
    if not in_store:            # на витрине нет Telegram — и обязательной подписки на каналы тоже
        sub_page = await _check_subject_subscription(
            request, data["subject"]["id"], tg_id)
        if sub_page is not None:
            return sub_page
    data.update(await auth.nav_context(request))
    data["error"] = request.query.get("error")
    _raw_l = data.get("lesson") or {}
    if in_store:
        # «Поделиться уроком» ведёт на Smart ENT — на витрине кнопки нет; внизу урока — курс и его цена
        data["store_course"] = await asyncio.to_thread(_store.course_info, data.get("store_course_id") or data["subject"]["id"])
    elif _raw_l.get("share_enabled") is None or _raw_l.get("share_enabled"):
        data["share_lesson"] = {"id": lesson_id, "title": _raw_l.get("title") or "", "free": bool(data.get("free_view"))}
    if data["access_state"] in ("need_payment", "need_subject_access"):
        from services import unit_sales as _us
        data["offer"] = await asyncio.to_thread(_us.subject_offer, data["subject"]["id"], tg_id)
    if data["access_state"] == "full":
        data["watermark_svg"] = await asyncio.to_thread(_watermark_svg_sync, tg_id) if tg_id else ""
        if (data["lesson"].get("video_url") or "").startswith("/uploads/videos/"):
            from webapp import lesson_materials_web as _lm
            data["video_src"] = f"/learn/lesson/{lesson_id}/video?t={_lm.video_token(lesson_id, tg_id or 0)}"
        if data.get("free_view"):
            data["conspect_html"] = _conspect_html(data["lesson"].get("content_html") or "")
            data["conspect_pages"] = [f"/learn/lesson/{lesson_id}/page/{im['id']}" for im in data.get("lesson_images") or []]

        def _blocks():
            # Содержимое урока на сайте: текст, интерактивы, картинки, видео — по порядку.
            # Ошибка здесь не должна ломать урок.
            try:
                from services import lesson_blocks as _lb
                return _lb.student_blocks(sc.orig_lesson_id(lesson_id), utils.is_site_admin(tg_id), tg_id)
            except Exception as e:
                logger.warning("блоки урока %s: %s", lesson_id, e)
                return []
        data["blocks"] = await asyncio.to_thread(_blocks)
        data["blocks_lesson_id"] = sc.orig_lesson_id(lesson_id)
        # Рабочая тетрадь показывается только тем, у кого открыт урок
        from services import workbook_service as _wb

        def _wb_info():
            info = _wb.get(lesson_id)
            if info:
                info["size_label"] = _wb.size_label(info.get("size") or 0)
            return info

        data["workbook"] = await asyncio.to_thread(_wb_info) if tg_id else None
        if data["workbook"]:
            # Ссылка с подписью: Telegram скачивает файл сам, без cookies сайта
            from services import workbook_mark_service as _wm
            data["workbook"]["download_url"] = (
                data["workbook"]["url"] + "?t=" + _wm.make_token(lesson_id, tg_id))
            data["workbook"]["personal_name"] = _wm.personal_name(
                data["workbook"]["name"], tg_id)
    return aiohttp_jinja2.render_template("learn_lesson.html", request, data)


def _conspect_html(content: str):
    """Конспект урока на странице. Его пишет админ: HTML как есть, обычный текст — с переносами строк."""
    from markupsafe import Markup, escape
    content = (content or "").strip()
    if not content:
        return ""
    if "<" in content and ">" in content:
        return Markup(content)
    return Markup("<p>" + "</p><p>".join(str(escape(p)).replace("\n", "<br>") for p in content.split("\n\n")) + "</p>")


async def lesson_page_image(request: web.Request) -> web.Response:
    """Страница конспекта на сайте: тем, кому открыт урок (на бесплатном уроке — и гостю)."""
    lesson_id = int(request.match_info["lesson_id"])
    image_id = int(request.match_info["image_id"])
    tg_id = await auth.get_logged_in_tg_id(request)
    from webapp import interactive_web as _iw
    if not (tg_id and utils.is_site_admin(tg_id)) and not await asyncio.to_thread(_iw._lesson_open_sync, tg_id, lesson_id):
        raise web.HTTPForbidden(text="Нет доступа к уроку")
    row = await asyncio.to_thread(db.fetchone, "SELECT * FROM lesson_images WHERE id=? AND lesson_id=?",
                                  (image_id, sc.orig_lesson_id(lesson_id)))
    if not row:
        raise web.HTTPNotFound()
    headers = {"Cache-Control": "private, max-age=600", "X-Content-Type-Options": "nosniff"}
    path = (row["image_path"] or "").strip()
    if (row["storage"] or "disk") == "disk" and path:
        p = _lessons_image_dir() / path.rsplit("/", 1)[-1]
        if not p.exists():
            raise web.HTTPNotFound()
        return web.FileResponse(p, headers=headers)
    if not row["file_id"]:
        raise web.HTTPNotFound()
    cache = _tg_cache_dir() / f"{row['file_unique_id'] or image_id}.bin"
    if not cache.exists():
        from aiogram import Bot
        bot = Bot(token=config.BOT_TOKEN)
        try:
            buf = await bot.download(row["file_id"])
            await asyncio.to_thread(cache.write_bytes, buf.read())
        except Exception as e:
            logger.warning("страница конспекта %s: %s", image_id, e)
            raise web.HTTPNotFound()
        finally:
            try:
                await bot.session.close()
            except Exception:
                pass
    return web.FileResponse(cache, headers={**headers, "Content-Type": "image/jpeg"})


# === Гость: тест бесплатного урока без входа ===

def _guest_test_sync(lesson_id: int) -> Optional[dict]:
    """Тест бесплатного урока для гостя: те же вопросы, проверка на сервере, без сохранения."""
    if not lesson_open_for_guest_sync(lesson_id):
        return None
    raw = db.fetchone("SELECT * FROM lessons WHERE id=?", (lesson_id,))
    lesson = sc.resolve_lesson(raw)
    test = db.fetchone("SELECT * FROM tests WHERE id=?", (lesson.get("test_id"),)) if lesson.get("test_id") else None
    if not test:
        return None
    from services import platforms as _pf
    if not _pf.ok(test["web_platforms"] if "web_platforms" in test.keys() else "all"):
        return None
    q_ids = [r["id"] for r in db.fetchall("SELECT id FROM questions WHERE test_id=? ORDER BY order_num, id", (test["id"],))]
    if test["shuffle_questions"]:
        random.shuffle(q_ids)
    order = {}
    if test["shuffle_options"]:
        for qid in q_ids:
            ids = [o["id"] for o in db.fetchall("SELECT id FROM question_options WHERE question_id=? ORDER BY order_num, id", (qid,))]
            random.shuffle(ids)
            order[str(qid)] = ids
    lesson["url_id"] = lesson_id
    return {"attempt_id": 0, "guest_mode": True, "lesson": lesson, "questions": _build_questions_out(q_ids, order),
            "time_per_question": test["time_per_question"] or 0, "answered": {}, "resume": False,
            "instruction": (test["instruction"] if "instruction" in test.keys() else "") or ""}


def _guest_answer_sync(lesson_id: int, question_id: int, option_ids, answer) -> dict:
    """Проверить ответ гостя. Ничего не записывается: ни попытки, ни статистики."""
    from services import answer_check as _ac
    from services import typed_answers as _ta
    if not lesson_open_for_guest_sync(lesson_id):
        return {"error": "forbidden"}
    lesson = sc.resolve_lesson(db.fetchone("SELECT * FROM lessons WHERE id=?", (lesson_id,)))
    q = db.fetchone("SELECT * FROM questions WHERE id=?", (int(question_id),))
    if not q or q["test_id"] != lesson.get("test_id"):
        return {"error": "bad_question"}
    q = dict(q)
    test = dict(db.fetchone("SELECT * FROM tests WHERE id=?", (q["test_id"],)))
    show = bool(test.get("show_correct"))
    if _ta.question_kind(q) in _ta.TYPED_TYPES:
        parsed, empty = _ta.parse_answer(q, answer)
        ok = (not empty) and _ta.is_correct(q, parsed)
        res = {"skipped": bool(empty), "correct_view": _ta.correct_view(q) if show else None}
    else:
        chosen = _ac.belongs_to_question(q["id"], option_ids or [])
        ok = bool(chosen) and _ac.is_answer_correct(q["id"], chosen)
        right = _ac.correct_option_ids(q["id"])
        res = {"skipped": not chosen, "correct_option_ids": right if show else None,
               "correct_option_id": (right[0] if right else None) if show else None}
    res["correct"] = ok if show else None
    # Итог в конце теста — только если тест его показывает
    res["counted"] = ok if bool(test.get("show_results", 1)) else None
    if bool(test.get("show_explanation")) and (q.get("explanation") or "").strip():
        res["explanation"] = q["explanation"].strip()
    return res


async def guest_test_answer(request: web.Request) -> web.Response:
    lesson_id = int(request.match_info["lesson_id"])
    try:
        body = await request.json()
        qid = int(body["question_id"])
    except Exception:
        raise web.HTTPBadRequest(text="bad_request")
    res = await asyncio.to_thread(_guest_answer_sync, lesson_id, qid, body.get("option_ids"), body.get("answer"))
    return web.json_response(res, status=403 if res.get("error") == "forbidden" else 200)


# === Студент: прохождение теста ===

def _build_questions_out(q_ids: list, options_order: dict) -> list:
    """Собирает вопросы с вариантами в зафиксированном для попытки порядке.
    Битые вопросы (удалён, нет текста, нет вариантов) пропускаются.
    Вопросы ввода, сопоставления и последовательности описываются без
    правильных ответов: их проверяет сервер."""
    from services import typed_answers as _ta
    out = []
    for qid in q_ids:
        q = db.fetchone("SELECT id, text, web_image_path, q_type, payload FROM questions WHERE id=?", (qid,))
        if not q or not (q["text"] or "").strip():
            logger.warning("Пропущен битый вопрос id=%s (нет текста/удалён)", qid)
            continue
        kind = _ta.question_kind(dict(q))
        if kind in _ta.TYPED_TYPES:
            _p, err = _ta.clean_payload(kind, _ta.load_payload(dict(q)))
            if err:
                logger.warning("Пропущен вопрос id=%s: %s", qid, err)
                continue
            out.append(_ta.client_question(dict(q), options_order.get(str(qid))))
            continue
        opts = db.fetchall(
            "SELECT id, text, image_path FROM question_options WHERE question_id=? ORDER BY order_num, id",
            (qid,),
        )
        opts = [dict(o) for o in opts]
        order = options_order.get(str(qid))
        if order:
            by_id = {o["id"]: o for o in opts}
            opts = [by_id[i] for i in order if i in by_id]
        if len(opts) < 2:
            logger.warning("Пропущен вопрос id=%s: вариантов меньше двух", qid)
            continue
        out.append({
            "id": q["id"], "text": q["text"], "web_image_path": q["web_image_path"],
            "options": opts,
        })
    return out


def _answered_map_sync(attempt_id: int, show_correct: bool, explain: bool = False) -> dict:
    """Уже данные ответы попытки — чтобы продолжить тест с того же места.
    Общая для теста урока и теста по избранным вопросам. explain — добавить
    пояснения к вопросам (тесты конструктора и попытки по ссылке)."""
    from services import answer_check as _ac
    from services import typed_answers as _ta
    answered_rows = db.fetchall(
        "SELECT aa.question_id, aa.selected_option_id, aa.selected_option_ids, aa.is_correct, aa.skipped, "
        "aa.answer_json, q.q_type, q.payload, q.explanation "
        "FROM attempt_answers aa LEFT JOIN questions q ON q.id = aa.question_id WHERE aa.attempt_id=?",
        (attempt_id,),
    )
    answered = {}
    for r in answered_rows:
        if _ta.is_typed(r["q_type"]):
            try:
                given = json.loads(r["answer_json"]) if r["answer_json"] else None
            except (ValueError, TypeError):
                given = None
            entry = {
                "answer": given,
                "correct": bool(r["is_correct"]) if show_correct else None,
                "skipped": bool(r["skipped"]),
                "correct_view": _ta.correct_view({"q_type": r["q_type"], "payload": r["payload"]})
                                if show_correct else None,
            }
            if explain and (r["explanation"] or "").strip():
                entry["explanation"] = r["explanation"]
            answered[str(r["question_id"])] = entry
            continue
        # У старых ответов набора нет — берём одиночный вариант
        picked = _ac.load(r["selected_option_ids"]) or (
            [r["selected_option_id"]] if r["selected_option_id"] else [])
        entry = {
            "selected_option_id": r["selected_option_id"],
            "selected_option_ids": picked,
            "correct": bool(r["is_correct"]) if show_correct else None,
            "skipped": bool(r["skipped"]),
            "correct_option_id": None,
            "correct_option_ids": None,
        }
        if show_correct:
            right = _ac.correct_option_ids(r["question_id"])
            entry["correct_option_ids"] = right
            entry["correct_option_id"] = right[0] if right else None
        if explain and (r["explanation"] or "").strip():
            entry["explanation"] = r["explanation"]
        answered[str(r["question_id"])] = entry
    return answered


def _start_attempt_sync(lesson_id: int, tg_id: int, restart: bool = False) -> Optional[dict]:
    raw = db.fetchone("SELECT * FROM lessons WHERE id=?", (lesson_id,))
    if not raw:
        return None
    # Копия-ярлык: тест, прогресс и попытки — на оригинале
    lesson = sc.resolve_lesson(raw)
    if not lesson.get("test_id"):
        return None
    section = db.fetchone("SELECT * FROM sections WHERE id=?", (raw["section_id"],))
    from services import lesson_links as _ll, platforms as _pf
    by_link = _ll.link_access(lesson_id, tg_id)
    if not section or not (by_link or _subject_gate_ok_sync(section["subject_id"], tg_id)):
        return None
    if raw["is_paid"] and not utils.is_site_admin(tg_id) \
            and not _has_lesson_paid_access_sync(lesson, tg_id):
        return None
    if not by_link and _needs_start_sync(section["subject_id"], tg_id):
        return {"need_start": True, "subject_id": section["subject_id"]}
    _t = db.fetchone("SELECT web_platforms FROM tests WHERE id=?", (lesson["test_id"],))
    if not utils.is_site_admin(tg_id) and (not _pf.ok(raw["platforms"]) or not _pf.ok(_t["web_platforms"] if _t else "all")):
        return {"wrong_platform": True, "message": _pf.why(raw["platforms"]) or _pf.why(_t["web_platforms"])}
    lesson_id = lesson["id"]

    user = utils.get_user_by_tg(tg_id)
    user_id = user["id"]
    test_id = lesson["test_id"]
    test = db.fetchone("SELECT * FROM tests WHERE id=?", (test_id,))
    if not test:
        return None

    # === Стоп-урок: серверная защита (нельзя обойти с фронта) ===
    subject = db.fetchone("SELECT * FROM subjects WHERE id=?", (section["subject_id"],))
    is_adm = utils.is_site_admin(tg_id)
    if subject and not is_adm:
        # a) последовательность: предыдущий урок должен быть пройден
        gate = _prev_lesson_gate_sync(dict(subject), lesson_id, user_id, tg_id)
        if gate:
            return {"gate_prev": gate}
        # b) минимальное время чтения — тоже часть платного обучения
        min_read = subject["min_read_min"] or 0
        if min_read:
            _rel = _stop_relief_sync(dict(subject), lesson_id, tg_id)
            if _rel["off"] or _rel["passed"]:
                min_read = 0        # послабление от админа
        if min_read and (_has_subject_access_sync(subject["id"], tg_id)
                         or _is_premium_tg_sync(tg_id)):
            row = db.fetchone(
                "SELECT read_started_at FROM lesson_progress WHERE user_tg_id=? AND lesson_id=?",
                (tg_id, lesson_id))
            started_at = row["read_started_at"] if row else None
            elapsed = -1
            if started_at:
                try:
                    elapsed = (datetime.utcnow() - datetime.fromisoformat(started_at)).total_seconds()
                except ValueError:
                    elapsed = min_read * 60
            if elapsed < min_read * 60:
                left = max(0, int(min_read * 60 - max(0, elapsed)))
                return {"gate_read": {"min_read_min": min_read, "seconds_left": left}}

    # === Автосохранение: незавершённая попытка ===
    # status='idle' — уборка брошенных попыток (services/stats_service.py)
    # пометила её «примолкшей» из-за долгой тишины, чтобы не портить живую
    # статистику. Это НЕ то же самое, что явный отказ от теста (status
    # 'aborted' — только когда человек сам нажал «Начать заново»): ученик мог
    # просто закрыть приложение и вернуться на следующий день, и его прогресс
    # должен вернуться как ни в чём не бывало.
    existing = db.fetchone(
        "SELECT * FROM test_attempts WHERE user_id=? AND test_id=? "
        "AND status IN ('in_progress', 'idle') "
        "AND COALESCE(publication_id, 0)=0 "      # подборки из канала — отдельно
        "ORDER BY id DESC LIMIT 1",
        (user_id, test_id),
    )
    if existing and existing["status"] == "idle" and not restart:
        db.execute("UPDATE test_attempts SET status='in_progress' WHERE id=?",
                   (existing["id"],))
        existing = dict(existing)
        existing["status"] = "in_progress"
    if existing and restart:
        db.execute(
            "UPDATE test_attempts SET status='aborted', end_time=? WHERE id=?",
            (datetime.utcnow().isoformat(timespec="seconds"), existing["id"]),
        )
        existing = None

    if existing:
        # Продолжаем с того же места: тот же порядок вопросов и вариантов
        try:
            q_ids = json.loads(existing["question_order"] or "[]")
        except (ValueError, TypeError):
            q_ids = []
        try:
            options_order = json.loads(existing["options_order"] or "{}")
        except (ValueError, TypeError):
            options_order = {}
        questions_out = _build_questions_out(q_ids, options_order)
        show_correct = bool(test["show_correct"])
        answered = _answered_map_sync(existing["id"], show_correct)
        return {
            "attempt_id": existing["id"],
            "lesson": dict(lesson),
            "questions": questions_out,
            "time_per_question": test["time_per_question"] or 0,
            "show_correct": show_correct,
            "resume": True,
            "answered": answered,
        }

    # Переключатель «Разрешить прохождение на сайте»: выключен явно — новые
    # попытки на сайте не создаём (начатую попытку продолжить можно, она выше).
    if test["allow_web"] is not None and not test["allow_web"]:
        return {"web_disabled": True}

    limit = test["attempts_limit"] or 0
    if limit:
        used = db.fetchone(
            "SELECT COUNT(*) AS c FROM test_attempts "
            "WHERE user_id=? AND test_id=? AND status='finished' "
            "AND COALESCE(publication_id, 0)=0",
            (user_id, test_id),
        )["c"]
        if used >= limit:
            return {"blocked": True}

    questions = db.fetchall(
        "SELECT id, text, web_image_path FROM questions WHERE test_id=? ORDER BY order_num, id",
        (test_id,),
    )
    questions = [dict(q) for q in questions]
    if test["shuffle_questions"]:
        random.shuffle(questions)
    q_ids = [q["id"] for q in questions]

    # Порядок вариантов фиксируем в попытке — при продолжении не перемешается заново
    options_order = {}
    if test["shuffle_options"]:
        for qid in q_ids:
            opts = db.fetchall(
                "SELECT id FROM question_options WHERE question_id=? ORDER BY order_num, id",
                (qid,))
            ids = [o["id"] for o in opts]
            random.shuffle(ids)
            options_order[str(qid)] = ids

    db.execute(
        "INSERT INTO test_attempts (user_id, test_id, question_order, options_order, "
        "status, is_counted) VALUES (?, ?, ?, ?, 'in_progress', 1)",
        (user_id, test_id, json.dumps(q_ids), json.dumps(options_order)),
    )
    attempt_id = db.fetchone("SELECT last_insert_rowid() AS id")["id"]
    _track_study_sync(tg_id, "hw_start", test_id=test_id, lesson_id=lesson_id)

    questions_out = _build_questions_out(q_ids, options_order)

    return {
        "attempt_id": attempt_id,
        "lesson": dict(lesson),
        "questions": questions_out,
        "time_per_question": test["time_per_question"] or 0,
        "show_correct": bool(test["show_correct"]),
        "resume": False,
        "answered": {},
    }


async def learn_test_start(request: web.Request) -> web.Response:
    lesson_id = int(request.match_info["lesson_id"])
    # store_guest — витрина: пробный урок у того, кто курс не купил, проходится как у гостя
    if request.get("store_guest") or await auth.get_logged_in_tg_id(request) is None:
        # Гость: тест бесплатного урока без входа (результат не сохраняется)
        data = await asyncio.to_thread(_guest_test_sync, lesson_id)
        if data is None:
            raise web.HTTPFound("/login?next=" + f"/learn/lesson/{lesson_id}/test")
        data.update(await auth.nav_context(request))
        data["questions_json"] = json.dumps(data["questions"], ensure_ascii=False)
        data["answered_json"] = "{}"
        data["is_resume"] = False
        data["watermark_svg"] = ""
        data["has_note"] = False
        return aiohttp_jinja2.render_template("learn_test.html", request, data)
    tg_id = await _require_login(request)
    restart = request.query.get("restart") == "1"
    data = await asyncio.to_thread(_start_attempt_sync, lesson_id, tg_id, restart)
    if data is None:
        raise web.HTTPNotFound(text="Тест не найден или нет доступа")
    if data.get("need_start"):
        raise web.HTTPFound(f"/learn/{data['subject_id']}?start=required#start")
    if data.get("blocked"):
        raise web.HTTPFound(f"/learn/lesson/{lesson_id}?error=attempts_exceeded")
    if data.get("web_disabled"):
        raise web.HTTPFound(f"/learn/lesson/{lesson_id}?error=web_disabled")
    if data.get("wrong_platform"):
        raise web.HTTPFound(f"/learn/lesson/{lesson_id}?error=wrong_platform")
    # Стоп-урок: не пущён из-за времени чтения или незавершённого предыдущего урока
    if data.get("gate_read"):
        raise web.HTTPFound(f"/learn/lesson/{lesson_id}?error=need_read")
    if data.get("gate_prev"):
        raise web.HTTPFound(f"/learn/lesson/{lesson_id}?error=need_prev")
    data.update(await auth.nav_context(request))
    data["questions_json"] = json.dumps(data["questions"], ensure_ascii=False)
    data["answered_json"] = json.dumps(data.get("answered") or {}, ensure_ascii=False)
    data["is_resume"] = bool(data.get("resume"))
    data["watermark_svg"] = await asyncio.to_thread(_watermark_svg_sync, tg_id)

    def _note_present():
        les = data.get("lesson") or {}
        real = sc.orig_lesson_id(les.get("id") or lesson_id)
        if (db.fetchone("SELECT COUNT(*) AS c FROM lesson_images WHERE lesson_id=?",
                        (real,)) or {"c": 0})["c"]:
            return True
        row = db.fetchone("SELECT content_html FROM lessons WHERE id=?", (real,))
        return bool(row and (row["content_html"] or "").strip())

    data["has_note"] = await asyncio.to_thread(_note_present)
    if isinstance(data.get("lesson"), dict):
        data["lesson"].setdefault("url_id", lesson_id)
    return aiohttp_jinja2.render_template("learn_test.html", request, data)


def _answer_choice_sync(attempt_id: int, tg_id: int, question_id: int,
                        option_id: Optional[int], option_ids=None) -> dict:
    """Ответ на вопрос с вариантами. Ученик мог отметить один вариант или несколько —
    для системы это одно и то же, она сравнивает набор целиком."""
    from services import answer_check as _ac
    attempt = db.fetchone("SELECT * FROM test_attempts WHERE id=?", (attempt_id,))
    if not attempt:
        return {"error": "attempt_not_found"}
    user = utils.get_user_by_tg(tg_id)
    if not user or attempt["user_id"] != user["id"]:
        return {"error": "forbidden"}
    # Ответы принимаем только у незавершённой попытки: иначе после подсчёта
    # результата можно было дослать ответы и поднять себе процент.
    if attempt["status"] not in ("in_progress", "idle"):
        return {"error": "attempt_finished"}

    test = db.fetchone("SELECT show_correct FROM tests WHERE id=?", (attempt["test_id"],))
    show_correct = bool(test["show_correct"]) if test else True

    def _correct_opt_id():
        ids = _ac.correct_option_ids(question_id)
        return ids[0] if ids else None

    def _correct_opt_ids():
        return _ac.correct_option_ids(question_id)

    # === Идемпотентность: повторная отправка того же ответа (ретрай сети,
    # двойной клик) НЕ должна второй раз менять счётчики — возвращаем прежний
    # результат как ни в чём не бывало.
    existing = db.fetchone(
        "SELECT selected_option_id, is_correct, skipped FROM attempt_answers "
        "WHERE attempt_id=? AND question_id=?",
        (attempt_id, question_id),
    )
    if existing:
        return {
            "correct": (bool(existing["is_correct"]) if not existing["skipped"] else False)
                       if show_correct else None,
            "correct_option_id": _correct_opt_id() if show_correct else None,
            "correct_option_ids": _correct_opt_ids() if show_correct else None,
            "skipped": bool(existing["skipped"]),
            "duplicate": True,
        }

    # Что именно отметил ученик. Чужие варианты отсекаем: список приходит
    # от клиента, и подставленный id из другого вопроса не должен пройти.
    chosen = _ac.belongs_to_question(question_id, option_ids
                                     if option_ids is not None else option_id)

    if not chosen:
        # Вышло время (таймер) или ничего не отмечено — засчитываем как пропуск
        try:
            db.execute(
                "INSERT INTO attempt_answers (attempt_id, question_id, selected_option_id, is_correct, skipped) "
                "VALUES (?, ?, NULL, 0, 1)",
                (attempt_id, question_id),
            )
        except Exception:
            return {"correct": False if show_correct else None,
                    "correct_option_id": _correct_opt_id() if show_correct else None,
                    "correct_option_ids": _correct_opt_ids() if show_correct else None,
                    "skipped": True, "duplicate": True}
        db.execute("UPDATE test_attempts SET skipped_answers = skipped_answers + 1 WHERE id=?",
                    (attempt_id,))
        return {
            "correct": False if show_correct else None,
            "correct_option_id": _correct_opt_id() if show_correct else None,
            "correct_option_ids": _correct_opt_ids() if show_correct else None,
            "skipped": True,
        }

    # Засчитываем, только если набор совпал полностью: все правильные и ни
    # одного лишнего. Часть правильных ответов — это ошибка.
    is_correct = _ac.is_answer_correct(question_id, chosen)

    try:
        db.execute(
            "INSERT INTO attempt_answers (attempt_id, question_id, selected_option_id, "
            "selected_option_ids, is_correct) VALUES (?, ?, ?, ?, ?)",
            (attempt_id, question_id, chosen[0], _ac.dump(chosen),
             1 if is_correct else 0),
        )
    except Exception:
        # Гонка: параллельный запрос успел первым — счётчики уже учтены им
        return {"correct": is_correct if show_correct else None,
                "correct_option_id": _correct_opt_id() if show_correct else None,
                "correct_option_ids": _correct_opt_ids() if show_correct else None,
                "duplicate": True}

    if is_correct:
        db.execute("UPDATE test_attempts SET correct_answers = correct_answers + 1 WHERE id=?",
                    (attempt_id,))
    else:
        db.execute("UPDATE test_attempts SET wrong_answers = wrong_answers + 1 WHERE id=?",
                    (attempt_id,))

    return {
        "correct": is_correct if show_correct else None,
        "correct_option_id": _correct_opt_id() if show_correct else None,
        "correct_option_ids": _correct_opt_ids() if show_correct else None,
    }


def _explain_flag(attempt: dict, test: dict) -> bool:
    """Показывать ли пояснения после ответа: в тестах конструктора и в попытках
    по ссылке. Тесты уроков ведут себя как раньше."""
    return (attempt.get("via") or "") in ("link", "preview") or (test.get("source") or "") == "builder"


def _answer_typed_sync(attempt: dict, test: dict, q: dict, answer, late: bool, explain: bool) -> dict:
    """Ответ на вопрос ввода, сопоставления или последовательности."""
    from services import typed_answers as _ta
    attempt_id, qid = attempt["id"], q["id"]
    show_correct = bool(test.get("show_correct"))
    view = _ta.correct_view(q) if show_correct else None
    extra = {}
    if explain and bool(test.get("show_explanation")) and (q.get("explanation") or "").strip():
        extra["explanation"] = q["explanation"]

    existing = db.fetchone(
        "SELECT is_correct, skipped FROM attempt_answers WHERE attempt_id=? AND question_id=?",
        (attempt_id, qid))
    if existing:
        res = {"correct": (bool(existing["is_correct"]) if not existing["skipped"] else False)
                          if show_correct else None,
               "skipped": bool(existing["skipped"]), "correct_view": view, "duplicate": True}
        res.update(extra)
        return res

    parsed, empty = _ta.parse_answer(q, answer)
    if late or empty:
        try:
            db.execute(
                "INSERT INTO attempt_answers (attempt_id, question_id, selected_option_id, is_correct, skipped) "
                "VALUES (?, ?, NULL, 0, 1)", (attempt_id, qid))
        except Exception:
            return {"correct": False if show_correct else None, "skipped": True,
                    "correct_view": view, "duplicate": True, **extra}
        db.execute("UPDATE test_attempts SET skipped_answers = skipped_answers + 1 WHERE id=?", (attempt_id,))
        return {"correct": False if show_correct else None, "skipped": True,
                "correct_view": view, **extra}

    ok = _ta.is_correct(q, parsed)
    try:
        db.execute(
            "INSERT INTO attempt_answers (attempt_id, question_id, selected_option_id, is_correct, answer_json) "
            "VALUES (?, ?, NULL, ?, ?)",
            (attempt_id, qid, 1 if ok else 0, json.dumps(parsed, ensure_ascii=False)))
    except Exception:
        return {"correct": ok if show_correct else None, "correct_view": view, "duplicate": True, **extra}
    column = "correct_answers" if ok else "wrong_answers"
    db.execute(f"UPDATE test_attempts SET {column} = {column} + 1 WHERE id=?", (attempt_id,))
    return {"correct": ok if show_correct else None, "correct_view": view, **extra}


def _answer_sync(attempt_id: int, tg_id: int, question_id: int,
                 option_id: Optional[int], option_ids=None, answer=None, lease=None) -> dict:
    """Ответ на вопрос любого типа. Проверка и подсчёт только на сервере.

    Для попыток по ссылке (и предпросмотра) дополнительно: ответ принимает только
    самая свежая вкладка (lease), ответ после дедлайна вопроса считается пропуском,
    а после общего времени ответы не принимаются."""
    from services import typed_answers as _ta
    from services import web_tests as _wt
    attempt = db.fetchone("SELECT * FROM test_attempts WHERE id=?", (attempt_id,))
    if not attempt:
        return {"error": "attempt_not_found"}
    user = utils.get_user_by_tg(tg_id)
    if not user or attempt["user_id"] != user["id"]:
        return {"error": "forbidden"}
    attempt = dict(attempt)
    if attempt["status"] not in ("in_progress", "idle"):
        return {"error": "attempt_finished"}
    if not _wt.lease_ok(attempt, lease):
        return {"error": "lease_lost"}
    test = dict(db.fetchone("SELECT * FROM tests WHERE id=?", (attempt["test_id"],)) or {})
    from services import platforms as _pf
    if not utils.is_site_admin(tg_id) and not _pf.ok(test.get("web_platforms")):
        return {"error": "forbidden"}            # тест открыт только на другой платформе
    q = db.fetchone("SELECT * FROM questions WHERE id=?", (question_id,))
    q = dict(q) if q else None
    kind = _ta.question_kind(q) if q else ""
    via = (attempt.get("via") or "")
    if via in ("link", "preview"):
        try:
            in_attempt = question_id in json.loads(attempt["question_order"] or "[]")
        except (ValueError, TypeError):
            in_attempt = False
        if not in_attempt:
            return {"error": "bad_question"}
        if _wt.overall_over(attempt):
            return {"error": "time_over"}
    elif kind in _ta.TYPED_TYPES and q and q.get("test_id") != attempt["test_id"]:
        return {"error": "bad_question"}
    late = _wt.answer_is_late(attempt, test, question_id)
    explain = _explain_flag(attempt, test)

    if kind in _ta.TYPED_TYPES:
        return _answer_typed_sync(attempt, test, q, answer, late, explain)

    if late:                      # время на вопрос вышло: засчитываем пропуск
        option_id, option_ids = None, []
    res = _answer_choice_sync(attempt_id, tg_id, question_id, option_id, option_ids)
    if explain and isinstance(res, dict) and "error" not in res and bool(test.get("show_explanation")):
        text = (q.get("explanation") or "").strip() if q else ""
        if text:
            res["explanation"] = text
    return res


async def learn_test_answer(request: web.Request) -> web.Response:
    tg_id = await _require_login(request)
    attempt_id = int(request.match_info["attempt_id"])
    body = await request.json()
    if not isinstance(body, dict):
        raise web.HTTPBadRequest(text="bad_request")
    question_id = int(body["question_id"])
    option_id = body.get("option_id")
    option_id = int(option_id) if option_id is not None else None
    # Новый фронт присылает набор отмеченных вариантов; старый — один вариант.
    # Понимаем оба, чтобы вкладка, открытая до обновления, продолжала работать.
    option_ids = body.get("option_ids")
    result = await asyncio.to_thread(_answer_sync, attempt_id, tg_id, question_id,
                                     option_id, option_ids, body.get("answer"),
                                     request.headers.get("X-Lease"))
    status = {"lease_lost": 409, "forbidden": 403, "attempt_not_found": 404}.get(result.get("error"), 200)
    return web.json_response(result, status=status)


# Через сколько минут повторное открытие той же темы считается новым заходом.
# Обновление страницы и переходы назад-вперёд новых событий не создают.
LESSON_OPEN_GAP_MINUTES = 10


def _track_lesson_open_sync(tg_id: int, lesson_id: int) -> None:
    """Отметить открытие темы. Это НЕ прохождение урока — отдельная метрика."""
    if not tg_id or not lesson_id:
        return
    try:
        from services import study_tracker as _stt
        recent = db.fetchone(
            "SELECT id FROM study_events WHERE tg_id=? AND lesson_id=? AND event=? "
            "AND datetime(created_at) > datetime('now', ?) LIMIT 1",
            (tg_id, lesson_id, _stt.NOTE_OPEN, f"-{LESSON_OPEN_GAP_MINUTES} minutes"))
        if recent:
            return
        _stt.track(tg_id, _stt.NOTE_OPEN, lesson_id=lesson_id)
    except Exception:
        pass


def _track_study_sync(tg_id: int, event: str, test_id=None, lesson_id=None) -> None:
    """Отметить учебное действие. Урок вычисляем по тесту, если он не передан."""
    try:
        from services import study_tracker as _stt
        if lesson_id is None and test_id:
            row = db.fetchone("SELECT id FROM lessons WHERE test_id=? LIMIT 1",
                              (test_id,))
            lesson_id = row["id"] if row else None
        _stt.track(tg_id, event, lesson_id=lesson_id, test_id=test_id)
    except Exception:
        pass


def _builder_scoring_sync(attempt: dict) -> dict:
    """Итог попытки с баллами: неотвеченные вопросы считаются пропущенными,
    балл за вопрос берётся из questions.score. Считает только сервер."""
    from services import typed_answers as _ta
    try:
        qids = json.loads(attempt["question_order"] or "[]")
    except (ValueError, TypeError):
        qids = []
    rows = {r["question_id"]: r for r in db.fetchall(
        "SELECT question_id, is_correct, skipped FROM attempt_answers WHERE attempt_id=?", (attempt["id"],))}
    for qid in qids:
        if qid not in rows:
            try:
                db.execute("INSERT INTO attempt_answers (attempt_id, question_id, selected_option_id, is_correct, skipped) "
                           "VALUES (?, ?, NULL, 0, 1)", (attempt["id"], qid))
            except Exception:
                pass
    pts = {r["id"]: _ta.points_of(dict(r)) for r in db.fetchall(
        f"SELECT id, score FROM questions WHERE id IN ({','.join('?' * len(qids))})", tuple(qids))} if qids else {}
    answers = db.fetchall("SELECT question_id, is_correct, skipped FROM attempt_answers WHERE attempt_id=?",
                          (attempt["id"],))
    correct = sum(1 for r in answers if r["is_correct"] and not r["skipped"])
    skipped = sum(1 for r in answers if r["skipped"])
    wrong = sum(1 for r in answers if not r["is_correct"] and not r["skipped"])
    score = sum(pts.get(r["question_id"], 1) for r in answers if r["is_correct"] and not r["skipped"])
    max_score = sum(pts.get(q, 1) for q in qids)
    return {"correct": correct, "wrong": wrong, "skipped": skipped, "score": score, "max_score": max_score}


def _save_site_statistics_sync(attempt: dict, user: dict, test_id: int, sc: dict) -> None:
    """Результат прохождения на сайте попадает в ту же статистику теста, что и
    прохождение в боте: рейтинг и статистика администратора на платформе."""
    try:
        from services import group_quiz_service as _gqs
        full_name = " ".join(filter(None, [user.get("first_name") or "", user.get("last_name") or ""])).strip() \
            or "Игрок"
        duration = 0
        st = utils.parse_utc_naive(attempt.get("start_time"))
        if st:
            duration = int((datetime.utcnow() - st).total_seconds())
        _gqs.save_private_attempt_to_statistics(
            test_id=test_id, user_id=user["id"], tg_id=user.get("tg_id"), username=user.get("username") or "",
            full_name=full_name, correct=sc["score"], wrong=sc["wrong"], skipped=sc["skipped"],
            total_questions=sc["max_score"], total_time_seconds=duration,
            started_at=attempt.get("start_time") or utils.now_iso(), finished_at=utils.now_iso())
    except Exception as e:
        logger.warning("статистика теста после сайта: %s", e)


def _finish_attempt_sync(attempt_id: int, tg_id: int) -> dict:
    attempt = db.fetchone("SELECT * FROM test_attempts WHERE id=?", (attempt_id,))
    user = utils.get_user_by_tg(tg_id)
    if not attempt or not user or attempt["user_id"] != user["id"]:
        return {"error": "forbidden"}

    test = db.fetchone("SELECT * FROM tests WHERE id=?", (attempt["test_id"],))
    show_results = bool(test["show_results"]) if test else True

    via = attempt["via"] if "via" in attempt.keys() else None
    if (via in ("link", "preview")) or (test and (test["source"] if "source" in test.keys() else "") == "builder"):
        # Тест конструктора и попытка по ссылке: баллы по вопросам, а не по числу
        # верных. Preview — проба автора: в историю и статистику не попадает.
        if attempt["status"] in ("in_progress", "idle", "paused"):
            sc = _builder_scoring_sync(dict(attempt))
            if via == "preview":
                db.execute("UPDATE test_attempts SET status='aborted', score=?, end_time=?, correct_answers=?, "
                           "wrong_answers=?, skipped_answers=? WHERE id=?",
                           (sc["score"], utils.now_iso(), sc["correct"], sc["wrong"], sc["skipped"], attempt_id))
            else:
                db.execute("UPDATE test_attempts SET status='finished', score=?, end_time=?, correct_answers=?, "
                           "wrong_answers=?, skipped_answers=?, max_score=? WHERE id=?",
                           (sc["score"], utils.now_iso(), sc["correct"], sc["wrong"], sc["skipped"],
                            sc["max_score"], attempt_id))
                _save_site_statistics_sync(dict(attempt), user, attempt["test_id"], sc)
                try:
                    _track_study_sync(tg_id, "hw_done", test_id=attempt["test_id"])
                    from services import gamification as _g
                    _g.invalidate()
                    _g.award(tg_id, user["id"])
                    from services import reward_service as _rs
                    _rs.on_learning_event(tg_id, user["id"], test_id=attempt["test_id"])
                except Exception as e:
                    logger.warning("события после теста tg_id=%s: %s", tg_id, e)
        fresh = dict(db.fetchone("SELECT * FROM test_attempts WHERE id=?", (attempt_id,)))
        if not show_results:
            return {"show_results": False}
        mx = fresh.get("max_score") or 0
        sc_now = fresh.get("score") or 0
        return {"show_results": True, "correct": fresh["correct_answers"], "wrong": fresh["wrong_answers"],
                "total": fresh["correct_answers"] + fresh["wrong_answers"] + (fresh["skipped_answers"] or 0),
                "score": sc_now, "max_score": mx,
                "percent": round(sc_now / mx * 100, 1) if mx else 0}

    correct = attempt["correct_answers"]
    wrong = attempt["wrong_answers"]
    total = correct + wrong
    percent = round(correct / total * 100, 1) if total else 0

    # Идемпотентно: повторный finish (ретрай сети) ничего не ломает.
    # Брошенную попытку (её отменили кнопкой «начать заново») не оживляем —
    # иначе её результат можно было бы «обналичить» вторым запросом.
    from services import favorites as _fav
    if attempt["status"] in ("in_progress", "idle") and _fav.is_practice_attempt(dict(attempt)):
        # Тест по избранным вопросам — тренировка: результат сохраняется и
        # показывается, но это не сдача урока, не награда и не достижение
        db.execute(
            "UPDATE test_attempts SET status='finished', score=?, end_time=? WHERE id=?",
            (correct, datetime.utcnow().isoformat(timespec="seconds"), attempt_id),
        )
    elif attempt["status"] in ("in_progress", "idle"):
        db.execute(
            "UPDATE test_attempts SET status='finished', score=?, end_time=? WHERE id=?",
            (correct, datetime.utcnow().isoformat(timespec="seconds"), attempt_id),
        )
        # Домашнее задание сдано — тема закрыта, строгие напоминания снимаются
        _track_study_sync(tg_id, "hw_done", test_id=attempt["test_id"])
        # Баллы уже записаны выше в score. Достижения — по факту действий.
        try:
            from services import gamification as _g
            _g.invalidate()
            _g.award(tg_id, user["id"])
        except Exception as e:
            logger.warning("достижения после ДЗ tg_id=%s: %s", tg_id, e)
        # Вознаграждение за урок и место в рейтинге предмета — сразу после сдачи
        from services import reward_service as _rs
        _rs.on_learning_event(tg_id, user["id"], test_id=attempt["test_id"])
    if not show_results:
        return {"show_results": False}
    return {"show_results": True, "correct": correct, "wrong": wrong, "total": total, "percent": percent}


async def learn_test_finish(request: web.Request) -> web.Response:
    tg_id = await _require_login(request)
    attempt_id = int(request.match_info["attempt_id"])
    result = await asyncio.to_thread(_finish_attempt_sync, attempt_id, tg_id)
    return web.json_response(result)


def _attempt_result_sync(attempt_id: int, tg_id: int) -> Optional[dict]:
    attempt = db.fetchone("SELECT * FROM test_attempts WHERE id=?", (attempt_id,))
    user = utils.get_user_by_tg(tg_id)
    if not attempt or not user or attempt["user_id"] != user["id"]:
        return None
    test = db.fetchone("SELECT * FROM tests WHERE id=?", (attempt["test_id"],))
    lesson = db.fetchone("SELECT * FROM lessons WHERE test_id=?", (attempt["test_id"],))
    total = attempt["correct_answers"] + attempt["wrong_answers"]
    percent = round(attempt["correct_answers"] / total * 100, 1) if total else 0
    scoring = None
    if (attempt["via"] in ("link", "preview")) or (test and (test["source"] or "") == "builder"):
        # Тест конструктора и попытка по ссылке: итог в баллах, плюс разбор ответов
        from services import web_tests as _wt
        mx = attempt["max_score"] or 0
        if mx:
            percent = round((attempt["score"] or 0) / mx * 100, 1)
        total = attempt["correct_answers"] + attempt["wrong_answers"] + (attempt["skipped_answers"] or 0)
        scoring = {"score": attempt["score"] or 0, "max_score": mx,
                   "skipped": attempt["skipped_answers"] or 0,
                   "review": _wt.build_review(dict(attempt), dict(test)) if (
                       test and attempt["status"] in ("finished", "aborted")
                       and (test["show_results"] if test["show_results"] is not None else 1)) else []}
    # Следующий урок: открываем кнопку, только если этот урок реально пройден
    # (порог предмета соблюдён) — логика та же, что у стоп-уроков.
    next_lesson = None
    passed_gate = True
    if lesson:
        sec = db.fetchone("SELECT subject_id FROM sections WHERE id=?", (lesson["section_id"],))
        subject = db.fetchone("SELECT * FROM subjects WHERE id=?", (sec["subject_id"],)) if sec else None
        if subject:
            pass_pct = subject["pass_percent"] or 0
            passed_gate = percent >= pass_pct if pass_pct else True
            _rel = _stop_relief_sync(dict(subject), lesson["id"], tg_id)
            if _rel["off"] or _rel["passed"]:
                passed_gate = True  # админ открыл дорогу дальше вручную
            if passed_gate:
                ordered = _flatten_subject_lessons_sync(subject["id"])
                idx = next((i for i, l in enumerate(ordered) if l["id"] == lesson["id"]), None)
                if idx is not None and idx + 1 < len(ordered):
                    nxt = ordered[idx + 1]
                    next_lesson = {"id": nxt["id"], "title": nxt["title"],
                                   "is_zachet": nxt.get("is_zachet")}
            base_pct = pass_pct
        else:
            base_pct = 0
    else:
        base_pct = 0

    # Работа над ошибками: сколько вопросов ученик завалил в этой попытке.
    # Кнопка появляется, только если админ включил режим у теста.
    wrong_ids = [r["question_id"] for r in db.fetchall(
        "SELECT question_id FROM attempt_answers WHERE attempt_id=? "
        "AND COALESCE(is_correct,0)=0 AND COALESCE(skipped,0)=0", (attempt_id,))]
    allow_retry = bool(test and (test["allow_retry_wrong"] if "allow_retry_wrong"
                                 in test.keys() else 0))

    return {
        "scoring": scoring,
        "attempt": dict(attempt), "test": dict(test) if test else None,
        "lesson": dict(lesson) if lesson else None, "percent": percent, "total": total,
        "show_results": bool(test["show_results"]) if test else True,
        "allow_retry_wrong": allow_retry,
        "wrong_count": len(wrong_ids),
        "next_lesson": next_lesson,
        "passed_gate": passed_gate,
        "pass_percent": base_pct,
        "is_last": bool(lesson) and passed_gate and next_lesson is None,
    }


def _retry_wrong_data_sync(attempt_id: int, tg_id: int):
    """Вопросы этой попытки, где ученик ошибся — для работы над ошибками."""
    attempt = db.fetchone("SELECT * FROM test_attempts WHERE id=?", (attempt_id,))
    user = utils.get_user_by_tg(tg_id)
    if not attempt or not user or attempt["user_id"] != user["id"]:
        return None
    test = db.fetchone("SELECT * FROM tests WHERE id=?", (attempt["test_id"],))
    if not test or not (test["allow_retry_wrong"] if "allow_retry_wrong"
                        in test.keys() else 0):
        return None    # админ не включал этот режим
    rows = db.fetchall(
        "SELECT aa.question_id AS qid, q.text AS qtext, q.explanation, "
        "q.web_image_path, q.photo_file_id "
        "FROM attempt_answers aa JOIN questions q ON q.id = aa.question_id "
        "WHERE aa.attempt_id=? AND COALESCE(aa.is_correct,0)=0 "
        "AND COALESCE(aa.skipped,0)=0 ORDER BY aa.id", (attempt_id,))
    items = []
    for r in rows:
        opts = [dict(o) for o in db.fetchall(
            "SELECT id, text, is_correct FROM question_options WHERE question_id=? "
            "ORDER BY order_num, id", (r["qid"],))]
        if not opts:
            continue
        random.shuffle(opts)
        correct = next((o for o in opts if o["is_correct"]), None)
        if not correct:
            continue
        items.append({
            "question_id": r["qid"],
            "qtext": r["qtext"] or "",
            "explanation": r["explanation"] or "",
            "image": f"/uploads/questions/{os.path.basename(r['web_image_path'])}"
                     if r["web_image_path"] else "",
            "options": [{"text": o["text"], "correct": bool(o["is_correct"])} for o in opts],
            "correct_text": correct["text"],
        })
    lesson = db.fetchone("SELECT * FROM lessons WHERE test_id=?", (attempt["test_id"],))
    return {"items": items, "test": dict(test),
            "lesson": dict(lesson) if lesson else None,
            "attempt_id": attempt_id}


async def learn_retry_wrong(request: web.Request) -> web.Response:
    """Прогнать заново только заваленные вопросы. Результат никуда не пишется —
    это тренировка, а не новая попытка: иначе она съедала бы лимит попыток."""
    tg_id = await _require_login(request)
    attempt_id = int(request.match_info["attempt_id"])
    data = await asyncio.to_thread(_retry_wrong_data_sync, attempt_id, tg_id)
    if data is None:
        raise web.HTTPFound(f"/learn/test/{attempt_id}/result")
    data.update(await auth.nav_context(request))
    return aiohttp_jinja2.render_template("learn_retry_wrong.html", request, data)


async def learn_test_result(request: web.Request) -> web.Response:
    tg_id = await _require_login(request)
    attempt_id = int(request.match_info["attempt_id"])
    data = await asyncio.to_thread(_attempt_result_sync, attempt_id, tg_id)
    if data is None:
        raise web.HTTPNotFound()
    from services import favorites as _fav
    data["favorites_mode"] = await asyncio.to_thread(_fav.is_practice_attempt, data.get("attempt"))
    data.update(await auth.nav_context(request))
    return aiohttp_jinja2.render_template("learn_test_result.html", request, data)


# === Раздача загруженных картинок вопросов и видео (не через static/, хранится рядом с БД) ===

async def uploaded_question_image(request: web.Request) -> web.Response:
    await _require_login(request)
    filename = request.match_info["filename"]
    if "/" in filename or ".." in filename:
        raise web.HTTPBadRequest()
    path = lesson_import.upload_dir() / filename
    if not path.exists():
        raise web.HTTPNotFound()
    return web.FileResponse(path)


async def uploaded_video(request: web.Request) -> web.Response:
    # v97: ученики смотрят видео по короткой ссылке своей страницы урока (lesson_materials_web)
    await _require_admin(request)
    filename = request.match_info["filename"]
    if "/" in filename or ".." in filename:
        raise web.HTTPBadRequest()
    path = video.upload_dir() / filename
    if not path.exists():
        raise web.HTTPNotFound()
    resp = web.FileResponse(path)
    resp.headers["Content-Disposition"] = "inline"
    return resp


async def lesson_workbook(request: web.Request) -> web.Response:
    """Отдать рабочую тетрадь урока — персональную копию с меткой ученика.

    Доступ такой же, как к самому уроку: платный урок без оплаты тетрадь
    не отдаёт. Вход — по cookie сайта или по подписанному токену ?t=… (так
    файл скачивает сам клиент Telegram из мини-приложения).
    """
    lesson_id = int(request.match_info["lesson_id"])
    from services import workbook_service as wb
    from services import workbook_mark_service as wm

    tg_id = wm.parse_token(lesson_id, request.query.get("t") or "")
    if tg_id is None:
        tg_id = await _require_login(request)

    def _check():
        raw = db.fetchone("SELECT * FROM lessons WHERE id=?", (lesson_id,))
        if not raw:
            return None, None
        lesson = sc.resolve_lesson(raw)
        section = db.fetchone("SELECT * FROM sections WHERE id=?", (raw["section_id"],))
        if not section or not _subject_gate_ok_sync(section["subject_id"], tg_id):
            return None, None
        if raw["is_paid"] and not utils.is_site_admin(tg_id) \
                and not _has_lesson_paid_access_sync(lesson, tg_id):
            return None, None
        return wb.get(lesson_id), lesson

    info, lesson = await asyncio.to_thread(_check)
    if not info:
        raise web.HTTPNotFound(text="Рабочая тетрадь недоступна")

    path = wb.upload_dir() / info["file"]
    if not path.exists():
        raise web.HTTPNotFound(text="Файл не найден")

    def _personal():
        user = utils.get_user_by_tg(tg_id) or {}
        return wm.personalize(path.read_bytes(), info["name"], tg_id, user.get("username"))

    body, fname = await asyncio.to_thread(_personal)
    from urllib.parse import quote as _q
    return web.Response(
        body=body,
        headers={
            "Content-Type": wb.mime_for(fname),
            # filename* — чтобы русское имя файла не превращалось в кракозябры
            "Content-Disposition": f"attachment; filename*=UTF-8''{_q(fname)}",
            "Cache-Control": "private, no-store",
        })


async def uploaded_lesson_image(request: web.Request) -> web.Response:
    await _require_login(request)
    filename = request.match_info["filename"]
    if "/" in filename or ".." in filename:
        raise web.HTTPBadRequest()
    path = _lessons_image_dir() / filename
    if not path.exists():
        raise web.HTTPNotFound()
    return web.FileResponse(path)


def _tg_cache_dir():
    """Кэш скачанных из Telegram страниц — только для просмотра в админке.
    Ученикам конспект уходит в боте, кэш тут не участвует."""
    from pathlib import Path
    d = Path(config.DB_PATH).resolve().parent / "uploads" / "tg_cache"
    d.mkdir(parents=True, exist_ok=True)
    return d


async def telegram_lesson_image(request: web.Request) -> web.Response:
    """Отдать страницу конспекта, которая лежит в Telegram.

    Скачиваем один раз и кладём в кэш — повторные открытия идут с диска.
    Кэш можно чистить когда угодно, оригинал живёт в Telegram.
    """
    await _require_admin(request)
    image_id = int(request.match_info["image_id"])
    row = await asyncio.to_thread(
        db.fetchone, "SELECT * FROM lesson_images WHERE id=?", (image_id,))
    if not row or not row["file_id"]:
        raise web.HTTPNotFound()
    cache = _tg_cache_dir() / f"{row['file_unique_id'] or image_id}.bin"
    if not cache.exists():
        from aiogram import Bot
        bot = Bot(token=config.BOT_TOKEN)
        try:
            buf = await bot.download(row["file_id"])
            data = buf.read()
            await asyncio.to_thread(cache.write_bytes, data)
        except Exception as e:
            logger.warning("tg image %s: %s", image_id, e)
            raise web.HTTPNotFound()
        finally:
            try:
                await bot.session.close()
            except Exception:
                pass
    return web.FileResponse(cache, headers={"Content-Type": "image/jpeg"})


async def admin_delete_lesson_image(request: web.Request) -> web.Response:
    actor, source = await _delete_actor(request)
    image_id = int(request.match_info["image_id"])
    from services import trash as _tr
    lesson_id = await asyncio.to_thread(_tr.trash_lesson_image, image_id, actor, source)
    if lesson_id:
        raise web.HTTPFound(f"/admin/learn/lessons/{lesson_id}/edit?message=Фото удалено")
    raise web.HTTPFound("/admin/learn")


# === Админка: сводка «конспект / ДЗ» под названием урока ===

def _plural_questions(n: int) -> str:
    n = int(n)
    if 11 <= n % 100 <= 14:
        return f"{n} вопросов"
    return f"{n} " + {1: "вопрос", 2: "вопроса", 3: "вопроса", 4: "вопроса"}.get(n % 10, "вопросов")


def lesson_materials_sync(lesson: dict) -> dict:
    """Служебная сводка для администратора: есть ли у урока конспект и ДЗ.

    Отдельно ничего не хранится — всё считается по тем же данным, что видит
    ученик: страницы конспекта (lesson_images: Telegram или сайт), текстовая
    часть, вопросы теста урока (questions) или банк зачёта. Для старого
    ярлыка берутся материалы оригинала. state: ok (есть), warn (есть, но
    пусто), none (нет).
    """
    from services import notes_storage as _ns
    real_id = sc.orig_lesson_id(lesson["id"])
    src = lesson
    if real_id != lesson["id"]:
        src = db.fetchone("SELECT * FROM lessons WHERE id=?", (real_id,)) or {}

    # Конспект: Telegram — страницы, лежащие в Telegram; Сайт — файлы на
    # сервере сайта и текстовая часть конспекта
    st = _ns.storage_summary(real_id)
    has_text = bool((src.get("content_html") or "").strip())
    if not st["total"] and not has_text:
        conspect = {"state": "none", "title": "Конспект", "detail": "нет"}
    else:
        where = []
        if st["telegram"]:
            where.append("Telegram")
        if st["disk"] or has_text:
            where.append("Сайт")
        pages = f"{st['total']} стр." if st["total"] else "стр. не определены"
        conspect = {"state": "ok", "title": "Конспект",
                    "detail": f"{pages} · {' + '.join(where)}"}

    # ДЗ: тест урока открывается на сайте, а в боте под конспектом стоит
    # кнопка «Выполнить ДЗ» — поэтому обычное ДЗ доступно и там, и там.
    # Зачёт — банк вопросов, работает только на сайте.
    if src.get("is_zachet"):
        from webapp import zachet as _zc
        n = _zc.bank_total_sync(real_id)
        hw = ({"state": "ok", "title": "Зачёт", "detail": f"{_plural_questions(n)} · Сайт"}
              if n else {"state": "warn", "title": "Зачёт", "detail": "банк пуст · Сайт"})
    elif not src.get("test_id") or not db.fetchone(
            "SELECT 1 FROM tests WHERE id=?", (src["test_id"],)):
        hw = {"state": "none", "title": "ДЗ", "detail": "нет"}
    else:
        n = db.fetchone("SELECT COUNT(*) AS c FROM questions WHERE test_id=?",
                        (src["test_id"],))["c"]
        hw = {"state": "ok" if n else "warn", "title": "ДЗ",
              "detail": f"{_plural_questions(n)} · Telegram + Сайт"}
    return {"conspect": conspect, "hw": hw}


def _section_materials_sync(section_id: int) -> dict:
    out = {}
    for l in db.fetchall("SELECT * FROM lessons WHERE section_id=?", (section_id,)):
        out[str(l["id"])] = lesson_materials_sync(dict(l))
    return out


async def admin_lessons_materials(request: web.Request) -> web.Response:
    """Лёгкое обновление плашек «Конспект / ДЗ» без перезагрузки страницы."""
    await _require_admin(request)
    section_id = _int_or_none(request.query.get("section"))
    data = await asyncio.to_thread(_section_materials_sync, section_id) if section_id else {}
    return web.json_response({"lessons": data}, headers={"Cache-Control": "no-store"})


# === Админка: обзор ===

def _admin_overview_sync(sel_subject_id=None, sel_section_id=None) -> list:
    """Дерево админки. Без выбранного предмета грузим только список предметов
    со счётчиками — страница не растягивается на километр. Выбран предмет —
    подгружаем его разделы; выбран раздел — его уроки."""
    if sel_subject_id:
        subjects = db.fetchall("SELECT * FROM subjects WHERE id=?", (sel_subject_id,))
    else:
        subjects = db.fetchall("SELECT * FROM subjects "
                               "ORDER BY COALESCE(is_pinned,0) DESC, sort_order, id")
    from services import copy_compare as _cmp
    result = []
    for s in subjects:
        s = dict(s)
        s["sections"] = []
        s["copy_info"] = _cmp.info(s)       # «Копия предмета · создано на основе…»
        secs = db.fetchall("SELECT * FROM sections WHERE subject_id=? ORDER BY sort_order, id", (s["id"],))
        s["sections_count"] = len(secs)
        s["lessons_count"] = (db.fetchone(
            "SELECT COUNT(*) AS c FROM lessons l JOIN sections sec ON sec.id=l.section_id "
            "WHERE sec.subject_id=?", (s["id"],)) or {"c": 0})["c"]
        if not sel_subject_id:
            # Уровень 1: только карточки предметов, без разделов и списков доступа
            s["access_list"] = []
            s["pending_list"] = []
            result.append(s)
            continue
        for sec in secs:
            sec = dict(sec)
            sec["lessons_count"] = (db.fetchone(
                "SELECT COUNT(*) AS c FROM lessons WHERE section_id=?", (sec["id"],))
                or {"c": 0})["c"]
            sec["is_copy"] = bool(sec.get("original_id"))
            if sec.get("copied_from_section_id"):
                src_sec = db.fetchone(
                    "SELECT s.title, sub.title AS subject_title FROM sections s "
                    "LEFT JOIN subjects sub ON sub.id=s.subject_id WHERE s.id=?",
                    (sec["copied_from_section_id"],))
                sec["copy_src"] = dict(src_sec) if src_sec else {"title": None}
            sec["paid_count"] = (db.fetchone(
                "SELECT COUNT(*) AS c FROM lessons WHERE section_id=? AND COALESCE(is_paid,0)=1",
                (sec["id"],)) or {"c": 0})["c"]
            sec["free_count"] = sec["lessons_count"] - sec["paid_count"] \
                if sec.get("lessons_count") is not None else 0
            if sel_section_id and int(sel_section_id) == sec["id"]:
                lessons = []
                for l in db.fetchall(
                        "SELECT * FROM lessons WHERE section_id=? ORDER BY sort_order, id",
                        (sec["id"],)):
                    l = dict(l)
                    l["is_copy"] = bool(l.get("original_id"))
                    if l["is_copy"]:
                        orig = db.fetchone(
                            "SELECT id, title FROM lessons WHERE id=?",
                            (sc.orig_lesson_id(l["id"]),))
                        l["orig_id"] = orig["id"] if orig else None
                        l["orig_title"] = orig["title"] if orig else "удалён"
                    l["copy_info"] = _cmp.lesson_info(l)
                    l["materials"] = lesson_materials_sync(l)
                    lessons.append(l)
                sec["lessons"] = lessons
            else:
                sec["lessons"] = []
            s["sections"].append(sec)
        if not s["is_open"]:
            rows = db.fetchall(
                "SELECT sa.user_tg_id, sa.expires_at, u.username, u.first_name "
                "FROM subject_access sa LEFT JOIN users u ON u.tg_id = sa.user_tg_id "
                "WHERE sa.subject_id=? ORDER BY sa.id DESC",
                (s["id"],),
            )
            s["access_list"] = [dict(r) for r in rows]
            pend = db.fetchall(
                "SELECT username, days, created_at FROM pending_access "
                "WHERE kind='subject' AND test_id=? AND fulfilled=0 ORDER BY id DESC",
                (s["id"],),
            )
            s["pending_list"] = [dict(r) for r in pend]
        else:
            s["access_list"] = []
            s["pending_list"] = []
        # Послабления стоп-уроков для отдельных учеников + список уроков по порядку
        try:
            s["stop_overrides"] = _so.list_for_subject(s["id"])
        except Exception:
            s["stop_overrides"] = []
        s["lessons_flat"] = [{"id": l["id"], "title": l.get("title") or ""}
                             for l in _flatten_subject_lessons_sync(s["id"])]
        result.append(s)
    return result


def _site_admins_ctx_sync(tg_id: int) -> dict:
    rows = db.fetchall("SELECT * FROM site_admins ORDER BY created_at DESC")
    return {
        "site_admins": [dict(r) for r in rows],
        "is_owner": utils.is_owner(tg_id),
    }


def _int_or_none(raw):
    try:
        v = int(raw)
        return v if v > 0 else None
    except (TypeError, ValueError):
        return None


async def admin_learn_index(request: web.Request) -> web.Response:
    tg_id = await _require_admin(request)
    sel_subject_id = _int_or_none(request.query.get("subject"))
    sel_section_id = _int_or_none(request.query.get("section"))
    subjects = await asyncio.to_thread(_admin_overview_sync, sel_subject_id, sel_section_id)
    if sel_subject_id and not subjects:      # предмет удалён — назад к списку
        raise web.HTTPFound("/admin/learn")
    context = await auth.nav_context(request)
    context["subjects"] = subjects
    context["sel_subject"] = subjects[0] if sel_subject_id and subjects else None
    context["sel_section_id"] = sel_section_id
    context["message"] = request.query.get("message")
    context["edit_subject"] = request.query.get("edit_subject")
    context["edit_section"] = request.query.get("edit_section")
    context.update(await asyncio.to_thread(_paywall_context_sync))
    context.update(await asyncio.to_thread(get_channels_context_sync))
    context.update(await asyncio.to_thread(_required_channels_admin_sync))
    context.update(await asyncio.to_thread(get_ent_countdown_context_sync))
    context.update(await asyncio.to_thread(_site_admins_ctx_sync, tg_id))
    context.update(await asyncio.to_thread(premium_settings_sync))
    context["premium_users"] = await asyncio.to_thread(_premium_users_sync)
    context.update(await asyncio.to_thread(_copy_targets_sync))
    context["access_modes"] = [(m, sc.MODE_TITLES[m]) for m in sc.MODES]
    context["site_url"] = _site_url_sync()
    _short = (getattr(config, "WEB_APP_SHORT_NAME", "") or "").strip()
    context["miniapp_base"] = (
        f"https://t.me/{config.WEB_BOT_USERNAME}"
        + (f"/{_short}" if _short else ""))
    if not sel_subject_id:
        from services import reward_service as _rsv
        context["reward_promo"] = await asyncio.to_thread(_rsv.promo_overview)
    for sub in context["subjects"]:
        sub["mode"] = sc.subject_mode(sub)
        if sel_subject_id:
            from webapp import rewards_web as _rw
            sub["reward"] = await asyncio.to_thread(_rw.admin_summary, sub["id"])
            # Цена урока — программы этого предмета (копии одного урока — одна цена)
            for _sec in sub.get("sections") or []:
                for _l in _sec.get("lessons") or []:
                    _l["reward_price"], _l["reward_required"] = await asyncio.to_thread(
                        _rw.rs.lesson_setting, _l["id"])
    return aiohttp_jinja2.render_template("admin_learn.html", request, context)


async def _require_owner(request: web.Request):
    tg_id = await _require_admin(request)
    if not await asyncio.to_thread(utils.is_owner, tg_id):
        raise web.HTTPForbidden(text="Только для главного администратора")
    return tg_id


async def admin_add_site_admin(request: web.Request) -> web.Response:
    tg_id = await _require_owner(request)
    data = await request.post()
    ident = (data.get("ident") or "").strip()

    def _add():
        user = utils.find_user_by_arg(ident)
        if not user:
            return "not_found"
        db.execute(
            "INSERT INTO site_admins (tg_id, username, granted_by) VALUES (?, ?, ?) "
            "ON CONFLICT(tg_id) DO UPDATE SET username=excluded.username",
            (user["tg_id"], user.get("username"), tg_id),
        )
        return "ok"

    res = await asyncio.to_thread(_add)
    from urllib.parse import quote
    msg = "Сайт-админ добавлен" if res == "ok" else \
        f"Не найден пользователь {ident} (должен был хоть раз запустить бота)"
    raise _back(data, msg)


async def admin_remove_site_admin(request: web.Request) -> web.Response:
    await _require_owner(request)
    target = int(request.match_info["tg_id"])
    await asyncio.to_thread(db.execute, "DELETE FROM site_admins WHERE tg_id=?", (target,))
    raise web.HTTPFound("/admin/learn?message=Сайт-админ удалён")


async def admin_site_admin_perm(request: web.Request) -> web.Response:
    """Владелец даёт или снимает у сайт-админа право на интерактивные задания."""
    await _require_owner(request)
    target = int(request.match_info["tg_id"])
    data = await request.post()
    on = 1 if (data.get("on") or "") == "1" else 0
    await asyncio.to_thread(db.execute, "UPDATE site_admins SET perm_interactive=? WHERE tg_id=?", (on, target))
    raise web.HTTPFound("/admin/learn?message=" + ("Право на интерактивы выдано" if on else "Право на интерактивы снято"))


# === Админка: предметы ===

def _hier_url(subject_id=None, section_id=None) -> str:
    """URL админки с сохранением места: предмет → раздел."""
    if section_id and not subject_id:
        row = db.fetchone("SELECT subject_id FROM sections WHERE id=?", (section_id,))
        subject_id = row["subject_id"] if row else None
    if not subject_id:
        return "/admin/learn"
    u = f"/admin/learn?subject={int(subject_id)}"
    if section_id:
        u += f"&section={int(section_id)}"
    return u


async def _delete_source(request: web.Request) -> str:
    from aiohttp_session import get_session
    session = await get_session(request)
    return "miniapp" if session.get("src") == "miniapp" else "site"


async def _delete_actor(request: web.Request) -> tuple:
    """Кто и откуда удаляет: для корзины и журнала. Без права удалять — отказ."""
    tg_id = await _require_admin(request)
    from services import trash as _tr
    if not await asyncio.to_thread(_tr.can_delete, tg_id):
        raise web.HTTPForbidden(text="У вас нет права удалять материалы.")
    return tg_id, await _delete_source(request)


def _back(data, message: str = "", fallback: str = "/admin/learn"):
    """HTTPFound туда, откуда пришла форма (скрытое поле next), а не в начало
    списка — чтобы после сохранения оставаться на месте."""
    invalidate_catalog_cache()     # админ что-то поменял — ученики увидят сразу
    from urllib.parse import quote as _q
    nxt = ""
    try:
        nxt = (data.get("next") or "").strip()
    except Exception:
        nxt = ""
    if not nxt.startswith("/admin/learn"):
        nxt = fallback
    if message:
        nxt += ("&" if "?" in nxt else "?") + "message=" + _q(message)
    return web.HTTPFound(nxt)


def _parse_access_mode(data, default: str = None) -> str:
    """Режим доступа предмета из формы (радиокнопки), с оглядкой на старые
    формы с галочками «открыт»/«приватный». По умолчанию — приватный:
    новое не должно утечь ученикам до публикации админом."""
    mode = (data.get("access_mode") or "").strip().lower()
    if mode in sc.MODES:
        return mode
    if data.get("is_private") == "on":
        return sc.PRIVATE
    if data.get("is_open") == "on":
        return sc.OPEN
    return default or sc.PRIVATE


def _section_is_premium_sync(section_id: int) -> bool:
    """Раздел принадлежит предмету в режиме «Премиум»?"""
    row = db.fetchone(
        "SELECT s.* FROM subjects s JOIN sections sec ON sec.subject_id=s.id "
        "WHERE sec.id=?", (section_id,))
    return bool(row) and sc.subject_mode(dict(row)) == sc.PREMIUM


def _free_category_name(title: str, own_id=None) -> str:
    """Имя раздела бота уникально (UNIQUE в test_categories). Копия с тем же
    названием, что у оригинала, получает раздел с номером: «История (2)» —
    иначе сохранение такого предмета падало бы."""
    name, n = title, 1
    while True:
        row = db.fetchone("SELECT id FROM test_categories WHERE name=? COLLATE NOCASE", (name,))
        if not row or row["id"] == own_id:
            return name
        n += 1
        name = f"{title} ({n})"


def _ensure_bot_category_sync(subject_id: int, title: str, created_by: int) -> int:
    """Предмет создан на сайте — заводим одноимённый раздел в боте, чтобы
    тесты этого предмета было куда класть и в Telegram."""
    row = db.fetchone("SELECT bot_category_id FROM subjects WHERE id=?", (subject_id,))
    if row and row["bot_category_id"]:
        db.execute("UPDATE test_categories SET name=? WHERE id=?",
                   (_free_category_name(title, row["bot_category_id"]), row["bot_category_id"]))
        return row["bot_category_id"]
    # Одноимённый раздел бота берём, только если он ничей: иначе копия с тем же
    # названием прицепилась бы к разделу оригинала и переименовывала его
    exist = db.fetchone(
        "SELECT id FROM test_categories WHERE name=? COLLATE NOCASE AND id NOT IN "
        "(SELECT bot_category_id FROM subjects WHERE bot_category_id IS NOT NULL AND id<>?)",
        (title, subject_id))
    if exist:
        cat_id = exist["id"]
    else:
        # v118: новый раздел предмета — закрытый: в каталоге бота его видят админы и те, кому выдан доступ
        db.execute(
            "INSERT INTO test_categories (name, created_by, sort_order, is_private) VALUES (?,?,"
            "COALESCE((SELECT MAX(sort_order)+1 FROM test_categories),0), 1)",
            (_free_category_name(title), created_by or None))
        cat_id = db.fetchone("SELECT last_insert_rowid() AS id")["id"]
    db.execute("UPDATE subjects SET bot_category_id=? WHERE id=?", (cat_id, subject_id))
    return cat_id


def _apply_premium_defaults_sync(subject_id: int) -> int:
    """Переключили предмет в «Премиум» — делаем платными все уроки, у которых
    админ не отметил бесплатность вручную. Возвращает сколько изменили."""
    cur = db.execute(
        "UPDATE lessons SET is_paid=1 WHERE COALESCE(is_paid,0)=0 "
        "AND COALESCE(free_override,0)=0 AND section_id IN "
        "(SELECT id FROM sections WHERE subject_id=?)", (subject_id,))
    try:
        return cur.rowcount or 0
    except Exception:
        return 0


def _parse_progress_settings(data):
    """Читает настройки стоп-уроков из формы: минуты чтения, последовательность, порог %."""
    def _int(name, lo, hi):
        raw = (data.get(name) or "").strip()
        try:
            return max(lo, min(hi, int(raw)))
        except (ValueError, TypeError):
            return lo
    min_read = _int("min_read_min", 0, 120)
    seq = 1 if data.get("require_sequential") == "on" else 0
    pass_pct = _int("pass_percent", 0, 100)
    live = 1 if data.get("live_code_enabled") == "on" else 0
    return min_read, seq, pass_pct, live


def _clean_url(raw) -> str:
    """Приводит ссылку к виду с https:// (или пусто)."""
    u = (raw or "").strip()
    if not u:
        return ""
    if not u.lower().startswith(("http://", "https://")):
        u = "https://" + u.lstrip("/")
    return u[:500]


def _offer_fields(data) -> tuple:
    """Предмет «продаётся отдельно»: цена в звёздах за курс, срок доступа, что получает купивший."""
    def num(key, hi):
        raw = str(data.get(key) or "").strip()
        return max(0, min(int(raw), hi)) if raw.isdigit() else 0
    return (num("own_price_stars", 1000000), num("own_access_days", 3650),
            (data.get("own_benefits") or "").strip()[:2000])


async def admin_create_subject(request: web.Request) -> web.Response:
    tg_id = await _require_admin(request)
    data = await request.post()
    title = (data.get("title") or "").strip()
    description = (data.get("description") or "").strip()
    mode = _parse_access_mode(data)
    is_open, is_private = sc.mode_flags(mode)
    min_read, seq, pass_pct, live = _parse_progress_settings(data)
    if title:
        await asyncio.to_thread(
            db.execute,
            "INSERT INTO subjects (title, description, is_open, is_private, access_mode, created_by, "
            "min_read_min, require_sequential, pass_percent, live_code_enabled, quizlet_url, "
            "premium_ignored, own_price, unit_sale_enabled, unit_price_stars, "
            "own_price_stars, own_access_days, own_benefits) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (title, description, is_open, is_private, mode, tg_id, min_read, seq, pass_pct, live,
             _clean_url(data.get("quizlet_url")),
             1 if data.get("premium_ignored") == "on" else 0,
             (data.get("own_price") or "").strip()[:120],
             1 if data.get("unit_sale_enabled") == "on" else 0,
             int(data.get("unit_price_stars") or 0)
             if str(data.get("unit_price_stars") or "").strip().isdigit() else 0) + _offer_fields(data),
        )
        new_id = (await asyncio.to_thread(
            db.fetchone, "SELECT id FROM subjects WHERE title=? ORDER BY id DESC LIMIT 1",
            (title,)) or {}).get("id") if title else None
        if new_id:
            # Предмет на сайте → одноимённый раздел в боте
            await asyncio.to_thread(_ensure_bot_category_sync, new_id, title, tg_id)
            raise web.HTTPFound(_hier_url(new_id) + "&message=Предмет создан")
    raise web.HTTPFound("/admin/learn?message=Предмет создан")


async def admin_edit_subject(request: web.Request) -> web.Response:
    await _require_admin(request)
    subject_id = int(request.match_info["subject_id"])
    data = await request.post()
    title = (data.get("title") or "").strip()
    description = (data.get("description") or "").strip()
    mode = _parse_access_mode(data)
    is_open, is_private = sc.mode_flags(mode)
    min_read, seq, pass_pct, live = _parse_progress_settings(data)
    if title:
        await asyncio.to_thread(
            db.execute,
            "UPDATE subjects SET title=?, description=?, is_open=?, is_private=?, access_mode=?, "
            "min_read_min=?, require_sequential=?, pass_percent=?, live_code_enabled=?, "
            "quizlet_url=?, premium_ignored=?, own_price=?, "
            "unit_sale_enabled=?, unit_price_stars=?, separate_rating=?, own_price_stars=?, "
            "own_access_days=?, own_benefits=? WHERE id=?",
            (title, description, is_open, is_private, mode, min_read, seq, pass_pct, live,
             _clean_url(data.get("quizlet_url")),
             1 if data.get("premium_ignored") == "on" else 0,
             (data.get("own_price") or "").strip()[:120],
             1 if data.get("unit_sale_enabled") == "on" else 0,
             int(data.get("unit_price_stars") or 0)
             if str(data.get("unit_price_stars") or "").strip().isdigit() else 0,
             1 if data.get("separate_rating") == "on" else 0,    # копия: свой рейтинг
             *_offer_fields(data),
             subject_id),
        )
        # Рейтинг общий на копии предмета: галочка меняет состав всех досок группы
        from services import gamification as _gm
        _gm.invalidate()
        # Тесты уроков приватного предмета автоматически приватны и в боте
        await asyncio.to_thread(_sync_subject_tests_privacy_sync, subject_id)
        # Переименовали предмет — переименовываем и его раздел в боте
        await asyncio.to_thread(_ensure_bot_category_sync, subject_id, title, 0)
        extra = ""
        if mode == sc.PREMIUM:
            changed = await asyncio.to_thread(_apply_premium_defaults_sync, subject_id)
            if changed:
                extra = (f"; уроков стало платными: {changed} — какие открыть "
                         f"бесплатно, отметьте кнопкой «Сделать бесплатным»")
        raise _back(data, "Предмет обновлён" + extra, _hier_url(subject_id))
    raise _back(data, "Предмет обновлён", _hier_url(subject_id))


async def admin_reorder_lessons(request: web.Request) -> web.Response:
    """Сохранить новый порядок уроков раздела (drag&drop). JSON: {order: [id, ...]}."""
    await _require_admin(request)
    section_id = int(request.match_info["section_id"])
    try:
        body = await request.json()
        order = [int(x) for x in (body.get("order") or [])]
    except Exception:
        return web.json_response({"ok": False}, status=400)

    def _save():
        for pos, lid in enumerate(order):
            db.execute(
                "UPDATE lessons SET sort_order=? WHERE id=? AND section_id=?",
                (pos, lid, section_id))
    await asyncio.to_thread(_save)
    return web.json_response({"ok": True})


# === Порядок и закрепление ===

def _move_row_sync(table: str, row_id: int, direction: str,
                   scope_col: str = "", scope_val=None) -> None:
    """Сдвинуть запись на шаг вверх или вниз внутри её списка.

    Меняем sort_order местами с соседом. Стрелки надёжнее drag&drop:
    на телефоне перетаскивание почти не работает.
    """
    where = f"{scope_col}=?" if scope_col else "1=1"
    args = (scope_val,) if scope_col else ()
    rows = db.fetchall(
        f"SELECT id, COALESCE(sort_order, 0) AS so FROM {table} "
        f"WHERE {where} ORDER BY sort_order, id", args)
    ids = [r["id"] for r in rows]
    if row_id not in ids:
        return
    i = ids.index(row_id)
    j = i - 1 if direction == "up" else i + 1
    if j < 0 or j >= len(ids):
        return
    ids[i], ids[j] = ids[j], ids[i]
    for pos, rid in enumerate(ids):
        db.execute(f"UPDATE {table} SET sort_order=? WHERE id=?", (pos, rid))


async def admin_move_subject(request: web.Request) -> web.Response:
    await _require_admin(request)
    subject_id = int(request.match_info["subject_id"])
    data = await request.post()
    direction = "up" if (data.get("dir") or "up") == "up" else "down"
    await asyncio.to_thread(_move_row_sync, "subjects", subject_id, direction)
    raise _back(data, "Порядок предметов изменён")


async def admin_move_section(request: web.Request) -> web.Response:
    await _require_admin(request)
    section_id = int(request.match_info["section_id"])
    data = await request.post()
    direction = "up" if (data.get("dir") or "up") == "up" else "down"

    def _run():
        row = db.fetchone("SELECT subject_id FROM sections WHERE id=?", (section_id,))
        if row:
            _move_row_sync("sections", section_id, direction,
                           "subject_id", row["subject_id"])
    await asyncio.to_thread(_run)
    raise _back(data, "Порядок разделов изменён")


async def admin_move_lesson(request: web.Request) -> web.Response:
    await _require_admin(request)
    lesson_id = int(request.match_info["lesson_id"])
    data = await request.post()
    direction = "up" if (data.get("dir") or "up") == "up" else "down"

    def _run():
        row = db.fetchone("SELECT section_id FROM lessons WHERE id=?", (lesson_id,))
        if row:
            _move_row_sync("lessons", lesson_id, direction,
                           "section_id", row["section_id"])
    await asyncio.to_thread(_run)
    raise _back(data, "Порядок уроков изменён")


async def admin_pin_subject(request: web.Request) -> web.Response:
    """Закрепить предмет — он встаёт первым в каталоге у всех учеников."""
    await _require_admin(request)
    subject_id = int(request.match_info["subject_id"])
    data = await request.post()

    def _run():
        cur = db.fetchone("SELECT COALESCE(is_pinned,0) AS p FROM subjects WHERE id=?",
                          (subject_id,))
        new = 0 if (cur and cur["p"]) else 1
        if new:
            # Закреплённый всегда один: иначе «первое место» теряет смысл
            db.execute("UPDATE subjects SET is_pinned=0")
        db.execute("UPDATE subjects SET is_pinned=? WHERE id=?", (new, subject_id))
    await asyncio.to_thread(_run)
    raise _back(data, "Закрепление обновлено")


def _delete_subject_cascade_sync(subject_id: int, actor=None, source="site") -> None:
    from services import trash as _tr
    _tr.trash_subject(subject_id, actor, source)


async def admin_delete_subject(request: web.Request) -> web.Response:
    actor, source = await _delete_actor(request)
    subject_id = int(request.match_info["subject_id"])
    await asyncio.to_thread(_delete_subject_cascade_sync, subject_id, actor, source)
    raise web.HTTPFound("/admin/learn?message=Предмет удалён")


async def admin_toggle_subject(request: web.Request) -> web.Response:
    await _require_admin(request)
    data = await request.post()
    subject_id = int(request.match_info["subject_id"])

    def _toggle():
        row = db.fetchone("SELECT status FROM subjects WHERE id=?", (subject_id,))
        new_status = "hidden" if row["status"] == "active" else "active"
        db.execute("UPDATE subjects SET status=? WHERE id=?", (new_status, subject_id))

    await asyncio.to_thread(_toggle)
    raise _back(data, "Статус предмета изменён")


def _sync_subject_tests_privacy_sync(subject_id: int) -> None:
    """Приватность предмета → приватность тестов его уроков в боте.
    Тест приватного предмета (или платного урока) не должен светиться в общем
    каталоге бота — помечаем is_private=1. Публичный предмет: приватность
    остаётся только у тестов платных уроков."""
    subject = db.fetchone("SELECT is_private FROM subjects WHERE id=?", (subject_id,))
    if not subject:
        return
    rows = db.fetchall(
        "SELECT l.test_id, l.is_paid FROM lessons l "
        "JOIN sections s ON s.id = l.section_id "
        "WHERE s.subject_id=? AND l.test_id IS NOT NULL",
        (subject_id,),
    )
    for r in rows:
        private = 1 if (subject["is_private"] or r["is_paid"]) else 0
        db.execute("UPDATE tests SET is_private=? WHERE id=?", (private, r["test_id"]))


def _parse_bulk_idents(text: str, limit: int = 100) -> list:
    """@username / tg_id через запятую, пробел или перенос строки. Максимум limit штук."""
    import re
    raw = re.split(r"[,\s\n]+", text or "")
    seen = set()
    out = []
    for r in raw:
        r = r.strip()
        if not r:
            continue
        key = r.lower().lstrip("@")
        if key in seen:
            continue
        seen.add(key)
        out.append(r)
        if len(out) >= limit:
            break
    return out


def _grant_subject_access_bulk_sync(subject_id: int, idents: list, days: int, granted_by: int) -> dict:
    expires_at = None
    if days > 0:
        expires_at = (datetime.utcnow() + timedelta(days=days)).isoformat(timespec="seconds")
    granted, pending = [], []
    from services import pending_access_service as pas
    for ident in idents:
        user = utils.find_user_by_arg(ident)
        if not user:
            # Не запускал бота — кладём в резерв: доступ применится сам при /start
            uname = ident.lstrip("@").strip()
            if uname and not uname.isdigit():
                pas.add_pending(uname, "subject", subject_id, days, granted_by)
                pending.append(ident)
            continue
        db.execute(
            "INSERT INTO subject_access (subject_id, user_tg_id, expires_at, granted_by_admin) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(subject_id, user_tg_id) DO UPDATE SET expires_at=excluded.expires_at",
            (subject_id, user["tg_id"], expires_at, granted_by),
        )
        granted.append(ident)
    return {"granted": granted, "pending": pending, "not_found": []}


async def admin_revoke_access(request: web.Request) -> web.Response:
    """Забрать доступ у отмеченных галочками пользователей."""
    await _require_admin(request)
    subject_id = int(request.match_info["subject_id"])
    data = await request.post()
    tg_ids = [v for v in data.getall("revoke_tg_id", []) if str(v).isdigit()]
    if not tg_ids:
        raise _back(data, "Никто не выбран")

    def _revoke():
        for tid in tg_ids:
            db.execute(
                "DELETE FROM subject_access WHERE subject_id=? AND user_tg_id=?",
                (subject_id, int(tid)),
            )
            # Отзыв доступа = конспекты этого предмета в Telegram надо забрать.
            # Помечаем к немедленному удалению (фоновая задача бота их сотрёт).
            db.execute(
                "UPDATE note_messages SET sent_at='2000-01-01T00:00:00' "
                "WHERE deleted=0 AND chat_id=? AND lesson_id IN ("
                "  SELECT l.id FROM lessons l JOIN sections s ON s.id=l.section_id"
                "  WHERE s.subject_id=?)",
                (int(tid), subject_id),
            )

    await asyncio.to_thread(_revoke)
    from urllib.parse import quote
    raise _back(data, f"Доступ забран: {len(tg_ids)}")


async def admin_grant_access(request: web.Request) -> web.Response:
    tg_id = await _require_admin(request)
    subject_id = int(request.match_info["subject_id"])
    data = await request.post()
    target_raw = (data.get("user_tg_id") or "").strip()
    days_raw = (data.get("days") or "0").strip()

    idents = _parse_bulk_idents(target_raw, limit=100)
    if not idents:
        raise _back(data, "Не указан ни один @username или ID")

    days = int(days_raw) if days_raw.isdigit() else 0
    result = await asyncio.to_thread(
        _grant_subject_access_bulk_sync, subject_id, idents, days, tg_id
    )
    msg = f"Доступ выдан: {len(result['granted'])}"
    if result.get("pending"):
        msg += (f"; в резерве до /start: {len(result['pending'])} "
                f"(получат доступ автоматически при первом запуске бота)")
    from urllib.parse import quote
    raise _back(data, msg)


# === Админка: разделы ===

async def admin_create_section(request: web.Request) -> web.Response:
    await _require_admin(request)
    subject_id = int(request.match_info["subject_id"])
    data = await request.post()
    title = (data.get("title") or "").strip()
    if title:
        await asyncio.to_thread(
            db.execute,
            "INSERT INTO sections (subject_id, title) VALUES (?, ?)",
            (subject_id, title),
        )
    raise _back(data, "Раздел создан")


async def admin_edit_section(request: web.Request) -> web.Response:
    await _require_admin(request)
    section_id = int(request.match_info["section_id"])
    data = await request.post()
    title = (data.get("title") or "").strip()
    raw_price = str(data.get("price_stars") or "").strip()
    price = int(raw_price) if raw_price.isdigit() else None
    sale_on = 1 if data.get("sale_enabled") == "on" else 0

    def _save():
        if title:
            db.execute("UPDATE sections SET title=? WHERE id=?", (title, section_id))
        # Цена раздела: пусто = считать от цены предмета; число = своя цена
        db.execute("UPDATE sections SET price_stars=?, sale_enabled=? WHERE id=?",
                   (price, sale_on, section_id))
    await asyncio.to_thread(_save)
    raise _back(data, "Раздел обновлён")


def _delete_section_cascade_sync(section_id: int, actor=None, source="site") -> None:
    from services import trash as _tr
    _tr.trash_section(section_id, actor, source)


async def admin_delete_section(request: web.Request) -> web.Response:
    actor, source = await _delete_actor(request)
    data = await request.post()
    section_id = int(request.match_info["section_id"])
    await asyncio.to_thread(_delete_section_cascade_sync, section_id, actor, source)
    raise _back(data, "Раздел удалён")


# === Админка: уроки (создание -> либо сразу, либо через превью теста) ===

def _video_from_post_sync(data) -> tuple:
    """(video_url, youtube_id) из полей формы video_mode/video_file/video_youtube_url."""
    video_mode = data.get("video_mode") or "none"
    if video_mode == "youtube":
        yt_id = video.extract_youtube_id((data.get("video_youtube_url") or "").strip())
        return None, yt_id
    if video_mode == "upload":
        field = data.get("video_file")
        if field is not None and hasattr(field, "file"):
            raw = field.file.read()
            if raw:
                return video.save_uploaded_video(raw, field.filename or "video.mp4"), None
    return None, None


def _test_text_from_upload_sync(data) -> Optional[str]:
    """Файл .txt или .pdf с тестом вместо вставки текста вручную — тот же формат вопросов."""
    field = data.get("test_file")
    if field is None or not hasattr(field, "file"):
        return None
    file_bytes = field.file.read()
    if not file_bytes:
        return None
    ext = (field.filename or "").rsplit(".", 1)[-1].lower()
    if ext == "pdf":
        return lesson_import.extract_text_from_pdf(file_bytes)
    return file_bytes.decode("utf-8", errors="replace")


def _content_from_upload_sync(data) -> Optional[str]:
    """Если в форме приложен .docx/.pdf с конспектом — вытаскивает из него текст."""
    field = data.get("content_file")
    if field is None or not hasattr(field, "file"):
        return None
    file_bytes = field.file.read()
    if not file_bytes:
        return None
    return lesson_import.extract_lesson_content_from_upload(field.filename, file_bytes)


def _lessons_image_dir():
    d = Path(config.DB_PATH).resolve().parent / "uploads" / "lessons"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _save_lesson_images_sync(lesson_id: int, data, max_files: int = 40) -> int:
    """Сохраняет приложенные к уроку фото (несколько) в uploads/lessons и БД.
    Возвращает число сохранённых."""
    import uuid as _uuid
    fields = [f for f in data.getall("lesson_images", []) if hasattr(f, "file")]
    if not fields:
        return 0
    last = db.fetchone(
        "SELECT COALESCE(MAX(sort_order), 0) AS m FROM lesson_images WHERE lesson_id=?",
        (lesson_id,))
    order = (last["m"] if last else 0) or 0
    saved = 0
    for field in fields[:max_files]:
        raw = field.file.read()
        if not raw:
            continue
        ext = Path(field.filename or "").suffix.lower() or ".jpg"
        if ext not in (".jpg", ".jpeg", ".png", ".webp", ".gif"):
            ext = ".jpg"
        name = f"{_uuid.uuid4().hex}{ext}"
        (_lessons_image_dir() / name).write_bytes(raw)
        order += 1
        db.execute(
            "INSERT INTO lesson_images (lesson_id, image_path, sort_order) VALUES (?, ?, ?)",
            (lesson_id, f"/uploads/lessons/{name}", order))
        saved += 1
    return saved


def _lesson_images_sync(lesson_id: int) -> list:
    rows = db.fetchall(
        "SELECT * FROM lesson_images WHERE lesson_id=? ORDER BY sort_order, id",
        (lesson_id,))
    return [dict(r) for r in rows]


async def admin_create_lesson(request: web.Request) -> web.Response:
    tg_id = await _require_admin(request)
    section_id = int(request.match_info["section_id"])
    data = await request.post()
    title = (data.get("title") or "").strip()
    description = (data.get("description") or "").strip()
    content_html = (data.get("content") or "").strip()
    try:
        extracted = await asyncio.to_thread(_content_from_upload_sync, data)
        if extracted:
            content_html = extracted
    except Exception as e:
        raise web.HTTPFound(
            f"/admin/learn?message=Не удалось прочитать файл конспекта: {e}"
        )
    test_mode = data.get("test_mode") or "none"
    test_text = data.get("test_text") or ""
    zip_bytes = None
    zip_field = data.get("test_zip")
    if zip_field is not None and hasattr(zip_field, "file"):
        zip_bytes = zip_field.file.read()
    if test_mode == "file":
        uploaded_text = await asyncio.to_thread(_test_text_from_upload_sync, data)
        if uploaded_text:
            test_text = uploaded_text
        test_mode = "text"
    video_url, youtube_id = await asyncio.to_thread(_video_from_post_sync, data)
    is_paid = 1 if data.get("is_paid") == "on" else 0
    _raw_price = str(data.get("price_stars") or "").strip()
    _price_stars = int(_raw_price) if _raw_price.isdigit() else None
    if not is_paid and await asyncio.to_thread(_section_is_premium_sync, section_id):
        is_paid = 1   # в режиме «Премиум» уроки платные по умолчанию
    is_zachet = 1 if data.get("is_zachet") == "on" else 0

    if not title:
        raise _back(data, "Не указано название урока", _hier_url(None, section_id))

    # Зачёт — особый урок без теста/конспекта, банк вопросов настраивается отдельно
    if is_zachet:
        def _insert_zachet():
            db.execute(
                "INSERT INTO lessons (section_id, title, description, is_paid, is_zachet) "
                "VALUES (?, ?, ?, ?, 1)",
                (section_id, title, description, is_paid))
            return db.fetchone("SELECT last_insert_rowid() AS id")["id"]
        lid = await asyncio.to_thread(_insert_zachet)
        raise web.HTTPFound(f"/admin/learn/lessons/{lid}/zachet?message=Зачёт создан — импортируйте вопросы")

    if test_mode == "none" or (test_mode == "text" and not test_text.strip()) or \
            (test_mode == "zip" and not zip_bytes):
        def _insert_and_images():
            db.execute(
                "INSERT INTO lessons (section_id, title, description, content_html, video_url, "
                "youtube_id, is_paid, price_stars) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (section_id, title, description, content_html, video_url, youtube_id, is_paid,
                 _price_stars))
            lid = db.fetchone("SELECT last_insert_rowid() AS id")["id"]
            _save_lesson_images_sync(lid, data)
        await asyncio.to_thread(_insert_and_images)
        raise _back(data, "Урок создан", _hier_url(None, section_id))

    draft_id = await asyncio.to_thread(
        _create_draft_sync, tg_id, section_id, None, title, description, content_html,
        test_mode, test_text, zip_bytes, video_url, youtube_id, is_paid,
    )
    raise web.HTTPFound(f"/admin/learn/drafts/{draft_id}")


def _create_draft_sync(admin_tg_id: int, section_id: int, lesson_id: Optional[int],
                        title: str, description: str, content: str,
                        test_mode: str, test_text: str, zip_bytes,
                        video_url: Optional[str] = None, youtube_id: Optional[str] = None,
                        is_paid: int = 0) -> int:
    if test_mode == "text":
        questions, errors = lesson_import.parse_draft_from_text(test_text)
    else:
        questions, errors = lesson_import.parse_draft_from_zip(zip_bytes)

    db.execute(
        "INSERT INTO lesson_test_drafts (admin_tg_id, section_id, lesson_id, lesson_title, "
        "lesson_description, lesson_content, questions_json, errors_json, video_url, youtube_id, "
        "is_paid) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (admin_tg_id, section_id, lesson_id, title, description, content,
         json.dumps(questions, ensure_ascii=False), json.dumps(errors, ensure_ascii=False),
         video_url, youtube_id, is_paid),
    )
    return db.fetchone("SELECT last_insert_rowid() AS id")["id"]


def _get_draft_sync(draft_id: int) -> Optional[dict]:
    row = db.fetchone("SELECT * FROM lesson_test_drafts WHERE id=?", (draft_id,))
    if not row:
        return None
    row = dict(row)
    row["questions"] = json.loads(row["questions_json"])
    row["errors"] = json.loads(row["errors_json"])
    return row


async def admin_view_draft(request: web.Request) -> web.Response:
    await _require_admin(request)
    draft_id = int(request.match_info["draft_id"])
    draft = await asyncio.to_thread(_get_draft_sync, draft_id)
    if draft is None:
        raise web.HTTPNotFound()
    context = await auth.nav_context(request)
    context["draft"] = draft
    context["questions_count"] = len(draft["questions"])
    context["preview_questions"] = draft["questions"][:15]
    return aiohttp_jinja2.render_template("admin_import_preview.html", request, context)


def _confirm_draft_sync(draft_id: int, admin_tg_id: int, settings: dict) -> str:
    draft = _get_draft_sync(draft_id)
    if not draft:
        return "Черновик не найден (возможно, уже подтверждён)"
    if not draft["questions"]:
        return "Нельзя подтвердить: не распознано ни одного вопроса"

    test_id = lesson_import.finalize_test(
        f"Тест: {draft['lesson_title']}", admin_tg_id, draft["questions"], settings
    )

    if draft["lesson_id"]:
        old = db.fetchone("SELECT test_id FROM lessons WHERE id=?", (draft["lesson_id"],))
        if old and old["test_id"]:
            from services import trash as _tr
            _tr.trash_test(old["test_id"], admin_tg_id, "site", note="заменён новым тестом")
        db.execute("UPDATE lessons SET test_id=? WHERE id=?", (test_id, draft["lesson_id"]))
    else:
        db.execute(
            "INSERT INTO lessons (section_id, title, description, content_html, test_id, "
            "video_url, youtube_id, is_paid) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (draft["section_id"], draft["lesson_title"], draft["lesson_description"],
             draft["lesson_content"], test_id, draft.get("video_url"), draft.get("youtube_id"),
             draft.get("is_paid") or 0),
        )

    db.execute("DELETE FROM lesson_test_drafts WHERE id=?", (draft_id,))
    # Новый тест урока наследует приватность предмета/платность урока в боте
    sec = db.fetchone("SELECT subject_id FROM sections WHERE id=?", (draft["section_id"],))
    if sec:
        _sync_subject_tests_privacy_sync(sec["subject_id"])
    added = len(draft["questions"])
    errs = len(draft["errors"])
    return f"Урок сохранён. Вопросов добавлено: {added}" + (f", ошибок формата: {errs}" if errs else "")


async def admin_confirm_draft(request: web.Request) -> web.Response:
    tg_id = await _require_admin(request)
    draft_id = int(request.match_info["draft_id"])
    data = await request.post()
    settings = {
        "show_correct": data.get("show_correct") == "on",
        "show_results": data.get("show_results") == "on",
        "attempts_limit": data.get("attempts_limit") or 0,
        "time_per_question": data.get("time_per_question") or 0,
        "shuffle_questions": data.get("shuffle_questions") == "on",
        "shuffle_options": data.get("shuffle_options") == "on",      # v123
    }
    sec_id = (await asyncio.to_thread(
        db.fetchone, "SELECT section_id FROM lesson_test_drafts WHERE id=?", (draft_id,))
        or {}).get("section_id")
    message = await asyncio.to_thread(_confirm_draft_sync, draft_id, tg_id, settings)
    from urllib.parse import quote as _q
    back = _hier_url(None, sec_id) if sec_id else "/admin/learn"
    raise web.HTTPFound(back + ("&" if "?" in back else "?") + "message=" + _q(message))


async def admin_cancel_draft(request: web.Request) -> web.Response:
    await _require_admin(request)
    draft_id = int(request.match_info["draft_id"])
    sec_id = (await asyncio.to_thread(
        db.fetchone, "SELECT section_id FROM lesson_test_drafts WHERE id=?", (draft_id,))
        or {}).get("section_id")
    await asyncio.to_thread(db.execute, "DELETE FROM lesson_test_drafts WHERE id=?", (draft_id,))
    back = _hier_url(None, sec_id) if sec_id else "/admin/learn"
    raise web.HTTPFound(back + ("&" if "?" in back else "?") + "message=Импорт отменён")


# === Админка: страница редактирования урока ===

def _lesson_edit_data_sync(lesson_id: int) -> Optional[dict]:
    lesson = db.fetchone("SELECT * FROM lessons WHERE id=?", (lesson_id,))
    if not lesson:
        return None
    test = None
    if lesson["test_id"]:
        test = db.fetchone("SELECT * FROM tests WHERE id=?", (lesson["test_id"],))
        if test:
            test = dict(test)
            test["questions_count"] = db.fetchone(
                "SELECT COUNT(*) AS c FROM questions WHERE test_id=?", (lesson["test_id"],))["c"]
    # Крошки: к какому предмету/разделу вернуться после сохранения
    sec = db.fetchone("SELECT * FROM sections WHERE id=?", (lesson["section_id"],))
    subj = db.fetchone("SELECT id, title FROM subjects WHERE id=?",
                       (sec["subject_id"],)) if sec else None
    out = {"lesson": dict(lesson), "test": test,
           "lesson_images": _lesson_images_sync(lesson_id),
           "section": dict(sec) if sec else None,
           "subject": dict(subj) if subj else None,
           "back_url": _hier_url(sec["subject_id"], sec["id"]) if sec else "/admin/learn"}
    # Старый ярлык (до v69): контент пока общий с оригиналом — одна кнопка
    # делает его независимым. Новые копии независимы сразу.
    out["is_copy"] = bool(lesson["original_id"])
    from services import copy_compare as _cmp
    out["copy_info"] = _cmp.lesson_info(dict(lesson))
    out["copy_diff"] = None
    if out["copy_info"]:
        try:
            out["copy_diff"] = _cmp.lesson_diff(lesson_id)
        except Exception as e:
            logger.warning("сравнение урока-копии %s: %s", lesson_id, e)
    # Что за файл рабочей тетради сейчас прикреплён (для карточки в админке)
    from services import workbook_service as _wb
    _info = _wb.get(lesson_id)
    if _info:
        _info["size_label"] = _wb.size_label(_info.get("size") or 0)
    out["workbook"] = _info
    if out["is_copy"]:
        real_id = sc.orig_lesson_id(lesson_id)
        orig = db.fetchone("SELECT id, title FROM lessons WHERE id=?", (real_id,))
        out["orig_lesson"] = dict(orig) if orig else None
        merged = sc.resolve_lesson(lesson)
        out["test"] = None
        if merged.get("test_id"):
            t = db.fetchone("SELECT * FROM tests WHERE id=?", (merged["test_id"],))
            if t:
                t = dict(t)
                t["questions_count"] = db.fetchone(
                    "SELECT COUNT(*) AS c FROM questions WHERE test_id=?",
                    (merged["test_id"],))["c"]
                out["test"] = t
        out["lesson_images"] = _lesson_images_sync(real_id)
    # Журнал: последние 10 открытий именно этого конспекта
    out["note_views"] = _notes_log_sync(lesson_id=lesson_id, limit=10)
    out["note_views_total"] = (db.fetchone(
        "SELECT COUNT(*) AS c FROM lesson_note_log WHERE lesson_id IN (?,?)",
        (lesson_id, sc.orig_lesson_id(lesson_id))) or {"c": 0})["c"]
    return out


async def admin_lesson_edit_page(request: web.Request) -> web.Response:
    tg_id = await _require_admin(request)
    lesson_id = int(request.match_info["lesson_id"])
    data = await asyncio.to_thread(_lesson_edit_data_sync, lesson_id)
    if data is None:
        raise web.HTTPNotFound()

    def _blocks_ctx():
        from services import lesson_blocks as _lb
        from services import interactive as _it
        real = sc.orig_lesson_id(lesson_id)
        return {"blocks": _lb.list_blocks(real), "blocks_lesson_id": real,
                "ia_tasks": [{"id": t["id"], "title": t["title"], "status": t["status"],
                              "subject": t.get("subject") or "", "topic": t.get("topic") or ""}
                             for t in _it.list_all()],
                "lesson_choices": _lb.lesson_choices(),
                "can_ia": utils.can_manage_interactive(tg_id)}
    try:
        data.update(await asyncio.to_thread(_blocks_ctx))
    except Exception as e:
        logger.warning("блоки в админке урока %s: %s", lesson_id, e)
        data.update({"blocks": [], "ia_tasks": [], "lesson_choices": [], "can_ia": False})
    data.update(await auth.nav_context(request))
    data["message"] = request.query.get("message")
    data["error"] = request.query.get("error")
    from webapp import lesson_materials_web as _lm
    data.update(await asyncio.to_thread(_lm.links_ctx_sync, lesson_id))
    return aiohttp_jinja2.render_template("admin_lesson_edit.html", request, data)


async def admin_edit_lesson(request: web.Request) -> web.Response:
    tg_id = await _require_admin(request)
    lesson_id = int(request.match_info["lesson_id"])
    data = await request.post()
    title = (data.get("title") or "").strip()
    description = (data.get("description") or "").strip()
    content_html = (data.get("content") or "").strip()
    try:
        extracted = await asyncio.to_thread(_content_from_upload_sync, data)
        if extracted:
            content_html = extracted
    except Exception as e:
        raise web.HTTPFound(
            f"/admin/learn/lessons/{lesson_id}/edit?message=Не удалось прочитать файл конспекта: {e}"
        )
    status = "open" if data.get("status") == "on" else "closed"
    is_paid = 1 if data.get("is_paid") == "on" else 0
    # Снятая галочка «платный» = админ вручную открыл урок бесплатно.
    # Запоминаем, чтобы переключение предмета в «Премиум» его не заперло.
    free_override = 0 if is_paid else 1
    quizlet_url = _clean_url(data.get("quizlet_url"))
    # Своя цена урока в Stars (пусто — общая цена предмета). Раньше это поле
    # не читалось, а имя было не определено — сохранение урока падало.
    _raw_price = str(data.get("price_stars") or "").strip()
    _price_stars = int(_raw_price) if _raw_price.isdigit() else None

    video_mode = data.get("video_mode") or "keep"
    if video_mode == "keep":
        video_url, youtube_id = None, None
        update_video = False
    elif video_mode == "remove":
        from services import trash as _tr
        await asyncio.to_thread(_tr.trash_video, lesson_id, tg_id, "site")
        video_url, youtube_id = None, None
        update_video = True
    else:
        video_url, youtube_id = await asyncio.to_thread(_video_from_post_sync, data)
        update_video = True

    # Рабочая тетрадь: прикрепить новый файл или убрать прежний
    from services import workbook_service as _wb
    wb_msg = ""
    if (data.get("workbook_remove") or "") == "on":
        from services import trash as _tr
        await asyncio.to_thread(_tr.trash_workbook, lesson_id, tg_id, "site")
        wb_msg = " Рабочая тетрадь перемещена в корзину на 48 часов."
    else:
        field = data.get("workbook_file")
        if field is not None and hasattr(field, "file"):
            raw = field.file.read()
            if raw:
                ok_wb, msg_wb = await asyncio.to_thread(
                    _wb.save, lesson_id, raw, field.filename or "workbook.pdf")
                wb_msg = " " + msg_wb

    if title:
        if update_video:
            await asyncio.to_thread(
                db.execute,
                "UPDATE lessons SET title=?, description=?, content_html=?, status=?, is_paid=?, "
                "video_url=?, youtube_id=?, free_override=?, quizlet_url=?, price_stars=? WHERE id=?",
                (title, description, content_html, status, is_paid, video_url, youtube_id,
                 free_override, quizlet_url, _price_stars, lesson_id),
            )
        else:
            await asyncio.to_thread(
                db.execute,
                "UPDATE lessons SET title=?, description=?, content_html=?, status=?, is_paid=?, "
                "free_override=?, quizlet_url=?, price_stars=? WHERE id=?",
                (title, description, content_html, status, is_paid, free_override,
                 quizlet_url, _price_stars, lesson_id),
            )
        if data.get("platforms") is not None:
            from services import platforms as _pf
            await asyncio.to_thread(db.execute, "UPDATE lessons SET platforms=?, share_enabled=? WHERE id=?",
                                    (_pf.norm(data.get("platforms")), 1 if data.get("share_enabled") else 0, lesson_id))
        # Приложенные фото конспекта (несколько, до 40) — добавляем к уроку
        await asyncio.to_thread(_save_lesson_images_sync, lesson_id, data)

        def _sync_privacy():
            row = db.fetchone(
                "SELECT s.subject_id FROM lessons l JOIN sections s ON s.id=l.section_id WHERE l.id=?",
                (lesson_id,))
            if row:
                _sync_subject_tests_privacy_sync(row["subject_id"])
        await asyncio.to_thread(_sync_privacy)
    from urllib.parse import quote as _q
    invalidate_catalog_cache()     # правка урока должна быть видна ученикам сразу
    raise web.HTTPFound(
        f"/admin/learn/lessons/{lesson_id}/edit?message={_q('Урок обновлён.' + wb_msg)}")


async def admin_grant_lesson_access(request: web.Request) -> web.Response:
    tg_id = await _require_admin(request)
    lesson_id = int(request.match_info["lesson_id"])
    data = await request.post()
    target_raw = (data.get("user_tg_id") or "").strip()
    if not target_raw.isdigit():
        raise web.HTTPFound(f"/admin/learn/lessons/{lesson_id}/edit?message=Некорректный Telegram ID")
    target_tg_id = int(target_raw)
    await asyncio.to_thread(
        db.execute,
        "INSERT INTO lesson_access (lesson_id, user_tg_id, granted_by_admin) VALUES (?, ?, ?) "
        "ON CONFLICT(lesson_id, user_tg_id) DO NOTHING",
        (lesson_id, target_tg_id, tg_id),
    )
    raise web.HTTPFound(f"/admin/learn/lessons/{lesson_id}/edit?message=Доступ к уроку выдан")


async def admin_save_settings(request: web.Request) -> web.Response:
    await _require_admin(request)
    data = await request.post()
    contact = (data.get("site_contact_username") or "").strip().lstrip("@")
    benefits = (data.get("premium_benefits_text") or "").strip()
    chat_url = (data.get("applicant_chat_url") or "").strip()
    ent_date = (data.get("ent_exam_date") or "").strip()

    def _save():
        for key, value in (
            ("site_contact_username", contact),
            ("premium_benefits_text", benefits),
            ("applicant_chat_url", chat_url),
            ("ent_exam_date", ent_date),
        ):
            db.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )

    await asyncio.to_thread(_save)
    raise web.HTTPFound("/admin/learn?message=Настройки сохранены")


# === Приватные тесты (отдельная вкладка, доступ не связан с оплатой) ===
# Переиспользуем схему бота: tests.is_private=1 + таблица private_test_access
# (test_id, user_tg_id, expires_at) — доступ туда выдаёт админ и в боте, и тут.

def _has_private_test_access_sync(test_id: int, tg_id: int) -> bool:
    row = db.fetchone(
        "SELECT expires_at FROM private_test_access WHERE test_id=? AND user_tg_id=?",
        (test_id, tg_id),
    )
    if not row:
        return False
    return utils.deadline_active(row["expires_at"])


def _list_private_tests_sync(tg_id: int) -> list:
    rows = db.fetchall(
        """SELECT t.*, pta.expires_at AS access_expires_at
           FROM tests t JOIN private_test_access pta ON pta.test_id = t.id
           WHERE t.is_private=1 AND t.status='active' AND pta.user_tg_id=?
           ORDER BY t.id DESC""",
        (tg_id,),
    )
    result = []
    for r in rows:
        r = dict(r)
        if not utils.deadline_active(r["access_expires_at"]):
            continue  # доступ истёк
        result.append(r)
    return result


async def private_tests_index(request: web.Request) -> web.Response:
    tg_id = await _require_login(request)
    tests = await asyncio.to_thread(_list_private_tests_sync, tg_id)
    context = await auth.nav_context(request)
    context["tests"] = tests
    return aiohttp_jinja2.render_template("private_tests.html", request, context)


def _start_private_test_attempt_sync(test_id: int, tg_id: int) -> Optional[dict]:
    test = db.fetchone("SELECT * FROM tests WHERE id=? AND is_private=1 AND status='active'", (test_id,))
    if not test or not _has_private_test_access_sync(test_id, tg_id):
        return None

    user = utils.get_user_by_tg(tg_id)
    user_id = user["id"]

    # Переключатель «Разрешить прохождение на сайте»: выключен явно — новые
    # попытки на сайте не создаём (начатую попытку продолжить можно, она выше).
    if test["allow_web"] is not None and not test["allow_web"]:
        return {"web_disabled": True}

    limit = test["attempts_limit"] or 0
    if limit:
        used = db.fetchone(
            "SELECT COUNT(*) AS c FROM test_attempts "
            "WHERE user_id=? AND test_id=? AND status='finished' "
            "AND COALESCE(publication_id, 0)=0",
            (user_id, test_id),
        )["c"]
        if used >= limit:
            return {"blocked": True}

    questions = db.fetchall(
        "SELECT id, text, web_image_path FROM questions WHERE test_id=? ORDER BY order_num, id",
        (test_id,),
    )
    questions = [dict(q) for q in questions]
    if test["shuffle_questions"]:
        random.shuffle(questions)
    q_ids = [q["id"] for q in questions]

    db.execute(
        "INSERT INTO test_attempts (user_id, test_id, question_order, status, is_counted) "
        "VALUES (?, ?, ?, 'in_progress', 1)",
        (user_id, test_id, json.dumps(q_ids)),
    )
    attempt_id = db.fetchone("SELECT last_insert_rowid() AS id")["id"]

    questions_out = []
    for q in questions:
        opts = db.fetchall(
            "SELECT id, text, image_path FROM question_options WHERE question_id=? ORDER BY order_num, id",
            (q["id"],),
        )
        opts = [dict(o) for o in opts]
        if test["shuffle_options"]:
            random.shuffle(opts)
        questions_out.append({
            "id": q["id"], "text": q["text"], "web_image_path": q["web_image_path"],
            "options": opts,
        })

    return {
        "attempt_id": attempt_id,
        "lesson": {"id": None, "title": test["title"]},
        "questions": questions_out,
        "time_per_question": test["time_per_question"] or 0,
        "show_correct": bool(test["show_correct"]),
    }


async def private_test_start(request: web.Request) -> web.Response:
    tg_id = await _require_login(request)
    test_id = int(request.match_info["test_id"])
    data = await asyncio.to_thread(_start_private_test_attempt_sync, test_id, tg_id)
    if data is None:
        raise web.HTTPNotFound(text="Тест не найден или нет доступа")
    if data.get("blocked"):
        raise web.HTTPFound("/private-tests?error=attempts_exceeded")
    if data.get("web_disabled"):
        raise web.HTTPFound("/private-tests?error=web_disabled")
    data.update(await auth.nav_context(request))
    data["questions_json"] = json.dumps(data["questions"], ensure_ascii=False)
    data["answered_json"] = "{}"
    data["is_resume"] = False
    data["watermark_svg"] = await asyncio.to_thread(_watermark_svg_sync, tg_id)
    return aiohttp_jinja2.render_template("learn_test.html", request, data)


# === Бэкап: скачать полную резервную копию из админки сайта ===

def _build_backup_zip_sync() -> str:
    """Полный бэкап: сам файл базы (через sqlite backup API — безопасно при
    работающем боте) + JSON-выгрузки (совместимы с восстановлением в боте)
    + загруженные на сайт файлы (картинки вопросов, видео уроков)."""
    import sqlite3
    import tempfile
    import zipfile

    ts = datetime.now(ALMATY).strftime("%Y-%m-%d_%H%M")
    tmpdir = tempfile.mkdtemp(prefix="site_backup_")
    db_copy = os.path.join(tmpdir, "bot.db")

    # Быстрый снимок файла БД под коротким локом (не поблочный backup)
    db.snapshot_to(db_copy)

    zip_path = os.path.join(tmpdir, f"backup_{ts}.zip")
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        # bot.db — единственный источник правды для восстановления сайта (в нём
        # ВСЕ данные). Раньше рядом клали ещё backup.json/users.json (по ~10-20МБ,
        # чистое дублирование содержимого bot.db) — из-за них файл раздувался до
        # 80+МБ и бился при скачивании. Убрали: восстановление берёт только bot.db.
        zf.write(db_copy, "bot.db")
        uploads_root = Path(config.DB_PATH).resolve().parent / "uploads"
        if uploads_root.exists():
            for p in uploads_root.rglob("*"):
                if p.is_file():
                    zf.write(p, f"uploads/{p.relative_to(uploads_root)}")
    os.remove(db_copy)
    return zip_path


def drop_backup_tmp(zip_path: str) -> None:
    """Удалить временную папку бэкапа (архив и его части) после отправки.
    Раньше они оставались во временной папке сервера до перезапуска: по ~700 МБ
    за каждый бэкап, а Railway считает такие файлы занятой памятью."""
    import shutil
    if not zip_path:
        return
    d = os.path.dirname(os.path.abspath(zip_path))
    if os.path.basename(d).startswith("site_backup_"):
        shutil.rmtree(d, ignore_errors=True)
    else:
        try:
            os.remove(zip_path)
        except OSError:
            pass


async def admin_download_backup(request: web.Request) -> web.Response:
    await _require_admin(request)
    zip_path = await asyncio.to_thread(_build_backup_zip_sync)
    # octet-stream + attachment: Safari не считает файл «безопасным» и НЕ
    # распаковывает его автоматически в папку — скачивается именно .zip
    resp = web.FileResponse(zip_path, headers={
        "Content-Type": "application/octet-stream",
        "Content-Disposition":
            f'attachment; filename="{os.path.basename(zip_path)}"',
        "X-Content-Type-Options": "nosniff",
    })
    try:
        await resp.prepare(request)          # файл целиком уходит здесь
        await resp.write_eof()
    finally:
        await asyncio.to_thread(drop_backup_tmp, zip_path)
    return resp


# === Восстановление из бэкапа (заливка кусками ≤15МБ — обходит лимит запроса) ===

def _restore_upload_path(tg_id: int) -> str:
    import tempfile
    return os.path.join(tempfile.gettempdir(), f"smartent_restore_{tg_id}.zip")


async def admin_backup_upload_chunk(request: web.Request) -> web.Response:
    tg_id = await _require_admin(request)
    index = int(request.query.get("index", "0"))
    total = int(request.query.get("total", "1"))
    body = await request.read()
    base = _restore_upload_path(tg_id)

    def _write():
        # Каждый кусок пишется в СВОЙ part-файл (wb). Повторная отправка того же
        # куска (ретрай на слабой сети) просто перезаписывает его — без задвоения,
        # из-за которого архив становился битым («Bad magic number»).
        if index == 0:
            for old in glob.glob(base + ".part*"):
                try:
                    os.remove(old)
                except OSError:
                    pass
            try:
                os.remove(base)
            except OSError:
                pass
        with open(f"{base}.part{index}", "wb") as f:
            f.write(body)
        # Когда пришёл последний кусок — склеиваем строго по индексам
        if index == total - 1:
            with open(base, "wb") as out:
                for i in range(total):
                    part = f"{base}.part{i}"
                    if not os.path.exists(part):
                        raise IOError(f"пропущен кусок {i}")
                    with open(part, "rb") as pf:
                        shutil.copyfileobj(pf, out)
                    os.remove(part)
            return os.path.getsize(base)
        return os.path.getsize(f"{base}.part{index}")

    try:
        size = await asyncio.to_thread(_write)
    except Exception as e:
        return web.json_response({"ok": False, "error": str(e)}, status=500)
    return web.json_response({"ok": True, "received": size})


def _restore_backup_sync(zip_path: str) -> str:
    """Полное восстановление: база через sqlite backup API (безопасно в живом
    процессе — атомарно замещает всё содержимое) + файлы uploads."""
    import sqlite3
    import tempfile
    import zipfile

    import shutil

    if not zipfile.is_zipfile(zip_path):
        return ("Файл повреждён или это не ZIP. Скачайте бэкап заново кнопкой "
                "«Скачать полный бэкап» и загрузите его целиком, не распаковывая.")
    tmp = tempfile.mkdtemp(prefix="restore_")
    try:
        zf = zipfile.ZipFile(zip_path)
    except zipfile.BadZipFile:
        return ("Файл не читается как ZIP. Скачайте бэкап заново и загрузите целиком.")
    with zf:
        names = zf.namelist()
        # bot.db ищем на любой глубине (Finder кладёт во вложенную папку)
        db_name = None
        for n in names:
            if n.endswith("bot.db") and ".." not in n and "__MACOSX" not in n:
                db_name = n
                break
        if not db_name:
            return "В архиве нет bot.db — это не полный бэкап сайта"
        # ГЛАВНОЕ — извлечь bot.db. В нём все данные. Если именно он битый —
        # только тогда отказ. Битые картинки (пара штук) НЕ должны срывать
        # восстановление всей базы.
        db_local = os.path.join(tmp, "bot.db")
        try:
            with zf.open(db_name) as src_f, open(db_local, "wb") as dst_f:
                shutil.copyfileobj(src_f, dst_f)
        except Exception:
            return ("Повреждена сама база (bot.db) в архиве. Скачайте бэкап заново — "
                    "именно база не докачалась.")
        # Проверяем, что извлечённый bot.db — валидная SQLite
        try:
            _chk = sqlite3.connect(db_local)
            ok = _chk.execute("PRAGMA integrity_check").fetchone()
            _chk.close()
            if not ok or ok[0] != "ok":
                return "База в архиве повреждена (integrity_check). Скачайте бэкап заново."
        except Exception:
            return "База в архиве не открывается. Скачайте бэкап заново."
        # Картинки/файлы — best-effort: битые пропускаем, восстановление не рвём
        data_root = Path(config.DB_PATH).resolve().parent
        skipped = 0
        for n in names:
            if ".." in n or n.endswith("/") or "__MACOSX" in n:
                continue
            idx = n.find("uploads/")
            if idx == -1:
                continue
            rel = n[idx:]
            target = data_root / rel
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(n) as src_f, open(target, "wb") as dst_f:
                    shutil.copyfileobj(src_f, dst_f)
            except Exception:
                skipped += 1  # битый файл в архиве — пропускаем, данные в базе целы
        if skipped:
            logger.warning("Восстановление: пропущено битых файлов uploads: %s", skipped)

    # Снимок текущего состояния — чтобы было куда откатиться
    safety = os.path.join(tmp, "before_restore.db")
    try:
        db.snapshot_to(safety)
    except Exception as e:
        logger.warning("снимок перед восстановлением: %s", e)
        safety = ""
    try:
        # Атомарная подмена файла БД (replace_database сама проверяет файл до
        # и после подмены и не даёт живым соединениям испортить новую базу).
        db.replace_database(os.path.join(tmp, "bot.db"))
        # Восстановленная база может быть СТАРОЙ схемы (сделана до появления
        # новых таблиц/колонок) — прогоняем миграции, иначе сайт отдаёт 500.
        try:
            db.init_db()
        except Exception as e:
            logger.warning("init_db после восстановления: %s", e)
        verdict = db.integrity_check()
        if verdict != "ok":
            raise RuntimeError(f"база после восстановления не прошла проверку: {verdict}")
    except Exception as e:
        logger.exception("восстановление с сайта: %s", e)
        if safety and os.path.exists(safety):
            try:
                db.replace_database(safety)
                db.init_db()
            except Exception as e2:
                logger.exception("откат: %s", e2)
                return (f"Восстановление не удалось: {e}. Откат тоже не сработал: {e2}. "
                        f"Снимок прежнего состояния: {safety}")
            return f"Восстановление не удалось: {e}. База возвращена в прежнее состояние."
        return f"Восстановление не удалось: {e}"
    for leftover in (os.path.join(tmp, "bot.db"), safety):
        try:
            if leftover:
                os.remove(leftover)
        except OSError:
            pass
    try:
        os.remove(zip_path)
    except OSError:
        pass
    return ""


# Статус фонового восстановления: tg_id -> {"state": idle|running|done|error}
# Восстановление идёт в фоне, потому что на Railway долгий HTTP-запрос
# обрывается прокси (502), хотя сама работа продолжается.
_restore_status: dict = {}


async def admin_backup_restore(request: web.Request) -> web.Response:
    tg_id = await _require_admin(request)
    path = _restore_upload_path(tg_id)
    if not os.path.exists(path):
        return web.json_response({"ok": False, "error": "Сначала загрузите файл бэкапа"})
    if (_restore_status.get(tg_id) or {}).get("state") == "running":
        return web.json_response({"ok": True, "already_running": True})
    _restore_status[tg_id] = {"state": "running", "error": ""}

    async def _run():
        try:
            error = await asyncio.to_thread(_restore_backup_sync, path)
            if error:
                _restore_status[tg_id] = {"state": "error", "error": error}
            else:
                _sub_cache.clear()
                _restore_status[tg_id] = {"state": "done", "error": ""}
        except Exception as e:
            logger.exception("Восстановление бэкапа упало")
            _restore_status[tg_id] = {"state": "error", "error": str(e)}

    asyncio.create_task(_run())
    return web.json_response({"ok": True, "started": True})


async def admin_backup_restore_status(request: web.Request) -> web.Response:
    tg_id = await _require_admin(request)
    st = _restore_status.get(tg_id) or {"state": "idle", "error": ""}
    return web.json_response(st)


# === Наши каналы (личный кабинет) ===

DEFAULT_APPLICANT_CHAT_URL = "https://t.me/+fo17_e1XrBAzZTEy"


def get_channels_context_sync() -> dict:
    channels = db.fetchall("SELECT * FROM site_channels ORDER BY sort_order, id")
    return {
        "channels": [dict(c) for c in channels],
        "applicant_chat_url": _setting_sync("applicant_chat_url", DEFAULT_APPLICANT_CHAT_URL),
    }


async def admin_add_required_channel(request: web.Request) -> web.Response:
    """Привязать обязательный канал: к предмету (subject_id) или глобально."""
    await _require_admin(request)
    data = await request.post()
    uname = (data.get("channel_username") or "").strip().lstrip("@")
    title = (data.get("title") or "").strip()
    subject_id_raw = (data.get("subject_id") or "").strip()
    subject_id = int(subject_id_raw) if subject_id_raw.isdigit() else None
    if uname:
        await asyncio.to_thread(
            db.execute,
            "INSERT INTO required_channels (channel_username, title, is_global, subject_id, is_active) "
            "VALUES (?, ?, ?, ?, 1)",
            (uname, title, 0 if subject_id else 1, subject_id),
        )
    _sub_cache.clear()  # сбросить кэш проверок — новые требования
    raise _back(data, "Обязательный канал добавлен")


async def admin_subject_start_mode(request: web.Request) -> web.Response:
    """Убрать кнопку «Начать обучение» в предмете (обучение начнётся само) или вернуть её."""
    tg_id = await _require_admin(request)
    subject_id = int(request.match_info["subject_id"])
    data = await request.post()
    auto = 1 if (data.get("auto") or "").strip() == "1" else 0
    await asyncio.to_thread(db.execute, "UPDATE subjects SET start_auto=? WHERE id=?", (auto, subject_id))
    logger.info("Админ %s: предмет %s — «Начать обучение» %s", tg_id, subject_id, "убрана" if auto else "возвращена")
    raise _back(data, "Кнопка «Начать обучение» убрана: обучение начинается само" if auto
                else "Кнопка «Начать обучение» возвращена")


async def admin_toggle_subject_channel_gate(request: web.Request) -> web.Response:
    """Ручной выключатель: не требовать подписку на каналы в этом предмете
    (даже глобальную) или вернуть требование."""
    tg_id = await _require_admin(request)
    subject_id = int(request.match_info["subject_id"])
    data = await request.post()
    skip = 1 if (data.get("skip") or "").strip() == "1" else 0
    subject = await asyncio.to_thread(db.fetchone, "SELECT id, title FROM subjects WHERE id=?", (subject_id,))
    if not subject:
        raise _back(data, "Предмет не найден")
    await asyncio.to_thread(
        db.execute, "UPDATE subjects SET skip_required_channels=? WHERE id=?", (skip, subject_id))
    logger.info("Админ %s: подписка на каналы в предмете %s (%s) %s",
                tg_id, subject_id, subject["title"], "ОТКЛЮЧЕНА" if skip else "возвращена")
    raise _back(data, "Подписка на каналы в этом предмете отключена: ученики заходят без неё"
                if skip else "Обязательная подписка в этом предмете возвращена")


async def admin_delete_required_channel(request: web.Request) -> web.Response:
    await _require_admin(request)
    data = await request.post()
    channel_id = int(request.match_info["channel_id"])
    await asyncio.to_thread(
        db.execute, "DELETE FROM required_channels WHERE id=?", (channel_id,))
    _sub_cache.clear()
    raise _back(data, "Обязательный канал удалён")


def _required_channels_admin_sync() -> dict:
    rows = db.fetchall(
        "SELECT * FROM required_channels WHERE COALESCE(is_active,1)=1 "
        "AND (is_global=1 OR subject_id IS NOT NULL) ORDER BY id")
    global_channels, by_subject = [], {}
    for r in rows:
        r = dict(r)
        if r.get("is_global"):
            global_channels.append(r)
        elif r.get("subject_id"):
            by_subject.setdefault(r["subject_id"], []).append(r)
    no_gate = [dict(r) for r in db.fetchall(
        "SELECT id, title FROM subjects WHERE COALESCE(skip_required_channels,0)=1 ORDER BY sort_order, id")]
    return {"global_required_channels": global_channels,
            "subject_required_channels": by_subject,
            "subjects_without_channel_gate": no_gate}


async def admin_add_channel(request: web.Request) -> web.Response:
    await _require_admin(request)
    data = await request.post()
    title = (data.get("title") or "").strip()
    url = (data.get("url") or "").strip()
    if title and url:
        await asyncio.to_thread(
            db.execute,
            "INSERT INTO site_channels (title, url) VALUES (?, ?)",
            (title, url),
        )
    raise web.HTTPFound("/admin/learn?message=Канал добавлен")


async def admin_delete_channel(request: web.Request) -> web.Response:
    await _require_admin(request)
    channel_id = int(request.match_info["channel_id"])
    await asyncio.to_thread(db.execute, "DELETE FROM site_channels WHERE id=?", (channel_id,))
    raise web.HTTPFound("/admin/learn?message=Канал удалён")


async def admin_toggle_lesson(request: web.Request) -> web.Response:
    await _require_admin(request)
    data = await request.post()
    lesson_id = int(request.match_info["lesson_id"])

    def _toggle():
        row = db.fetchone("SELECT status FROM lessons WHERE id=?", (lesson_id,))
        new_status = "closed" if row["status"] == "open" else "open"
        db.execute("UPDATE lessons SET status=? WHERE id=?", (new_status, lesson_id))

    await asyncio.to_thread(_toggle)
    raise _back(data, "Статус урока изменён")


def _delete_lesson_sync(lesson_id: int, actor=None, source="site") -> None:
    from services import trash as _tr
    _tr.trash_lesson(lesson_id, actor, source)


async def admin_delete_lesson(request: web.Request) -> web.Response:
    actor, source = await _delete_actor(request)
    data = await request.post()
    lesson_id = int(request.match_info["lesson_id"])
    await asyncio.to_thread(_delete_lesson_sync, lesson_id, actor, source)
    from services import trash as _tr
    raise _back(data, _tr.MOVED_MSG)


async def admin_delete_lesson_content(request: web.Request) -> web.Response:
    actor, source = await _delete_actor(request)
    data = await request.post()
    lesson_id = int(request.match_info["lesson_id"])
    from services import trash as _tr
    await asyncio.to_thread(_tr.trash_conspect, lesson_id, actor, source, False)
    from urllib.parse import quote as _q
    raise web.HTTPFound(f"/admin/learn/lessons/{lesson_id}/edit?message=" + _q(_tr.MOVED_MSG))


def _delete_lesson_test_sync(lesson_id: int, actor=None, source="site") -> None:
    from services import trash as _tr
    _tr.trash_lesson_test(lesson_id, actor, source)


async def admin_delete_lesson_test(request: web.Request) -> web.Response:
    actor, source = await _delete_actor(request)
    lesson_id = int(request.match_info["lesson_id"])
    await asyncio.to_thread(_delete_lesson_test_sync, lesson_id, actor, source)
    from services import trash as _tr
    from urllib.parse import quote as _q
    raise web.HTTPFound(f"/admin/learn/lessons/{lesson_id}/edit?message=" + _q(_tr.MOVED_MSG))


async def admin_replace_lesson_test(request: web.Request) -> web.Response:
    tg_id = await _require_admin(request)
    lesson_id = int(request.match_info["lesson_id"])
    data = await request.post()
    test_mode = data.get("test_mode") or "text"
    test_text = data.get("test_text") or ""
    zip_bytes = None
    zip_field = data.get("test_zip")
    if zip_field is not None and hasattr(zip_field, "file"):
        zip_bytes = zip_field.file.read()
    if test_mode == "file":
        uploaded_text = await asyncio.to_thread(_test_text_from_upload_sync, data)
        if uploaded_text:
            test_text = uploaded_text
        test_mode = "text"

    lesson = await asyncio.to_thread(db.fetchone, "SELECT * FROM lessons WHERE id=?", (lesson_id,))
    if not lesson:
        raise web.HTTPNotFound()

    if (test_mode == "text" and not test_text.strip()) or (test_mode == "zip" and not zip_bytes):
        raise web.HTTPFound(f"/admin/learn/lessons/{lesson_id}/edit?message=Не выбран файл/текст теста")

    draft_id = await asyncio.to_thread(
        _create_draft_sync, tg_id, lesson["section_id"], lesson_id,
        lesson["title"], lesson["description"], lesson["content_html"],
        test_mode, test_text, zip_bytes,
    )
    raise web.HTTPFound(f"/admin/learn/drafts/{draft_id}")


async def admin_test_settings(request: web.Request) -> web.Response:
    await _require_admin(request)
    test_id = int(request.match_info["test_id"])
    data = await request.post()
    lesson_id = data.get("lesson_id")

    settings = (
        1 if data.get("show_correct") == "on" else 0,
        1 if data.get("show_correct") == "on" else 0,
        1 if data.get("show_results") == "on" else 0,
        int(data.get("attempts_limit") or 0),
        int(data.get("time_per_question") or 0),
        1 if data.get("shuffle_questions") == "on" else 0,
        1 if data.get("shuffle_options") == "on" else 0,             # v123: варианты вразброс / по порядку
        1 if data.get("allow_retry_wrong") == "on" else 0,
        1 if data.get("hide_author") == "on" else 0,
        test_id,
    )
    await asyncio.to_thread(
        db.execute,
        "UPDATE tests SET show_correct=?, show_explanation=?, show_results=?, "
        "attempts_limit=?, time_per_question=?, shuffle_questions=?, shuffle_options=?, "
        "allow_retry_wrong=?, hide_author=? WHERE id=?",
        settings,
    )
    if data.get("web_platforms") is not None:
        from services import platforms as _pf
        await asyncio.to_thread(db.execute, "UPDATE tests SET web_platforms=? WHERE id=?",
                                (_pf.norm(data.get("web_platforms")), test_id))
    raise web.HTTPFound(f"/admin/learn/lessons/{lesson_id}/edit?message=Настройки теста сохранены")


async def admin_toggle_lesson_paid(request: web.Request) -> web.Response:
    """Один клик: платный ↔ бесплатный. Ручную бесплатность запоминаем,
    чтобы переключение предмета в «Премиум» её не затёрло."""
    await _require_admin(request)
    data = await request.post()
    lesson_id = int(request.match_info["lesson_id"])

    def _flip():
        row = db.fetchone("SELECT is_paid FROM lessons WHERE id=?", (lesson_id,))
        if not row:
            return None
        now_paid = bool(row["is_paid"])
        db.execute("UPDATE lessons SET is_paid=?, free_override=? WHERE id=?",
                   (0 if now_paid else 1, 1 if now_paid else 0, lesson_id))
        return not now_paid

    became_paid = await asyncio.to_thread(_flip)
    if became_paid is None:
        raise _back(data, "Урок не найден")
    raise _back(data, "Урок теперь ПЛАТНЫЙ 💎" if became_paid
                else "Урок теперь БЕСПЛАТНЫЙ 🆓 — открыт всем")


# === Админка: точечная правка вопросов теста ===
# Раньше из-за одной опечатки приходилось сносить тест целиком и заливать
# заново. Здесь можно поправить текст, варианты, правильный ответ, пояснение
# и картинку — по одному вопросу, не трогая остальные.

def _questions_edit_sync(test_id: int) -> Optional[dict]:
    test = db.fetchone("SELECT * FROM tests WHERE id=?", (test_id,))
    if not test:
        return None
    rows = db.fetchall(
        "SELECT * FROM questions WHERE test_id=? ORDER BY order_num, id", (test_id,))
    items = []
    for q in rows:
        q = dict(q)
        q["options"] = [dict(o) for o in db.fetchall(
            "SELECT * FROM question_options WHERE question_id=? ORDER BY order_num, id",
            (q["id"],))]
        q["image_url"] = (f"/uploads/questions/{os.path.basename(q['web_image_path'])}"
                          if q.get("web_image_path") else "")
        q["has_correct"] = any(o["is_correct"] for o in q["options"])
        # Буквы правильных вариантов — видит только админ
        q["correct_letters"] = ", ".join(
            chr(ord("A") + i) for i, o in enumerate(q["options"]) if o["is_correct"])
        items.append(q)
    lesson = db.fetchone("SELECT * FROM lessons WHERE test_id=?", (test_id,))
    from services import stats_service as _sts
    return {"test": dict(test), "questions": items,
            "lesson": dict(lesson) if lesson else None,
            "broken": [q["id"] for q in items if not q["has_correct"]],
            "test_stats": _sts.test_stats(test_id)}


async def admin_question_goto(request: web.Request) -> web.Response:
    """Прыжок с апелляции сразу в редактор нужного вопроса."""
    await _require_admin(request)
    qid = int(request.match_info["question_id"])
    row = await asyncio.to_thread(
        db.fetchone,
        "SELECT q.test_id, l.id AS lesson_id FROM questions q "
        "LEFT JOIN lessons l ON l.test_id = q.test_id WHERE q.id=?", (qid,))
    if not row:
        raise web.HTTPFound("/admin/appeals?message=Вопрос уже удалён")
    url = f"/admin/learn/tests/{row['test_id']}/questions"
    if row["lesson_id"]:
        url += f"?lesson_id={row['lesson_id']}"
    raise web.HTTPFound(url + ("&" if "?" in url else "?") + f"focus={qid}#q{qid}")


async def admin_questions(request: web.Request) -> web.Response:
    await _require_admin(request)
    test_id = int(request.match_info["test_id"])
    data = await asyncio.to_thread(_questions_edit_sync, test_id)
    if data is None:
        raise web.HTTPNotFound(text="Тест не найден")
    data.update(await auth.nav_context(request))
    data["message"] = request.query.get("message")
    data["lesson_id"] = request.query.get("lesson_id") or (
        data["lesson"]["id"] if data["lesson"] else "")
    # Из апелляции приходят с ?focus=<id>: карточка открывается и прокручивается сама
    data["open_q"] = request.query.get("q") or request.query.get("focus")
    return aiohttp_jinja2.render_template("admin_questions.html", request, data)


def _q_back(test_id: int, lesson_id, message: str = "", qid=None):
    from urllib.parse import quote as _q
    url = f"/admin/learn/tests/{test_id}/questions"
    parts = []
    if lesson_id:
        parts.append(f"lesson_id={lesson_id}")
    if qid:
        parts.append(f"q={qid}")
    if message:
        parts.append("message=" + _q(message))
    if parts:
        url += "?" + "&".join(parts)
    return web.HTTPFound(url)


async def admin_question_save(request: web.Request) -> web.Response:
    """Сохранить один вопрос: текст, пояснение, тему, варианты, правильный."""
    await _require_admin(request)
    question_id = int(request.match_info["question_id"])
    data = await request.post()

    def _save():
        q = db.fetchone("SELECT * FROM questions WHERE id=?", (question_id,))
        if not q:
            return None, "Вопрос не найден"
        text = (data.get("text") or "").strip()
        if not text:
            return q["test_id"], "Текст вопроса не может быть пустым"
        db.execute("UPDATE questions SET text=?, explanation=?, topic=? WHERE id=?",
                   (text, (data.get("explanation") or "").strip(),
                    (data.get("topic") or "").strip(), question_id))

        opts = db.fetchall(
            "SELECT id FROM question_options WHERE question_id=? ORDER BY order_num, id",
            (question_id,))
        # Галочек может быть несколько — берём все отмеченные
        correct_raw = data.getall("correct") if hasattr(data, "getall") else \
            ([data.get("correct")] if data.get("correct") else [])
        for i, o in enumerate(opts):
            key = f"opt_{o['id']}"
            if key not in data:
                continue          # поля не было в форме — вариант не трогаем
            val = (data.get(key) or "").strip()
            if val:
                db.execute("UPDATE question_options SET text=?, order_num=? WHERE id=?",
                           (val, i, o["id"]))
            else:
                # Пустое поле = «удалить этот вариант», так и написано в форме
                db.execute("DELETE FROM question_options WHERE id=?", (o["id"],))
        # Новый вариант, если админ его вписал
        extra = (data.get("new_option") or "").strip()
        new_id = None
        if extra:
            db.execute("INSERT INTO question_options (question_id, text, is_correct, "
                       "order_num) VALUES (?,?,0,?)", (question_id, extra, len(opts)))
            row = db.fetchone("SELECT MAX(id) AS id FROM question_options "
                              "WHERE question_id=?", (question_id,))
            new_id = row["id"] if row else None

        # Правильных вариантов может быть сколько угодно. Тип вопроса
        # отдельно не храним: сколько отмечено, столько и правильных.
        marks = [str(x) for x in (correct_raw or [])]
        if marks:
            db.execute("UPDATE question_options SET is_correct=0 WHERE question_id=?",
                       (question_id,))
            for mark in marks:
                if mark == "__new__" and new_id:
                    db.execute("UPDATE question_options SET is_correct=1 WHERE id=?",
                               (new_id,))
                elif mark.isdigit():
                    db.execute("UPDATE question_options SET is_correct=1 WHERE id=? "
                               "AND question_id=?", (int(mark), question_id))
        return q["test_id"], ""

    test_id, err = await asyncio.to_thread(_save)
    if test_id is None:
        raise web.HTTPNotFound(text=err)
    raise _q_back(test_id, data.get("lesson_id"),
                  err or "Вопрос сохранён", question_id)


async def admin_question_image(request: web.Request) -> web.Response:
    """Заменить или убрать картинку вопроса."""
    await _require_admin(request)
    question_id = int(request.match_info["question_id"])
    fields, upload = {}, None
    # Форма «убрать фото» приходит без файла и может прийти обычной, не multipart —
    # на таком запросе request.multipart() падал с 500.
    if (request.content_type or "").startswith("multipart/"):
        reader = await request.multipart()
        async for part in reader:
            if part.name == "image" and part.filename:
                upload = (part.filename, await part.read())
            else:
                fields[part.name] = (await part.read()).decode("utf-8", "replace")
    else:
        post = await request.post()
        for k in post.keys():
            v = post.get(k)
            if hasattr(v, "file") and getattr(v, "filename", ""):
                upload = (v.filename, v.file.read())
            else:
                fields[k] = str(v)

    def _apply():
        q = db.fetchone("SELECT * FROM questions WHERE id=?", (question_id,))
        if not q:
            return None, "Вопрос не найден"
        if fields.get("remove") == "1":
            db.execute("UPDATE questions SET web_image_path=NULL WHERE id=?", (question_id,))
            return q["test_id"], "Картинка убрана"
        if not upload:
            return q["test_id"], "Файл не выбран"
        name, blob = upload
        ext = os.path.splitext(name)[1].lower()
        if ext not in (".jpg", ".jpeg", ".png", ".webp", ".gif"):
            return q["test_id"], "Такой формат картинки не поддерживается"
        root = Path(config.DB_PATH).resolve().parent / "uploads" / "questions"
        root.mkdir(parents=True, exist_ok=True)
        fname = f"q{question_id}_{int(datetime.utcnow().timestamp())}{ext}"
        with open(root / fname, "wb") as f:
            f.write(blob)
        db.execute("UPDATE questions SET web_image_path=? WHERE id=?",
                   (f"uploads/questions/{fname}", question_id))
        return q["test_id"], "Картинка обновлена"

    test_id, message = await asyncio.to_thread(_apply)
    if test_id is None:
        raise web.HTTPNotFound(text=message)
    raise _q_back(test_id, fields.get("lesson_id"), message, question_id)


async def admin_question_delete(request: web.Request) -> web.Response:
    actor, source = await _delete_actor(request)
    question_id = int(request.match_info["question_id"])
    data = await request.post()
    from services import trash as _tr
    test_id = await asyncio.to_thread(_tr.trash_question, question_id, actor, source)
    if test_id is None:
        raise web.HTTPNotFound(text="Вопрос не найден")
    raise _q_back(test_id, data.get("lesson_id"), _tr.MOVED_MSG)


async def admin_question_add(request: web.Request) -> web.Response:
    """Добавить вопрос в существующий тест."""
    await _require_admin(request)
    test_id = int(request.match_info["test_id"])
    data = await request.post()

    def _add():
        text = (data.get("text") or "").strip()
        if not text:
            return "Текст вопроса не может быть пустым"
        opts = [(data.get(f"o{i}") or "").strip() for i in range(1, 5)]
        opts = [o for o in opts if o]
        if len(opts) < 2:
            return "Нужно хотя бы два варианта ответа"
        try:
            correct = int(data.get("correct") or 1)
        except ValueError:
            correct = 1
        correct = min(max(correct, 1), len(opts))
        nxt = db.fetchone("SELECT COALESCE(MAX(order_num), 0) AS m FROM questions "
                          "WHERE test_id=?", (test_id,))["m"]
        db.execute("INSERT INTO questions (test_id, text, explanation, topic, order_num) "
                   "VALUES (?,?,?,?,?)",
                   (test_id, text, (data.get("explanation") or "").strip(),
                    (data.get("topic") or "").strip(), nxt + 1))
        qid = db.fetchone("SELECT MAX(id) AS id FROM questions WHERE test_id=?",
                          (test_id,))["id"]
        for i, o in enumerate(opts):
            db.execute("INSERT INTO question_options (question_id, text, is_correct, "
                       "order_num) VALUES (?,?,?,?)", (qid, o, 1 if i + 1 == correct else 0, i))
        return ""

    message = await asyncio.to_thread(_add)
    raise _q_back(test_id, data.get("lesson_id"), message or "Вопрос добавлен")


async def admin_question_move(request: web.Request) -> web.Response:
    await _require_admin(request)
    question_id = int(request.match_info["question_id"])
    data = await request.post()
    direction = "up" if (data.get("dir") or "up") == "up" else "down"

    def _run():
        q = db.fetchone("SELECT test_id FROM questions WHERE id=?", (question_id,))
        if not q:
            return None
        rows = db.fetchall("SELECT id FROM questions WHERE test_id=? "
                           "ORDER BY order_num, id", (q["test_id"],))
        ids = [r["id"] for r in rows]
        i = ids.index(question_id)
        j = i - 1 if direction == "up" else i + 1
        if 0 <= j < len(ids):
            ids[i], ids[j] = ids[j], ids[i]
            for pos, qid in enumerate(ids):
                db.execute("UPDATE questions SET order_num=? WHERE id=?", (pos, qid))
        return q["test_id"]

    test_id = await asyncio.to_thread(_run)
    if test_id is None:
        raise web.HTTPNotFound(text="Вопрос не найден")
    raise _q_back(test_id, data.get("lesson_id"), "Порядок вопросов изменён")


# === Админка: журнал выдачи Премиума ===

SOURCE_LABELS = {
    "manual": "🎁 выдал админ",
    "stars": "⭐ купил за звёзды",
    "money": "💳 оплатил деньгами",
    "referral": "👥 позвал друзей",
}


def _premium_log_sync(limit: int = 500) -> dict:
    rows = db.fetchall(
        "SELECT g.*, u.username, u.first_name, u.last_name, u.phone "
        "FROM premium_grants g LEFT JOIN users u ON u.id = g.user_id "
        "ORDER BY g.id DESC LIMIT ?", (int(limit),))
    items = []
    totals = {"manual": 0, "stars": 0, "money": 0, "referral": 0}
    stars_sum = 0
    for r in rows:
        r = dict(r)
        name = f"{r.get('first_name') or ''} {r.get('last_name') or ''}".strip()
        r["full_name"] = name or "без имени"
        r["source_label"] = SOURCE_LABELS.get(r["source"], r["source"])
        r["days_label"] = "бессрочно" if not r.get("days") else _plural_days(r["days"])
        r["amount_label"] = (f"{r['amount']} {r['currency']}".strip()
                             if r.get("amount") else "—")
        r["when"] = (r.get("created_at") or "")[:19].replace("T", " ")
        r["until"] = (r.get("expires_at") or "")[:10] or "бессрочно"
        totals[r["source"]] = totals.get(r["source"], 0) + 1
        if r["source"] == "stars":
            stars_sum += int(r.get("amount") or 0)
        items.append(r)
    # Считаем тем же решением, что и доступ (utils.deadline_active), а не
    # строковым сравнением в SQL: иначе нечитаемый срок числился «активным».
    active = sum(1 for r in db.fetchall("SELECT expires_at FROM premium_users")
                 if utils.deadline_active(r["expires_at"]))
    return {"items": items, "totals": totals, "stars_sum": stars_sum,
            "active_premium": active,
            "referral_friends": int(_setting_sync("referral_friends", "10") or 10),
            "referral_reward_days": int(_setting_sync("referral_reward_days", "30") or 30)}


async def admin_premium_log(request: web.Request) -> web.Response:
    await _require_admin(request)
    context = await auth.nav_context(request)
    context.update(await asyncio.to_thread(_premium_log_sync))
    context.update(await asyncio.to_thread(_paywall_context_sync))
    context["message"] = request.query.get("message")
    context["premium_money_enabled"] = await asyncio.to_thread(
        lambda: _setting_sync("premium_money_enabled", "0") == "1")
    context["premium_price_money"] = await asyncio.to_thread(
        lambda: _setting_sync("premium_price_money", "0"))
    context["premium_currency"] = await asyncio.to_thread(
        lambda: _setting_sync("premium_currency", "₸"))
    context["premium_pay_url"] = await asyncio.to_thread(
        lambda: _setting_sync("premium_pay_url", ""))
    return aiohttp_jinja2.render_template("admin_premium_log.html", request, context)


async def admin_premium_settings(request: web.Request) -> web.Response:
    """Настройки продажи Премиума: цены, звёзды вкл/выкл, награда за друзей."""
    await _require_admin(request)
    data = await request.post()

    def _save():
        def put(key, val):
            db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?,?)",
                       (key, str(val)))
        def num(name, default, lo, hi):
            try:
                return max(lo, min(hi, int((data.get(name) or "").strip())))
            except (ValueError, TypeError):
                return default
        put("premium_price_stars", num("premium_price_stars", 300, 1, 100000))
        put("premium_days", num("premium_days", 30, 1, 3650))
        put("premium_stars_enabled", 1 if data.get("premium_stars_enabled") == "on" else 0)
        put("premium_money_enabled", 1 if data.get("premium_money_enabled") == "on" else 0)
        put("premium_price_money", num("premium_price_money", 0, 0, 100000000))
        put("premium_currency", (data.get("premium_currency") or "₸").strip()[:8])
        put("premium_pay_url", _clean_url(data.get("premium_pay_url")))
        put("referral_friends", num("referral_friends", 10, 1, 1000))
        put("referral_reward_days", num("referral_reward_days", 30, 1, 3650))

    await asyncio.to_thread(_save)
    raise web.HTTPFound("/admin/learn/premium-log?message=Настройки Премиума сохранены")


# === Админка: журнал просмотра конспектов ===

def _notes_log_sync(lesson_id=None, tg_id=None, subject_id=None, limit=500) -> list:
    """История открытий конспектов. Данные берём из снимка в журнале, а чего
    в снимке нет (старые записи) — дотягиваем из справочников."""
    where, params = ["1=1"], []
    if lesson_id:
        where.append("(g.lesson_id=? OR g.lesson_id=?)")
        params += [int(lesson_id), sc.orig_lesson_id(lesson_id)]
    if tg_id:
        where.append("g.tg_id=?")
        params.append(int(tg_id))
    if subject_id:
        where.append("(g.subject_id=? OR l.section_id IN "
                     "(SELECT id FROM sections WHERE subject_id=?))")
        params += [int(subject_id), int(subject_id)]
    params.append(int(limit))
    rows = db.fetchall(
        "SELECT g.*, u.username AS u_username, u.first_name AS u_first, "
        "       u.last_name AS u_last, u.phone AS u_phone, l.title AS l_title "
        "FROM lesson_note_log g "
        "LEFT JOIN users u ON u.tg_id = g.tg_id "
        "LEFT JOIN lessons l ON l.id = g.lesson_id "
        f"WHERE {' AND '.join(where)} "
        "ORDER BY g.id DESC LIMIT ?", tuple(params))
    out = []
    for r in rows:
        r = dict(r)
        first = r.get("first_name") or r.get("u_first") or ""
        last = r.get("last_name") or r.get("u_last") or ""
        r["full_name"] = (f"{first} {last}").strip() or "без имени"
        r["username_shown"] = r.get("username") or r.get("u_username") or ""
        r["phone_shown"] = r.get("phone") or r.get("u_phone") or ""
        r["lesson_shown"] = r.get("lesson_title") or r.get("l_title") or f"урок #{r['lesson_id']}"
        r["subject_shown"] = r.get("subject_title") or ""
        r["when_shown"] = r.get("opened_at_local") or (r.get("created_at") or "")[:19]
        r["access_shown"] = r.get("access_type") or "—"
        since = r.get("access_since")
        r["since_shown"] = since[:10] if since else ""
        out.append(r)
    return out


def _notes_log_summary_sync(limit=100) -> list:
    """Кто ПОСЛЕДНИМ открывал каждый конспект — верхняя сводка журнала."""
    rows = db.fetchall(
        "SELECT g.* FROM lesson_note_log g "
        "JOIN (SELECT lesson_id, MAX(id) AS mx FROM lesson_note_log GROUP BY lesson_id) t "
        "  ON t.mx = g.id "
        "ORDER BY g.id DESC LIMIT ?", (int(limit),))
    out = []
    for r in rows:
        r = dict(r)
        u = db.fetchone("SELECT username, first_name, last_name, phone FROM users WHERE tg_id=?",
                        (r["tg_id"],)) or {}
        first = r.get("first_name") or u.get("first_name") or ""
        last = r.get("last_name") or u.get("last_name") or ""
        r["full_name"] = (f"{first} {last}").strip() or "без имени"
        r["username_shown"] = r.get("username") or u.get("username") or ""
        r["phone_shown"] = r.get("phone") or u.get("phone") or ""
        les = db.fetchone("SELECT title FROM lessons WHERE id=?", (r["lesson_id"],))
        r["lesson_shown"] = r.get("lesson_title") or (les["title"] if les else f"урок #{r['lesson_id']}")
        r["subject_shown"] = r.get("subject_title") or ""
        r["when_shown"] = r.get("opened_at_local") or (r.get("created_at") or "")[:19]
        r["access_shown"] = r.get("access_type") or "—"
        r["views_total"] = (db.fetchone(
            "SELECT COUNT(*) AS c FROM lesson_note_log WHERE lesson_id=?",
            (r["lesson_id"],)) or {"c": 0})["c"]
        out.append(r)
    return out


async def admin_notes_log(request: web.Request) -> web.Response:
    """Журнал просмотра конспектов: последние открытия + фильтры."""
    await _require_admin(request)
    q = request.query
    lesson_id = _int_or_none(q.get("lesson"))
    tg = _int_or_none(q.get("tg"))
    subject_id = _int_or_none(q.get("subject"))
    context = await auth.nav_context(request)
    if lesson_id or tg or subject_id:
        context["rows"] = await asyncio.to_thread(
            _notes_log_sync, lesson_id, tg, subject_id)
        context["filtered"] = True
    else:
        context["rows"] = await asyncio.to_thread(_notes_log_sync, None, None, None, 300)
        context["filtered"] = False
    context["summary"] = await asyncio.to_thread(_notes_log_summary_sync)
    context["f_lesson"] = lesson_id
    context["f_tg"] = tg
    context["f_subject"] = subject_id
    context["total_views"] = (await asyncio.to_thread(
        db.fetchone, "SELECT COUNT(*) AS c FROM lesson_note_log") or {"c": 0})["c"]
    context["notes_ttl_hours"] = await asyncio.to_thread(
        lambda: int(_setting_sync("notes_ttl_hours", "24") or 24))
    context["message"] = request.query.get("message")
    return aiohttp_jinja2.render_template("admin_notes_log.html", request, context)


async def admin_notes_ttl(request: web.Request) -> web.Response:
    """Сколько часов конспект живёт в переписке ученика."""
    await _require_admin(request)
    data = await request.post()
    try:
        hours = max(0, min(8760, int((data.get("notes_ttl_hours") or "0").strip())))
    except ValueError:
        hours = 24

    def _save():
        db.execute("INSERT OR REPLACE INTO settings (key, value) "
                   "VALUES ('notes_ttl_hours', ?)", (str(hours),))
    await asyncio.to_thread(_save)
    label = "не удалять" if hours == 0 else f"{hours} ч"
    raise web.HTTPFound(f"/admin/learn/notes-log?message=Срок хранения: {label}")


async def admin_notes_log_csv(request: web.Request) -> web.Response:
    """Журнал в CSV — открыть в Excel."""
    await _require_admin(request)
    q = request.query
    rows = await asyncio.to_thread(
        _notes_log_sync, _int_or_none(q.get("lesson")), _int_or_none(q.get("tg")),
        _int_or_none(q.get("subject")), 20000)
    import csv, io
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow(["Дата и время (Астана)", "Имя и фамилия", "Telegram ID", "Username",
                "Телефон", "Предмет", "Раздел", "Урок", "Тип доступа",
                "Доступ с", "Фото выдано", "Откуда"])
    for r in rows:
        w.writerow([r["when_shown"], r["full_name"], r["tg_id"],
                    ("@" + r["username_shown"]) if r["username_shown"] else "",
                    r["phone_shown"] or "", r["subject_shown"], r.get("section_title") or "",
                    r["lesson_shown"], r["access_shown"], r["since_shown"],
                    r.get("images_sent") or 0, r.get("source") or "bot"])
    data = "\ufeff" + buf.getvalue()   # BOM — чтобы Excel не ломал кириллицу
    return web.Response(
        body=data.encode("utf-8"),
        headers={"Content-Type": "text/csv; charset=utf-8",
                 "Content-Disposition": 'attachment; filename="notes_log.csv"'})


# === Админка: копии-ярлыки ===

async def admin_copy_subject(request: web.Request) -> web.Response:
    """Копия предмета — всегда независимая (services/deep_copy_service): своё
    содержимое и настройки, правки в ней не трогают оригинал, и наоборот."""
    admin_tg = await _require_admin(request)
    data = await request.post()
    subject_id = int(request.match_info["subject_id"])
    from services import deep_copy_service as _dc
    try:
        new_id = await asyncio.to_thread(
            _dc.copy_subject_full, subject_id, (data.get("title") or "").strip(), admin_tg)
    except Exception as e:
        logger.exception("копия предмета %s", subject_id)
        raise _back(data, f"⚠️ Копия не создана ({e}). Оригинал не изменён.")
    if not new_id:
        raise _back(data, "Предмет не найден")
    stats = await asyncio.to_thread(_dc.summary, new_id)
    invalidate_catalog_cache()
    from urllib.parse import quote as _q
    raise web.HTTPFound(
        _hier_url(new_id) + "&message=" + _q(
            f"Создана независимая копия: разделов {stats['sections']}, уроков {stats['lessons']}, "
            f"вопросов {stats['questions']}. Меняйте в ней что угодно — оригинал не изменится"))


async def admin_copy_subject_full(request: web.Request) -> web.Response:
    """Прежний адрес «полной копии» — то же самое."""
    return await admin_copy_subject(request)


async def admin_convert_subject(request: web.Request) -> web.Response:
    """Старая копия-ярлык → независимая (обычно это происходит само при запуске)."""
    await _require_admin(request)
    data = await request.post()
    subject_id = int(request.match_info["subject_id"])
    from services import copy_convert as _cc
    try:
        res = await asyncio.to_thread(_cc.convert_subject, subject_id)
    except Exception as e:
        logger.exception("перевод копии-ярлыка %s", subject_id)
        raise _back(data, f"⚠️ Не получилось ({e}). Ничего не изменено.")
    invalidate_catalog_cache()
    raise _back(data, "Копия стала независимой: теперь в ней можно менять всё, прогресс учеников сохранён"
                if res else "Эта копия уже независимая")


async def admin_convert_lesson(request: web.Request) -> web.Response:
    await _require_admin(request)
    lesson_id = int(request.match_info["lesson_id"])
    from services import copy_convert as _cc
    from urllib.parse import quote as _q
    try:
        res = await asyncio.to_thread(_cc.convert_lesson, lesson_id)
        msg = ("Урок стал независимым: теперь здесь можно менять всё, прогресс учеников сохранён"
               if res else "Этот урок уже независимый")
    except Exception as e:
        logger.exception("перевод урока-ярлыка %s", lesson_id)
        msg = f"⚠️ Не получилось ({e}). Ничего не изменено."
    invalidate_catalog_cache()
    raise web.HTTPFound(f"/admin/learn/lessons/{lesson_id}/edit?message={_q(msg)}")


async def admin_copy_compare(request: web.Request) -> web.Response:
    """«Сравнить с оригиналом» — только посмотреть, ничего не меняет."""
    await _require_admin(request)
    subject_id = int(request.match_info["subject_id"])
    from services import copy_compare as _cmp
    cmp = await asyncio.to_thread(_cmp.compare, subject_id)
    if cmp is None:
        raise web.HTTPNotFound(text="Предмет не найден")
    data = await auth.nav_context(request)
    data["cmp"] = cmp
    return aiohttp_jinja2.render_template("admin_copy_compare.html", request, data)


def _idents_to_users(idents: list) -> tuple:
    """(найденные пользователи, ненайденные идентификаторы)."""
    found, missing = [], []
    for ident in idents:
        u = utils.find_user_by_arg(ident)
        if u:
            found.append(u)
        else:
            missing.append(ident)
    return found, missing


def _stop_msg(action: str, found: list, missing: list) -> str:
    msg = f"{action}: {len(found)}"
    if missing:
        msg += f"; не найдены (ещё не запускали бота): {', '.join(missing)}"
    return msg


async def admin_stop_unlock(request: web.Request) -> web.Response:
    """Уроки до выбранного включительно считать пройденными у ученика."""
    admin_id = await _require_admin(request)
    subject_id = int(request.match_info["subject_id"])
    data = await request.post()
    idents = _parse_bulk_idents(data.get("user_tg_id") or "", limit=100)
    lesson_id = _int_or_none(data.get("lesson_id"))
    if not idents or not lesson_id:
        raise _back(data, "Укажите ученика и урок")

    def _do():
        found, missing = _idents_to_users(idents)
        for u in found:
            _so.unlock_upto(u["tg_id"], subject_id, lesson_id, admin_id)
        return found, missing

    found, missing = await asyncio.to_thread(_do)
    raise _back(data, _stop_msg("Уроки открыты", found, missing))


async def admin_stop_off(request: web.Request) -> web.Response:
    """Снять стоп-уроки предмета с ученика целиком."""
    admin_id = await _require_admin(request)
    subject_id = int(request.match_info["subject_id"])
    data = await request.post()
    idents = _parse_bulk_idents(data.get("user_tg_id") or "", limit=100)
    if not idents:
        raise _back(data, "Укажите ученика")

    def _do():
        found, missing = _idents_to_users(idents)
        for u in found:
            _so.set_off(u["tg_id"], subject_id, admin_id)
        return found, missing

    found, missing = await asyncio.to_thread(_do)
    raise _back(data, _stop_msg("Стоп-уроки отключены", found, missing))


async def admin_stop_remove(request: web.Request) -> web.Response:
    await _require_admin(request)
    subject_id = int(request.match_info["subject_id"])
    data = await request.post()
    tg = _int_or_none(data.get("tg_id"))
    if not tg:
        raise _back(data, "Ученик не указан")
    kind = (data.get("kind") or "").strip() or None
    await asyncio.to_thread(_so.remove, tg, subject_id, kind)
    raise _back(data, "Послабление убрано — стоп-уроки снова действуют")


async def admin_copy_section(request: web.Request) -> web.Response:
    """Независимая копия раздела (со всеми уроками) в другой предмет."""
    admin_tg = await _require_admin(request)
    data = await request.post()
    section_id = int(request.match_info["section_id"])
    target = _int_or_none(data.get("target_subject_id"))
    if not target:
        raise _back(data, "Не выбран предмет-получатель")
    from services import deep_copy_service as _dc
    try:
        new_id = await asyncio.to_thread(_dc.copy_section_full, section_id, target, admin_tg)
    except Exception as e:
        logger.exception("копия раздела %s", section_id)
        raise _back(data, f"⚠️ Раздел не скопирован ({e}). Ничего не изменено.")
    if not new_id:
        raise _back(data, "Раздел не найден")
    from urllib.parse import quote as _q
    raise web.HTTPFound(_hier_url(target, new_id) + "&message=" + _q(
        "Раздел скопирован. Это независимая копия — её уроки можно менять как угодно"))


async def admin_copy_lesson(request: web.Request) -> web.Response:
    """Независимая копия урока в другой раздел (любого предмета)."""
    admin_tg = await _require_admin(request)
    data = await request.post()
    lesson_id = int(request.match_info["lesson_id"])
    target = _int_or_none(data.get("target_section_id"))
    if not target:
        raise _back(data, "Не выбран раздел-получатель")
    from services import deep_copy_service as _dc
    try:
        new_id = await asyncio.to_thread(_dc.copy_lesson_full, lesson_id, target, admin_tg)
    except Exception as e:
        logger.exception("копия урока %s", lesson_id)
        raise _back(data, f"⚠️ Урок не скопирован ({e}). Ничего не изменено.")
    if not new_id:
        raise _back(data, "Урок не найден")
    raise _back(data, "Урок скопирован. Это независимая копия — её можно менять как угодно",
                _hier_url(None, target))


def _copy_targets_sync() -> dict:
    """Списки предметов и разделов для выпадашек «куда копировать»."""
    subs = db.fetchall(
        "SELECT id, title, original_id, copied_from_subject_id FROM subjects ORDER BY sort_order, id")
    secs = db.fetchall(
        "SELECT sec.id, sec.title, sec.subject_id, s.title AS subject_title "
        "FROM sections sec JOIN subjects s ON s.id=sec.subject_id "
        "ORDER BY s.sort_order, s.id, sec.sort_order, sec.id")
    return {"copy_subjects": [dict(r) for r in subs],
            "copy_sections": [dict(r) for r in secs]}


# === Админка: оплата Премиума ===

PREMIUM_KEYS = ("premium_price_stars", "premium_price_money", "premium_currency",
                "premium_stars_enabled", "premium_money_enabled",
                "premium_pay_url", "premium_days")


def premium_settings_sync() -> dict:
    """Настройки оплаты Премиума. Выключенный способ не показываем ученику."""
    def _i(key, default):
        try:
            return int(_setting_sync(key, "") or default)
        except (TypeError, ValueError):
            return default
    stars_on = _setting_sync("premium_stars_enabled", "1") == "1"
    money_on = _setting_sync("premium_money_enabled", "0") == "1"
    return {
        "premium_price_stars": _i("premium_price_stars", config.PREMIUM_PRICE_STARS),
        "premium_price_money": _i("premium_price_money", 0),
        "premium_currency": _setting_sync("premium_currency", "₸"),
        "premium_days": _i("premium_days", 30),
        "premium_stars_enabled": stars_on,
        "premium_money_enabled": money_on,
        "premium_pay_url": _setting_sync("premium_pay_url", ""),
        "premium_any_payment": stars_on or money_on,
    }


async def admin_save_premium_settings(request: web.Request) -> web.Response:
    await _require_admin(request)
    data = await request.post()

    def _save():
        def _put(key, val):
            db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?,?)",
                       (key, str(val)))
        def _int(name, lo, hi, default):
            try:
                return max(lo, min(hi, int((data.get(name) or "").strip())))
            except (TypeError, ValueError):
                return default
        _put("premium_price_stars", _int("premium_price_stars", 1, 100000, 300))
        _put("premium_price_money", _int("premium_price_money", 0, 10000000, 0))
        _put("premium_days", _int("premium_days", 1, 3650, 30))
        _put("premium_currency", (data.get("premium_currency") or "₸").strip()[:8])
        _put("premium_stars_enabled", "1" if data.get("premium_stars_enabled") == "on" else "0")
        _put("premium_money_enabled", "1" if data.get("premium_money_enabled") == "on" else "0")
        _put("premium_pay_url", _clean_url(data.get("premium_pay_url")))

    await asyncio.to_thread(_save)
    raise _back(data, "Настройки оплаты сохранены")


def _premium_users_sync() -> list:
    """Кому сейчас выдан Премиум (бессрочно или ещё не истёк)."""
    rows = db.fetchall(
        "SELECT u.tg_id, u.username, u.first_name, p.expires_at, p.granted_at "
        "FROM premium_users p JOIN users u ON u.id = p.user_id "
        "ORDER BY p.granted_at DESC")
    out = []
    for r in rows:
        r = dict(r)
        # Тем же решением, что и доступ ученика — список не расходится с ботом
        if not utils.deadline_active(r["expires_at"]):
            continue
        r["forever"] = not r["expires_at"]
        out.append(r)
        if len(out) >= 200:
            break
    return out


async def admin_grant_premium(request: web.Request) -> web.Response:
    """Выдать Премиум вручную: @username или ID, на N дней (0 = навсегда)."""
    await _require_admin(request)
    tg_id = await auth.get_logged_in_tg_id(request)
    data = await request.post()
    idents = _parse_bulk_idents(data.get("ident") or "", limit=100)
    try:
        days = max(0, min(3650, int((data.get("days") or "30").strip())))
    except (TypeError, ValueError):
        days = 30

    def _grant():
        done, missing, targets = [], [], []
        for ident in idents:
            user = utils.find_user_by_arg(ident)
            if not user:
                missing.append(ident)
                continue
            utils.grant_premium(user["id"], days, tg_id)   # 0 = бессрочно
            done.append(ident)
            if user.get("tg_id"):
                targets.append(user["tg_id"])
        return done, missing, targets

    done, missing, targets = await asyncio.to_thread(_grant)

    # Человеку: стандартное поздравление, а следом — инструкция из админки.
    # Сайт и бот работают раздельно, поэтому поднимаем клиента по токену.
    if targets:
        try:
            from aiogram import Bot
            from services import onboarding_service as _onb
            bot = Bot(token=config.BOT_TOKEN)
            try:
                for target in targets:
                    await _onb.notify_manual_grant(bot, target, days, source="admin_site")
            finally:
                await bot.session.close()
        except Exception as e:
            logger.warning("premium notify (сайт): %s", e)

    msg = f"Премиум выдан: {len(done)}"
    if missing:
        msg += f"; не найдены (не запускали бота): {', '.join(missing[:5])}"
    raise _back(data, msg)


async def admin_revoke_premium(request: web.Request) -> web.Response:
    actor, source = await _delete_actor(request)
    data = await request.post()
    target = int(request.match_info["tg_id"])
    from services import trash as _tr

    def _revoke():
        u = db.fetchone("SELECT id FROM users WHERE tg_id=?", (target,))
        if u:
            _tr.trash_premium(u["id"], actor, source)
    await asyncio.to_thread(_revoke)
    # Премиум отозван — вознаграждение аннулируется, из рейтинга предмета выбывает сразу
    from services import reward_service as _rs
    await asyncio.to_thread(_rs.check_user, target)
    raise _back(data, "Премиум отозван")


def register_routes(app: web.Application) -> None:
    app.router.add_get("/learn", learn_index)
    app.router.add_get("/private-tests", private_tests_index)
    app.router.add_get("/private-tests/{test_id:\\d+}/start", private_test_start)
    app.router.add_get("/learn/{subject_id:\\d+}", learn_subject)
    app.router.add_get("/learn/{subject_id:\\d+}/section/{section_id:\\d+}", learn_section)
    app.router.add_get("/learn/lesson/{lesson_id:\\d+}", learn_lesson)
    app.router.add_get("/l/{code:[a-z0-9]{6,20}}", lesson_link)
    app.router.add_get("/learn/lesson/{lesson_id:\\d+}/workbook", lesson_workbook)
    app.router.add_get("/learn/lesson/{lesson_id:\\d+}/test", learn_test_start)
    app.router.add_post("/learn/api/guest-test/{lesson_id:\\d+}/answer", guest_test_answer)
    app.router.add_get("/learn/lesson/{lesson_id:\\d+}/page/{image_id:\\d+}", lesson_page_image)
    app.router.add_post("/learn/api/test/{attempt_id:\\d+}/answer", learn_test_answer)
    app.router.add_post("/learn/api/test/{attempt_id:\\d+}/finish", learn_test_finish)
    app.router.add_get("/learn/test/{attempt_id:\\d+}/result", learn_test_result)
    app.router.add_get("/learn/test/{attempt_id:\\d+}/retry-wrong", learn_retry_wrong)
    app.router.add_get("/uploads/questions/{filename}", uploaded_question_image)
    app.router.add_get("/uploads/videos/{filename}", uploaded_video)
    app.router.add_get("/uploads/lessons/{filename}", uploaded_lesson_image)
    app.router.add_get("/uploads/tg/{image_id:\\d+}", telegram_lesson_image)
    app.router.add_post("/admin/learn/images/{image_id:\\d+}/delete", admin_delete_lesson_image)

    app.router.add_get("/admin/learn", admin_learn_index)
    app.router.add_get("/admin/learn/api/materials", admin_lessons_materials)
    app.router.add_get("/admin/learn/tests/{test_id:\\d+}/questions", admin_questions)
    app.router.add_get("/admin/learn/questions/{question_id:\\d+}/goto", admin_question_goto)
    app.router.add_post("/admin/learn/questions/{question_id:\\d+}/save", admin_question_save)
    app.router.add_post("/admin/learn/questions/{question_id:\\d+}/image", admin_question_image)
    app.router.add_post("/admin/learn/questions/{question_id:\\d+}/delete", admin_question_delete)
    app.router.add_post("/admin/learn/questions/{question_id:\\d+}/move", admin_question_move)
    app.router.add_post("/admin/learn/tests/{test_id:\\d+}/questions/add", admin_question_add)
    app.router.add_get("/admin/learn/premium-log", admin_premium_log)
    app.router.add_post("/admin/learn/premium-settings", admin_premium_settings)
    app.router.add_get("/admin/learn/notes-log", admin_notes_log)
    app.router.add_post("/admin/learn/notes-ttl", admin_notes_ttl)
    app.router.add_get("/admin/learn/notes-log.csv", admin_notes_log_csv)
    app.router.add_post("/admin/learn/subjects/{subject_id:\\d+}/copy", admin_copy_subject)
    app.router.add_post("/admin/learn/subjects/{subject_id:\\d+}/copy-full", admin_copy_subject_full)
    app.router.add_post("/admin/learn/subjects/{subject_id:\\d+}/convert", admin_convert_subject)
    app.router.add_get("/admin/learn/subjects/{subject_id:\\d+}/compare", admin_copy_compare)
    app.router.add_post("/admin/learn/lessons/{lesson_id:\\d+}/convert", admin_convert_lesson)
    app.router.add_post("/admin/learn/subjects/{subject_id:\\d+}/stop/unlock", admin_stop_unlock)
    app.router.add_post("/admin/learn/subjects/{subject_id:\\d+}/stop/off", admin_stop_off)
    app.router.add_post("/admin/learn/subjects/{subject_id:\\d+}/stop/remove", admin_stop_remove)
    app.router.add_post("/admin/learn/sections/{section_id:\\d+}/copy", admin_copy_section)
    app.router.add_post("/admin/learn/lessons/{lesson_id:\\d+}/copy", admin_copy_lesson)
    app.router.add_post("/admin/learn/premium/settings", admin_save_premium_settings)
    app.router.add_post("/admin/learn/premium/grant", admin_grant_premium)
    app.router.add_post("/admin/learn/premium/{tg_id:\\d+}/revoke", admin_revoke_premium)
    app.router.add_post("/admin/learn/settings", admin_save_settings)

    app.router.add_post("/admin/learn/subjects/create", admin_create_subject)
    app.router.add_post("/admin/learn/subjects/{subject_id:\\d+}/edit", admin_edit_subject)
    app.router.add_post("/admin/learn/subjects/{subject_id:\\d+}/delete", admin_delete_subject)
    app.router.add_post("/admin/learn/subjects/{subject_id:\\d+}/toggle", admin_toggle_subject)
    app.router.add_post("/admin/learn/subjects/{subject_id:\\d+}/access/grant", admin_grant_access)
    app.router.add_post("/admin/learn/subjects/{subject_id:\\d+}/access/revoke", admin_revoke_access)

    app.router.add_post("/admin/learn/subjects/{subject_id:\\d+}/sections/create", admin_create_section)
    app.router.add_post("/admin/learn/sections/{section_id:\\d+}/edit", admin_edit_section)
    app.router.add_post("/admin/learn/sections/{section_id:\\d+}/delete", admin_delete_section)
    app.router.add_post("/admin/learn/sections/{section_id:\\d+}/reorder", admin_reorder_lessons)
    app.router.add_post("/admin/learn/subjects/{subject_id:\\d+}/move", admin_move_subject)
    app.router.add_post("/admin/learn/subjects/{subject_id:\\d+}/pin", admin_pin_subject)
    app.router.add_post("/admin/learn/sections/{section_id:\\d+}/move", admin_move_section)
    app.router.add_post("/admin/learn/lessons/{lesson_id:\\d+}/move", admin_move_lesson)
    app.router.add_post("/admin/learn/sections/{section_id:\\d+}/lessons/create", admin_create_lesson)

    app.router.add_get("/admin/learn/lessons/{lesson_id:\\d+}/edit", admin_lesson_edit_page)
    app.router.add_post("/admin/learn/lessons/{lesson_id:\\d+}/edit", admin_edit_lesson)
    app.router.add_post("/admin/learn/lessons/{lesson_id:\\d+}/toggle", admin_toggle_lesson)
    app.router.add_post("/admin/learn/lessons/{lesson_id:\\d+}/toggle-paid", admin_toggle_lesson_paid)
    app.router.add_post("/admin/learn/lessons/{lesson_id:\\d+}/delete", admin_delete_lesson)
    app.router.add_post("/admin/learn/lessons/{lesson_id:\\d+}/delete_content", admin_delete_lesson_content)
    app.router.add_post("/admin/learn/lessons/{lesson_id:\\d+}/delete_test", admin_delete_lesson_test)
    app.router.add_post("/admin/learn/lessons/{lesson_id:\\d+}/test/replace", admin_replace_lesson_test)
    app.router.add_post("/admin/learn/lessons/{lesson_id:\\d+}/access/grant", admin_grant_lesson_access)

    app.router.add_post("/admin/learn/tests/{test_id:\\d+}/settings", admin_test_settings)

    app.router.add_get("/admin/learn/drafts/{draft_id:\\d+}", admin_view_draft)
    app.router.add_post("/admin/learn/drafts/{draft_id:\\d+}/confirm", admin_confirm_draft)
    app.router.add_post("/admin/learn/drafts/{draft_id:\\d+}/cancel", admin_cancel_draft)
    app.router.add_post("/admin/learn/channels/create", admin_add_channel)
    app.router.add_post("/admin/learn/channels/{channel_id:\\d+}/delete", admin_delete_channel)
    app.router.add_post("/admin/learn/reqchannels/create", admin_add_required_channel)
    app.router.add_post("/admin/learn/reqchannels/{channel_id:\\d+}/delete", admin_delete_required_channel)
    app.router.add_post("/admin/learn/subjects/{subject_id:\\d+}/start-mode", admin_subject_start_mode)
    app.router.add_post("/admin/learn/subjects/{subject_id:\\d+}/channel-gate", admin_toggle_subject_channel_gate)
    app.router.add_get("/admin/backup.zip", admin_download_backup)
    app.router.add_post("/admin/backup/upload-chunk", admin_backup_upload_chunk)
    app.router.add_post("/admin/backup/restore", admin_backup_restore)
    app.router.add_get("/admin/backup/restore-status", admin_backup_restore_status)
    app.router.add_post("/admin/site-admins/add", admin_add_site_admin)
    app.router.add_post("/admin/site-admins/{tg_id:\\d+}/remove", admin_remove_site_admin)
    app.router.add_post("/admin/site-admins/{tg_id:\\d+}/perm-interactive", admin_site_admin_perm)
