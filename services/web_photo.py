"""
v119: картинка вопроса, загруженная на сайте (web_image_path), — и в боте.

Вопросы из массового импорта, из ZIP урока и из конструктора сайта хранят картинку файлом на диске, а не
file_id Telegram. Раньше бот такие картинки просто не показывал. Теперь:

  ref(q)        — что отправлять: file_id Telegram, а если его нет — «web:<имя файла>» (файл на диске);
  input_file(r) — для send_photo: file_id как есть, «web:…» — байтами с диска;
  remember(r,m) — после первой отправки запомнить file_id Telegram: дальше всем — без повторной загрузки;
  read(r)       — байты (для водяного знака и картинок-контекста), с диска или из кэша.

В базе ничего не меняется (photo_file_id не пишем: это пометило бы копии предметов «изменёнными»).
"""
import logging
import os
from typing import Optional

log = logging.getLogger(__name__)

PREFIX = "web:"
_file_ids: "dict[str, str]" = {}       # имя файла → file_id Telegram (после первой отправки)
_bytes: "dict[str, bytes]" = {}
_order: list = []
CACHE_MAX = 80


def _path(name: str):
    from webapp import lesson_import
    return lesson_import.upload_dir() / os.path.basename(name)


def ref(q: dict) -> Optional[str]:
    if not q:
        return None
    fid = q.get("photo_file_id") or q.get("image_file_id")
    if fid:
        return fid
    web = (q.get("web_image_path") or "").strip()
    if not web:
        return None
    name = os.path.basename(web)
    if name in _file_ids:
        return _file_ids[name]
    try:
        if _path(name).exists():
            return PREFIX + name
    except Exception as e:
        log.info("картинка вопроса %s: %s", name, e)
    return None


def is_web(r) -> bool:
    return isinstance(r, str) and r.startswith(PREFIX)


def read(r: str) -> bytes:
    name = r[len(PREFIX):]
    hit = _bytes.get(name)
    if hit is not None:
        return hit
    data = _path(name).read_bytes()
    _bytes[name] = data
    _order.append(name)
    while len(_order) > CACHE_MAX:
        _bytes.pop(_order.pop(0), None)
    return data


def input_file(r):
    if not is_web(r):
        return r
    from aiogram.types import BufferedInputFile
    name = r[len(PREFIX):]
    return BufferedInputFile(read(r), filename=name if "." in name else name + ".jpg")


def remember(r, msg) -> None:
    """Отправили «web:…» без знака — запомнить file_id, чтобы следующим ученикам не загружать заново."""
    try:
        if is_web(r) and msg is not None and getattr(msg, "photo", None):
            _file_ids[r[len(PREFIX):]] = msg.photo[-1].file_id
    except Exception:
        pass
