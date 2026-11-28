"""
Витрина (v104): отдельный сайт со своим адресом.

Тот же сервер и та же база, что у Smart ENT, но на адресе витрины:
  • своя главная (каталог курсов), страница курса, покупка по чеку Kaspi,
    вход по номеру телефона, «Мои курсы»;
  • урок открывается обычной страницей Smart ENT, но с шапкой витрины и
    правилом витрины: пробный урок — всем, остальные — купившим курс;
  • всё остальное Smart ENT (тесты каталога, Premium, кабинет, админка)
    по адресу витрины недоступно: переход ведёт на главную витрины.
Админка витрины — на Smart ENT: /admin/store (настройки, курсы, заявки, покупатели).
Предпросмотр без своего адреса: админ открывает /admin/store/preview.
"""
import asyncio
import logging
import re
import time

import aiohttp_jinja2
from aiohttp import web
from aiohttp_session import get_session

import config
import utils
from services import store_service as st
from webapp import auth

log = logging.getLogger(__name__)
PREVIEW_KEY = "store_preview"

# Куда ведут адреса Smart ENT, если их открыли на витрине
_REWRITE = (
    (re.compile(r"^/learn/?$"), "/"),
    (re.compile(r"^/learn/(\d+)(/.*)?$"), r"/course/\1"),
    (re.compile(r"^/login/?$"), "/enter"),
    (re.compile(r"^/register/?$"), "/signup"),
    (re.compile(r"^/logout/?$"), "/store/logout"),
    (re.compile(r"^/(cabinet|classes|premium|account)(/.*)?$"), "/my"),
)
# Что открыто на адресе витрины: её страницы, урок со всеми частями и файлы
_ALLOW = ("/course/", "/buy/", "/my", "/enter", "/signup", "/store/", "/bg/", "/learn/lesson/", "/learn/api/",
          "/learn/test/", "/interactive/", "/uploads/", "/static/", "/api/client-log", "/health", "/favicon")
# Части урока: пускаем, только если сам урок открыт по правилу витрины
_LESSON_PART = (
    re.compile(r"^/learn/lesson/(\d+)/(test|flashcards|study|zachet|zachet-cards|workbook)$"),
    re.compile(r"^/learn/api/(?:zachet|guest-test|flashcards|study)/(\d+)/"),
)


async def _preview_on(request: web.Request) -> bool:
    if "smartent_session" not in request.cookies:
        return False
    session = await get_session(request)
    if not session.get(PREVIEW_KEY):
        return False
    tg_id = await auth.get_logged_in_tg_id(request)
    return bool(tg_id) and await asyncio.to_thread(utils.is_site_admin, tg_id)


@web.middleware
async def store_middleware(request: web.Request, handler):
    # Адрес витрины в памяти (15 с): обычный запрос не ходит за ним в базу
    if time.monotonic() - st._HOST_CACHE["at"] <= 15:
        host_on = st.is_store_host(request.host)
    else:
        host_on = await asyncio.to_thread(st.is_store_host, request.host)
    # v106: витрина без своего домена — запрос пришёл через передатчик (второй сервис Railway).
    # Пометка сама по себе только включает витрину; IP покупателя берём, только если совпал ключ.
    mark = request.headers.get("X-Smartent-Store")
    if mark and not host_on:
        host_on = True
        key = await asyncio.to_thread(st.proxy_key)
        if mark == key:
            ip = (request.headers.get("X-Smartent-Client-IP") or "").strip()
            if ip:
                request["client_ip_override"] = ip[:64]
            fh = st.normalize_host(request.headers.get("X-Forwarded-Host") or "")
            if fh:
                request["store_public_host"] = fh
                # v107: адрес витрины не вписан — запоминаем адрес передатчика сам (ссылки в боте и письмах)
                if not await asyncio.to_thread(st.store_host):
                    await asyncio.to_thread(st.save_settings, {"store_host": fh})
    preview = False
    if not host_on:
        p = request.path
        if p.startswith(("/static/", "/uploads/", "/health")):
            return await handler(request)
        preview = await _preview_on(request)
        if not preview:
            if p in ("/", "/course", "/my") or p.startswith(("/course/", "/buy/", "/enter", "/signup", "/my/")):
                # Страницы витрины на адресе Smart ENT не показываем
                if p != "/":
                    raise web.HTTPFound("/")
            return await handler(request)
    token = st.set_active(True)
    try:
        request["store"] = True
        request["store_preview"] = preview
        path = request.path
        if preview and path.startswith("/admin/store"):
            return await handler(request)
        if path == "/":
            return await store_home(request)
        for rx, to in _REWRITE:
            if rx.match(path):
                target = rx.sub(to, path)
                qs = request.query_string
                raise web.HTTPFound(target + (("?" + qs) if qs and target in ("/enter", "/signup") else ""))
        if not path.startswith(_ALLOW):
            raise web.HTTPFound("/")
        for rx in _LESSON_PART:
            m = rx.match(path)
            if m:
                tg_id = await auth.get_logged_in_tg_id(request)
                d = await asyncio.to_thread(st.lesson_detail, int(m.group(1)), tg_id)
                if not d or d.get("access_state") != "full":
                    if path.startswith("/learn/api/"):
                        raise web.HTTPForbidden(text="forbidden")
                    raise web.HTTPFound(f"/learn/lesson/{m.group(1)}")
                if d.get("guest"):
                    request["store_guest"] = True   # пробный урок без покупки: тест как у гостя
                break
        return await handler(request)
    finally:
        st._ACTIVE.reset(token)


async def chrome_context(request: web.Request, tg_id) -> dict:
    """Поля шапки и подвала витрины для base.html."""
    cfg = await asyncio.to_thread(st.settings)
    user = await asyncio.to_thread(st.buyer, tg_id) if tg_id else None
    return {
        "store_mode": True,
        "store_preview": bool(request.get("store_preview")),
        "store": cfg,
        "store_user": user,
        "mgr": manager_links(cfg),
        "kaspi": st.kaspi(),
        "store_bot_link": (await asyncio.to_thread(st.bot_link, tg_id)) if user and user.get("store_user") else "",
        "store_tg_linked": bool(user and user.get("store_tg_chat")),
        "bot_username": config.WEB_BOT_USERNAME,
        "share": None,
        "share_lesson": None,
        "site_base": st.store_url() or (f"https://{request['store_public_host']}" if request.get("store_public_host")
                                        else f"{request.scheme}://{request.host}"),
        "plural": st.plural,
    }


def manager_links(cfg: dict) -> dict:
    """Кнопки «Написать менеджеру»: Telegram — @имя или ссылка, WhatsApp — номер или ссылка wa.me."""
    tg = (cfg.get("store_manager_tg") or "").strip()
    wa = (cfg.get("store_manager_wa") or "").strip()
    out = {"tg_url": "", "tg_label": "", "wa_url": "", "wa_digits": "", "wa_label": ""}
    if tg:
        m = re.match(r"^(?:https?://)?(?:t\.me|telegram\.me)/@?([A-Za-z0-9_]{4,32})", tg) or re.match(r"^@?([A-Za-z0-9_]{4,32})$", tg)
        if m:
            out["tg_url"], out["tg_label"] = f"https://t.me/{m.group(1)}", "@" + m.group(1)
    if wa:
        m = re.search(r"wa\.me/(\d{8,15})", wa)
        digits = m.group(1) if m else (st.normalize_phone(wa) or "")
        if digits:
            out["wa_digits"], out["wa_url"] = digits, f"https://wa.me/{digits}"
            out["wa_label"] = st.phone_label(digits) if len(digits) == 11 and digits[0] == "7" else "+" + digits
        elif wa.startswith("https://"):
            out["wa_url"] = wa
    return out


async def _ctx(request: web.Request) -> dict:
    ctx = await auth.nav_context(request)
    ctx["money"] = st.money
    return ctx


async def _login_or_redirect(request: web.Request, nxt: str) -> int:
    tg_id = await auth.get_logged_in_tg_id(request)
    if tg_id is None:
        raise web.HTTPFound(f"/enter?next={nxt}")
    return tg_id


def _safe_next(raw: str, default: str = "/my") -> str:
    nxt = (raw or "").strip()
    return nxt if nxt.startswith("/") and not nxt.startswith("//") else default


# ===================== страницы витрины =====================

async def store_home(request: web.Request) -> web.Response:
    tg_id = await auth.get_logged_in_tg_id(request)
    ctx = await _ctx(request)
    ctx["courses"] = await asyncio.to_thread(st.courses, tg_id)
    return aiohttp_jinja2.render_template("store_home.html", request, ctx)


async def store_course(request: web.Request) -> web.Response:
    tg_id = await auth.get_logged_in_tg_id(request)
    sid = int(request.match_info["subject_id"])
    info = await asyncio.to_thread(st.course_info, sid, tg_id, True)
    if not info:
        raise web.HTTPFound("/")
    ctx = await _ctx(request)
    ctx["course"] = info
    try:
        ctx["locked_id"] = int(request.query.get("locked") or 0)
    except ValueError:
        ctx["locked_id"] = 0
    return aiohttp_jinja2.render_template("store_course.html", request, ctx)


def _lesson_q(request: web.Request) -> int:
    try:
        return int(request.query.get("lesson") or 0)
    except ValueError:
        return 0


async def buy_page(request: web.Request) -> web.Response:
    """Оплата: весь курс (/buy/<курс>) или один урок (/buy/<курс>?lesson=<урок>)."""
    sid = int(request.match_info["subject_id"])
    lid = _lesson_q(request)
    back = f"/buy/{sid}" + (f"?lesson={lid}" if lid else "")
    tg_id = await _login_or_redirect(request, back)
    info = await asyncio.to_thread(st.course_info, sid, tg_id)
    if not info:
        raise web.HTTPFound("/")
    lesson = None
    if lid:
        lesson = await asyncio.to_thread(st.lesson_info, lid, tg_id)
        if not lesson or lesson["course_id"] != sid:
            raise web.HTTPFound(f"/course/{sid}#program")
        if lesson["trial"] or lesson["bought"] or info.get("access"):
            raise web.HTTPFound(f"/learn/lesson/{lid}")     # уже открыт — покупать нечего
        if not lesson["buyable"]:
            raise web.HTTPFound(f"/buy/{sid}")
    ctx = await _ctx(request)
    ctx.update({"course": info, "lesson": lesson, "error": (request.query.get("error") or "")[:300]})
    return aiohttp_jinja2.render_template("store_buy.html", request, ctx)


async def buy_submit(request: web.Request) -> web.Response:
    sid = int(request.match_info["subject_id"])
    lid = _lesson_q(request)
    back = f"/buy/{sid}" + (f"?lesson={lid}&" if lid else "?")
    tg_id = await _login_or_redirect(request, back.rstrip("?&"))
    try:
        data = await request.post()
    except web.HTTPRequestEntityTooLarge:
        raise web.HTTPFound(back + "error=Файл слишком большой. Прикрепите снимок экрана с чеком.")
    try:
        lid = int(data.get("lesson_id") or lid or 0)
    except ValueError:
        lid = 0
    back = f"/buy/{sid}" + (f"?lesson={lid}&" if lid else "?")
    f = data.get("receipt")
    blob, name = b"", ""
    if f is not None and hasattr(f, "file"):
        blob = await asyncio.to_thread(f.file.read, st.RECEIPT_MAX_BYTES + 1)
        name = getattr(f, "filename", "") or ""
    res = await asyncio.to_thread(st.create_order, tg_id, sid, blob, name, data.get("note") or "", lid or None)
    if not res.get("ok"):
        raise web.HTTPFound(back + f"error={res['error']}")
    order = res["order"]
    asyncio.create_task(_notify(order))
    raise web.HTTPFound(f"/my?sent={order['id']}")


async def _notify(order: dict) -> None:
    try:
        await st.notify_admins(order)
    except Exception as e:
        log.warning("витрина: уведомление о заявке %s: %s", order.get("id"), e)


async def my_page(request: web.Request) -> web.Response:
    tg_id = await _login_or_redirect(request, "/my")
    ctx = await _ctx(request)

    def _load():
        mine = []
        for c in st.my_courses(tg_id):
            info = st.course_info(c["id"], tg_id, with_lessons=True)
            first = None
            if info:
                for sec in info.get("sections") or []:
                    if sec["lessons"]:
                        first = sec["lessons"][0]["url_id"]
                        break
            mine.append({**c, "info": info, "first_lesson": first})
        return mine, st.my_lessons(tg_id), st.my_orders(tg_id), st.premium_state(tg_id)

    ctx["mine"], ctx["my_lessons"], ctx["orders"], ctx["my_premium"] = await asyncio.to_thread(_load)
    try:
        ctx["sent"] = int(request.query.get("sent") or 0)
    except ValueError:
        ctx["sent"] = 0
    return aiohttp_jinja2.render_template("store_my.html", request, ctx)


async def order_cancel(request: web.Request) -> web.Response:
    tg_id = await _login_or_redirect(request, "/my")
    await asyncio.to_thread(st.cancel, int(request.match_info["order_id"]), tg_id)
    raise web.HTTPFound("/my")


async def receipt_view(request: web.Request) -> web.Response:
    """Чек заявки: покупателю — свой, админу — любой."""
    tg_id = await auth.get_logged_in_tg_id(request)
    if tg_id is None:
        raise web.HTTPForbidden(text="Нет доступа")
    order = await asyncio.to_thread(st.get_order, int(request.match_info["order_id"]))
    is_adm = await asyncio.to_thread(utils.is_site_admin, tg_id)
    if not order or (order["user_tg_id"] != tg_id and not is_adm):
        raise web.HTTPNotFound()
    path = st.receipt_file(order)
    if not path:
        raise web.HTTPNotFound()
    return web.FileResponse(path, headers={"Content-Type": order.get("receipt_type") or "application/octet-stream",
                                           "Cache-Control": "private, max-age=300",
                                           "X-Content-Type-Options": "nosniff",
                                           "Content-Disposition": "inline"})


# ===================== вход и регистрация =====================

async def enter_page(request: web.Request) -> web.Response:
    if await auth.get_logged_in_tg_id(request) is not None:
        raise web.HTTPFound(_safe_next(request.query.get("next")))
    ctx = await _ctx(request)
    ctx.update({"mode": "enter", "next": _safe_next(request.query.get("next")), "phone": "", "name": "",
                "error": None, "why": request.query.get("why") or ""})
    return aiohttp_jinja2.render_template("store_auth.html", request, ctx)


async def enter_submit(request: web.Request) -> web.Response:
    data = await request.post()
    nxt = _safe_next(data.get("next"))
    res = await asyncio.to_thread(st.check_login, data.get("phone") or "", data.get("password") or "")
    if res.get("ok"):
        done = await auth.set_logged_in(request, int(res["user"]["tg_id"]))
        if done.get("ok"):
            raise web.HTTPFound(nxt)
        res = {"ok": False, "error": done.get("error") or "Не получилось войти."}
    ctx = await _ctx(request)
    ctx.update({"mode": "enter", "next": nxt, "phone": (data.get("phone") or "")[:30], "name": "",
                "error": res["error"], "why": ""})
    return aiohttp_jinja2.render_template("store_auth.html", request, ctx)


async def signup_page(request: web.Request) -> web.Response:
    if await auth.get_logged_in_tg_id(request) is not None:
        raise web.HTTPFound(_safe_next(request.query.get("next")))
    ctx = await _ctx(request)
    ctx.update({"mode": "signup", "next": _safe_next(request.query.get("next")), "phone": "", "name": "",
                "error": None, "why": ""})
    return aiohttp_jinja2.render_template("store_auth.html", request, ctx)


async def signup_submit(request: web.Request) -> web.Response:
    data = await request.post()
    nxt = _safe_next(data.get("next"))
    pw, pw2 = data.get("password") or "", data.get("password2") or ""
    if pw != pw2:
        res = {"ok": False, "error": "Пароли не совпадают."}
    else:
        res = await asyncio.to_thread(st.register, data.get("name") or "", data.get("phone") or "", pw)
    if res.get("ok"):
        done = await auth.set_logged_in(request, int(res["user"]["tg_id"]))
        if done.get("ok"):
            raise web.HTTPFound(nxt)
        res = {"ok": False, "error": done.get("error") or "Не получилось войти."}
    ctx = await _ctx(request)
    ctx.update({"mode": "signup", "next": nxt, "phone": (data.get("phone") or "")[:30],
                "name": (data.get("name") or "")[:60], "error": res["error"], "why": ""})
    return aiohttp_jinja2.render_template("store_auth.html", request, ctx)


async def store_logout(request: web.Request) -> web.Response:
    await auth.log_out(request)
    raise web.HTTPFound("/")


# ===================== админка витрины (на Smart ENT) =====================

async def _admin(request: web.Request) -> int:
    tg_id = await auth.get_logged_in_tg_id(request)
    if tg_id is None:
        raise web.HTTPFound("/login?next=/admin/store")
    if not await asyncio.to_thread(utils.is_site_admin, tg_id):
        raise web.HTTPForbidden(text="Доступ только для администраторов")
    return tg_id


async def admin_page(request: web.Request) -> web.Response:
    await _admin(request)
    tab = request.query.get("tab") or "orders"
    status = request.query.get("status") or "pending"
    q = (request.query.get("q") or "").strip()[:40]

    def _load():
        st.suggest_defaults()
        orders = st.orders(status)
        for o in orders:
            if o["status"] == "pending":
                o["extra_cands"] = st.extra_candidates(o["subject_id"])
        return {"cfg": st.settings(), "courses": st.admin_courses(), "orders": orders, "proxy_key": st.proxy_key(),
                "counts": st.counts(), "buyers": st.buyers(q) if tab == "buyers" else [],
                "host": st.store_host(), "store_url": st.store_url()}

    ctx = await auth.nav_context(request)
    ctx.update(await asyncio.to_thread(_load))
    session = await get_session(request)
    ctx.update({"tab": tab, "status": status, "q": q, "message": (request.query.get("message") or "")[:300],
                "new_password": session.pop("store_new_pw", None), "preview_on": bool(session.get(PREVIEW_KEY)),
                "days_label": st.days_label})
    return aiohttp_jinja2.render_template("admin_store.html", request, ctx)


async def admin_settings(request: web.Request) -> web.Response:
    await _admin(request)
    data = await request.post()
    await asyncio.to_thread(st.save_settings, {k: data.get(k, "") for k in st.DEFAULTS})
    raise web.HTTPFound("/admin/store?tab=settings&message=Настройки сохранены")


async def admin_courses(request: web.Request) -> web.Response:
    await _admin(request)
    data = await request.post()

    def _save():
        n = 0
        for sid in data.getall("sid", []):
            if not str(sid).isdigit():
                continue
            on = data.get(f"on_{sid}") == "1"
            have = st.course_row(int(sid))
            if not on and not have:
                continue
            st.save_course(int(sid), on, data.get(f"price_{sid}", "0"), data.get(f"days_{sid}", "0"),
                           data.get(f"blurb_{sid}", ""), data.get(f"order_{sid}", "0") or 0,
                           data.get(f"lprice_{sid}") if f"lprice_{sid}" in data else None)
            n += on
        return n

    n = await asyncio.to_thread(_save)
    raise web.HTTPFound(f"/admin/store?tab=courses&message=Сохранено. На витрине курсов: {n}")


async def admin_approve(request: web.Request) -> web.Response:
    """«Дать доступ» с сайта: галочка Premium (на срок заявки) и галочки ещё предметов."""
    tg_id = await _admin(request)
    data = await request.post()
    oid = int(request.match_info["order_id"])
    order = await asyncio.to_thread(st.get_order, oid)
    prem = int((order or {}).get("access_days") or 0) if data.get("premium") == "1" else None
    res = await asyncio.to_thread(st.approve, oid, tg_id, prem, data.getall("extra", []))
    if res.get("ok") and not res.get("already"):
        asyncio.create_task(st.notify_buyer(oid))
    msg = ("Доступ открыт" if res.get("ok") and not res.get("already") else
           "Доступ уже был открыт" if res.get("ok") else res.get("error") or "Ошибка")
    raise web.HTTPFound(f"/admin/store?message={msg}")


async def admin_reject(request: web.Request) -> web.Response:
    tg_id = await _admin(request)
    data = await request.post()
    res = await asyncio.to_thread(st.reject, int(request.match_info["order_id"]), tg_id, data.get("reason") or "")
    if res.get("ok"):
        asyncio.create_task(st.notify_buyer(int(request.match_info["order_id"])))
    raise web.HTTPFound("/admin/store?message=" + ("Заявка отклонена" if res.get("ok") else res.get("error") or "Ошибка"))


async def admin_buyer_reset(request: web.Request) -> web.Response:
    await _admin(request)
    user = await asyncio.to_thread(st.buyer, int(request.match_info["tg_id"]))
    if not user or not user.get("store_user"):
        raise web.HTTPFound("/admin/store?tab=buyers&message=Покупатель не найден")
    pw = await asyncio.to_thread(st.reset_password, user["id"])
    session = await get_session(request)
    session["store_new_pw"] = {"phone": user["phone_label"], "name": user["display"], "password": pw}
    raise web.HTTPFound("/admin/store?tab=buyers&q=" + (user.get("phone") or ""))


async def admin_buyer_access(request: web.Request) -> web.Response:
    actor = await _admin(request)
    tg = int(request.match_info["tg_id"])
    data = await request.post()
    sid = int(data.get("subject_id") or 0)
    user = await asyncio.to_thread(st.buyer, tg)
    if not user or not user.get("store_user") or not sid:
        raise web.HTTPFound("/admin/store?tab=buyers&message=Не найдено")
    if data.get("action") == "revoke":
        await asyncio.to_thread(st.revoke, sid, tg)
        msg = "Доступ закрыт"
    else:
        cr = await asyncio.to_thread(st.course_row, sid)
        days = data.get("days")
        days = int(days) if str(days or "").isdigit() else int((cr or {}).get("access_days") or 0)
        await asyncio.to_thread(st.grant, sid, tg, days, actor)
        msg = "Доступ открыт"
    raise web.HTTPFound(f"/admin/store?tab=buyers&q={user.get('phone') or ''}&message={msg}")


async def store_photo(request: web.Request) -> web.Response:
    """Фото курса или раздела витрины (v107). Открыто всем: это обложки на витрине."""
    path = await asyncio.to_thread(st.photo_file, request.match_info["name"])
    if not path:
        raise web.HTTPNotFound()
    return web.FileResponse(path, headers={"Cache-Control": "public, max-age=31536000, immutable"})


async def admin_preview(request: web.Request) -> web.Response:
    await _admin(request)
    session = await get_session(request)
    if request.query.get("off"):
        session.pop(PREVIEW_KEY, None)
        raise web.HTTPFound("/admin/store?message=Предпросмотр выключен")
    session[PREVIEW_KEY] = 1
    raise web.HTTPFound("/")


def register_routes(app: web.Application) -> None:
    app.router.add_get("/course/{subject_id:\\d+}", store_course)
    app.router.add_get("/buy/{subject_id:\\d+}", buy_page)
    app.router.add_post("/buy/{subject_id:\\d+}", buy_submit)
    app.router.add_get("/my", my_page)
    app.router.add_post("/my/orders/{order_id:\\d+}/cancel", order_cancel)
    app.router.add_get("/enter", enter_page)
    app.router.add_post("/enter", enter_submit)
    app.router.add_get("/signup", signup_page)
    app.router.add_post("/signup", signup_submit)
    app.router.add_get("/store/logout", store_logout)
    app.router.add_get("/store/receipt/{order_id:\\d+}", receipt_view)
    app.router.add_get("/admin/store", admin_page)
    app.router.add_post("/admin/store/settings", admin_settings)
    app.router.add_post("/admin/store/courses", admin_courses)
    app.router.add_post("/admin/store/orders/{order_id:\\d+}/approve", admin_approve)
    app.router.add_post("/admin/store/orders/{order_id:\\d+}/reject", admin_reject)
    app.router.add_post("/admin/store/buyers/{tg_id:-?\\d+}/reset", admin_buyer_reset)
    app.router.add_post("/admin/store/buyers/{tg_id:-?\\d+}/access", admin_buyer_access)
    app.router.add_get("/admin/store/preview", admin_preview)
    app.router.add_get("/store/img/{name}", store_photo)
