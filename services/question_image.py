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


def stamp_label(username: str, tg_id) -> tuple:
    who = f"@{username}" if username else "без username"
    return f"{who} · ID {tg_id}", datetime.now(ALMATY).strftime("%d.%m.%Y %H:%M")


def _tile(size: tuple, line1: str, line2: str) -> Image.Image:
    """Слой со знаком: ровные ряды «@username · ID» + время со сдвигом через ряд, повёрнутые по
    диагонали. Рисуем на квадрате со стороной в диагональ картинки, поворачиваем и вырезаем
    середину — знак покрывает всё, включая углы, и строки не наезжают друг на друга."""
    w, h = size
    f1, f2 = _font(30, True), _font(22)
    side = int((w * w + h * h) ** 0.5) + 40
    big = Image.new("RGBA", (side, side), (0, 0, 0, 0))
    d = ImageDraw.Draw(big)
    tw = int(max(d.textlength(line1, font=f1), d.textlength(line2, font=f2)))
    sx, sy = tw + 80, 124
    fill = (90, 98, 112, WM_ALPHA)
    for row, y in enumerate(range(0, side, sy)):
        off = (sx // 2) if row % 2 else 0
        for x in range(-sx + off, side, sx):
            d.text((x, y), line1, font=f1, fill=fill)
            d.text((x + 2, y + 38), line2, font=f2, fill=fill)
    rot = big.rotate(28, resample=Image.BICUBIC)
    left, top = (side - w) // 2, (side - h) // 2
    return rot.crop((left, top, left + w, top + h))


def _finish(img: Image.Image, username: str, tg_id) -> bytes:
    l1, l2 = stamp_label(username, tg_id)
    out = Image.alpha_composite(img.convert("RGBA"), _tile(img.size, l1, l2)).convert("RGB")
    buf = io.BytesIO()
    out.save(buf, format="JPEG", quality=88, optimize=True)
    return buf.getvalue()


def render_question(text: str, options: list, n: int, total: int, username: str, tg_id,
                    marks: Optional[dict] = None, title: str = "") -> bytes:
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
    return _finish(img, username, tg_id)


def watermark_photo(img_bytes: bytes, username: str, tg_id) -> bytes:
    """Картинка-контекст вопроса (из ZIP) с тем же плотным знаком. Не вышло — исходник."""
    try:
        img = Image.open(io.BytesIO(img_bytes))
        if img.width > 1600:
            img = img.resize((1600, int(img.height * 1600 / img.width)))
        return _finish(img.convert("RGB"), username, tg_id)
    except Exception as e:
        log.warning("знак на картинке вопроса: %s", e)
        return img_bytes
