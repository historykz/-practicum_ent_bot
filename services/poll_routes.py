"""
Куда относится опрос Telegram (v110).

Бот задаёт вопросы опросами Telegram (Quiz Poll). Когда человек голосует, Telegram
присылает только номер опроса и выбранный вариант. Какой это тест, вопрос и какой
вариант верный, бот раньше помнил только в памяти процесса:
  • в личке после перезапуска бота (деплой, падение) ответ на уже открытый вопрос
    молча пропадал — тест «зависал» и не попадал в результаты;
  • в чате ответ, нажатый вовремя, но доставленный Telegram с опозданием, отбрасывался:
    бот уже «забыл» прошлый вопрос.
Теперь та же запись лежит и в базе. Записи старше 3 суток удаляются.
"""
import json
import logging
from datetime import datetime, timedelta
from typing import Optional

import database as db

log = logging.getLogger(__name__)
KEEP_DAYS = 3


def save(poll_id: str, kind: str, data: dict) -> None:
    try:
        db.execute("INSERT OR REPLACE INTO poll_routes (poll_id, kind, data, created_at) VALUES (?,?,?,?)",
                   (str(poll_id), kind, json.dumps(data, ensure_ascii=False, default=str),
                    datetime.utcnow().isoformat(timespec="seconds")))
    except Exception as e:
        log.warning("опрос %s: не записал, к чему он относится: %s", poll_id, e)


def get(poll_id: str, kind: str) -> Optional[dict]:
    try:
        row = db.fetchone("SELECT data FROM poll_routes WHERE poll_id=? AND kind=?", (str(poll_id), kind))
    except Exception as e:
        log.warning("опрос %s: не прочитал: %s", poll_id, e)
        return None
    if not row:
        return None
    try:
        return json.loads(row["data"])
    except (ValueError, TypeError):
        return None


def cleanup(days: int = KEEP_DAYS) -> int:
    since = (datetime.utcnow() - timedelta(days=days)).isoformat(timespec="seconds")
    cur = db.execute("DELETE FROM poll_routes WHERE created_at < ?", (since,))
    return getattr(cur, "rowcount", 0) or 0
