"""
Свой фон сайта кодом (v105): страница фона для рамки и админка «🎨 Фон сайта».
Логика — services/site_bg.py.
"""
import asyncio

import aiohttp_jinja2
from aiohttp import web

import utils
from services import site_bg as bg
from webapp import auth


async def bg_page(request: web.Request) -> web.Response:
    """Страница фона: открывается только внутри изолированной рамки (CSP sandbox — даже если открыть напрямую)."""
    slot = request.match_info["slot"]
    if slot not in bg.SLOTS:
        raise web.HTTPNotFound()
    doc = await asyncio.to_thread(bg.document, slot)
    return web.Response(text=doc, content_type="text/html", charset="utf-8", headers={
        "Content-Security-Policy": "sandbox allow-scripts",
        "Cache-Control": "public, max-age=86400",
        "X-Content-Type-Options": "nosniff",
    })


async def _admin(request: web.Request) -> int:
    tg_id = await auth.get_logged_in_tg_id(request)
    if tg_id is None:
        raise web.HTTPFound("/login?next=/admin/design")
    if not await asyncio.to_thread(utils.is_site_admin, tg_id):
        raise web.HTTPForbidden(text="Доступ только для администраторов")
    return tg_id


async def admin_page(request: web.Request) -> web.Response:
    await _admin(request)

    def _load():
        return {s: {"title": t, "meta": bg.meta(s), "code": bg.code(s)} for s, t in bg.SLOTS.items()}

    ctx = await auth.nav_context(request)
    ctx.update({"slots": await asyncio.to_thread(_load), "presets": bg.PRESETS, "prompt": bg.PROMPT,
                "fades": bg.FADES, "message": (request.query.get("message") or "")[:200]})
    return aiohttp_jinja2.render_template("admin_design.html", request, ctx)


async def admin_save(request: web.Request) -> web.Response:
    await _admin(request)
    slot = request.match_info["slot"]
    data = await request.post()

    def _do():
        err = bg.save(slot, data.get("code") or "") if (data.get("code") or "").strip() else ""
        bg.set_scope(slot, data.get("scope") or "all")
        bg.set_fade(slot, data.get("fade") or 0)
        return err

    err = await asyncio.to_thread(_do)
    raise web.HTTPFound("/admin/design?message=" + (err or "Фон сохранён") + f"#slot-{slot}")


async def admin_clear(request: web.Request) -> web.Response:
    await _admin(request)
    slot = request.match_info["slot"]
    await asyncio.to_thread(bg.clear, slot)
    raise web.HTTPFound(f"/admin/design?message=Фон убран, всё как было#slot-{slot}")


async def admin_preset(request: web.Request) -> web.Response:
    await _admin(request)
    slot, name = request.match_info["slot"], request.match_info["name"]
    err = await asyncio.to_thread(bg.apply_preset, slot, name)
    raise web.HTTPFound("/admin/design?message=" + (err or "Готовый фон включён") + f"#slot-{slot}")


def register_routes(app: web.Application) -> None:
    app.router.add_get("/bg/{slot:[a-z]+}", bg_page)
    app.router.add_get("/admin/design", admin_page)
    app.router.add_post("/admin/design/{slot:[a-z]+}/save", admin_save)
    app.router.add_post("/admin/design/{slot:[a-z]+}/clear", admin_clear)
    app.router.add_post("/admin/design/{slot:[a-z]+}/preset/{name:[a-z]+}", admin_preset)
