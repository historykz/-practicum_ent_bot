"""
Свой фон сайта кодом (v105).

Владелец отправляет скриншот в ChatGPT или Claude, получает код фона (HTML или
только CSS) и вставляет его в админке сайта («🎨 Фон сайта») или присылает в бот.
Два места: Smart ENT (сайт и мини-приложение) и витрина. У каждого — где показывать
(везде или только на главной), затемнение поверх фона и «Убрать фон» (как было).

Фон работает в отдельной изолированной рамке (iframe sandbox без same-origin)
позади страницы: чужой код не видит сайт, куки и вход, не может сломать кнопки.
В админке фона нет никогда — она всегда читается.
"""
import hashlib
import re
import time
from typing import Optional

import database as db

SLOTS = {"main": "Smart ENT (сайт и мини-приложение)", "store": "Витрина"}
MAX_LEN = 300_000
FADES = (0, 20, 40, 60, 80)
_META = {"at": 0.0, "data": {}}

PROMPT = (
    "Сделай фон для сайта по этому скриншоту. Требования:\n"
    "1) Пришли один HTML-код целиком (можно только CSS). Без внешних ссылок, картинок из интернета и шрифтов.\n"
    "2) Фон на весь экран, растягивается под любой размер, хорошо выглядит на телефоне.\n"
    "3) Только фон: без текста, кнопок, меню и звука.\n"
    "4) Спокойные цвета: поверх будет текст сайта, он должен легко читаться.\n"
    "5) Если есть анимация — плавная и лёгкая, чтобы не тормозила на слабом телефоне.\n"
    "6) Учти тёмную тему телефона: @media (prefers-color-scheme: dark).\n"
    "Пришли только код, без объяснений."
)

PRESETS = {
    "grad": ("Мягкий градиент", 0, """body{margin:0;height:100vh;background:linear-gradient(-45deg,#e0f2fe,#ede9fe,#dcfce7,#fef3c7);
background-size:400% 400%;animation:g 18s ease infinite}
@keyframes g{0%{background-position:0% 50%}50%{background-position:100% 50%}100%{background-position:0% 50%}}
@media (prefers-color-scheme:dark){body{background-image:linear-gradient(-45deg,#0f172a,#1e1b4b,#052e16,#1f2937)}}"""),
    "dots": ("Точки", 0, """body{margin:0;height:100vh;background-color:#f7f8fc;
background-image:radial-gradient(#c7d2fe 1.2px,transparent 1.2px),radial-gradient(#bbf7d0 1.2px,transparent 1.2px);
background-size:28px 28px;background-position:0 0,14px 14px}
@media (prefers-color-scheme:dark){body{background-color:#0f1220;
background-image:radial-gradient(#334155 1.2px,transparent 1.2px),radial-gradient(#1e3a2f 1.2px,transparent 1.2px)}}"""),
    "waves": ("Волны", 0, """<style>html,body{margin:0;height:100%;overflow:hidden;background:linear-gradient(180deg,#f0f9ff,#eef2ff)}
svg{position:fixed;left:0;bottom:0;width:100%;height:45vh}
@media (prefers-color-scheme:dark){html,body{background:linear-gradient(180deg,#0f172a,#111827)} path{opacity:.35}}</style>
<svg viewBox="0 0 1440 320" preserveAspectRatio="none">
<path fill="#c7d2fe" fill-opacity=".55" d="M0,192L80,176C160,160,320,128,480,139C640,149,800,203,960,208C1120,213,1280,171,1360,149L1440,128L1440,320L0,320Z">
<animate attributeName="d" dur="14s" repeatCount="indefinite" values="M0,192L80,176C160,160,320,128,480,139C640,149,800,203,960,208C1120,213,1280,171,1360,149L1440,128L1440,320L0,320Z;M0,160L80,181C160,203,320,245,480,229C640,213,800,139,960,128C1120,117,1280,171,1360,197L1440,224L1440,320L0,320Z;M0,192L80,176C160,160,320,128,480,139C640,149,800,203,960,208C1120,213,1280,171,1360,149L1440,128L1440,320L0,320Z"/></path>
<path fill="#bbf7d0" fill-opacity=".45" d="M0,256L120,240C240,224,480,192,720,197C960,203,1200,245,1320,267L1440,288L1440,320L0,320Z"/>
</svg>"""),
}


def _key(slot: str, name: str) -> str:
    return f"bg_{slot}_{name}"


def _get(key: str, default: str = "") -> str:
    row = db.fetchone("SELECT value FROM settings WHERE key=?", (key,))
    return (row or {}).get("value") if row and row.get("value") is not None else default


def _set(key: str, value: str) -> None:
    db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (key, value))
    _META["at"] = 0.0


def meta(slot: str) -> dict:
    """Без самого кода: есть ли фон, где показывать, затемнение, версия. Держим 15 с в памяти."""
    now = time.monotonic()
    if now - _META["at"] > 15:
        data = {}
        for s in SLOTS:
            ver = _get(_key(s, "ver"))
            data[s] = {"on": bool(ver), "ver": ver, "scope": _get(_key(s, "scope"), "all") or "all",
                       "fade": int(_get(_key(s, "fade"), "0") or 0), "size": int(_get(_key(s, "size"), "0") or 0)}
        _META["data"], _META["at"] = data, now
    return dict(_META["data"].get(slot) or {"on": False, "ver": "", "scope": "all", "fade": 0, "size": 0})


def code(slot: str) -> str:
    return _get(_key(slot, "code"))


def save(slot: str, text: str) -> str:
    """Записать код фона. Пустая строка — готово; иначе текст ошибки."""
    if slot not in SLOTS:
        return "Нет такого места."
    text = (text or "").strip()
    if text.startswith("```"):                       # код, скопированный из чата вместе с ```html
        text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
        text = re.sub(r"\s*```\s*$", "", text)
    if not text:
        return "Код пустой."
    if len(text) > MAX_LEN:
        return f"Код слишком длинный ({len(text) // 1000} тыс. знаков). Попросите короче, без вставленных картинок."
    _set(_key(slot, "code"), text)
    _set(_key(slot, "size"), str(len(text)))
    _set(_key(slot, "ver"), hashlib.sha256(text.encode()).hexdigest()[:12])
    return ""


def clear(slot: str) -> None:
    """Убрать фон: сайт выглядит как раньше."""
    for name in ("code", "ver", "size"):
        _set(_key(slot, name), "")


def set_scope(slot: str, scope: str) -> None:
    _set(_key(slot, "scope"), "home" if scope == "home" else "all")


def set_fade(slot: str, fade) -> None:
    try:
        f = max(0, min(90, int(fade)))
    except (TypeError, ValueError):
        f = 0
    _set(_key(slot, "fade"), str(f))


def apply_preset(slot: str, name: str) -> str:
    p = PRESETS.get(name)
    if not p:
        return "Нет такого фона."
    err = save(slot, p[2])
    if not err:
        set_fade(slot, p[1])
    return err


def is_html(text: str) -> bool:
    return bool(re.search(r"<\s*(html|body|div|canvas|svg|script|style|section|main)\b", text or "", re.I))


def document(slot: str) -> str:
    """Страница фона для рамки: HTML как есть или CSS, обёрнутый в пустую страницу."""
    text = code(slot)
    base = ('<!doctype html><html><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<style>html,body{margin:0;width:100%;height:100%;overflow:hidden}</style>')
    if not text:
        return base + "</head><body></body></html>"
    if re.search(r"<\s*html\b", text, re.I):
        return text
    if is_html(text):
        return base + "</head><body>" + text + "</body></html>"
    return base + "<style>" + text.replace("</style", "<\\/style") + "</style></head><body></body></html>"


def for_request(path: str, store_active: bool) -> Optional[dict]:
    """Нужен ли фон на этой странице: {"src", "fade"} или None."""
    p = path or "/"
    if p.startswith(("/admin", "/owner", "/bg/")):
        return None
    slot = "store" if store_active else "main"
    m = meta(slot)
    if not m["on"]:
        return None
    if m["scope"] == "home":
        home = ("/",) if store_active else ("/", "/learn", "/learn/")
        if p not in home:
            return None
    return {"src": f"/bg/{slot}?v={m['ver']}", "fade": round(m["fade"] / 100, 2), "slot": slot}


def status_line(slot: str) -> str:
    m = meta(slot)
    if not m["on"]:
        return "нет (как было)"
    where = "только на главной" if m["scope"] == "home" else "на всех страницах"
    return f"есть, {where}, затемнение {m['fade']}%"

