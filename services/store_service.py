"""
Витрина (v104) — отдельный сайт со своим адресом, где продаются курсы Smart ENT.

Это не копия: курсы витрины — те же предметы Smart ENT, с теми же уроками,
видео, тестами и заданиями. Поэтому всё, что владелец меняет на Smart ENT,
сразу видно и на витрине:
  • урок без отметки «платный» (🆓 на Smart ENT) — на витрине пробный, открыт всем;
  • остальные уроки — только тем, кто купил курс.
Покупка — перевод на Kaspi и чек. Админ подтверждает, и покупатель получает
обычный доступ к предмету (subject_access) на срок курса.

Покупатели заходят по номеру телефона и паролю, Telegram им не нужен. Это
обычные аккаунты сайта с временным отрицательным номером (как у аккаунтов,
созданных на сайте без Telegram) и пометкой users.store_user=1.
"""
import contextvars
import logging
import os
import re
import secrets
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

import config
import database as db
import utils

log = logging.getLogger(__name__)

# Запрос пришёл на адрес витрины (или админ смотрит предпросмотр). Ставится в
# middleware сайта; потоки asyncio.to_thread видят значение своего запроса.
_ACTIVE = contextvars.ContextVar("smartent_store", default=False)


def active() -> bool:
    return _ACTIVE.get()


def set_active(on: bool):
    return _ACTIVE.set(bool(on))


# ===================== настройки =====================

DEFAULTS = {
    "store_host": "",
    "store_title": "Smart ENT",
    "store_tagline": "Видеоуроки, конспекты и тесты для подготовки к ЕНТ",
    "store_about": "Готовьтесь к ЕНТ по понятным урокам: конспект, видео, задания и тест в каждом уроке. "
                   "Пробные уроки открыты сразу, без оплаты.",
    "store_kaspi_card": "",       # номер карты Kaspi Gold (16 цифр)
    "store_kaspi_link": "",       # ссылка на оплату Kaspi (kaspi.kz/pay/...), если есть
    "store_pay_note": "Переведите сумму на Kaspi по реквизитам ниже и прикрепите чек. "
                      "Доступ откроется, как только мы проверим оплату.",
    # «Написать менеджеру» — кнопки на всех курсах и плавающая кнопка в углу
    "store_manager_tg": "@manager_ik_kz",
    "store_manager_wa": "https://wa.me/77472147151?s=p",
    # v107: сколько в курсе видео и тестов (и значки у уроков). Пусто — не показываем, «1» — показываем
    "store_show_counts": "",
}
RECEIPT_MAX_BYTES = 10 * 1024 * 1024
RECEIPT_TYPES = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp",
                 "image/heic": ".heic", "image/heif": ".heic", "application/pdf": ".pdf"}


def setting(key: str) -> str:
    row = db.fetchone("SELECT value FROM settings WHERE key=?", (key,))
    val = (row or {}).get("value") if row else None
    if val is None:
        return DEFAULTS.get(key, "")
    return val


def settings() -> dict:
    return {k: setting(k) for k in DEFAULTS}


def save_settings(values: dict) -> None:
    for k, v in values.items():
        if k not in DEFAULTS:
            continue
        v = (v or "").strip()
        if k == "store_host":
            v = normalize_host(v)
            if v and is_main_host(v):
                v = ""                    # адрес самого Smart ENT не может быть адресом витрины
        elif k == "store_kaspi_card":
            v = re.sub(r"\D", "", v)[:19]
        db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (k, v[:4000]))
    _HOST_CACHE["at"] = 0.0


def normalize_host(raw: str) -> str:
    """«https://Shop.Example.kz/abc» → «shop.example.kz»."""
    h = (raw or "").strip().lower()
    h = re.sub(r"^[a-z]+://", "", h)
    h = h.split("/", 1)[0].split("?", 1)[0].split(":", 1)[0]
    return h.strip(".")


_HOST_CACHE = {"at": 0.0, "host": ""}
MAIN_HOST_DEFAULT = "practicumentbot-production.up.railway.app"


def _bare(host: str) -> str:
    h = normalize_host(host or "")
    return h[4:] if h.startswith("www.") else h


_MAIN_CACHE = {"at": -1e9, "hosts": set()}


def main_hosts() -> set:
    """Адреса самого Smart ENT (сайт и мини-приложение). Их нельзя считать адресом витрины:
    иначе весь Smart ENT, бот и классы показали бы витрину (так было в v107). Держим 60 секунд."""
    now = time.monotonic()
    if now - _MAIN_CACHE["at"] < 60 and _MAIN_CACHE["hosts"]:
        return _MAIN_CACHE["hosts"]
    out = {MAIN_HOST_DEFAULT}
    for raw in (os.getenv("RAILWAY_PUBLIC_DOMAIN", ""), os.getenv("RAILWAY_STATIC_URL", ""),
                getattr(config, "SITE_URL", "") or "", setting("site_public_url")):
        h = _bare(raw or "")
        if h:
            out.add(h)
    _MAIN_CACHE.update(at=now, hosts=out)
    return out


def is_main_host(host: str) -> bool:
    h = _bare(host)
    return bool(h) and h in main_hosts()


def host_problem(raw: str) -> str:
    """Почему адрес нельзя сделать адресом витрины. Пусто — можно."""
    h = normalize_host(raw or "")
    if not h or "." not in h:
        return "Нужен адрес вида beneficial-determination-production-ebbe3e66.up.railway.app"
    if is_main_host(h):
        return "Это адрес самого Smart ENT, а не витрины. Нужен адрес второго сервиса Railway."
    return ""


def store_host() -> str:
    # Спрашивается на каждом запросе сайта: держим 15 секунд, сброс — при сохранении настроек
    import time
    now = time.monotonic()
    if now - _HOST_CACHE["at"] > 15:
        h = normalize_host(setting("store_host") or os.getenv("STORE_HOST", ""))
        _HOST_CACHE["host"] = "" if (h and is_main_host(h)) else h     # адрес Smart ENT витриной не бывает
        _HOST_CACHE["at"] = now
    return _HOST_CACHE["host"]


def is_store_host(host_header: str) -> bool:
    want = store_host()
    if not want:
        return False
    got = normalize_host(host_header or "")
    return got == want or got == "www." + want or "www." + got == want


_KEY_CACHE = {"at": 0.0, "key": ""}


def proxy_key() -> str:
    """Ключ передатчика витрины (второй сервис Railway без своего домена). Создаётся один раз."""
    import time
    now = time.monotonic()
    if now - _KEY_CACHE["at"] <= 60 and _KEY_CACHE["key"]:
        return _KEY_CACHE["key"]
    row = db.fetchone("SELECT value FROM settings WHERE key='store_proxy_key'")
    key = (row or {}).get("value") if row else ""
    if not key:
        key = secrets.token_hex(16)
        db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('store_proxy_key', ?)", (key,))
    _KEY_CACHE.update(at=now, key=key)
    return key


def store_url() -> str:
    h = store_host()
    return f"https://{h}" if h else ""


# ===================== телефон и деньги =====================

def normalize_phone(raw: str) -> str:
    """Номер Казахстана: 11 цифр с 7 в начале. Пустая строка — номер не распознан."""
    d = re.sub(r"\D", "", raw or "")
    if len(d) == 11 and d[0] == "8":
        d = "7" + d[1:]
    if len(d) == 10 and d[0] == "7":
        d = "7" + d
    if len(d) != 11 or d[0] != "7":
        return ""
    return d


def card_label(card: str) -> str:
    """«4400430112345678» → «4400 4301 1234 5678»."""
    d = re.sub(r"\D", "", card or "")
    return " ".join(d[i:i + 4] for i in range(0, len(d), 4))


def card_problem(raw: str) -> str:
    d = re.sub(r"\D", "", raw or "")
    if len(d) != 16:
        return "Номер карты — 16 цифр. Пример: 4400 4301 1234 5678"
    return ""


def kaspi() -> dict:
    """Реквизиты для страницы оплаты и бота."""
    cfg = settings()
    link = (cfg.get("store_kaspi_link") or "").strip()
    return {"card": cfg.get("store_kaspi_card") or "", "card_label": card_label(cfg.get("store_kaspi_card") or ""),
            "link": link if link.startswith("https://") else "",
            "any": bool(cfg.get("store_kaspi_card") or link.startswith("https://"))}


def phone_label(phone: str) -> str:
    d = normalize_phone(phone) or re.sub(r"\D", "", phone or "")
    if len(d) == 11:
        return f"+{d[0]} {d[1:4]} {d[4:7]} {d[7:9]} {d[9:11]}"
    return phone or ""


def money(n) -> str:
    try:
        n = int(n or 0)
    except (TypeError, ValueError):
        n = 0
    return f"{n:,}".replace(",", " ") + " ₸"


def plural(n, one: str, few: str, many: str) -> str:
    """«1 урок», «3 урока», «5 уроков»."""
    n = int(n or 0)
    k = n % 100
    w = many if 11 <= k <= 14 else one if k % 10 == 1 else few if 2 <= k % 10 <= 4 else many
    return f"{n} {w}"


def days_label(days) -> str:
    days = int(days or 0)
    if days <= 0:
        return "навсегда"
    if days % 365 == 0:
        y = days // 365
        return f"{y} год" if y == 1 else (f"{y} года" if 2 <= y <= 4 else f"{y} лет")
    if days % 30 == 0 and days >= 30:
        m = days // 30
        return f"{m} месяц" if m == 1 else (f"{m} месяца" if 2 <= m <= 4 else f"{m} месяцев")
    return f"{days} дн."


def _parse_price(text: str) -> int:
    d = re.sub(r"\D", "", str(text or ""))
    return int(d) if d and len(d) <= 9 else 0


# ===================== курсы =====================

def _orig_subject(subject_id: int) -> int:
    from webapp import shortcuts as sc
    return sc.orig_subject_id(int(subject_id))


def course_row(subject_id: int) -> Optional[dict]:
    return db.fetchone("SELECT * FROM store_courses WHERE subject_id=?", (int(subject_id),))


def store_subject_ids(enabled_only: bool = True) -> list:
    q = "SELECT subject_id FROM store_courses" + (" WHERE enabled=1" if enabled_only else "")
    return [r["subject_id"] for r in db.fetchall(q)]


def in_store(subject_id: int) -> Optional[int]:
    """Курс витрины, к которому относится предмет (сам он или его оригинал). None — не на витрине."""
    ids = set(store_subject_ids())
    sid = int(subject_id)
    if sid in ids:
        return sid
    orig = _orig_subject(sid)
    if orig in ids:
        return orig
    # предмет-копия на витрине, а урок лежит в оригинале
    for cid in ids:
        if _orig_subject(cid) == orig:
            return cid
    return None


def _lesson_rows(subject_id: int, tg_id: Optional[int] = None, with_hidden: bool = False) -> list:
    """Уроки предмета по разделам — как в каталоге Smart ENT (только открытые), с номером в разделе,
    ценой урока (урок → раздел → предмет) и отметкой, купил ли человек этот урок отдельно.
    Скрытые на витрине разделы и уроки пропускаются (with_hidden — для админки)."""
    from webapp import shortcuts as sc
    mine = _bought_lesson_ids(tg_id) if tg_id else set()
    course = course_row(subject_id)
    scfg, lcfg = section_cfg(subject_id), lesson_cfg(subject_id)
    sections = db.fetchall("SELECT * FROM sections WHERE subject_id=? ORDER BY sort_order, id", (int(subject_id),))
    out = []
    for sec in sections:
        sc_row = scfg.get(sec["id"])
        sec_hidden = bool(sc_row and sc_row.get("hidden"))
        if sec_hidden and not with_hidden:
            continue
        rows = db.fetchall("SELECT * FROM lessons WHERE section_id=? AND status='open' ORDER BY sort_order, id",
                           (sec["id"],))
        lessons = []
        n = 0
        for raw in rows:
            lc = lcfg.get(raw["id"])
            hidden = sec_hidden or bool(lc and lc.get("hidden"))
            if hidden and not with_hidden:
                continue
            n += 1
            les = sc.resolve_lesson(dict(raw))
            les["url_id"] = raw["id"]
            les["n"] = n
            les["smart_free"] = _smart_free(raw, les)
            les["trial"] = is_trial(les["smart_free"], course, lc)
            les["trial_own"] = (lc or {}).get("trial") is not None   # своя отметка на витрине
            les["has_video"] = bool(les.get("video_url") or les.get("youtube_id") or les.get("video_file_id"))
            les["has_test"] = bool(les.get("test_id"))
            les["bought"] = sc.orig_lesson_id(raw["id"]) in mine
            les["hidden"] = hidden
            les["own_hidden"] = bool(lc and lc.get("hidden"))
            price, src = effective_price(course, sc_row, lc)
            les["price"], les["price_src"] = price, src
            les["price_label"] = money(price)
            les["buyable"] = price > 0 and not les["trial"]
            lessons.append(les)
        sec_price, sec_src = effective_price(course, sc_row, None)
        out.append({"id": sec["id"], "title": sec["title"], "lessons": lessons, "hidden": sec_hidden,
                    "price": sec_price, "price_src": sec_src, "own_price": (sc_row or {}).get("price"),
                    "photo_url": _photo_url((sc_row or {}).get("photo"))})
    return out


def section_cfg(subject_id: int) -> dict:
    rows = db.fetchall("SELECT c.* FROM store_section_cfg c JOIN sections s ON s.id=c.section_id WHERE s.subject_id=?",
                       (int(subject_id),))
    return {r["section_id"]: r for r in rows}


def lesson_cfg(subject_id: int) -> dict:
    rows = db.fetchall("SELECT c.* FROM store_lesson_cfg c JOIN lessons l ON l.id=c.lesson_id "
                       "JOIN sections s ON s.id=l.section_id WHERE s.subject_id=?", (int(subject_id),))
    return {r["lesson_id"]: r for r in rows}


def effective_price(course: Optional[dict], sec: Optional[dict], les: Optional[dict]) -> tuple:
    """Цена одного урока и откуда она: своя у урока → у раздела → у предмета. 0 — отдельно не продаётся."""
    if les and les.get("price") is not None:
        return int(les["price"]), "lesson"
    if sec and sec.get("price") is not None:
        return int(sec["price"]), "section"
    return int((course or {}).get("lesson_price") or 0), "course"


PRICE_SRC = {"lesson": "своя цена урока", "section": "цена раздела", "course": "цена предмета"}


def is_trial(smart_free: bool, course: Optional[dict], lc: Optional[dict]) -> bool:
    """Пробный (бесплатный) ли урок на витрине (v107). Своя отметка урока на витрине важнее всего;
    иначе «все уроки платные» у курса; иначе как на Smart ENT (урок без отметки «платный»).
    Smart ENT от этих отметок не меняется."""
    ov = (lc or {}).get("trial")
    if ov is not None:
        return bool(ov)
    if (course or {}).get("no_free"):
        return False
    return bool(smart_free)


def _smart_free(raw: dict, les: dict) -> bool:
    return not raw.get("is_paid") and not les.get("is_paid")


def lesson_trial(lesson_id: int) -> Optional[bool]:
    """Пробный ли урок на витрине; None — урока нет или он не на витрине."""
    from webapp import shortcuts as sc
    raw = db.fetchone("SELECT * FROM lessons WHERE id=?", (int(lesson_id),))
    if not raw:
        return None
    sec = db.fetchone("SELECT subject_id FROM sections WHERE id=?", (raw["section_id"],))
    course_id = in_store(sec["subject_id"]) if sec else None
    if not course_id:
        return None
    lc = db.fetchone("SELECT * FROM store_lesson_cfg WHERE lesson_id=?", (int(lesson_id),))
    return is_trial(_smart_free(raw, sc.resolve_lesson(dict(raw))), course_row(course_id), lc)


def set_lesson_trial(lesson_id: int, value: Optional[bool]) -> None:
    """Пробный на витрине: True — да, False — платный, None — как на Smart ENT."""
    _cfg_upsert("store_lesson_cfg", "lesson_id", lesson_id, trial=None if value is None else (1 if value else 0))


def set_no_free(subject_id: int, on: bool) -> int:
    """«Все уроки платные» у курса (только витрина). Свои отметки уроков курса сбрасываются:
    после «все платные» пробных нет совсем, после «как на Smart ENT» — ровно как там.
    Возвращает, сколько пробных стало на витрине у этого курса."""
    set_course_field(subject_id, "no_free", bool(on))
    db.execute("UPDATE store_lesson_cfg SET trial=NULL WHERE lesson_id IN (SELECT l.id FROM lessons l "
               "JOIN sections s ON s.id=l.section_id WHERE s.subject_id=?)", (int(subject_id),))
    return sum(1 for s in _lesson_rows(subject_id) for l in s["lessons"] if l["trial"])


def set_no_free_all(on: bool) -> int:
    """То же для всех курсов витрины. Возвращает, сколько курсов затронуто."""
    ids = store_subject_ids(enabled_only=False)
    for sid in ids:
        set_no_free(sid, on)
    return len(ids)


def show_counts() -> bool:
    return setting("store_show_counts") == "1"


# ===================== фото курсов и разделов (v107) =====================
# Курс: картинка карточки и шапки курса, 2 к 1 (1200×600). Раздел: полоса над темами, 3 к 1 (1200×400).
PHOTO_SIZE = {"c": (1200, 600), "s": (1200, 400)}
PHOTO_MAX_BYTES = 8 * 1024 * 1024


def _photo_dir() -> Path:
    p = Path(config.DB_PATH).resolve().parent / "uploads" / "store_img"
    p.mkdir(parents=True, exist_ok=True)
    return p


def photo_file(name: str) -> Optional[Path]:
    if not re.fullmatch(r"[cs]_\d+_\d+\.(jpg|png|webp)", name or ""):
        return None
    p = _photo_dir() / name
    return p if p.is_file() else None


def _photo_url(name: Optional[str]) -> str:
    return f"/store/img/{name}" if name else ""


def save_photo(kind: str, obj_id: int, data: bytes) -> str:
    """Сохранить фото курса (kind='c', obj — предмет) или раздела ('s', obj — раздел).
    Пустая строка — готово, иначе текст ошибки. Старый файл удаляется."""
    if kind not in PHOTO_SIZE:
        return "Неизвестно, куда ставить фото."
    if not data:
        return "Файл пустой."
    if len(data) > PHOTO_MAX_BYTES:
        return "Файл больше 8 МБ. Сожмите картинку или отправьте её как фото, а не файлом."
    ext = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp"}.get(sniff_type(data))
    if not ext:
        return "Нужна картинка JPG, PNG или WEBP."
    name = f"{kind}_{int(obj_id)}_{int(time.time() * 1000)}{ext}"
    (_photo_dir() / name).write_bytes(data)
    old = _photo_name(kind, obj_id)
    if kind == "c":
        set_course_field(obj_id, "photo", name)
    else:
        _cfg_upsert("store_section_cfg", "section_id", obj_id, photo=name)
    _drop_photo(old)
    return ""


def _photo_name(kind: str, obj_id: int) -> Optional[str]:
    if kind == "c":
        row = course_row(obj_id)
    else:
        row = db.fetchone("SELECT * FROM store_section_cfg WHERE section_id=?", (int(obj_id),))
    return (row or {}).get("photo") or None


def _drop_photo(name: Optional[str]) -> None:
    p = photo_file(name) if name else None
    if p:
        try:
            p.unlink()
        except OSError:
            pass


def delete_photo(kind: str, obj_id: int) -> None:
    old = _photo_name(kind, obj_id)
    if kind == "c":
        db.execute("UPDATE store_courses SET photo=NULL WHERE subject_id=?", (int(obj_id),))
    else:
        db.execute("UPDATE store_section_cfg SET photo=NULL WHERE section_id=?", (int(obj_id),))
    _drop_photo(old)


def _cfg_upsert(table: str, key: str, row_id: int, **fields) -> None:
    cols = ", ".join(fields)
    marks = ", ".join("?" for _ in fields)
    upd = ", ".join(f"{c}=excluded.{c}" for c in fields)
    db.execute(f"INSERT INTO {table} ({key}, {cols}, updated_at) VALUES (?, {marks}, ?) "
               f"ON CONFLICT({key}) DO UPDATE SET {upd}, updated_at=excluded.updated_at",
               (int(row_id), *fields.values(), utils.now_iso()))


def set_section_price(section_id: int, price) -> None:
    """price None — как у предмета; число — цена каждого урока раздела (0 — уроки раздела поштучно не продаются)."""
    _cfg_upsert("store_section_cfg", "section_id", section_id, price=None if price is None else _parse_price(price))


def set_section_hidden(section_id: int, hidden: bool) -> None:
    _cfg_upsert("store_section_cfg", "section_id", section_id, hidden=1 if hidden else 0)


def set_lesson_price(lesson_id: int, price) -> None:
    """price None — как у раздела (или предмета); число — своя цена урока."""
    _cfg_upsert("store_lesson_cfg", "lesson_id", lesson_id, price=None if price is None else _parse_price(price))


def set_lesson_hidden(lesson_id: int, hidden: bool) -> None:
    _cfg_upsert("store_lesson_cfg", "lesson_id", lesson_id, hidden=1 if hidden else 0)


def set_course_field(subject_id: int, field: str, value) -> None:
    """Одно поле курса витрины из бота: enabled, price, lesson_price, access_days, no_free, photo."""
    if field not in ("enabled", "price", "lesson_price", "access_days", "no_free", "photo"):
        raise ValueError(field)
    if not course_row(subject_id):
        save_course(int(subject_id), False, 0, 0, "", 0)
    if field == "photo":
        v = value or None
    elif field in ("enabled", "no_free"):
        v = 1 if value else 0
    else:
        v = _parse_price(value)
    db.execute(f"UPDATE store_courses SET {field}=?, updated_at=? WHERE subject_id=?", (v, utils.now_iso(), int(subject_id)))


def toggle_lesson_paid(lesson_id: int) -> Optional[bool]:
    """Платный ↔ бесплатный — тот же флаг, что в «Предметы и уроки» Smart ENT (меняется и там).
    Возвращает True, если урок стал платным; None — урока нет."""
    row = db.fetchone("SELECT is_paid FROM lessons WHERE id=?", (int(lesson_id),))
    if not row:
        return None
    now_paid = bool(row["is_paid"])
    db.execute("UPDATE lessons SET is_paid=?, free_override=? WHERE id=?",
               (0 if now_paid else 1, 1 if now_paid else 0, int(lesson_id)))
    return not now_paid


def _bought_lesson_ids(tg_id: int) -> set:
    """Уроки, купленные отдельно (действующий доступ к уроку)."""
    rows = db.fetchall("SELECT lesson_id, expires_at FROM lesson_access WHERE user_tg_id=?", (int(tg_id),))
    return {r["lesson_id"] for r in rows if utils.deadline_active(r["expires_at"])}


def course_info(subject_id: int, tg_id: Optional[int] = None, with_lessons: bool = False) -> Optional[dict]:
    cr = course_row(subject_id)
    if not cr or not cr.get("enabled"):
        return None
    subj = db.fetchone("SELECT * FROM subjects WHERE id=? AND status='active'", (int(subject_id),))
    if not subj:
        return None
    sections = _lesson_rows(subject_id, tg_id)
    lessons = [l for s in sections for l in s["lessons"]]
    trial = [l for l in lessons if l["trial"]]
    sale = sorted({l["price"] for l in lessons if l["buyable"]})
    lesson_price = sale[0] if sale else 0
    info = {
        "id": subj["id"], "title": subj["title"],
        "description": (cr.get("blurb") or "").strip() or (subj.get("description") or "").strip(),
        "cover_url": _photo_url(cr.get("photo")) or subj.get("cover_url") or "",
        "has_photo": bool(cr.get("photo")),
        "no_free": bool(cr.get("no_free")),
        "price": int(cr.get("price") or 0), "price_label": money(cr.get("price")),
        "access_days": int(cr.get("access_days") or 0), "access_label": days_label(cr.get("access_days")),
        "lessons_total": len(lessons), "trial_count": len(trial),
        "video_count": sum(1 for l in lessons if l["has_video"]),
        "test_count": sum(1 for l in lessons if l["has_test"]),
        "sections_count": len([s for s in sections if s["lessons"]]),
        "first_trial": trial[0]["url_id"] if trial else None,
        "buyable": int(cr.get("price") or 0) > 0,
        "paid_count": len(lessons) - len(trial),
        "lesson_price": lesson_price, "lesson_price_label": money(lesson_price),
        "lesson_price_from": len(sale) > 1,       # у уроков разные цены — пишем «от …»
        "lesson_buyable": bool(sale),
    }
    if tg_id:
        info["access"] = access_state(subject_id, tg_id)
        info["pending"] = pending_order(tg_id, subject_id)
        info["bought_lessons"] = sum(1 for l in lessons if l["bought"])
        info["pending_lessons"] = {r["lesson_id"] for r in db.fetchall(
            "SELECT lesson_id FROM store_orders WHERE user_tg_id=? AND subject_id=? AND status='pending' "
            "AND lesson_id IS NOT NULL", (int(tg_id), int(subject_id)))}
    if with_lessons:
        info["sections"] = [s for s in sections if s["lessons"]]
    return info


def courses(tg_id: Optional[int] = None) -> list:
    rows = db.fetchall("SELECT sc.subject_id FROM store_courses sc JOIN subjects s ON s.id=sc.subject_id "
                       "WHERE sc.enabled=1 AND s.status='active' ORDER BY sc.sort_order, s.sort_order, s.id")
    out = []
    for r in rows:
        info = course_info(r["subject_id"], tg_id)
        if info:
            out.append(info)
    return out


def admin_courses() -> list:
    """Все предметы Smart ENT для настройки витрины: что на витрине, цена, срок."""
    subjects = db.fetchall("SELECT s.*, (SELECT COUNT(*) FROM lessons l JOIN sections se ON se.id=l.section_id "
                           "WHERE se.subject_id=s.id AND l.status='open') AS lessons_n, "
                           "(SELECT COUNT(*) FROM lessons l JOIN sections se ON se.id=l.section_id "
                           "WHERE se.subject_id=s.id AND l.status='open' AND COALESCE(l.is_paid,0)=0) AS free_n "
                           "FROM subjects s WHERE s.status='active' ORDER BY s.sort_order, s.id")
    cfg = {r["subject_id"]: r for r in db.fetchall("SELECT * FROM store_courses")}
    out = []
    for s in subjects:
        c = cfg.get(s["id"]) or {}
        out.append({"id": s["id"], "title": s["title"], "lessons_n": s["lessons_n"], "free_n": s["free_n"],
                    "is_copy": bool(s.get("original_id")), "own_price": s.get("own_price") or "",
                    "enabled": bool(c.get("enabled")), "price": int(c.get("price") or 0),
                    "access_days": int(c.get("access_days") or 0), "blurb": c.get("blurb") or "",
                    "lesson_price": int(c.get("lesson_price") or 0),
                    "sort_order": int(c.get("sort_order") or 0), "configured": bool(c),
                    "no_free": bool(c.get("no_free")), "photo_url": _photo_url(c.get("photo"))})
    out.sort(key=lambda x: (not x["enabled"], x["sort_order"] if x["enabled"] else 0))
    return out


def save_course(subject_id: int, enabled: bool, price, access_days, blurb: str, sort_order=0,
                lesson_price=None) -> None:
    """lesson_price — цена одного урока (0 — уроки отдельно не продаются); None — не менять."""
    db.execute("INSERT INTO store_courses (subject_id, enabled, price, access_days, blurb, sort_order, updated_at) "
               "VALUES (?,?,?,?,?,?,?) ON CONFLICT(subject_id) DO UPDATE SET enabled=excluded.enabled, "
               "price=excluded.price, access_days=excluded.access_days, blurb=excluded.blurb, "
               "sort_order=excluded.sort_order, updated_at=excluded.updated_at",
               (int(subject_id), 1 if enabled else 0, _parse_price(price), max(0, _parse_price(access_days)),
                (blurb or "").strip()[:2000], int(sort_order or 0), utils.now_iso()))
    if lesson_price is not None:
        db.execute("UPDATE store_courses SET lesson_price=? WHERE subject_id=?", (_parse_price(lesson_price), int(subject_id)))


def lesson_info(lesson_id: int, tg_id: Optional[int] = None) -> Optional[dict]:
    """Один урок витрины для страницы покупки: где он в программе, цена, купленность."""
    from webapp import shortcuts as sc
    raw = db.fetchone("SELECT * FROM lessons WHERE id=? AND status='open'", (int(lesson_id),))
    if not raw:
        return None
    sec = db.fetchone("SELECT * FROM sections WHERE id=?", (raw["section_id"],))
    course_id = in_store(sec["subject_id"]) if sec else None
    if not course_id:
        return None
    if lesson_hidden(lesson_id):
        return None
    les = sc.resolve_lesson(dict(raw))
    lcfg_all = lesson_cfg(sec["subject_id"])
    order = [r["id"] for r in db.fetchall("SELECT id FROM lessons WHERE section_id=? AND status='open' "
                                          "ORDER BY sort_order, id", (raw["section_id"],))
             if not (lcfg_all.get(r["id"]) or {}).get("hidden")]
    cr = course_row(course_id) or {}
    lc = db.fetchone("SELECT * FROM store_lesson_cfg WHERE lesson_id=?", (int(lesson_id),))
    price, _src = effective_price(cr, db.fetchone("SELECT * FROM store_section_cfg WHERE section_id=?", (raw["section_id"],)), lc)
    trial = is_trial(_smart_free(raw, les), cr, lc)
    return {"id": int(lesson_id), "title": les.get("title") or raw["title"], "course_id": course_id,
            "section_title": sec["title"], "n": order.index(raw["id"]) + 1 if raw["id"] in order else 0,
            "trial": trial,
            "has_video": bool(les.get("video_url") or les.get("youtube_id") or les.get("video_file_id")),
            "has_test": bool(les.get("test_id")), "has_note": bool(les.get("content_html")),
            "price": price, "price_label": money(price),
            "buyable": price > 0 and not trial,
            "bought": bool(tg_id) and lesson_bought(lesson_id, tg_id),
            "pending": pending_order(tg_id, course_id, int(lesson_id)) if tg_id else None}


# Что владелец назвал при заказе витрины: история Казахстана, химия ЕНТ,
# математическая грамотность и конспекты ИК. Первая настройка — по названиям,
# дальше владелец правит сам в админке.
_SUGGEST = (
    ("история казахстана", "видео"),
    ("хими",),
    ("математическ", "грамотност"),
    ("конспект", "истори", "казахстан"),
)


def suggest_defaults() -> int:
    """Один раз, пока витрина пустая: отметить предметы по названиям. Возвращает, сколько отмечено."""
    if db.fetchone("SELECT 1 FROM store_courses LIMIT 1"):
        return 0
    rows = db.fetchall("SELECT s.id, s.title, s.original_id, s.own_price, "
                       "(SELECT COUNT(*) FROM lessons l JOIN sections se ON se.id=l.section_id "
                       "WHERE se.subject_id=s.id AND l.status='open') AS n "
                       "FROM subjects s WHERE s.status='active'")
    picked, order = [], 0
    for words in _SUGGEST:
        cands = [r for r in rows if all(w in (r["title"] or "").lower() for w in words)
                 and not r.get("original_id") and r["id"] not in picked]
        if not cands:
            continue
        best = max(cands, key=lambda r: (r["n"] or 0, -r["id"]))
        picked.append(best["id"])
        order += 1
        save_course(best["id"], True, _parse_price(best.get("own_price")), 0, "", order)
    return len(picked)


# ===================== покупатели =====================

def find_by_phone(phone: str) -> Optional[dict]:
    p = normalize_phone(phone)
    if not p:
        return None
    return db.fetchone("SELECT * FROM users WHERE store_user=1 AND phone=? ORDER BY id LIMIT 1", (p,))


def register(name: str, phone: str, password: str) -> dict:
    from services import account_service as acc
    name = re.sub(r"\s+", " ", (name or "")).strip()[:60]
    p = normalize_phone(phone)
    if len(name) < 2:
        return {"ok": False, "error": "Напишите имя."}
    if not p:
        return {"ok": False, "error": "Номер телефона не похож на казахстанский. Пример: +7 701 123 45 67"}
    if not acc.password_strong_enough(password or ""):
        return {"ok": False, "error": f"Пароль должен быть не короче {acc.MIN_PASSWORD} символов."}
    if find_by_phone(p):
        return {"ok": False, "error": "Этот номер уже зарегистрирован. Войдите или напишите нам, если забыли пароль."}
    with db.db_lock() as conn:
        row = conn.execute("SELECT MIN(tg_id) AS m FROM users WHERE tg_id < 0").fetchone()
        m = row[0] if row else None
        placeholder = (int(m) - 1) if m else -1
        conn.execute("INSERT INTO users (tg_id, first_name, phone, tg_linked, store_user) VALUES (?,?,?,0,1)",
                     (placeholder, name, p))
    user = db.fetchone("SELECT * FROM users WHERE tg_id=?", (placeholder,))
    acc.set_password(user["id"], password)
    acc.log_event(user["id"], None, "store_registered", f"phone=…{p[-4:]}")
    return {"ok": True, "user": db.fetchone("SELECT * FROM users WHERE id=?", (user["id"],))}


def check_login(phone: str, password: str) -> dict:
    from services import account_service as acc
    bad = {"ok": False, "error": "Неверный номер или пароль."}
    user = find_by_phone(phone)
    if not user or not acc.has_password(user):
        return bad
    left = acc._locked(user)
    if left:
        return {"ok": False, "error": f"Слишком много попыток. Попробуйте через {max(1, left // 60)} мин."}
    if not acc.verify_password(password or "", user["password_hash"]):
        fails = int(user.get("login_fail_count") or 0) + 1
        if fails >= acc.MAX_LOGIN_FAILS:
            db.execute("UPDATE users SET login_fail_count=0, lockout_until=? WHERE id=?",
                       ((datetime.utcnow() + timedelta(minutes=acc.LOCKOUT_MINUTES)).isoformat(timespec="seconds"),
                        user["id"]))
            acc.log_event(user["id"], user.get("tg_id"), "store_login_locked")
            return {"ok": False, "error": f"Слишком много попыток. Вход закрыт на {acc.LOCKOUT_MINUTES} мин."}
        db.execute("UPDATE users SET login_fail_count=? WHERE id=?", (fails, user["id"]))
        return bad
    db.execute("UPDATE users SET login_fail_count=0, lockout_until=NULL WHERE id=?", (user["id"],))
    return {"ok": True, "user": user}


def reset_password(user_id: int) -> str:
    """Новый пароль покупателю (сделал админ). Возвращается один раз — показать админу."""
    from services import account_service as acc
    # Пароль уходит покупателю через менеджера в WhatsApp: только буквы и цифры, без похожих (0/O, 1/l/I)
    alphabet = "abcdefghjkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    while True:
        pw = "".join(secrets.choice(alphabet) for _ in range(10))
        if any(c.isdigit() for c in pw) and any(c.islower() for c in pw) and any(c.isupper() for c in pw):
            break
    acc.set_password(int(user_id), pw)
    acc.log_event(int(user_id), None, "store_password_reset")
    return pw


def buyer(tg_id: Optional[int]) -> Optional[dict]:
    if not tg_id:
        return None
    u = db.fetchone("SELECT * FROM users WHERE tg_id=?", (int(tg_id),))
    if not u:
        return None
    u = dict(u)
    u["phone_label"] = phone_label(u.get("phone") or "")
    u["display"] = (u.get("first_name") or "").strip() or u["phone_label"] or "Аккаунт"
    return u


def buyers(q: str = "", limit: int = 200) -> list:
    sql = "SELECT * FROM users WHERE store_user=1"
    args = []
    d = re.sub(r"\D", "", q or "")
    if d:
        sql += " AND phone LIKE ?"
        args.append(f"%{d[-10:]}%")
    elif (q or "").strip():
        sql += " AND LOWER(first_name) LIKE ?"
        args.append(f"%{q.strip().lower()}%")
    rows = db.fetchall(sql + " ORDER BY id DESC LIMIT ?", (*args, int(limit)))
    out = []
    for u in rows:
        u = dict(u)
        u["phone_label"] = phone_label(u.get("phone") or "")
        u["courses"] = my_courses(u["tg_id"])
        u["lessons"] = my_lessons(u["tg_id"])
        out.append(u)
    return out


# ===================== доступ =====================

def access_state(subject_id: int, tg_id: Optional[int]) -> Optional[dict]:
    """Открыт ли курс человеку: куплен (доступ к предмету) или открыт его Premium.
    {"until": дата или None, "label": …, "premium": bool}. None — закрыт."""
    if not tg_id:
        return None
    sid = _orig_subject(subject_id)
    row = db.fetchone("SELECT expires_at FROM subject_access WHERE subject_id=? AND user_tg_id=?", (sid, int(tg_id)))
    if row and utils.deadline_active(row["expires_at"]):
        until = row["expires_at"]
        return {"until": until, "label": ("навсегда" if not until else "до " + _local_date(until)), "premium": False}
    if premium_opens(sid, tg_id):
        pr = premium_state(tg_id)
        return {"until": pr["until"], "label": "по Premium " + pr["label"], "premium": True}
    return None


def premium_state(tg_id: Optional[int]) -> Optional[dict]:
    """Действующий Premium: {"until", "label"}. None — нет."""
    if not tg_id:
        return None
    user = utils.get_user_by_tg(int(tg_id))
    if not user:
        return None
    row = db.fetchone("SELECT expires_at FROM premium_users WHERE user_id=?", (user["id"],))
    if not row or not utils.deadline_active(row["expires_at"]):
        return None
    until = row["expires_at"]
    return {"until": until, "label": "навсегда" if not until else "до " + _local_date(until)}


def premium_opens(subject_id: int, tg_id: Optional[int]) -> bool:
    """Premium открывает курс так же, как на Smart ENT: предметы в режиме «Премиум» и открытые,
    кроме тех, что продаются отдельно (premium_ignored)."""
    from webapp import shortcuts as sc
    subj = db.fetchone("SELECT * FROM subjects WHERE id=?", (_orig_subject(subject_id),))
    if not subj or sc.premium_ignored(dict(subj)) or sc.subject_mode(dict(subj)) not in (sc.PREMIUM, sc.OPEN):
        return False
    return premium_state(tg_id) is not None


def grant_premium(tg_id: int, days: int, actor: Optional[int]) -> str:
    """Premium на срок (0 — навсегда). Действующий более долгий Premium не укорачиваем."""
    user = utils.get_user_by_tg(int(tg_id))
    if not user:
        return ""
    cur = premium_state(tg_id)
    days = int(days or 0)
    if cur and (cur["until"] is None or (days > 0 and (utils.parse_utc_naive(cur["until"]) or datetime.utcnow())
                                         >= datetime.utcnow() + timedelta(days=days))):
        return cur["label"]
    utils.grant_premium(user["id"], days, actor or 0)
    return "навсегда" if days == 0 else "на " + days_label(days)


def extra_candidates(subject_id: int) -> list:
    """Другие курсы витрины, которые можно открыть вместе с покупкой (порядок как на витрине)."""
    rows = db.fetchall("SELECT sc.subject_id, s.title FROM store_courses sc JOIN subjects s ON s.id=sc.subject_id "
                       "WHERE sc.enabled=1 AND s.status='active' AND sc.subject_id<>? ORDER BY sc.sort_order, s.sort_order, s.id",
                       (int(subject_id),))
    return [{"id": r["subject_id"], "title": r["title"]} for r in rows]


def has_access(subject_id: int, tg_id: Optional[int]) -> bool:
    return access_state(subject_id, tg_id) is not None


def lesson_hidden(lesson_id: int) -> bool:
    """Скрыт на витрине сам урок или весь его раздел."""
    row = db.fetchone("SELECT l.section_id, lc.hidden AS lh, sc.hidden AS sh FROM lessons l "
                      "LEFT JOIN store_lesson_cfg lc ON lc.lesson_id=l.id "
                      "LEFT JOIN store_section_cfg sc ON sc.section_id=l.section_id WHERE l.id=?", (int(lesson_id),))
    return bool(row) and bool(row.get("lh") or row.get("sh"))


def lesson_bought(lesson_id: int, tg_id: Optional[int]) -> bool:
    """Урок куплен отдельно (действующий доступ к уроку, на оригинале копии)."""
    if not tg_id:
        return False
    from webapp import shortcuts as sc
    row = db.fetchone("SELECT expires_at FROM lesson_access WHERE lesson_id=? AND user_tg_id=?",
                      (sc.orig_lesson_id(int(lesson_id)), int(tg_id)))
    return bool(row) and utils.deadline_active(row["expires_at"])


def paid_for_lesson(lesson_id: int, tg_id: Optional[int]) -> bool:
    """За этот урок заплачено: куплен весь курс или сам урок. Тогда на витрине открыты и задания
    с режимом Premium: покупка на витрине и есть оплата."""
    if not tg_id or not lesson_id:
        return False
    row = db.fetchone("SELECT s.subject_id FROM lessons l JOIN sections s ON s.id=l.section_id WHERE l.id=?",
                      (int(lesson_id),))
    course_id = in_store(row["subject_id"]) if row else None
    if not course_id:
        return False
    return has_access(course_id, tg_id) or lesson_bought(lesson_id, tg_id)


def grant_lesson(lesson_id: int, tg_id: int, days: int, actor: Optional[int]) -> Optional[str]:
    """Открыть один урок (доступ к уроку, как при покупке урока на Smart ENT). Продление — от конца срока."""
    from webapp import shortcuts as sc
    lid = sc.orig_lesson_id(int(lesson_id))
    cur = db.fetchone("SELECT expires_at FROM lesson_access WHERE lesson_id=? AND user_tg_id=?", (lid, int(tg_id)))
    if cur and not cur["expires_at"]:
        return None                           # уже навсегда
    if int(days or 0) <= 0:
        until = None
    else:
        start = datetime.utcnow()
        if cur and cur["expires_at"] and utils.deadline_active(cur["expires_at"]):
            start = max(start, utils.parse_utc_naive(cur["expires_at"]) or start)
        until = (start + timedelta(days=int(days))).isoformat(timespec="seconds")
    db.execute("INSERT INTO lesson_access (lesson_id, user_tg_id, granted_by_admin, source, expires_at) VALUES (?,?,?,?,?) "
               "ON CONFLICT(lesson_id, user_tg_id) DO UPDATE SET expires_at=excluded.expires_at, "
               "granted_by_admin=excluded.granted_by_admin, source=excluded.source",
               (lid, int(tg_id), actor, "store", until))
    return until


def my_lessons(tg_id: int) -> list:
    """Уроки витрины, купленные отдельно, с курсом и сроком."""
    from webapp import shortcuts as sc
    out = []
    for r in db.fetchall("SELECT lesson_id, expires_at FROM lesson_access WHERE user_tg_id=?", (int(tg_id),)):
        if not utils.deadline_active(r["expires_at"]):
            continue
        les = db.fetchone("SELECT l.id, l.title, s.subject_id FROM lessons l JOIN sections s ON s.id=l.section_id "
                          "WHERE l.id=? AND l.status='open'", (r["lesson_id"],))
        if not les:
            continue
        cid = in_store(les["subject_id"])
        if not cid or has_access(cid, tg_id):
            continue                          # курс куплен целиком — урок и так в нём
        subj = db.fetchone("SELECT title FROM subjects WHERE id=?", (cid,))
        out.append({"id": les["id"], "title": les["title"], "course_id": cid, "course_title": (subj or {}).get("title") or "",
                    "label": "навсегда" if not r["expires_at"] else "до " + _local_date(r["expires_at"])})
    return out


def _local_date(iso) -> str:
    dt = utils.parse_utc_naive(iso) if iso else None
    if not dt:
        return str(iso or "")
    return (dt + timedelta(hours=5)).strftime("%d.%m.%Y")


def grant(subject_id: int, tg_id: int, days: int, actor: Optional[int]) -> Optional[str]:
    """Открыть курс. Продление считается от конца действующего доступа. Возвращает срок (UTC) или None — навсегда."""
    sid = _orig_subject(subject_id)
    cur = db.fetchone("SELECT expires_at FROM subject_access WHERE subject_id=? AND user_tg_id=?", (sid, int(tg_id)))
    if int(days or 0) <= 0:
        until = None
    else:
        start = datetime.utcnow()
        if cur and cur["expires_at"] and utils.deadline_active(cur["expires_at"]):
            start = max(start, utils.parse_utc_naive(cur["expires_at"]) or start)
        if cur and not cur["expires_at"]:
            return None                       # уже навсегда — не укорачиваем
        until = (start + timedelta(days=int(days))).isoformat(timespec="seconds")
    db.execute("INSERT INTO subject_access (subject_id, user_tg_id, expires_at, granted_by_admin) VALUES (?,?,?,?) "
               "ON CONFLICT(subject_id, user_tg_id) DO UPDATE SET expires_at=excluded.expires_at, "
               "granted_by_admin=excluded.granted_by_admin", (sid, int(tg_id), until, actor))
    _auto_start(sid, int(tg_id))
    return until


def revoke(subject_id: int, tg_id: int) -> None:
    db.execute("DELETE FROM subject_access WHERE subject_id=? AND user_tg_id=?", (_orig_subject(subject_id), int(tg_id)))


def _auto_start(subject_id: int, tg_id: int) -> None:
    """«Начать обучение» за покупателя: на витрине этой кнопки нет, а без неё уроки предмета не открываются."""
    try:
        from services import reward_service as rs
        user = utils.get_user_by_tg(tg_id)
        if user:
            rs.start(tg_id, user["id"], subject_id)
    except Exception as e:
        log.warning("витрина: начать обучение %s/%s: %s", subject_id, tg_id, e)


def my_courses(tg_id: int) -> list:
    out = []
    for sid in store_subject_ids(enabled_only=False):
        st = access_state(sid, tg_id)
        if st:
            s = db.fetchone("SELECT id, title FROM subjects WHERE id=?", (sid,))
            if s:
                out.append({"id": s["id"], "title": s["title"], **st})
    return out


# ===================== заявки на оплату =====================

def _receipts_dir() -> Path:
    p = Path(config.DB_PATH).resolve().parent / "uploads" / "store_receipts"
    p.mkdir(parents=True, exist_ok=True)
    return p


def pending_order(tg_id: int, subject_id: int, lesson_id: Optional[int] = None) -> Optional[dict]:
    """Заявка на проверке: на весь курс (lesson_id=None) или на один урок."""
    return db.fetchone("SELECT * FROM store_orders WHERE user_tg_id=? AND subject_id=? AND status='pending' "
                       "AND COALESCE(lesson_id, 0)=? ORDER BY id DESC LIMIT 1",
                       (int(tg_id), int(subject_id), int(lesson_id or 0)))


def sniff_type(data: bytes, declared: str = "") -> str:
    """Тип файла по первым байтам: верить имени и заголовку браузера нельзя."""
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:5] == b"%PDF-":
        return "application/pdf"
    if data[4:12] in (b"ftypheic", b"ftypheix", b"ftypmif1", b"ftypheif", b"ftyphevc"):
        return "image/heic"
    return ""


def create_order(tg_id: int, subject_id: int, data: bytes, filename: str, note: str = "",
                 lesson_id: Optional[int] = None) -> dict:
    cr = course_row(subject_id)
    if not cr or not cr.get("enabled"):
        return {"ok": False, "error": "Курс не найден."}
    lesson_id = int(lesson_id) if lesson_id else None
    if lesson_id:
        li = lesson_info(lesson_id)
        if not li or li["course_id"] != int(subject_id):
            return {"ok": False, "error": "Урок не найден в этом курсе."}
        if li["trial"]:
            return {"ok": False, "error": "Этот урок бесплатный — покупать его не нужно."}
        if not li["buyable"]:
            return {"ok": False, "error": "Уроки этого курса отдельно не продаются. Можно купить весь курс."}
        price = li["price"]
    else:
        price = int(cr.get("price") or 0)
    if price <= 0:
        return {"ok": False, "error": "У курса пока нет цены. Напишите менеджеру."}
    if not data:
        return {"ok": False, "error": "Прикрепите чек об оплате: фото или PDF."}
    if len(data) > RECEIPT_MAX_BYTES:
        return {"ok": False, "error": "Файл чека больше 10 МБ. Сделайте снимок экрана с чеком."}
    ctype = sniff_type(data)
    if ctype not in RECEIPT_TYPES:
        return {"ok": False, "error": "Чек должен быть картинкой (JPG, PNG) или PDF."}
    name = f"r{int(datetime.utcnow().timestamp())}_{secrets.token_hex(6)}{RECEIPT_TYPES[ctype]}"
    (_receipts_dir() / name).write_bytes(data)
    old = pending_order(tg_id, subject_id, lesson_id)
    if old:
        # Новый чек к той же заявке: старый файл больше не нужен
        _drop_receipt(old.get("receipt_path"))
        db.execute("UPDATE store_orders SET receipt_path=?, receipt_name=?, receipt_type=?, buyer_note=?, "
                   "amount=?, access_days=?, created_at=? WHERE id=?",
                   (name, (filename or "")[:120], ctype, (note or "").strip()[:500], price,
                    int(cr.get("access_days") or 0), utils.now_iso(), old["id"]))
        return {"ok": True, "order": get_order(old["id"]), "updated": True}
    db.execute("INSERT INTO store_orders (user_tg_id, subject_id, lesson_id, amount, access_days, receipt_path, "
               "receipt_name, receipt_type, buyer_note, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
               (int(tg_id), int(subject_id), lesson_id, price, int(cr.get("access_days") or 0), name,
                (filename or "")[:120], ctype, (note or "").strip()[:500], utils.now_iso()))
    row = db.fetchone("SELECT id FROM store_orders WHERE user_tg_id=? ORDER BY id DESC LIMIT 1", (int(tg_id),))
    return {"ok": True, "order": get_order(row["id"])}


def _drop_receipt(name: Optional[str]) -> None:
    if not name:
        return
    try:
        (_receipts_dir() / os.path.basename(name)).unlink()
    except OSError:
        pass


def receipt_file(order: dict) -> Optional[Path]:
    name = os.path.basename(order.get("receipt_path") or "")
    p = _receipts_dir() / name if name else None
    return p if p and p.exists() else None


def get_order(order_id: int) -> Optional[dict]:
    o = db.fetchone("SELECT * FROM store_orders WHERE id=?", (int(order_id),))
    return _decorate(o) if o else None


def _decorate(o: dict) -> dict:
    o = dict(o)
    s = db.fetchone("SELECT title FROM subjects WHERE id=?", (o["subject_id"],))
    u = db.fetchone("SELECT first_name, phone FROM users WHERE tg_id=?", (o["user_tg_id"],))
    o["course_title"] = (s or {}).get("title") or f"Предмет {o['subject_id']}"
    o["lesson_title"] = ""
    if o.get("lesson_id"):
        les = db.fetchone("SELECT title FROM lessons WHERE id=?", (o["lesson_id"],))
        o["lesson_title"] = (les or {}).get("title") or f"Урок {o['lesson_id']}"
    o["what"] = (f"урок «{o['lesson_title']}»" if o.get("lesson_id") else "весь курс")
    o["buyer_name"] = (u or {}).get("first_name") or ""
    o["buyer_phone"] = phone_label((u or {}).get("phone") or "")
    o["amount_label"] = money(o.get("amount"))
    o["access_label"] = days_label(o.get("access_days"))
    o["created_label"] = _local_dt(o.get("created_at"))
    o["decided_label"] = _local_dt(o.get("decided_at"))
    o["until_label"] = ("навсегда" if o.get("status") == "approved" and not o.get("access_until")
                        else (_local_date(o["access_until"]) if o.get("access_until") else ""))
    o["status_label"] = {"pending": "⏳ ждёт проверки", "approved": "✅ доступ открыт",
                         "rejected": "❌ отклонена", "cancelled": "отменена"}.get(o.get("status"), o.get("status"))
    o["is_pdf"] = o.get("receipt_type") == "application/pdf"
    o["premium_label"] = ("" if o.get("grant_premium") in (None, "") else
                          ("навсегда" if str(o["grant_premium"]) == "0" else days_label(o["grant_premium"])))
    o["extra_titles"] = []
    for x in (o.get("grant_extra") or "").split(","):
        if x.strip().isdigit():
            r = db.fetchone("SELECT title FROM subjects WHERE id=?", (int(x),))
            if r:
                o["extra_titles"].append(r["title"])
    return o


def _local_dt(iso) -> str:
    dt = utils.parse_utc_naive(iso) if iso else None
    if not dt:
        return ""
    return (dt + timedelta(hours=5)).strftime("%d.%m.%Y %H:%M")


def orders(status: str = "pending", limit: int = 100) -> list:
    if status == "all":
        rows = db.fetchall("SELECT * FROM store_orders ORDER BY id DESC LIMIT ?", (int(limit),))
    else:
        rows = db.fetchall("SELECT * FROM store_orders WHERE status=? ORDER BY id DESC LIMIT ?", (status, int(limit)))
    return [_decorate(r) for r in rows]


def my_orders(tg_id: int) -> list:
    return [_decorate(r) for r in db.fetchall(
        "SELECT * FROM store_orders WHERE user_tg_id=? ORDER BY id DESC LIMIT 30", (int(tg_id),))]


def counts() -> dict:
    row = db.fetchone("SELECT SUM(status='pending') AS p, SUM(status='approved') AS a, "
                      "SUM(CASE WHEN status='approved' THEN amount ELSE 0 END) AS money FROM store_orders")
    b = db.fetchone("SELECT COUNT(*) AS c FROM users WHERE store_user=1")
    return {"pending": int((row or {}).get("p") or 0), "approved": int((row or {}).get("a") or 0),
            "money": money((row or {}).get("money") or 0), "buyers": int((b or {}).get("c") or 0)}


def approve(order_id: int, actor: Optional[int], premium_days: Optional[int] = None, extra_ids=()) -> dict:
    """Открыть оплаченное. premium_days — выдать и Premium на этот срок (0 — навсегда; None — без Premium);
    extra_ids — открыть ещё и эти предметы витрины на срок заявки."""
    o = db.fetchone("SELECT * FROM store_orders WHERE id=?", (int(order_id),))
    if not o:
        return {"ok": False, "error": "Заявка не найдена."}
    if o["status"] == "approved":
        return {"ok": True, "already": True, "order": get_order(o["id"])}
    if o["status"] != "pending":
        return {"ok": False, "error": "Заявка уже закрыта."}
    # Сначала занимаем заявку, потом выдаём доступ: две кнопки (сайт и бот) не выдадут его дважды
    with db.db_lock() as conn:
        cur = conn.execute("UPDATE store_orders SET status='approving' WHERE id=? AND status='pending'", (o["id"],))
        if cur.rowcount != 1:
            return {"ok": True, "already": True, "order": get_order(o["id"])}
    try:
        if o.get("lesson_id"):
            until = grant_lesson(o["lesson_id"], o["user_tg_id"], int(o.get("access_days") or 0), actor)
        else:
            until = grant(o["subject_id"], o["user_tg_id"], int(o.get("access_days") or 0), actor)
    except Exception:
        db.execute("UPDATE store_orders SET status='pending' WHERE id=?", (o["id"],))
        raise
    days = int(o.get("access_days") or 0)
    gp, gx = None, []
    if premium_days is not None:
        grant_premium(o["user_tg_id"], int(premium_days), actor)
        gp = str(int(premium_days))
    allowed = {c["id"] for c in extra_candidates(o["subject_id"])}
    for sid in extra_ids or ():
        try:
            sid = int(sid)
        except (TypeError, ValueError):
            continue
        if sid in allowed and sid not in gx:
            grant(sid, o["user_tg_id"], days, actor)
            gx.append(sid)
    db.execute("UPDATE store_orders SET status='approved', decided_at=?, decided_by=?, access_until=?, "
               "grant_premium=?, grant_extra=? WHERE id=?",
               (utils.now_iso(), actor, until, gp, ",".join(map(str, gx)) or None, o["id"]))
    return {"ok": True, "order": get_order(o["id"])}


def reject(order_id: int, actor: Optional[int], reason: str = "") -> dict:
    o = db.fetchone("SELECT * FROM store_orders WHERE id=?", (int(order_id),))
    if not o:
        return {"ok": False, "error": "Заявка не найдена."}
    if o["status"] != "pending":
        return {"ok": False, "error": "Заявка уже закрыта."}
    db.execute("UPDATE store_orders SET status='rejected', decided_at=?, decided_by=?, admin_note=? "
               "WHERE id=? AND status='pending'",
               (utils.now_iso(), actor, (reason or "Оплата не найдена").strip()[:300], o["id"]))
    return {"ok": True, "order": get_order(o["id"])}


def cancel(order_id: int, tg_id: int) -> bool:
    o = db.fetchone("SELECT * FROM store_orders WHERE id=? AND user_tg_id=? AND status='pending'",
                    (int(order_id), int(tg_id)))
    if not o:
        return False
    db.execute("UPDATE store_orders SET status='cancelled', decided_at=? WHERE id=?", (utils.now_iso(), o["id"]))
    return True


def order_card(order: dict) -> tuple:
    """Текст и кнопки заявки для бота."""
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
    site = str(getattr(config, "SITE_URL", "") or "").rstrip("/")
    text = (f"🛒 <b>Витрина: заявка №{order['id']}</b> · {order['status_label']}\n\n"
            f"Курс: <b>{_esc(order['course_title'])}</b>\n"
            + (f"Покупка: <b>один урок «{_esc(order['lesson_title'])}»</b>\n" if order.get("lesson_id") else "Покупка: <b>весь курс</b>\n")
            + f"Сумма: <b>{order['amount_label']}</b> · срок: {order['access_label']}\n"
            f"Покупатель: {_esc(order['buyer_name'])}, {order['buyer_phone']}\n"
            + (f"Комментарий: {_esc(order.get('buyer_note') or '')}\n" if order.get("buyer_note") else "")
            + ("\nПроверьте поступление на Kaspi и нажмите кнопку." if order.get("status") == "pending" else ""))
    rows = []
    if order.get("status") == "pending":
        rows.append([InlineKeyboardButton(text="✅ Дать доступ", callback_data=f"store:ok:{order['id']}"),
                     InlineKeyboardButton(text="❌ Отклонить", callback_data=f"store:no:{order['id']}")])
    if site.startswith("https://"):
        rows.append([InlineKeyboardButton(text="📋 Все заявки на сайте", url=f"{site}/admin/store")])
    return text, InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


async def send_order(bot, chat_id: int, order: dict) -> None:
    """Заявка одному админу: фото чека (или PDF) с подписью и кнопками."""
    import asyncio
    from aiogram.types import BufferedInputFile
    text, kb = order_card(order)
    path = receipt_file(order)
    data = await asyncio.to_thread(path.read_bytes) if path else b""
    if data and order.get("receipt_type") in ("image/jpeg", "image/png", "image/webp"):
        await bot.send_photo(chat_id, BufferedInputFile(data, filename=path.name), caption=text, parse_mode="HTML", reply_markup=kb)
    elif data:
        await bot.send_document(chat_id, BufferedInputFile(data, filename=path.name), caption=text, parse_mode="HTML", reply_markup=kb)
    else:
        await bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=kb)


async def notify_admins(order: dict) -> int:
    """Новая заявка — администраторам в бота: чек и кнопки «Открыть доступ» / «Отклонить»."""
    from aiogram import Bot
    sent = 0
    bot = Bot(token=config.BOT_TOKEN)
    try:
        for admin_id in config.ADMIN_IDS:
            try:
                await send_order(bot, admin_id, order)
                sent += 1
            except Exception as e:
                log.warning("витрина: заявка %s админу %s: %s", order["id"], admin_id, e)
    finally:
        try:
            await bot.session.close()
        except Exception:
            pass
    return sent


# ===================== Telegram покупателя (v105) =====================

def link_token(tg_id: int) -> str:
    """Личный код ссылки на бота для покупателя (создаётся один раз)."""
    u = db.fetchone("SELECT id, store_link_token FROM users WHERE tg_id=? AND store_user=1", (int(tg_id),))
    if not u:
        return ""
    if u.get("store_link_token"):
        return u["store_link_token"]
    tok = secrets.token_urlsafe(12).replace("-", "x").replace("_", "y")
    db.execute("UPDATE users SET store_link_token=? WHERE id=?", (tok, u["id"]))
    return tok


def bot_link(tg_id: int) -> str:
    """Ссылка «открыть бота» для этого покупателя: бот сам запомнит его Telegram — юзернейм не нужен."""
    tok = link_token(tg_id)
    return f"https://t.me/{config.WEB_BOT_USERNAME}?start=shop_{tok}" if tok else ""


def buyer_chat(tg_id: int) -> Optional[int]:
    u = db.fetchone("SELECT store_tg_chat FROM users WHERE tg_id=? AND store_user=1", (int(tg_id),))
    return int(u["store_tg_chat"]) if u and u.get("store_tg_chat") else None


def link_by_token(token: str, chat_id: int) -> Optional[dict]:
    """Покупатель открыл бота по своей ссылке: запоминаем его Telegram. None — ссылка не наша/устарела."""
    tok = re.sub(r"[^A-Za-z0-9]", "", token or "")[:40]
    if len(tok) < 10:
        return None
    u = db.fetchone("SELECT * FROM users WHERE store_link_token=? AND store_user=1", (tok,))
    if not u:
        return None
    db.execute("UPDATE users SET store_tg_chat=? WHERE id=?", (int(chat_id), u["id"]))
    try:
        from services import account_service as acc
        acc.log_event(u["id"], u["tg_id"], "store_telegram_linked", f"chat={int(chat_id)}")
    except Exception:
        pass
    return buyer(u["tg_id"])


def _url_button(text: str, url: str):
    from aiogram.types import InlineKeyboardButton
    return InlineKeyboardButton(text=text, url=url) if (url or "").startswith("https://") else None


def buyer_message(order: dict) -> tuple:
    """Сообщение покупателю об итоге заявки и кнопки."""
    from aiogram.types import InlineKeyboardMarkup
    site = store_url()
    what = (f"урок «{_esc(order['lesson_title'])}» из курса «{_esc(order['course_title'])}»" if order.get("lesson_id")
            else f"курс «{_esc(order['course_title'])}»")
    rows = []
    if order.get("status") == "approved":
        lines = [f"✅ <b>Доступ открыт!</b>", "", f"Открыт {what}.",
                 f"Срок: {order['until_label'] or 'навсегда'}."]
        if order.get("premium_label"):
            lines.append(f"💎 Premium: {order['premium_label']}.")
        if order.get("extra_titles"):
            lines.append("➕ Также открыты: " + ", ".join(_esc(t) for t in order["extra_titles"]) + ".")
        lines += ["", "Учитесь на сайте: «Мои курсы» → «Начать». Уроки идут по программе курса."]
        b = _url_button("📚 Мои курсы", f"{site}/my" if site else "")
        if b:
            rows.append([b])
    else:
        lines = [f"❌ <b>Заявка №{order['id']} отклонена</b>", "", f"Покупка: {what}.",
                 f"Причина: {_esc(order.get('admin_note') or 'оплата не найдена')}.", "",
                 "Если вы уже оплатили, отправьте правильный чек на сайте или напишите менеджеру."]
        b = _url_button("📎 Отправить чек заново", f"{site}/buy/{order['subject_id']}"
                        + (f"?lesson={order['lesson_id']}" if order.get("lesson_id") else "") if site else "")
        if b:
            rows.append([b])
    from webapp import store as _sw
    m = _sw.manager_links(settings())
    mrow = [x for x in (_url_button("💬 Менеджер в Telegram", m["tg_url"]), _url_button("💬 WhatsApp", m["wa_url"])) if x]
    if mrow:
        rows.append(mrow)
    return "\n".join(lines), (InlineKeyboardMarkup(inline_keyboard=rows) if rows else None)


async def notify_buyer(order_id: int) -> bool:
    """Итог заявки — покупателю в его Telegram (если он привязал бота). Тихо, если не привязал."""
    import asyncio
    from aiogram import Bot
    o = await asyncio.to_thread(get_order, int(order_id))
    if not o or o.get("status") not in ("approved", "rejected"):
        return False
    chat = await asyncio.to_thread(buyer_chat, o["user_tg_id"])
    if not chat:
        return False
    text, kb = await asyncio.to_thread(buyer_message, o)
    bot = Bot(token=config.BOT_TOKEN)
    try:
        await bot.send_message(chat, text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
        return True
    except Exception as e:
        log.warning("витрина: уведомление покупателю (заявка %s): %s", order_id, e)
        return False
    finally:
        try:
            await bot.session.close()
        except Exception:
            pass


def _esc(s: str) -> str:
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


# ===================== урок на витрине =====================

def lesson_detail(lesson_id: int, tg_id: Optional[int]) -> Optional[dict]:
    """Урок на витрине. Правило одно: пробный (на Smart ENT без отметки «платный»)
    открыт всем, остальные — тем, кто купил курс. Всё остальное (что показать
    внутри урока, прогресс, тесты) решает обычная страница урока Smart ENT."""
    from webapp import learning as lr
    from webapp import shortcuts as sc
    raw = db.fetchone("SELECT * FROM lessons WHERE id=?", (int(lesson_id),))
    if not raw or raw["status"] != "open":
        return None
    section = db.fetchone("SELECT * FROM sections WHERE id=?", (raw["section_id"],))
    if not section:
        return None
    course_id = in_store(section["subject_id"])
    if not course_id or lesson_hidden(lesson_id):
        return None                           # не на витрине или скрыт админом
    lesson = sc.resolve_lesson(dict(raw))
    trial = is_trial(_smart_free(raw, lesson), course_row(course_id),
                     db.fetchone("SELECT * FROM store_lesson_cfg WHERE lesson_id=?", (int(lesson_id),)))
    bought = has_access(course_id, tg_id)
    lesson_paid = not bought and lesson_bought(lesson_id, tg_id)

    def _full(d):
        if d and d.get("access_state") == "full":
            d["free_view"] = True            # на витрине конспект открыт на странице, без Telegram
            d["store_course_id"] = course_id
            d["store_trial"] = trial and not bought and not lesson_paid
            d["store_lesson_only"] = lesson_paid
            return d
        return None

    if bought:
        d = lr._lesson_detail_core(int(lesson_id), tg_id)
        if d and d.get("access_state") == "need_start":
            _auto_start(section["subject_id"], tg_id)
            d = lr._lesson_detail_core(int(lesson_id), tg_id)
        if d and d.get("access_state") in ("full", "wrong_platform"):
            if d["access_state"] == "full":
                _full(d)
            d["store_course_id"] = course_id
            return d
    if trial or lesson_paid:
        # Пробный урок или купленный отдельно: если обычные правила Smart ENT его открывают —
        # с прогрессом; иначе (предмет закрыт целиком) — целиком, но тест без сохранения
        if tg_id:
            d = _full(lr._lesson_detail_core(int(lesson_id), tg_id))
            if d:
                return d
        d = lr.lesson_guest_full_sync(int(lesson_id))
        if d:
            _full(d)
            d["store_course_id"] = course_id
            return d
        return None
    subject = db.fetchone("SELECT * FROM subjects WHERE id=?", (section["subject_id"],))
    lesson["url_id"] = int(lesson_id)
    return {"lesson": lesson, "section": dict(section), "subject": dict(subject or {}),
            "access_state": "store_locked", "store_course_id": course_id}
