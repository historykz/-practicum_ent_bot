"""
Выгрузка вопросов урока или целого раздела в ZIP и TXT (v115) — на сайте и в мини-приложении.

Формат — тот же, что у импорта, поэтому выгрузку можно поправить и загрузить обратно:
  Текст вопроса
  A) вариант
  B) вариант *        <- звёздочка = правильный (несколько звёздочек — несколько правильных)
  (пустая строка между вопросами)

ZIP урока:   questions.txt + images/q1.jpg … ([img:q1.jpg] перед текстом вопроса) — импортируется как есть.
ZIP раздела: папка на каждый урок («01 Урок …/questions.txt + images/»), общий «Все вопросы раздела.txt»
             и «Как загрузить обратно.txt».
Вопросы «ввод ответа», «сопоставление», «последовательность» в формат вариантов не помещаются — они идут
в «Другие вопросы.txt» (с правильными ответами), чтобы questions.txt оставался пригодным для импорта.
"""
import asyncio
import io
import logging
import os
import re
import zipfile
from typing import Optional

import database as db

log = logging.getLogger(__name__)

LETTERS = "ABCDEFGHIJ"


def _safe(name: str, limit: int = 60) -> str:
    s = re.sub(r"[\\/:*?\"<>|\n\r\t]+", " ", name or "").strip()
    return (s[:limit].strip() or "без названия")


def lesson_info(lesson_id: int) -> Optional[dict]:
    row = db.fetchone("SELECT l.*, s.title AS section_title, s.id AS sec_id FROM lessons l "
                      "JOIN sections s ON s.id=l.section_id WHERE l.id=?", (int(lesson_id),))
    return _with_test(dict(row)) if row else None


def section_info(section_id: int) -> Optional[dict]:
    return db.fetchone("SELECT * FROM sections WHERE id=?", (int(section_id),))


def section_lessons(section_id: int) -> list:
    return [_with_test(dict(l)) for l in db.fetchall("SELECT * FROM lessons WHERE section_id=? ORDER BY sort_order, id",
                                                      (int(section_id),))]


def _with_test(lesson: dict) -> dict:
    """Старый ярлык урока (original_id) без своего теста — вопросы берём у оригинала."""
    if not lesson.get("test_id") and lesson.get("original_id"):
        o = db.fetchone("SELECT test_id FROM lessons WHERE id=?", (lesson["original_id"],))
        if o and o.get("test_id"):
            lesson["test_id"] = o["test_id"]
    return lesson


def _questions(test_id: int) -> list:
    if not test_id:
        return []
    out = []
    for q in db.fetchall("SELECT * FROM questions WHERE test_id=? ORDER BY COALESCE(order_num, id), id",
                         (int(test_id),)):
        opts = db.fetchall("SELECT text, is_correct FROM question_options WHERE question_id=? "
                           "ORDER BY COALESCE(order_num, id), id", (q["id"],))
        out.append({"q": dict(q), "opts": [dict(o) for o in opts]})
    return out


def _is_typed(q: dict) -> bool:
    try:
        from services import typed_answers as ta
        return ta.is_typed(q.get("q_type"))
    except Exception:
        return False


def _typed_block(n: int, q: dict) -> str:
    from services import typed_answers as ta
    view = ta.correct_view(q)
    lines = [f"{n}. [{ta.LABELS.get(view.get('type'), 'вопрос')}] {(q.get('text') or '').strip()}"]
    if view.get("type") == ta.TEXT:
        lines.append("Ответ: " + " | ".join(str(a) for a in view.get("answers") or []))
    elif view.get("type") == ta.MATCHING:
        lines += [f"  {l} — {r}" for l, r in view.get("pairs") or []]
    elif view.get("type") == ta.ORDERING:
        lines += [f"  {i}. {x}" for i, x in enumerate(view.get("items") or [], 1)]
    return "\n".join(lines)


def _choice_block(item: dict, img_name: Optional[str] = None) -> str:
    q, opts = item["q"], item["opts"]
    lines = []
    if img_name:
        lines.append(f"[img:{img_name}]")
    text = " ".join((q.get("text") or "").split()) if "\n" not in (q.get("text") or "") else q["text"].strip()
    lines.append(text or "(вопрос картинкой)")
    for i, o in enumerate(opts[:len(LETTERS)]):
        body = " ".join((o.get("text") or "—").split())
        lines.append(f"{LETTERS[i]}) {body}{' *' if o.get('is_correct') else ''}")
    if (q.get("explanation") or "").strip():
        lines.append(f"// Пояснение: {' '.join(q['explanation'].split())}")
    return "\n".join(lines)


def lesson_txt(lesson: dict, with_header: bool = True) -> tuple:
    """(текст, сколько вопросов) — для TXT и общего файла раздела."""
    items = _questions(lesson.get("test_id"))
    choice = [it for it in items if not _is_typed(it["q"]) and len(it["opts"]) >= 2]
    other = [it for it in items if it not in choice]
    parts = []
    if with_header:
        parts.append(f"===== Урок: {lesson.get('title') or ''} ({len(items)} вопр.) =====")
    parts += [_choice_block(it) for it in choice]
    if other:
        parts.append("----- Другие вопросы (ввод ответа, сопоставление, последовательность) -----")
        parts += [_typed_block(i, it["q"]) for i, it in enumerate(other, 1)]
    if not items:
        parts.append("(в уроке нет теста с вопросами)")
    return "\n\n".join(parts) + "\n", len(items)


def section_txt(section_id: int) -> tuple:
    sec = section_info(section_id)
    if not sec:
        return "", 0
    blocks, total = [f"########## Раздел: {sec.get('title') or ''} ##########"], 0
    for l in section_lessons(section_id):
        t, n = lesson_txt(dict(l))
        blocks.append(t.rstrip())
        total += n
    return "\n\n\n".join(blocks) + "\n", total


async def _image_bytes(q: dict, fetch_tg) -> Optional[tuple]:
    """(байты, расширение) картинки вопроса: с диска сайта или из Telegram."""
    path = q.get("web_image_path")
    if path:
        try:
            from webapp import lesson_import
            p = lesson_import.upload_dir() / os.path.basename(path)
            if p.exists():
                data = await asyncio.to_thread(p.read_bytes)
                ext = (p.suffix or ".jpg").lower()
                return data, ext if ext in (".png", ".jpg", ".jpeg", ".webp") else ".jpg"
        except Exception as e:
            log.info("картинка вопроса %s с диска: %s", q.get("id"), e)
    fid = q.get("photo_file_id") or q.get("image_file_id")
    if fid and fetch_tg:
        try:
            data = await fetch_tg(fid)
            if data:
                return data, ".jpg"
        except Exception as e:
            log.info("картинка вопроса %s из Telegram: %s", q.get("id"), e)
    return None


async def _write_lesson(zf: zipfile.ZipFile, prefix: str, lesson: dict, fetch_tg) -> dict:
    items = _questions(lesson.get("test_id"))
    choice = [it for it in items if not _is_typed(it["q"]) and len(it["opts"]) >= 2]
    other = [it for it in items if it not in choice]
    blocks, imgs, missed = [], 0, 0
    for n, it in enumerate(choice, 1):
        name = None
        got = await _image_bytes(it["q"], fetch_tg)
        if got:
            name = f"q{n}{got[1]}"
            zf.writestr(f"{prefix}images/{name}", got[0])
            imgs += 1
        elif it["q"].get("photo_file_id") or it["q"].get("web_image_path") or it["q"].get("image_file_id"):
            missed += 1
        blocks.append(_choice_block(it, name))
    zf.writestr(f"{prefix}questions.txt", "\n\n".join(blocks) + "\n" if blocks else "")
    if other:
        zf.writestr(f"{prefix}Другие вопросы.txt",
                    "\n\n".join(_typed_block(i, it["q"]) for i, it in enumerate(other, 1)) + "\n")
    return {"questions": len(items), "images": imgs, "missed": missed}


README = ("Как загрузить вопросы обратно\n\n"
          "1. Откройте папку нужного урока и запакуйте в ZIP её содержимое: questions.txt и папку images.\n"
          "2. На сайте: тест урока → «Импорт из ZIP» (или пришлите ZIP боту).\n\n"
          "Формат questions.txt: текст вопроса, ниже варианты «A) …», правильный отмечен звёздочкой * в конце.\n"
          "Несколько звёздочек — несколько правильных ответов. [img:q1.jpg] — картинка вопроса из папки images.\n"
          "Строки, начинающиеся с «//», — пояснения, при импорте не нужны.\n")


async def lesson_zip(lesson_id: int, fetch_tg=None) -> Optional[tuple]:
    """(байты zip, имя файла, сводка)."""
    lesson = lesson_info(lesson_id)
    if not lesson:
        return None
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        stat = await _write_lesson(zf, "", dict(lesson), fetch_tg)
        zf.writestr("Как загрузить обратно.txt", README)
    return buf.getvalue(), f"Вопросы — {_safe(lesson.get('title'))}.zip", stat


async def section_zip(section_id: int, fetch_tg=None) -> Optional[tuple]:
    sec = section_info(section_id)
    if not sec:
        return None
    buf = io.BytesIO()
    total = {"questions": 0, "images": 0, "missed": 0, "lessons": 0}
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for i, l in enumerate(section_lessons(section_id), 1):
            prefix = f"{i:02d} {_safe(l.get('title'), 50)}/"
            st = await _write_lesson(zf, prefix, dict(l), fetch_tg)
            for k in ("questions", "images", "missed"):
                total[k] += st[k]
            total["lessons"] += 1
        txt, _n = section_txt(section_id)
        zf.writestr("Все вопросы раздела.txt", txt)
        zf.writestr("Как загрузить обратно.txt", README)
    return buf.getvalue(), f"Вопросы раздела — {_safe(sec.get('title'))}.zip", total


def lesson_txt_file(lesson_id: int) -> Optional[tuple]:
    lesson = lesson_info(lesson_id)
    if not lesson:
        return None
    text, n = lesson_txt(dict(lesson), with_header=False)
    return text.encode("utf-8"), f"Вопросы — {_safe(lesson.get('title'))}.txt", {"questions": n}


def section_txt_file(section_id: int) -> Optional[tuple]:
    sec = section_info(section_id)
    if not sec:
        return None
    text, n = section_txt(section_id)
    return text.encode("utf-8"), f"Вопросы раздела — {_safe(sec.get('title'))}.txt", {"questions": n}


# ---------- ссылка для мини-приложения: Telegram сам скачивает файл, без куки входа ----------

TOKEN_TTL = 15 * 60


def sign(path: str, tg_id: int, ttl: int = TOKEN_TTL) -> str:
    import hashlib
    import hmac
    import time
    import config
    exp = int(time.time()) + ttl
    msg = f"{path}|{tg_id}|{exp}".encode()
    sig = hmac.new((config.SESSION_SECRET or "x").encode(), msg, hashlib.sha256).hexdigest()[:32]
    return f"{tg_id}.{exp}.{sig}"


def check_sig(path: str, token: str) -> Optional[int]:
    import hashlib
    import hmac
    import time
    import config
    try:
        tg_s, exp_s, sig = (token or "").split(".")
        tg_id, exp = int(tg_s), int(exp_s)
    except ValueError:
        return None
    if exp < time.time():
        return None
    good = hmac.new((config.SESSION_SECRET or "x").encode(), f"{path}|{tg_id}|{exp}".encode(),
                    hashlib.sha256).hexdigest()[:32]
    return tg_id if hmac.compare_digest(good, sig) else None
