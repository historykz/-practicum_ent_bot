"""
Массовый импорт и экспорт тестов и ДЗ целым предметом / разделом / уроком (v119) — сайт, мини-приложение, бот.

Один стандарт (TXT для людей и ИИ; JSON и XLSX — то же самое в другом виде; ZIP = TXT + images/):

  ПРЕДМЕТ: История Казахстана [id:12]
  ЯЗЫК: Русский
  РАЗДЕЛ: Древняя история Казахстана [id:34]
  УРОК № 1: Каменный век [id:56]
  ВИДЕО: https://youtu.be/...                      (необязательно)
  ТИП ЗАДАНИЯ: Домашнее задание
  НАЗВАНИЕ ТЕСТА: Каменный век — ДЗ [id:78]
  НАСТРОЙКИ: время на вопрос 30; перемешивать вопросы да; перемешивать варианты да   (необязательно)
  ВОПРОС № 1: [id:901]
  На какие основные периоды подразделяется каменный век?
  КАРТИНКА: q901.jpg                                (необязательно, файл из images/ в ZIP)
  A) Палеолит, мезолит, неолит
  B) Бронзовый и железный века
  ПРАВИЛЬНЫЙ ОТВЕТ: A                               (несколько — «A, C»)
  ПОЯСНЕНИЕ: ...                                    (необязательно)
  КОНЕЦ ТЕСТА
  ТЕСТЫ БЕЗ УРОКА:                                  (тесты предмета, не привязанные к уроку)
  НАЗВАНИЕ ТЕСТА: Итоговый тест [id:90]
  ...

[id:…] пишет экспорт. По ним повторная загрузка обновляет то же самое на своих местах, без дублей. Без id
предмет/раздел/урок ищутся по названию (урок — ещё по номеру), вопрос — по тексту.

Правила, которые берегут результаты учеников:
  • вопрос с ответами учеников, у которого поменялись варианты или правильный ответ, не правится, а
    заменяется новой версией; старая уходит в служебный «🗄 Архив вопросов» и остаётся при старых попытках;
  • «полная замена» не удаляет вопросы, а убирает их в тот же архив;
  • каждое изменение пишется в журнал (bulk_import_journal) — «↩️ Откатить импорт» возвращает всё назад.
"""
import io
import json
import logging
import os
import re
import secrets
import zipfile
from datetime import datetime
from typing import Optional

import database as db

log = logging.getLogger(__name__)

LANG_NAMES = {"ru": "Русский", "kz": "Қазақша"}
MODES = {
    "upsert": "Добавить новое и обновить существующее",
    "add": "Только добавить новое (существующее не трогать)",
    "update": "Только обновить существующее (новое не создавать)",
    "skip_same": "Добавить новое, совпадающие по тексту вопросы пропустить",
    "replace": "Полная замена: в загруженных тестах лишние вопросы убрать в архив",
}
LAT = "ABCDEFGHIJ"
SEQS = ("ABCDEFGHIJ", "АБВГДЕЖЗИК", "АВСДЕFGHIJ", "АБСДЕФГХИК", "ABCDEFGHIJ".lower())
HOMO = str.maketrans("АВСЕНКМОРТХ", "ABCEHKMOPTX")
ARCHIVE_TITLE = "🗄 Архив вопросов (старые версии)"
CHUNK = 200


# ============================== разбор текста ==============================

_HDR = re.compile(
    r"^\s*(ПРЕДМЕТ|ЯЗЫК|РАЗДЕЛ|УРОК|ВИДЕО|ТИП ЗАДАНИЯ|НАЗВАНИЕ ТЕСТА|НАСТРОЙКИ|ВОПРОС|КАРТИНКА|"
    r"ПРАВИЛЬНЫЙ ОТВЕТ|ПРАВИЛЬНЫЕ ОТВЕТЫ|ВЕРНЫЙ ОТВЕТ|ОТВЕТ|ДҰРЫС ЖАУАП|ПОЯСНЕНИЕ)\s*(?:№\s*)?(\d+)?\s*[:.]\s*(.*)$", re.I)
_END = re.compile(r"^\s*КОНЕЦ ТЕСТА\s*\.?\s*$", re.I)
_STANDALONE = re.compile(r"^\s*(ТЕСТЫ БЕЗ УРОКА|ОТДЕЛЬНЫЕ ТЕСТЫ)\s*:?\s*$", re.I)
_ID = re.compile(r"\[\s*id\s*:\s*(\d+)\s*\]", re.I)
_OPT = re.compile(r"^\s*([A-Za-zА-Яа-яЁё])\s*[\)\.]\s+(.*)$|^\s*([A-Za-zА-Яа-яЁё])\)\s*(.*)$")


def _take_id(text: str) -> tuple:
    m = _ID.search(text or "")
    return (int(m.group(1)) if m else None), _ID.sub("", text or "").strip()


def _lang(v: str) -> str:
    v = (v or "").strip().lower()
    return "kz" if v.startswith(("қаз", "каз", "kz", "kaz")) else "ru"


def _settings(v: str) -> dict:
    out = {}
    low = (v or "").lower()
    m = re.search(r"врем\w*[^0-9]{0,25}(\d+)", low)
    if m:
        out["time_per_question"] = int(m.group(1))
    for key, field in (("вопрос", "shuffle_questions"), ("вариант", "shuffle_options")):
        m = re.search(rf"перемеш\w*\s+{key}\w*\s*:?\s*(да|нет|вкл|выкл)", low)
        if m:
            out[field] = 1 if m.group(1) in ("да", "вкл") else 0
    return out


def _opt_line(line: str):
    m = _OPT.match(line)
    if not m:
        return None
    letter = m.group(1) or m.group(3)
    body = (m.group(2) if m.group(1) else m.group(4)) or ""
    return letter, body.rstrip()


def _seq_for(letters: list) -> Optional[str]:
    up = [x.upper() for x in letters]
    for s in SEQS:
        su = s.upper()
        if "".join(up) == su[:len(up)]:
            return su
    norm = [x.translate(HOMO) for x in up]
    if "".join(norm) == LAT[:len(norm)]:
        return LAT
    return None


def _finish_question(q: dict, errors: list, where: str) -> None:
    """Из строк тела выделить варианты: последний подряд идущий блок «A) B) C)…» с начала алфавита."""
    body = q.pop("_body", [])
    opts_start = None
    for i in range(len(body) - 1, -1, -1):
        if _opt_line(body[i]) is None:
            break
        run = [_opt_line(x)[0] for x in body[i:]]
        if _seq_for(run):
            opts_start = i
    if opts_start is None:
        q["text"] = "\n".join(body).strip()
        q["options"], q["letters"] = [], ""
    else:
        q["text"] = "\n".join(body[:opts_start]).strip()
        parsed = [_opt_line(x) for x in body[opts_start:]]
        q["letters"] = _seq_for([p[0] for p in parsed]) or LAT
        star = []
        opts = []
        for i, (_l, b) in enumerate(parsed):
            if b.endswith("*"):
                star.append(i)
                b = b[:-1].rstrip()
            opts.append(b.strip())
        q["options"] = opts
        if not q.get("correct_raw") and star:
            q["correct"] = star
    raw = q.pop("correct_raw", None)
    if raw is not None:
        q["correct"] = []
        for tok in re.split(r"[,;\s]+", raw.strip()):
            if not tok:
                continue
            if tok.isdigit():
                q["correct"].append(int(tok) - 1)
                continue
            t = tok.strip(").").upper()
            seq = q.get("letters") or LAT
            if t in seq:
                q["correct"].append(seq.index(t))
            elif t.translate(HOMO) in LAT and LAT.index(t.translate(HOMO)) < len(q.get("options") or []):
                q["correct"].append(LAT.index(t.translate(HOMO)))
            else:
                q.setdefault("_errs", []).append(f"правильный ответ «{tok}» — такого варианта нет")
    q.setdefault("correct", [])


def parse_text(text: str) -> dict:
    """TXT → дерево {subjects:[…]} + ошибки разбора. Номер строки у каждого объекта — для отчёта."""
    tree = {"subjects": [], "errors": []}
    subj = sec = les = test = q = None
    standalone = False
    lang = "ru"

    def close_q():
        nonlocal q
        if q is not None:
            _finish_question(q, tree["errors"], "")
            q = None

    def close_test():
        nonlocal test
        close_q()
        test = None

    lines = (text or "").replace("\r\n", "\n").replace("\r", "\n").replace("﻿", "").split("\n")
    for ln, raw in enumerate(lines, 1):
        line = raw.rstrip()
        if line.lstrip().startswith("**"):
            line = line.replace("**", "")             # ИИ иногда выделяет заголовки жирным
        if not line.strip() or line.strip().startswith(("//", "```")):
            continue
        if line.lstrip().startswith("\\") and q is not None:
            # строка текста вопроса, похожая на служебную («Урок 3. …»), экспорт пишет её с «\» впереди
            q["_body"].append(line.lstrip()[1:].strip())
            continue
        if _END.match(line):
            if test is None:
                tree["errors"].append({"line": ln, "msg": "«КОНЕЦ ТЕСТА» без начала теста"})
            close_test()
            continue
        if _STANDALONE.match(line):
            close_test()
            if subj is None:
                tree["errors"].append({"line": ln, "msg": "«ТЕСТЫ БЕЗ УРОКА» до строки «ПРЕДМЕТ:»"})
                continue
            standalone, sec, les = True, None, None
            continue
        m = _HDR.match(line)
        if not m:
            if q is not None:
                q["_body"].append(line.strip())
            else:
                tree["errors"].append({"line": ln, "msg": f"непонятная строка: «{line.strip()[:80]}»"})
            continue
        key, num, rest = m.group(1).upper(), m.group(2), m.group(3)
        oid, title = _take_id(rest)
        if key == "ПРЕДМЕТ":
            close_test()
            subj = {"id": oid, "title": title, "sections": [], "standalone": [], "line": ln}
            tree["subjects"].append(subj)
            sec = les = None
            standalone = False
            lang = "ru"
        elif key == "ЯЗЫК":
            lang = _lang(title)
            if test is not None:
                test["lang"] = lang
        elif key == "РАЗДЕЛ":
            close_test()
            if subj is None:
                tree["errors"].append({"line": ln, "msg": "РАЗДЕЛ до строки «ПРЕДМЕТ:»"})
                continue
            sec = {"id": oid, "title": title, "lessons": [], "line": ln}
            subj["sections"].append(sec)
            les, standalone = None, False
        elif key == "УРОК":
            close_test()
            if sec is None:
                tree["errors"].append({"line": ln, "msg": "УРОК до строки «РАЗДЕЛ:»"})
                continue
            les = {"id": oid, "n": int(num) if num else None, "title": title, "tests": [], "line": ln}
            sec["lessons"].append(les)
        elif key == "ВИДЕО":
            if les is not None:
                les["video"] = title
        elif key == "ТИП ЗАДАНИЯ":
            kind = "homework" if re.search(r"дом|дз|үй", title, re.I) else "test"
            if test is not None:
                test["kind"] = kind
            else:
                tree["_pending_kind"] = kind          # тип пишут до названия теста
        elif key == "НАЗВАНИЕ ТЕСТА":
            close_test()
            if subj is None:
                tree["errors"].append({"line": ln, "msg": "НАЗВАНИЕ ТЕСТА до строки «ПРЕДМЕТ:»"})
                continue
            kind = tree.pop("_pending_kind", None) or ("homework" if les is not None else "test")
            test = {"id": oid, "title": title, "kind": kind, "lang": lang, "settings": {}, "questions": [],
                    "line": ln}
            if les is not None and not standalone:
                les["tests"].append(test)
            else:
                subj["standalone"].append(test)
        elif key == "НАСТРОЙКИ":
            if test is not None:
                test["settings"].update(_settings(title))
        elif key == "ВОПРОС":
            if test is None:
                tree["errors"].append({"line": ln, "msg": "ВОПРОС вне теста (нет «НАЗВАНИЕ ТЕСТА:»)"})
                continue
            close_q()
            q = {"id": oid, "n": int(num) if num else None, "_body": [title] if title else [], "line": ln}
            test["questions"].append(q)
        elif key == "КАРТИНКА":
            if q is not None:
                q["image"] = title
        elif key in ("ПРАВИЛЬНЫЙ ОТВЕТ", "ПРАВИЛЬНЫЕ ОТВЕТЫ", "ВЕРНЫЙ ОТВЕТ", "ОТВЕТ", "ДҰРЫС ЖАУАП"):
            if q is not None:
                q["correct_raw"] = title
        elif key == "ПОЯСНЕНИЕ":
            if q is not None:
                q["explanation"] = title
    close_test()
    tree.pop("_pending_kind", None)
    return tree


# ============================== JSON и XLSX ==============================

def parse_json(data: bytes) -> dict:
    try:
        obj = json.loads(data.decode("utf-8-sig") if isinstance(data, bytes) else data)
    except Exception as e:
        return {"subjects": [], "errors": [{"line": 0, "msg": f"JSON не читается: {e}"}]}
    subs = obj.get("subjects") if isinstance(obj, dict) else None
    if not isinstance(subs, list):
        return {"subjects": [], "errors": [{"line": 0, "msg": "в JSON нет списка «subjects»"}]}
    for s in subs:
        for t in [t for sec in s.get("sections", []) for l in sec.get("lessons", []) for t in l.get("tests", [])] + \
                s.get("standalone", []):
            # «ввод ответа / сопоставление» меняются только на сайте — как в TXT, импорт их не трогает
            t["questions"] = [q for q in t.get("questions", []) if not q.get("typed")]
            for q in t.get("questions", []):
                q.setdefault("correct", [])
                q.setdefault("options", [])
    return {"subjects": subs, "errors": []}


XLSX_HEAD = ["Предмет", "ID предмета", "Раздел", "ID раздела", "Урок №", "Урок", "ID урока", "Тип задания",
             "Тест", "ID теста", "Язык", "Вопрос №", "ID вопроса", "Вопрос", "A", "B", "C", "D", "E", "F",
             "Правильный ответ", "Пояснение", "Картинка"]


def parse_xlsx(data: bytes) -> dict:
    """Лист с колонками XLSX_HEAD (как в нашем экспорте) → дерево. Без сторонних библиотек."""
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
        shared = []
        if "xl/sharedStrings.xml" in z.namelist():
            sx = z.read("xl/sharedStrings.xml").decode("utf-8")
            for si in re.findall(r"<si>(.*?)</si>", sx, re.S):
                shared.append(_xml_text("".join(re.findall(r"<t[^>]*>(.*?)</t>", si, re.S))))
        sheet = sorted(n for n in z.namelist() if re.match(r"xl/worksheets/sheet\d+\.xml", n))[0]
        sx = z.read(sheet).decode("utf-8")
    except Exception as e:
        return {"subjects": [], "errors": [{"line": 0, "msg": f"XLSX не читается: {e}"}]}
    rows = []
    for rx in re.findall(r"<row[^>]*>(.*?)</row>", sx, re.S):
        cells = {}
        for cm in re.finditer(r"<c\b([^>]*?)(?:/>|>(.*?)</c>)", rx, re.S):
            attrs, inner = cm.group(1), cm.group(2) or ""
            ref = re.search(r'r="([A-Z]+)\d+"', attrs)
            col = _col_index(ref.group(1)) if ref else len(cells)
            typ = re.search(r't="(\w+)"', attrs)
            if typ and typ.group(1) == "s":
                v = re.search(r"<v>(.*?)</v>", inner, re.S)
                val = shared[int(v.group(1))] if v else ""
            elif typ and typ.group(1) == "inlineStr":
                val = _xml_text("".join(re.findall(r"<t[^>]*>(.*?)</t>", inner, re.S)))
            else:
                v = re.search(r"<v>(.*?)</v>", inner, re.S)
                val = _xml_text(v.group(1)) if v else ""
            cells[col] = val
        if cells:
            rows.append([cells.get(i, "") for i in range(max(cells) + 1)])
    if not rows:
        return {"subjects": [], "errors": [{"line": 0, "msg": "в таблице нет строк"}]}
    head = [str(x).strip() for x in rows[0]]
    idx = {h: i for i, h in enumerate(head)}
    if "Вопрос" not in idx or "Тест" not in idx:
        return {"subjects": [], "errors": [{"line": 1, "msg": "нет колонок «Тест» и «Вопрос» — используйте наш шаблон"}]}

    def g(r, k):
        i = idx.get(k)
        return (str(r[i]).strip() if i is not None and i < len(r) else "")

    def gi(r, k):
        v = g(r, k)
        return int(float(v)) if re.fullmatch(r"\d+(\.0)?", v) else None
    tree = {"subjects": [], "errors": []}
    S, SE, L, T = {}, {}, {}, {}
    for n, r in enumerate(rows[1:], 2):
        if not any(str(x).strip() for x in r):
            continue
        sk = (g(r, "Предмет"), gi(r, "ID предмета"))
        if sk not in S:
            S[sk] = {"id": sk[1], "title": sk[0], "sections": [], "standalone": [], "line": n}
            tree["subjects"].append(S[sk])
        s = S[sk]
        secname = g(r, "Раздел")
        les_obj = None
        if secname:
            ek = (sk, secname, gi(r, "ID раздела"))
            if ek not in SE:
                SE[ek] = {"id": ek[2], "title": secname, "lessons": [], "line": n}
                s["sections"].append(SE[ek])
            lk = (ek, g(r, "Урок"), gi(r, "ID урока"), gi(r, "Урок №"))
            if g(r, "Урок"):
                if lk not in L:
                    L[lk] = {"id": lk[2], "n": lk[3], "title": lk[1], "tests": [], "line": n}
                    SE[ek]["lessons"].append(L[lk])
                les_obj = L[lk]
        tk = (sk, id(les_obj), g(r, "Тест"), gi(r, "ID теста"))
        if tk not in T:
            T[tk] = {"id": tk[3], "title": tk[2], "kind": "homework" if les_obj else "test",
                     "lang": _lang(g(r, "Язык")), "settings": {}, "questions": [], "line": n}
            (les_obj["tests"] if les_obj else s["standalone"]).append(T[tk])
        opts = [g(r, c) for c in "ABCDEF" if g(r, c)]
        q = {"id": gi(r, "ID вопроса"), "n": gi(r, "Вопрос №"), "_body": [g(r, "Вопрос")],
             "correct_raw": g(r, "Правильный ответ"), "line": n}
        if g(r, "Пояснение"):
            q["explanation"] = g(r, "Пояснение")
        if g(r, "Картинка"):
            q["image"] = g(r, "Картинка")
        q["_body"] += [f"{LAT[i]}) {o}" for i, o in enumerate(opts)]
        _finish_question(q, tree["errors"], "")
        T[tk]["questions"].append(q)
    return tree


def _col_index(letters: str) -> int:
    n = 0
    for ch in letters:
        n = n * 26 + (ord(ch) - 64)
    return n - 1


def _xml_text(s: str) -> str:
    return (s.replace("&lt;", "<").replace("&gt;", ">").replace("&quot;", '"').replace("&apos;", "'")
            .replace("&amp;", "&"))


def parse_upload(name: str, data: bytes) -> tuple:
    """Файл админа → (дерево, картинки {имя: байты})."""
    low = (name or "").lower()
    images = {}
    if low.endswith(".zip") or data[:2] == b"PK" and not low.endswith(".xlsx"):
        try:
            z = zipfile.ZipFile(io.BytesIO(data))
        except Exception as e:
            return {"subjects": [], "errors": [{"line": 0, "msg": f"ZIP не открывается: {e}"}]}, {}
        main = None
        for n in z.namelist():
            base = os.path.basename(n)
            if n.startswith("__MACOSX") or not base:
                continue
            if base.lower().endswith((".png", ".jpg", ".jpeg", ".webp")):
                images[base] = z.read(n)
            elif base.lower().endswith((".txt", ".json", ".xlsx")) and not base.startswith(("Как ", "Инструкция",
                                                                                              "Отчёт")):
                if main is None or base.lower().startswith(("tests", "тесты", "import", "импорт")):
                    main = n
        if main is None:
            return {"subjects": [], "errors": [{"line": 0, "msg": "в ZIP нет файла с тестами (.txt / .json / .xlsx)"}]}, images
        tree, _ = parse_upload(main, z.read(main))
        return tree, images
    if low.endswith(".json"):
        return parse_json(data), images
    if low.endswith(".xlsx"):
        return parse_xlsx(data), images
    return parse_text(data.decode("utf-8-sig", errors="replace")), images


# ============================== экспорт ==============================

def _questions_of(test_id: int) -> list:
    out = []
    for q in db.fetchall("SELECT * FROM questions WHERE test_id=? ORDER BY COALESCE(order_num, id), id", (test_id,)):
        opts = db.fetchall("SELECT text, is_correct FROM question_options WHERE question_id=? "
                           "ORDER BY COALESCE(order_num, id), id", (q["id"],))
        typed = False
        try:
            from services import typed_answers as ta
            typed = ta.is_typed(q.get("q_type"))
        except Exception:
            pass
        out.append({"id": q["id"], "text": q.get("text") or "", "options": [o["text"] or "" for o in opts],
                    "correct": [i for i, o in enumerate(opts) if o["is_correct"]],
                    "explanation": (q.get("explanation") or "").strip(),
                    "has_image": bool(q.get("web_image_path") or q.get("photo_file_id") or q.get("image_file_id")),
                    "typed": typed, "_row": dict(q)})
    return out


def _test_node(t: dict, kind: str) -> dict:
    return {"id": t["id"], "title": t.get("title") or "", "kind": kind, "lang": t.get("language") or "ru",
            "settings": {"time_per_question": t.get("time_per_question") or 30,
                         "shuffle_questions": t.get("shuffle_questions") or 0,
                         "shuffle_options": t.get("shuffle_options") or 0},
            "questions": _questions_of(t["id"])}


def export_tree(subject_id: Optional[int] = None, section_id: Optional[int] = None, lesson_id: Optional[int] = None,
                test_ids: Optional[list] = None) -> dict:
    """Собрать дерево для выгрузки: предмет целиком / раздел / урок / выбранные тесты."""
    tree = {"subjects": []}
    if test_ids:
        tests = [dict(t) for t in db.fetchall(f"SELECT * FROM tests WHERE id IN ({','.join('?' * len(test_ids))})",
                                              tuple(int(x) for x in test_ids))]
        by_subject: dict = {}
        for t in tests:
            les = db.fetchone("SELECT l.*, sec.title AS sec_title, sec.subject_id, s.title AS subj_title FROM lessons l "
                              "JOIN sections sec ON sec.id=l.section_id JOIN subjects s ON s.id=sec.subject_id "
                              "WHERE l.test_id=? LIMIT 1", (t["id"],))
            if les:
                sn = by_subject.setdefault(les["subject_id"], {"id": les["subject_id"], "title": les["subj_title"],
                                                               "sections": [], "standalone": [], "_secs": {}})
                secn = sn["_secs"].get(les["section_id"])
                if not secn:
                    secn = {"id": les["section_id"], "title": les["sec_title"], "lessons": []}
                    sn["_secs"][les["section_id"]] = secn
                    sn["sections"].append(secn)
                secn["lessons"].append({"id": les["id"], "n": None, "title": les["title"],
                                        "video": les.get("video_url") or "", "tests": [_test_node(t, "homework")]})
            else:
                sn = by_subject.setdefault(0, {"id": None, "title": "Тесты без предмета", "sections": [],
                                               "standalone": [], "_secs": {}})
                sn["standalone"].append(_test_node(t, "test"))
        for sn in by_subject.values():
            sn.pop("_secs", None)
            tree["subjects"].append(sn)
        return tree
    if lesson_id:
        les = db.fetchone("SELECT * FROM lessons WHERE id=?", (int(lesson_id),))
        if not les:
            return tree
        section_id = les["section_id"]
    if section_id:
        sec = db.fetchone("SELECT * FROM sections WHERE id=?", (int(section_id),))
        if not sec:
            return tree
        subject_id = sec["subject_id"]
    subj = db.fetchone("SELECT * FROM subjects WHERE id=?", (int(subject_id),)) if subject_id else None
    if not subj:
        return tree
    sn = {"id": subj["id"], "title": subj["title"], "sections": [], "standalone": []}
    secs = db.fetchall("SELECT * FROM sections WHERE subject_id=? ORDER BY sort_order, id", (subj["id"],))
    for sec in secs:
        if section_id and sec["id"] != int(section_id):
            continue
        secn = {"id": sec["id"], "title": sec["title"], "lessons": []}
        for i, les in enumerate(db.fetchall("SELECT * FROM lessons WHERE section_id=? ORDER BY sort_order, id",
                                            (sec["id"],)), 1):
            if lesson_id and les["id"] != int(lesson_id):
                continue
            ln = {"id": les["id"], "n": i, "title": les["title"], "video": les.get("video_url") or "", "tests": []}
            if les.get("test_id"):
                t = db.fetchone("SELECT * FROM tests WHERE id=?", (les["test_id"],))
                if t:
                    ln["tests"].append(_test_node(dict(t), "homework"))
            secn["lessons"].append(ln)
        sn["sections"].append(secn)
    if not section_id and subj.get("bot_category_id"):
        for t in db.fetchall("SELECT * FROM tests WHERE category_id=? AND COALESCE(status,'')<>'system' AND id NOT IN "
                             "(SELECT test_id FROM lessons WHERE test_id IS NOT NULL) ORDER BY id",
                             (subj["bot_category_id"],)):
            sn["standalone"].append(_test_node(dict(t), "test"))
    tree["subjects"].append(sn)
    return tree


def _looks_special(line: str) -> bool:
    """Строка текста вопроса, которую разбор принял бы за служебную, — её экспорт экранирует «\»."""
    st = line.strip()
    return bool(_HDR.match(line) or _END.match(line) or _STANDALONE.match(line) or st.startswith(("//", "\\")))


def _letters_line(q: dict) -> str:
    return ", ".join(LAT[i] for i in q.get("correct") or [] if i < len(LAT))


def to_text(tree: dict, image_names: Optional[dict] = None) -> str:
    """Дерево → TXT стандарта (с [id:…])."""
    image_names = image_names or {}
    out = []

    def tid(x):
        return f" [id:{x['id']}]" if x.get("id") else ""

    def put_test(t):
        out.append("ТИП ЗАДАНИЯ: " + ("Домашнее задание" if t.get("kind") == "homework" else "Тест"))
        out.append(f"НАЗВАНИЕ ТЕСТА: {t.get('title') or ''}{tid(t)}")
        st = t.get("settings") or {}
        if st:
            out.append(f"НАСТРОЙКИ: время на вопрос {st.get('time_per_question') or 30}; "
                       f"перемешивать вопросы {'да' if st.get('shuffle_questions') else 'нет'}; "
                       f"перемешивать варианты {'да' if st.get('shuffle_options') else 'нет'}")
        n = 0
        for q in t.get("questions") or []:
            if q.get("typed"):
                out.append(f"// вопрос [id:{q['id']}] — ввод ответа / сопоставление / последовательность: "
                           f"меняется только на сайте, импорт его не трогает")
                continue
            n += 1
            out.append(f"ВОПРОС № {q.get('n') or n}:{tid(q)}")      # номер из загруженного файла — как в отчёте
            for tl in (q.get("text") or "").split("\n"):
                out.append("\\" + tl if _looks_special(tl) else tl)
            if q.get("id") in image_names:
                out.append(f"КАРТИНКА: {image_names[q['id']]}")
            elif q.get("image"):
                out.append(f"КАРТИНКА: {q['image']}")
            for i, o in enumerate((q.get("options") or [])[:len(LAT)]):
                out.append(f"{LAT[i]}) {' '.join((o or '').split())}")
            out.append(f"ПРАВИЛЬНЫЙ ОТВЕТ: {_letters_line(q)}")
            if q.get("explanation"):
                out.append(f"ПОЯСНЕНИЕ: {' '.join(q['explanation'].split())}")
        out.append("КОНЕЦ ТЕСТА")
        out.append("")

    if any(s.get("id") for s in tree.get("subjects") or []):
        out += ["// ВЫГРУЗКА ПРЕДМЕТА — ГОТОВЫЙ ШАБЛОН ВАШИХ РАЗДЕЛОВ И УРОКОВ.",
                "// Метки [id:…] не меняйте и не удаляйте: по ним каждое ДЗ встанет в свой урок, без дублей.",
                "// У уроков без ДЗ оставлено пустое место — впишите туда вопросы. Новые уроки и тесты можно дописать "
                "без [id].",
                "// Строки с // — подсказки, при загрузке они не учитываются.", ""]
    for s in tree.get("subjects") or []:
        out.append(f"ПРЕДМЕТ: {s.get('title') or ''}{tid(s)}")
        langs = {t.get("lang") for sec in s.get("sections") or [] for l in sec.get("lessons") or []
                 for t in l.get("tests") or []} | {t.get("lang") for t in s.get("standalone") or []}
        langs.discard(None)
        out.append(f"ЯЗЫК: {LANG_NAMES.get(next(iter(langs)) if len(langs) == 1 else 'ru', 'Русский')}")
        out.append("")
        for sec in s.get("sections") or []:
            out.append(f"РАЗДЕЛ: {sec.get('title') or ''}{tid(sec)}")
            out.append("")
            for l in sec.get("lessons") or []:
                num = f" № {l['n']}" if l.get("n") else ""
                out.append(f"УРОК{num}: {l.get('title') or ''}{tid(l)}")
                if l.get("video"):
                    out.append(f"ВИДЕО: {l['video']}")
                for t in l.get("tests") or []:
                    if len(langs) > 1:
                        out.append(f"ЯЗЫК: {LANG_NAMES.get(t.get('lang') or 'ru')}")
                    put_test(t)
                if not l.get("tests"):
                    # заготовка: ИИ или вы вписываете вопросы сюда — ДЗ встанет именно в этот урок
                    out.append("ТИП ЗАДАНИЯ: Домашнее задание")
                    out.append(f"НАЗВАНИЕ ТЕСТА: ДЗ: {l.get('title') or ''}")
                    out.append(f"// ↓ у урока пока нет ДЗ: впишите сюда вопросы ДЗ этого урока (ВОПРОС № 1: …). "
                               f"Не нужно — оставьте пустым")
                    out.append("КОНЕЦ ТЕСТА")
                    out.append("")
        if s.get("standalone"):
            out.append("ТЕСТЫ БЕЗ УРОКА:")
            out.append("")
            for t in s["standalone"]:
                put_test(t)
    return "\n".join(out).rstrip() + "\n"


def to_json(tree: dict) -> bytes:
    def clean(o):
        if isinstance(o, dict):
            return {k: clean(v) for k, v in o.items() if not k.startswith("_") and k not in ("has_image",)}
        if isinstance(o, list):
            return [clean(x) for x in o]
        return o
    return json.dumps({"format": "smartent-tests", "version": 1, **clean(tree)}, ensure_ascii=False,
                      indent=1).encode("utf-8")


def to_xlsx(tree: dict) -> bytes:
    from services import xlsx_writer
    rows = []
    for s in tree.get("subjects") or []:
        places = [(sec, l, t) for sec in s.get("sections") or [] for l in sec.get("lessons") or []
                  for t in l.get("tests") or []] + [(None, None, t) for t in s.get("standalone") or []]
        for sec, l, t in places:
            for n, q in enumerate([q for q in t.get("questions") or [] if not q.get("typed")], 1):
                opts = (q.get("options") or []) + [""] * 6
                rows.append([s.get("title"), s.get("id") or "", (sec or {}).get("title") or "", (sec or {}).get("id") or "",
                             (l or {}).get("n") or "", (l or {}).get("title") or "", (l or {}).get("id") or "",
                             "Домашнее задание" if t.get("kind") == "homework" else "Тест", t.get("title"), t.get("id") or "",
                             LANG_NAMES.get(t.get("lang") or "ru"), n, q.get("id") or "", q.get("text") or "",
                             *opts[:6], _letters_line(q), q.get("explanation") or "", ""])
    return xlsx_writer.build_book([("Тесты", XLSX_HEAD, rows)])


async def to_zip(tree: dict, fetch_tg=None) -> bytes:
    """TXT + images/ (картинки вопросов с сайта и из Telegram) + инструкция."""
    from services import questions_export as qe
    buf = io.BytesIO()
    names = {}
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for s in tree.get("subjects") or []:
            all_t = [t for sec in s.get("sections") or [] for l in sec.get("lessons") or [] for t in l.get("tests") or []]
            for t in all_t + (s.get("standalone") or []):
                for q in t.get("questions") or []:
                    if q.get("has_image") and q.get("_row"):
                        got = await qe._image_bytes(q["_row"], fetch_tg)
                        if got:
                            nm = f"q{q['id']}{got[1]}"
                            z.writestr(f"images/{nm}", got[0])
                            names[q["id"]] = nm
        z.writestr("tests.txt", to_text(tree, names))
        z.writestr("Инструкция.txt", INSTRUCTION)
    return buf.getvalue()


def export_name(tree: dict, ext: str) -> str:
    s = (tree.get("subjects") or [{}])[0]
    title = re.sub(r"[\\/:*?\"<>|\n\r\t]+", " ", s.get("title") or "тесты").strip()[:50] or "тесты"
    return f"Тесты — {title} — {datetime.now().strftime('%d.%m.%Y')}.{ext}"


# ============================== проверка и план ==============================

def _norm(t: str) -> str:
    return " ".join((t or "").lower().replace("ё", "е").split())


def _where(*parts) -> str:
    return " / ".join(p for p in parts if p)


def plan(tree: dict, mode: str = "upsert", allow_create: bool = True, images: Optional[dict] = None) -> dict:
    """Сверить дерево с базой. Ничего не меняет. Возвращает план с действиями, счётчиками и ошибками."""
    images = images or {}
    errors = [{"where": f"строка {e['line']}", "msg": e["msg"], "line": e.get("line")} for e in tree.get("errors") or []]
    warns = []
    cnt = {k: 0 for k in ("subjects", "sections", "lessons", "homework", "tests", "questions")}
    act = {k: 0 for k in ("created", "updated", "same", "skipped", "versioned", "archived", "error")}
    ops = []
    for s in tree.get("subjects") or []:
        cnt["subjects"] += 1
        srow = None
        if s.get("id"):
            srow = db.fetchone("SELECT * FROM subjects WHERE id=?", (s["id"],))
            if not srow:
                errors.append({"where": _where(f"Предмет «{s.get('title')}»"), "msg": f"нет предмета с id {s['id']}",
                               "line": s.get("line")})
                continue
        elif s.get("title"):
            srow = db.fetchone("SELECT * FROM subjects WHERE title=? COLLATE NOCASE ORDER BY id LIMIT 1", (s["title"],))
        if not s.get("title") and not srow:
            errors.append({"where": "Предмет", "msg": "нет названия предмета", "line": s.get("line")})
            continue
        s_op = {"type": "subject", "node": s, "row": dict(srow) if srow else None}
        if not srow:
            if not allow_create or mode == "update":
                errors.append({"where": _where(f"Предмет «{s['title']}»"), "msg": "такого предмета нет, а создавать "
                               "новое не разрешено", "line": s.get("line")})
                continue
            s_op["action"] = "create"
        else:
            s_op["action"] = "update" if (s.get("title") and s["title"] != srow["title"] and mode != "add") else "same"
        ops.append(s_op)
        sid = (srow or {}).get("id")
        seen_sec = set()
        extra_standalone = []
        for sec in s.get("sections") or []:
            cnt["sections"] += 1
            w_sec = _where(f"Предмет «{s.get('title')}»", f"Раздел «{sec.get('title')}»")
            row = None
            if sec.get("id"):
                row = db.fetchone("SELECT * FROM sections WHERE id=?", (sec["id"],))
                if not row:
                    errors.append({"where": w_sec, "msg": f"нет раздела с id {sec['id']}", "line": sec.get("line")})
                    continue
                if sid and row["subject_id"] != sid:
                    errors.append({"where": w_sec, "msg": f"раздел id {sec['id']} из другого предмета",
                                   "line": sec.get("line")})
                    continue
            elif sid and sec.get("title"):
                row = db.fetchone("SELECT * FROM sections WHERE subject_id=? AND title=? COLLATE NOCASE LIMIT 1",
                                  (sid, sec["title"]))
            if sec.get("title", "").lower() in seen_sec:
                warns.append({"where": w_sec, "msg": "раздел с таким названием в файле дважды — объединю"})
            seen_sec.add((sec.get("title") or "").lower())
            sec_op = {"type": "section", "node": sec, "row": dict(row) if row else None, "parent": s_op}
            if not row:
                if not allow_create or mode == "update":
                    errors.append({"where": w_sec, "msg": "такого раздела нет, а создавать не разрешено",
                                   "line": sec.get("line")})
                    continue
                sec_op["action"] = "create"
            else:
                sec_op["action"] = "update" if (sec.get("title") and sec["title"] != row["title"] and mode != "add") \
                    else "same"
            ops.append(sec_op)
            for les in sec.get("lessons") or []:
                cnt["lessons"] += 1
                w_les = _where(w_sec, f"Урок{(' № ' + str(les['n'])) if les.get('n') else ''} «{les.get('title')}»")
                lrow = None
                if les.get("id"):
                    lrow = db.fetchone("SELECT * FROM lessons WHERE id=?", (les["id"],))
                    if not lrow:
                        errors.append({"where": w_les, "msg": f"нет урока с id {les['id']}", "line": les.get("line")})
                        continue
                    if row and lrow["section_id"] != row["id"]:
                        errors.append({"where": w_les, "msg": f"урок id {les['id']} из другого раздела",
                                       "line": les.get("line")})
                        continue
                elif row and les.get("title"):
                    lrow = db.fetchone("SELECT * FROM lessons WHERE section_id=? AND title=? COLLATE NOCASE LIMIT 1",
                                       (row["id"], les["title"]))
                les_op = {"type": "lesson", "node": les, "row": dict(lrow) if lrow else None, "parent": sec_op}
                if not lrow:
                    if not allow_create or mode == "update":
                        errors.append({"where": w_les, "msg": "такого урока нет, а создавать не разрешено",
                                       "line": les.get("line")})
                        continue
                    les_op["action"] = "create"
                else:
                    ch = (les.get("title") and les["title"] != lrow["title"]) or \
                         (les.get("video") and les["video"] != (lrow.get("video_url") or ""))
                    les_op["action"] = "update" if (ch and mode != "add") else "same"
                ops.append(les_op)
                les_tests = list(les.get("tests") or [])
                if len(les_tests) > 1:
                    hw = [t for t in les_tests if t.get("kind") == "homework"]
                    if len(hw) > 1:
                        errors.append({"where": w_les, "msg": "у урока может быть одно ДЗ, в файле их несколько",
                                       "line": les.get("line")})
                        continue
                    keep = hw[0] if hw else les_tests[0]
                    for t in les_tests:
                        if t is not keep:
                            # у урока одно ДЗ — обычный тест урока ложится в «тесты без урока» этого предмета
                            extra_standalone.append(t)
                            warns.append({"where": w_les, "msg": f"тест «{t.get('title')}» загружу как тест без урока "
                                                                 f"(у урока может быть только одно ДЗ)"})
                    les_tests = [keep]
                for t in les_tests:
                    cnt["homework"] += 1
                    _plan_test(t, les_op, lrow, w_les, mode, allow_create, images, ops, errors, warns, cnt, act)
        for t in list(s.get("standalone") or []) + extra_standalone:
            cnt["tests"] += 1
            _plan_test(t, None, None, _where(f"Предмет «{s.get('title')}»", "Тесты без урока"), mode, allow_create,
                       images, ops, errors, warns, cnt, act, subject_op=s_op)
    act["error"] = len(errors)
    return {"ops": ops, "errors": errors, "warns": warns, "count": cnt, "act": act, "mode": mode}


def _plan_test(t, les_op, lrow, w_les, mode, allow_create, images, ops, errors, warns, cnt, act, subject_op=None):
    w_t = _where(w_les, f"Тест «{t.get('title')}»" + (f" (id {t['id']})" if t.get("id") else ""))
    trow = None
    if t.get("id"):
        trow = db.fetchone("SELECT * FROM tests WHERE id=?", (t["id"],))
        if not trow:
            errors.append({"where": w_t, "msg": f"нет теста с id {t['id']}", "line": t.get("line"), "test": t})
            return
        if lrow and lrow.get("test_id") and lrow["test_id"] != trow["id"]:
            errors.append({"where": w_t, "msg": f"у урока уже другое ДЗ (тест id {lrow['test_id']}) — конфликт id",
                           "line": t.get("line"), "test": t})
            return
    elif lrow and lrow.get("test_id"):
        trow = db.fetchone("SELECT * FROM tests WHERE id=?", (lrow["test_id"],))
    elif les_op is None and subject_op and (subject_op.get("row") or {}).get("bot_category_id") and t.get("title"):
        # тест без урока без [id] — ищем по названию в разделе бота этого предмета, чтобы не плодить дубли
        trow = db.fetchone("SELECT * FROM tests WHERE category_id=? AND title=? COLLATE NOCASE AND "
                           "COALESCE(status,'')<>'system' ORDER BY id LIMIT 1",
                           (subject_op["row"]["bot_category_id"], t["title"]))
    if not t.get("questions") and not trow:
        act["empty"] = act.get("empty", 0) + 1     # пустая заготовка ДЗ — ничего не создаём
        return
    if not t.get("title") and not trow:
        errors.append({"where": w_t, "msg": "нет названия теста", "line": t.get("line"), "test": t})
        return
    t_op = {"type": "test", "node": t, "row": dict(trow) if trow else None, "parent": les_op, "subject_op": subject_op,
            "questions": []}
    if not trow:
        if not allow_create or mode == "update":
            errors.append({"where": w_t, "msg": "такого теста нет, а создавать не разрешено", "line": t.get("line"),
                           "test": t})
            return
        t_op["action"] = "create"
    else:
        st = t.get("settings") or {}
        ch = (t.get("title") and t["title"] != trow["title"]) or (t.get("lang") and t["lang"] != (trow.get("language") or "ru")) \
            or any(int(st[k]) != int(trow.get(k) or (30 if k == "time_per_question" else 0)) for k in st if k in trow)
        t_op["action"] = "update" if (ch and mode not in ("add", "skip_same")) else "same"
    existing = []
    if trow:
        existing = _questions_of(trow["id"])
    by_id = {q["id"]: q for q in existing}
    by_text: dict = {}
    for q in existing:
        by_text.setdefault(_norm(q["text"]), q)
    seen_text = set()
    used_ids = set()
    t_errs = 0
    nums = [q.get("n") for q in t.get("questions") or [] if q.get("n")]
    if nums and nums != list(range(1, len(nums) + 1)):
        warns.append({"where": w_t, "msg": "номера вопросов идут не по порядку — порядок беру как в файле"})
    for i, q in enumerate(t.get("questions") or [], 1):
        cnt["questions"] += 1
        w_q = _where(w_t, f"Вопрос № {q.get('n') or i}" + (f" (id {q['id']})" if q.get("id") else ""))
        qerr = list(q.get("_errs") or [])
        opts = q.get("options") or []
        if not (q.get("text") or "").strip() and not q.get("image"):
            qerr.append("нет текста вопроса")
        if len(opts) < 2:
            qerr.append("меньше двух вариантов ответа")
        if any(not (o or "").strip() for o in opts):
            qerr.append("пустой вариант ответа")
        if not q.get("correct"):
            qerr.append("не указан правильный ответ")
        elif any(c < 0 or c >= len(opts) for c in q["correct"]):
            qerr.append("правильный ответ указывает на несуществующий вариант")
        if len(opts) > len(LAT):
            qerr.append(f"вариантов больше {len(LAT)}")
        key = _norm(q.get("text"))
        if key and key in seen_text:
            qerr.append("такой вопрос в этом тесте уже есть (дубль)")
        seen_text.add(key)
        if q.get("image") and q["image"] not in images:
            qerr.append(f"нет картинки «{q['image']}» (положите её в ZIP в папку images)")
        match = None
        if q.get("id"):
            match = by_id.get(q["id"])
            if not match:
                other = db.fetchone("SELECT q.test_id, t.title FROM questions q LEFT JOIN tests t ON t.id=q.test_id "
                                    "WHERE q.id=?", (q["id"],))
                if other and other.get("title") == ARCHIVE_TITLE:
                    qerr.append(f"вопрос id {q['id']} уже заменён новой версией (старая — в архиве). "
                                f"Файл устарел: выгрузите его заново и внесите правки туда")
                else:
                    qerr.append(f"вопрос id {q['id']} из другого теста (id {other['test_id']})" if other
                                else f"нет вопроса с id {q['id']}")
            elif q["id"] in used_ids:
                qerr.append(f"id {q['id']} встречается в тесте дважды")
        elif key in by_text and by_text[key]["id"] not in used_ids:
            match = by_text[key]
        if qerr:
            for e in qerr:
                errors.append({"where": w_q, "msg": e, "line": q.get("line"), "test": t})
            t_errs += 1
            continue
        q_op = {"node": q, "row": match, "pos": i}
        if match:
            used_ids.add(match["id"])
            changed_opts = [(o or "").strip() for o in opts] != [(o or "").strip() for o in match["options"]] \
                or sorted(q["correct"]) != sorted(match["correct"])
            changed_txt = _norm(q.get("text")) != _norm(match["text"]) or \
                (q.get("explanation") is not None and _norm(q.get("explanation")) != _norm(match["explanation"]))
            changed_img = bool(q.get("image")) and not _same_image(match["_row"], images.get(q["image"]))
            if mode in ("add", "skip_same") or not (changed_opts or changed_txt or changed_img):
                q_op["action"] = "same" if not (changed_opts or changed_txt or changed_img) else "skip"
            else:
                q_op["action"] = "update"
                q_op["version"] = changed_opts and _has_history(match["id"])
        else:
            if mode == "update":
                q_op["action"] = "skip"
            elif mode == "skip_same" and trow and db.fetchone(
                    "SELECT id FROM questions WHERE test_id=? AND LOWER(TRIM(text))=LOWER(TRIM(?))", (trow["id"], q.get("text"))):
                q_op["action"] = "skip"
            else:
                q_op["action"] = "create"
        t_op["questions"].append(q_op)
        act[{"create": "created", "update": "updated", "same": "same", "skip": "skipped"}[q_op["action"]]] += 1
        if q_op.get("version"):
            act["versioned"] += 1
    if t_errs:
        # тест с ошибками пропускаем ЦЕЛИКОМ: не будет «половина старых, половина новых» вопросов.
        # Его можно выгрузить кнопкой «проблемные задания», исправить и загрузить отдельно — встанет на место.
        for qo in t_op["questions"]:
            act[{"create": "created", "update": "updated", "same": "same", "skip": "skipped"}[qo["action"]]] -= 1
            if qo.get("version"):
                act["versioned"] -= 1
        act["tests_skipped"] = act.get("tests_skipped", 0) + 1
        return
    if mode == "replace" and trow and t.get("questions"):
        keep = {o["row"]["id"] for o in t_op["questions"] if o.get("row")}
        t_op["archive"] = [q["id"] for q in existing if q["id"] not in keep and not q.get("typed")]
        act["archived"] += len(t_op["archive"])
    t_op["errors"] = t_errs
    ops.append(t_op)


def _same_image(row: dict, data) -> bool:
    """Картинка в файле та же, что уже у вопроса (повторная загрузка ZIP-выгрузки ничего не меняет)."""
    if not data or not row.get("web_image_path"):
        return False
    try:
        from webapp import lesson_import
        pth = lesson_import.upload_dir() / os.path.basename(row["web_image_path"])
        return pth.exists() and pth.stat().st_size == len(data) and pth.read_bytes() == data
    except Exception:
        return False


def _has_history(qid: int) -> bool:
    return bool(db.fetchone("SELECT 1 AS x FROM attempt_answers WHERE question_id=? LIMIT 1", (qid,)) or
                db.fetchone("SELECT 1 AS x FROM group_quiz_poll_answers WHERE question_id=? LIMIT 1", (qid,)))


def summary(p: dict) -> dict:
    c, a = p["count"], p["act"]
    tests_err = len({id(e.get("test")) for e in p["errors"] if e.get("test") is not None})
    new = {"subject": 0, "section": 0, "lesson": 0, "test": 0}
    upd = {"subject": 0, "section": 0, "lesson": 0, "test": 0}
    for o in p["ops"]:
        if o["type"] in new:
            if o.get("action") == "create":
                new[o["type"]] += 1
            elif o.get("action") == "update":
                upd[o["type"]] += 1
    return {**c, **a, "new": new, "upd": upd, "tests_with_errors": tests_err, "warns": len(p["warns"]),
            "places": places(p)}


def places(p: dict, limit: int = 300) -> list:
    """Куда что ляжет: по каждому тесту с изменениями — урок (или «без урока»), тест, сколько вопросов."""
    out = []
    for o in p["ops"]:
        if o["type"] != "test":
            continue
        n_new = sum(1 for q in o.get("questions") or [] if q["action"] == "create")
        n_upd = sum(1 for q in o.get("questions") or [] if q["action"] == "update")
        n_arch = len(o.get("archive") or [])
        if not (n_new or n_upd or n_arch or o.get("action") in ("create", "update")):
            continue
        les = o.get("parent")
        if les:
            ln, sec = les["node"], (les.get("parent") or {}).get("node") or {}
            where = f"{sec.get('title') or ''} / Урок{(' № ' + str(ln['n'])) if ln.get('n') else ''} «{ln.get('title') or ''}»"
            if les.get("action") == "create":
                where += " (новый урок)"
        else:
            where = "Тесты без урока"
        out.append({"where": where, "test": o["node"].get("title") or "", "new_test": o.get("action") == "create",
                    "new": n_new, "upd": n_upd, "arch": n_arch})
        if len(out) >= limit:
            break
    return out


# ============================== применение и откат ==============================

def ensure_schema() -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS bulk_import_runs (
        id INTEGER PRIMARY KEY AUTOINCREMENT, created_by INTEGER, created_at TEXT, file_name TEXT, mode TEXT,
        allow_create INTEGER DEFAULT 1, status TEXT DEFAULT 'preview', payload TEXT, summary TEXT, report TEXT,
        done INTEGER DEFAULT 0, total INTEGER DEFAULT 0, finished_at TEXT, rolled_back_at TEXT, img_dir TEXT)""")
    db.execute("""CREATE TABLE IF NOT EXISTS bulk_import_journal (
        id INTEGER PRIMARY KEY AUTOINCREMENT, run_id INTEGER NOT NULL, tbl TEXT NOT NULL, row_id INTEGER NOT NULL,
        action TEXT NOT NULL, old TEXT)""")
    db.execute("CREATE INDEX IF NOT EXISTS idx_bulk_journal_run ON bulk_import_journal(run_id, id)")


def _now() -> str:
    return datetime.utcnow().isoformat(timespec="seconds")


def _j(c, run_id, tbl, row_id, action, old=None):
    c.execute("INSERT INTO bulk_import_journal (run_id, tbl, row_id, action, old) VALUES (?,?,?,?,?)",
              (run_id, tbl, int(row_id), action, json.dumps(old, ensure_ascii=False, default=str) if old else None))


def _row(c, tbl, rid):
    cur = c.execute(f"SELECT * FROM {tbl} WHERE id=?", (rid,))
    r = cur.fetchone()
    if r is None:
        return None
    return {d[0]: r[i] for i, d in enumerate(cur.description)}


def _archive_test(c) -> int:
    r = c.execute("SELECT id FROM tests WHERE title=? AND status='system' LIMIT 1", (ARCHIVE_TITLE,)).fetchone()
    if r:
        return r[0]
    return c.execute("INSERT INTO tests (title, created_by, status, description) VALUES (?,?, 'system', ?)",
                     (ARCHIVE_TITLE, 0, "Старые версии вопросов: к ним привязаны прошлые результаты учеников. "
                                        "Не удалять.")).lastrowid


def _save_image(run_id: int, name: str, data: bytes) -> str:
    from webapp import lesson_import
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", name)[-60:]
    path = lesson_import.upload_dir() / f"bulk{run_id}_{secrets.token_hex(3)}_{safe}"
    path.write_bytes(data)
    return f"/uploads/questions/{path.name}"          # как у импорта ZIP урока


def apply(run_id: int, p: dict, actor: int, images: Optional[dict] = None, progress=None) -> dict:
    """Выполнить план. Транзакция на каждый тест (короткие — ученики, которые сейчас проходят тесты, не ждут).
    Каждое изменение — в журнал, чтобы «Откатить» вернул всё. Возвращает итог."""
    ensure_schema()
    images = images or {}
    res = {"created": {"subject": 0, "section": 0, "lesson": 0, "test": 0, "question": 0},
           "updated": {"subject": 0, "section": 0, "lesson": 0, "test": 0, "question": 0},
           "versioned": 0, "archived": 0, "skipped": 0, "same": 0}
    total = sum(1 for o in p["ops"]) + sum(len(o.get("questions") or []) for o in p["ops"] if o["type"] == "test")
    done = 0
    for o in p["ops"]:
        with db.transaction() as c:
            if o["type"] == "subject":
                _apply_subject(c, run_id, o, actor, res)
            elif o["type"] == "section":
                _apply_section(c, run_id, o, res)
            elif o["type"] == "lesson":
                _apply_lesson(c, run_id, o, res)
            elif o["type"] == "test":
                _apply_test(c, run_id, o, actor, images, res)
        done += 1 + len(o.get("questions") or [])
        if progress:
            progress(done, total)
    # раздел бота для новых предметов (закрытый) — вне транзакции, как при создании предмета на сайте
    for o in p["ops"]:
        if o["type"] == "subject" and o.get("new_id") and (o.get("action") == "create"
                                                             or not (o.get("row") or {}).get("bot_category_id")):
            try:
                from webapp import learning
                before = db.fetchone("SELECT MAX(id) AS m FROM test_categories")["m"] or 0
                if o.get("action") != "create":
                    with db.transaction() as c:      # откат снимет привязку предмета к разделу бота
                        _j(c, run_id, "subjects", o["new_id"], "update", {"bot_category_id": None})
                learning._ensure_bot_category_sync(o["new_id"], o["node"]["title"], actor)
                cat = db.fetchone("SELECT bot_category_id FROM subjects WHERE id=?", (o["new_id"],))
                if cat and (cat.get("bot_category_id") or 0) > before:
                    with db.transaction() as c:
                        _j(c, run_id, "test_categories", cat["bot_category_id"], "create")
                if cat and cat.get("bot_category_id"):
                    for t in p["ops"]:
                        if t["type"] == "test" and t.get("action") == "create" and t.get("result_id") \
                                and _subject_of_op(t) is o:
                            db.execute("UPDATE tests SET category_id=? WHERE id=? AND category_id IS NULL",
                                       (cat["bot_category_id"], t["result_id"]))
            except Exception as e:
                log.warning("раздел бота для нового предмета: %s", e)
    return res


def _subject_of_op(t_op):
    if t_op.get("subject_op"):
        return t_op["subject_op"]
    les = t_op.get("parent")
    sec = les and les.get("parent")
    return sec and sec.get("parent")


def _apply_subject(c, run_id, o, actor, res):
    s = o["node"]
    if o["action"] == "create":
        nid = c.execute("INSERT INTO subjects (title, description, is_open, is_private, access_mode, created_by, status, "
                        "sort_order) VALUES (?, '', 0, 0, 'premium', ?, 'active', "
                        "COALESCE((SELECT MAX(sort_order)+1 FROM subjects),0))", (s["title"], actor)).lastrowid
        o["new_id"] = nid
        _j(c, run_id, "subjects", nid, "create")
        res["created"]["subject"] += 1
    else:
        o["new_id"] = o["row"]["id"]
        if o["action"] == "update":
            _j(c, run_id, "subjects", o["row"]["id"], "update", {"title": o["row"]["title"]})
            c.execute("UPDATE subjects SET title=? WHERE id=?", (s["title"], o["row"]["id"]))
            res["updated"]["subject"] += 1


def _apply_section(c, run_id, o, res):
    sec = o["node"]
    sid = o["parent"]["new_id"]
    if o["action"] == "create":
        nid = c.execute("INSERT INTO sections (subject_id, title, sort_order) VALUES (?,?, COALESCE((SELECT MAX(sort_order)+1 "
                        "FROM sections WHERE subject_id=?),0))", (sid, sec["title"], sid)).lastrowid
        o["new_id"] = nid
        _j(c, run_id, "sections", nid, "create")
        res["created"]["section"] += 1
    else:
        o["new_id"] = o["row"]["id"]
        if o["action"] == "update":
            _j(c, run_id, "sections", o["row"]["id"], "update", {"title": o["row"]["title"]})
            c.execute("UPDATE sections SET title=? WHERE id=?", (sec["title"], o["row"]["id"]))
            res["updated"]["section"] += 1


def _apply_lesson(c, run_id, o, res):
    les = o["node"]
    sec_id = o["parent"]["new_id"]
    if o["action"] == "create":
        # новый урок — закрытым: админ проверит и откроет (тексты и видео урока в файле нет)
        nid = c.execute("INSERT INTO lessons (section_id, title, sort_order, status, video_url) VALUES (?,?,"
                        "COALESCE((SELECT MAX(sort_order)+1 FROM lessons WHERE section_id=?),0), 'closed', ?)",
                        (sec_id, les["title"], sec_id, les.get("video") or None)).lastrowid
        o["new_id"] = nid
        _j(c, run_id, "lessons", nid, "create")
        res["created"]["lesson"] += 1
    else:
        o["new_id"] = o["row"]["id"]
        if o["action"] == "update":
            old = {"title": o["row"]["title"], "video_url": o["row"].get("video_url")}
            _j(c, run_id, "lessons", o["row"]["id"], "update", old)
            c.execute("UPDATE lessons SET title=?, video_url=COALESCE(?, video_url) WHERE id=?",
                      (les.get("title") or o["row"]["title"], les.get("video") or None, o["row"]["id"]))
            res["updated"]["lesson"] += 1


def _apply_test(c, run_id, o, actor, images, res):
    t = o["node"]
    st = t.get("settings") or {}
    les_op = o.get("parent")
    if o["action"] == "create":
        cat = None
        subj = _subject_of_op(o)
        if subj and subj.get("row"):
            cat = subj["row"].get("bot_category_id")
        tid = c.execute("INSERT INTO tests (title, created_by, status, test_type, language, time_per_question, "
                        "shuffle_questions, shuffle_options, category_id) VALUES (?,?, 'active', 'regular', ?,?,?,?,?)",
                        (t["title"], actor, t.get("lang") or "ru", int(st.get("time_per_question") or 30),
                         int(st.get("shuffle_questions") or 0), int(st.get("shuffle_options") or 0), cat)).lastrowid
        _j(c, run_id, "tests", tid, "create")
        res["created"]["test"] += 1
    else:
        tid = o["row"]["id"]
        if o["action"] == "update":
            old = {k: o["row"].get(k) for k in ("title", "language", "time_per_question", "shuffle_questions",
                                                 "shuffle_options")}
            _j(c, run_id, "tests", tid, "update", old)
            c.execute("UPDATE tests SET title=?, language=?, time_per_question=?, shuffle_questions=?, shuffle_options=? "
                      "WHERE id=?", (t.get("title") or o["row"]["title"], t.get("lang") or o["row"].get("language"),
                                     int(st.get("time_per_question", o["row"].get("time_per_question") or 30)),
                                     int(st.get("shuffle_questions", o["row"].get("shuffle_questions") or 0)),
                                     int(st.get("shuffle_options", o["row"].get("shuffle_options") or 0)), tid))
            res["updated"]["test"] += 1
    o["result_id"] = tid
    if les_op and les_op.get("new_id"):
        lrow = _row(c, "lessons", les_op["new_id"])
        if lrow and lrow.get("test_id") != tid:
            _j(c, run_id, "lessons", lrow["id"], "update", {"test_id": lrow.get("test_id")})
            c.execute("UPDATE lessons SET test_id=? WHERE id=?", (tid, lrow["id"]))
    for q_op in o.get("questions") or []:
        _apply_question(c, run_id, tid, q_op, images, res)
    for qid in o.get("archive") or []:
        arch = _archive_test(c)
        _j(c, run_id, "questions", qid, "update", {"test_id": tid})
        c.execute("UPDATE questions SET test_id=? WHERE id=?", (arch, qid))
        res["archived"] += 1


def _apply_question(c, run_id, tid, q_op, images, res):
    q = q_op["node"]
    pos = q_op["pos"]
    act = q_op["action"]
    if act in ("same", "skip"):
        res["same" if act == "same" else "skipped"] += 1
        if act == "same" and q_op.get("row"):
            old = _row(c, "questions", q_op["row"]["id"])
            if old and old.get("order_num") != pos * 10:
                _j(c, run_id, "questions", old["id"], "update", {"order_num": old.get("order_num")})
                c.execute("UPDATE questions SET order_num=? WHERE id=?", (pos * 10, old["id"]))
        return
    img_path = None
    if q.get("image") and q["image"] in images:
        img_path = _save_image(run_id, q["image"], images[q["image"]])
    if act == "create" or q_op.get("version"):
        if q_op.get("version"):
            # у вопроса есть ответы учеников, а варианты меняются → новая версия, старая — в архив с историей
            old = q_op["row"]["_row"]
            arch = _archive_test(c)
            c.execute("UPDATE questions SET test_id=? WHERE id=?", (arch, old["id"]))
            res["versioned"] += 1
            prev_img = old.get("web_image_path")
            prev_photo = old.get("photo_file_id") or old.get("image_file_id")
        else:
            prev_img = prev_photo = None
        nid = c.execute("INSERT INTO questions (test_id, text, explanation, order_num, source_type, web_image_path, "
                        "photo_file_id) VALUES (?,?,?,?, 'bulk_import', ?, ?)",
                        (tid, q.get("text") or "", q.get("explanation") or "", pos * 10,
                         img_path or prev_img, None if img_path else prev_photo)).lastrowid
        for i, opt in enumerate(q["options"]):
            c.execute("INSERT INTO question_options (question_id, text, is_correct, order_num) VALUES (?,?,?,?)",
                      (nid, opt, 1 if i in q["correct"] else 0, i))
        if q_op.get("version"):
            # сначала запись о переносе старой версии, потом о новой: откат идёт с конца
            _j(c, run_id, "questions", old["id"], "version",
               {"test_id": old["test_id"], "order_num": old.get("order_num"), "new_id": nid})
        _j(c, run_id, "questions", nid, "create")
        res["created" if act == "create" else "updated"]["question"] += 1
        return
    # обновление на месте (ответов учеников нет или поменялся только текст)
    qid = q_op["row"]["id"]
    old = _row(c, "questions", qid)
    old_opts = [dict(zip(("id", "text", "is_correct", "order_num"), r)) for r in c.execute(
        "SELECT id, text, is_correct, order_num FROM question_options WHERE question_id=? ORDER BY COALESCE(order_num, id), id",
        (qid,)).fetchall()]
    _j(c, run_id, "questions", qid, "update", {"text": old["text"], "explanation": old.get("explanation"),
                                               "order_num": old.get("order_num"), "web_image_path": old.get("web_image_path"),
                                               "photo_file_id": old.get("photo_file_id"),
                                               "image_file_id": old.get("image_file_id"), "_options": old_opts})
    c.execute("UPDATE questions SET text=?, explanation=?, order_num=? WHERE id=?",
              (q.get("text") or "", q.get("explanation") if q.get("explanation") is not None else (old.get("explanation") or ""),
               pos * 10, qid))
    if img_path:
        c.execute("UPDATE questions SET web_image_path=?, photo_file_id=NULL, image_file_id=NULL WHERE id=?",
                  (img_path, qid))
    for i, opt in enumerate(q["options"]):
        if i < len(old_opts):
            c.execute("UPDATE question_options SET text=?, is_correct=?, order_num=? WHERE id=?",
                      (opt, 1 if i in q["correct"] else 0, i, old_opts[i]["id"]))
        else:
            oid = c.execute("INSERT INTO question_options (question_id, text, is_correct, order_num) VALUES (?,?,?,?)",
                            (qid, opt, 1 if i in q["correct"] else 0, i)).lastrowid
            _j(c, run_id, "question_options", oid, "create")
    for extra in old_opts[len(q["options"]):]:
        c.execute("DELETE FROM question_options WHERE id=?", (extra["id"],))
    res["updated"]["question"] += 1


def rollback(run_id: int) -> dict:
    """Вернуть всё, что сделал импорт: созданное удалить (если на нём ещё нет ответов учеников),
    изменённое — вернуть, убранное в архив — вернуть в тест. В обратном порядке."""
    ensure_schema()
    out = {"restored": 0, "deleted": 0, "kept": 0}
    rows = db.fetchall("SELECT * FROM bulk_import_journal WHERE run_id=? ORDER BY id DESC", (int(run_id),))
    kept_q = set()
    later_cats = []
    with db.transaction() as c:
        for r in rows:
            tbl, rid, action = r["tbl"], r["row_id"], r["action"]
            if action == "version":
                old = json.loads(r["old"] or "{}")
                if old.get("new_id") in kept_q:
                    out["kept"] += 1          # новая версия осталась (на ней уже отвечали) — старая остаётся в архиве
                    continue
                c.execute("UPDATE questions SET test_id=?, order_num=? WHERE id=?",
                          (old.get("test_id"), old.get("order_num"), rid))
                out["restored"] += 1
                continue
            if action == "create":
                if tbl == "questions" and _has_history(rid):
                    out["kept"] += 1          # на новой версии уже отвечали — оставляем, чтобы не потерять ответы
                    kept_q.add(rid)
                    continue
                if tbl == "test_categories":
                    later_cats.append(rid)    # удалить в самом конце, когда тесты импорта уже убраны
                    continue
                if tbl == "tests" and c.execute("SELECT 1 FROM test_attempts WHERE test_id=? LIMIT 1", (rid,)).fetchone():
                    out["kept"] += 1
                    continue
                if tbl == "questions":
                    c.execute("DELETE FROM question_options WHERE question_id=?", (rid,))
                if tbl == "subjects":
                    c.execute("UPDATE subjects SET bot_category_id=NULL WHERE id=?", (rid,))
                c.execute(f"DELETE FROM {tbl} WHERE id=?", (rid,))
                out["deleted"] += 1
            elif action == "update":
                old = json.loads(r["old"] or "{}")
                opts = old.pop("_options", None)
                if old:
                    c.execute(f"UPDATE {tbl} SET {', '.join(f'{k}=?' for k in old)} WHERE id=?", (*old.values(), rid))
                if opts is not None:
                    keep_ids = {o["id"] for o in opts}
                    for cur in c.execute("SELECT id FROM question_options WHERE question_id=?", (rid,)).fetchall():
                        if cur[0] not in keep_ids:
                            c.execute("DELETE FROM question_options WHERE id=?", (cur[0],))
                    for o in opts:
                        if c.execute("SELECT 1 FROM question_options WHERE id=?", (o["id"],)).fetchone():
                            c.execute("UPDATE question_options SET text=?, is_correct=?, order_num=? WHERE id=?",
                                      (o["text"], o["is_correct"], o["order_num"], o["id"]))
                        else:
                            c.execute("INSERT INTO question_options (id, question_id, text, is_correct, order_num) "
                                      "VALUES (?,?,?,?,?)", (o["id"], rid, o["text"], o["is_correct"], o["order_num"]))
                out["restored"] += 1
        for rid in later_cats:
            if c.execute("SELECT 1 FROM tests WHERE category_id=? LIMIT 1", (rid,)).fetchone():
                out["kept"] += 1
                continue
            c.execute("UPDATE subjects SET bot_category_id=NULL WHERE bot_category_id=?", (rid,))
            c.execute("DELETE FROM test_categories WHERE id=?", (rid,))
            out["deleted"] += 1
        c.execute("UPDATE bulk_import_runs SET status='rolled_back', rolled_back_at=? WHERE id=?", (_now(), int(run_id)))
    return out


# ============================== загрузки (общие для сайта и бота) ==============================

def _tmp_dir(run_id: int) -> str:
    import config
    d = os.path.join(os.path.dirname(os.path.abspath(config.DB_PATH)), "uploads", "bulk_tmp", str(int(run_id)))
    os.makedirs(d, exist_ok=True)
    return d


def _strip(tree):
    def clean(o):
        if isinstance(o, dict):
            return {k: clean(v) for k, v in o.items() if k not in ("_row", "has_image")}
        if isinstance(o, list):
            return [clean(x) for x in o]
        return o
    return clean(tree)


def create_run(actor: int, file_name: str, tree: dict, images: dict, mode: str, allow_create: bool) -> int:
    """Запомнить загруженный файл (дерево и картинки) — до подтверждения в базе ничего не меняется."""
    ensure_schema()
    rid = db.execute("INSERT INTO bulk_import_runs (created_by, created_at, file_name, mode, allow_create, status, payload) "
                     "VALUES (?,?,?,?,?, 'preview', ?)", (actor, _now(), (file_name or "")[:200], mode,
                                                          1 if allow_create else 0,
                                                          json.dumps(_strip(tree), ensure_ascii=False))).lastrowid
    if images:
        d = _tmp_dir(rid)
        for name, data in images.items():
            with open(os.path.join(d, os.path.basename(name)), "wb") as fh:
                fh.write(data)
        db.execute("UPDATE bulk_import_runs SET img_dir=? WHERE id=?", (d, rid))
    return rid


def load_run(run_id: int):
    """(строка загрузки, дерево, картинки) или None."""
    ensure_schema()
    r = db.fetchone("SELECT * FROM bulk_import_runs WHERE id=?", (int(run_id),))
    if not r:
        return None
    tree = json.loads(r["payload"] or "{}")
    images = {}
    if r.get("img_dir") and os.path.isdir(r["img_dir"]):
        for n in os.listdir(r["img_dir"]):
            with open(os.path.join(r["img_dir"], n), "rb") as fh:
                images[n] = fh.read()
    return dict(r), tree, images


def plan_run(run_id: int):
    """(строка, дерево, картинки, план). Выполненный импорт не пересчитывается (база уже другая) —
    берётся сохранённый итог."""
    got = load_run(run_id)
    if not got:
        return None
    r, tree, images = got
    if r["status"] not in ("preview", "cancelled") and r.get("summary"):
        try:
            saved = json.loads(r.get("report") or "{}")
        except ValueError:
            saved = {}
        p = {"ops": [], "errors": saved.get("errors") or [], "warns": saved.get("warns") or [],
             "count": {}, "act": {}, "mode": r["mode"], "_summary": json.loads(r["summary"])}
        return r, tree, images, p
    return r, tree, images, plan(tree, r["mode"], bool(r["allow_create"]), images)


def run_summary(p: dict) -> dict:
    return p.get("_summary") or summary(p)


def set_mode(run_id: int, mode: str) -> None:
    if mode in MODES:
        db.execute("UPDATE bulk_import_runs SET mode=? WHERE id=? AND status='preview'", (mode, int(run_id)))


def apply_run(run_id: int, actor: int) -> Optional[dict]:
    """Выполнить загрузку (в потоке). Один раз: повторное нажатие ничего не делает. Возвращает итог."""
    import time as _time
    ensure_schema()
    claim = db.execute("UPDATE bulk_import_runs SET status='running', done=0 WHERE id=? AND status='preview'",
                       (int(run_id),))
    if getattr(claim, "rowcount", 1) != 1:
        return None
    try:
        r, tree, images = load_run(run_id)
        p = plan(tree, r["mode"], bool(r["allow_create"]), images)
        last = [0.0]

        def progress(done, total):
            if _time.time() - last[0] > 0.5 or done == total:
                last[0] = _time.time()
                db.execute("UPDATE bulk_import_runs SET done=?, total=? WHERE id=?", (done, total, run_id))
        res = apply(run_id, p, actor, images, progress)
        summ = summary(p)
        res["errors"] = [{k: e.get(k) for k in ("where", "msg", "line")} for e in p["errors"][:500]]
        res["warns"] = p["warns"][:100]
        db.execute("UPDATE bulk_import_runs SET status='done', finished_at=?, summary=?, report=? WHERE id=?",
                   (_now(), json.dumps(summ, ensure_ascii=False), json.dumps(res, ensure_ascii=False), run_id))
        if r.get("img_dir"):
            import shutil
            shutil.rmtree(r["img_dir"], ignore_errors=True)
        return res
    except Exception as e:
        log.exception("импорт %s: %s", run_id, e)
        db.execute("UPDATE bulk_import_runs SET status='failed', report=? WHERE id=?",
                   (json.dumps({"error": str(e)[:500]}, ensure_ascii=False), run_id))
        return {"error": str(e)[:500]}


def cancel_run(run_id: int) -> bool:
    ensure_schema()
    cur = db.execute("UPDATE bulk_import_runs SET status='cancelled' WHERE id=? AND status='preview'", (int(run_id),))
    return getattr(cur, "rowcount", 0) == 1


def rollback_run(run_id: int) -> Optional[dict]:
    r = db.fetchone("SELECT status FROM bulk_import_runs WHERE id=?", (int(run_id),))
    if not r or r["status"] not in ("done", "failed"):
        return None
    return rollback(run_id)


def problems_text(run_id: int) -> Optional[str]:
    got = load_run(run_id)
    if not got:
        return None
    r, tree, images = got
    p = plan(tree, "upsert" if r["status"] != "preview" else r["mode"], True, images)
    return to_text(problem_tree(tree, p)) + "\n" + "\n".join(
        f"// ОШИБКА: {e['where']}: {e['msg']}" for e in p["errors"]) + "\n"


def errors_text(run_id: int) -> Optional[str]:
    got = plan_run(run_id)
    if not got:
        return None
    return error_report(got[3])


# ============================== отчёт об ошибках ==============================

def error_report(p: dict) -> str:
    lines = ["Отчёт о проверке файла импорта", ""]
    if not p["errors"]:
        lines.append("Ошибок нет.")
    for e in p["errors"]:
        loc = e.get("where") or ""
        ln = f" (строка {e['line']})" if e.get("line") else ""
        lines.append(f"• {loc}{ln}: {e['msg']}")
    if p.get("warns"):
        lines += ["", "Предупреждения:"] + [f"• {w['where']}: {w['msg']}" for w in p["warns"]]
    return "\n".join(lines) + "\n"


def problem_tree(tree: dict, p: dict) -> dict:
    """Только тесты с ошибками — с предметом/разделом/уроком и id, чтобы исправить и загрузить обратно туда же."""
    bad = {id(e["test"]) for e in p["errors"] if e.get("test") is not None}
    out = {"subjects": []}
    for s in tree.get("subjects") or []:
        ns = {**{k: v for k, v in s.items() if k not in ("sections", "standalone")}, "sections": [], "standalone": []}
        for sec in s.get("sections") or []:
            nsec = {**{k: v for k, v in sec.items() if k != "lessons"}, "lessons": []}
            for l in sec.get("lessons") or []:
                tests = [t for t in l.get("tests") or [] if id(t) in bad]
                if tests:
                    nsec["lessons"].append({**{k: v for k, v in l.items() if k != "tests"}, "tests": tests})
            if nsec["lessons"]:
                ns["sections"].append(nsec)
        ns["standalone"] = [t for t in s.get("standalone") or [] if id(t) in bad]
        if ns["sections"] or ns["standalone"]:
            out["subjects"].append(ns)
    return out


# ============================== шаблоны и промпт для ИИ ==============================

TEMPLATE = """ПРЕДМЕТ: Название предмета
ЯЗЫК: Русский

РАЗДЕЛ: Название раздела

УРОК № 1: Название урока
ТИП ЗАДАНИЯ: Домашнее задание
НАЗВАНИЕ ТЕСТА: Название теста
ВОПРОС № 1:
Текст вопроса
A) вариант
B) вариант
C) вариант
D) вариант
ПРАВИЛЬНЫЙ ОТВЕТ: A
КОНЕЦ ТЕСТА

ТЕСТЫ БЕЗ УРОКА:
НАЗВАНИЕ ТЕСТА: Название теста
ВОПРОС № 1:
Текст вопроса
A) вариант
B) вариант
ПРАВИЛЬНЫЙ ОТВЕТ: B
КОНЕЦ ТЕСТА
"""

EXAMPLE = """ПРЕДМЕТ: История Казахстана
ЯЗЫК: Русский

РАЗДЕЛ: Древняя история Казахстана

УРОК № 1: Каменный век
ТИП ЗАДАНИЯ: Домашнее задание
НАЗВАНИЕ ТЕСТА: Каменный век — ДЗ
НАСТРОЙКИ: время на вопрос 30; перемешивать вопросы нет; перемешивать варианты да
ВОПРОС № 1:
На какие основные периоды подразделяется каменный век?
A) Палеолит, мезолит, неолит
B) Бронзовый и железный века
C) Античность и Средневековье
D) Ранний и поздний железный век
ПРАВИЛЬНЫЙ ОТВЕТ: A
ВОПРОС № 2:
Как называется древнейший период каменного века?
A) Неолит
B) Мезолит
C) Палеолит
D) Энеолит
ПРАВИЛЬНЫЙ ОТВЕТ: C
ПОЯСНЕНИЕ: Палеолит — древний каменный век, самый ранний и самый долгий период.
ВОПРОС № 3:
Выберите памятники эпохи палеолита на территории Казахстана.
A) Каратау
B) Ботай
C) Шульбинка
D) Бесшатыр
ПРАВИЛЬНЫЙ ОТВЕТ: A, C
КОНЕЦ ТЕСТА

УРОК № 2: Эпоха бронзы
ТИП ЗАДАНИЯ: Домашнее задание
НАЗВАНИЕ ТЕСТА: Эпоха бронзы — ДЗ
ВОПРОС № 1:
Какая культура эпохи бронзы была распространена на территории Казахстана?
A) Андроновская
B) Трипольская
C) Майкопская
D) Ямная
ПРАВИЛЬНЫЙ ОТВЕТ: A
КОНЕЦ ТЕСТА

ТЕСТЫ БЕЗ УРОКА:
НАЗВАНИЕ ТЕСТА: Древняя история — итоговый тест
ВОПРОС № 1:
Сколько периодов выделяют в каменном веке?
A) Два
B) Три
C) Четыре
D) Пять
ПРАВИЛЬНЫЙ ОТВЕТ: B
КОНЕЦ ТЕСТА
"""

RULES = """ПРАВИЛА ФОРМАТА
1. ПРЕДМЕТ: — первая строка. ЯЗЫК: Русский или Қазақша.
2. РАЗДЕЛ: — раздел предмета. В нём уроки: «УРОК № 1: Название».
3. ДЗ урока: «ТИП ЗАДАНИЯ: Домашнее задание», «НАЗВАНИЕ ТЕСТА: …», вопросы, «КОНЕЦ ТЕСТА». У урока одно ДЗ.
4. Тесты, не привязанные к уроку, — после строки «ТЕСТЫ БЕЗ УРОКА:».
5. Вопрос: «ВОПРОС № N:», на следующих строках текст вопроса, затем варианты «A) …», «B) …» (до 10).
6. «ПРАВИЛЬНЫЙ ОТВЕТ: A». Несколько правильных — через запятую: «A, C».
7. Необязательно: «ПОЯСНЕНИЕ: …», «КАРТИНКА: имя_файла.jpg» (файл — в ZIP, в папке images), «ВИДЕО: ссылка» у урока,
   «НАСТРОЙКИ: время на вопрос 30; перемешивать вопросы да; перемешивать варианты да» у теста.
8. Метки [id:123] ставит выгрузка из бота. НЕ меняйте и НЕ удаляйте их: по ним бот при загрузке обновит тот же
   предмет, урок, тест и вопрос, без дублей. У новых материалов id не пишите.
9. Строки, начинающиеся с //, — комментарии.
"""

AI_PROMPT = """Преобразуй предоставленные мной тесты и домашние задания в установленный формат массового импорта.
Распредели все вопросы по предметам, разделам, урокам и типам заданий. Сохрани оригинальные формулировки
вопросов, варианты ответов, правильные ответы, язык и последовательность. Не сокращай вопросы, не пропускай
задания и не придумывай отсутствующие ответы. Если обнаружены ошибки или недостаточно информации, отдельно
укажи это в конце, после строки «// ЗАМЕЧАНИЯ:» (каждое замечание — отдельной строкой, начиная с //).
Собери все материалы в один файл, полностью соответствующий шаблону импорта.

Если в присланном файле уже есть метки вида [id:123] — это выгрузка из бота: сохрани их без изменений
у каждого предмета, раздела, урока, теста и вопроса, иначе бот создаст дубли. Исправляй только текст,
варианты и правильные ответы.

Если я прислал выгрузку предмета (в ней уже есть мои разделы и уроки с [id]), новые разделы и уроки не создавай:
впиши вопросы каждого ДЗ под тот урок, к которому они относятся, — между его строками «НАЗВАНИЕ ТЕСТА» и
«КОНЕЦ ТЕСТА». Сверяй по номеру и названию урока, по названию моего теста (например, «ДЗ 5 урок») и по теме
вопросов. Если не можешь понять, к какому уроку относится тест, не угадывай: положи его после строки
«ТЕСТЫ БЕЗ УРОКА:» и напиши об этом в замечаниях. Ответь только содержимым файла, без пояснений до и после.

""" + RULES + """
ЗАПОЛНЕННЫЙ ПРИМЕР:

""" + EXAMPLE

INSTRUCTION = """Массовый импорт и экспорт тестов Smart ENT

КАК ИСПРАВИТЬ ВЕСЬ ПРЕДМЕТ
1. Сайт или мини-приложение: Админка → «📦 Импорт и экспорт тестов» → выберите предмет → «TXT».
   В боте: Админ-панель → «📦 Импорт / экспорт тестов» → «📤 Выгрузить предмет».
2. Отдайте файл ИИ вместе с «Промптом для ИИ» (кнопка «Скопировать промпт»).
3. Загрузите исправленный файл: «Импортировать файл» (в боте «📥 Загрузить файл»),
   режим «Добавить новое и обновить существующее».
4. Проверьте предпросмотр (сколько создастся, обновится, ошибки) и нажмите «Импортировать».
Бот обновит тесты на своих местах по меткам [id:…], без дублей. Результаты учеников сохранятся: если у вопроса
уже есть ответы, а варианты меняются, бот делает новую версию вопроса, старая остаётся при прошлых попытках.

КАК ЗАЛИТЬ ДЗ В УЖЕ ГОТОВЫЕ УРОКИ
1. Выгрузите предмет (TXT). В файле все ваши разделы и уроки с названиями и [id]; у уроков без ДЗ — пустое место.
2. Отдайте ИИ этот файл, свои тесты (Word, PDF, текст) и «Промпт для ИИ». ИИ впишет вопросы под нужные уроки.
3. Загрузите ответ ИИ. В предпросмотре видно, сколько ДЗ создастся и в каких уроках. Пустые места пропускаются.

ЕСЛИ ЕСТЬ ОШИБКИ
«Скачать отчёт об ошибках» — где именно (предмет, раздел, урок, тест, номер вопроса, id) и что не так.
«Экспортировать проблемные задания» — только тесты с ошибками; исправьте их и загрузите — встанут на свои места.

РЕЖИМЫ
• Добавить и обновить — обычный.
• Только добавить — существующее не трогается.
• Только обновить — новое не создаётся.
• Пропускать совпадающие — вопросы с тем же текстом не добавляются повторно.
• Полная замена — вопросы загруженных тестов, которых нет в файле, убираются в архив (с историей).
Новые уроки создаются закрытыми: откройте их в админке обучения, когда добавите конспект.
«↩️ Откатить импорт» возвращает всё как было до загрузки.

""" + RULES
