"""
«📦 Импорт и экспорт тестов» (v119) — сайт и мини-приложение. Логика — services/bulk_tests.

  GET  /admin/bulk                         страница: экспорт, шаблоны, промпт для ИИ, импорт, история загрузок
  GET  /admin/bulk/export                  ?subject=&section=&lesson=&tests=1,2&fmt=txt|json|xlsx|zip (&t= подпись)
  GET  /admin/bulk/export-link             подписанная ссылка на 15 минут (мини-приложение: Telegram.WebApp.downloadFile)
  POST /admin/bulk/export-send             бот присылает файл в личку
  GET  /admin/bulk/{template|example|prompt|instruction}.txt
  POST /admin/bulk/preview                 файл или текст → проверка, предпросмотр (ничего не меняет)
  GET  /admin/bulk/run/{id}                предпросмотр / ход импорта / итог
  POST /admin/bulk/run/{id}/apply          выполнить (в фоне, с процентом)
  GET  /admin/bulk/run/{id}/status         JSON: done/total/status
  GET  /admin/bulk/run/{id}/errors.txt     отчёт об ошибках
  GET  /admin/bulk/run/{id}/problems.txt   только тесты с ошибками — исправить и загрузить обратно
  POST /admin/bulk/run/{id}/rollback       откатить импорт
"""
import asyncio
import json
import logging
from urllib.parse import quote

from aiohttp import web

import config
import database as db
from services import bulk_tests as bt
from services import questions_export as qe
from webapp import learning

log = logging.getLogger(__name__)
FMT = {"txt": ("text/plain; charset=utf-8", "txt"), "json": ("application/json", "json"),
       "xlsx": ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "xlsx"),
       "zip": ("application/zip", "zip")}


def _disp(name: str) -> str:
    return f"attachment; filename=\"tests\"; filename*=UTF-8''{quote(name)}"


async def _render(request, ctx):
    from webapp import admin_hub
    return await admin_hub._render(request, "admin_bulk.html", ctx)


# ---------------------------------------------------------------- страница

def _page_sync(q) -> dict:
    bt.ensure_schema()
    subjects = [dict(r) for r in db.fetchall("SELECT id, title FROM subjects WHERE COALESCE(status,'active')<>'deleted' "
                                             "ORDER BY sort_order, id")]
    sel = int(q.get("subject") or 0) or None
    sections = [dict(r) for r in db.fetchall("SELECT id, title FROM sections WHERE subject_id=? ORDER BY sort_order, id",
                                             (sel,))] if sel else []
    sec_sel = int(q.get("section") or 0) or None
    lessons = [dict(r) for r in db.fetchall("SELECT id, title, test_id FROM lessons WHERE section_id=? "
                                            "ORDER BY sort_order, id", (sec_sel,))] if sec_sel else []
    runs = [dict(r) for r in db.fetchall("SELECT id, created_at, file_name, mode, status, summary FROM bulk_import_runs "
                                         "ORDER BY id DESC LIMIT 10")]
    for r in runs:
        try:
            r["sum"] = json.loads(r.get("summary") or "{}")
        except ValueError:
            r["sum"] = {}
    return {"subjects": subjects, "sel": sel, "sections": sections, "sec_sel": sec_sel, "lessons": lessons,
            "les_sel": int(q.get("lesson") or 0) or None, "runs": runs, "modes": bt.MODES,
            "prompt": bt.AI_PROMPT, "example": bt.EXAMPLE, "rules": bt.RULES}


async def page(request: web.Request) -> web.Response:
    await learning._require_admin(request)
    return await _render(request, await asyncio.to_thread(_page_sync, request.query))


# ---------------------------------------------------------------- экспорт

class _TgFetch:
    def __init__(self):
        self.bot = None

    async def __call__(self, file_id):
        if self.bot is None:
            from aiogram import Bot
            self.bot = Bot(token=config.BOT_TOKEN)
        return (await self.bot.download(file_id)).read()

    async def close(self):
        if self.bot is not None:
            try:
                await self.bot.session.close()
            except Exception:
                pass


def _tree_from_query(q) -> dict:
    tests = [int(x) for x in str(q.get("tests") or "").replace(";", ",").replace(" ", ",").split(",") if x.strip().isdigit()]
    return bt.export_tree(subject_id=int(q.get("subject") or 0) or None, section_id=int(q.get("section") or 0) or None,
                          lesson_id=int(q.get("lesson") or 0) or None, test_ids=tests or None)


async def build_export(q) -> tuple:
    fmt = q.get("fmt") if q.get("fmt") in FMT else "txt"
    tree = await asyncio.to_thread(_tree_from_query, q)
    if not tree.get("subjects"):
        return None
    if fmt == "txt":
        data = (await asyncio.to_thread(bt.to_text, tree)).encode("utf-8")
    elif fmt == "json":
        data = await asyncio.to_thread(bt.to_json, tree)
    elif fmt == "xlsx":
        data = await asyncio.to_thread(bt.to_xlsx, tree)
    else:
        fetch = _TgFetch()
        try:
            data = await bt.to_zip(tree, fetch)
        finally:
            await fetch.close()
    return data, bt.export_name(tree, FMT[fmt][1]), FMT[fmt][0], tree


async def _auth_export(request) -> int:
    tok = request.query.get("t")
    if tok:
        path = request.path + "?" + "&".join(f"{k}={request.query[k]}" for k in sorted(request.query) if k != "t")
        tg = qe.check_sig(path, tok)
        if tg:
            import utils
            if await asyncio.to_thread(utils.is_site_admin, tg):
                return tg
        raise web.HTTPForbidden(text="Ссылка устарела — нажмите «Скачать» ещё раз.")
    return await learning._require_admin(request)


async def export(request: web.Request) -> web.Response:
    actor = await _auth_export(request)
    res = await build_export(request.query)
    if not res:
        raise web.HTTPNotFound(text="Нечего выгружать: выберите предмет, раздел, урок или номера тестов.")
    data, name, ctype, tree = res
    _audit(actor, "bulk_export", name, {"q": dict(request.query)})
    return web.Response(body=data, headers={"Content-Type": ctype, "Content-Disposition": _disp(name),
                                            "Cache-Control": "no-store"})


async def export_link(request: web.Request) -> web.Response:
    tg = await learning._require_admin(request)
    keys = {k: request.query[k] for k in sorted(request.query)}
    path = "/admin/bulk/export?" + "&".join(f"{k}={v}" for k, v in keys.items())
    base = await asyncio.to_thread(learning._site_url_sync)
    return web.json_response({"url": f"{base}{path}&t={qe.sign(path, tg)}",
                              "file_name": f"tests.{keys.get('fmt', 'txt')}"})


async def export_send(request: web.Request) -> web.Response:
    tg = await learning._require_admin(request)
    post = await request.post()
    res = await build_export(post)
    if not res:
        return web.json_response({"ok": False, "error": "Нечего выгружать"})
    data, name, _ct, tree = res
    if len(data) > 49 * 1024 * 1024:
        return web.json_response({"ok": False, "error": "Файл больше 50 МБ — скачайте его на сайте."})
    from aiogram import Bot
    from aiogram.types import BufferedInputFile
    bot = Bot(token=config.BOT_TOKEN)
    try:
        await bot.send_document(tg, BufferedInputFile(data, filename=name), caption=f"📦 {name}")
    except Exception as e:
        log.warning("bulk export send: %s", e)
        return web.json_response({"ok": False, "error": "Бот не смог отправить файл. Напишите боту /start."})
    finally:
        await bot.session.close()
    return web.json_response({"ok": True})


async def static_txt(request: web.Request) -> web.Response:
    await learning._require_admin(request)
    kind = request.match_info["kind"]
    text, name = {"template": (bt.TEMPLATE, "Шаблон импорта тестов.txt"),
                  "example": (bt.EXAMPLE, "Пример импорта тестов.txt"),
                  "prompt": (bt.AI_PROMPT, "Промпт для ИИ — импорт тестов.txt"),
                  "instruction": (bt.INSTRUCTION, "Инструкция по импорту.txt")}[kind]
    return web.Response(body=text.encode("utf-8"), headers={"Content-Type": "text/plain; charset=utf-8",
                                                            "Content-Disposition": _disp(name)})


# ---------------------------------------------------------------- импорт

def _load_run(run_id: int) -> tuple:
    got = bt.load_run(run_id)
    if not got:
        raise web.HTTPNotFound(text="Загрузка не найдена")
    return got


async def preview(request: web.Request) -> web.Response:
    actor = await learning._require_admin(request)
    post = await request.post()
    mode = post.get("mode") if post.get("mode") in bt.MODES else "upsert"
    if mode == "replace" and post.get("confirm_replace") != "1":
        raise web.HTTPFound("/admin/bulk?error=" + quote("Для полной замены поставьте галочку подтверждения."))
    allow_create = post.get("allow_create") == "1"
    f = post.get("file")
    if f is not None and hasattr(f, "file"):
        name, data = f.filename or "file.txt", f.file.read()
    else:
        name, data = "Вставленный текст.txt", (post.get("text") or "").encode("utf-8")
    if not data.strip():
        raise web.HTTPFound("/admin/bulk?error=" + quote("Выберите файл или вставьте текст."))
    tree, images = await asyncio.to_thread(bt.parse_upload, name, data)
    if not tree.get("subjects") and not tree.get("errors"):
        raise web.HTTPFound("/admin/bulk?error=" + quote("В файле не нашёл ни одного предмета (строка «ПРЕДМЕТ: …»)."))
    rid = await asyncio.to_thread(bt.create_run, actor, name, tree, images, mode, allow_create)
    _audit(actor, "bulk_preview", name, {"run": rid, "mode": mode})
    raise web.HTTPFound(f"/admin/bulk/run/{rid}")


def _plan_sync(run_id: int) -> tuple:
    got = bt.plan_run(run_id)
    if not got:
        raise web.HTTPNotFound(text="Загрузка не найдена")
    return got


def _sum(p) -> dict:
    return bt.run_summary(p)


async def run_page(request: web.Request) -> web.Response:
    await learning._require_admin(request)
    rid = int(request.match_info["run_id"])
    r, tree, images, p = await asyncio.to_thread(_plan_sync, rid)
    try:
        rep = json.loads(r.get("report") or "{}")
    except ValueError:
        rep = {}
    return await _render(request, {"run": r, "sum": _sum(p), "errors": p["errors"][:80], "n_errors": len(p["errors"]),
                                   "warns": p["warns"][:30], "report": rep, "mode_name": bt.MODES.get(r["mode"], r["mode"]),
                                   "subjects": [], "modes": bt.MODES})


def _apply_sync(run_id: int, actor: int) -> None:
    res = bt.apply_run(run_id, actor)
    if res is not None:
        r = db.fetchone("SELECT file_name FROM bulk_import_runs WHERE id=?", (run_id,)) or {}
        _audit(actor, "bulk_import", r.get("file_name") or "", {"run": run_id,
                                                              "result": {k: v for k, v in res.items()
                                                                         if k not in ("errors", "warns")}})


async def run_apply(request: web.Request) -> web.Response:
    actor = await learning._require_admin(request)
    rid = int(request.match_info["run_id"])
    loop = asyncio.get_running_loop()
    loop.run_in_executor(None, _apply_sync, rid, actor)
    await asyncio.sleep(0.3)
    raise web.HTTPFound(f"/admin/bulk/run/{rid}")


async def run_status(request: web.Request) -> web.Response:
    await learning._require_admin(request)
    r = await asyncio.to_thread(db.fetchone, "SELECT status, done, total FROM bulk_import_runs WHERE id=?",
                                (int(request.match_info["run_id"]),))
    return web.json_response(dict(r) if r else {"status": "none"})


async def run_errors(request: web.Request) -> web.Response:
    await learning._require_admin(request)
    r, tree, images, p = await asyncio.to_thread(_plan_sync, int(request.match_info["run_id"]))
    return web.Response(body=bt.error_report(p).encode("utf-8"),
                        headers={"Content-Type": "text/plain; charset=utf-8",
                                 "Content-Disposition": _disp(f"Отчёт об ошибках импорта {r['id']}.txt")})


async def run_problems(request: web.Request) -> web.Response:
    await learning._require_admin(request)
    rid = int(request.match_info["run_id"])
    text = await asyncio.to_thread(bt.problems_text, rid)
    if text is None:
        raise web.HTTPNotFound(text="Загрузка не найдена")
    return web.Response(body=text.encode("utf-8"), headers={"Content-Type": "text/plain; charset=utf-8",
                                                            "Content-Disposition": _disp(f"Проблемные задания {rid}.txt")})


async def run_rollback(request: web.Request) -> web.Response:
    actor = await learning._require_admin(request)
    rid = int(request.match_info["run_id"])
    out = await asyncio.to_thread(bt.rollback_run, rid)
    if out is None:
        raise web.HTTPFound(f"/admin/bulk/run/{rid}?error=" + quote("Откатить можно только выполненный импорт."))
    _audit(actor, "bulk_rollback", f"импорт {rid}", out)
    msg = f"Импорт откатан: возвращено {out['restored']}, удалено созданное {out['deleted']}."
    if out["kept"]:
        msg += f" Оставлено {out['kept']}: на них уже есть ответы учеников."
    raise web.HTTPFound(f"/admin/bulk/run/{rid}?message=" + quote(msg))


async def run_cancel(request: web.Request) -> web.Response:
    await learning._require_admin(request)
    rid = int(request.match_info["run_id"])
    await asyncio.to_thread(bt.cancel_run, rid)
    raise web.HTTPFound("/admin/bulk?message=" + quote("Загрузка отменена — ничего не изменено."))


def _audit(actor, action, title, details) -> None:
    try:
        from services import trash
        trash.audit(actor, "", "site", action, "tests", title, None, json.dumps(details, ensure_ascii=False)[:900])
    except Exception:
        pass


def register_routes(app: web.Application) -> None:
    r = app.router
    r.add_get("/admin/bulk", page)
    r.add_get("/admin/bulk/export", export)
    r.add_get("/admin/bulk/export-link", export_link)
    r.add_post("/admin/bulk/export-send", export_send)
    r.add_get(r"/admin/bulk/{kind:template|example|prompt|instruction}.txt", static_txt)
    r.add_post("/admin/bulk/preview", preview)
    r.add_get(r"/admin/bulk/run/{run_id:\d+}", run_page)
    r.add_post(r"/admin/bulk/run/{run_id:\d+}/apply", run_apply)
    r.add_get(r"/admin/bulk/run/{run_id:\d+}/status", run_status)
    r.add_get(r"/admin/bulk/run/{run_id:\d+}/errors.txt", run_errors)
    r.add_get(r"/admin/bulk/run/{run_id:\d+}/problems.txt", run_problems)
    r.add_post(r"/admin/bulk/run/{run_id:\d+}/rollback", run_rollback)
    r.add_post(r"/admin/bulk/run/{run_id:\d+}/cancel", run_cancel)
