"""
Веб-сервер сайта Smart ENT (лендинг + личный кабинет).

Работает в том же процессе, что и Telegram-бот (запускается фоновой
задачей из main.py). Использует те же database.py/services, что и бот —
никакой отдельной копии логики премиума/рефералов/рейтинга.
"""
import asyncio
import hashlib
import logging
import os
import sqlite3
import time
import traceback
import uuid
from pathlib import Path

import aiohttp_jinja2
import jinja2
from aiohttp import web
from aiohttp_session import setup as setup_session
from aiohttp_session.cookie_storage import EncryptedCookieStorage

import config
import utils
from aiohttp_session import get_session
from webapp import auth, queries, learning, modes, zachet, live, mistakes, hub
from webapp import appeals_web, accounts, music, publications, broadcast_links, rewards_web, autoruns_web
from webapp import diag_web
from webapp import favorites as favorites_web
from webapp import test_web, builder_web, interactive_web, lesson_blocks_web
from webapp import trash_web, owner_web, admin_hub, announce_web, lesson_materials_web
from webapp import storage_web, menu_web
from services import diag

log = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent
SESSION_MAX_AGE = 60 * 60 * 24 * 30  # 30 дней


def _session_secret_bytes() -> bytes:
    # Раньше без SESSION_SECRET брался СЛУЧАЙНЫЙ ключ на запуск — и после
    # каждого деплоя все посетители оказывались разлогинены. Отсюда и «мигание»
    # между «вошёл» и «войдите», и урок, вдруг требующий вход у того, кто
    # только что зашёл. Запасной ключ выводим из токена бота: он постоянный.
    secret = config.SESSION_SECRET
    if not secret:
        if config.BOT_TOKEN:
            log.warning(
                "SESSION_SECRET не задан — беру постоянный ключ из токена бота. "
                "Сессии переживут перезапуск. Для независимости от токена "
                "задайте SESSION_SECRET в переменных окружения.")
            secret = "smartent-session::" + config.BOT_TOKEN
        else:
            log.error("Нет ни SESSION_SECRET, ни BOT_TOKEN — сессии будут "
                      "слетать при каждом перезапуске.")
            secret = os.urandom(32).hex()
    return hashlib.sha256(secret.encode()).digest()


async def index(request: web.Request) -> web.Response:
    """Главная сразу открывает обучение.

    Приветственной страницы с «Войдите через Telegram» больше нет: человек
    попадает в каталог предметов, а вход и регистрация живут в «Профиле».
    Смотреть каталог можно и не входя.
    """
    nxt = "/learn"
    err = request.query.get("error")
    if err:
        nxt += f"?message={err}"
        # Куда человек шёл, когда вход пропал: после тихого повторного входа
        # мини-приложение вернёт его туда, а не бросит в каталоге.
        back = _safe_next(request.query.get("next") or "")
        if back:
            from urllib.parse import quote as _q
            nxt += "&next=" + _q(back, safe="")
    raise web.HTTPFound(nxt)


def _safe_next(value: str) -> str:
    """Только путь внутри сайта: защита от открытого редиректа на чужой домен."""
    value = (value or "").strip()
    if not value.startswith("/") or value.startswith("//") or "\\" in value \
            or "\n" in value or "\r" in value or len(value) > 300:
        return ""
    return value


async def telegram_callback(request: web.Request) -> web.Response:
    data = dict(request.query)
    if not auth.verify_telegram_login(data):
        log.warning("Отклонён вход через Telegram: неверная подпись (tg_id=%s)", data.get("id"))
        return web.HTTPFound("/?error=invalid_login")

    try:
        tg_id = int(data["id"])
    except (KeyError, ValueError):
        return web.HTTPFound("/?error=invalid_login")

    user = await asyncio.to_thread(utils.get_user_by_tg, tg_id)
    if not user:
        raise web.HTTPFound("/cabinet")
    if user.get("is_blocked"):
        return web.HTTPFound("/?error=blocked")

    res = await auth.set_logged_in(request, tg_id)
    if not res.get("ok"):
        from urllib.parse import quote as _q
        return web.HTTPFound("/login?error=" + _q(res["error"]))
    next_url = request.query.get("next") or "/cabinet"
    if not next_url.startswith("/") or next_url.startswith("//"):
        next_url = "/cabinet"  # защита от открытого редиректа на чужой домен
    return web.HTTPFound(next_url)


async def auth_webapp(request: web.Request) -> web.Response:
    """Автовход/автологин для тех, кто открыл сайт из мини-приложения в Telegram.

    JS в base.html шлёт сюда window.Telegram.WebApp.initData при загрузке
    страницы. В отличие от Login Widget — тут пользователя создаём, если
    его ещё нет (в мини-апп можно попасть и до /start у бота).
    """
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "bad_request"}, status=400)

    init_data = (body or {}).get("init_data") or ""
    tg_user = auth.verify_telegram_webapp(init_data)
    if not tg_user or not tg_user.get("id"):
        return web.json_response({"ok": False, "error": "invalid_signature"}, status=403)

    tg_id = int(tg_user["id"])
    # Единая точка входа: найдём по Telegram ID, иначе подхватим аккаунт,
    # заведённый на сайте под тем же username, иначе создадим новый.
    # Регистрацию человеку показывать не нужно.
    from services import account_service as _acc
    link = await asyncio.to_thread(
        _acc.link_telegram, tg_id, tg_user.get("username") or "",
        tg_user.get("first_name") or "", tg_user.get("last_name") or "")
    # Пароль для входа с обычного сайта здесь НЕ создаём. Его хэш (PBKDF2,
    # 240 000 раундов) — это ~200 мс процессора на каждого нового человека,
    # и при наплыве новых учеников именно вход становился самым медленным
    # запросом. Пароль появится при первом открытии профиля — там он и
    # показывается, ровно один раз, как и раньше.
    await asyncio.to_thread(
        utils.get_or_create_user,
        tg_id,
        tg_user.get("username"),
        tg_user.get("first_name"),
        tg_user.get("last_name"),
    )
    if await asyncio.to_thread(utils.is_blocked, tg_id):
        return web.json_response({"ok": False, "error": "blocked"}, status=403)
    await auth.set_logged_in(request, tg_id, source="miniapp")   # мини-приложение в лимит устройств не входит
    return web.json_response({"ok": True})


async def cabinet(request: web.Request) -> web.Response:
    tg_id = await auth.get_logged_in_tg_id(request)
    if tg_id is None:
        # Гостю показываем сам раздел «Профиль» со входом и регистрацией —
        # выбрасывать его на отдельную страницу незачем.
        ctx = await auth.nav_context(request)
        ctx["next"] = "/cabinet"
        return aiohttp_jinja2.render_template("cabinet_guest.html", request, ctx)

    data = await queries.get_dashboard_data(tg_id)
    if data is None:
        await auth.log_out(request)
        return web.HTTPFound("/?error=no_account")

    data.update(await auth.nav_context(request))
    from services import account_service as _acc
    data["account"] = await asyncio.to_thread(_acc.account_summary, tg_id)
    _sess = await get_session(request)
    fresh = _sess.pop("fresh_password", "")   # показываем один раз
    # v95: пароль сам больше не создаётся — учебные аккаунты выдаёт администратор
    data["fresh_password"] = fresh
    from services import study_accounts as _sa
    _u = await asyncio.to_thread(utils.get_user_by_tg, tg_id)
    data["can_password"] = bool(_u) and _acc.may_have_password(_u)
    data["study_login"] = (_u or {}).get("study_login") or ""
    data["my_classes"] = await asyncio.to_thread(_sa.my_classes, tg_id)
    from services import devices as _dev
    data["devices"] = await asyncio.to_thread(_dev.sessions, tg_id)
    data["device_limit"] = await asyncio.to_thread(_dev.user_limit, tg_id)
    data["current_sid"] = _sess.get(auth.SESSION_DEVICE_KEY)
    data["message"] = request.query.get("message")
    data.update(await asyncio.to_thread(learning.get_channels_context_sync))
    data.update(await asyncio.to_thread(learning.get_ent_countdown_context_sync))
    return aiohttp_jinja2.render_template("cabinet.html", request, data)


async def logout(request: web.Request) -> web.Response:
    await auth.log_out(request)
    return web.HTTPFound("/")


async def auth_ping(request: web.Request) -> web.Response:
    """Быстрая проверка сессии для защиты контента: при возврате в Mini App
    страница спрашивает — жив ли доступ. Нет сессии → 403 (страница перезагрузится)."""
    tg_id = await auth.get_logged_in_tg_id(request)
    if tg_id is None:
        return web.json_response({"ok": False}, status=403)
    return web.json_response({"ok": True})


def _is_fetch(request: web.Request) -> bool:
    """Запрос отправил скрипт страницы (fetch), а не переход по ссылке."""
    if request.headers.get("X-Requested-With") == "fetch":
        return True
    if request.headers.get("Sec-Fetch-Dest") == "empty":
        return True
    return _wants_json(request)


def _wants_json(request: web.Request) -> bool:
    """API-запросы получают JSON с ошибкой, страницы — человеческую страницу."""
    p = request.path
    if p.startswith("/api/") or p.startswith("/auth/") or "/api/" in p:
        return True
    accept = request.headers.get("Accept", "")
    return "application/json" in accept and "text/html" not in accept


async def _session_tg_id_quiet(request: web.Request):
    """tg_id из сессии для логов. Никогда не бросает."""
    try:
        return await auth.get_logged_in_tg_id(request)
    except Exception:
        return None


@web.middleware
async def request_context_middleware(request: web.Request, handler):
    """Каждому запросу — свой id и замер времени.

    По логу потом видно: какой endpoint, сколько занял, кто (tg_id) и какой
    request_id показать пользователю, чтобы найти именно его ошибку.
    """
    rid = request.headers.get("X-Request-ID") or uuid.uuid4().hex[:12]
    request["request_id"] = rid
    started = time.monotonic()
    request["_t0"] = started      # чтобы обработчик ошибок знал, сколько шёл запрос
    try:
        resp = await handler(request)
    finally:
        took_ms = int((time.monotonic() - started) * 1000)
        request["took_ms"] = took_ms
        # Медленные запросы пишем всегда — это сигнал узкого места
        if took_ms >= 1500:
            log.warning("slow request rid=%s %s %s took=%dms",
                        rid, request.method, request.path, took_ms)
            try:
                route = getattr(getattr(request.match_info, "route", None), "resource", None)
                diag.record("slow", f"{request.method} {request.path} — {took_ms} мс",
                            path=request.path[:200], ms=took_ms, rid=rid,
                            route=getattr(route, "canonical", None) or request.path[:200])
            except Exception:
                pass
    try:
        resp.headers["X-Request-ID"] = rid
    except Exception:
        pass
    return resp


@web.middleware
async def error_pages_middleware(request: web.Request, handler):
    """Ни одна ошибка не должна доходить до человека сырой страницей aiohttp
    «Server got itself in trouble». Всё логируем с контекстом, наружу —
    понятный текст и правильный HTTP-код.
    """
    try:
        resp = await handler(request)
        # Страницы не должны кэшироваться: встроенный браузер Telegram и Safari
        # держат их очень цепко, и после обновления люди видели старую версию.
        # Мета-тега в HTML для этого мало — нужен настоящий заголовок ответа.
        try:
            ctype = (resp.headers.get("Content-Type") or "")
            if "text/html" in ctype:
                resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
                resp.headers["Pragma"] = "no-cache"
                resp.headers["Expires"] = "0"
        except Exception:
            pass
        return resp
    except web.HTTPRequestEntityTooLarge:
        referer = request.headers.get("Referer", "/admin/learn")
        raise web.HTTPFound(
            f"{referer}?message=Файл слишком большой (максимум 20МБ). "
            "Для больших видео используйте ссылку на YouTube."
        )
    except web.HTTPException as e:
        # Скрипт страницы (сохранение ответа, завершение теста…) при потерянном
        # входе получал редирект на каталог и вместо JSON — HTML-страницу. Это
        # выглядело как «проблема с сетью», и ученик не мог двинуться дальше.
        # Теперь скрипт получает понятный 401 и сам тихо восстанавливает вход.
        if isinstance(e, web.HTTPFound) and "error=login_required" in str(e.location or "") \
                and _is_fetch(request):
            diag.record("auth", f"Вход потерян: {request.method} {request.path}",
                        path=request.path[:200], ua=(request.headers.get("User-Agent") or "")[:120])
            # «error» — готовый текст: часть страниц показывает это поле как есть
            return web.json_response({"ok": False, "code": "auth_required",
                                      "error": "Вход закончился. Войдите заново.",
                                      "message": "Вход закончился. Войдите заново."},
                                     status=401, headers={"X-Auth-Required": "1"})
        # Обычный переход на страницу при потерянном входе: запоминаем, куда
        # человек шёл, чтобы после повторного входа открыть именно это.
        if isinstance(e, web.HTTPFound) and request.method == "GET" \
                and str(e.location or "") == "/?error=login_required":
            back = _safe_next(request.path_qs)
            if back and back != "/":
                from urllib.parse import quote as _q
                raise web.HTTPFound("/?error=login_required&next=" + _q(back, safe=""))
        raise                       # редиректы, 403, 404 — это не ошибки
    except asyncio.CancelledError:
        raise
    except Exception as e:
        rid = request.get("request_id", "-")
        tg_id = await _session_tg_id_quiet(request)
        took = int((time.monotonic() - request.get("_t0", time.monotonic())) * 1000)

        # База занята/повреждена схема — это 503 «попробуйте позже», а не 500
        status = 500
        code = "internal"
        if isinstance(e, sqlite3.OperationalError):
            msg = str(e).lower()
            if "locked" in msg or "busy" in msg:
                status, code = 503, "db_busy"
            elif "no such column" in msg or "no such table" in msg:
                status, code = 503, "schema_outdated"
        elif isinstance(e, sqlite3.IntegrityError):
            status, code = 409, "conflict"

        # В лог — всё, что нужно для разбора, кроме секретов и initData
        log.error(
            "request failed rid=%s %s %s status=%s code=%s tg_id=%s took=%dms "
            "ua=%s err=%s: %s\n%s",
            rid, request.method, request.path_qs[:300], status, code, tg_id, took,
            (request.headers.get("User-Agent") or "")[:80],
            type(e).__name__, str(e)[:300], traceback.format_exc()[-3000:],
        )
        diag.record("error", f"{request.method} {request.path} → {status} {type(e).__name__}: {str(e)[:200]}",
                    path=request.path[:200], rid=rid, tg_id=tg_id, ms=took, code=code,
                    trace=traceback.format_exc()[-1500:])

        # Администратору — сама причина прямо на экране: тип, текст и строки
        # кода. Без доступа к логам Railway её иначе не увидеть. Ученики
        # по-прежнему видят только общий текст.
        debug = ""
        try:
            if tg_id and await asyncio.to_thread(utils.is_site_admin, tg_id):
                root = os.path.realpath(str(BASE_DIR.parent))
                frames = [f for f in traceback.extract_tb(e.__traceback__)
                          if os.path.realpath(f.filename).startswith(root)][-4:]
                debug = f"{type(e).__name__}: {str(e)[:400]}\n" + "\n".join(
                    f"{os.path.relpath(os.path.realpath(f.filename), root)}:{f.lineno} {f.name}"
                    for f in frames)
                # Частая причина — на сервер дошла только часть файлов новой версии
                from webapp import build_check as _bc
                note = _bc.summary()
                if note:
                    debug += "\n\n" + note
        except Exception:
            debug = ""

        if _wants_json(request):
            body = {"ok": False, "error": code, "request_id": rid}
            if debug:
                body["debug"] = debug
            resp = web.json_response(body, status=status)
            resp.headers["X-Request-ID"] = rid
            return resp

        titles = {
            "db_busy": "Сервер сейчас перегружен",
            "schema_outdated": "Идёт обновление сервера",
        }
        hints = {
            "db_busy": "Слишком много людей одновременно. Подождите несколько "
                       "секунд и обновите страницу.",
            "schema_outdated": "Обновление ещё применяется. Через минуту всё "
                               "заработает — просто откройте страницу заново.",
        }
        try:
            ctx = {"static_v": static_version(), "logged_in": False,
                   "is_admin": False, "has_private_tests": False,
                   "appeals_pending": 0, "bot_username": config.WEB_BOT_USERNAME,
                   "request_id": rid, "status": status, "debug": debug,
                   "title": titles.get(code, "Что-то пошло не так"),
                   "hint": hints.get(code, "Мы уже знаем об ошибке. Обновите "
                                           "страницу — чаще всего помогает.")}
            resp = aiohttp_jinja2.render_template("error.html", request, ctx)
            resp.set_status(status)
            resp.headers["X-Request-ID"] = rid     # код ошибки и в заголовке
            return resp
        except Exception:
            # Даже если шаблон не отрисовался — простой текст, а не пустой экран
            return web.Response(
                status=status, content_type="text/html", charset="utf-8",
                text=(f"<h2>Что-то пошло не так</h2><p>Обновите страницу.</p>"
                      f"<p style='color:#888'>Код: {rid}</p>"
                      + (f"<pre style='white-space:pre-wrap'>{utils.escape_html(debug)}</pre>"
                         if debug else "")))


# Колонки, добавленные миграциями в последних версиях. Если сайт обновили,
# а database.py — нет (или база из бэкапа старее кода), запросы к этим
# колонкам падают на КАЖДОЙ странице. Проверяем при старте и лечим сами.
_CRITICAL_COLUMNS = (
    ("test_attempts", "publication_id"),
    ("attempt_answers", "selected_option_ids"),
    ("live_answers", "option_ids"),
    ("lessons", "workbook_path"),
    ("test_categories", "is_private"),
    ("live_rooms", "auto_advance"),
    ("test_attempts", "cloned_from_attempt_id"),
    ("subjects", "copied_from_subject_id"),
    ("subjects", "skip_required_channels"),
    ("users", "admin_session_reset"),
    ("interactive_tasks", "access"),
    ("question_options", "image_path"),
    ("users", "study_account"),
    ("subjects", "start_auto"),
    ("users", "device_limit"),
    ("lessons", "platforms"),
    ("interactive_tasks", "material"),
    ("lesson_access", "expires_at"),
    ("users", "watermark_mode"),
    ("auto_schedule", "chat_link"),
    ("site_admins", "perm_trash_view"),
    ("users", "study_pw_enc"),
    ("study_invites", "pw_enc"),
    ("menu_buttons", "show_until"),
)


def _schema_guard() -> None:
    """Убедиться, что схема базы соответствует коду; иначе прогнать миграции."""
    import database as _db
    missing = []
    for table, col in _CRITICAL_COLUMNS:
        try:
            cols = {r["name"] for r in _db.fetchall(f"PRAGMA table_info({table})")}
        except Exception:
            cols = set()
        if cols and col not in cols:
            missing.append(f"{table}.{col}")
    if not missing:
        return
    log.warning("Схема базы отстаёт от кода (%s) — применяю миграции", ", ".join(missing))
    try:
        _db.init_db()
    except Exception as e:
        log.error("Не удалось применить миграции: %s", e)


async def health_live(request: web.Request) -> web.Response:
    """Процесс жив и отвечает. Ничего тяжёлого — для проверки платформой."""
    return web.json_response({"ok": True, "status": "live"})


async def health_ready(request: web.Request) -> web.Response:
    """Готов ли сервер обслуживать: база отвечает и схема свежая."""
    import database as _db
    checks = {}
    ok = True
    t0 = time.monotonic()
    try:
        await asyncio.to_thread(_db.fetchone, "SELECT 1 AS one")
        checks["db"] = "ok"
    except Exception as e:
        checks["db"] = f"error: {type(e).__name__}"
        ok = False
    checks["db_ms"] = int((time.monotonic() - t0) * 1000)
    missing = []
    for table, col in _CRITICAL_COLUMNS:
        try:
            cols = {r["name"] for r in await asyncio.to_thread(
                _db.fetchall, f"PRAGMA table_info({table})")}
            if cols and col not in cols:
                missing.append(f"{table}.{col}")
        except Exception:
            pass
    checks["schema"] = "ok" if not missing else "outdated: " + ", ".join(missing)
    if missing:
        ok = False
    # Только для сведения: сервер работает, но файлы могут быть из разных версий
    try:
        from webapp import build_check as _bc
        b = _bc.check()
        checks["build"] = ("ok" if b["ok"] else
                           {"version": b["version"], "stale": b["stale"], "missing": b["missing"]})
        if b.get("version"):
            checks["version"] = b["version"]
    except Exception:
        pass
    return web.json_response({"ok": ok, "status": "ready" if ok else "degraded",
                              "checks": checks}, status=200 if ok else 503)


def static_version() -> str:
    """Отпечаток style.css — подставляется в ссылку как ?v=…

    Webview Telegram держит очень цепкий кэш: после обновления он отдавал
    СТАРЫЙ style.css к НОВОМУ html, и мини-приложение разъезжалось (в Safari
    при этом всё было хорошо — там кэш свежий). Меняется файл — меняется
    адрес, и webview обязан скачать новый.
    """
    try:
        f = BASE_DIR / "static" / "style.css"
        st = f.stat()
        return hashlib.md5(f"{st.st_mtime_ns}:{st.st_size}".encode()).hexdigest()[:10]
    except Exception:
        return "0"


def _store_mw():
    from webapp import store as _store_web
    return _store_web.store_middleware


def create_app() -> web.Application:
    # Лимит намеренно небольшой: Railway обрывает долгие загрузки по таймауту прокси
    # (не настраивается из кода приложения), поэтому большому файлу лучше сразу
    # чётко отказать, чем зависать на несколько минут и оборваться само по себе.
    app = web.Application(
        client_max_size=20 * 1024 * 1024,  # 20МБ
        # request_context — снаружи: код запроса появляется до обработки ошибки,
        # и на странице ошибки виден настоящий код, а не «-».
        middlewares=[request_context_middleware, error_pages_middleware],
    )
    # Все ли файлы на сервере из одной версии — сразу при запуске (итог в лог)
    try:
        from webapp import build_check as _bc
        _bc.check()
    except Exception as e:
        log.warning("проверка версии файлов: %s", e)

    # Safari и webview Telegram строже к кукам: на https нужна пометка Secure,
    # иначе браузер может её не сохранить — и человек «выпадает» из аккаунта.
    _https = str(getattr(config, "SITE_URL", "") or "").startswith("https://")
    setup_session(app, EncryptedCookieStorage(
        _session_secret_bytes(),
        cookie_name="smartent_session",
        max_age=SESSION_MAX_AGE,
        httponly=True,
        samesite="Lax",
        secure=_https or None,
        path="/",
    ))
    # v104: витрина — после сессий (ей нужен вход и предпросмотр админа), до страниц
    app.middlewares.append(_store_mw())

    aiohttp_jinja2.setup(
        app, loader=jinja2.FileSystemLoader(str(BASE_DIR / "templates"))
    )

    app.router.add_get("/", index)
    app.router.add_get("/auth/telegram-callback", telegram_callback)
    app.router.add_post("/auth/webapp", auth_webapp)
    app.router.add_get("/auth/ping", auth_ping)
    app.router.add_get("/health", health_live)
    app.router.add_get("/health/live", health_live)
    app.router.add_get("/health/ready", health_ready)
    app.router.add_get("/cabinet", cabinet)
    app.router.add_get("/logout", logout)
    app.router.add_static("/static/", path=str(BASE_DIR / "static"), name="static")

    learning.register_routes(app)
    hub.register_routes(app)
    appeals_web.register_routes(app)
    accounts.register_routes(app)
    modes.register_routes(app)
    zachet.register_routes(app)
    live.register_routes(app)
    mistakes.register_routes(app)
    music.register_routes(app)
    publications.register_routes(app)
    broadcast_links.register_routes(app)
    rewards_web.register_routes(app)
    autoruns_web.register_routes(app)
    diag_web.register_routes(app)
    favorites_web.register_routes(app)
    test_web.register_routes(app)
    builder_web.register_routes(app)
    interactive_web.register_routes(app)
    lesson_blocks_web.register_routes(app)
    trash_web.register_routes(app)
    owner_web.register_routes(app)
    admin_hub.register_routes(app)
    announce_web.register_routes(app)
    lesson_materials_web.register_routes(app)
    storage_web.register_routes(app)
    menu_web.register_routes(app)
    from webapp import questions_export_web as _qex      # v115: вопросы урока/раздела в ZIP и TXT
    _qex.register_routes(app)
    from webapp import bulk_tests_web as _bulk          # v119: импорт и экспорт тестов предметом целиком
    _bulk.register_routes(app)
    from webapp import store as _store_web
    _store_web.register_routes(app)      # v104: витрина
    from webapp import site_bg_web as _bg_web
    _bg_web.register_routes(app)         # v105: свой фон сайта кодом
    app.on_startup.append(trash_web.start_purge_loop)

    return app


async def start_web_server() -> None:
    app = create_app()
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", config.WEB_PORT)
    await site.start()
    log.info("Сайт запущен на порту %s", config.WEB_PORT)


# ───────────────────────── сайт в своём потоке ─────────────────────────
# Бот и сайт раньше делили ОДИН цикл событий. Любой обработчик бота, который
# что-то считает прямо в цикле (а таких сотни), на это время останавливал и
# сайт: страница не открывалась, кнопка «не нажималась». Теперь у сайта свой
# поток и свой цикл — бот может быть занят, сайт продолжает отвечать.

# Сколько потоков одновременно готовят страницы. Python выполняет код по
# одному потоку за раз: когда базу читают 20–30 потоков сразу, они больше
# ждут друг друга, чем работают (замер: 60 страниц предмета — 0,3 с на двух
# потоках и 2,3 с на тридцати двух). Поэтому обычная работа идёт в малом
# пуле, а долгие операции (бэкап, копирование предмета, PDF) — в отдельном,
# чтобы не занимать очередь страниц.
SITE_FAST_WORKERS = max(2, int(os.getenv("SITE_FAST_WORKERS", "4") or 4))
SITE_HEAVY_WORKERS = max(1, int(os.getenv("SITE_HEAVY_WORKERS", "4") or 4))
_HEAVY_FUNCS = {
    "_restore_backup_sync", "_build_backup_zip_sync", "copy_subject_full", "copy_section_full",
    "copy_lesson_full", "convert_subject", "convert_lesson", "_pdf", "_content_from_upload_sync",
    "_test_text_from_upload_sync", "_save_lesson_images_sync", "_personal", "compare",
    "_delete_subject_cascade_sync", "_delete_section_cascade_sync", "snapshot_to", "_write",
    "_insert_and_images", "_video_from_post_sync", "build_mistakes_sync", "top_mistakes_sync",
    "_notes_log_sync", "_premium_log_sync", "journal_ctx_sync", "_live_report_sync",
    "burn_in", "_watermark_image_bytes", "diagnose_sync", "trash_subject", "trash_section", "restore_many",
    "purge_expired", "purge_many", "export_users_sync", "export_results_sync",
}

import concurrent.futures as _cf
import contextvars as _cv
import functools as _ft
import threading as _threading


class _SiteExecutor(_cf.ThreadPoolExecutor):
    """Пул потоков сайта: быстрые задачи — в малый пул, долгие — в отдельный."""

    def __init__(self):
        super().__init__(max_workers=SITE_FAST_WORKERS, thread_name_prefix="site")
        self._heavy = _cf.ThreadPoolExecutor(max_workers=SITE_HEAVY_WORKERS, thread_name_prefix="site-heavy")
        self._mu = _threading.Lock()
        self._running = {}              # поток → когда начал текущую задачу

    @staticmethod
    def _name(fn) -> str:
        # asyncio.to_thread заворачивает вызов в partial(Context.run, func, *args)
        try:
            if isinstance(fn, _ft.partial) and fn.args and getattr(fn.func, "__name__", "") == "run":
                fn = fn.args[0]
            while isinstance(fn, _ft.partial):
                fn = fn.func
            return getattr(fn, "__name__", "") or ""
        except Exception:
            return ""

    def submit(self, fn, /, *args, **kwargs):
        name = self._name(fn)
        if name in _HEAVY_FUNCS:
            return self._heavy.submit(fn, *args, **kwargs)
        queued = time.monotonic()
        # Клапан: все быстрые потоки уже дольше 1,5 с заняты чем-то долгим
        # (функция, которой нет в списке долгих) — очередь страниц не копим,
        # задача уходит в запасной пул.
        with self._mu:
            jammed = (len(self._running) >= SITE_FAST_WORKERS
                      and queued - max(self._running.values()) > 1.5)

        def task():
            started = time.monotonic()
            ident = _threading.get_ident()
            with self._mu:
                self._running[ident] = started
            try:
                return fn(*args, **kwargs)
            finally:
                with self._mu:
                    self._running.pop(ident, None)
                wait, took = started - queued, time.monotonic() - started
                if wait > 1.0:
                    diag.record("slow", f"Очередь потоков сайта: «{name or '?'}» ждала {wait:.1f} с",
                                ms=int(wait * 1000), route=f"очередь: {name or '?'}")
                elif took > 5.0:
                    diag.record("slow", f"Долгая задача в потоке сайта: «{name or '?'}» — {took:.1f} с",
                                ms=int(took * 1000), route=f"задача: {name or '?'}")

        if jammed:
            return self._heavy.submit(task)
        return super().submit(task)

    def shutdown(self, wait=True, *, cancel_futures=False):
        try:
            self._heavy.shutdown(wait=wait, cancel_futures=cancel_futures)
        finally:
            super().shutdown(wait=wait, cancel_futures=cancel_futures)


_site_thread = None
_site_loop = None


def _site_thread_main(ready: "_threading.Event") -> None:
    global _site_loop
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    loop.set_default_executor(_SiteExecutor())
    _site_loop = loop
    try:
        loop.run_until_complete(start_web_server())
        diag.watch_loop("сайт", loop)
    except Exception:
        log.exception("Сайт не запустился")
        ready.set()
        return
    ready.set()
    try:
        loop.run_forever()
    except Exception:
        log.exception("Цикл сайта остановился")


# Как часто Python передаёт управление между потоками. По умолчанию — раз в
# 5 мс: пока поток бота что-то считает, каждый запрос страницы к базе ждёт
# своей очереди до 5 мс, а запросов на странице сотни (замер: страница
# предмета при занятом боте — 800 мс и больше вместо 2 мс). При 0,2 мс та же
# страница открывается за 20–40 мс.
SITE_SWITCH_INTERVAL = float(os.getenv("SITE_SWITCH_INTERVAL", "0.0002") or 0.0002)


def start_in_thread(wait: float = 20.0) -> bool:
    """Запустить сайт в отдельном потоке со своим циклом событий."""
    global _site_thread
    if _site_thread is not None and _site_thread.is_alive():
        return True
    try:
        import sys as _sys
        if 0 < SITE_SWITCH_INTERVAL < _sys.getswitchinterval():
            _sys.setswitchinterval(SITE_SWITCH_INTERVAL)
    except Exception:
        log.warning("не удалось настроить переключение потоков", exc_info=True)
    ready = _threading.Event()
    _site_thread = _threading.Thread(target=_site_thread_main, args=(ready,), name="site-loop", daemon=True)
    _site_thread.start()
    ready.wait(wait)
    return _site_loop is not None and _site_loop.is_running() or _site_thread.is_alive()
