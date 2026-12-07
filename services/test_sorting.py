"""
«🗂 Навести порядок» в разделах тестов (v118) — на сайте и в мини-приложении, «📂 Разделы каталога».

1. Разложить тесты «📭 Без раздела»: для каждого бот предлагает раздел —
   • тест — ДЗ урока на сайте → раздел по предмету урока («История Казахстана»);
   • у теста записан предмет (конструктор) → раздел с таким названием;
   • в названии теста есть название раздела или предмета → этот раздел;
   • иначе — «выберите сами». Нужного раздела нет — его можно создать прямо в таблице (берётся имя предмета).
2. Объединить разделы: тесты из отмеченных разделов переезжают в один (существующий или новый). Пустые разделы
   по желанию — в корзину (48 часов можно вернуть).
3. Каждое действие записывается (test_sort_log) — «↩️ Отменить последнее» возвращает тесты туда, где они были.
"""
import json
import re
import secrets
from datetime import datetime
from typing import Optional

import database as db

NOISE = ("домашнее задание", "домашняя работа", "видеоурок", "видео урок", "видео-урок", "видео", "дз", "урок",
         "тест", "тесты", "тестирование", "задание", "задания", "практика", "часть", "тема")


def ensure_schema() -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS test_sort_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        batch TEXT NOT NULL,
        test_id INTEGER NOT NULL,
        old_cat INTEGER,
        new_cat INTEGER,
        actor INTEGER,
        at TEXT
    )""")
    db.execute("CREATE INDEX IF NOT EXISTS idx_test_sort_log_batch ON test_sort_log(batch)")


def norm(text: str) -> str:
    """«ДЗ: История Казахстана — 5 урок» → «история казахстана»."""
    s = (text or "").lower().replace("ё", "е")
    s = re.sub(r"[^\w\s]", " ", s)
    s = re.sub(r"\d+", " ", s)
    for w in sorted(NOISE, key=len, reverse=True):
        s = re.sub(rf"(?<!\w){re.escape(w)}(?!\w)", " ", s)
    return " ".join(s.split())


def categories() -> list:
    return [dict(r) for r in db.fetchall(
        "SELECT c.*, (SELECT COUNT(*) FROM tests t WHERE t.category_id=c.id AND COALESCE(t.status,'')<>'system') AS n "
        "FROM test_categories c ORDER BY c.sort_order, c.id")]


def _subjects() -> list:
    try:
        return [dict(r) for r in db.fetchall("SELECT id, title FROM subjects")]
    except Exception:
        return []


def _lesson_subject_row(test_id: int) -> Optional[dict]:
    try:
        return db.fetchone("SELECT s.id, s.title, s.bot_category_id FROM lessons l JOIN sections sec "
                           "ON sec.id=l.section_id JOIN subjects s ON s.id=sec.subject_id WHERE l.test_id=? LIMIT 1",
                           (int(test_id),))
    except Exception:
        return None


def _lesson_subject(test_id: int) -> Optional[str]:
    r = _lesson_subject_row(test_id)
    return (r or {}).get("title")


def _match_category(name: str, cats: list) -> tuple:
    """(раздел, точно ли): точное совпадение после очистки, потом «одно содержит другое» (не точно)."""
    key = norm(name)
    if not key:
        return None, False
    exact = [c for c in cats if norm(c["name"]) == key]
    if exact:
        return max(exact, key=lambda c: c.get("n") or 0), True
    part = [c for c in cats if norm(c["name"]) and (norm(c["name"]) in key or key in norm(c["name"]))]
    if part:
        return max(part, key=lambda c: len(norm(c["name"]))), False
    return None, False


def _in_title(title: str, names: list) -> Optional[str]:
    t = norm(title)
    best = None
    for n in names:
        k = norm(n)
        if len(k) >= 4 and re.search(rf"(?<!\w){re.escape(k)}(?!\w)", t):
            if best is None or len(k) > len(norm(best)):
                best = n
    return best


def uncategorized() -> list:
    return [dict(r) for r in db.fetchall(
        "SELECT t.id, t.title, t.subject, t.category, t.is_private, t.is_paid, "
        "(SELECT COUNT(*) FROM questions q WHERE q.test_id=t.id) AS questions "
        "FROM tests t WHERE t.category_id IS NULL AND COALESCE(t.status,'')<>'system' ORDER BY t.id")]


def suggest() -> list:
    """Для каждого теста без раздела: {test, value ('c:<id>' | 'n:<имя>' | ''), label, reason}."""
    cats = categories()
    subjects = _subjects()
    out = []
    for t in uncategorized():
        value, label, reason, unsure = "", "", "не понял — выберите сами", False
        srow = _lesson_subject_row(t["id"])
        subj = (srow or {}).get("title")
        cand = None
        linked = None
        if srow and srow.get("bot_category_id"):
            linked = next((c for c in cats if c["id"] == srow["bot_category_id"]), None)
        if linked:                       # у предмета уже есть свой раздел в боте — туда
            out.append({"test": t, "value": f"c:{linked['id']}", "label": f"{linked.get('emoji') or '📚'} "
                        f"{linked['name']}", "reason": f"ДЗ урока на сайте, раздел предмета «{subj}»", "unsure": False})
            continue
        if subj:
            cand, why = subj, f"ДЗ урока на сайте, предмет «{subj}»"
        elif (t.get("subject") or "").strip():
            cand, why = t["subject"].strip(), f"в тесте указан предмет «{t['subject'].strip()}»"
        elif (t.get("category") or "").strip():
            cand, why = t["category"].strip(), f"в тесте указан раздел «{t['category'].strip()}»"
        else:
            hit = _in_title(t["title"], [c["name"] for c in cats])
            if hit:
                cand, why = hit, "название раздела есть в названии теста"
            else:
                hit = _in_title(t["title"], [s["title"] for s in subjects])
                if hit:
                    cand, why = hit, f"в названии теста есть предмет «{hit}»"
        if cand:
            c, exact = _match_category(cand, cats)
            if c:
                value, label, reason = f"c:{c['id']}", f"{c.get('emoji') or '📚'} {c['name']}", why
                if not exact and norm(c["name"]) != norm(cand):
                    reason += " · похожее название — проверьте"
                    unsure = True
            else:
                value, label, reason = f"n:{cand[:100]}", f"➕ новый раздел «{cand[:100]}»", why
        out.append({"test": t, "value": value, "label": label, "reason": reason, "unsure": unsure})
    return out


def merge_hints() -> list:
    """Разделы, которые по смыслу одно и то же («ДЗ История Казахстана» и «История Казахстана»)."""
    groups: dict = {}
    for c in categories():
        k = norm(c["name"])
        if k:
            groups.setdefault(k, []).append(c)
    return [g for g in groups.values() if len(g) > 1]


def _target(value: str, actor: int, created: dict) -> Optional[int]:
    """'c:<id>' — существующий раздел; 'n:<имя>' — найти по имени или создать."""
    value = (value or "").strip()
    if value.startswith("c:"):
        try:
            cid = int(value[2:])
        except ValueError:
            return None
        return cid if db.fetchone("SELECT id FROM test_categories WHERE id=?", (cid,)) else None
    if value.startswith("n:"):
        name = value[2:].strip()[:100]
        if not name:
            return None
        if name in created:
            return created[name]
        row = db.fetchone("SELECT id FROM test_categories WHERE name=?", (name,))
        if row:
            created[name] = row["id"]
            return row["id"]
        cid = db.execute("INSERT INTO test_categories (name, emoji, created_by) VALUES (?,?,?)",
                         (name, "📚", actor)).lastrowid
        created[name] = cid
        return cid
    return None


def _now() -> str:
    return datetime.utcnow().isoformat(timespec="seconds")


def apply(actor: int, assignments: list) -> dict:
    """[(test_id, value)] → раздел каждому. Пустое value — пропустить. Возвращает итог и номер действия."""
    ensure_schema()
    batch = "sort-" + secrets.token_hex(4)
    created: dict = {}
    moved = skipped = 0
    with db.transaction() as c:
        for test_id, value in assignments:
            cid = _target(value, actor, created)
            if not cid:
                skipped += 1
                continue
            row = c.execute("SELECT category_id FROM tests WHERE id=?", (int(test_id),)).fetchone()
            if row is None:
                skipped += 1
                continue
            old = row[0]
            if old == cid:
                continue
            c.execute("UPDATE tests SET category_id=? WHERE id=?", (cid, int(test_id)))
            c.execute("INSERT INTO test_sort_log (batch, test_id, old_cat, new_cat, actor, at) VALUES (?,?,?,?,?,?)",
                      (batch, int(test_id), old, cid, actor, _now()))
            moved += 1
            c.execute("UPDATE subjects SET bot_category_id=? WHERE bot_category_id IS NULL AND id IN ("
                      "SELECT sec.subject_id FROM lessons l JOIN sections sec ON sec.id=l.section_id WHERE l.test_id=?)",
                      (cid, int(test_id)))
    _audit(actor, "sort_tests", f"разложено {moved}", {"batch": batch, "created": list(created)})
    return {"batch": batch, "moved": moved, "skipped": skipped, "created": list(created)}


def merge(actor: int, source_ids: list, target_value: str, trash_empty: bool = False) -> dict:
    """Тесты из разделов source_ids → в раздел target. Пустые исходные — в корзину, если просили."""
    ensure_schema()
    created: dict = {}
    target = _target(target_value, actor, created)
    if not target:
        return {"error": "Не выбран раздел, куда объединять."}
    sources = [int(s) for s in source_ids if int(s) != target]
    if not sources:
        return {"error": "Отметьте разделы, которые нужно объединить (кроме того, куда собираем)."}
    batch = "merge-" + secrets.token_hex(4)
    moved = 0
    with db.transaction() as c:
        for sid in sources:
            for r in c.execute("SELECT id FROM tests WHERE category_id=?", (sid,)).fetchall():
                c.execute("UPDATE tests SET category_id=? WHERE id=?", (target, r[0]))
                c.execute("INSERT INTO test_sort_log (batch, test_id, old_cat, new_cat, actor, at) "
                          "VALUES (?,?,?,?,?,?)", (batch, r[0], sid, target, actor, _now()))
                moved += 1
    trashed = []
    if trash_empty:
        from services import trash as tr
        for sid in sources:
            if not db.fetchone("SELECT id FROM tests WHERE category_id=?", (sid,)):
                name = (db.fetchone("SELECT name FROM test_categories WHERE id=?", (sid,)) or {}).get("name")
                if name and tr.trash_category(sid, actor, "site"):
                    trashed.append(name)
    _audit(actor, "merge_categories", f"объединено {len(sources)} разделов, тестов {moved}",
           {"batch": batch, "sources": sources, "target": target, "trashed": trashed})
    return {"batch": batch, "moved": moved, "target": target, "trashed": trashed, "created": list(created)}


def last_batch() -> Optional[dict]:
    """Последнее ещё не отменённое действие (отмена идёт назад по шагам)."""
    ensure_schema()
    r = db.fetchone("SELECT l.batch, MAX(l.at) AS at, COUNT(*) AS n FROM test_sort_log l "
                    "WHERE l.batch NOT LIKE 'undo-%' AND NOT EXISTS (SELECT 1 FROM test_sort_log u "
                    "WHERE u.batch = 'undo-' || l.batch) GROUP BY l.batch ORDER BY MAX(l.id) DESC LIMIT 1")
    return dict(r) if r else None


def undo_last(actor: int) -> dict:
    """Вернуть тесты последнего действия туда, где они были (если с тех пор их не трогали)."""
    b = last_batch()
    if not b:
        return {"restored": 0, "kept": 0}
    restored = kept = missing = 0
    with db.transaction() as c:
        for r in c.execute("SELECT test_id, old_cat, new_cat FROM test_sort_log WHERE batch=? ORDER BY id DESC",
                           (b["batch"],)).fetchall():
            if r[1] is not None and not c.execute("SELECT 1 FROM test_categories WHERE id=?", (r[1],)).fetchone():
                missing += 1            # прежний раздел в корзине — вернуть некуда
                continue
            cur = c.execute("UPDATE tests SET category_id=? WHERE id=? AND category_id IS ?",
                            (r[1], r[0], r[2]))
            if cur.rowcount:
                restored += 1
            else:
                kept += 1
        if not missing:                 # иначе «Отменить» можно нажать ещё раз, вернув раздел из корзины
            c.execute("INSERT INTO test_sort_log (batch, test_id, old_cat, new_cat, actor, at) VALUES (?,?,?,?,?,?)",
                      ("undo-" + b["batch"], 0, None, None, actor, _now()))
    _audit(actor, "undo_sort", f"возвращено {restored}", {"batch": b["batch"], "missing": missing})
    return {"restored": restored, "kept": kept, "missing": missing}


def _audit(actor, action: str, title: str, details: dict) -> None:
    try:
        from services import trash as tr
        tr.audit(actor, "", "site", action, "category", title, None, json.dumps(details, ensure_ascii=False)[:900])
    except Exception:
        pass
