"""
Скачать вопросы урока или раздела ZIP / TXT (v115) — сайт и мини-приложение, только админ.

  GET  /admin/learn/sections/{id}/questions.zip | .txt
  GET  /admin/learn/lessons/{id}/questions.zip  | .txt
  GET  /admin/learn/export/link?scope=section|lesson&id=&fmt=zip|txt  → подписанная ссылка на 15 минут:
       в мини-приложении файл скачивает сам Telegram (Telegram.WebApp.downloadFile), у него нет куки входа
  POST /admin/learn/export/send  (scope, id, fmt) → бот присылает файл админу в личку (надёжно на любом телефоне)
"""
import asyncio
import logging
from urllib.parse import quote

from aiohttp import web

import config
from services import questions_export as qe
from webapp import learning

log = logging.getLogger(__name__)


class _TgFetch:
    """Картинки вопросов из Telegram — одним временным ботом на всю выгрузку."""

    def __init__(self):
        self.bot = None

    async def __call__(self, file_id: str) -> bytes:
        if self.bot is None:
            from aiogram import Bot
            self.bot = Bot(token=config.BOT_TOKEN)
        buf = await self.bot.download(file_id)
        return buf.read()

    async def close(self):
        if self.bot is not None:
            try:
                await self.bot.session.close()
            except Exception:
                pass


async def build(scope: str, obj_id: int, fmt: str):
    """(байты, имя файла, сводка) или None."""
    if fmt == "txt":
        fn = qe.section_txt_file if scope == "section" else qe.lesson_txt_file
        return await asyncio.to_thread(fn, obj_id)
    fetch = _TgFetch()
    try:
        if scope == "section":
            return await qe.section_zip(obj_id, fetch)
        return await qe.lesson_zip(obj_id, fetch)
    finally:
        await fetch.close()


async def _auth(request: web.Request) -> int:
    """Админ по входу на сайт — или подписанная ссылка (мини-приложение)."""
    tok = request.query.get("t")
    if tok:
        tg_id = qe.check_sig(request.path, tok)
        if tg_id:
            import utils
            if await asyncio.to_thread(utils.is_site_admin, tg_id):
                return tg_id
        raise web.HTTPForbidden(text="Ссылка устарела — нажмите «Скачать» ещё раз.")
    return await learning._require_admin(request)


def _disposition(name: str) -> str:
    return f"attachment; filename=\"questions\"; filename*=UTF-8''{quote(name)}"


async def download(request: web.Request) -> web.Response:
    await _auth(request)
    scope = request.match_info["scope"]
    obj_id = int(request.match_info["obj_id"])
    fmt = request.match_info["fmt"]
    res = await build("section" if scope == "sections" else "lesson", obj_id, fmt)
    if not res:
        raise web.HTTPNotFound(text="Не найдено")
    data, name, _stat = res
    ctype = "application/zip" if fmt == "zip" else "text/plain; charset=utf-8"
    return web.Response(body=data, headers={"Content-Type": ctype, "Content-Disposition": _disposition(name),
                                            "Cache-Control": "no-store"})


def _path(scope: str, obj_id: int, fmt: str) -> str:
    return f"/admin/learn/{'sections' if scope == 'section' else 'lessons'}/{int(obj_id)}/questions.{fmt}"


async def link(request: web.Request) -> web.Response:
    tg_id = await learning._require_admin(request)
    scope = request.query.get("scope", "lesson")
    fmt = "txt" if request.query.get("fmt") == "txt" else "zip"
    obj_id = int(request.query.get("id", "0") or 0)
    p = _path(scope, obj_id, fmt)
    base = await asyncio.to_thread(learning._site_url_sync)
    name_src = (qe.section_info(obj_id) if scope == "section" else qe.lesson_info(obj_id)) or {}
    prefix = "Вопросы раздела — " if scope == "section" else "Вопросы — "
    name = f"{prefix}{qe._safe(name_src.get('title'))}.{fmt}"
    return web.json_response({"url": f"{base}{p}?t={qe.sign(p, tg_id)}", "file_name": name})


async def send(request: web.Request) -> web.Response:
    tg_id = await learning._require_admin(request)
    data = await request.post()
    scope = "section" if data.get("scope") == "section" else "lesson"
    fmt = "txt" if data.get("fmt") == "txt" else "zip"
    obj_id = int(data.get("id") or 0)
    res = await build(scope, obj_id, fmt)
    if not res:
        return web.json_response({"ok": False, "error": "Не найдено"}, status=404)
    blob, name, stat = res
    if len(blob) > 49 * 1024 * 1024:
        return web.json_response({"ok": False, "error": "Файл больше 50 МБ — Telegram его не примет. Скачайте на сайте."})
    from aiogram import Bot
    from aiogram.types import BufferedInputFile
    bot = Bot(token=config.BOT_TOKEN)
    try:
        cap = f"📥 {name}\nВопросов: {stat.get('questions', 0)}"
        if stat.get("images") is not None and fmt == "zip":
            cap += f", картинок: {stat.get('images', 0)}"
        if stat.get("missed"):
            cap += f" (не скачались: {stat['missed']})"
        await bot.send_document(tg_id, BufferedInputFile(blob, filename=name), caption=cap)
    except Exception as e:
        log.warning("выгрузка вопросов в Telegram: %s", e)
        return web.json_response({"ok": False, "error": "Бот не смог отправить файл. Напишите боту /start и повторите."})
    finally:
        try:
            await bot.session.close()
        except Exception:
            pass
    try:
        from services import trash
        trash.audit(tg_id, None, "site", "export_questions", scope, name, obj_id, f"{fmt}, вопросов {stat.get('questions')}")
    except Exception:
        pass
    return web.json_response({"ok": True, "text": f"Отправлено в Telegram: {name}"})


def register_routes(app: web.Application) -> None:
    app.router.add_get(r"/admin/learn/{scope:sections|lessons}/{obj_id:\d+}/questions.{fmt:zip|txt}", download)
    app.router.add_get("/admin/learn/export/link", link)
    app.router.add_post("/admin/learn/export/send", send)
