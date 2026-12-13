"""v122: память процесса на сервере (Railway, Linux).

Почему «Занято памяти 1582 МБ». Бот и сайт — один процесс Python с десятками потоков (база, картинки,
сайт). Стандартный распределитель памяти Linux (glibc) даёт каждому потоку свою «кучу» (арену) и
почти не возвращает освобождённое системе: после конкурса с тысячами картинок процесс так и держит
полтора гигабайта, хотя сам бот использует несколько сотен мегабайт. Railway берёт плату за занятую
память, а тревога «Бот под нагрузкой» срабатывала снова и снова.

Что делаем:
  • tune() — в самом начале запуска: не больше MALLOC_ARENAS (по умолчанию 2) арен на весь процесс
    (то же, что переменная окружения MALLOC_ARENA_MAX=2, но без настройки Railway);
  • trim() — сборка мусора Python и malloc_trim(0): освобождённая память возвращается системе.
    Зовёт load_monitor раз в 10 минут и перед тревогой о памяти, и кнопка «🧹 Освободить память».
На macOS и Windows (разработка) ничего не делает.
"""
import ctypes
import gc
import logging
import os
import sys

log = logging.getLogger(__name__)

M_ARENA_MAX = -8          # константа glibc для mallopt
_libc = None
_state = {"tuned": False, "arenas": None, "trims": 0, "freed_mb": 0.0, "last": None}


def _glibc():
    global _libc
    if _libc is not None:
        return _libc or None
    _libc = False
    if not sys.platform.startswith("linux"):
        return None
    try:
        lib = ctypes.CDLL(None)                       # сам процесс: в нём уже есть libc
        lib.malloc_trim.argtypes = [ctypes.c_size_t]
        lib.malloc_trim.restype = ctypes.c_int
        lib.mallopt.argtypes = [ctypes.c_int, ctypes.c_int]
        lib.mallopt.restype = ctypes.c_int
        _libc = lib
    except (OSError, AttributeError) as e:            # не glibc (например, musl) — оставляем как есть
        log.info("память: malloc_trim недоступен (%s)", e)
        _libc = False
    return _libc or None


def tune() -> bool:
    """Ограничить число арен. Звать как можно раньше — до запуска потоков. True — применено."""
    if _state["tuned"]:
        return True
    lib = _glibc()
    if lib is None:
        return False
    if os.getenv("MALLOC_ARENA_MAX"):                 # уже задано окружением — glibc сам его применил
        _state.update(tuned=True, arenas=int(os.getenv("MALLOC_ARENA_MAX") or 0) or None)
        return True
    try:
        n = max(1, int(os.getenv("MALLOC_ARENAS", "2") or 2))
    except ValueError:
        n = 2
    try:
        ok = lib.mallopt(M_ARENA_MAX, n) == 1
    except Exception as e:
        log.warning("память: mallopt: %s", e)
        return False
    _state.update(tuned=ok, arenas=n if ok else None)
    if ok:
        log.info("память: не больше %s арен на процесс", n)
    return ok


def rss_mb() -> float:
    """Сколько памяти процесс занимает сейчас (Linux: /proc; иначе — пик)."""
    try:
        with open("/proc/self/statm") as f:
            pages = int(f.read().split()[1])
        return pages * os.sysconf("SC_PAGE_SIZE") / 1048576
    except Exception:
        import resource
        r = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return r / 1048576 if sys.platform == "darwin" else r / 1024


def trim(collect: bool = True) -> dict:
    """Собрать мусор (collect) и вернуть свободную память системе. {"before", "after", "freed"} в МБ."""
    before = rss_mb()
    if collect:
        gc.collect()
    lib = _glibc()
    if lib is not None:
        try:
            lib.malloc_trim(0)
        except Exception as e:
            log.warning("память: malloc_trim: %s", e)
    after = rss_mb()
    freed = max(0.0, before - after)
    _state["trims"] += 1
    _state["freed_mb"] += freed
    _state["last"] = {"before": round(before), "after": round(after), "freed": round(freed)}
    if freed >= 50:
        log.info("память: освобождено %.0f МБ (%.0f → %.0f)", freed, before, after)
    return dict(_state["last"])


def limit_mb():
    """Предел памяти контейнера (Railway), если его видно. None — неизвестно."""
    for path in ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes"):
        try:
            with open(path) as f:
                raw = f.read().strip()
            if raw and raw != "max":
                v = int(raw) / 1048576
                if 64 <= v < 1024 * 1024:             # «без предела» cgroup v1 пишет огромное число
                    return v
        except Exception:
            continue
    return None


def state() -> dict:
    return dict(_state, supported=_glibc() is not None)
