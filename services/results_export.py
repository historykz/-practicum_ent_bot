"""
Экспорт результатов в Excel (v109).

• Один тест: строка — ученик, колонки — темы вопросов (баллы и %), справа итог.
       №  Ученик  Имя  Где  Дата | Тема 1      | Тема 2      | Итого
                                  | баллы  %    | баллы  %    | баллы  %
• Раздел (бот → «📂 Разделы»): колонки — тесты раздела (баллы и %), справа итог и сколько пройдено.

Берётся ПЕРВОЕ прохождение ученика (бот, сайт или тест в чате — что было раньше):
повторные попытки не перекрывают первый честный результат.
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
VIA = {"bot": "бот", "site": "сайт", "miniapp": "мини-приложение", "web": "сайт", "group": "чат"}


def _questions(test_id: int) -> list:
    rows = db.fetchall("SELECT id, topic, score FROM questions WHERE test_id=? ORDER BY COALESCE(order_num, id), id",
                       (int(test_id),))
    return [{"id": r["id"], "topic": (r.get("topic") or "").strip() or NO_TOPIC,
             "score": int(r.get("score") or 1) or 1} for r in rows]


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


def people(test_id: int) -> dict:
    """Первое прохождение каждого ученика: {tg_id: {username, name, where, when, correct: set|None, correct_n}}.
    correct=None — известен только счёт (старый тест в чате)."""
    out: dict = {}

    def _put(tg, rec):
        cur = out.get(tg)
        if cur is None or (rec["when"] or "9") < (cur["when"] or "9"):
            out[tg] = rec

    rows = db.fetchall(
        "SELECT a.id, a.end_time, a.created_at, a.correct_answers, a.via, u.tg_id, u.username, u.first_name, u.last_name "
        "FROM test_attempts a JOIN users u ON u.id=a.user_id "
        "WHERE a.test_id=? AND a.status='finished' AND a.cloned_from_attempt_id IS NULL ORDER BY a.id", (int(test_id),))
    seen = set()
    for r in rows:
        tg = r["tg_id"]
        if tg in seen:
            continue
        seen.add(tg)
        ok = {x["question_id"] for x in db.fetchall(
            "SELECT question_id FROM attempt_answers WHERE attempt_id=? AND is_correct=1", (r["id"],))}
        _put(tg, {"username": r.get("username") or "", "name": _name(r.get("first_name"), r.get("last_name")),
                  "where": VIA.get((r.get("via") or "").lower(), r.get("via") or "бот"),
                  "when": r.get("end_time") or r.get("created_at") or "", "correct": ok,
                  "correct_n": int(r.get("correct_answers") or 0)})
    rows = db.fetchall(
        "SELECT p.group_quiz_id, p.tg_id, p.username, p.full_name, p.correct_answers, gq.finished_at, gq.started_at, "
        "(SELECT COUNT(*) FROM group_quiz_poll_answers x WHERE x.group_quiz_id=gq.id) AS per_q "
        "FROM group_quiz_players p JOIN group_quizzes gq ON gq.id=p.group_quiz_id "
        "WHERE gq.test_id=? AND gq.status='finished' ORDER BY gq.id", (int(test_id),))
    seen = set()
    for r in rows:
        tg = r["tg_id"]
        if tg in seen:
            continue
        seen.add(tg)
        ok = None
        if r.get("per_q"):
            ok = {x["question_id"] for x in db.fetchall(
                "SELECT question_id FROM group_quiz_poll_answers WHERE group_quiz_id=? AND tg_id=? AND is_correct=1",
                (r["group_quiz_id"], tg))}
        _put(tg, {"username": r.get("username") or "", "name": r.get("full_name") or "",
                  "where": "чат", "when": r.get("finished_at") or r.get("started_at") or "", "correct": ok,
                  "correct_n": int(r.get("correct_answers") or 0)})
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


def _pct(part, whole) -> Optional[int]:
    return round(100 * part / whole) if whole else None


def _who(rec: dict) -> tuple:
    """(Ученик, Имя): @username, а если его нет — имя из Telegram."""
    name = rec["name"] or ""
    return (("@" + rec["username"]) if rec["username"] else (name or "—")), name


def _safe_name(s: str) -> str:
    return re.sub(r"[\\/:*?\"<>|\n\r\t]+", " ", s or "").strip()[:60] or "тест"


def test_xlsx(test_id: int) -> Optional[tuple]:
    """(байты xlsx, имя файла, сколько учеников) или None — результатов нет."""
    test = db.fetchone("SELECT id, title FROM tests WHERE id=?", (int(test_id),))
    if not test:
        return None
    qs = _questions(test_id)
    ppl = people(test_id)
    if not ppl or not qs:
        return None
    topics = _topics(qs)
    tmax = {t: sum(q["score"] for q in qs if q["topic"] == t) for t in topics}
    total_max = sum(tmax.values())
    rows = []
    for tg, rec in ppl.items():
        by, total = _score(rec, qs)
        cells = []
        for t in topics:
            if by is None:
                cells += ["—", "—"]
            else:
                cells += [by.get(t, 0), _pct(by.get(t, 0), tmax[t])]
        u, n = _who(rec)
        rows.append((total, [u, n, rec["where"], _local(rec["when"])] + cells + [total, _pct(total, total_max)]))
    rows.sort(key=lambda x: (-x[0], str(x[1][1]).lower()))
    data = [[i] + r for i, (_t, r) in enumerate(rows, 1)]
    groups = [f"{t} (макс {tmax[t]})" for t in topics]
    blob = xlsx_writer.build_grouped(["№", "Ученик", "Имя", "Где проходил", "Дата"], groups, ["баллы", "%"], data,
                                     sheet="Результаты", tail=[f"Итого баллы (макс {total_max})", "Итого %"])
    return blob, f"Результаты — {_safe_name(test['title'])}.xlsx", len(data)


def section_tests(category_id: int) -> list:
    return db.fetchall("SELECT id, title FROM tests WHERE category_id=? AND status!='deleted' "
                       "AND (SELECT COUNT(*) FROM questions WHERE test_id=tests.id) > 0 ORDER BY id", (int(category_id),))


def section_xlsx(category_id: int) -> Optional[tuple]:
    """Весь раздел: колонки — тесты (баллы и %), строки — ученики. None — результатов нет."""
    cat = db.fetchone("SELECT id, name FROM test_categories WHERE id=?", (int(category_id),))
    if not cat:
        return None
    tests = section_tests(category_id)
    cols, everyone = [], {}
    for t in tests:
        qs = _questions(t["id"])
        tmax = sum(q["score"] for q in qs)
        ppl = people(t["id"])
        if not ppl:
            continue
        res = {}
        for tg, rec in ppl.items():
            _by, total = _score(rec, qs)
            res[tg] = total
            cur = everyone.get(tg)
            if cur is None or (not cur["username"] and rec["username"]):
                everyone[tg] = {"username": rec["username"], "name": rec["name"]}
        cols.append({"title": t["title"], "max": tmax, "res": res})
    if not cols:
        return None
    rows = []
    for tg, who in everyone.items():
        cells, got, mx, done = [], 0, 0, 0
        for c in cols:
            if tg in c["res"]:
                v = c["res"][tg]
                cells += [v, _pct(v, c["max"])]
                got += v
                mx += c["max"]
                done += 1
            else:
                cells += ["", ""]
        u, n = _who(who)
        rows.append((got, [u, n] + cells + [got, _pct(got, mx), f"{done} из {len(cols)}"]))
    rows.sort(key=lambda x: (-x[0], str(x[1][1]).lower()))
    data = [[i] + r for i, (_g, r) in enumerate(rows, 1)]
    groups = [f"{(c['title'] or '')[:40]} (макс {c['max']})" for c in cols]
    blob = xlsx_writer.build_grouped(["№", "Ученик", "Имя"], groups, ["баллы", "%"], data, sheet="Раздел",
                                     tail=["Итого баллы", "Итого % (по пройденным)", "Тестов пройдено"])
    return blob, f"Результаты раздела — {_safe_name(cat['name'])}.xlsx", len(data)
