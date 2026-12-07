"""
«📦 Импорт / экспорт тестов» в боте (v119): то же, что /admin/bulk на сайте и в мини-приложении.

  bk:home            меню: выгрузить предмет, шаблон, пример, промпт для ИИ, инструкция, загрузить файл
  bk:exp / bk:es:<id> / bk:ef:<id>:<fmt>   выгрузка предмета файлом (TXT / ZIP с картинками / Excel / JSON)
  bk:doc:<kind>      шаблон / пример / промпт / инструкция — файлом
  bk:imp             ждём файл (.txt .zip .xlsx .json) или текст
  bk:m:<run>         сменить режим загрузки
  bk:go:<run>        выполнить (полная замена — со вторым подтверждением bk:gg:<run>)
  bk:er:<run> / bk:pr:<run>   отчёт об ошибках / проблемные задания — файлом
  bk:rb:<run>        откатить, bk:x:<run> — отменить

Логика и проверки — services/bulk_tests (общие с сайтом). До «✅ Импортировать» в базе ничего не меняется.
"""
import asyncio
import io
import logging

from aiogram import Bot, F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (BufferedInputFile, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message,
                           WebAppInfo)

import utils
from services import bulk_tests as bt

router = Router(name="bulk_tests")
log = logging.getLogger(__name__)
esc = utils.escape_html
MAX_FILE = 20 * 1024 * 1024          # больше бот скачать не может (ограничение Telegram)
FMT_NAMES = {"txt": "📄 TXT", "zip": "🗜 ZIP с картинками", "xlsx": "📊 Excel", "json": "🧾 JSON"}
MODE_ORDER = ["upsert", "add", "update", "skip_same", "replace"]


class BulkStates(StatesGroup):
    waiting_file = State()


def allowed(uid: int) -> bool:
    """Как на сайте: владелец, бот-админ полного уровня или админ сайта."""
    try:
        return utils.admin_level(uid) >= 3 or utils.is_site_admin(uid)
    except Exception:
        return False


def _b(text, data):
    return InlineKeyboardButton(text=text, callback_data=data)


def _kb(rows):
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _deny(call: CallbackQuery) -> bool:
    if not await asyncio.to_thread(allowed, call.from_user.id):
        await call.answer("Только для админов.", show_alert=True)
        return True
    return False


def _home_kb():
    rows = [[_b("📤 Выгрузить предмет (шаблон с вашими уроками)", "bk:exp")],
            [_b("📥 Загрузить файл с тестами", "bk:imp")],
            [_b("📄 Пустой шаблон", "bk:doc:template"), _b("📄 Заполненный пример", "bk:doc:example")],
            [_b("🤖 Промпт для ИИ", "bk:doc:prompt"), _b("📘 Инструкция", "bk:doc:instruction")]]
    try:
        from webapp.learning import _site_url_sync
        rows.append([InlineKeyboardButton(text="🌐 Открыть в мини-приложении",
                                          web_app=WebAppInfo(url=f"{_site_url_sync()}/admin/bulk"))])
    except Exception:
        pass
    rows.append([_b("⬅️ Назад", "m:admin")])
    return _kb(rows)


HOME_TEXT = ("📦 <b>Импорт и экспорт тестов</b>\n\n"
             "Целый предмет одним файлом: разделы, уроки, ДЗ и тесты без урока.\n\n"
             "<b>Как исправить много тестов сразу</b>\n"
             "1. «📤 Выгрузить предмет» — бот пришлёт файл: все ваши разделы и уроки с названиями и метками "
             "<code>[id]</code>. У уроков без ДЗ — пустое место для вопросов.\n"
             "2. Отдайте этот файл ИИ вместе со своими тестами и «🤖 Промптом». ИИ впишет вопросы под нужные уроки "
             "(или исправьте файл сами).\n"
             "3. «📥 Загрузить файл» — бот покажет, что изменится. В базе ничего не меняется до кнопки "
             "«✅ Импортировать».\n\n"
             "Метки <code>[id:…]</code> в файле не трогайте: по ним всё встанет на свои места, без дублей.\n"
             "Ответы учеников не теряются: у вопроса с ответами новая версия, старая — в архиве.")


@router.callback_query(F.data == "bk:home")
async def cb_home(call: CallbackQuery, state: FSMContext):
    if await _deny(call):
        return
    await state.clear()
    try:
        await call.message.edit_text(HOME_TEXT, reply_markup=_home_kb(), parse_mode="HTML")
    except Exception:
        await call.message.answer(HOME_TEXT, reply_markup=_home_kb(), parse_mode="HTML")
    await call.answer()


# ───────────────────────── выгрузка ─────────────────────────

def _subjects_sync():
    import database as db
    return [dict(r) for r in db.fetchall("SELECT id, title FROM subjects WHERE COALESCE(status,'active')<>'deleted' "
                                         "ORDER BY sort_order, id LIMIT 60")]


@router.callback_query(F.data == "bk:exp")
async def cb_export(call: CallbackQuery):
    if await _deny(call):
        return
    subs = await asyncio.to_thread(_subjects_sync)
    rows = [[_b(f"📚 {s['title'][:40]}", f"bk:es:{s['id']}")] for s in subs]
    rows.append([_b("⬅️ Назад", "bk:home")])
    await call.message.edit_text("📤 <b>Какой предмет выгрузить?</b>\n\nРазделы, уроки, ДЗ и тесты без урока — "
                                 "одним файлом.", reply_markup=_kb(rows), parse_mode="HTML")
    await call.answer()


@router.callback_query(F.data.startswith("bk:es:"))
async def cb_export_subject(call: CallbackQuery):
    if await _deny(call):
        return
    sid = int(call.data.split(":")[2])
    rows = [[_b(FMT_NAMES["txt"], f"bk:ef:{sid}:txt"), _b(FMT_NAMES["zip"], f"bk:ef:{sid}:zip")],
            [_b(FMT_NAMES["xlsx"], f"bk:ef:{sid}:xlsx"), _b(FMT_NAMES["json"], f"bk:ef:{sid}:json")],
            [_b("⬅️ Назад", "bk:exp")]]
    await call.message.edit_text("📤 <b>В каком виде?</b>\n\n"
                                 "• TXT — удобно править самому и отдавать ИИ\n"
                                 "• ZIP — TXT и картинки вопросов\n"
                                 "• Excel — вопрос в строке\n"
                                 "• JSON — для программ", reply_markup=_kb(rows), parse_mode="HTML")
    await call.answer()


async def _fetch_tg(bot: Bot):
    async def f(file_id):
        buf = io.BytesIO()
        tg_file = await bot.get_file(file_id)
        await bot.download_file(tg_file.file_path, destination=buf)
        return buf.getvalue()
    return f


@router.callback_query(F.data.startswith("bk:ef:"))
async def cb_export_file(call: CallbackQuery, bot: Bot):
    if await _deny(call):
        return
    _, _, sid, fmt = call.data.split(":")
    await call.answer("Собираю файл…")
    tree = await asyncio.to_thread(bt.export_tree, int(sid))
    if not tree.get("subjects"):
        await call.message.answer("Предмет не найден.")
        return
    if fmt == "zip":
        data = await bt.to_zip(tree, await _fetch_tg(bot))
    elif fmt == "xlsx":
        data = await asyncio.to_thread(bt.to_xlsx, tree)
    elif fmt == "json":
        data = await asyncio.to_thread(bt.to_json, tree)
    else:
        fmt = "txt"
        data = (await asyncio.to_thread(bt.to_text, tree)).encode("utf-8")
    name = bt.export_name(tree, fmt)
    if len(data) > 49 * 1024 * 1024:
        await call.message.answer("Файл больше 50 МБ — Telegram такой не пропустит. Скачайте его на сайте или в "
                                  "мини-приложении: «🌐 Открыть в мини-приложении».")
        return
    nq = sum(len(t.get("questions") or []) for s in tree["subjects"] for sec in s["sections"]
             for l in sec["lessons"] for t in l["tests"]) + sum(len(t.get("questions") or [])
                                                                 for s in tree["subjects"] for t in s["standalone"])
    await call.message.answer_document(BufferedInputFile(data, filename=name),
                                       caption=f"📦 {esc(name)}\nВопросов: {nq}\n\nЭто шаблон вашего предмета: все "
                                               f"разделы и уроки с [id]. Отдайте его ИИ со своими тестами и промптом "
                                               f"(или исправьте сами) и пришлите обратно через «📥 Загрузить файл» — "
                                               f"каждое ДЗ встанет в свой урок.",
                                       parse_mode="HTML")
    _audit(call.from_user.id, "bulk_export", name, f"bot, subject {sid}, {fmt}")


@router.callback_query(F.data.startswith("bk:doc:"))
async def cb_doc(call: CallbackQuery):
    if await _deny(call):
        return
    kind = call.data.split(":")[2]
    text, name = {"template": (bt.TEMPLATE, "Шаблон импорта тестов.txt"),
                  "example": (bt.EXAMPLE, "Пример импорта тестов.txt"),
                  "prompt": (bt.AI_PROMPT, "Промпт для ИИ — импорт тестов.txt"),
                  "instruction": (bt.INSTRUCTION, "Инструкция по импорту.txt")}.get(kind, (None, None))
    if not text:
        await call.answer()
        return
    cap = {"prompt": "🤖 Скопируйте этот текст в ИИ (ChatGPT и др.) и приложите свои тесты. Ответ ИИ "
                     "сохраните в .txt и пришлите сюда через «📥 Загрузить файл»."}.get(kind, "")
    await call.message.answer_document(BufferedInputFile(text.encode("utf-8"), filename=name), caption=cap or None)
    await call.answer()


# ───────────────────────── загрузка ─────────────────────────

@router.callback_query(F.data == "bk:imp")
async def cb_import(call: CallbackQuery, state: FSMContext):
    if await _deny(call):
        return
    await state.set_state(BulkStates.waiting_file)
    await call.message.answer("📥 Пришлите файл с тестами: <b>.txt</b>, <b>.zip</b> (TXT и папка images), "
                              "<b>.xlsx</b> или <b>.json</b>. Можно просто вставить текст сообщением.\n\n"
                              "Сначала покажу, что изменится, — в базе ничего не поменяется до подтверждения.\n"
                              "/cancel — отмена.", parse_mode="HTML")
    await call.answer()


@router.message(BulkStates.waiting_file, F.text == "/cancel")
async def msg_cancel(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("Отменено.", reply_markup=_kb([[_b("📦 Импорт и экспорт", "bk:home")]]))


@router.message(BulkStates.waiting_file, F.document)
async def msg_file(message: Message, state: FSMContext, bot: Bot):
    if not await asyncio.to_thread(allowed, message.from_user.id):
        return
    doc = message.document
    if (doc.file_size or 0) > MAX_FILE:
        await message.answer("Файл больше 20 МБ — бот такой не скачает. Загрузите его на сайте: «🌐 Открыть "
                             "в мини-приложении».")
        return
    buf = io.BytesIO()
    try:
        tg_file = await bot.get_file(doc.file_id)
        await bot.download_file(tg_file.file_path, destination=buf)
    except Exception as e:
        log.warning("bulk: скачать файл: %s", e)
        await message.answer("Не получилось скачать файл. Попробуйте ещё раз.")
        return
    await state.clear()
    await _preview(message, doc.file_name or "file.txt", buf.getvalue())


@router.message(BulkStates.waiting_file, F.text)
async def msg_text(message: Message, state: FSMContext):
    if not await asyncio.to_thread(allowed, message.from_user.id):
        return
    if "ПРЕДМЕТ" not in (message.text or "").upper():
        await message.answer("В тексте нет строки «ПРЕДМЕТ: …». Пришлите файл или текст по шаблону. /cancel — отмена.")
        return
    await state.clear()
    await _preview(message, "Текст из сообщения.txt", message.text.encode("utf-8"))


async def _preview(message: Message, name: str, data: bytes):
    tree, images = await asyncio.to_thread(bt.parse_upload, name, data)
    if not tree.get("subjects") and not tree.get("errors"):
        await message.answer("В файле не нашёл ни одного предмета (строка «ПРЕДМЕТ: …»).")
        return
    rid = await asyncio.to_thread(bt.create_run, message.from_user.id, name, tree, images, "upsert", True)
    _audit(message.from_user.id, "bulk_preview", name, f"bot, run {rid}")
    text, kb = await asyncio.to_thread(_preview_view, rid)
    await message.answer(text, reply_markup=kb, parse_mode="HTML")


def _preview_view(rid: int) -> tuple:
    got = bt.plan_run(rid)
    if not got:
        return "Загрузка не найдена.", None
    r, tree, images, p = got
    s = bt.run_summary(p)
    lines = [f"🔎 <b>Предпросмотр загрузки №{rid}</b>", f"Файл: {esc(r['file_name'] or '')}",
             "В базе пока ничего не изменено.", "",
             f"В файле: предметов {s['subjects']}, разделов {s['sections']}, уроков {s['lessons']}, "
             f"ДЗ {s['homework']}, тестов без урока {s['tests']}, вопросов {s['questions']}.", "",
             "<b>Будет:</b>",
             f"• новых: разделов {s['new']['section']}, уроков {s['new']['lesson']}, тестов {s['new']['test']}, "
             f"вопросов {s['created']}" + (f", предметов {s['new']['subject']}" if s['new']['subject'] else ""),
             f"• обновится: вопросов {s['updated']}, тестов {s['upd']['test']}, уроков {s['upd']['lesson']}",
             f"• без изменений: {s['same']}" + (f", пропущено: {s['skipped']}" if s['skipped'] else "")
             + (f", пустых мест для ДЗ: {s['empty']}" if s.get('empty') else "")]
    if s.get("places"):
        lines += ["", "<b>Куда ляжет:</b>"]
        for pl in s["places"][:12]:
            what = ("новое ДЗ" if pl["new_test"] else "ДЗ") if pl["where"] != "Тесты без урока" else \
                ("новый тест" if pl["new_test"] else "тест")
            nums = ", ".join(x for x in (f"+{pl['new']} вопр." if pl["new"] else "",
                                         f"✏️ {pl['upd']}" if pl["upd"] else "",
                                         f"в архив {pl['arch']}" if pl["arch"] else "") if x)
            lines.append(f"• {esc(pl['where'])} — {what} «{esc(pl['test'][:50])}»" + (f": {nums}" if nums else ""))
        if len(s["places"]) > 12:
            lines.append(f"… и ещё {len(s['places']) - 12} — подробно в мини-приложении")
    if s.get("versioned"):
        lines.append(f"• новых версий вопросов: {s['versioned']} (у старых есть ответы учеников — они в архиве "
                     f"при прошлых попытках)")
    if s.get("archived"):
        lines.append(f"• уйдут в архив (полная замена): {s['archived']}")
    if p["errors"]:
        lines += ["", f"⚠️ <b>Ошибок: {len(p['errors'])}</b> в {s['tests_with_errors']} тест(ах). Такие тесты "
                      f"пропускаются целиком, остальное загрузится:"]
        for e in p["errors"][:8]:
            ln = f" (строка {e['line']})" if e.get("line") else ""
            lines.append(f"• {esc(e['where'])}{ln}: {esc(e['msg'])}")
        if len(p["errors"]) > 8:
            lines.append(f"… и ещё {len(p['errors']) - 8} — в отчёте")
    if p["warns"]:
        lines.append(f"\nПредупреждений: {len(p['warns'])} (в отчёте)")
    lines += ["", f"Режим: <b>{esc(bt.MODES.get(r['mode'], r['mode']))}</b>"]
    rows = []
    if r["status"] == "preview":
        nothing = not (s["created"] or s["updated"] or s["archived"] or any(s["new"].values())
                       or any(s["upd"].values()))
        if not nothing:
            rows.append([_b("✅ Импортировать", f"bk:go:{rid}")])
        else:
            lines.append("\nМенять нечего — всё уже как в файле.")
        rows.append([_b("🔁 Сменить режим", f"bk:m:{rid}")])
    if p["errors"] or p["warns"]:
        rows.append([_b("📄 Отчёт об ошибках", f"bk:er:{rid}"), _b("🧩 Проблемные задания", f"bk:pr:{rid}")])
    if r["status"] == "preview":
        rows.append([_b("❌ Отмена", f"bk:x:{rid}")])
    return "\n".join(lines)[:4000], _kb(rows)


@router.callback_query(F.data.startswith("bk:m:"))
async def cb_mode(call: CallbackQuery):
    if await _deny(call):
        return
    rid = int(call.data.split(":")[2])
    got = await asyncio.to_thread(bt.load_run, rid)
    if not got or got[0]["status"] != "preview":
        await call.answer("Эта загрузка уже не в предпросмотре.", show_alert=True)
        return
    cur = got[0]["mode"]
    nxt = MODE_ORDER[(MODE_ORDER.index(cur) + 1) % len(MODE_ORDER)] if cur in MODE_ORDER else "upsert"
    await asyncio.to_thread(bt.set_mode, rid, nxt)
    text, kb = await asyncio.to_thread(_preview_view, rid)
    await call.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    await call.answer(bt.MODES[nxt][:190])


@router.callback_query(F.data.startswith("bk:go:"))
async def cb_go(call: CallbackQuery, bot: Bot):
    if await _deny(call):
        return
    rid = int(call.data.split(":")[2])
    got = await asyncio.to_thread(bt.load_run, rid)
    if not got or got[0]["status"] != "preview":
        await call.answer("Эта загрузка уже выполнена или отменена.", show_alert=True)
        return
    if got[0]["mode"] == "replace":
        await call.message.answer("⚠️ <b>Полная замена.</b> В загруженных тестах вопросы, которых нет в файле, "
                                  "уйдут в архив (ответы учеников сохранятся). Продолжить?",
                                  reply_markup=_kb([[_b("✅ Да, заменить", f"bk:gg:{rid}"), _b("❌ Нет", "bk:noop")]]),
                                  parse_mode="HTML")
        await call.answer()
        return
    await _run(call, bot, rid)


@router.callback_query(F.data.startswith("bk:gg:"))
async def cb_go_confirmed(call: CallbackQuery, bot: Bot):
    if await _deny(call):
        return
    await _run(call, bot, int(call.data.split(":")[2]))


@router.callback_query(F.data == "bk:noop")
async def cb_noop(call: CallbackQuery):
    await call.answer("Хорошо, ничего не меняю.")
    try:
        await call.message.delete()
    except Exception:
        pass


async def _run(call: CallbackQuery, bot: Bot, rid: int):
    await call.answer("Начинаю…")
    msg = await call.message.answer(f"⏳ Импорт №{rid}: 0%")
    task = asyncio.get_running_loop().run_in_executor(None, bt.apply_run, rid, call.from_user.id)
    last = ""
    while not task.done():
        await asyncio.sleep(2)
        import database as db
        r = await asyncio.to_thread(db.fetchone, "SELECT done, total FROM bulk_import_runs WHERE id=?", (rid,))
        if r and r["total"]:
            txt = f"⏳ Импорт №{rid}: {int(100 * r['done'] / r['total'])}%"
            if txt != last:
                last = txt
                try:
                    await msg.edit_text(txt)
                except Exception:
                    pass
    res = await task
    if res is None:
        await msg.edit_text("Эта загрузка уже выполняется или выполнена.")
        return
    if res.get("error"):
        await msg.edit_text(f"⚠️ Импорт прервался: {esc(res['error'])}\nСделанное можно откатить.",
                            reply_markup=_kb([[_b("↩️ Откатить", f"bk:rb:{rid}")]]), parse_mode="HTML")
        return
    c, u = res["created"], res["updated"]
    lines = [f"✅ <b>Импорт №{rid} выполнен</b>", "",
             f"Создано: предметов {c['subject']}, разделов {c['section']}, уроков {c['lesson']}, тестов {c['test']}, "
             f"вопросов {c['question']}",
             f"Обновлено: уроков {u['lesson']}, тестов {u['test']}, вопросов {u['question']}",
             f"Без изменений: {res['same']}, пропущено: {res['skipped']}, новых версий: {res['versioned']}, "
             f"в архив: {res['archived']}"]
    if res.get("errors"):
        lines.append(f"Не загружено из-за ошибок: {len(res['errors'])} — «🧩 Проблемные задания»")
    if c["lesson"]:
        lines.append("\nНовые уроки созданы закрытыми — откройте их, когда добавите конспект.")
    lines.append("\nБот, сайт и мини-приложение уже видят изменения.")
    rows = [[_b("↩️ Откатить импорт", f"bk:rb:{rid}")]]
    if res.get("errors"):
        rows.insert(0, [_b("🧩 Проблемные задания", f"bk:pr:{rid}"), _b("📄 Отчёт", f"bk:er:{rid}")])
    await msg.edit_text("\n".join(lines), reply_markup=_kb(rows), parse_mode="HTML")
    _audit(call.from_user.id, "bulk_import", f"импорт {rid}", "bot")


@router.callback_query(F.data.startswith("bk:er:"))
async def cb_errors(call: CallbackQuery):
    if await _deny(call):
        return
    rid = int(call.data.split(":")[2])
    text = await asyncio.to_thread(bt.errors_text, rid)
    if text is None:
        await call.answer("Загрузка не найдена.", show_alert=True)
        return
    await call.message.answer_document(BufferedInputFile(text.encode("utf-8"),
                                                         filename=f"Отчёт об ошибках импорта {rid}.txt"))
    await call.answer()


@router.callback_query(F.data.startswith("bk:pr:"))
async def cb_problems(call: CallbackQuery):
    if await _deny(call):
        return
    rid = int(call.data.split(":")[2])
    text = await asyncio.to_thread(bt.problems_text, rid)
    if text is None:
        await call.answer("Загрузка не найдена.", show_alert=True)
        return
    await call.message.answer_document(
        BufferedInputFile(text.encode("utf-8"), filename=f"Проблемные задания {rid}.txt"),
        caption="Только тесты с ошибками, с теми же метками [id]. Исправьте и загрузите — встанут на свои места.")
    await call.answer()


@router.callback_query(F.data.startswith("bk:x:"))
async def cb_cancel_run(call: CallbackQuery):
    if await _deny(call):
        return
    rid = int(call.data.split(":")[2])
    ok = await asyncio.to_thread(bt.cancel_run, rid)
    await call.message.edit_text("Загрузка отменена — ничего не изменено." if ok else "Эту загрузку уже не отменить.",
                                 reply_markup=_kb([[_b("📦 Импорт и экспорт", "bk:home")]]))
    await call.answer()


@router.callback_query(F.data.startswith("bk:rb:"))
async def cb_rollback(call: CallbackQuery):
    if await _deny(call):
        return
    rid = int(call.data.split(":")[2])
    out = await asyncio.to_thread(bt.rollback_run, rid)
    if out is None:
        await call.answer("Откатить можно только выполненный импорт (один раз).", show_alert=True)
        return
    text = f"↩️ Импорт №{rid} откатан: возвращено {out['restored']}, удалено созданное {out['deleted']}."
    if out["kept"]:
        text += f"\nОставлено {out['kept']}: на них уже отвечали ученики."
    await call.message.edit_text(text, reply_markup=_kb([[_b("📦 Импорт и экспорт", "bk:home")]]))
    _audit(call.from_user.id, "bulk_rollback", f"импорт {rid}", str(out))
    await call.answer()


def _audit(actor, action, title, details=""):
    try:
        from services import trash
        trash.audit(actor, "", "bot", action, "tests", title, None, details)
    except Exception:
        pass
