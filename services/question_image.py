"""
Вопрос теста картинкой с персональным водяным знаком (v111).

Бот рисует вопрос и варианты ответов на картинке (Pillow), а под ней — опрос Telegram только с
буквами «А, Б, С, Д». На всю картинку, включая поля, по диагонали много раз наносится
«@username · ID 123456789» и время выдачи (по Астане): обрезкой знак не убрать, а по утёкшему
снимку видно, чья это копия. Сообщение отправляется с protect_content — Telegram запрещает
пересылку и сохранение, а телефоны вместо снимка экрана показывают чёрный экран там, где
клиент Telegram это поддерживает.

Шрифт — DejaVu из matplotlib (есть на сервере, понимает казахские буквы).
"""
import io
import logging
import os
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from typing import Optional

from PIL import Image, ImageDraw, ImageFont

log = logging.getLogger(__name__)

LETTERS = ["А", "Б", "С", "Д", "Е", "Ф", "Г", "Х", "И", "К"]
W = 1080
PAD = 56
ALMATY = timezone(timedelta(hours=5))
WM_ALPHA = 54            # из 255: читать не мешает, на снимке экрана хорошо видно


def letter(i: int) -> str:
    return LETTERS[i] if i < len(LETTERS) else str(i + 1)


@lru_cache(maxsize=16)
def _font(size: int, bold: bool = False):
    names = ["DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"]
    dirs = []
    try:
        import matplotlib
        dirs.append(os.path.join(matplotlib.get_data_path(), "fonts", "ttf"))
    except Exception:
        pass
    dirs += ["/usr/share/fonts/truetype/dejavu", "/usr/share/fonts/dejavu", "/Library/Fonts"]
    for d in dirs:
        for n in names:
            p = os.path.join(d, n)
            if os.path.exists(p):
                try:
                    return ImageFont.truetype(p, size)
                except Exception:
                    pass
    log.warning("нет шрифта DejaVu — картинки вопросов будут без кириллицы")
    return ImageFont.load_default()


def _wrap(draw, text: str, font, width: int) -> list:
    """Перенос по словам; слишком длинное слово режем по буквам."""
    out = []
    for para in (text or "").replace("\r", "").split("\n"):
        words, line = para.split(" "), ""
        for w in words:
            cand = (line + " " + w) if line else w
            if draw.textlength(cand, font=font) <= width:
                line = cand
                continue
            if line:
                out.append(line)
            while draw.textlength(w, font=font) > width and len(w) > 1:
                cut = len(w)
                while cut > 1 and draw.textlength(w[:cut], font=font) > width:
                    cut -= 1
                out.append(w[:cut])
                w = w[cut:]
            line = w
        out.append(line)
    return out


def _line_h(font) -> int:
    b = font.getbbox("Ау")
    return int((b[3] - b[1]) * 1.45) + 2


def display_name(username: str = "", first_name: str = "", last_name: str = "") -> str:
    """Кто на знаке: @username, а если его нет — имя из профиля Telegram (v113)."""
    if username:
        return "@" + username.lstrip("@")
    full = " ".join(x for x in ((first_name or "").strip(), (last_name or "").strip()) if x)
    return full[:40] or "без имени"


def stamp_label(username: str, tg_id, name: str = "") -> tuple:
    who = f"@{username.lstrip('@')}" if username else (name or "без имени")
    return f"{who} · ID {tg_id}", datetime.now(ALMATY).strftime("%d.%m.%Y %H:%M")


ANGLE = 28


def _stamp(line1: str, line2: str) -> Image.Image:
    """Одна надпись (две строки) маской «L», уже повёрнутая по диагонали."""
    f1, f2 = _font(30, True), _font(22)
    probe = ImageDraw.Draw(Image.new("L", (1, 1)))
    tw = int(max(probe.textlength(line1, font=f1), probe.textlength(line2, font=f2))) + 6
    st = Image.new("L", (tw, 72), 0)
    d = ImageDraw.Draw(st)
    d.text((0, 0), line1, font=f1, fill=255)
    d.text((2, 38), line2, font=f2, fill=255)
    return st.rotate(ANGLE, resample=Image.BICUBIC, expand=True), tw


def _tile(size: tuple, line1: str, line2: str) -> Image.Image:
    """Маска знака на всю картинку: ровные ряды «@username · ID» + время со сдвигом через ряд,
    по диагонали, включая углы. v113: одна маленькая повёрнутая надпись ставится по решётке —
    в 4–5 раз быстрее, чем поворачивать огромный квадрат (важно, когда тест идёт у 2000 человек)."""
    import math
    w, h = size
    stamp, tw = _stamp(line1, line2)
    sx, sy = tw + 80, 124
    a = math.radians(ANGLE)
    ux, uy = sx * math.cos(a), -sx * math.sin(a)          # вдоль строки
    vx, vy = sy * math.sin(a), sy * math.cos(a)           # к следующему ряду
    cx, cy = w / 2.0, h / 2.0
    hw, hh = stamp.width / 2.0, stamp.height / 2.0
    diag = (w * w + h * h) ** 0.5
    nj = int(diag / sy / 2) + 3
    ni = int(diag / sx / 2) + 3
    mask = Image.new("L", (w, h), 0)
    for j in range(-nj, nj + 1):
        off = 0.5 if j % 2 else 0.0
        for i in range(-ni, ni + 1):
            px = cx + (i + off) * ux + j * vx
            py = cy + (i + off) * uy + j * vy
            x, y = int(px - hw), int(py - hh)
            if x > w or y > h or x + stamp.width < 0 or y + stamp.height < 0:
                continue
            mask.paste(255, (x, y, x + stamp.width, y + stamp.height), stamp)
    return mask


JPEG_QUALITY = 85


def _finish(img: Image.Image, username: str, tg_id, name: str = "", wm: bool = True) -> bytes:
    base = img.convert("RGB")
    if wm:
        l1, l2 = stamp_label(username, tg_id, name)
        mask = _tile(base.size, l1, l2).point(lambda v: v * WM_ALPHA // 255)
        out = Image.composite(Image.new("RGB", base.size, (90, 98, 112)), base, mask)
    else:
        out = base
    buf = io.BytesIO()
    extra = {}
    if os.getenv("QI_TAG") == "1":           # только для нагрузочных проверок: чей это знак
        extra["comment"] = f"tg={tg_id}"
    out.save(buf, format="JPEG", quality=JPEG_QUALITY, **extra)
    return buf.getvalue()


def render_question(text: str, options: list, n: int, total: int, username: str, tg_id,
                    marks: Optional[dict] = None, title: str = "", name: str = "", wm: bool = True) -> bytes:
    """Картинка вопроса. options — тексты вариантов в порядке показа (буквы А, Б, С, Д…).
    marks (для разбора ошибок): {"correct": {индексы}, "chosen": {индексы}} — верные зелёным,
    выбранные неверные красным."""
    probe = ImageDraw.Draw(Image.new("RGB", (W, 10)))
    fq, fo, fh, fs = _font(44, True), _font(40), _font(30, True), _font(28)
    inner = W - 2 * PAD - 2 * 36
    q_lines = _wrap(probe, " ".join((text or "").split()) if "\n" not in (text or "") else text, fq, inner)
    opt_blocks = []
    for i, o in enumerate(options):
        lab = f"{letter(i)}) "
        lw = int(probe.textlength(lab, font=fo))
        lines = _wrap(probe, " ".join(str(o or "—").split()), fo, inner - lw - 8)
        opt_blocks.append((lab, lw, lines))
    lh_q, lh_o = _line_h(fq), _line_h(fo)
    top = 96
    card_h = 40 + len(q_lines) * lh_q + 34 + sum(len(b[2]) * lh_o + 22 for b in opt_blocks) + 20
    foot = 70 if marks else 0
    H = top + card_h + foot + PAD
    img = Image.new("RGB", (W, H), (255, 255, 255))
    d = ImageDraw.Draw(img)
    head = title or f"Вопрос № {n} из {total}"
    d.text((PAD, 26), head, font=fh, fill=(60, 64, 72))
    if total and not marks:
        pct = f"{round(100 * (n - 1) / total)}%"
        d.text((W - PAD - d.textlength(pct, font=fs), 30), pct, font=fs, fill=(150, 154, 162))
        d.rectangle((PAD, 74, W - PAD, 77), fill=(232, 234, 238))
        d.rectangle((PAD, 74, PAD + int((W - 2 * PAD) * n / total), 77), fill=(59, 130, 246))
    d.rounded_rectangle((PAD, top, W - PAD, top + card_h), radius=28, fill=(244, 245, 247))
    x0, y = PAD + 36, top + 40
    for ln in q_lines:
        d.text((x0, y), ln, font=fq, fill=(20, 22, 26))
        y += lh_q
    y += 34
    correct = set((marks or {}).get("correct") or ())
    chosen = set((marks or {}).get("chosen") or ())
    for i, (lab, lw, lines) in enumerate(opt_blocks):
        bh = len(lines) * lh_o
        if marks and (i in correct or i in chosen):
            fill = (220, 252, 231) if i in correct else (254, 226, 226)
            d.rounded_rectangle((x0 - 16, y - 8, W - PAD - 20, y + bh + 4), radius=14, fill=fill)
        color = (20, 22, 26)
        if marks and i in correct:
            color = (21, 128, 61)
        elif marks and i in chosen:
            color = (185, 28, 28)
        d.text((x0, y), lab, font=fo, fill=color)
        for k, ln in enumerate(lines):
            d.text((x0 + lw, y + k * lh_o), ln, font=fo, fill=color)
        if marks and (i in correct or i in chosen):
            sign = "✓" if i in correct else "✗"
            d.text((W - PAD - 64, y), sign, font=_font(40, True), fill=color)
        y += bh + 22
    if marks:
        your = ", ".join(letter(i) for i in sorted(chosen)) or "нет ответа"
        right = ", ".join(letter(i) for i in sorted(correct)) or "—"
        d.text((PAD, top + card_h + 18), f"Ваш ответ: {your}    Правильный ответ: {right}", font=fh,
               fill=(60, 64, 72))
    return _finish(img, username, tg_id, name, wm)


def watermark_photo(img_bytes: bytes, username: str, tg_id, name: str = "") -> bytes:
    """Картинка-контекст вопроса (из ZIP) с тем же плотным знаком. Не вышло — исходник."""
    try:
        img = Image.open(io.BytesIO(img_bytes))
        if img.width > 1600:
            img = img.resize((1600, int(img.height * 1600 / img.width)))
        return _finish(img.convert("RGB"), username, tg_id, name)
    except Exception as e:
        log.warning("знак на картинке вопроса: %s", e)
        return img_bytes


# ===================== v113: рисование вне цикла бота =====================
# Картинки рисуются в отдельных потоках (их число ограничено), чтобы 2000 одновременных
# учеников не останавливали бота: Pillow на время тяжёлой работы отпускает GIL.
import asyncio as _asyncio
import time as _time
from concurrent.futures import ThreadPoolExecutor as _TPE

RENDER_WORKERS = max(2, min(4, (os.cpu_count() or 2)))
_pool = _TPE(max_workers=RENDER_WORKERS, thread_name_prefix="qimg")


async def _in_pool(fn, *args, **kw):
    t0 = _time.perf_counter()
    loop = _asyncio.get_running_loop()
    res = await loop.run_in_executor(_pool, lambda: fn(*args, **kw))
    try:
        from services import load_monitor
        load_monitor.note_render((_time.perf_counter() - t0) * 1000)
    except Exception:
        pass
    return res


async def render_question_async(*args, **kw) -> bytes:
    return await _in_pool(render_question, *args, **kw)


async def watermark_photo_async(img_bytes: bytes, username: str, tg_id, name: str = "") -> bytes:
    return await _in_pool(watermark_photo, img_bytes, username, tg_id, name)


# Картинка-контекст из ZIP одна на всех: качаем из Telegram один раз, а не 2000 раз
_raw_cache: "dict[str, bytes]" = {}
_raw_order: list = []
RAW_CACHE_MAX = 40


async def context_photo_bytes(bot, file_id: str) -> bytes:
    hit = _raw_cache.get(file_id)
    if hit is not None:
        return hit
    from services import watermark_service as _wm
    raw = await _wm.download_photo(bot, file_id)
    if raw:
        _raw_cache[file_id] = raw
        _raw_order.append(file_id)
        while len(_raw_order) > RAW_CACHE_MAX:
            _raw_cache.pop(_raw_order.pop(0), None)
    return raw


# ===================== v114: общая картинка вопроса для теста в чате =====================
# В чате картинка одна на всех: без персонального знака. Рисуется ОДИН раз на вопрос, а после первой
# отправки бот запоминает file_id Telegram и в другие чаты шлёт уже его — без повторной загрузки.
import hashlib as _hashlib

_shared_bytes: "dict[str, bytes]" = {}
_shared_order: list = []
_shared_file_id: "dict[str, str]" = {}
SHARED_CACHE_MAX = 120
shared_renders = {"n": 0}          # сколько раз реально рисовали (для проверок)


def shared_key(text: str, options: list, n: int, total: int) -> str:
    raw = json_dumps([text or "", [str(o or "") for o in options], n, total])
    return _hashlib.sha1(raw.encode("utf-8")).hexdigest()


def json_dumps(v) -> str:
    import json as _json
    return _json.dumps(v, ensure_ascii=False)


_uploading: dict = {}      # key -> asyncio.Event: картинку сейчас загружает другой чат — подождать его file_id


async def shared_question(text: str, options: list, n: int, total: int) -> tuple:
    """(key, file_id или None, bytes или None): если картинку уже отправляли — её file_id.
    Несколько групп с тем же вопросом в одну секунду: загружает первая, остальные ждут её file_id."""
    key = shared_key(text, options, n, total)
    fid = _shared_file_id.get(key)
    if fid:
        return key, fid, None
    ev = _uploading.get(key)
    if ev is not None:
        try:
            await _asyncio.wait_for(ev.wait(), 15)
        except _asyncio.TimeoutError:
            pass
        fid = _shared_file_id.get(key)
        if fid:
            return key, fid, None
    else:
        _uploading[key] = _asyncio.Event()
    data = _shared_bytes.get(key)
    if data is None:
        data = await _in_pool(render_question, text, options, n, total, "", 0, None, "", "", False)
        shared_renders["n"] += 1
        _shared_bytes[key] = data
        _shared_order.append(key)
        while len(_shared_order) > SHARED_CACHE_MAX:
            _shared_bytes.pop(_shared_order.pop(0), None)
    return key, None, data


def upload_done(key: str) -> None:
    """Загрузка закончилась (удачно или нет) — ждущие чаты дальше сами."""
    ev = _uploading.pop(key, None)
    if ev is not None:
        ev.set()


def remember_file_id(key: str, file_id: str) -> None:
    if key and file_id:
        _shared_file_id[key] = file_id
    upload_done(key)
    if key and file_id:
        if len(_shared_file_id) > 2000:
            for k in list(_shared_file_id)[:500]:
                _shared_file_id.pop(k, None)
