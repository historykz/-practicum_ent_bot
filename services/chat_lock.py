"""
Закрыть и открыть чат на время тестов (v109).

Правила владельца:
  • чат закрыт ещё до теста — бот его НЕ открывает после теста, пишет «чат уже закрыт» и проводит тест;
  • чат открыт — бот закрывает его на время теста, а после возвращает ровно те права, что были;
  • «Добавление участников», закрепление, изменение профиля и тега бот не трогает вообще.

Раньше бот слал Telegram только права на отправку сообщений. Telegram считает
неуказанные права выключенными, поэтому после каждого теста выключалось и
«Добавление участников». Теперь бот читает текущие права чата и меняет в них
только отправку сообщений и медиа.

Что было до закрытия, лежит в settings под ключом chat_lock:<chat_id> (переживает перезапуск).
"""
import json
import logging
from typing import Optional

import database as db

log = logging.getLogger(__name__)

# Права «писать в чат»: только их бот меняет. Остальное (can_invite_users, can_pin_messages,
# can_change_info, can_manage_topics) остаётся как было.
SEND_FLAGS = ("can_send_messages", "can_send_audios", "can_send_documents", "can_send_photos",
              "can_send_videos", "can_send_video_notes", "can_send_voice_notes", "can_send_polls",
              "can_send_other_messages", "can_add_web_page_previews")
KEEP_FLAGS = ("can_invite_users", "can_pin_messages", "can_change_info", "can_manage_topics")


def _key(chat_id) -> str:
    return f"chat_lock:{int(chat_id)}"


def saved_state(chat_id) -> Optional[dict]:
    row = db.fetchone("SELECT value FROM settings WHERE key=?", (_key(chat_id),))
    if not row or not row.get("value"):
        return None
    try:
        return json.loads(row["value"])
    except ValueError:
        return None


def _save_state(chat_id, state: dict) -> None:
    db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
               (_key(chat_id), json.dumps(state, ensure_ascii=False)))


def _clear_state(chat_id) -> None:
    db.execute("DELETE FROM settings WHERE key=?", (_key(chat_id),))


async def current_permissions(bot, chat_id) -> Optional[dict]:
    """Права участников чата сейчас: {"can_send_messages": True, ...}. None — прочитать не вышло."""
    try:
        chat = await bot.get_chat(chat_id)
    except Exception as e:
        log.warning("чат %s: не прочитал права: %s", chat_id, e)
        return None
    perms = getattr(chat, "permissions", None)
    if perms is None:
        return None
    data = perms.model_dump(exclude_none=True) if hasattr(perms, "model_dump") else dict(perms)
    return {k: bool(v) for k, v in data.items() if k.startswith("can_")}


def is_closed(perms: Optional[dict]) -> bool:
    return bool(perms) and not perms.get("can_send_messages", True)


async def _apply(bot, chat_id, perms: dict) -> None:
    from aiogram.types import ChatPermissions
    await bot.set_chat_permissions(chat_id, permissions=ChatPermissions(**perms),
                                   use_independent_chat_permissions=True)


def _with_send(perms: dict, allowed: bool, before: Optional[dict] = None) -> dict:
    """Права чата, где меняется только отправка сообщений и медиа. before — права до закрытия:
    при открытии отправка возвращается такой, какой была (например, фото могли быть запрещены и раньше)."""
    new = dict(perms or {})
    for f in SEND_FLAGS:
        if not allowed:
            new[f] = False
        elif before and f in before:
            new[f] = bool(before[f])
        else:
            new[f] = True
    if allowed:
        new["can_send_messages"] = True
    return new


async def close(bot, chat_id) -> dict:
    """Закрыть чат на время тестов.
    {"ok": True, "was_closed": True} — чат уже был закрыт, ничего не меняли (после теста не откроем);
    {"ok": True, "was_closed": False} — закрыли (или закрыли мы же раньше), после теста откроем;
    {"ok": False, "error": …} — не вышло (прав нет или Telegram не ответил)."""
    perms = await current_permissions(bot, chat_id)
    if perms is None:
        # Не знаем, какие права стоят: закрывать вслепую нельзя — выключилось бы «Добавление участников»
        return {"ok": False, "error": "не прочитал права чата"}
    state = saved_state(chat_id)
    if is_closed(perms):
        if state and not state.get("was_closed"):
            return {"ok": True, "was_closed": False}      # закрыли мы прошлым тестом — откроем после
        _save_state(chat_id, {"was_closed": True, "perms": perms})
        return {"ok": True, "was_closed": True}
    _save_state(chat_id, {"was_closed": False, "perms": perms})   # права до закрытия
    try:
        await _apply(bot, chat_id, _with_send(perms, False))
    except Exception as e:
        log.warning("чат %s: не закрыл: %s", chat_id, e)
        _clear_state(chat_id)
        return {"ok": False, "error": str(e)[:200]}
    return {"ok": True, "was_closed": False}


async def open_(bot, chat_id, force: bool = False) -> dict:
    """После тестов вернуть чат как было.
    {"ok": True, "kept_closed": True} — чат был закрыт ещё до тестов, оставили закрытым;
    {"ok": True, "kept_closed": False} — открыли: отправка сообщений как была до тестов;
    force=True — открыть в любом случае.
    «Добавление участников» и другие права, не связанные с сообщениями, не меняются."""
    state = saved_state(chat_id)
    if state and state.get("was_closed") and not force:
        _clear_state(chat_id)
        return {"ok": True, "kept_closed": True}
    perms = await current_permissions(bot, chat_id)
    if perms is None:
        return {"ok": False, "error": "не прочитал права чата"}
    before = None if force else (state or {}).get("perms")
    try:
        await _apply(bot, chat_id, _with_send(perms, True, before))
    except Exception as e:
        log.warning("чат %s: не открыл: %s", chat_id, e)
        return {"ok": False, "error": str(e)[:200]}
    _clear_state(chat_id)
    return {"ok": True, "kept_closed": False}


async def set_sending(bot, chat_id, allowed: bool) -> dict:
    """Ручное «закрыть/открыть чат» админом: меняет только отправку сообщений, остальные права —
    как стоят. Запомненное состояние тестов сбрасывается: ручное решение главнее."""
    perms = await current_permissions(bot, chat_id)
    if perms is None:
        return {"ok": False, "error": "не прочитал права чата"}
    try:
        await _apply(bot, chat_id, _with_send(perms, allowed))
    except Exception as e:
        return {"ok": False, "error": str(e)[:200]}
    _clear_state(chat_id)
    return {"ok": True}
