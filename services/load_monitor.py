"""
«📟 Нагрузка сейчас» и тревоги владельцу (v113).

Раз в 15 секунд бот сам меряет: сколько человек проходят тест, как быстро обрабатываются ответы
и рисуются картинки, сколько сообщений ждёт очереди Telegram, были ли отказы 429 и ошибки,
сколько памяти и процессора занято, как быстро отвечает база, не стоит ли цикл бота.

Если что-то за пределами нормы (база отвечает дольше секунды, бот стоял дольше 3 секунд,
вопросы ждут очереди дольше 30 секунд, много ошибок отправки, памяти больше MEM_ALERT_MB) —
владельцам (ADMIN_IDS) уходит сообщение. Одна и та же тревога — не чаще раза в 15 минут.

v122: память. Раз в 10 минут бот возвращает системе освобождённую память (services/mem_tune.trim).
Тревога о памяти — один раз; повтор только если память выросла ещё на 30% (не раньше чем через час),
а не каждые 15–30 минут, как раньше. В каждой тревоге кнопки «📟 Нагрузка сейчас», «🧹 Освободить память»
и «🔕 Не присылать» (настройка в базе, переживает перезапуск). Экран есть и в «⚙️ Админ-панели» →
«📟 Нагрузка и память».

Здесь же «пульс»: время последней проверки пишется в базу. После перезапуска бот знает, сколько
он не работал, и честно добавляет это время к попыткам с ограничением времени (channel_tests).
"""
import asyncio
import logging
import os
import resource
import sys
import time
from collections import deque
from datetime import datetime, timedelta, timezone

import config
import database as db

log = logging.getLogger(__name__)

CHECK_EVERY = 15
ALERT_COOLDOWN = 15 * 60
MEM_ALERT_MB = int(os.getenv("MEM_ALERT_MB", "1500") or 1500)
HEARTBEAT_KEY = "heartbeat_at"

_bot = None
_started = time.time()
_answers = deque(maxlen=4000)       # (момент, мс обработки)
_answer_users: dict = {}            # user_id → когда последний раз ответил
_renders = deque(maxlen=4000)       # (момент, мс рисования)
_lag = deque(maxlen=240)            # (момент, задержка цикла, с)
_alerts_sent: dict = {}
_last = {"cpu_t": None, "cpu_wall": None, "cpu_pct": 0.0, "db_ms": 0.0, "db_write_ms": 0.0}
_alert_log = deque(maxlen=50)
prev_heartbeat = None               # пульс прошлого запуска (для зачёта простоя)


def note_answer(ms: float, user_id=None) -> None:
    now = time.time()
    _answers.append((now, float(ms)))
    if user_id is not None:
        _answer_users[user_id] = now
        if len(_answer_users) > 20000:
            for k in [k for k, t in _answer_users.items() if now - t > 300]:
                _answer_users.pop(k, None)


def note_render(ms: float) -> None:
    _renders.append((time.time(), float(ms)))


def _window(dq, seconds=60):
    now = time.time()
    vals = [v for (t, v) in dq if now - t < seconds]
    return vals


def rss_mb() -> float:
    try:
        with open("/proc/self/statm") as f:
            pages = int(f.read().split()[1])
        return pages * os.sysconf("SC_PAGE_SIZE") / 1048576
    except Exception:
        r = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return r / 1048576 if sys.platform == "darwin" else r / 1024


# ===================== v122: память — порог, повтор, «не присылать» =====================

TRIM_EVERY = 600                    # раз в 10 минут вернуть системе освобождённую память
MEM_REPEAT_GROWTH = 1.3             # повторная тревога о памяти — только если выросла ещё на 30%
MEM_REPEAT_MIN_GAP = 3600           # и не раньше чем через час
MUTE_KEY = "load_alert_mute"        # settings: {"вид": до какого времени (unix) или 0 — насовсем}
_mem = {"alerted_mb": None, "alerted_at": 0.0, "last_trim": 0.0}
KIND_NAMES = {"mem": "о памяти", "db": "о медленной базе", "lag": "о зависании", "queue": "об очереди Telegram",
              "tg_errors": "об ошибках отправки", "cpu": "о процессоре", "boost": "о платном ускорении"}


def mem_threshold() -> float:
    """Порог тревоги о памяти: MEM_ALERT_MB, а в маленьком контейнере — 80% его предела."""
    t = float(MEM_ALERT_MB)
    try:
        from services import mem_tune
        lim = mem_tune.limit_mb()
        if lim:
            t = min(t, lim * 0.8)
    except Exception:
        pass
    return t


def _mutes() -> dict:
    try:
        import json
        row = db.fetchone("SELECT value FROM settings WHERE key=?", (MUTE_KEY,))
        v = json.loads((row or {}).get("value") or "{}")
        return v if isinstance(v, dict) else {}
    except Exception:
        return {}


def is_muted(kind: str) -> bool:
    m = _mutes()
    if kind not in m:
        return False
    until = float(m.get(kind) or 0)
    return until == 0 or until > time.time()


def set_mute(kind: str, hours=None) -> None:
    """Не присылать тревоги этого вида: hours=None — насовсем, иначе на столько часов."""
    import json
    m = _mutes()
    m[kind] = 0 if hours is None else time.time() + float(hours) * 3600
    db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (MUTE_KEY, json.dumps(m)))


def unmute(kind: str) -> None:
    import json
    m = _mutes()
    m.pop(kind, None)
    db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (MUTE_KEY, json.dumps(m)))
    if kind == "mem":
        _mem.update(alerted_mb=None, alerted_at=0.0)


def mute_label(kind: str) -> str:
    m = _mutes()
    if kind not in m or not is_muted(kind):
        return ""
    until = float(m.get(kind) or 0)
    if until == 0:
        return "выключены"
    return "выключены до " + datetime.fromtimestamp(until, timezone(timedelta(hours=5))).strftime("%d.%m %H:%M")


async def trim_memory(collect: bool = True) -> dict:
    """Вернуть системе освобождённую память (в отдельном потоке — не держит бота).
    collect=False — без полной сборки мусора Python (для планового раза в 10 минут: она держит GIL)."""
    from services import mem_tune
    _mem["last_trim"] = time.time()
    return await asyncio.to_thread(mem_tune.trim, collect)


async def check_memory() -> None:
    """Тревога о памяти: один раз и повтор только при росте на 30%; перед тревогой — попытка освободить."""
    rss, thr = rss_mb(), mem_threshold()
    if rss <= thr:
        if _mem["alerted_mb"] and rss < thr * 0.8:
            _mem.update(alerted_mb=None, alerted_at=0.0)      # стало нормально — следующий рост снова сообщим
        return
    last = _mem["alerted_mb"]
    if last and (rss < last * MEM_REPEAT_GROWTH or time.time() - _mem["alerted_at"] < MEM_REPEAT_MIN_GAP):
        return                                                # уже сообщали — молчим (и не трогаем память зря)
    if is_muted("mem"):
        return
    if time.time() - _mem["last_trim"] >= 60:                 # освобождать не чаще раза в минуту
        try:
            rss = float((await trim_memory()).get("after") or rss)
        except Exception as e:
            log.warning("память: освободить не вышло: %s", e)
        if rss <= thr:
            return
    _mem.update(alerted_mb=rss, alerted_at=time.time())
    alert("mem", f"Занято памяти {rss:.0f} МБ (порог тревоги {thr:.0f} МБ).\n"
                 f"Бот работает, это не ошибка. Свободную память бот возвращает сам раз в 10 минут. "
                 f"Снова напишу, только если память вырастет ещё на 30% (до {rss * MEM_REPEAT_GROWTH:.0f} МБ).",
          force=True)


def cpu_percent() -> float:
    t = os.times()
    used, wall = t.user + t.system, time.monotonic()
    if _last["cpu_t"] is not None and wall > _last["cpu_wall"]:
        _last["cpu_pct"] = 100.0 * (used - _last["cpu_t"]) / (wall - _last["cpu_wall"])
    _last["cpu_t"], _last["cpu_wall"] = used, wall
    return _last["cpu_pct"]


def db_probe() -> tuple:
    t0 = time.perf_counter()
    db.fetchone("SELECT 1 AS x")
    t1 = time.perf_counter()
    db.execute("INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
               (HEARTBEAT_KEY, datetime.now(timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds")))
    t2 = time.perf_counter()
    _last["db_ms"], _last["db_write_ms"] = (t1 - t0) * 1000, (t2 - t1) * 1000
    return _last["db_ms"], _last["db_write_ms"]


def read_prev_heartbeat():
    """Пульс, оставленный прошлым запуском (до того, как этот запуск напишет свой)."""
    global prev_heartbeat
    try:
        row = db.fetchone("SELECT value FROM settings WHERE key=?", (HEARTBEAT_KEY,))
        prev_heartbeat = datetime.fromisoformat(row["value"]) if row and row.get("value") else None
    except Exception:
        prev_heartbeat = None
    return prev_heartbeat


def active_counts() -> dict:
    try:
        r = db.fetchone("SELECT COUNT(*) AS n, SUM(CASE WHEN access_id IS NOT NULL THEN 1 ELSE 0 END) AS ct "
                        "FROM test_attempts WHERE status IN ('in_progress','user_paused')")
        now = time.time()
        return {"in_test": int((r or {}).get("n") or 0), "in_contest": int((r or {}).get("ct") or 0),
                "answered_5m": sum(1 for t in list(_answer_users.values()) if now - t < 300)}
    except Exception as e:
        log.debug("active_counts: %s", e)
        return {"in_test": 0, "in_contest": 0, "answered_5m": 0}


def snapshot() -> dict:
    from services import tg_flow
    ans = _window(_answers)
    ren = _window(_renders)
    lag = _window(_lag)
    try:
        la = os.getloadavg()[0]
    except Exception:
        la = 0.0
    return {
        **active_counts(),
        "answers_60s": len(ans), "answer_ms_avg": (sum(ans) / len(ans)) if ans else 0.0,
        "answer_ms_max": max(ans) if ans else 0.0,
        "renders_60s": len(ren), "render_ms_avg": (sum(ren) / len(ren)) if ren else 0.0,
        "render_ms_max": max(ren) if ren else 0.0,
        "loop_lag_max": max(lag) if lag else 0.0,
        "rss_mb": rss_mb(), "cpu_pct": _last["cpu_pct"], "loadavg": la,
        "db_ms": _last["db_ms"], "db_write_ms": _last["db_write_ms"],
        "uptime_min": int((time.time() - _started) / 60),
        "tg": tg_flow.snapshot(),
        **_mem_snapshot(),
    }


def _mem_snapshot() -> dict:
    try:
        from services import mem_tune
        st = mem_tune.state()
        return {"mem_limit": mem_tune.limit_mb(), "trim_last": st.get("last"), "trim_supported": st.get("supported"),
                "arenas": st.get("arenas")}
    except Exception:
        return {}


def status_text() -> str:
    s = snapshot()
    tg = s["tg"]
    ok = lambda cond: "✅" if cond else "⚠️"   # noqa: E731
    lines = [
        "📟 <b>Нагрузка сейчас</b>", "",
        f"👥 Проходят тест: <b>{s['in_test']}</b> (по доступу/конкурс: {s['in_contest']})",
        f"✍️ Отвечали за 5 минут: {s['answered_5m']} чел.",
        f"⚡ Ответов за минуту: {s['answers_60s']} · обработка в среднем {s['answer_ms_avg']:.0f} мс "
        f"(макс. {s['answer_ms_max']:.0f})",
        f"🖼 Картинок за минуту: {s['renders_60s']} · {s['render_ms_avg']:.0f} мс на картинку",
        "",
        f"{ok(tg['wait_high_avg_60s'] < 10)} Очередь в Telegram: {tg['queue_send']} сообщ. "
        f"(вопросы: {tg['queue_send_high']}) · ожидание вопроса {tg['wait_high_avg_60s']:.1f} с",
        f"{ok(tg['errors_60s'] < 5)} Отказы 429 всего: {tg['retry_429']} · ошибок за минуту: {tg['errors_60s']}",
        f"📨 Отправлено с запуска: {tg['sent']} · удаления в очереди: {tg['queue_delete']}",
        f"⚡ Платное ускорение: {'включено' if tg['boost'] else 'выключено'}"
        + (f" (ушло так {tg['boosted']})" if tg['boosted'] else ""),
        "",
        f"{ok(s['db_write_ms'] < 500)} База: чтение {s['db_ms']:.1f} мс, запись {s['db_write_ms']:.1f} мс",
        f"{ok(s['loop_lag_max'] < 2)} Бот не отвечал максимум {s['loop_lag_max']:.2f} с за минуту",
        f"{ok(s['rss_mb'] < mem_threshold())} Память: {s['rss_mb']:.0f} МБ (порог тревоги {mem_threshold():.0f} МБ"
        + (f", предел сервера {s['mem_limit']:.0f} МБ" if s.get('mem_limit') else "") + ")"
        + f" · процессор: {s['cpu_pct']:.0f}% · нагрузка {s['loadavg']:.1f}",
        f"🧹 Свободную память бот возвращает раз в 10 мин: " + (
            f"последний раз {s['trim_last']['before']} → {s['trim_last']['after']} МБ"
            if s.get('trim_last') else "ещё не было") + (
            "" if s.get('trim_supported') else " (на этом компьютере не нужно — только на сервере Linux)"),
        f"⏱ Работает без перезапуска: {s['uptime_min']} мин",
    ]
    if tg["last_errors"]:
        lines += ["", "Последние ошибки отправки:"] + [f"• <code>{e[:90]}</code>" for e in tg["last_errors"][-3:]]
    muted = [f"🔕 Тревоги {KIND_NAMES.get(k, k)}: {mute_label(k)}" for k in _mutes() if is_muted(k)]
    if muted:
        lines += [""] + muted
    if _alert_log:
        lines += ["", "Последние тревоги:"] + [f"• {t} — {txt[:80]}" for t, txt in list(_alert_log)[-3:]]
    return "\n".join(lines)


def alert(kind: str, text: str, force: bool = False) -> None:
    """Тревога владельцам: не чаще раза в ALERT_COOLDOWN по одному виду (force — свой порядок повтора,
    как у памяти). Выключенные кнопкой «🔕 Не присылать» не уходят (v122)."""
    now = time.time()
    if not force and now - _alerts_sent.get(kind, 0) < ALERT_COOLDOWN:
        return
    if is_muted(kind):
        return
    _alerts_sent[kind] = now
    stamp = datetime.now(timezone(timedelta(hours=5))).strftime("%H:%M")
    _alert_log.append((stamp, text))
    log.warning("ТРЕВОГА %s: %s", kind, text)
    if _bot is None:
        return
    from services import tg_flow

    kb = alert_kb(kind)

    async def _send():
        with tg_flow.priority(tg_flow.NORMAL):
            for aid in list(getattr(config, "ADMIN_IDS", []) or [])[:5]:
                try:
                    await _bot.send_message(aid, ("🚨 <b>Бот под нагрузкой</b>\n" if kind != "mem" else
                                                  "🧠 <b>Много занятой памяти</b>\n") + text
                                            + "\n\nПодробно — кнопка ниже (или «⚙️ Админ-панель» → «📟 Нагрузка и память»).",
                                            parse_mode="HTML", reply_markup=kb)
                except Exception:
                    pass
    try:
        asyncio.get_running_loop().create_task(_send())
    except RuntimeError:
        pass


def alert_kb(kind: str):
    """v122: кнопки прямо в тревоге — не надо искать, где смотреть."""
    from aiogram.types import InlineKeyboardButton as _B, InlineKeyboardMarkup as _M
    rows = [[_B(text="📟 Нагрузка сейчас", callback_data="ld:show:0")]]
    if kind == "mem":
        rows.append([_B(text="🧹 Освободить память", callback_data="ld:trim:0")])
        rows.append([_B(text="🔕 Не присылать про память", callback_data="ld:mute:mem")])
    else:
        rows.append([_B(text="🔕 Не присылать такие сутки", callback_data=f"ld:mute:{kind}")])
    return _M(inline_keyboard=rows)


def check_alerts() -> None:
    s = snapshot()
    tg = s["tg"]
    if s["db_write_ms"] > 1000:
        alert("db", f"База отвечает медленно: запись {s['db_write_ms']:.0f} мс.")
    if s["loop_lag_max"] > 3:
        alert("lag", f"Бот не отвечал {s['loop_lag_max']:.1f} с подряд.")
    if tg["wait_high_avg_60s"] > 30:
        alert("queue", f"Вопросы ждут очереди Telegram в среднем {tg['wait_high_avg_60s']:.0f} с "
                       f"(в очереди {tg['queue_send']}). Telegram пропускает ~{tg['send_rate']:.0f} сообщений в секунду.")
    if tg["errors_60s"] >= 20:
        alert("tg_errors", f"За минуту {tg['errors_60s']} сообщений не ушли после повторов.")
    # память — отдельно, check_memory (v122): сначала освободить, повтор только при росте
    if s["cpu_pct"] > 180:
        alert("cpu", f"Процессор загружен на {s['cpu_pct']:.0f}%.")


async def _lag_probe() -> None:
    while True:
        t0 = time.monotonic()
        await asyncio.sleep(1.0)
        _lag.append((time.time(), max(0.0, time.monotonic() - t0 - 1.0)))


async def loop(bot) -> None:
    global _bot
    _bot = bot
    asyncio.create_task(_lag_probe())
    while True:
        try:
            cpu_percent()
            await asyncio.to_thread(db_probe)
            check_alerts()
            if time.time() - _mem["last_trim"] >= TRIM_EVERY:
                await trim_memory(collect=False)
            await check_memory()
            if os.getenv("LOAD_DEBUG"):
                from services import channel_tests as _ct, test_runner as _tr
                log.warning("MAPS poll_map=%s timers=%s locks=%s last=%s apolls=%s sending=%s members=%s rss=%.0f",
                            len(_tr._poll_map), len(_tr._timers), len(_tr._answer_locks), len(_tr._last_answer_time),
                            len(_tr._attempt_polls), len(_tr._sending), len(_ct._member_cache), rss_mb())
        except Exception as e:
            log.warning("нагрузка (фон): %s", e)
        await asyncio.sleep(CHECK_EVERY)
