"""v123: «👤 Найти ученика по ID» — карточка ученика для админа.

Где: «💾 Резервная копия» → «👤 Найти ученика по ID» (рядом с «🔍 Найти вопрос по номеру»), или команда
/user <ID>. Принимает Telegram ID, @username, ссылку t.me/…, tg://user?id=…, номер в базе «#12»,
телефон «+7…», а ещё можно переслать боту сообщение ученика.

Карточка: юзернейм (или ссылка на профиль, если юзернейма нет), Telegram ID, телефон, когда пришёл и
когда был последний раз, Premium, состояние лички с ботом, итоги (тесты в личке и на сайте, по ссылке
и каналу, в чатах, дуэли, ежедневные, live-игры, интерактивы, уроки) и последние 10 прохождений.
Вся история целиком — Excel кнопкой «📥 Вся история в Excel».

Только чтение базы, ничего не меняет.
"""
import json
import re
from datetime import timedelta
from typing import Optional

import database as db
import utils

VIA = {"bot": "бот", "site": "сайт", "miniapp": "мини-приложение", "web": "сайт", "group": "чат",
       "link": "сайт (ссылка)"}
BOT_STATUS = {"ok": "личка с ботом работает", "blocked": "заблокировал бота", "deactivated": "аккаунт Telegram удалён",
              "not_started": "не запускал бота в личке"}
LAST_N = 10
ORDER_RU = {"pending": "ждёт проверки", "approving": "одобряется", "approved": "одобрена", "rejected": "отклонена",
            "cancelled": "отменена"}


# ───────────────────────── поиск ─────────────────────────

def _row(sql: str, params: tuple) -> Optional[dict]:
    r = db.fetchone(sql, params)
    return dict(r) if r else None


def find(query: str) -> Optional[dict]:
    """Ученик по тексту админа. None — не нашли."""
    q = (query or "").strip()
    if not q:
        return None
    m = re.search(r"tg://user\?id=(-?\d+)", q)
    if m:
        return _row("SELECT * FROM users WHERE tg_id=?", (int(m.group(1)),))
    m = re.match(r"^(?:https?://)?(?:www\.)?(?:t|telegram)\.me/@?([A-Za-z0-9_]{3,64})/?$", q)
    if m:
        q = "@" + m.group(1)
    if q.startswith("#") and q[1:].strip().isdigit():
        return _row("SELECT * FROM users WHERE id=?", (int(q[1:].strip()),))
    if q.startswith("+"):
        digits = re.sub(r"\D", "", q)
        if len(digits) >= 10:
            for r in db.fetchall("SELECT * FROM users WHERE phone IS NOT NULL AND phone != ''"):
                if re.sub(r"\D", "", r["phone"] or "")[-10:] == digits[-10:]:
                    return dict(r)
        return None
    if re.fullmatch(r"-?\d+", q):
        return _row("SELECT * FROM users WHERE tg_id=?", (int(q),))
    uname = q[1:] if q.startswith("@") else q
    if re.fullmatch(r"[A-Za-z0-9_]{3,64}", uname):
        u = _row("SELECT * FROM users WHERE username=? COLLATE NOCASE", (uname,))
        if u:
            return u
        # учебный аккаунт сайта — по логину
        return _row("SELECT * FROM users WHERE study_login=? COLLATE NOCASE", (uname,))
    return None


# ───────────────────────── время и подписи ─────────────────────────

def _dt(iso):
    try:
        return utils.parse_utc_naive(iso) if iso else None
    except Exception:
        return None


def local(iso, fmt="%d.%m.%Y %H:%M") -> str:
    d = _dt(iso)
    return (d + timedelta(hours=5)).strftime(fmt) if d else ""


def _sort(iso) -> str:
    return str(iso or "").replace("T", " ")[:19]


def _num(v):
    """4.0 → 4, 4.5 → 4.5 (баллы и проценты без лишнего «.0»)."""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return v
    return int(f) if f == int(f) else round(f, 1)


def _pct(part, whole) -> Optional[int]:
    try:
        return round(100 * float(part) / float(whole)) if whole else None
    except (TypeError, ValueError):
        return None


def display_name(u: dict) -> str:
    return " ".join(x for x in ((u.get("first_name") or "").strip(), (u.get("last_name") or "").strip()) if x) \
        or "Без имени"


def telegram_link(u: dict) -> str:
    """https://t.me/<юзернейм>, а без юзернейма — tg://user?id=… (открывает профиль в Telegram)."""
    if u.get("username"):
        return f"https://t.me/{u['username']}"
    tg = int(u.get("tg_id") or 0)
    return f"tg://user?id={tg}" if tg > 0 else ""


# ───────────────────────── история ─────────────────────────

def _attempts(u: dict) -> list:
    """Тесты в личке, на сайте, по ссылке и через канал (test_attempts)."""
    try:
        from services import favorites
        fav = favorites.system_test_id()
    except Exception:
        fav = None
    rows = db.fetchall(
        "SELECT a.id, a.test_id, a.status, a.via, a.access_id, a.start_time, a.end_time, a.created_at, "
        "a.correct_answers, a.wrong_answers, a.skipped_answers, a.question_order, a.end_reason, a.ct_score, a.ct_max, "
        "t.title, ta.kind AS acc_kind, ta.channel_title "
        "FROM test_attempts a LEFT JOIN tests t ON t.id=a.test_id LEFT JOIN test_access ta ON ta.id=a.access_id "
        "WHERE a.user_id=? AND a.cloned_from_attempt_id IS NULL AND COALESCE(a.via,'') != 'preview' "
        "ORDER BY a.id", (u["id"],))
    out = []
    for r in rows:
        try:
            total = len(json.loads(r.get("question_order") or "[]"))
        except (ValueError, TypeError):
            total = 0
        ok, bad, skip = (int(r.get(k) or 0) for k in ("correct_answers", "wrong_answers", "skipped_answers"))
        total = total or (ok + bad + skip)
        where = VIA.get((r.get("via") or "").lower(), r.get("via") or "бот")
        if r.get("access_id"):
            where = ("канал «" + (r.get("channel_title") or "") + "»") if r.get("acc_kind") == "channel" \
                and r.get("channel_title") else "по ссылке"
        st = r.get("status") or ""
        status = {"finished": "завершён", "aborted": "прерван", "in_progress": "не закончен",
                  "paused": "на паузе", "user_paused": "на паузе", "idle": "не начат"}.get(st, st or "—")
        if st == "finished" and r.get("end_reason") in ("time", "closed", "left", "closed_admin"):
            status = {"time": "время истекло", "closed": "доступ закрыт", "left": "вышел из канала",
                      "closed_admin": "закрыт админом"}[r["end_reason"]]
        score, mx = ok, total
        if r.get("ct_max"):
            score, mx = _num(r.get("ct_score") or 0), _num(r["ct_max"])
        title = r.get("title") or f"тест #{r['test_id']}"
        if fav and r["test_id"] == fav:
            title = "⭐ Повтор избранных вопросов"
        out.append({"kind": "тест", "when": r.get("end_time") or r.get("start_time") or r.get("created_at"),
                    "start": r.get("start_time") or r.get("created_at"), "title": title, "where": where,
                    "correct": ok, "wrong": bad, "skipped": skip, "total": total, "score": score, "max": mx,
                    "pct": _pct(score, mx), "status": status, "finished": st == "finished",
                    "test_id": r["test_id"], "ref": f"попытка #{r['id']}"})
    return out


def _chat_quizzes(u: dict) -> list:
    tg = int(u.get("tg_id") or 0)
    if not tg:
        return []
    rows = db.fetchall(
        "SELECT p.correct_answers, p.wrong_answers, p.skipped_answers, p.total_time_seconds, p.joined_at, "
        "g.id AS gq, g.chat_id, g.test_id, g.status, g.started_at, g.finished_at, t.title, kg.title AS chat_title, "
        "(SELECT COUNT(*) FROM questions q WHERE q.test_id=g.test_id) AS qn "
        "FROM group_quiz_players p JOIN group_quizzes g ON g.id=p.group_quiz_id "
        "LEFT JOIN tests t ON t.id=g.test_id LEFT JOIN known_groups kg ON kg.chat_id=g.chat_id "
        "WHERE p.tg_id=? ORDER BY g.id", (tg,))
    out = []
    for r in rows:
        ok, bad, skip = (int(r.get(k) or 0) for k in ("correct_answers", "wrong_answers", "skipped_answers"))
        total = int(r.get("qn") or 0) or (ok + bad + skip)
        st = r.get("status") or ""
        out.append({"kind": "чат", "when": r.get("finished_at") or r.get("started_at") or r.get("joined_at"),
                    "start": r.get("started_at") or r.get("joined_at"),
                    "title": r.get("title") or f"тест #{r['test_id']}",
                    "where": "чат «" + (r.get("chat_title") or str(r.get("chat_id"))) + "»",
                    "correct": ok, "wrong": bad, "skipped": skip, "total": total, "score": ok, "max": total,
                    "pct": _pct(ok, total),
                    "status": {"finished": "завершён", "cancelled": "остановлен"}.get(st, "идёт" if st else "—"),
                    "finished": st == "finished", "test_id": r["test_id"],
                    "seconds": int(r.get("total_time_seconds") or 0), "ref": f"тест в чате #{r['gq']}"})
    return out


def _duels(u: dict) -> list:
    rows = db.fetchall(
        "SELECT d.*, u1.first_name AS n1, u1.username AS un1, u2.first_name AS n2, u2.username AS un2 "
        "FROM duels d LEFT JOIN users u1 ON u1.id=d.player1_id LEFT JOIN users u2 ON u2.id=d.player2_id "
        "WHERE d.player1_id=? OR d.player2_id=? ORDER BY d.id", (u["id"], u["id"]))
    out = []
    for r in rows:
        me1 = r["player1_id"] == u["id"]
        mine, theirs = (r.get("score1"), r.get("score2")) if me1 else (r.get("score2"), r.get("score1"))
        opp_un, opp_n = (r.get("un2"), r.get("n2")) if me1 else (r.get("un1"), r.get("n1"))
        opp = ("@" + opp_un) if opp_un else (opp_n or "соперник")
        st = r.get("status") or ""
        if st == "finished":
            res = "победа" if r.get("winner_id") == u["id"] else ("ничья" if not r.get("winner_id") else "поражение")
        else:
            res = {"active": "идёт", "cancelled": "отменена"}.get(st, st or "—")
        out.append({"kind": "дуэль", "when": r.get("finished_at") or r.get("started_at") or r.get("created_at"),
                    "start": r.get("started_at") or r.get("created_at"), "title": f"Дуэль с {opp}",
                    "where": "бот", "score": mine or 0, "max": None, "opp_score": theirs or 0,
                    "pct": None, "status": res, "finished": st == "finished", "win": res == "победа",
                    "ref": f"дуэль #{r['id']}"})
    return out


def _simple(sql: str, params: tuple) -> list:
    try:
        return [dict(r) for r in db.fetchall(sql, params)]
    except Exception:
        return []


def history(u: dict) -> dict:
    """Всё, что известно об ученике. Списки — по времени (старые первыми)."""
    tg = int(u.get("tg_id") or 0)
    h = {"attempts": _attempts(u), "chats": _chat_quizzes(u), "duels": _duels(u)}
    h["daily"] = _simple("SELECT task_date, correct_answers, wrong_answers, skipped_answers, percentage, completed_at "
                         "FROM daily_results WHERE user_id=? ORDER BY id", (u["id"],))
    h["live"] = _simple("SELECT p.score, p.correct, p.joined_at, r.code, t.title FROM live_players p "
                        "JOIN live_rooms r ON r.id=p.room_id LEFT JOIN tests t ON t.id=r.test_id "
                        "WHERE p.tg_id=? ORDER BY p.id", (tg,)) if tg else []
    h["interactive"] = _simple("SELECT r.score, r.max_score, r.percent, r.created_at, r.task_id "
                               "FROM interactive_results r WHERE r.user_id=? ORDER BY r.id", (u["id"],))
    h["premium"] = _simple("SELECT source, days, amount, currency, comment, expires_at, created_at "
                           "FROM premium_grants WHERE user_id=? OR (tg_id=? AND ?>0) ORDER BY id", (u["id"], tg, tg))
    h["orders"] = _simple("SELECT o.id, o.amount, o.access_days, o.status, o.created_at, o.decided_at, "
                          "s.title AS subject FROM store_orders o LEFT JOIN subjects s ON s.id=o.subject_id "
                          "WHERE o.user_tg_id=? ORDER BY o.id", (tg,)) if tg else []
    h["appeals"] = _simple("SELECT COUNT(*) AS c FROM appeals WHERE user_tg_id=?", (tg,))[0]["c"] if tg else 0
    h["sessions"] = _simple("SELECT COUNT(*) AS c, MAX(last_seen_at) AS last FROM user_sessions "
                            "WHERE user_tg=? AND ended_at IS NULL", (tg,))
    h["lessons"] = None
    if tg > 0:
        try:
            from services import gamification as gm
            card = gm.admin_user_card(tg) or {}
            if card.get("lessons_total"):
                h["lessons"] = {"done": card["lessons_done"], "total": card["lessons_total"],
                                "pct": card["percent"], "points": card.get("total_points") or 0,
                                "subjects": card.get("subjects_count") or 0}
        except Exception:
            pass
    feed = h["attempts"] + h["chats"] + h["duels"]
    feed.sort(key=lambda x: _sort(x.get("when")))
    h["feed"] = feed
    return h


# ───────────────────────── карточка ─────────────────────────

def _avg(items: list) -> Optional[int]:
    vals = [x["pct"] for x in items if x.get("finished") and x.get("pct") is not None]
    return round(sum(vals) / len(vals)) if vals else None


def _result(x: dict) -> str:
    if x["kind"] == "дуэль":
        return f"{x['score']}:{x['opp_score']} · {x['status']}"
    s = f"{x['score']}/{x['max']}" if x.get("max") else f"{x['score']}"
    if x.get("pct") is not None:
        s += f" ({x['pct']}%)"
    if not x.get("finished"):
        s += f" · {x['status']}"
    elif x["status"] not in ("завершён",):
        s += f" · {x['status']}"
    return s


def card_text(u: dict, h: dict) -> str:
    esc = utils.escape_html
    tg = int(u.get("tg_id") or 0)
    name = display_name(u)
    lines = [f"👤 <b>{esc(name)}</b>"]
    if u.get("username"):
        lines.append(f"Telegram: @{esc(u['username'])} · https://t.me/{esc(u['username'])}")
    elif tg > 0:
        lines.append(f"Telegram: юзернейма нет · <a href=\"tg://user?id={tg}\">открыть профиль {esc(name)}</a>")
    else:
        lines.append("Telegram: не привязан (вход только на сайте)")
    lines.append(f"Telegram ID: <code>{tg}</code> · в базе <code>#{u['id']}</code>" if tg > 0
                 else f"В базе <code>#{u['id']}</code>")
    if u.get("study_account") or u.get("study_login"):
        lines.append(f"🎓 Учебный аккаунт: логин <code>{esc(u.get('study_login') or '—')}</code>")
    if u.get("phone"):
        lines.append(f"📱 Телефон: {esc(u['phone'])}")
    if u.get("city") or u.get("school"):
        lines.append("🏫 " + esc(", ".join(x for x in (u.get("city"), u.get("school")) if x)))
    came = local(u.get("created_at"), "%d.%m.%Y")
    # последнее действие самого ученика (не правка профиля админом)
    last = max((_sort(x) for x in (u.get("last_activity_at"), u.get("last_test_activity_at"),
                                   (h.get("feed") or [{}])[-1].get("when")) if x), default="")
    lines.append(f"🗓 Впервые: {came or '—'} · последняя активность: {local(last) or '—'}")
    # Premium
    try:
        prem = utils.is_premium(u["id"])
        info = utils.get_premium_info(u["id"]) or {}
    except Exception:
        prem, info = False, {}
    if prem:
        until = info.get("expires_at")
        lines.append("⭐ Premium: " + (f"до {local(until, '%d.%m.%Y')}" if until else "бессрочно"))
    else:
        lines.append("⭐ Premium: нет" + (f" (был до {local(info.get('expires_at'), '%d.%m.%Y')})"
                                         if info.get("expires_at") else ""))
    if tg > 0:
        bs = BOT_STATUS.get(u.get("bot_status") or "", "")
        if not bs:
            bs = "личка с ботом работает" if u.get("pm_started_at") else "не известно, писал ли боту в личку"
        lines.append(f"🤖 {bs}")
    if u.get("is_blocked"):
        lines.append("⛔ Заблокирован в боте")
    if u.get("banned_until") and _sort(u["banned_until"]) > _sort(utils.now_iso()):
        lines.append(f"⛔ Бан до {local(u['banned_until'])}")
    ses = (h.get("sessions") or [{}])[0]
    if ses.get("c"):
        lines.append(f"💻 Входов на сайт сейчас: {ses['c']} (последний раз {local(ses.get('last')) or '—'})")

    # итоги
    at, ch, du = h["attempts"], h["chats"], h["duels"]
    lines += ["", "📊 <b>Итого</b>"]
    fin = [x for x in at if x["finished"]]
    avg = _avg(at)
    lines.append(f"• Тесты в личке и на сайте: попыток {len(at)}, завершено {len(fin)}"
                 + (f", средний результат {avg}%" if avg is not None else ""))
    by_link = [x for x in at if x["where"].startswith(("канал", "по ссылке"))]
    if by_link:
        lines.append(f"   из них по ссылке и через канал: {len(by_link)}")
    avg = _avg(ch)
    lines.append(f"• Тесты в чатах: {len(ch)}" + (f", средний результат {avg}%" if avg is not None else ""))
    if du:
        wins = sum(1 for x in du if x.get("win"))
        lines.append(f"• Дуэли: {len(du)}, побед {wins}")
    if h["daily"]:
        lines.append(f"• Ежедневные задания: {len(h['daily'])}")
    if h["live"]:
        lines.append(f"• Live-игры: {len(h['live'])}")
    if h["interactive"]:
        vals = [float(x["percent"]) for x in h["interactive"] if x.get("percent") is not None]
        lines.append(f"• Интерактивы: {len(h['interactive'])}"
                     + (f", средний результат {round(sum(vals) / len(vals))}%" if vals else ""))
    if h.get("lessons"):
        ls = h["lessons"]
        lines.append(f"• Уроки: {ls['done']} из {ls['total']} ({ls['pct']}%), предметов {ls['subjects']}")
    if h["premium"]:
        lines.append(f"• Выдачи Premium: {len(h['premium'])}")
    if h["orders"]:
        ok_o = sum(1 for o in h["orders"] if (o.get("status") or "") == "approved")
        lines.append(f"• Заявки на витрине: {len(h['orders'])}" + (f", одобрено {ok_o}" if ok_o else ""))
    if h["appeals"]:
        lines.append(f"• Жалобы на вопросы: {h['appeals']}")

    feed = h["feed"]
    if feed:
        lines += ["", f"🧾 <b>Последние {min(LAST_N, len(feed))} из {len(feed)}</b>"]
        for x in reversed(feed[-LAST_N:]):
            lines.append(f"{local(x.get('when'), '%d.%m %H:%M') or '—'} · {esc(str(x['title'])[:40])} · "
                         f"{esc(x['where'][:30])} · {esc(_result(x))}")
    else:
        lines += ["", "🧾 Тестов ещё не проходил."]
    if len(feed) > LAST_N or h["daily"] or h["live"] or h["interactive"] or h["premium"] or h["orders"]:
        lines.append("\nВся история — кнопка «📥 Вся история в Excel».")
    text = "\n".join(lines)
    if len(text) > 4000:                                   # лимит Telegram 4096
        text = text[:3990].rsplit("\n", 1)[0] + "\n…"
    return text


# ───────────────────────── Excel ─────────────────────────

def history_xlsx(u: dict, h: Optional[dict] = None) -> tuple:
    """(байты, имя файла): листы «Сводка», «Тесты», «Тесты в чатах», «Дуэли», «Прочее»."""
    from services import xlsx_writer
    h = h or history(u)
    tg = int(u.get("tg_id") or 0)
    summary = [["Имя", display_name(u)], ["Юзернейм", ("@" + u["username"]) if u.get("username") else "—"],
               ["Telegram ID", tg if tg > 0 else "—"], ["Ссылка", telegram_link(u) or "—"],
               ["Номер в базе", u["id"]], ["Телефон", u.get("phone") or "—"],
               ["Учебный логин", u.get("study_login") or "—"],
               ["Впервые", local(u.get("created_at"))], ["Последняя активность", local(u.get("last_activity_at"))],
               ["Тестов (личка, сайт, ссылка, канал)", len(h["attempts"])], ["Тестов в чатах", len(h["chats"])],
               ["Дуэлей", len(h["duels"])], ["Ежедневных заданий", len(h["daily"])], ["Live-игр", len(h["live"])],
               ["Интерактивов", len(h["interactive"])]]
    if h.get("lessons"):
        ls = h["lessons"]
        summary.append(["Уроки", f"{ls['done']} из {ls['total']} ({ls['pct']}%)"])
    tests = [[i, local(x["start"]), local(x["when"]) if x["finished"] else "", x["title"], x["where"],
              x["correct"], x["wrong"], x["skipped"], x["total"], x["score"], x["max"],
              x["pct"] if x["pct"] is not None else "", x["status"], x["ref"]]
             for i, x in enumerate(h["attempts"], 1)]
    chats = [[i, local(x["start"]), x["title"], x["where"], x["correct"], x["wrong"], x["skipped"], x["total"],
              x["pct"] if x["pct"] is not None else "", x.get("seconds") or "", x["status"], x["ref"]]
             for i, x in enumerate(h["chats"], 1)]
    duels = [[i, local(x["when"]), x["title"], x["score"], x["opp_score"], x["status"], x["ref"]]
             for i, x in enumerate(h["duels"], 1)]
    other = []
    for d in h["daily"]:
        other.append(["Ежедневное задание", d.get("task_date") or "", f"{d.get('correct_answers') or 0} верно, "
                      f"{d.get('wrong_answers') or 0} неверно", d.get("percentage") if d.get("percentage") is not None
                      else "", local(d.get("completed_at"))])
        other[-1][3] = _num(other[-1][3]) if other[-1][3] != "" else ""
    for d in h["live"]:
        other.append(["Live-игра", d.get("title") or d.get("code") or "", f"{d.get('correct') or 0} верно",
                      d.get("score") or 0, local(d.get("joined_at"))])
    for d in h["interactive"]:
        other.append(["Интерактив", f"задание #{d.get('task_id')}",
                      f"{_num(d.get('score') or 0)} из {_num(d.get('max_score') or 0)}",
                      _num(d["percent"]) if d.get("percent") is not None else "", local(d.get("created_at"))])
    for d in h["premium"]:
        other.append(["Premium", d.get("source") or "", (f"{d.get('days')} дн." if d.get("days") else "")
                      + (f", {d.get('amount')} {d.get('currency') or ''}" if d.get("amount") else ""),
                      ("до " + local(d.get("expires_at"), "%d.%m.%Y")) if d.get("expires_at") else "",
                      local(d.get("created_at"))])
    for d in h["orders"]:
        other.append(["Заявка на витрине", d.get("subject") or f"#{d.get('id')}",
                      f"{d.get('amount') or 0} ₸, {d.get('access_days') or 0} дн.",
                      ORDER_RU.get(d.get("status") or "", d.get("status") or ""),
                      local(d.get("created_at"))])
    sheets = [("Сводка", ["Что", "Значение"], summary),
              ("Тесты", ["№", "Начало", "Конец", "Тест", "Где", "Верно", "Неверно", "Пропущено", "Вопросов",
                         "Баллы", "Макс", "%", "Статус", "Номер"], tests),
              ("Тесты в чатах", ["№", "Когда", "Тест", "Чат", "Верно", "Неверно", "Пропущено", "Вопросов", "%",
                                 "Время, сек", "Статус", "Номер"], chats),
              ("Дуэли", ["№", "Когда", "Дуэль", "Мои баллы", "Баллы соперника", "Итог", "Номер"], duels),
              ("Прочее", ["Что", "Название", "Результат", "%/срок/статус", "Когда"], other)]
    blob = xlsx_writer.build_book(sheets)
    who = u.get("username") or (str(tg) if tg > 0 else f"id{u['id']}")
    return blob, f"История — {re.sub(r'[^0-9A-Za-zА-Яа-яЁё_ -]+', '', display_name(u))[:30] or who} ({who}).xlsx"
