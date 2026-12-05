"""
«👥 Провести в групповом чате» (v114): админ выбирает группу, формат (текст или картинки), время на вопрос,
разбор ошибок и время старта. В назначенную минуту бот сам открывает в группе лобби теста
(group_quiz_service.start_lobby) с этими настройками. Ответы, рейтинг, Excel и статистика — как у любого
теста в чате; свои ошибки участник смотрит в личке (1 раз, 10 минут).
"""
import logging
import re
from datetime import datetime, timedelta
from typing import Optional

import database as db

log = logging.getLogger(__name__)
LATE_GIVE_UP_MINUTES = 15        # группа занята другим тестом дольше — запуск отменяется, админу сообщение


def create(test_id: int, admin_id: int) -> int:
    t = db.fetchone("SELECT time_per_question, group_format FROM tests WHERE id=?", (int(test_id),)) or {}
    cur = db.execute("INSERT INTO group_runs (test_id, chat_id, fmt, tpq, mistakes, status, created_by) "
                     "VALUES (?,?,?,?,?,?,?)", (int(test_id), 0, t.get("group_format") or "text",
                                                int(t.get("time_per_question") or 30), "allow", "draft", admin_id))
    return cur.lastrowid


def get(run_id: int) -> Optional[dict]:
    return db.fetchone("SELECT * FROM group_runs WHERE id=?", (int(run_id),))


def update(run_id: int, **fields) -> None:
    if fields:
        cols = ", ".join(f"{k}=?" for k in fields)
        db.execute(f"UPDATE group_runs SET {cols} WHERE id=?", (*fields.values(), int(run_id)))


def planned(test_id: Optional[int] = None) -> list:
    if test_id:
        return db.fetchall("SELECT * FROM group_runs WHERE status='planned' AND test_id=? ORDER BY start_at",
                           (int(test_id),))
    return db.fetchall("SELECT * FROM group_runs WHERE status='planned' ORDER BY start_at")


def known_groups(limit: int = 25) -> list:
    return db.fetchall("SELECT chat_id, title FROM known_groups WHERE type IN ('group','supergroup') "
                       "ORDER BY seen_at DESC LIMIT ?", (int(limit),))


async def bot_rights(bot, chat_id: int) -> tuple:
    """(есть ли бот в группе, админ ли, текст)."""
    try:
        me = await bot.get_me()
        m = await bot.get_chat_member(chat_id, me.id)
    except Exception as e:
        return False, False, f"⚠️ Бот не видит эту группу ({str(e)[:80]}). Добавьте бота в группу."
    st = getattr(m, "status", "")
    if st in ("left", "kicked"):
        return False, False, "⚠️ Бота нет в этой группе. Добавьте его в группу."
    if st not in ("administrator", "creator"):
        return True, False, ("⚠️ Бот в группе, но не администратор. Тест пройдёт, но бот не сможет закрыть чат "
                             "на время теста и убрать чужие сообщения. Лучше сделать бота админом.")
    return True, True, "✅ Бот — администратор группы."


def parse_start(text: str, ref: Optional[datetime] = None) -> Optional[datetime]:
    """«20:00» — сегодня (если уже прошло — завтра), «06.12 20:00» — дата и время. Время Казахстана."""
    from services import channel_tests as ct
    ref = ref or ct.now()
    local = ct.kz(ref)
    t = (text or "").strip()
    m = re.fullmatch(r"(\d{1,2})[.:](\d{2})", t)
    if m:
        h, mi = int(m.group(1)), int(m.group(2))
        if h > 23 or mi > 59:
            return None
        cand = local.replace(hour=h, minute=mi, second=0, microsecond=0)
        if cand <= local:
            cand += timedelta(days=1)
        return cand - ct.KZ
    m = re.fullmatch(r"(\d{1,2})\.(\d{1,2})(?:\.(\d{2,4}))?\s+(\d{1,2})[.:](\d{2})", t)
    if m:
        d, mo, y, h, mi = m.groups()
        year = int(y) + (2000 if y and len(y) == 2 else 0) if y else local.year
        try:
            cand = datetime(year, int(mo), int(d), int(h), int(mi))
        except ValueError:
            return None
        return cand - ct.KZ
    return None


def summary(run: dict) -> str:
    from services import channel_tests as ct
    import utils
    test = db.fetchone("SELECT title FROM tests WHERE id=?", (run["test_id"],)) or {}
    qn = ct.question_count(run["test_id"])
    tpq = int(run.get("tpq") or 30)
    dur = qn * (tpq + 4)
    st = ct.parse(run.get("start_at"))
    lines = [f"👥 <b>Тест в групповом чате</b>\n",
             f"📚 Тест: <b>{utils.escape_html(test.get('title') or '')}</b> ({qn} вопр.)",
             f"💬 Группа: {utils.escape_html(run.get('chat_title') or str(run.get('chat_id')))}",
             f"🖼 Формат: {'картинками, ответ кнопками А Б С Д (выбор видит только сам ученик)' if run.get('fmt') == 'image' else 'текстом (опросы Telegram)'}",
             f"⏱ На вопрос: {tpq} сек · весь тест ≈ {ct.duration_text(dur)}",
             "🔄 Попытка: одна — на каждый вопрос засчитывается первый ответ",
             f"📝 Разбор ошибок: {'в личке, 1 раз, 10 минут после теста' if run.get('mistakes') != 'deny' else 'запрещён'}",
             f"🚀 Старт: {ct.when(st) if st else 'сразу'} (сначала лобби: тест начнётся, когда нажмут «Пройти тест» хотя бы 2 человека)"]
    if st:
        lines.append(f"🏁 Окончание ≈ {ct.hm(st + timedelta(seconds=dur + 60))}")
    if run.get("fmt") == "image":
        lines.append("🗑 Картинки вопросов удалятся из чата через 24 часа после старта")
    return "\n".join(lines)


async def start_run(bot, run: dict) -> tuple:
    """Открыть лобби в группе. (ok, текст)."""
    from services import group_quiz_service as gqs
    from services import test_runner as tr
    test = tr.get_test(run["test_id"])
    if not test:
        update(run["id"], status="failed", note="тест не найден")
        return False, "Тест не найден."
    ok, key, gq_id = await gqs.start_lobby(bot, dict(test), int(run["chat_id"]), int(run.get("created_by") or 0),
                                           fmt=run.get("fmt"), tpq=run.get("tpq"), mistakes=run.get("mistakes"),
                                           run_id=run["id"])
    if ok:
        update(run["id"], status="started", group_quiz_id=gq_id)
        return True, "🚀 Лобби теста открыто в группе."
    if key == "already_running":
        update(run["id"], note="в группе уже идёт тест")
        return False, "⚠️ В группе уже идёт тест — запущу, как только он закончится."
    update(run["id"], status="failed", note=str(key)[:200])
    return False, f"❌ Не удалось запустить: {key}"


async def tick(bot) -> int:
    """Запланированные запуски, которым пора. Занята группа — пробуем каждые 20 с, потом отменяем."""
    from services import channel_tests as ct
    n = 0
    for run in db.fetchall("SELECT * FROM group_runs WHERE status='planned' AND start_at<=?", (ct.iso(ct.now()),)):
        ok, text = await start_run(bot, run)
        if ok:
            n += 1
            note = f"✅ Тест запущен в группе «{run.get('chat_title') or run['chat_id']}»."
        else:
            late = ct.now() - (ct.parse(run.get("start_at")) or ct.now())
            if (get(run["id"]) or {}).get("status") == "planned" and late < timedelta(minutes=LATE_GIVE_UP_MINUTES):
                continue
            if (get(run["id"]) or {}).get("status") == "planned":
                update(run["id"], status="failed")
            note = f"❌ Тест в группе «{run.get('chat_title') or run['chat_id']}» не запущен: {text}"
        if run.get("created_by"):
            try:
                await bot.send_message(run["created_by"], note)
            except Exception:
                pass
    return n
