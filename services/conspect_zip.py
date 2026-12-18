"""
v125: конспекты многих уроков одним ZIP прямо в боте — без захода в каждый урок.

ZIP (до 19 МБ: больше бот у Telegram не скачает; если не влезает — несколько ZIP по очереди):

    Биология/                        ← предмет, как он назван на сайте (можно с [id:3])
      01 Клетка/                     ← раздел (номер в начале — только для порядка)
        01 Строение клетки/          ← урок
          001.jpg  002.jpg  …        ← страницы конспекта по порядку имён (1, 2, … 10 — по числу)
        02 Деление клетки/
          001.jpg …

Страницы ложатся в Telegram (file_id) — на сервере не занимают ни байта: бот отправляет их себе
в чат админа файлами (без сжатия), запоминает file_id и сразу удаляет эти сообщения.

Предмет должен уже быть (его режим и цена настраиваются на сайте). Раздела или урока нет — создаётся
(новый урок закрыт для учеников, как при создании в боте). Где конспект уже был — админ выбирает:
заменить (старые страницы — в корзину на 48 часов), добавить в конец или пропустить такие уроки.
Каждая загрузка пишется в conspect_zip_runs — «↩️ Отменить загрузку» возвращает всё как было.
"""
import asyncio
import io
import json
import logging
import re
import unicodedata
import zipfile
from typing import Optional

import database as db

log = logging.getLogger(__name__)

MAX_ZIP = 20 * 1024 * 1024            # больше бот скачать не может (ограничение Telegram)
MAX_UNZIPPED = 400 * 1024 * 1024      # защита от «ZIP-бомбы»
MAX_PAGES = 2000
MAX_PAGE = 15 * 1024 * 1024
IMG_EXT = (".jpg", ".jpeg", ".png", ".webp")
BATCH = 10                            # страниц за один запрос Telegram (альбом файлов)
PAUSE = 1.1                           # пауза между альбомами — не упираться в лимит Telegram

_ID = re.compile(r"\[\s*id\s*[:=]\s*(\d+)\s*\]", re.I)
_NUM = re.compile(r"^\s*(?:(?:урок|сабақ|lesson|раздел|бөлім|тема|модуль|глава|часть)\s*)?№?\s*(\d{1,3})"
                  r"\s*[.)\-:_]?\s+", re.I)
_LEAD_DIGITS = re.compile(r"^\s*\d{1,3}\s*[.)\-_]?\s+")


# ============================== имена ==============================

def _fix_name(info: zipfile.ZipInfo) -> str:
    """Имя файла в ZIP. Без флага UTF-8 Python читает имя как cp437 — кириллица из Windows (cp866)
    и старых архиваторов превращается в кракозябры; возвращаем как было."""
    name = info.filename
    if not info.flag_bits & 0x800:
        try:
            raw = name.encode("cp437")
        except UnicodeEncodeError:
            raw = None
        if raw is not None:
            for enc in ("utf-8", "cp866"):
                try:
                    name = raw.decode(enc)
                    break
                except UnicodeDecodeError:
                    continue
    return unicodedata.normalize("NFC", name.replace("\\", "/"))


def take_id(name: str) -> tuple:
    m = _ID.search(name or "")
    return (int(m.group(1)) if m else None), _ID.sub("", name or "").strip()


def number_of(name: str) -> Optional[int]:
    m = _NUM.match(take_id(name)[1])
    return int(m.group(1)) if m else None


def clean_title(name: str) -> str:
    """Название для нового раздела/урока: без [id] и без голого номера «01 » (его даёт порядок)."""
    t = take_id(name)[1]
    t2 = _LEAD_DIGITS.sub("", t, count=1).strip()
    return (t2 or t).strip()[:200]


def norm(name: str) -> str:
    t = unicodedata.normalize("NFC", take_id(name)[1]).lower().replace("ё", "е")
    t = _NUM.sub("", t, count=1)
    return re.sub(r"[\W_]+", " ", t).strip()


def _natural(s: str) -> list:
    return [int(x) if x.isdigit() else x.lower() for x in re.split(r"(\d+)", s)]


# ============================== разбор ZIP ==============================

def _subjects() -> list:
    return [dict(r) for r in db.fetchall("SELECT id, title FROM subjects ORDER BY sort_order, id")]


def _find_subject(name: str, subs: list) -> Optional[dict]:
    sid, _ = take_id(name)
    if sid:
        return next((s for s in subs if s["id"] == sid), None)
    n = norm(name)
    hits = [s for s in subs if norm(s["title"]) == n]
    return hits[0] if len(hits) == 1 else None


def _find_section(subject_id: int, name: str) -> Optional[dict]:
    sid, _ = take_id(name)
    rows = [dict(r) for r in db.fetchall("SELECT id, title FROM sections WHERE subject_id=? ORDER BY sort_order, id",
                                         (subject_id,))]
    if sid:
        return next((r for r in rows if r["id"] == sid), None)
    n = norm(name)
    hits = [r for r in rows if norm(r["title"]) == n]
    return hits[0] if len(hits) == 1 else None


def _find_lesson(section_id: Optional[int], name: str) -> Optional[dict]:
    if not section_id:
        return None
    lid, _ = take_id(name)
    rows = [dict(r) for r in db.fetchall("SELECT id, title FROM lessons WHERE section_id=? ORDER BY sort_order, id",
                                         (section_id,))]
    if lid:
        return next((r for r in rows if r["id"] == lid), None)
    n = norm(name)
    if n:
        hits = [r for r in rows if norm(r["title"]) == n]
        return hits[0] if len(hits) == 1 else None
    num = number_of(name)                       # папка — просто «05»: урок с тем же номером в названии
    if num is None:
        try:
            num = int(take_id(name)[1].strip())
        except ValueError:
            return None
    hits = [r for r in rows if number_of(r["title"] + " ") == num]
    return hits[0] if len(hits) == 1 else None


def _page_count(lesson_id: int) -> int:
    from webapp import shortcuts as sc
    r = db.fetchone("SELECT COUNT(*) AS c FROM lesson_images WHERE lesson_id=?", (sc.orig_lesson_id(lesson_id),))
    return (r["c"] if r else 0) or 0


def parse(blob: bytes) -> dict:
    """План загрузки: какие уроки, сколько страниц, где уже есть конспект, что не так."""
    out = {"lessons": [], "errors": [], "warnings": [], "pages": 0, "bytes": 0}
    try:
        zf = zipfile.ZipFile(io.BytesIO(blob))
    except zipfile.BadZipFile:
        out["errors"].append("Это не ZIP-архив (или он повреждён).")
        return out
    infos = [i for i in zf.infolist() if not i.is_dir()]
    if sum(i.file_size for i in infos) > MAX_UNZIPPED:
        out["errors"].append("В архиве больше 400 МБ после распаковки — так не бывает у конспектов, проверьте файл.")
        return out
    subs = _subjects()
    groups: dict = {}          # (subject, section, lesson) -> [(путь, info)]
    skipped_other, skipped_pdf, outside = [], [], []
    for info in infos:
        path = _fix_name(info).strip("/")
        parts = [p for p in path.split("/") if p]
        if not parts or any(p.startswith(("__MACOSX", ".")) for p in parts) or parts[-1].lower() in ("thumbs.db",):
            continue
        fname = parts[-1]
        low = fname.lower()
        if not low.endswith(IMG_EXT):
            (skipped_pdf if low.endswith((".pdf", ".docx", ".doc", ".pptx")) else skipped_other).append(path)
            continue
        dirs = parts[:-1]
        k = next((i for i, d in enumerate(dirs) if _find_subject(d, subs)), None)
        if k is None:
            if len(dirs) < 3:
                outside.append(path)
                continue
            k = len(dirs) - 3
        if len(dirs) < k + 3:
            outside.append(path)
            continue
        key = (dirs[k], dirs[k + 1], dirs[k + 2])
        groups.setdefault(key, []).append((path, info))
    if outside:
        out["errors"].append(f"{len(outside)} картинок лежат не в папках «Предмет / Раздел / Урок» — пропущены "
                             f"(например: {outside[0]}).")
    if skipped_pdf:
        out["warnings"].append(f"{len(skipped_pdf)} файлов PDF/Word пропущены: конспект нужен картинками (JPG или PNG) "
                               f"— страница = картинка. Например: {skipped_pdf[0]}")
    if skipped_other:
        out["warnings"].append(f"{len(skipped_other)} лишних файлов пропущено (не картинки), например: {skipped_other[0]}")
    sec_cache: dict = {}
    total_pages = 0
    for (s_name, sec_name, les_name) in sorted(groups, key=lambda k: (_natural(k[0]), _natural(k[1]), _natural(k[2]))):
        files = sorted(groups[(s_name, sec_name, les_name)], key=lambda x: _natural(x[0]))
        item = {"subject_dir": s_name, "section_dir": sec_name, "lesson_dir": les_name,
                "files": [p for p, _ in files], "problems": []}
        big = [p for p, i in files if i.file_size > MAX_PAGE]
        if big:
            item["problems"].append(f"страницы больше 15 МБ: {len(big)} — уменьшите их")
            item["files"] = [p for p in item["files"] if p not in big]
        subj = _find_subject(s_name, subs)
        if not subj:
            item["error"] = f"предмет «{take_id(s_name)[1]}» не найден"
        else:
            item["subject_id"], item["subject_title"] = subj["id"], subj["title"]
            skey = (subj["id"], norm(sec_name), take_id(sec_name)[0])
            if skey not in sec_cache:
                sec_cache[skey] = _find_section(subj["id"], sec_name)
            sec = sec_cache[skey]
            item["section_id"] = sec["id"] if sec else None
            item["section_title"] = sec["title"] if sec else clean_title(sec_name)
            les = _find_lesson(item["section_id"], les_name)
            item["lesson_id"] = les["id"] if les else None
            item["lesson_title"] = les["title"] if les else clean_title(les_name)
            item["existing"] = _page_count(les["id"]) if les else 0
            if take_id(les_name)[0] and not les:
                item["error"] = f"урок [id:{take_id(les_name)[0]}] не найден в этом разделе"
            elif take_id(sec_name)[0] and not sec:
                item["error"] = f"раздел [id:{take_id(sec_name)[0]}] не найден в этом предмете"
        if len(item["files"]) == 0 and not item.get("error"):
            item["error"] = "нет ни одной страницы"
        if not item.get("error"):
            total_pages += len(item["files"])
            out["bytes"] += sum(i.file_size for p, i in files if p in item["files"])
        out["lessons"].append(item)
    if total_pages > MAX_PAGES:
        out["errors"].append(f"Страниц {total_pages} — больше {MAX_PAGES} за раз. Разделите архив.")
    out["pages"] = total_pages
    if not groups and not out["errors"]:
        out["errors"].append("В архиве нет картинок в папках «Предмет / Раздел / Урок».")
    return out


def counts(plan: dict) -> dict:
    ok = [x for x in plan["lessons"] if not x.get("error")]
    return {"lessons": len(ok), "new_lessons": sum(1 for x in ok if not x.get("lesson_id")),
            "new_sections": len({(x["subject_id"], norm(x["section_dir"])) for x in ok if not x.get("section_id")}),
            "with_pages": sum(1 for x in ok if x.get("existing")), "bad": len(plan["lessons"]) - len(ok),
            "pages": plan["pages"]}


# ============================== журнал загрузок ==============================

def ensure_schema() -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS conspect_zip_runs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        actor INTEGER, file_name TEXT, mode TEXT, status TEXT DEFAULT 'running',
        created_at TEXT DEFAULT CURRENT_TIMESTAMP, finished_at TEXT,
        report TEXT, undo TEXT)""")


def _validate_image(data: bytes) -> bool:
    try:
        from PIL import Image
        with Image.open(io.BytesIO(data)) as im:
            im.verify()
        return True
    except Exception:
        return False


def _create_section(subject_id: int, title: str) -> int:
    cur = db.execute("INSERT INTO sections (subject_id, title, sort_order) VALUES (?,?,"
                     "COALESCE((SELECT MAX(sort_order)+1 FROM sections WHERE subject_id=?),0))",
                     (subject_id, title[:200], subject_id))
    return cur.lastrowid


def _create_lesson(section_id: int, title: str) -> int:
    from webapp import shortcuts as sc
    subj = db.fetchone("SELECT s.* FROM subjects s JOIN sections sec ON sec.subject_id=s.id WHERE sec.id=?",
                       (section_id,))
    paid = 1 if (subj and sc.subject_mode(dict(subj)) == sc.PREMIUM) else 0
    cur = db.execute("INSERT INTO lessons (section_id, title, status, is_paid, sort_order) VALUES (?,?, 'closed', ?, "
                     "COALESCE((SELECT MAX(sort_order)+1 FROM lessons WHERE section_id=?),0))",
                     (section_id, title[:200], paid, section_id))
    return cur.lastrowid


async def _send_album(bot, chat_id: int, batch: list) -> list:
    """Альбом файлов себе в чат → [(file_id, file_unique_id, message_id)]. Ждёт, если Telegram просит."""
    from aiogram.exceptions import TelegramRetryAfter, TelegramNetworkError
    from aiogram.types import BufferedInputFile, InputMediaDocument
    for attempt in range(6):
        media = [InputMediaDocument(media=BufferedInputFile(data, filename=name)) for name, data in batch]
        try:
            msgs = await bot.send_media_group(chat_id, media=media, disable_notification=True)
            return [(m.document.file_id, m.document.file_unique_id, m.message_id) for m in msgs if m.document]
        except TelegramRetryAfter as e:
            await asyncio.sleep(min(int(e.retry_after) + 1, 120))
        except TelegramNetworkError:
            await asyncio.sleep(3 * (attempt + 1))
    raise RuntimeError("Telegram не принял страницы после нескольких попыток")


async def _delete_later(bot, chat_id: int, ids: list) -> None:
    for i in range(0, len(ids), 100):
        try:
            await bot.delete_messages(chat_id, ids[i:i + 100])
        except Exception as e:                 # старше 48 ч бот удалить не может — только сам админ
            log.info("конспекты ZIP: не удалил служебные сообщения: %s", e)


async def apply(bot, chat_id: int, actor: int, blob: bytes, plan: dict, mode: str, file_name: str = "",
                progress=None) -> dict:
    """Загрузить. mode: replace — старые страницы в корзину; append — добавить в конец; empty — только уроки
    без конспекта. Возвращает итог с номером загрузки (для отмены)."""
    from services import trash
    from webapp import shortcuts as sc
    ensure_schema()
    run_id = db.execute("INSERT INTO conspect_zip_runs (actor, file_name, mode) VALUES (?,?,?)",
                        (actor, file_name[:200], mode)).lastrowid
    undo = {"pages": [], "trash": [], "lessons": [], "sections": []}
    res = {"run_id": run_id, "done": [], "skipped": [], "failed": [], "pages": 0, "new_lessons": [],
           "new_sections": 0}
    zf = zipfile.ZipFile(io.BytesIO(blob))
    names = {_fix_name(i).strip("/"): i for i in zf.infolist() if not i.is_dir()}
    todo = [x for x in plan["lessons"] if not x.get("error")]
    total_pages = sum(len(x["files"]) for x in todo)
    sec_made: dict = {}
    done_pages = 0
    for n, item in enumerate(todo, 1):
        title = item["lesson_title"]
        try:
            if mode == "empty" and item.get("existing"):
                res["skipped"].append((title, "конспект уже есть"))
                continue
            sec_id = item.get("section_id")
            if not sec_id:
                skey = (item["subject_id"], norm(item["section_dir"]))
                sec_id = sec_made.get(skey)
                if not sec_id:
                    sec_id = await asyncio.to_thread(_create_section, item["subject_id"], item["section_title"])
                    sec_made[skey] = sec_id
                    undo["sections"].append(sec_id)
                    res["new_sections"] += 1
            les_id = item.get("lesson_id")
            if les_id is None:                 # урок могли создать этой же загрузкой (две папки одного урока)
                found = await asyncio.to_thread(_find_lesson, sec_id, item["lesson_dir"])
                les_id = found["id"] if found else None
                if les_id is None:
                    les_id = await asyncio.to_thread(_create_lesson, sec_id, item["lesson_title"])
                    undo["lessons"].append(les_id)
                    res["new_lessons"].append(les_id)
            target = sc.orig_lesson_id(les_id)
            pages, bad = [], 0
            for path in item["files"]:
                data = zf.read(names[path])
                if not _validate_image(data):
                    bad += 1
                    continue
                pages.append((path.rsplit("/", 1)[-1], data))
            if not pages:
                res["failed"].append((title, "ни одна картинка не открылась"))
                continue
            uploaded, msg_ids = [], []
            for i in range(0, len(pages), BATCH):
                got = await _send_album(bot, chat_id, pages[i:i + BATCH])
                for (fid, uid, mid), (name, _d) in zip(got, pages[i:i + BATCH]):
                    uploaded.append((fid, uid, name))
                    msg_ids.append(mid)
                done_pages += len(got)
                if progress:
                    try:
                        await progress(n, len(todo), done_pages, total_pages)
                    except Exception:
                        pass
                await asyncio.sleep(PAUSE)
            asyncio.ensure_future(_delete_later(bot, chat_id, msg_ids))

            def _save():
                tid = None
                if mode == "replace" and db.fetchone("SELECT 1 FROM lesson_images WHERE lesson_id=?", (target,)):
                    tid = trash.trash_conspect(target, actor, "bot", True, False)
                have = {r["file_unique_id"] for r in db.fetchall(
                    "SELECT file_unique_id FROM lesson_images WHERE lesson_id=?", (target,)) if r["file_unique_id"]}
                base = (db.fetchone("SELECT COALESCE(MAX(sort_order),0) AS m FROM lesson_images WHERE lesson_id=?",
                                    (target,)) or {}).get("m") or 0
                ids, dup = [], 0
                for k, (fid, uid, name) in enumerate(uploaded, 1):
                    if uid and uid in have:
                        dup += 1
                        continue
                    have.add(uid)
                    ids.append(db.execute(
                        "INSERT INTO lesson_images (lesson_id, image_path, sort_order, file_id, file_unique_id, storage, "
                        "as_document, file_name, added_by) VALUES (?, '', ?, ?, ?, 'telegram', 1, ?, ?)",
                        (target, base + k, fid, uid, name[:200], actor)).lastrowid)
                from services import notes_storage as ns
                ns.renumber(target)
                return tid, ids, dup
            tid, ids, dup = await asyncio.to_thread(_save)
            if tid:
                undo["trash"].append(tid)
            undo["pages"].extend(ids)
            res["pages"] += len(ids)
            note = []
            if item.get("existing") and mode == "replace":
                note.append(f"старые {item['existing']} стр. в корзине")
            if item.get("existing") and mode == "append":
                note.append(f"добавлено к {item['existing']} стр.")
            if dup:
                note.append(f"{dup} уже были — не дублировал")
            if bad:
                note.append(f"{bad} не открылись")
            res["done"].append((title, len(ids), ", ".join(note), les_id in res["new_lessons"]))
        except Exception as e:
            log.exception("конспекты ZIP: урок %s", title)
            res["failed"].append((title, str(e)[:120]))
        finally:
            db.execute("UPDATE conspect_zip_runs SET undo=? WHERE id=?", (json.dumps(undo), run_id))
    db.execute("UPDATE conspect_zip_runs SET status='done', finished_at=CURRENT_TIMESTAMP, report=?, undo=? WHERE id=?",
               (json.dumps({k: v for k, v in res.items() if k != "run_id"}, ensure_ascii=False), json.dumps(undo), run_id))
    return res


def get_run(run_id: int) -> Optional[dict]:
    ensure_schema()
    r = db.fetchone("SELECT * FROM conspect_zip_runs WHERE id=?", (int(run_id),))
    return dict(r) if r else None


def open_new_lessons(run_id: int) -> int:
    r = get_run(run_id) or {}
    ids = (json.loads(r.get("undo") or "{}") or {}).get("lessons") or []
    n = 0
    for lid in ids:
        n += db.execute("UPDATE lessons SET status='open' WHERE id=? AND status<>'open'", (int(lid),)).rowcount
    return n


def undo_run(run_id: int, actor: int) -> dict:
    """Отменить загрузку: её страницы убрать, старые конспекты вернуть из корзины, созданные пустые уроки
    и разделы удалить."""
    from services import trash
    r = get_run(run_id)
    if not r:
        return {"error": "Загрузка не найдена."}
    if r.get("status") == "undone":
        return {"error": "Эта загрузка уже отменена."}
    u = json.loads(r.get("undo") or "{}") or {}
    out = {"pages": 0, "restored": 0, "lessons": 0, "sections": 0, "kept": 0}
    for pid in u.get("pages") or []:
        out["pages"] += db.execute("DELETE FROM lesson_images WHERE id=?", (int(pid),)).rowcount
    for tid in u.get("trash") or []:
        try:
            res = trash.restore(int(tid), actor)
            ok = res.get("ok") if isinstance(res, dict) else bool(res)
            out["restored"] += 1 if ok else 0
        except Exception as e:
            log.warning("конспекты ZIP: не вернул из корзины %s: %s", tid, e)
    for lid in u.get("lessons") or []:
        l = db.fetchone("SELECT * FROM lessons WHERE id=?", (int(lid),))
        if not l:
            continue
        empty = not l["test_id"] and not (l["content_html"] or "").strip() and not db.fetchone(
            "SELECT 1 FROM lesson_images WHERE lesson_id=?", (int(lid),))
        if empty:
            out["lessons"] += db.execute("DELETE FROM lessons WHERE id=?", (int(lid),)).rowcount
        else:
            out["kept"] += 1
    for sid in u.get("sections") or []:
        if not db.fetchone("SELECT 1 FROM lessons WHERE section_id=?", (int(sid),)):
            out["sections"] += db.execute("DELETE FROM sections WHERE id=?", (int(sid),)).rowcount
    db.execute("UPDATE conspect_zip_runs SET status='undone' WHERE id=?", (int(run_id),))
    return out


# ============================== для ИИ: список предметов и шаблон ==============================

def tree_text() -> str:
    """Предметы, разделы и уроки, как они названы в боте, — ИИ берёт названия отсюда точь-в-точь."""
    lines = ["Предметы, разделы и уроки Smart ENT (названия папок в ZIP — точно как здесь).",
             "Страниц — сколько страниц конспекта у урока уже есть.", ""]
    for s in _subjects():
        lines.append(f"{s['title']} [id:{s['id']}]")
        for i, sec in enumerate(db.fetchall("SELECT id, title FROM sections WHERE subject_id=? ORDER BY sort_order, id",
                                            (s["id"],)), 1):
            lines.append(f"    {i:02d} {sec['title']} [id:{sec['id']}]")
            for j, les in enumerate(db.fetchall("SELECT id, title FROM lessons WHERE section_id=? ORDER BY sort_order, id",
                                                (sec["id"],)), 1):
                lines.append(f"        {j:02d} {les['title']} [id:{les['id']}] — страниц: {_page_count(les['id'])}")
        lines.append("")
    return "\n".join(lines)


AI_PROMPT = """Ты помогаешь загрузить конспекты уроков в Telegram-бота Smart ENT. Я дам тебе файлы конспектов
(PDF, Word, фото или сканы страниц) и список предметов, разделов и уроков. Сделай из них ZIP-архивы строго
по правилам ниже и дай мне ссылки на скачивание.

1. СТРУКТУРА ПАПОК (три уровня, без исключений):
   Предмет/Раздел/Урок/001.jpg
   Пример:
   Биология/
     01 Клетка/
       01 Строение клетки/
         001.jpg
         002.jpg
       02 Деление клетки/
         001.jpg
   • Название предмета, раздела и урока бери ТОЧНО из моего списка (можно вместе с [id:…] — так надёжнее всего).
     Если урока или раздела в списке нет — назови папку как урок, бот создаст новый.
   • Номер в начале папки («01 », «02 ») нужен только для порядка новых разделов и уроков.
   • Никаких других папок сверху и внутри урока, никаких вложенных ZIP.

2. СТРАНИЦЫ:
   • Одна страница конспекта = одна картинка JPG (можно PNG). PDF, Word и презентации переведи в картинки:
     каждая страница — отдельный файл.
   • Имена по порядку с нулями: 001.jpg, 002.jpg, 003.jpg … (порядок страниц = порядок имён).
   • Размер: длинная сторона 1600–2000 пикселей, качество JPG 75–85. Одна страница — не больше 700 КБ
     (текст должен легко читаться на телефоне).
   • Ничего не дописывай на страницы, не обрезай текст, не меняй порядок.

3. РАЗМЕР ZIP: каждый архив НЕ БОЛЬШЕ 19 МБ (бот больше не скачает).
   • Не влезает — сделай несколько ZIP: «Биология_часть1.zip», «Биология_часть2.zip» …
   • Один урок целиком лежит в ОДНОМ архиве — не разрывай урок между архивами.
   • Каждый архив сам по себе полный: внутри тот же путь «Предмет/Раздел/Урок/…».
   • Если один урок сам больше 19 МБ — уменьши качество (до 70) или размер (до 1400 пикселей), но не дели урок.

4. В ОТВЕТЕ:
   • ссылки на все ZIP;
   • таблица: архив → уроки → сколько страниц → размер архива в МБ;
   • что не получилось (нечитаемые страницы, непонятно, к какому уроку относится файл).

Мой список предметов, разделов и уроков (из бота: «📚 Конспекты уроков» → «📦 Загрузить ZIP-ом» →
«📋 Список предметов и уроков»):
<ВСТАВЬТЕ СЮДА СПИСОК>

Файлы конспектов: <ПРИКРЕПИТЕ ФАЙЛЫ И НАПИШИТЕ, КАКОЙ ФАЙЛ К КАКОМУ УРОКУ, ЕСЛИ ЭТО НЕ ПОНЯТНО ПО НАЗВАНИЮ>
"""
