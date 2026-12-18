"""
v125: «📦 Загрузить ZIP-ом» в «📖 Конспекты уроков» — конспекты многих уроков одним архивом.

na:zip                 — объяснение, шаблон для ИИ, список предметов; бот ждёт ZIP (можно несколько подряд)
cz:prompt / cz:tree    — шаблон-промпт для ИИ и список предметов/разделов/уроков файлами TXT
ZIP-документ           — разбор и предпросмотр: сколько уроков, новых, где конспект уже есть, что не так
cz:go:<код>:<режим>    — загрузить (replace | append | empty | new)
cz:undo:<n> / cz:undo2:<n> — отменить загрузку (с подтверждением)
cz:open:<n>            — открыть ученикам уроки, созданные загрузкой
"""
import asyncio
import logging
import secrets
import time

from aiogram import Bot, F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import BufferedInputFile, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

import utils
from filters import IsAdmin
from services import conspect_zip as cz

router = Router(name="conspect_zip")
log = logging.getLogger(__name__)

PENDING_TTL = 1800
_pending: dict = {}            # код -> {"actor", "blob", "plan", "name", "t"}
_locks: dict = {}              # админ -> asyncio.Lock: загрузки одного админа идут по очереди


class ConspZipStates(StatesGroup):
    waiting_zip = State()


def _btn(text, data):
    return InlineKeyboardButton(text=text, callback_data=data)


def _kb(*rows):
    return InlineKeyboardMarkup(inline_keyboard=[list(r) for r in rows])


HELP = ("📦 <b>Конспекты ZIP-ом — сразу много уроков</b>\n\n"
        "Пришлите сюда ZIP-архив. Внутри папки:\n"
        "<code>Предмет/Раздел/Урок/001.jpg, 002.jpg …</code>\n\n"
        "• Предмет — как он назван в боте (список — кнопкой ниже)\n"
        "• Раздела или урока нет — бот создаст (новый урок закрыт для учеников)\n"
        "• Страница = картинка JPG или PNG, порядок — по именам 001, 002 …\n"
        "• Архив до <b>19 МБ</b>. Не влезает — несколько ZIP, присылайте по очереди\n"
        "• Страницы ложатся в Telegram — место на сервере не тратится\n\n"
        "Перед загрузкой бот покажет, что куда ляжет, и спросит, что делать там, где конспект уже есть.\n\n"
        "Сделать ZIP поможет любой ИИ: возьмите шаблон и список кнопками ниже.")


def _help_kb():
    return _kb([_btn("📄 Шаблон для ИИ (как собрать ZIP)", "cz:prompt")],
               [_btn("📋 Список предметов и уроков", "cz:tree")],
               [_btn("⬅️ К предметам", "na:home")])


@router.callback_query(F.data == "na:zip", IsAdmin())
async def cb_zip(call: CallbackQuery, state: FSMContext):
    await state.set_state(ConspZipStates.waiting_zip)
    try:
        await call.message.edit_text(HELP, reply_markup=_help_kb(), parse_mode="HTML")
    except Exception:
        await call.message.answer(HELP, reply_markup=_help_kb(), parse_mode="HTML")
    await call.answer()


@router.callback_query(F.data == "cz:prompt", IsAdmin())
async def cb_prompt(call: CallbackQuery, state: FSMContext):
    await state.set_state(ConspZipStates.waiting_zip)
    await call.answer()
    await call.message.answer_document(
        BufferedInputFile(cz.AI_PROMPT.encode("utf-8"), filename="Шаблон для ИИ — конспекты ZIP.txt"),
        caption="📄 Шаблон для ИИ. Скопируйте текст в чат с ИИ, вставьте список предметов (кнопка «📋 Список») "
                "и прикрепите конспекты. Готовые ZIP присылайте сюда.")


@router.callback_query(F.data == "cz:tree", IsAdmin())
async def cb_tree(call: CallbackQuery, state: FSMContext):
    await state.set_state(ConspZipStates.waiting_zip)
    await call.answer()
    text = await asyncio.to_thread(cz.tree_text)
    await call.message.answer_document(
        BufferedInputFile(text.encode("utf-8"), filename="Предметы и уроки Smart ENT.txt"),
        caption="📋 Предметы, разделы и уроки — названия папок в ZIP берите отсюда (вместе с [id:…] надёжнее).")


def _cleanup() -> None:
    now = time.time()
    for k in [k for k, v in _pending.items() if now - v["t"] > PENDING_TTL]:
        _pending.pop(k, None)


def _preview(plan: dict, name: str) -> tuple:
    c = cz.counts(plan)
    lines = [f"📦 <b>{utils.escape_html(name)}</b>", ""]
    if c["lessons"]:
        lines.append(f"📘 Уроков: <b>{c['lessons']}</b> · страниц: <b>{c['pages']}</b> · "
                     f"{plan['bytes'] / 1024 / 1024:.1f} МБ")
        if c["new_lessons"] or c["new_sections"]:
            lines.append(f"🆕 Будут созданы: уроков {c['new_lessons']}, разделов {c['new_sections']} "
                         f"(новые уроки закрыты для учеников)")
        if c["with_pages"]:
            lines.append(f"📖 Конспект уже есть в уроках: <b>{c['with_pages']}</b>")
    lines.append("")
    shown = 0
    last_place = None
    for x in plan["lessons"]:
        if shown >= 30:
            break
        shown += 1
        if x.get("error"):
            lines.append(f"❌ {utils.escape_html(x['lesson_dir'])}: {utils.escape_html(x['error'])}")
            continue
        place = f"{x['subject_title']} › {x['section_title']}"
        if place != last_place:
            lines.append(f"<b>{utils.escape_html(place)}</b>{' 🆕' if not x.get('section_id') else ''}")
            last_place = place
        tail = " 🆕 новый урок" if not x.get("lesson_id") else (
            f" · сейчас {x['existing']} стр." if x.get("existing") else "")
        extra = f" ⚠️ {'; '.join(x['problems'])}" if x.get("problems") else ""
        lines.append(f"  • {utils.escape_html(x['lesson_title'])}: {len(x['files'])} стр.{tail}{extra}")
    if len(plan["lessons"]) > shown:
        lines.append(f"… и ещё уроков: {len(plan['lessons']) - shown}")
    for e in plan["errors"]:
        lines.append(f"\n❌ {utils.escape_html(e)}")
    for w in plan["warnings"]:
        lines.append(f"\n⚠️ {utils.escape_html(w)}")
    text = "\n".join(lines)
    if len(text) > 3900:
        text = text[:3900] + "\n…"
    return text, c


@router.message(ConspZipStates.waiting_zip, F.document, IsAdmin())
async def msg_zip(message: Message, state: FSMContext, bot: Bot):
    doc = message.document
    name = doc.file_name or "архив.zip"
    if not name.lower().endswith(".zip"):
        await message.answer("Нужен ZIP-архив с папками «Предмет / Раздел / Урок». Картинки по одной "
                             "добавляются в самом уроке: «📷 Добавить страницы конспекта».")
        return
    if (doc.file_size or 0) > cz.MAX_ZIP:
        await message.answer(f"Файл {doc.file_size / 1024 / 1024:.1f} МБ — больше 20 МБ бот у Telegram не скачает. "
                             "Разделите на несколько ZIP до 19 МБ (один урок — целиком в одном архиве) "
                             "и пришлите по очереди.")
        return
    wait = await message.answer("⏳ Смотрю архив…")
    try:
        buf = await bot.download(doc.file_id)
        blob = buf.read()
        plan = await asyncio.to_thread(cz.parse, blob)
    except Exception as e:
        log.exception("конспекты ZIP: разбор %s", name)
        await wait.edit_text(f"⚠️ Не получилось прочитать архив: {utils.escape_html(str(e)[:200])}")
        return
    text, c = _preview(plan, name)
    _cleanup()
    rows = []
    if c["lessons"] and not plan["errors"]:
        code = secrets.token_hex(4)
        mine = sorted((k for k, v in _pending.items() if v["actor"] == message.from_user.id),
                      key=lambda k: _pending[k]["t"])
        for k in mine[:-2]:                       # не больше 3 архивов в ожидании у одного админа
            _pending.pop(k, None)
        _pending[code] = {"actor": message.from_user.id, "blob": blob, "plan": plan, "name": name, "t": time.time()}
        if c["with_pages"]:
            rows += [[_btn("🔁 Загрузить, старые конспекты заменить", f"cz:go:{code}:replace")],
                     [_btn("➕ Загрузить, страницы добавить к старым", f"cz:go:{code}:append")],
                     [_btn("⏭ Только уроки без конспекта", f"cz:go:{code}:empty")]]
        else:
            rows.append([_btn(f"✅ Загрузить ({c['pages']} стр.)", f"cz:go:{code}:new")])
        rows.append([_btn("❌ Отмена", f"cz:no:{code}")])
        text += "\n\n<i>Старые страницы при замене уходят в корзину на 48 часов. Загрузку можно отменить.</i>"
    else:
        text += "\n\nИсправьте архив и пришлите снова."
        rows.append([_btn("📋 Список предметов и уроков", "cz:tree")])
    await wait.edit_text(text, reply_markup=_kb(*rows), parse_mode="HTML")


@router.message(ConspZipStates.waiting_zip, F.photo, IsAdmin())
async def msg_photo(message: Message):
    await message.answer("Сейчас бот ждёт ZIP-архив. Страницы по одной добавляются в самом уроке: "
                         "«📖 Конспекты уроков» → урок → «📷 Добавить страницы конспекта».")


@router.callback_query(F.data.startswith("cz:no:"), IsAdmin())
async def cb_no(call: CallbackQuery):
    _pending.pop(call.data.split(":")[2], None)
    await call.answer("Отменено")
    try:
        await call.message.edit_text("❌ Загрузка отменена. Можно прислать другой ZIP.",
                                     reply_markup=_kb([_btn("⬅️ К предметам", "na:home")]))
    except Exception:
        pass


@router.callback_query(F.data.startswith("cz:go:"), IsAdmin())
async def cb_go(call: CallbackQuery, bot: Bot, state: FSMContext):
    parts = call.data.split(":")
    if len(parts) != 4 or parts[3] not in ("replace", "append", "empty", "new"):
        await call.answer()
        return
    code, mode = parts[2], parts[3]
    item = _pending.pop(code, None)
    if not item or item["actor"] != call.from_user.id:
        await call.answer("Этот архив уже загружен или устарел — пришлите его снова.", show_alert=True)
        return
    await call.answer("Загружаю…")
    mode = "replace" if mode == "new" else mode
    msg = call.message
    try:
        await msg.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    prog = await msg.answer("⏳ Загружаю страницы в Telegram…")
    last = [0.0]

    async def progress(n, total, pages, total_pages):
        if time.time() - last[0] < 4 and pages < total_pages:
            return
        last[0] = time.time()
        try:
            await prog.edit_text(f"⏳ Загружаю: урок {n} из {total} · страниц {pages} из {total_pages}")
        except Exception:
            pass

    lock = _locks.setdefault(call.from_user.id, asyncio.Lock())
    async with lock:
        res = await cz.apply(bot, call.from_user.id, call.from_user.id, item["blob"], item["plan"], mode,
                             item["name"], progress)
    await state.set_state(ConspZipStates.waiting_zip)
    lines = [f"✅ <b>Готово: {utils.escape_html(item['name'])}</b>", "",
             f"📘 Уроков с новым конспектом: <b>{len(res['done'])}</b> · страниц: <b>{res['pages']}</b>",
             "💾 Место на сервере: 0 — страницы лежат в Telegram"]
    if res["new_lessons"] or res["new_sections"]:
        lines.append(f"🆕 Создано уроков: {len(res['new_lessons'])}, разделов: {res['new_sections']} "
                     f"(уроки закрыты для учеников)")
    lines.append("")
    for title, n, note, new in res["done"][:30]:
        lines.append(f"  • {utils.escape_html(title)}: {n} стр.{' 🆕' if new else ''}"
                     f"{(' (' + utils.escape_html(note) + ')') if note else ''}")
    if len(res["done"]) > 30:
        lines.append(f"  … и ещё {len(res['done']) - 30}")
    for title, why in res["skipped"][:15]:
        lines.append(f"⏭ {utils.escape_html(title)}: {utils.escape_html(why)}")
    for title, why in res["failed"][:15]:
        lines.append(f"❌ {utils.escape_html(title)}: {utils.escape_html(why)}")
    lines.append("\nМожно сразу присылать следующий ZIP.")
    rows = []
    if res["new_lessons"]:
        rows.append([_btn(f"👁 Открыть ученикам новые уроки ({len(res['new_lessons'])})", f"cz:open:{res['run_id']}")])
    rows.append([_btn("↩️ Отменить эту загрузку", f"cz:undo:{res['run_id']}")])
    rows.append([_btn("⬅️ К предметам", "na:home")])
    text = "\n".join(lines)
    try:
        await prog.edit_text(text[:4000], reply_markup=_kb(*rows), parse_mode="HTML")
    except Exception:
        await msg.answer(text[:4000], reply_markup=_kb(*rows), parse_mode="HTML")


@router.callback_query(F.data.startswith("cz:open:"), IsAdmin())
async def cb_open(call: CallbackQuery):
    n = await asyncio.to_thread(cz.open_new_lessons, int(call.data.split(":")[2]))
    await call.answer(f"👁 Открыто уроков: {n}", show_alert=True)


@router.callback_query(F.data.startswith("cz:undo:"), IsAdmin())
async def cb_undo(call: CallbackQuery):
    run_id = int(call.data.split(":")[2])
    r = await asyncio.to_thread(cz.get_run, run_id)
    if not r:
        await call.answer("Загрузка не найдена.", show_alert=True)
        return
    await call.answer()
    await call.message.answer(
        f"↩️ <b>Отменить загрузку «{utils.escape_html(r.get('file_name') or '')}»?</b>\n\n"
        "Её страницы уберу из уроков, прежние конспекты верну из корзины, созданные ей пустые уроки и разделы "
        "удалю.", reply_markup=_kb([_btn("↩️ Да, отменить", f"cz:undo2:{run_id}")],
                                   [_btn("Нет, оставить", "na:zip")]), parse_mode="HTML")


@router.callback_query(F.data.startswith("cz:undo2:"), IsAdmin())
async def cb_undo2(call: CallbackQuery):
    res = await asyncio.to_thread(cz.undo_run, int(call.data.split(":")[2]), call.from_user.id)
    await call.answer()
    if res.get("error"):
        await call.message.edit_text(f"⚠️ {res['error']}", reply_markup=_kb([_btn("⬅️ К предметам", "na:home")]))
        return
    txt = (f"↩️ <b>Загрузка отменена</b>\n\nУбрано страниц: {res['pages']}\n"
           f"Возвращено прежних конспектов: {res['restored']}\n"
           f"Удалено пустых уроков: {res['lessons']}, разделов: {res['sections']}")
    if res["kept"]:
        txt += f"\nОставлено уроков, где уже что-то добавили: {res['kept']}"
    await call.message.edit_text(txt, reply_markup=_kb([_btn("⬅️ К предметам", "na:home")]), parse_mode="HTML")
