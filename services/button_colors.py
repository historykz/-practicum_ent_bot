"""
Цвета кнопок в боте (v111).

С февраля 2026 Telegram (Bot API 9.4) красит кнопки: у кнопки поле style —
  "danger"  — красная, "success" — зелёная, "primary" — синяя. Жёлтой и других нет.
В приложениях Telegram старше 9 февраля 2026 кнопки остаются обычными.

Админ (Админ-панель → «🎨 Цвета кнопок») задаёт правила: «текст кнопки содержит … → цвет».
Перед отправкой любого сообщения бот проходит по кнопкам (и под сообщением, и меню снизу) и
красит подходящие. Правило «⚪️ Обычный» снимает цвет. Первым срабатывает более длинный текст.
aiogram 3.7 поля style не знает, но пропускает его в Telegram как есть.
"""
import json
import logging
import time

import database as db

log = logging.getLogger(__name__)

KEY = "button_colors"
COLORS = {"danger": "🔴 Красный", "success": "🟢 Зелёный", "primary": "🔵 Синий", "none": "⚪️ Обычный"}
DOT = {"danger": "🔴", "success": "🟢", "primary": "🔵", "none": "⚪️"}
PRESET = [("Купить", "success"), ("Оплатить", "success"), ("ПАКЕТ", "success"), ("Выбрать конспект", "success"),
          ("Начать тестирование", "primary"), ("Пройти тест", "primary"), ("Удалить", "danger"), ("СТОП", "danger")]
_cache = {"at": 0.0, "rules": []}
CACHE_SECONDS = 30


def rules() -> list:
    """[{"match": "Купить", "style": "success"}, …] — длинные первыми."""
    if time.time() - _cache["at"] < CACHE_SECONDS:
        return _cache["rules"]
    try:
        row = db.fetchone("SELECT value FROM settings WHERE key=?", (KEY,))
        data = json.loads(row["value"]) if row and row.get("value") else []
    except Exception:
        data = []
    data = [r for r in data if isinstance(r, dict) and (r.get("match") or "").strip() and r.get("style") in COLORS]
    data.sort(key=lambda r: -len(r["match"]))
    _cache.update(at=time.time(), rules=data)
    return data


def _save(data: list) -> None:
    db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (KEY, json.dumps(data, ensure_ascii=False)))
    _cache["at"] = 0.0


def set_rule(match: str, style: str) -> None:
    match = " ".join((match or "").split())[:64]
    if not match or style not in COLORS:
        return
    data = [r for r in rules() if r["match"].lower() != match.lower()]
    data.append({"match": match, "style": style})
    _save(data)


def delete_rule(idx: int) -> None:
    data = list(rules())
    if 0 <= idx < len(data):
        data.pop(idx)
        _save(data)


def add_preset() -> int:
    have = {r["match"].lower() for r in rules()}
    data = list(rules())
    n = 0
    for m, st in PRESET:
        if m.lower() not in have:
            data.append({"match": m, "style": st})
            n += 1
    _save(data)
    return n


def clear() -> None:
    _save([])


def ensure_seeded() -> bool:
    """v112: при первом запуске сразу включить готовый набор цветов (владелец ждал цветные кнопки
    без настройки). Если правила уже есть или админ всё очистил (ключ есть, список пуст) — не трогаем."""
    row = db.fetchone("SELECT value FROM settings WHERE key=?", (KEY,))
    if row is not None:
        return False
    add_preset()
    return True


def style_for(text: str):
    """Цвет для кнопки с таким текстом: "danger"/"success"/"primary", "none" — снять, None — не трогать."""
    low = (text or "").lower()
    for r in rules():
        if r["match"].lower() in low:
            return r["style"]
    return None


def _recolor_button(btn):
    st = style_for(getattr(btn, "text", ""))
    if st is None:
        return btn, False
    data = btn.model_dump(exclude_none=True)
    data.pop("style", None)
    if st != "none":
        data["style"] = st
    return type(btn)(**data), True


def recolor(markup):
    """Новая клавиатура с цветами по правилам или None — менять нечего."""
    if markup is None or not rules():
        return None
    rows_attr = "inline_keyboard" if hasattr(markup, "inline_keyboard") else ("keyboard" if hasattr(markup, "keyboard")
                                                                               else None)
    if not rows_attr:
        return None
    changed, rows = False, []
    for row in getattr(markup, rows_attr) or []:
        new_row = []
        for btn in row:
            if isinstance(btn, str):                 # в «меню снизу» кнопка бывает просто строкой
                new_row.append(btn)
                continue
            nb, ch = _recolor_button(btn)
            changed = changed or ch
            new_row.append(nb)
        rows.append(new_row)
    if not changed:
        return None
    data = markup.model_dump(exclude_none=True)
    data[rows_attr] = rows
    return type(markup)(**data)


try:
    from aiogram.client.session.middlewares.base import BaseRequestMiddleware
except Exception:          # другая версия aiogram — без цветов, но бот работает
    BaseRequestMiddleware = object


class ButtonColorMiddleware(BaseRequestMiddleware):
    """Перед отправкой в Telegram красит кнопки сообщения по правилам админа."""

    async def __call__(self, make_request, bot, method):
        try:
            rm = getattr(method, "reply_markup", None)
            if rm is not None:
                new = recolor(rm)
                if new is not None:
                    method.reply_markup = new
        except Exception as e:
            log.debug("цвета кнопок: %s", e)
        return await make_request(bot, method)
