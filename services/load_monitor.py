"""
«📟 Нагрузка сейчас» и тревоги владельцу (v113).

Раз в 15 секунд бот сам меряет: сколько человек проходят тест, как быстро обрабатываются ответы
и рисуются картинки, сколько сообщений ждёт очереди Telegram, были ли отказы 429 и ошибки,
сколько памяти и процессора занято, как быстро отвечает база, не стоит ли цикл бота.

Если что-то за пределами нормы (база отвечает дольше секунды, бот стоял дольше 3 секунд,
вопросы ждут очереди дольше 30 секунд, много ошибок отправки, памяти больше MEM_ALERT_MB) —
владельцам (ADMIN_IDS) уходит сообщение. Одна и та же тревога — не чаще раза в 15 минут.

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
    }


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
        f"{ok(s['rss_mb'] < MEM_ALERT_MB)} Память: {s['rss_mb']:.0f} МБ · процессор: {s['cpu_pct']:.0f}% "
        f"· нагрузка {s['loadavg']:.1f}",
        f"⏱ Работает без перезапуска: {s['uptime_min']} мин",
    ]
    if tg["last_errors"]:
        lines += ["", "Последние ошибки отправки:"] + [f"• <code>{e[:90]}</code>" for e in tg["last_errors"][-3:]]
    if _alert_log:
        lines += ["", "Последние тревоги:"] + [f"• {t} — {txt[:80]}" for t, txt in list(_alert_log)[-3:]]
    return "\n".join(lines)


def alert(kind: str, text: str) -> None:
    """Тревога владельцам: не чаще раза в ALERT_COOLDOWN по одному виду."""
    now = time.time()
    if now - _alerts_sent.get(kind, 0) < ALERT_COOLDOWN:
        return
    _alerts_sent[kind] = now
    stamp = datetime.now(timezone(timedelta(hours=5))).strftime("%H:%M")
    _alert_log.append((stamp, text))
    log.warning("ТРЕВОГА %s: %s", kind, text)
    if _bot is None:
        return
    from services import tg_flow

    async def _send():
        with tg_flow.priority(tg_flow.NORMAL):
            for aid in list(getattr(config, "ADMIN_IDS", []) or [])[:5]:
                try:
                    await _bot.send_message(aid, "🚨 <b>Бот под нагрузкой</b>\n" + text + "\n\nПодробно: «📟 Нагрузка сейчас».",
                                            parse_mode="HTML")
                except Exception:
                    pass
    try:
        asyncio.get_running_loop().create_task(_send())
    except RuntimeError:
        pass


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
    if s["rss_mb"] > MEM_ALERT_MB:
        alert("mem", f"Занято памяти {s['rss_mb']:.0f} МБ.")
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
            if os.getenv("LOAD_DEBUG"):
                from services import channel_tests as _ct, test_runner as _tr
                log.warning("MAPS poll_map=%s timers=%s locks=%s last=%s apolls=%s sending=%s members=%s rss=%.0f",
                            len(_tr._poll_map), len(_tr._timers), len(_tr._answer_locks), len(_tr._last_answer_time),
                            len(_tr._attempt_polls), len(_tr._sending), len(_ct._member_cache), rss_mb())
        except Exception as e:
            log.warning("нагрузка (фон): %s", e)
        await asyncio.sleep(CHECK_EVERY)
