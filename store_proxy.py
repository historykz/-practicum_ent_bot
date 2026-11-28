"""
Витрина без своего домена (v106): маленький передатчик для второго сервиса Railway.

Railway даёт каждому сервису один бесплатный адрес вида <имя>.up.railway.app.
Второй сервис с этим файлом получает свой адрес (например smartent-kurs.up.railway.app)
и просто передаёт все запросы основному серверу Smart ENT с пометкой «это витрина».
Уроки, база и админка — общие, на основном сервере; здесь ничего не хранится.

Переменные второго сервиса в Railway:
  STORE_PROXY_ONLY=1    — main.py при этой переменной запускает только передатчик (не бота!)
  STORE_PROXY_KEY=...   — ключ из админки «🛒 Витрина → Настройки» (сервер доверяет IP покупателя)
  STORE_TARGET=...      — адрес основного сервера (по умолчанию адрес Smart ENT)
  PORT                  — Railway ставит сам
"""
import asyncio
import logging
import os

from aiohttp import ClientSession, ClientTimeout, TCPConnector, web

TARGET = (os.getenv("STORE_TARGET") or "https://practicumentbot-production.up.railway.app").rstrip("/")
KEY = (os.getenv("STORE_PROXY_KEY") or "").strip() or "1"
HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailers",
       "transfer-encoding", "upgrade", "host"}
log = logging.getLogger("store_proxy")

DOWN = ("<!doctype html><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<div style='font:16px system-ui;max-width:460px;margin:15vh auto;padding:0 20px;text-align:center'>"
        "<h2>Сайт обновляется</h2><p>Обновите страницу через минуту.</p></div>")


def client_ip(request: web.Request) -> str:
    # Railway дописывает настоящий адрес посетителя последним
    xff = request.headers.get("X-Forwarded-For") or ""
    return (xff.split(",")[-1].strip() if xff else (request.remote or ""))[:64]


async def handle(request: web.Request) -> web.StreamResponse:
    if request.path == "/__proxy_health":
        return web.Response(text="ok")
    headers = [(k, v) for k, v in request.headers.items() if k.lower() not in HOP]
    headers += [("X-Smartent-Store", KEY), ("X-Smartent-Client-IP", client_ip(request)),
                ("X-Forwarded-Host", request.host)]
    data = request.content if request.body_exists else None
    session: ClientSession = request.app["session"]
    try:
        async with session.request(request.method, TARGET + request.raw_path, headers=headers, data=data,
                                   allow_redirects=False) as r:
            resp = web.StreamResponse(status=r.status, reason=r.reason)
            for k, v in r.headers.items():
                if k.lower() not in HOP:
                    resp.headers.add(k, v)
            await resp.prepare(request)
            async for chunk in r.content.iter_chunked(65536):
                await resp.write(chunk)
            await resp.write_eof()
            return resp
    except (asyncio.TimeoutError, OSError) as e:
        log.warning("передатчик: основной сервер не ответил: %s", e)
        return web.Response(status=502, text=DOWN, content_type="text/html")


async def _start(app: web.Application) -> None:
    # Ответ передаём как есть: без распаковки, с теми же заголовками сжатия и длины
    app["session"] = ClientSession(auto_decompress=False, timeout=ClientTimeout(total=None, connect=20, sock_read=300),
                                   connector=TCPConnector(limit=200))


async def _stop(app: web.Application) -> None:
    await app["session"].close()


def build_app() -> web.Application:
    app = web.Application(client_max_size=1024 ** 3)
    app.router.add_route("*", "/{tail:.*}", handle)
    app.on_startup.append(_start)
    app.on_cleanup.append(_stop)
    return app


def run() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    port = int(os.getenv("PORT", "8080"))
    log.info("передатчик витрины: порт %s → %s", port, TARGET)
    web.run_app(build_app(), host="0.0.0.0", port=port, print=None)


if __name__ == "__main__":
    run()
