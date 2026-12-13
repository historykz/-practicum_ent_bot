"""
Экспорт результатов в Excel (v109, v110).

• Один тест: строка — ученик, колонки — темы вопросов (баллы и %), справа итог.
       №  Ученик  Имя  Где  Дата  Попыток | Тема 1      | Тема 2      | Итого
                                          | баллы  %    | баллы  %    | баллы  %
• Раздел (бот → «📂 Разделы»): колонки — тесты раздела (баллы и %), справа итог и сколько пройдено.

В каждом файле два листа (v110):
  «Первая попытка» — первое завершённое прохождение ученика (бот, сайт или тест в чате — что было раньше);
  «Лучшая попытка» — лучший результат из всех его прохождений.
Прохождение — это завершённая попытка в боте или на сайте, или тест в чате, где человек
ответил хотя бы на один вопрос. Нажал «Пройти тест» в чате, но не ответил ни на что —
это не прохождение (v109 ставил такому 0 и не видел его настоящий результат).
Тест в чате, прерванный перезапуском бота, тоже идёт в счёт — по отвеченным вопросам
(«чат (прерван)»). Если у ученика нет ни одного завершённого прохождения, но он начинал тест
в боте или на сайте и ответил хотя бы на один вопрос, — строка с отвеченным и пометкой
«не завершён», «Попыток» 0 (раньше такого ученика в файле не было вовсе).
Баллы — сумма «баллов» верно отвеченных вопросов (у вопроса по умолчанию 1).
Групповые тесты в чате до v109 хранили только счёт верных ответов, без вопросов —
у них есть итог, а по темам стоит «—».
"""
import re
from datetime import timedelta
from typing import Optional

import database as db
import utils
from services import xlsx_writer

NO_TOPIC = "Без темы"
VIA = {"bot": "бот", "site": "сайт", "miniapp": "мини-приложение", "web": "сайт", "group": "чат", "link": "сайт (ссылка)"}
FIRST, BEST = "first", "best"
SHEETS = ((FIRST, "Первая попытка"), (BEST, "Лучшая попытка"))


def _questions(test_id: int) -> list:
    rows = db.fetchall("SELECT id, topic, score FROM questions WHERE test_id=? ORDER BY COALESCE(order_num, id), id",
                       (int(test_id),))
    out = []
    for r in rows:
        try:
            sc = int(r.get("score") or 1)
        except (TypeError, ValueError):
            sc = 1
        out.append({"id": r["id"], "topic": (r.get("topic") or "").strip() or NO_TOPIC, "score": sc if sc > 0 else 1})
    return out


def _topics(questions: list) -> list:
    out = []
    for q in questions:
        if q["topic"] not in out:
            out.append(q["topic"])
    return out


def _local(iso) -> str:
    dt = utils.parse_utc_naive(iso) if iso else None
    return (dt + timedelta(hours=5)).strftime("%d.%m.%Y %H:%M") if dt else ""


def _name(first, last=None) -> str:
    return " ".join(x for x in (first or "", last or "") if x).strip()


def _sort_key(when) -> str:
    """Время для сравнения «что раньше»: и «2026-12-05 08:00:00», и «2026-12-05T08:00:00»."""
    return str(when or "9").replace("T", " ")[:19]


def passes(test_id: int) -> dict:
    """Все прохождения теста: {tg_id: [rec, …]}, rec = {username, name, where, when, correct: set|None, correct_n}.
    correct=None — известен только счёт (старый тест в чате)."""
    out: dict = {}
    rows = db.fetchall(
        "SELECT a.id, a.end_time, a.created_at, a.correct_answers, a.via, u.tg_id, u.username, u.first_name, u.last_name "
        "FROM test_attempts a JOIN users u ON u.id=a.user_id "
        "WHERE a.test_id=? AND a.status='finished' AND a.cloned_from_attempt_id IS NULL "
        "AND COALESCE(a.via, '') != 'preview' ORDER BY a.id", (int(test_id),))
    for r in rows:
        ok = {x["question_id"] for x in db.fetchall(
            "SELECT question_id FROM attempt_answers WHERE attempt_id=? AND is_correct=1 AND COALESCE(skipped,0)=0",
            (r["id"],))}
        out.setdefault(r["tg_id"], []).append({
            "username": r.get("username") or "", "name": _name(r.get("first_name"), r.get("last_name")),
            "where": VIA.get((r.get("via") or "").lower(), r.get("via") or "бот"),
            "when": r.get("end_time") or r.get("created_at") or "", "correct": ok,
            "correct_n": int(r.get("correct_answers") or 0)})
    rows = db.fetchall(
        "SELECT p.group_quiz_id, p.tg_id, p.username, p.full_name, p.correct_answers, p.wrong_answers, gq.status, "
        "gq.finished_at, gq.started_at, "
        "(SELECT COUNT(*) FROM group_quiz_poll_answers x WHERE x.group_quiz_id=gq.id) AS per_q "
        "FROM group_quiz_players p JOIN group_quizzes gq ON gq.id=p.group_quiz_id "
        "WHERE gq.test_id=? AND gq.status IN ('finished','cancelled') "
        "AND COALESCE(p.correct_answers,0) + COALESCE(p.wrong_answers,0) > 0 ORDER BY gq.id", (int(test_id),))
    for r in rows:
        tg = r["tg_id"]
        ok = None
        if r.get("per_q"):
            ok = {x["question_id"] for x in db.fetchall(
                "SELECT question_id FROM group_quiz_poll_answers WHERE group_quiz_id=? AND tg_id=? AND is_correct=1",
                (r["group_quiz_id"], tg))}
        out.setdefault(tg, []).append({
            "username": r.get("username") or "", "name": r.get("full_name") or "",
            "where": "чат" if r.get("status") == "finished" else "чат (прерван)",
            "when": r.get("finished_at") or r.get("started_at") or "", "correct": ok,
            "correct_n": int(r.get("correct_answers") or 0)})
    return out


def unfinished(test_id: int) -> dict:
    """Незавершённые попытки (бот или сайт) с хотя бы одним ответом: {tg_id: rec} — последняя по времени."""
    out: dict = {}
    rows = db.fetchall(
        "SELECT a.id, a.start_time, a.created_at, u.tg_id, u.username, u.first_name, u.last_name "
        "FROM test_attempts a JOIN users u ON u.id=a.user_id "
        "WHERE a.test_id=? AND a.status IN ('in_progress','idle','paused','user_paused') "
        "AND a.cloned_from_attempt_id IS NULL AND COALESCE(a.via, '') != 'preview' "
        "AND EXISTS (SELECT 1 FROM attempt_answers x WHERE x.attempt_id=a.id AND COALESCE(x.skipped,0)=0) "
        "ORDER BY a.id", (int(test_id),))
    for r in rows:
        ok = {x["question_id"] for x in db.fetchall(
            "SELECT question_id FROM attempt_answers WHERE attempt_id=? AND is_correct=1 AND COALESCE(skipped,0)=0",
            (r["id"],))}
        out[r["tg_id"]] = {"username": r.get("username") or "", "name": _name(r.get("first_name"), r.get("last_name")),
                           "where": "не завершён", "when": r.get("start_time") or r.get("created_at") or "",
                           "correct": ok, "correct_n": len(ok)}
    return out


def _score(rec: dict, questions: list) -> tuple:
    """(баллы по темам {тема: баллы} или None, итог баллов)."""
    if rec["correct"] is None:
        return None, rec["correct_n"]                     # старый тест в чате: 1 верный = 1 балл
    by = {}
    for q in questions:
        if q["id"] in rec["correct"]:
            by[q["topic"]] = by.get(q["topic"], 0) + q["score"]
    return by, sum(by.values())


def pick(recs: list, questions: list, mode: str = FIRST) -> dict:
    """Какое прохождение показать: первое по времени или лучшее по баллам (при равных — более раннее)."""
    if mode == BEST:
        return min(recs, key=lambda r: (-_score(r, questions)[1], _sort_key(r["when"])))
    return min(recs, key=lambda r: _sort_key(r["when"]))


def people(test_id: int, mode: str = FIRST) -> dict:
    """Одно прохождение на ученика: {tg_id: rec} (+ rec["tries"] — сколько всего прохождений)."""
    qs = _questions(test_id)
    out = {}
    for tg, recs in passes(test_id).items():
        rec = dict(pick(recs, qs, mode))
        rec["tries"] = len(recs)
        if not rec["username"]:                           # имя возьмём из любого прохождения, где оно есть
            rec["username"] = next((r["username"] for r in recs if r["username"]), "")
        out[tg] = rec
    for tg, rec in unfinished(test_id).items():           # начинал, но ни разу не закончил
        if tg not in out:
            out[tg] = dict(rec, tries=0)
    return out


def _pct(part, whole) -> Optional[int]:
    return round(100 * part / whole) if whole else None


def _who(rec: dict) -> tuple:
    """(Ученик, Имя): @username, а если его нет — имя из Telegram."""
    name = rec["name"] or ""
    return (("@" + rec["username"]) if rec["username"] else (name or "—")), name


def _tg_cell(tg):
    """v122: Telegram ID ученика в Excel. Аккаунт только с сайта (без Telegram) — прочерк."""
    try:
        v = int(tg or 0)
    except (TypeError, ValueError):
        return "—"
    return v if v > 0 else "—"


def _safe_name(s: str) -> str:
    return re.sub(r"[\\/:*?\"<>|\n\r\t]+", " ", s or "").strip()[:60] or "тест"


def _test_rows(test_id: int, qs: list, mode: str) -> list:
    topics = _topics(qs)
    tmax = {t: sum(q["score"] for q in qs if q["topic"] == t) for t in topics}
    total_max = sum(tmax.values())
    rows = []
    for tg, rec in people(test_id, mode).items():
        by, total = _score(rec, qs)
        cells = []
        for t in topics:
            if by is None:
                cells += ["—", "—"]
            else:
                cells += [by.get(t, 0), _pct(by.get(t, 0), tmax[t])]
        u, n = _who(rec)
        rows.append((total, [u, n, _tg_cell(tg), rec["where"], _local(rec["when"]), rec["tries"]] + cells
                     + [total, _pct(total, total_max)]))
    rows.sort(key=lambda x: (-x[0], str(x[1][1]).lower()))
    return [[i] + r for i, (_t, r) in enumerate(rows, 1)]


def test_xlsx(test_id: int) -> Optional[tuple]:
    """(байты xlsx, имя файла, сколько учеников) или None — результатов нет."""
    test = db.fetchone("SELECT id, title FROM tests WHERE id=?", (int(test_id),))
    if not test:
        return None
    qs = _questions(test_id)
    if not qs:
        return None
    topics = _topics(qs)
    tmax = {t: sum(q["score"] for q in qs if q["topic"] == t) for t in topics}
    total_max = sum(tmax.values())
    groups = [f"{t} (макс {tmax[t]})" for t in topics]
    sheets, n = [], 0
    for mode, title in SHEETS:
        data = _test_rows(test_id, qs, mode)
        n = len(data)
        sheets.append({"name": title, "fixed": ["№", "Ученик", "Имя", "Telegram ID", "Где проходил", "Дата", "Попыток"],
                       "groups": groups, "sub": ["баллы", "%"], "rows": data,
                       "tail": [f"Итого баллы (макс {total_max})", "Итого %"]})
    if not n:
        return None
    blob = xlsx_writer.build_grouped_book(sheets)
    return blob, f"Результаты — {_safe_name(test['title'])}.xlsx", n


def section_tests(category_id: int) -> list:
    return db.fetchall("SELECT id, title FROM tests WHERE category_id=? AND status!='deleted' "
                       "AND (SELECT COUNT(*) FROM questions WHERE test_id=tests.id) > 0 ORDER BY id", (int(category_id),))


def _section_rows(tests: list, mode: str) -> tuple:
    cols, everyone = [], {}
    for t in tests:
        qs = _questions(t["id"])
        tmax = sum(q["score"] for q in qs)
        ppl = people(t["id"], mode)
        if not ppl:
            continue
        res = {}
        for tg, rec in ppl.items():
            _by, total = _score(rec, qs)
            res[tg] = (total, rec.get("tries", 1) == 0)       # (баллы, не завершён)
            cur = everyone.get(tg)
            if cur is None or (not cur["username"] and rec["username"]):
                everyone[tg] = {"username": rec["username"], "name": rec["name"] or (cur or {}).get("name", "")}
        cols.append({"title": t["title"], "max": tmax, "res": res})
    rows = []
    for tg, who in everyone.items():
        cells, got, mx, done = [], 0, 0, 0
        for c in cols:
            if tg in c["res"] and c["res"][tg][1]:
                cells += [f"не завершён: {c['res'][tg][0]}", ""]   # начинал, не закончил: в итог не идёт
            elif tg in c["res"]:
                v = c["res"][tg][0]
                cells += [v, _pct(v, c["max"])]
                got += v
                mx += c["max"]
                done += 1
            else:
                cells += ["нет", ""]
        u, n = _who(who)
        rows.append((got, [u, n, _tg_cell(tg)] + cells + [got, _pct(got, mx), f"{done} из {len(cols)}"]))
    rows.sort(key=lambda x: (-x[0], str(x[1][1]).lower()))
    return cols, [[i] + r for i, (_g, r) in enumerate(rows, 1)]


def section_xlsx(category_id: int) -> Optional[tuple]:
    """Весь раздел: колонки — тесты (баллы и %), строки — ученики. None — результатов нет.
    «нет» в клетке — ученик этот тест не проходил (не путать с 0 баллов);
    «не завершён: N» — начинал, ответил верно на N, но не закончил (в итог не идёт)."""
    cat = db.fetchone("SELECT id, name FROM test_categories WHERE id=?", (int(category_id),))
    if not cat:
        return None
    tests = section_tests(category_id)
    sheets, n = [], 0
    for mode, title in SHEETS:
        cols, data = _section_rows(tests, mode)
        if not cols:
            return None
        n = len(data)
        sheets.append({"name": title, "fixed": ["№", "Ученик", "Имя", "Telegram ID"],
                       "groups": [f"{(c['title'] or '')[:40]} (макс {c['max']})" for c in cols],
                       "sub": ["баллы", "%"], "rows": data,
                       "tail": ["Итого баллы", "Итого % (по пройденным)", "Тестов пройдено"]})
    blob = xlsx_writer.build_grouped_book(sheets)
    return blob, f"Результаты раздела — {_safe_name(cat['name'])}.xlsx", n


# ===================== итоги теста в чате — файлом в тот же чат (v110) =====================

def chat_file_enabled(test: Optional[dict]) -> bool:
    """Слать ли Excel с итогами в чат после ТОП-20: включается у раздела теста, по умолчанию выключено."""
    cat = (test or {}).get("category_id")
    if not cat:
        return False
    row = db.fetchone("SELECT chat_results_xlsx FROM test_categories WHERE id=?", (int(cat),))
    return bool(row and row.get("chat_results_xlsx"))


def _clock(iso) -> str:
    dt = utils.parse_utc_naive(iso) if iso else None
    return (dt + timedelta(hours=5)).strftime("%H:%M:%S") if dt else ""


def chat_quiz_xlsx(gq_id: int) -> Optional[tuple]:
    """Все участники одного теста в чате — тот же порядок, что в ТОП-20 (больше верных, при равенстве
    быстрее). Колонки: №, Ученик, Имя, Telegram ID (v122), Баллы (из N), Время (сек), Во сколько, Где проходил, Итог %.
    (байты, имя файла, сколько участников) или None — никто не ответил."""
    gq = db.fetchone("SELECT * FROM group_quizzes WHERE id=?", (int(gq_id),))
    if not gq:
        return None
    test = db.fetchone("SELECT id, title FROM tests WHERE id=?", (gq["test_id"],)) or {}
    qcount = db.fetchone("SELECT COUNT(*) AS c FROM questions WHERE test_id=?", (gq["test_id"],))["c"]
    players = db.fetchall(
        "SELECT * FROM group_quiz_players WHERE group_quiz_id=? "
        "AND COALESCE(correct_answers,0) + COALESCE(wrong_answers,0) > 0 "
        "ORDER BY correct_answers DESC, total_time_seconds ASC", (int(gq_id),))
    if not players:
        return None
    last = {r["tg_id"]: r["t"] for r in db.fetchall(
        "SELECT tg_id, MAX(answered_at) AS t FROM group_quiz_poll_answers WHERE group_quiz_id=? GROUP BY tg_id",
        (int(gq_id),))}
    chat = db.fetchone("SELECT title FROM known_groups WHERE chat_id=?", (gq["chat_id"],))
    where = f"чат «{chat['title']}»" if chat and chat.get("title") else "чат"
    when_end = gq.get("finished_at") or gq.get("started_at")
    rows = []
    for i, p in enumerate(players, 1):
        who, name = _who({"username": p.get("username") or "", "name": p.get("full_name") or ""})
        correct = int(p.get("correct_answers") or 0)
        rows.append([i, who, name, _tg_cell(p.get("tg_id")), correct, int(p.get("total_time_seconds") or 0),
                     _clock(last.get(p["tg_id"]) or when_end), where, _pct(correct, qcount) or 0])
    headers = ["№", "Ученик", "Имя", "Telegram ID", f"Баллы (из {qcount})", "Время, сек", "Во сколько", "Где проходил",
               "Итог %"]
    blob = xlsx_writer.build(headers, rows, sheet="Итоги")
    day = _local(when_end)[:10]
    return blob, f"Итоги — {_safe_name(test.get('title') or 'тест')} — {day}.xlsx", len(rows)
