"""
Модуль базы данных.
Использует sqlite3 без ORM.
Содержит инициализацию схемы и универсальные хелперы.

ВАЖНО:
- Соединение хранится одно на процесс (SQLite не очень любит много открытых соединений).
- check_same_thread=False, потому что aiogram использует asyncio (но мы оборачиваем вызовы в asyncio.to_thread).
- Включён WAL для лучшей производительности при параллельных чтениях.
"""
import os
import sqlite3
import threading
import time
import logging
from contextlib import contextmanager
from typing import Any, Iterable, Optional

from config import DB_PATH

logger = logging.getLogger(__name__)

# Глобальное соединение с локом для безопасной работы из разных потоков/корутин.
# Через него идут ЗАПИСИ — строго по очереди, как и раньше.
_conn: Optional[sqlite3.Connection] = None
_lock = threading.RLock()

# ЧТЕНИЕ идёт через отдельное соединение на каждый поток и БЕЗ общего замка.
# WAL-режим SQLite позволяет читать параллельно, пока кто-то пишет; раньше
# же все запросы — и чтение, и запись — стояли в одной очереди, и при
# наплыве людей страницы ждали друг друга. Поколение нужно, чтобы после
# замены файла базы (восстановление из бэкапа) старые соединения переоткрылись.
_read_local = threading.local()
_generation = 0


class _ReadGate:
    """Читатели проходят параллельно; на время подмены файла базы вход закрыт,
    а подмена ждёт, пока уже начатые запросы дочитают.

    Без этого файл базы менялся «под ногами» у открытых соединений других
    потоков (сайт и бот продолжают работать во время восстановления): их
    WAL-индекс переставал совпадать с файлом, и любое обращение отвечало
    «database disk image is malformed» или «disk I/O error».
    """

    def __init__(self):
        self._cv = threading.Condition()
        self._readers = 0
        self._closed = False
        self._depth = threading.local()

    def __enter__(self):
        depth = getattr(self._depth, "n", 0)
        if depth == 0:
            with self._cv:
                while self._closed:
                    self._cv.wait()
                self._readers += 1
        self._depth.n = depth + 1
        return self

    def __exit__(self, *exc):
        depth = getattr(self._depth, "n", 1) - 1
        self._depth.n = depth
        if depth == 0:
            with self._cv:
                self._readers -= 1
                if self._readers == 0:
                    self._cv.notify_all()
        return False

    @contextmanager
    def exclusive(self, timeout: float = 120.0):
        """Закрыть вход и дождаться, пока текущие читатели закончат."""
        with self._cv:
            self._closed = True
            deadline = time.monotonic() + timeout
            while self._readers > 0:
                left = deadline - time.monotonic()
                if left <= 0:
                    logger.warning("Подмена базы: читатели не освободились за %s с — "
                                   "продолжаем", timeout)
                    break
                self._cv.wait(left)
        try:
            yield
        finally:
            with self._cv:
                self._closed = False
                self._cv.notify_all()


_read_gate = _ReadGate()


def get_conn() -> sqlite3.Connection:
    """Получить (или создать) глобальное соединение с БД (для записи)."""
    global _conn
    if _conn is None:
        _conn = sqlite3.connect(DB_PATH, check_same_thread=False, isolation_level=None,
                                 timeout=30)
        _conn.row_factory = sqlite3.Row
        _conn.execute("PRAGMA journal_mode=WAL;")
        _conn.execute("PRAGMA foreign_keys=ON;")
        _conn.execute("PRAGMA synchronous=NORMAL;")
        _conn.execute("PRAGMA busy_timeout=30000;")
    return _conn


def _read_conn() -> sqlite3.Connection:
    """Соединение только для чтения — своё у каждого потока."""
    conn = getattr(_read_local, "conn", None)
    gen = getattr(_read_local, "gen", None)
    if conn is None or gen != _generation:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        get_conn()                 # файл и WAL должны существовать до читателей
        conn = sqlite3.connect(DB_PATH, check_same_thread=False, isolation_level=None,
                               timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=30000;")
        _read_local.conn = conn
        _read_local.gen = _generation
    return conn


@contextmanager
def db_lock():
    """Контекстный менеджер для блокировки соединения."""
    with _lock:
        yield get_conn()


@contextmanager
def transaction():
    """v113: несколько записей одним целым — либо все, либо ни одной.

    Ответ ученика = строка ответа + сдвиг на следующий вопрос + счётчик. Раньше это были три
    отдельные записи: если бот падал между ними, ответ был сохранён, а тест «стоял» на том же
    вопросе. Внутри — обычные db.execute (замок тот же, повторный вход разрешён). Читать то,
    что только что записали внутри транзакции, — через conn.execute(...), а не fetchone."""
    with _lock:
        conn = get_conn()
        depth = getattr(_tl, "tx_depth", 0)
        if depth:
            _tl.tx_depth = depth + 1
            try:
                yield conn
            finally:
                _tl.tx_depth = depth
            return
        conn.execute("BEGIN IMMEDIATE")
        _tl.tx_depth = 1
        try:
            yield conn
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise
        else:
            conn.execute("COMMIT")
        finally:
            _tl.tx_depth = 0


# Последний вставленный id — СВОЙ у каждого потока. Соединение записи одно
# на всех, и «SELECT last_insert_rowid()» отдельным запросом под нагрузкой
# возвращал id чужой вставки, сделанной другим потоком между INSERT и SELECT:
# ответы уходили в чужую попытку теста. Теперь id запоминается прямо в момент
# INSERT, под тем же захватом замка, — гонки нет.
_tl = threading.local()


def execute(sql: str, params: Iterable[Any] = ()) -> sqlite3.Cursor:
    """Выполнить SQL и вернуть курсор."""
    with db_lock() as conn:
        cur = conn.execute(sql, params)
        if cur.lastrowid:
            _tl.lastrowid = cur.lastrowid
        return cur


def executemany(sql: str, seq: Iterable[Iterable[Any]]) -> sqlite3.Cursor:
    """Выполнить SQL для последовательности параметров."""
    with db_lock() as conn:
        cur = conn.executemany(sql, seq)
        if cur.lastrowid:
            _tl.lastrowid = cur.lastrowid
        return cur


_LASTROWID_RE = __import__("re").compile(r"last_insert_rowid\(\)\s*(?:as\s+(\w+))?",
                                         __import__("re").IGNORECASE)


def _lastrowid_row(sql: str):
    """Ответ на «SELECT last_insert_rowid() [AS x]» из памяти своего потока."""
    m = _LASTROWID_RE.search(sql)
    key = (m.group(1) if m and m.group(1) else "last_insert_rowid()")
    value = getattr(_tl, "lastrowid", None)
    if value is None:
        with db_lock() as conn:            # этот поток ещё ничего не вставлял
            value = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    return _RowDict({key: value})


def _quick_check(path: str) -> str:
    """«ok» или текст первой найденной проблемы в файле базы."""
    con = sqlite3.connect(path, timeout=30)
    try:
        row = con.execute("PRAGMA quick_check").fetchone()
        return (row[0] if row else "empty") or "empty"
    finally:
        con.close()


def integrity_check() -> str:
    """Полная проверка живой базы: «ok» или описание проблемы."""
    with db_lock() as conn:
        row = conn.execute("PRAGMA integrity_check").fetchone()
        return (row[0] if row else "empty") or "empty"


def snapshot_to(dest_path: str) -> None:
    """Консистентный снимок БД в файл.

    Копируем встроенным backup API SQLite с отдельного соединения: он читает
    базу как единый снимок и не боится того, что бот и сайт в это время пишут.
    Глобальный замок держим только на короткий checkpoint, а не на всё
    копирование — сайт не зависает (раньше из-за долгого замка был 502).
    Готовый файл проверяем: битую копию не отдаём никогда.
    """
    with _lock:
        try:
            get_conn().execute("PRAGMA wal_checkpoint(PASSIVE)")
        except Exception:
            pass
    for stale in (dest_path, dest_path + "-wal", dest_path + "-shm"):
        try:
            os.remove(stale)
        except OSError:
            pass
    src = sqlite3.connect(DB_PATH, timeout=60)
    try:
        src.execute("PRAGMA busy_timeout=60000;")
        dst = sqlite3.connect(dest_path)
        try:
            src.backup(dst)          # весь файл одним проходом — единый снимок
            # Снимок наследует WAL-заголовок живой базы. Переводим его в
            # обычный режим: всё содержимое оказывается в одном файле, рядом
            # не остаётся -wal/-shm, и в архив уходит полная база, а не её
            # часть без «хвоста» из журнала.
            dst.execute("PRAGMA journal_mode=DELETE")
        finally:
            dst.close()
    finally:
        src.close()
    for stale in (dest_path + "-wal", dest_path + "-shm"):
        try:
            os.remove(stale)
        except OSError:
            pass
    verdict = _quick_check(dest_path)
    if verdict != "ok":
        try:
            os.remove(dest_path)
        except OSError:
            pass
        raise RuntimeError(f"снимок базы не прошёл проверку: {verdict}")


def replace_database(new_db_path: str) -> None:
    """Заменить рабочую БД содержимым new_db_path — безопасно для живого процесса.

    Как было: файл перезаписывался на месте, а -wal/-shm удалялись, пока
    соединения других потоков (сайт, бот) держали их открытыми. Их WAL-индекс
    переставал совпадать с содержимым файла → «database disk image is
    malformed» / «disk I/O error», восстановление откатывалось, а живая база
    могла остаться битой.

    Как стало:
      1. новый файл проверяется (quick_check) до каких-либо действий;
      2. копируется рядом с базой (тот же каталог) и сбрасывается на диск;
      3. под замком записи и с закрытым входом для читателей закрывается
         соединение записи, убираются старые -wal/-shm и файл подменяется
         атомарным os.replace — дескрипторы других потоков остаются на старом
         inode и в новую базу ничего дописать не могут;
      4. переоткрытое соединение проверяет уже живую базу; при неудаче —
         исключение, и вызывающий код делает откат.
    """
    global _conn, _generation
    import shutil
    verdict = _quick_check(new_db_path)
    if verdict != "ok":
        raise RuntimeError(f"файл базы для восстановления повреждён: {verdict}")
    incoming = DB_PATH + ".incoming"
    for stale in (incoming, incoming + "-wal", incoming + "-shm"):
        try:
            os.remove(stale)
        except OSError:
            pass
    shutil.copy2(new_db_path, incoming)
    with open(incoming, "rb+") as f:
        os.fsync(f.fileno())
    with _lock, _read_gate.exclusive():
        _generation += 1           # читатели переоткроют соединения на новый файл
        if _conn is not None:
            try:
                _conn.close()
            except Exception:
                pass
            _conn = None
        own_reader = getattr(_read_local, "conn", None)
        if own_reader is not None:
            try:
                own_reader.close()
            except Exception:
                pass
            _read_local.conn = None
        for suffix in ("-wal", "-shm"):
            try:
                os.remove(DB_PATH + suffix)
            except OSError:
                pass
        os.replace(incoming, DB_PATH)
        try:
            dfd = os.open(os.path.dirname(os.path.abspath(DB_PATH)) or ".", os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        except OSError:
            pass
        row = get_conn().execute("PRAGMA quick_check").fetchone()
        verdict = (row[0] if row else "empty") or "empty"
        if verdict != "ok":
            raise RuntimeError(f"после замены база не прошла проверку: {verdict}")


class _RowDict(dict):
    """Словарь с защитой от KeyError — для совместимости с .get() и [key]."""
    pass


def _row_to_dict(row) -> Optional[_RowDict]:
    """Конвертирует sqlite3.Row в dict-подобный объект."""
    if row is None:
        return None
    if isinstance(row, dict):
        return _RowDict(row)
    try:
        return _RowDict({k: row[k] for k in row.keys()})
    except Exception:
        return _RowDict(dict(row))


def _needs_write_conn(sql: str) -> bool:
    """last_insert_rowid() и changes() привязаны к соединению, на котором
    был INSERT/UPDATE. Такие запросы обязаны идти туда же, где пишем, —
    иначе с соединения для чтения вернётся 0, и код получит «пустой» id."""
    low = sql.lower()
    return "last_insert_rowid" in low or "changes()" in low


def fetchone(sql: str, params: Iterable[Any] = ()) -> Optional[dict]:
    """Вернуть одну строку как dict (с поддержкой .get()) или None.

    Читаем через соединение своего потока, не занимая общий замок записи."""
    if "last_insert_rowid" in sql.lower():
        return _lastrowid_row(sql)
    if _needs_write_conn(sql):
        with db_lock() as conn:
            return _row_to_dict(conn.execute(sql, params).fetchone())
    with _read_gate:
        cur = _read_conn().execute(sql, params)
        row = cur.fetchone()
    return _row_to_dict(row)


def fetchall(sql: str, params: Iterable[Any] = ()) -> list[dict]:
    """Вернуть все строки как dict-объекты (параллельное чтение, см. fetchone)."""
    if _needs_write_conn(sql):
        with db_lock() as conn:
            return [_row_to_dict(r) for r in conn.execute(sql, params).fetchall() if r is not None]
    with _read_gate:
        cur = _read_conn().execute(sql, params)
        rows = cur.fetchall()
    return [_row_to_dict(r) for r in rows if r is not None]


def init_db() -> None:
    """
    Инициализация всех таблиц.
    Безопасна для повторного запуска (CREATE IF NOT EXISTS).
    """
    logger.info("Инициализация базы данных %s", DB_PATH)
    with db_lock() as conn:
        cur = conn.cursor()

        # --- USERS ---
        cur.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY,
            tg_id INTEGER UNIQUE NOT NULL,
            username TEXT,
            first_name TEXT,
            last_name TEXT,
            language TEXT DEFAULT 'ru',
            school TEXT,
            city TEXT,
            invited_by INTEGER,
            current_streak INTEGER DEFAULT 0,
            best_streak INTEGER DEFAULT 0,
            last_daily_date TEXT,
            is_blocked INTEGER DEFAULT 0,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        """)

        # --- ADMINS (для тех, кто не в ADMIN_IDS, но получил права через бота) ---
        cur.execute("""
        CREATE TABLE IF NOT EXISTS admins (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tg_id INTEGER UNIQUE NOT NULL,
            granted_by INTEGER,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        """)

        # --- TESTS ---
        cur.execute("""
        CREATE TABLE IF NOT EXISTS tests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            description TEXT DEFAULT '',
            subject TEXT DEFAULT '',
            grade INTEGER DEFAULT 0,
            category TEXT DEFAULT '',
            language TEXT NOT NULL DEFAULT 'ru',
            test_type TEXT DEFAULT 'regular',  -- regular, mock, quiz, daily, duel, tournament, adaptive
            status TEXT DEFAULT 'active',       -- active, hidden, finished
            is_paid INTEGER DEFAULT 0,
            price INTEGER DEFAULT 0,
            attempts_limit INTEGER DEFAULT 0,    -- 0 = без лимита
            first_attempt_only INTEGER DEFAULT 1,
            deadline TEXT,
            shuffle_questions INTEGER DEFAULT 1,
            shuffle_options INTEGER DEFAULT 1,
            show_correct INTEGER DEFAULT 1,
            show_explanation INTEGER DEFAULT 1,
            time_per_question INTEGER DEFAULT 30,
            required_subscription INTEGER DEFAULT 0,
            required_channel TEXT,
            allow_in_group INTEGER DEFAULT 1,
            allow_duel INTEGER DEFAULT 0,
            allow_daily INTEGER DEFAULT 0,
            allow_tournament INTEGER DEFAULT 0,
            display_mode TEXT DEFAULT 'inline',  -- inline или poll
            created_by INTEGER NOT NULL,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_tests_lang ON tests(language);")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_tests_type ON tests(test_type);")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_tests_status ON tests(status);")

        # --- QUESTIONS ---
        cur.execute("""
        CREATE TABLE IF NOT EXISTS questions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            test_id INTEGER NOT NULL,
            text TEXT NOT NULL,
            explanation TEXT DEFAULT '',
            score INTEGER DEFAULT 1,
            image_file_id TEXT,
            topic TEXT DEFAULT '',
            difficulty INTEGER DEFAULT 2,
            poll_id TEXT,
            source_type TEXT DEFAULT 'manual', -- manual, text_import, poll_import, poll_forwarded
            order_num INTEGER DEFAULT 0,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (test_id) REFERENCES tests(id) ON DELETE CASCADE
        );
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_questions_test ON questions(test_id);")

        # --- QUESTION OPTIONS ---
        cur.execute("""
        CREATE TABLE IF NOT EXISTS question_options (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            question_id INTEGER NOT NULL,
            text TEXT NOT NULL,
            is_correct INTEGER DEFAULT 0,
            order_num INTEGER DEFAULT 0,
            FOREIGN KEY (question_id) REFERENCES questions(id) ON DELETE CASCADE
        );
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_options_q ON question_options(question_id);")

        # --- TEST ATTEMPTS ---
        cur.execute("""
        CREATE TABLE IF NOT EXISTS test_attempts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            test_id INTEGER NOT NULL,
            current_question_index INTEGER DEFAULT 0,
            question_order TEXT DEFAULT '',  -- JSON список id вопросов
            options_order TEXT DEFAULT '{}', -- JSON {qid: [option_ids]}
            correct_answers INTEGER DEFAULT 0,
            wrong_answers INTEGER DEFAULT 0,
            skipped_answers INTEGER DEFAULT 0,
            start_time TEXT,
            end_time TEXT,
            status TEXT DEFAULT 'in_progress',  -- in_progress, paused, finished, aborted
            missed_questions_counter INTEGER DEFAULT 0,
            pause_time TEXT,
            is_counted INTEGER DEFAULT 1,
            is_first_attempt INTEGER DEFAULT 1,
            attempt_num INTEGER DEFAULT 1,
            language TEXT DEFAULT 'ru',
            group_id INTEGER,
            started_by_user_id INTEGER,
            score INTEGER DEFAULT 0,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (user_id) REFERENCES users(id),
            FOREIGN KEY (test_id) REFERENCES tests(id) ON DELETE CASCADE
        );
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_attempts_user ON test_attempts(user_id);")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_attempts_test ON test_attempts(test_id);")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_attempts_status ON test_attempts(status);")
        # Составной индекс под самый частый запрос: «лучший результат этого
        # ученика по этому тесту» — он выполняется на каждый урок при показе
        # каталога. Без него при 100 000 учеников это скан по всем попыткам.
        cur.execute("CREATE INDEX IF NOT EXISTS idx_attempts_user_test_status "
                    "ON test_attempts(user_id, test_id, status);")

        # --- ATTEMPT ANSWERS ---
        cur.execute("""
        CREATE TABLE IF NOT EXISTS attempt_answers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            attempt_id INTEGER NOT NULL,
            question_id INTEGER NOT NULL,
            selected_option_id INTEGER,
            is_correct INTEGER DEFAULT 0,
            response_time_ms INTEGER DEFAULT 0,
            skipped INTEGER DEFAULT 0,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (attempt_id) REFERENCES test_attempts(id) ON DELETE CASCADE
        );
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_answers_attempt ON attempt_answers(attempt_id);")

        # Ответ может состоять из НЕСКОЛЬКИХ выбранных вариантов. Старое поле
        # selected_option_id оставляем как есть (в нём первый выбранный) —
        # так все прежние результаты и отчёты продолжают работать.
        try:
            cur.execute("ALTER TABLE attempt_answers ADD COLUMN selected_option_ids TEXT")
        except Exception:
            pass
        cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_answer_q ON attempt_answers(attempt_id, question_id);")

        # --- PAID ACCESS ---
        cur.execute("""
        CREATE TABLE IF NOT EXISTS paid_access (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            test_id INTEGER,
            note_id INTEGER,
            granted_by INTEGER,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(user_id, test_id, note_id)
        );
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_paid_user ON paid_access(user_id);")

        # --- PREMIUM ---
        cur.execute("""
        CREATE TABLE IF NOT EXISTS premium_users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER UNIQUE NOT NULL,
            granted_at TEXT DEFAULT CURRENT_TIMESTAMP,
            expires_at TEXT,  -- NULL = бессрочно
            granted_by_admin INTEGER,
            notified_expired INTEGER DEFAULT 0
        );
        """)

        # --- REQUIRED CHANNELS ---
        cur.execute("""
        CREATE TABLE IF NOT EXISTS required_channels (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            channel_username TEXT NOT NULL,
            title TEXT DEFAULT '',
            is_global INTEGER DEFAULT 0,
            test_id INTEGER,
            note_id INTEGER,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        """)

        # --- IMPORTED POLLS (для трекинга) ---
        # Импорт QuizPoll (v79): временный список вопросов у каждого админа — до «✅ Сохранить»
        cur.execute("""
        CREATE TABLE IF NOT EXISTS poll_import_buffer (
            tg_id INTEGER PRIMARY KEY,
            target TEXT,
            items TEXT DEFAULT '[]',
            updated_at TEXT
        );
        """)
        cur.execute("""
        CREATE TABLE IF NOT EXISTS imported_polls (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            test_id INTEGER NOT NULL,
            poll_id TEXT,
            question_text TEXT,
            raw_data TEXT,
            correct_option_id INTEGER,
            needs_manual_correct_answer INTEGER DEFAULT 0,
            imported_by INTEGER,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        """)

        # --- QUESTION DRAFTS (для poll без correct_option_id) ---
        cur.execute("""
        CREATE TABLE IF NOT EXISTS question_drafts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            test_id INTEGER NOT NULL,
            source_type TEXT DEFAULT 'poll_forwarded',
            question_text TEXT NOT NULL,
            raw_options TEXT NOT NULL,  -- JSON список текстов вариантов
            status TEXT DEFAULT 'pending',  -- pending, completed
            draft_correct_option INTEGER,
            created_by INTEGER,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        """)

        # --- (group_quizzes определена ниже в актуальной версии) ---

        cur.execute("""
        CREATE TABLE IF NOT EXISTS group_quiz_participants (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            group_quiz_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            score INTEGER DEFAULT 0,
            correct_count INTEGER DEFAULT 0,
            wrong_count INTEGER DEFAULT 0,
            joined_at TEXT DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(group_quiz_id, user_id),
            FOREIGN KEY (group_quiz_id) REFERENCES group_quizzes(id) ON DELETE CASCADE
        );
        """)

        cur.execute("""
        CREATE TABLE IF NOT EXISTS group_quiz_answers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            group_quiz_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            question_id INTEGER NOT NULL,
            option_id INTEGER,
            is_correct INTEGER DEFAULT 0,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(group_quiz_id, user_id, question_id)
        );
        """)

        # --- DAILY ---
        cur.execute("""
        CREATE TABLE IF NOT EXISTS daily_tasks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_date TEXT NOT NULL,
            language TEXT NOT NULL,
            subject TEXT DEFAULT '',
            category TEXT DEFAULT '',
            question_ids TEXT NOT NULL,  -- JSON
            mode TEXT DEFAULT 'random',
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(task_date, language)
        );
        """)

        cur.execute("""
        CREATE TABLE IF NOT EXISTS daily_results (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            task_date TEXT NOT NULL,
            correct_answers INTEGER DEFAULT 0,
            wrong_answers INTEGER DEFAULT 0,
            skipped_answers INTEGER DEFAULT 0,
            percentage REAL DEFAULT 0,
            streak INTEGER DEFAULT 0,
            best_streak INTEGER DEFAULT 0,
            completed_at TEXT DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(user_id, task_date)
        );
        """)

        # --- REFERRALS ---
        cur.execute("""
        CREATE TABLE IF NOT EXISTS referrals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            inviter_id INTEGER NOT NULL,
            invited_id INTEGER UNIQUE NOT NULL,
            bonus_granted TEXT DEFAULT '',
            verified INTEGER DEFAULT 0,
            verified_at TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        """)

        # --- ACHIEVEMENTS ---
        cur.execute("""
        CREATE TABLE IF NOT EXISTS user_achievements (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            code TEXT NOT NULL,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(user_id, code)
        );
        """)

        # --- TOURNAMENTS ---
        cur.execute("""
        CREATE TABLE IF NOT EXISTS tournaments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            test_id INTEGER NOT NULL,
            language TEXT DEFAULT 'ru',
            start_at TEXT,
            end_at TEXT,
            prize TEXT DEFAULT '',
            status TEXT DEFAULT 'active',
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        """)
        cur.execute("""
        CREATE TABLE IF NOT EXISTS tournament_results (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tournament_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            score INTEGER DEFAULT 0,
            attempt_id INTEGER,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(tournament_id, user_id)
        );
        """)

        # --- DUELS ---
        cur.execute("""
        CREATE TABLE IF NOT EXISTS duels (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            player1_id INTEGER NOT NULL,
            player2_id INTEGER NOT NULL,
            subject TEXT DEFAULT '',
            question_ids TEXT NOT NULL,
            status TEXT DEFAULT 'active',   -- active, finished, aborted
            winner_id INTEGER,
            score1 INTEGER DEFAULT 0,
            score2 INTEGER DEFAULT 0,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            started_at TEXT,
            finished_at TEXT
        );
        """)

        cur.execute("""
        CREATE TABLE IF NOT EXISTS duel_answers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            duel_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            question_id INTEGER NOT NULL,
            selected_option_id INTEGER,
            is_correct INTEGER DEFAULT 0,
            response_time_ms INTEGER DEFAULT 0,
            score INTEGER DEFAULT 0,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        """)

        # --- NOTES (конспекты) ---
        cur.execute("""
        CREATE TABLE IF NOT EXISTS notes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            description TEXT DEFAULT '',
            subject TEXT DEFAULT '',
            category TEXT DEFAULT '',
            language TEXT NOT NULL DEFAULT 'ru',
            topic TEXT DEFAULT '',
            difficulty INTEGER DEFAULT 2,
            access_type TEXT DEFAULT 'free',  -- free, paid, premium
            price INTEGER DEFAULT 0,
            status TEXT DEFAULT 'active',     -- active, hidden
            created_by INTEGER NOT NULL,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        """)

        cur.execute("""
        CREATE TABLE IF NOT EXISTS note_pages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            note_id INTEGER NOT NULL,
            page_number INTEGER NOT NULL,
            content TEXT NOT NULL,
            image_file_id TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (note_id) REFERENCES notes(id) ON DELETE CASCADE
        );
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_pages_note ON note_pages(note_id);")

        cur.execute("""
        CREATE TABLE IF NOT EXISTS note_homeworks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            note_id INTEGER UNIQUE NOT NULL,
            homework_type TEXT DEFAULT 'test',  -- test, open
            test_id INTEGER,
            open_task_prompt TEXT DEFAULT '',
            open_task_keywords TEXT DEFAULT '',  -- ключевые слова через запятую
            auto_check_enabled INTEGER DEFAULT 1,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (note_id) REFERENCES notes(id) ON DELETE CASCADE
        );
        """)

        cur.execute("""
        CREATE TABLE IF NOT EXISTS user_notes_progress (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            note_id INTEGER NOT NULL,
            last_page INTEGER DEFAULT 0,
            completed INTEGER DEFAULT 0,
            homework_completed INTEGER DEFAULT 0,
            homework_score INTEGER,
            homework_answer TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(user_id, note_id)
        );
        """)

        # --- SETTINGS ---
        cur.execute("""
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT
        );
        """)

        # --- ГРУППЫ, ГДЕ БОТ ---
        cur.execute("""
        CREATE TABLE IF NOT EXISTS known_groups (
            chat_id INTEGER PRIMARY KEY,
            title TEXT,
            type TEXT,                 -- group/supergroup/channel
            added_by INTEGER,          -- tg_id того, кто добавил
            is_bot_admin INTEGER DEFAULT 0,
            seen_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        """)

        # --- ГРУППОВЫЕ ТЕСТЫ (live-сессии) ---
        cur.execute("""
        CREATE TABLE IF NOT EXISTS group_quizzes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id INTEGER NOT NULL,
            test_id INTEGER NOT NULL,
            started_by INTEGER NOT NULL,         -- tg_id админа, запустившего
            status TEXT DEFAULT 'lobby',         -- lobby, running, finished, cancelled
            lobby_message_id INTEGER,
            current_question_index INTEGER DEFAULT 0,
            current_poll_id TEXT,
            current_poll_message_id INTEGER,
            current_poll_correct_index INTEGER,
            current_poll_options TEXT,           -- json
            current_question_started_at TEXT,
            language TEXT DEFAULT 'ru',
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            started_at TEXT,
            finished_at TEXT
        );
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_gq_chat ON group_quizzes(chat_id);")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_gq_status ON group_quizzes(status);")

        # === МИГРАЦИИ для старых БД (раньше была другая схема group_quizzes) ===
        for alter in [
            "ALTER TABLE group_quizzes ADD COLUMN started_by INTEGER",
            "ALTER TABLE group_quizzes ADD COLUMN lobby_message_id INTEGER",
            "ALTER TABLE group_quizzes ADD COLUMN current_poll_id TEXT",
            "ALTER TABLE group_quizzes ADD COLUMN current_poll_message_id INTEGER",
            "ALTER TABLE group_quizzes ADD COLUMN current_poll_correct_index INTEGER",
            "ALTER TABLE group_quizzes ADD COLUMN current_poll_options TEXT",
            "ALTER TABLE group_quizzes ADD COLUMN current_question_started_at TEXT",
            "ALTER TABLE group_quizzes ADD COLUMN started_at TEXT",
        ]:
            try:
                cur.execute(alter)
            except Exception:
                pass

        # Если БД старая — там было started_by_user_id; копируем в started_by
        try:
            cur.execute(
                "UPDATE group_quizzes SET started_by = started_by_user_id "
                "WHERE started_by IS NULL AND started_by_user_id IS NOT NULL")
        except Exception:
            pass

        # Проверяем есть ли старое поле started_by_user_id с NOT NULL — пересоздаём таблицу
        try:
            cols = cur.execute("PRAGMA table_info(group_quizzes)").fetchall()
            col_names = [c[1] for c in cols]
            has_legacy = 'started_by_user_id' in col_names
            if has_legacy:
                logger.info("Обнаружена старая схема group_quizzes, пересоздаём таблицу...")
                # Сохраняем данные
                cur.execute("ALTER TABLE group_quizzes RENAME TO group_quizzes_old")
                # Создаём новую таблицу с правильной схемой
                cur.execute("""
                    CREATE TABLE group_quizzes (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        chat_id INTEGER NOT NULL,
                        test_id INTEGER NOT NULL,
                        started_by INTEGER NOT NULL,
                        status TEXT DEFAULT 'lobby',
                        lobby_message_id INTEGER,
                        current_question_index INTEGER DEFAULT 0,
                        current_poll_id TEXT,
                        current_poll_message_id INTEGER,
                        current_poll_correct_index INTEGER,
                        current_poll_options TEXT,
                        current_question_started_at TEXT,
                        language TEXT DEFAULT 'ru',
                        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                        started_at TEXT,
                        finished_at TEXT
                    )""")
                # Переносим данные
                cur.execute("""
                    INSERT INTO group_quizzes
                        (id, chat_id, test_id, started_by, status,
                         current_question_index, language, finished_at, created_at)
                    SELECT id, chat_id, test_id,
                           COALESCE(started_by, started_by_user_id) AS started_by,
                           status, current_question_index, language, finished_at, created_at
                    FROM group_quizzes_old
                """)
                cur.execute("DROP TABLE group_quizzes_old")
                cur.execute("CREATE INDEX IF NOT EXISTS idx_gq_chat ON group_quizzes(chat_id);")
                cur.execute("CREATE INDEX IF NOT EXISTS idx_gq_status ON group_quizzes(status);")
                logger.info("group_quizzes успешно пересоздана с актуальной схемой")
        except Exception as e:
            logger.warning("Миграция group_quizzes провалилась: %s", e)

        # --- УЧАСТНИКИ ГРУППОВОГО ТЕСТА ---
        cur.execute("""
        CREATE TABLE IF NOT EXISTS group_quiz_players (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            group_quiz_id INTEGER NOT NULL,
            tg_id INTEGER NOT NULL,
            username TEXT,
            full_name TEXT,
            correct_answers INTEGER DEFAULT 0,
            wrong_answers INTEGER DEFAULT 0,
            skipped_answers INTEGER DEFAULT 0,
            total_time_seconds INTEGER DEFAULT 0,
            joined_at TEXT DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(group_quiz_id, tg_id)
        );
        """)

        # --- СТАТИСТИКА ПРОХОЖДЕНИЙ ТЕСТА (для лидерборда) ---
        cur.execute("""
        CREATE TABLE IF NOT EXISTS test_statistics (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            test_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            tg_id INTEGER,
            username TEXT,
            full_name TEXT,
            score INTEGER DEFAULT 0,
            total_questions INTEGER DEFAULT 0,
            correct_answers INTEGER DEFAULT 0,
            wrong_answers INTEGER DEFAULT 0,
            skipped_answers INTEGER DEFAULT 0,
            percentage REAL DEFAULT 0,
            total_time_seconds INTEGER DEFAULT 0,
            average_answer_time REAL DEFAULT 0,
            source_type TEXT DEFAULT 'private', -- private / group
            group_chat_id INTEGER,
            group_quiz_id INTEGER,
            started_at TEXT,
            finished_at TEXT,
            is_first_attempt INTEGER DEFAULT 1,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_ts_test ON test_statistics(test_id);")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_ts_user ON test_statistics(user_id);")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_ts_first ON test_statistics(test_id, is_first_attempt);")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_ts_score ON test_statistics(test_id, score DESC, total_time_seconds ASC);")

        # --- МИГРАЦИИ для существующих БД ---
        try:
            cur.execute("ALTER TABLE premium_users ADD COLUMN notified_expired INTEGER DEFAULT 0")
        except Exception:
            pass

        try:
            cur.execute("ALTER TABLE tests ADD COLUMN is_private INTEGER DEFAULT 0")
        except Exception:
            pass

        # Серийный номер вопроса Q-NNNN
        try:
            cur.execute("ALTER TABLE questions ADD COLUMN serial_no TEXT")
        except Exception:
            pass
        try:
            cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_q_serial ON questions(serial_no)")
        except Exception:
            pass

        # Предупреждения юзера + бан
        try:
            cur.execute("ALTER TABLE users ADD COLUMN appeal_warnings INTEGER DEFAULT 0")
        except Exception:
            pass
        try:
            cur.execute("ALTER TABLE users ADD COLUMN banned_until TEXT")
        except Exception:
            pass

        try:
            cur.execute("ALTER TABLE test_attempts ADD COLUMN paused_at TEXT")
        except Exception:
            pass

        # Таблица апелляций
        cur.execute("""
        CREATE TABLE IF NOT EXISTS appeals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            question_id INTEGER NOT NULL,
            user_tg_id INTEGER NOT NULL,
            user_text TEXT NOT NULL,
            status TEXT DEFAULT 'pending',
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            resolved_by INTEGER,
            resolved_at TEXT
        );
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_appeals_status ON appeals(status);")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_appeals_q ON appeals(question_id);")

        # Бэкфилл серийных номеров для существующих вопросов
        try:
            rows = cur.execute("SELECT id FROM questions WHERE serial_no IS NULL ORDER BY id").fetchall()
            for r in rows:
                qid = r[0] if isinstance(r, tuple) else r['id']
                serial = f"Q-{qid:04d}"
                cur.execute("UPDATE questions SET serial_no=? WHERE id=?", (serial, qid))
        except Exception:
            pass

        # Триггер: автоназначение serial_no новым вопросам
        try:
            cur.execute("""
                CREATE TRIGGER IF NOT EXISTS trg_q_serial
                AFTER INSERT ON questions
                WHEN NEW.serial_no IS NULL
                BEGIN
                    UPDATE questions
                    SET serial_no = printf('Q-%04d', NEW.id)
                    WHERE id = NEW.id;
                END;
            """)
        except Exception:
            pass

        # --- ПРИВАТНЫЙ ДОСТУП К ТЕСТАМ ---
        cur.execute("""
        CREATE TABLE IF NOT EXISTS private_test_access (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            test_id INTEGER NOT NULL,
            user_tg_id INTEGER NOT NULL,
            granted_by INTEGER,
            granted_at TEXT DEFAULT CURRENT_TIMESTAMP,
            expires_at TEXT,
            notified_expired INTEGER DEFAULT 0,
            UNIQUE(test_id, user_tg_id)
        );
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_pta_user ON private_test_access(user_tg_id);")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_pta_test ON private_test_access(test_id);")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_pta_expires ON private_test_access(expires_at);")

        # Миграции для существующих БД
        try:
            cur.execute("ALTER TABLE private_test_access ADD COLUMN expires_at TEXT")
        except Exception:
            pass
        try:
            cur.execute("ALTER TABLE private_test_access ADD COLUMN notified_expired INTEGER DEFAULT 0")
        except Exception:
            pass

        # --- КАТЕГОРИИ ТЕСТОВ (разделы каталога) ---
        cur.execute("""
        CREATE TABLE IF NOT EXISTS test_categories (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            emoji TEXT DEFAULT '📚',
            sort_order INTEGER DEFAULT 0,
            created_by INTEGER,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        """)
        try:
            cur.execute("ALTER TABLE tests ADD COLUMN category_id INTEGER")
        except Exception:
            pass
        # Не показывать автора (@канал) в карточке теста, при отправке друзьям, в канал и в лобби
        try:
            cur.execute("ALTER TABLE tests ADD COLUMN hide_author INTEGER DEFAULT 0")
        except Exception:
            pass

        # --- Обязательный предмет (виден всем) ---
        try:
            cur.execute("ALTER TABLE test_categories ADD COLUMN is_required INTEGER DEFAULT 0")
        except Exception:
            pass

        # --- Приватные разделы ---
        # Приватный раздел не показывается в списке профильных предметов:
        # его видят только админы и те, кому доступ выдали поимённо.
        try:
            cur.execute("ALTER TABLE test_categories ADD COLUMN is_private INTEGER DEFAULT 0")
        except Exception:
            pass
        cur.execute("""
            CREATE TABLE IF NOT EXISTS category_access (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                category_id INTEGER NOT NULL,
                tg_id INTEGER NOT NULL,
                granted_by INTEGER,
                granted_at TEXT DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(category_id, tg_id)
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_category_access "
                    "ON category_access(category_id, tg_id)")

        # ================= КОНТРОЛЬ ОБУЧЕНИЯ =================
        # Журнал учебных действий: по нему считаем, чем человек занимался,
        # а не просто «заходил или нет».
        cur.execute("""
            CREATE TABLE IF NOT EXISTS study_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tg_id INTEGER NOT NULL,
                event TEXT NOT NULL,        -- visit | note_open | hw_start | hw_done
                lesson_id INTEGER,
                test_id INTEGER,
                details TEXT DEFAULT '',
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_study_events_user "
                    "ON study_events(tg_id, created_at DESC)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_study_events_kind "
                    "ON study_events(event, created_at DESC)")
        # «Контроль обучения» спрашивает события по ученику + виду + уроку. Без
        # этого индекса SQLite перебирал ВСЕ события одного вида (сотни тысяч
        # строк) на каждый такой вопрос: профиль ученика считался секунды, а
        # проход по всем ученикам на минуты останавливал и бота, и сайт.
        cur.execute("CREATE INDEX IF NOT EXISTS idx_study_events_user_kind "
                    "ON study_events(tg_id, event, lesson_id)")
        # Диагностика зависаний (services/diag.py): что остановило сервер,
        # медленные запросы, ошибки сервера и браузера — для /admin/health
        cur.execute("""
            CREATE TABLE IF NOT EXISTS diag_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kind TEXT NOT NULL,
                text TEXT DEFAULT '',
                meta TEXT DEFAULT '{}',
                created_at TEXT NOT NULL
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_diag_kind ON diag_events(kind, id)")

        # ── Обязательная подписка для участников групп (services/sub_gate.py) ──
        # Все связи — по Telegram ID: каналы и группы по chat_id, люди по user_id.
        # Каналы, на которые нужно подписаться. Удаление из списка — пометкой
        # is_deleted: статистика по каналу при этом сохраняется.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS gate_channels (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                username TEXT DEFAULT '',
                title TEXT DEFAULT '',
                invite_link TEXT DEFAULT '',
                kind TEXT DEFAULT 'channel',          -- channel | group
                is_active INTEGER DEFAULT 1,
                is_deleted INTEGER DEFAULT 0,
                sort_order INTEGER DEFAULT 0,
                all_groups INTEGER DEFAULT 1,         -- 1 = для всех групп с проверкой
                check_state TEXT DEFAULT 'unknown',   -- ok | error | unknown
                check_error TEXT DEFAULT '',
                checked_at TEXT,
                created_by INTEGER,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT
            )
        """)
        cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_gate_channels_chat ON gate_channels(chat_id)")
        # Основные группы, где включается проверка (по одной строке на группу)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS gate_groups (
                chat_id INTEGER PRIMARY KEY,
                title TEXT DEFAULT '',
                enabled INTEGER DEFAULT 0,
                rights_state TEXT DEFAULT 'unknown',  -- ok | missing | error | unknown
                rights_missing TEXT DEFAULT '',
                can_restrict INTEGER DEFAULT 1,       -- 0 = обычная группа: ограничить нельзя
                checked_at TEXT,
                enabled_at TEXT,
                updated_at TEXT
            )
        """)
        # Какие каналы требуются в какой группе (переопределяет «для всех групп»)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS gate_links (
                group_chat_id INTEGER NOT NULL,
                channel_chat_id INTEGER NOT NULL,
                applies INTEGER NOT NULL DEFAULT 1,
                PRIMARY KEY (group_chat_id, channel_chat_id)
            )
        """)
        # Исключения: этим людям подписка не нужна
        cur.execute("""
            CREATE TABLE IF NOT EXISTS gate_exempt (
                tg_id INTEGER PRIMARY KEY,
                note TEXT DEFAULT '',
                added_by INTEGER,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        # Участник в группе: состояние проверки и важные даты
        cur.execute("""
            CREATE TABLE IF NOT EXISTS gate_members (
                chat_id INTEGER NOT NULL,
                tg_id INTEGER NOT NULL,
                username TEXT DEFAULT '',
                full_name TEXT DEFAULT '',
                status TEXT DEFAULT 'ok',            -- ok | blocked | relocked
                restricted INTEGER DEFAULT 0,        -- ограничение поставил бот
                first_seen_at TEXT,
                first_check_ok INTEGER,
                first_required_at TEXT,
                verified_at TEXT,
                access_at TEXT,
                relocked_at TEXT,
                resubscribed_at TEXT,
                relock_count INTEGER DEFAULT 0,
                joined_at TEXT,
                last_join_at TEXT,
                left_at TEXT,
                last_check_at TEXT,
                last_ok_at TEXT,
                notice_msg_id INTEGER,
                notice_at TEXT,
                notice_del_at TEXT,
                deleted_count INTEGER DEFAULT 0,
                updated_at TEXT,
                PRIMARY KEY (chat_id, tg_id)
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_gate_members_user ON gate_members(tg_id)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_gate_members_notice ON gate_members(notice_del_at)")
        # Участник × обязательный канал: был ли подписан до проверки, когда подписался
        cur.execute("""
            CREATE TABLE IF NOT EXISTS gate_member_channels (
                chat_id INTEGER NOT NULL,
                tg_id INTEGER NOT NULL,
                channel_chat_id INTEGER NOT NULL,
                state TEXT,                          -- member | missing | left
                was_member_before INTEGER,
                first_checked_at TEXT,
                first_required_at TEXT,
                subscribed_at TEXT,
                left_at TEXT,
                resubscribed_at TEXT,
                unsub_count INTEGER DEFAULT 0,
                resub_count INTEGER DEFAULT 0,
                last_check_at TEXT,
                PRIMARY KEY (chat_id, tg_id, channel_chat_id)
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_gate_mc_user "
                    "ON gate_member_channels(tg_id, channel_chat_id)")
        # Журнал событий для статистики: каждое событие — подтверждённый Telegram факт
        cur.execute("""
            CREATE TABLE IF NOT EXISTS gate_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                chat_id INTEGER,
                tg_id INTEGER,
                channel_chat_id INTEGER,
                kind TEXT NOT NULL,
                info TEXT DEFAULT ''
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_gate_events_kind ON gate_events(kind, ts)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_gate_events_user ON gate_events(tg_id, kind)")
        try:   # v82: канал выключен ботом, потому что его нельзя проверить (а не админом)
            cur.execute("ALTER TABLE gate_channels ADD COLUMN disabled_reason TEXT DEFAULT ''")
        except Exception:
            pass
        # Журнал решения по каждому сообщению: кто, какие каналы, что ответил Telegram, что сделано
        cur.execute("""
            CREATE TABLE IF NOT EXISTS gate_check_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                chat_id INTEGER,
                tg_id INTEGER,
                username TEXT DEFAULT '',
                verified INTEGER,
                source TEXT DEFAULT '',
                action TEXT DEFAULT '',
                details TEXT DEFAULT ''
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_gate_check_log_chat ON gate_check_log(chat_id, id)")
        # ⭐️ Избранные вопросы ученика (services/favorites.py). Храним только
        # ссылку на вопрос — текст, варианты и картинка всегда берутся из
        # questions, поэтому правки админа видны сразу. Удалили вопрос —
        # запись уходит вместе с ним (ON DELETE CASCADE).
        cur.execute("""
            CREATE TABLE IF NOT EXISTS favorite_questions (
                user_id INTEGER NOT NULL,
                question_id INTEGER NOT NULL,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (user_id, question_id),
                FOREIGN KEY (question_id) REFERENCES questions(id) ON DELETE CASCADE
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_favorite_questions_q ON favorite_questions(question_id)")
        # ⭐️ Избранные уроки ученика (services/favorites.py). Как и у вопросов,
        # хранится только ссылка: название, раздел и доступ читаются из базы
        # каждый раз. Урок удалили — запись уходит вместе с ним.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS favorite_lessons (
                user_id INTEGER NOT NULL,
                lesson_id INTEGER NOT NULL,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (user_id, lesson_id),
                FOREIGN KEY (lesson_id) REFERENCES lessons(id) ON DELETE CASCADE
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_favorite_lessons_l ON favorite_lessons(lesson_id)")

        # ─────────── v88: конструктор тестов на сайте, индивидуальные ссылки ───────────
        # Тест: тема, инструкция, переключатель «Разрешить прохождение на сайте»
        # (NULL — не настроен: тест урока по-прежнему открывается на сайте, остальные
        # только на платформе), черновик/опубликован, общий лимит времени.
        for _sql in (
            "ALTER TABLE tests ADD COLUMN topic TEXT DEFAULT ''",
            "ALTER TABLE tests ADD COLUMN instruction TEXT DEFAULT ''",
            "ALTER TABLE tests ADD COLUMN allow_web INTEGER",
            "ALTER TABLE tests ADD COLUMN builder_state TEXT",          # draft | published | NULL (создан не в конструкторе)
            "ALTER TABLE tests ADD COLUMN source TEXT DEFAULT ''",      # builder — собран вручную на сайте
            "ALTER TABLE tests ADD COLUMN time_limit_min INTEGER DEFAULT 0",
        ):
            try:
                cur.execute(_sql)
            except Exception:
                pass
        # Вопрос: тип (NULL — как раньше: один или несколько вариантов, по числу
        # отмеченных правильных) и данные для текстового ответа, сопоставления
        # и последовательности. Баллы — уже существующая колонка questions.score.
        for _sql in (
            "ALTER TABLE questions ADD COLUMN q_type TEXT",
            "ALTER TABLE questions ADD COLUMN payload TEXT",
        ):
            try:
                cur.execute(_sql)
            except Exception:
                pass
        # Ответ на вопрос нового типа и набранные баллы
        for _sql in (
            "ALTER TABLE attempt_answers ADD COLUMN answer_json TEXT",
            "ALTER TABLE attempt_answers ADD COLUMN earned INTEGER",
        ):
            try:
                cur.execute(_sql)
            except Exception:
                pass
        # Попытка: где идёт (bot | web | link | preview), серверные дедлайны,
        # «аренда» от двух вкладок, передача с платформы на сайт
        for _sql in (
            "ALTER TABLE test_attempts ADD COLUMN via TEXT",
            "ALTER TABLE test_attempts ADD COLUMN q_deadline_qid INTEGER",
            "ALTER TABLE test_attempts ADD COLUMN q_deadline_at TEXT",
            "ALTER TABLE test_attempts ADD COLUMN deadline_at TEXT",
            "ALTER TABLE test_attempts ADD COLUMN lease_token TEXT",
            "ALTER TABLE test_attempts ADD COLUMN lease_at TEXT",
            "ALTER TABLE test_attempts ADD COLUMN handoff_at TEXT",
            "ALTER TABLE test_attempts ADD COLUMN max_score INTEGER",
        ):
            try:
                cur.execute(_sql)
            except Exception:
                pass
        # Персональные ссылки: в базе только хэш токена, сам токен знает лишь ученик
        cur.execute("""
            CREATE TABLE IF NOT EXISTS test_web_links (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                token_hash TEXT NOT NULL UNIQUE,
                user_id INTEGER NOT NULL,
                test_id INTEGER NOT NULL,
                attempt_id INTEGER,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                expires_at TEXT,
                revoked INTEGER DEFAULT 0,
                uses INTEGER DEFAULT 0,
                last_used_at TEXT,
                FOREIGN KEY (test_id) REFERENCES tests(id) ON DELETE CASCADE
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_twl_user_test ON test_web_links(user_id, test_id)")

        # Интерактивные задания: код (HTML/CSS/JS), картинки, прогресс и результаты
        cur.execute("""
            CREATE TABLE IF NOT EXISTS interactive_tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                description TEXT DEFAULT '',
                subject TEXT DEFAULT '',
                topic TEXT DEFAULT '',
                html TEXT DEFAULT '',
                css TEXT DEFAULT '',
                js TEXT DEFAULT '',
                full_doc TEXT DEFAULT '',
                use_full_doc INTEGER DEFAULT 0,
                status TEXT DEFAULT 'draft',
                grading TEXT DEFAULT 'practice',
                answer_key TEXT DEFAULT '',
                max_score INTEGER DEFAULT 100,
                allow_retry INTEGER DEFAULT 1,
                version INTEGER DEFAULT 1,
                copied_from_id INTEGER,
                created_by INTEGER,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
                published_at TEXT
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS interactive_assets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id INTEGER NOT NULL,
                stored_name TEXT NOT NULL UNIQUE,
                orig_name TEXT DEFAULT '',
                mime TEXT DEFAULT '',
                size INTEGER DEFAULT 0,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (task_id) REFERENCES interactive_tasks(id) ON DELETE CASCADE
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_ia_task ON interactive_assets(task_id)")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS interactive_progress (
                user_id INTEGER NOT NULL,
                task_id INTEGER NOT NULL,
                state_json TEXT DEFAULT '',
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (user_id, task_id),
                FOREIGN KEY (task_id) REFERENCES interactive_tasks(id) ON DELETE CASCADE
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS interactive_results (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                kind TEXT DEFAULT 'practice',
                score INTEGER DEFAULT 0,
                max_score INTEGER DEFAULT 0,
                percent REAL DEFAULT 0,
                answer_json TEXT DEFAULT '',
                details_json TEXT DEFAULT '',
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (task_id) REFERENCES interactive_tasks(id) ON DELETE CASCADE
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_ir_task_user ON interactive_results(task_id, user_id)")

        # ─────────── v89: интерактивы из ZIP (внешние ИИ), блоки урока, право на интерактивы ───────────
        # source: code — написан в редакторе сайта, zip — загружен архивом. Файлы ZIP-задания
        # лежат в uploads/interactive/pkg/<files_key>/; новая версия опубликованного задания
        # сначала ждёт проверки (pending_*), прошлая хранится для отката (prev_*).
        for _sql in (
            # v93: кто видит задание. premium и private — только внутри урока.
            # Задания, что уже есть в базе, становятся premium: по просьбе владельца
            # доступа к предмету для них теперь мало.
            "ALTER TABLE interactive_tasks ADD COLUMN access TEXT DEFAULT 'premium'",
            "ALTER TABLE interactive_tasks ADD COLUMN source TEXT DEFAULT 'code'",
            "ALTER TABLE interactive_tasks ADD COLUMN files_key TEXT",
            "ALTER TABLE interactive_tasks ADD COLUMN entry TEXT",
            "ALTER TABLE interactive_tasks ADD COLUMN pending_files_key TEXT",
            "ALTER TABLE interactive_tasks ADD COLUMN pending_entry TEXT",
            "ALTER TABLE interactive_tasks ADD COLUMN pending_note TEXT",
            "ALTER TABLE interactive_tasks ADD COLUMN prev_files_key TEXT",
            "ALTER TABLE interactive_tasks ADD COLUMN prev_entry TEXT",
            "ALTER TABLE interactive_tasks ADD COLUMN package_id INTEGER",
            "ALTER TABLE interactive_tasks ADD COLUMN manifest_id TEXT",
            "ALTER TABLE interactive_tasks ADD COLUMN visibility TEXT DEFAULT 'all'",
            "ALTER TABLE interactive_tasks ADD COLUMN max_attempts INTEGER DEFAULT 0",
            "ALTER TABLE interactive_tasks ADD COLUMN frame_height INTEGER DEFAULT 0",
            "ALTER TABLE interactive_results ADD COLUMN lesson_id INTEGER",
        ):
            try:
                cur.execute(_sql)
            except Exception:
                pass
        # Загрузки ZIP: один архив может нести одно или много заданий
        cur.execute("""
            CREATE TABLE IF NOT EXISTS interactive_packages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                file_name TEXT DEFAULT '',
                size INTEGER DEFAULT 0,
                title TEXT DEFAULT '',
                format_version INTEGER DEFAULT 1,
                tasks_total INTEGER DEFAULT 0,
                tasks_ok INTEGER DEFAULT 0,
                report_json TEXT DEFAULT '',
                created_by INTEGER,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        # Содержимое урока на сайте: блоки по порядку (текст, интерактив, картинка, видео)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS lesson_blocks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                lesson_id INTEGER NOT NULL,
                sort_order INTEGER DEFAULT 0,
                kind TEXT NOT NULL,
                title TEXT DEFAULT '',
                body TEXT DEFAULT '',
                task_id INTEGER,
                image_path TEXT,
                youtube_id TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (lesson_id) REFERENCES lessons(id) ON DELETE CASCADE,
                FOREIGN KEY (task_id) REFERENCES interactive_tasks(id) ON DELETE CASCADE
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_lesson_blocks_lesson ON lesson_blocks(lesson_id, sort_order)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_lesson_blocks_task ON lesson_blocks(task_id)")
        # Счётчики по дням: удалённые сообщения, уведомления, ограничения
        cur.execute("""
            CREATE TABLE IF NOT EXISTS gate_daily (
                day TEXT NOT NULL,
                chat_id INTEGER NOT NULL,
                deleted INTEGER DEFAULT 0,
                notices INTEGER DEFAULT 0,
                restricted INTEGER DEFAULT 0,
                PRIMARY KEY (day, chat_id)
            )
        """)

        # Текущее состояние ученика: на чём остановился и на какой ступени
        # предупреждений находится.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS study_state (
                tg_id INTEGER PRIMARY KEY,
                last_visit_at TEXT,
                last_note_at TEXT,
                last_note_lesson INTEGER,
                last_hw_at TEXT,
                last_hw_lesson INTEGER,
                warn_level INTEGER DEFAULT 0,     -- ступень строгости
                last_warn_at TEXT,
                last_notify_at TEXT,              -- любое авто-сообщение
                last_motivation_at TEXT,
                returned_at TEXT,                 -- когда вернулся после паузы
                risk TEXT DEFAULT 'ok',           -- ok | slight | behind | far
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # История всех автоматических сообщений — чтобы видеть, что и когда
        # человеку писали и как он на это ответил.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS study_notifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tg_id INTEGER NOT NULL,
                kind TEXT NOT NULL,          -- warn1 | warn2 | warn3 | hw | back | report
                text TEXT DEFAULT '',
                motivation_id INTEGER,
                sent_at TEXT DEFAULT CURRENT_TIMESTAMP,
                reaction TEXT DEFAULT ''     -- что человек сделал после
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_study_notif "
                    "ON study_notifications(tg_id, sent_at DESC)")

        # Мотивационные материалы админа и история их отправки
        cur.execute("""
            CREATE TABLE IF NOT EXISTS motivations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kind TEXT NOT NULL DEFAULT 'text',   -- text|photo|video|animation|video_note|voice|document
                file_id TEXT DEFAULT '',
                text TEXT DEFAULT '',
                enabled INTEGER DEFAULT 1,
                sort_order INTEGER DEFAULT 0,
                created_by INTEGER,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS motivation_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tg_id INTEGER NOT NULL,
                motivation_id INTEGER NOT NULL,
                sent_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_motivation_log "
                    "ON motivation_log(tg_id, sent_at DESC)")

        # Инструкция после выдачи Премиума: блоки, которые админ собирает сам
        cur.execute("""
            CREATE TABLE IF NOT EXISTS onboarding_blocks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kind TEXT NOT NULL DEFAULT 'text',   -- text|photo|video|animation|video_note|voice|document
                file_id TEXT DEFAULT '',
                text TEXT DEFAULT '',
                buttons TEXT DEFAULT '',   -- JSON [[{"text":..,"url":..}]]
                sort_order INTEGER DEFAULT 0,
                enabled INTEGER DEFAULT 1,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # Шаблоны сообщений: тексты пишет админ, код их только подставляет
        # Предметы под контролем обучения и отслеживание «ученик + предмет»
        # (см. services/study_subjects.py): кто ученик предмета, его реальный
        # прогресс по правилам платформы, план и отставание.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS study_subjects (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                subject_id INTEGER NOT NULL UNIQUE,
                source TEXT DEFAULT 'manual',
                link TEXT DEFAULT '',
                pace_per_week INTEGER,
                enabled INTEGER DEFAULT 1,
                students_count INTEGER DEFAULT 0,
                behind_count INTEGER DEFAULT 0,
                last_sync_at TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS study_tracking (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_tg_id INTEGER NOT NULL,
                subject_id INTEGER NOT NULL,
                active INTEGER DEFAULT 1,
                via TEXT DEFAULT '',
                plan_start TEXT,
                access_until TEXT,
                lessons_total INTEGER DEFAULT 0,
                lessons_done INTEGER DEFAULT 0,
                lessons_opened INTEGER DEFAULT 0,
                expected_done INTEGER DEFAULT 0,
                lag INTEGER DEFAULT 0,
                status TEXT DEFAULT 'ok',
                last_activity_at TEXT,
                deactivated_at TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT,
                UNIQUE(user_tg_id, subject_id)
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_study_tracking_user "
                    "ON study_tracking(user_tg_id, active)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_study_tracking_subject "
                    "ON study_tracking(subject_id, active)")

        cur.execute("""
            CREATE TABLE IF NOT EXISTS study_templates (
                key TEXT PRIMARY KEY,
                text TEXT DEFAULT '',
                enabled INTEGER DEFAULT 1,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # --- Профильные предметы юзера (CSV из category_id) ---
        # Обязательная подписка на канал по разделу (category_id) + флаг активности
        try:
            cur.execute("ALTER TABLE required_channels ADD COLUMN category_id INTEGER")
        except Exception:
            pass
        try:
            cur.execute("ALTER TABLE required_channels ADD COLUMN is_active INTEGER DEFAULT 1")
        except Exception:
            pass
        # --- Планировщик автозапуска тестов по расписанию ---
        cur.execute("""
            CREATE TABLE IF NOT EXISTS auto_schedule (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id TEXT NOT NULL,           -- куда публиковать
                category_id INTEGER,             -- раздел (NULL = все)
                start_date TEXT NOT NULL,        -- дата начала YYYY-MM-DD
                end_date TEXT NOT NULL,          -- дата окончания
                daily_time TEXT NOT NULL,        -- время запуска HH:MM (Астана)
                tests_per_day INTEGER DEFAULT 1, -- сколько тестов в день
                allow_paid INTEGER DEFAULT 0,    -- разрешить платные
                allow_private INTEGER DEFAULT 0, -- разрешить приватные
                status TEXT DEFAULT 'active',    -- active | stopped | finished
                last_run_date TEXT,              -- когда последний раз запускал
                bot_username TEXT,
                created_by INTEGER,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        # Лог запусков тестов планировщиком (для умного выбора + статистики)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS auto_schedule_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                schedule_id INTEGER NOT NULL,
                test_id INTEGER NOT NULL,
                run_date TEXT,                   -- когда запущен
                participants INTEGER DEFAULT 0,  -- сколько участвовало
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_sched_runs "
                    "ON auto_schedule_runs(schedule_id, test_id)")
        # Участники чата за период (для статистики активности)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS chat_activity (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id TEXT NOT NULL,
                user_tg_id INTEGER NOT NULL,
                joined_at TEXT DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(chat_id, user_tg_id)
            )
        """)
        # Гибкое расписание (v71): несколько разделов или без раздела, свой
        # список тестов, периодичность, несколько времён в день, бессрочный
        # срок, пауза, курсор списка, следующий запуск. Старые строки читаются
        # как есть (services/auto_schedule_service.load дополняет поля).
        for _sql in (
            "ALTER TABLE auto_schedule ADD COLUMN title TEXT DEFAULT ''",
            "ALTER TABLE auto_schedule ADD COLUMN category_ids TEXT",       # JSON
            "ALTER TABLE auto_schedule ADD COLUMN test_ids TEXT",           # JSON, по порядку
            "ALTER TABLE auto_schedule ADD COLUMN source TEXT",             # auto|manual|both
            "ALTER TABLE auto_schedule ADD COLUMN hardest_n INTEGER DEFAULT 0",
            "ALTER TABLE auto_schedule ADD COLUMN run_mode TEXT",           # one|all|random|smart
            "ALTER TABLE auto_schedule ADD COLUMN loop INTEGER DEFAULT 1",
            "ALTER TABLE auto_schedule ADD COLUMN cursor INTEGER DEFAULT 0",
            "ALTER TABLE auto_schedule ADD COLUMN period TEXT",             # daily|alt|weekdays|everyn|dates
            "ALTER TABLE auto_schedule ADD COLUMN interval_days INTEGER DEFAULT 2",
            "ALTER TABLE auto_schedule ADD COLUMN weekdays TEXT",           # JSON [0..6]
            "ALTER TABLE auto_schedule ADD COLUMN dates TEXT",              # JSON ['YYYY-MM-DD']
            "ALTER TABLE auto_schedule ADD COLUMN times TEXT",              # JSON ['19:00', ...]
            "ALTER TABLE auto_schedule ADD COLUMN end_mode TEXT",           # date|never
            "ALTER TABLE auto_schedule ADD COLUMN paused_at TEXT",
            "ALTER TABLE auto_schedule ADD COLUMN last_run_slot TEXT",
            "ALTER TABLE auto_schedule ADD COLUMN last_run_at TEXT",
            "ALTER TABLE auto_schedule ADD COLUMN next_run_at TEXT",
            # история запусков: уникальный ключ, слот, статус, итоги
            "ALTER TABLE auto_schedule_runs ADD COLUMN run_key TEXT",
            "ALTER TABLE auto_schedule_runs ADD COLUMN slot_key TEXT",
            "ALTER TABLE auto_schedule_runs ADD COLUMN status TEXT DEFAULT 'launched'",
            "ALTER TABLE auto_schedule_runs ADD COLUMN error TEXT DEFAULT ''",
            "ALTER TABLE auto_schedule_runs ADD COLUMN group_quiz_id INTEGER",
            "ALTER TABLE auto_schedule_runs ADD COLUMN reached INTEGER DEFAULT 0",
            "ALTER TABLE auto_schedule_runs ADD COLUMN started_count INTEGER DEFAULT 0",
            "ALTER TABLE auto_schedule_runs ADD COLUMN finished_count INTEGER DEFAULT 0",
            "ALTER TABLE auto_schedule_runs ADD COLUMN finished_at TEXT",
            "ALTER TABLE auto_schedule_runs ADD COLUMN launched_at TEXT",
            # когда ушёл анонс: сторож «лобби не появилось» считает от него, а не от очереди
            "ALTER TABLE auto_schedule_runs ADD COLUMN announced_at TEXT",
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_sched_run_key ON auto_schedule_runs(run_key) "
            "WHERE run_key IS NOT NULL",
            "CREATE INDEX IF NOT EXISTS idx_sched_runs_gq ON auto_schedule_runs(group_quiz_id)",
        ):
            try:
                cur.execute(_sql)
            except Exception:
                pass
        # Канал для анонса (отдельно от чата) + задержка перед стартом
        try:
            cur.execute("ALTER TABLE auto_schedule ADD COLUMN channel_id TEXT")
        except Exception:
            pass
        try:
            cur.execute("ALTER TABLE auto_schedule ADD COLUMN announce_delay INTEGER DEFAULT 60")
        except Exception:
            pass

        # v95: анонсы в канале, ссылка на чат, реклама после тестов
        for _sql in (
            "ALTER TABLE auto_schedule ADD COLUMN chat_link TEXT",
            "ALTER TABLE auto_schedule ADD COLUMN pre_announce INTEGER DEFAULT 1",
            "ALTER TABLE auto_schedule ADD COLUMN pre_minutes INTEGER DEFAULT 60",
            "ALTER TABLE auto_schedule ADD COLUMN start_announce INTEGER DEFAULT 1",
            "ALTER TABLE auto_schedule ADD COLUMN pre_template_id INTEGER",
            "ALTER TABLE auto_schedule ADD COLUMN start_template_id INTEGER",
            "ALTER TABLE auto_schedule ADD COLUMN ads_enabled INTEGER DEFAULT 1",
        ):
            try:
                cur.execute(_sql)
            except Exception:
                pass
        cur.execute("""
            CREATE TABLE IF NOT EXISTS auto_schedule_plans (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                schedule_id INTEGER NOT NULL,
                slot_key TEXT NOT NULL,
                test_ids TEXT,
                created_at TEXT,
                UNIQUE(schedule_id, slot_key)
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS announce_templates (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT,
                kind TEXT NOT NULL,
                category_id INTEGER,
                body TEXT,
                sticker_file_id TEXT,
                created_at TEXT
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS announce_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                dedup_key TEXT UNIQUE,
                kind TEXT,
                target TEXT,
                schedule_id INTEGER,
                slot_key TEXT,
                ad_id INTEGER,
                title TEXT,
                status TEXT,
                error TEXT DEFAULT '',
                message_id INTEGER,
                created_at TEXT,
                sent_at TEXT
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_announce_log_status ON announce_log(status, id)")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS ads (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT,
                kind TEXT NOT NULL,
                file_id TEXT,
                file_name TEXT,
                caption TEXT,
                button_text TEXT,
                button_url TEXT,
                enabled INTEGER DEFAULT 1,
                starts_at TEXT,
                expires_at TEXT,
                sort_order INTEGER DEFAULT 0,
                sent_count INTEGER DEFAULT 0,
                last_sent_at TEXT,
                created_by INTEGER,
                created_at TEXT
            )
        """)

        # --- Реферальная программа: кого пригласил (сохраняем ВСЕХ, даже отписавшихся) ---
        cur.execute("""
            CREATE TABLE IF NOT EXISTS referral_invites (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                inviter_tg_id INTEGER NOT NULL,
                invited_tg_id INTEGER NOT NULL,
                subscribed INTEGER DEFAULT 0,     -- подписался ли на канал
                counted INTEGER DEFAULT 0,        -- засчитан ли (подписан + уникален)
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(inviter_tg_id, invited_tg_id)
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_refinv_inviter "
                    "ON referral_invites(inviter_tg_id)")
        # Награды за рефералов (сколько раз уже выдавали премиум за 10 друзей)
        try:
            cur.execute("ALTER TABLE users ADD COLUMN referral_rewards_given INTEGER DEFAULT 0")
        except Exception:
            pass
        try:
            cur.execute("ALTER TABLE users ADD COLUMN profile_subjects TEXT")
        except Exception:
            pass

        # --- Флаг прохождения онбординга ---
        try:
            cur.execute("ALTER TABLE users ADD COLUMN onboarded_at TEXT")
        except Exception:
            pass

        # --- Фото в вопросах ---
        try:
            cur.execute("ALTER TABLE questions ADD COLUMN photo_file_id TEXT")
        except Exception:
            pass

        # --- Модерация чата (баны/муты) ---
        cur.execute("""
            CREATE TABLE IF NOT EXISTS chat_moderation (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                user_tg_id INTEGER NOT NULL,
                username TEXT,
                full_name TEXT,
                action TEXT NOT NULL,
                until_ts TEXT,
                created_by INTEGER,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(chat_id, user_tg_id, action)
            )
        """)

        # --- Цена в звёздах для тестов ---
        try:
            cur.execute("ALTER TABLE tests ADD COLUMN price_stars INTEGER DEFAULT 0")
        except Exception:
            pass

        # --- Настройки режимов Карточки/Заучивание для теста ---
        cur.execute("""
            CREATE TABLE IF NOT EXISTS test_modes (
                test_id INTEGER PRIMARY KEY,
                flashcards_enabled INTEGER DEFAULT 1,
                learning_enabled INTEGER DEFAULT 1,
                fc_price_1 INTEGER DEFAULT 5,
                fc_price_10 INTEGER DEFAULT 10,
                fc_price_redo INTEGER DEFAULT 2,
                ln_price_1 INTEGER DEFAULT 5,
                ln_price_10 INTEGER DEFAULT 10,
                ln_price_redo INTEGER DEFAULT 2,
                is_free INTEGER DEFAULT 0
            )
        """)

        # --- Купленные прохождения режимов ---
        cur.execute("""
            CREATE TABLE IF NOT EXISTS mode_passes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_tg_id INTEGER NOT NULL,
                test_id INTEGER NOT NULL,
                mode TEXT NOT NULL,          -- flashcards | learning
                purchased INTEGER DEFAULT 0, -- сколько куплено
                used INTEGER DEFAULT 0,      -- сколько использовано
                charge_id TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(user_tg_id, test_id, mode)
            )
        """)

        # --- Активные/незавершённые сессии режимов (переживают рестарт) ---
        cur.execute("""
            CREATE TABLE IF NOT EXISTS mode_sessions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_tg_id INTEGER NOT NULL,
                test_id INTEGER NOT NULL,
                mode TEXT NOT NULL,          -- flashcards | learning
                question_ids TEXT,           -- JSON список id вопросов
                current_index INTEGER DEFAULT 0,
                statuses TEXT,               -- JSON {qid: status}
                answers TEXT,                -- JSON {qid: [попытки]} (learning)
                know_count INTEGER DEFAULT 0,
                dontknow_count INTEGER DEFAULT 0,
                correct_first INTEGER DEFAULT 0,
                correct_retry INTEGER DEFAULT 0,
                wrong_count INTEGER DEFAULT 0,
                skipped_count INTEGER DEFAULT 0,
                main_message_id INTEGER,
                photo_message_id INTEGER,
                side TEXT DEFAULT 'question', -- question | answer (flashcards)
                is_redo INTEGER DEFAULT 0,    -- сессия повтора ошибок (за 2⭐️)
                pass_charged INTEGER DEFAULT 0, -- списано ли прохождение
                status TEXT DEFAULT 'active', -- active | finished
                started_at TEXT DEFAULT CURRENT_TIMESTAMP,
                last_action_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_modesess_user "
                    "ON mode_sessions(user_tg_id, status)")

        # --- История завершённых прохождений режимов ---
        cur.execute("""
            CREATE TABLE IF NOT EXISTS mode_results (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_tg_id INTEGER NOT NULL,
                test_id INTEGER NOT NULL,
                mode TEXT NOT NULL,
                total INTEGER DEFAULT 0,
                know_count INTEGER DEFAULT 0,
                dontknow_count INTEGER DEFAULT 0,
                correct_first INTEGER DEFAULT 0,
                correct_retry INTEGER DEFAULT 0,
                wrong_count INTEGER DEFAULT 0,
                skipped_count INTEGER DEFAULT 0,
                details TEXT,                -- JSON подробности
                duration_sec INTEGER DEFAULT 0,
                is_redo INTEGER DEFAULT 0,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_moderes_user "
                    "ON mode_results(user_tg_id, mode)")

        # --- Доп. допустимые ответы для вопроса (для Заучивания) ---
        try:
            cur.execute("ALTER TABLE questions ADD COLUMN accepted_answers TEXT")
        except Exception:
            pass

        # --- Покупки (звёзды) ---
        cur.execute("""
            CREATE TABLE IF NOT EXISTS purchases (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_tg_id INTEGER NOT NULL,
                kind TEXT NOT NULL,          -- test | category | gift | redo
                test_id INTEGER,
                category_id INTEGER,
                gifted_to_tg_id INTEGER,     -- кому подарен (для gift)
                stars_amount INTEGER DEFAULT 0,
                charge_id TEXT,              -- telegram_payment_charge_id (для refund)
                gift_code TEXT,              -- код для подарка по ссылке
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_purchases_user "
                    "ON purchases(user_tg_id)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_purchases_test "
                    "ON purchases(test_id)")

        # --- Приглашения на дуэль (в БД, чтобы ссылка пережила рестарт) ---
        cur.execute("""
            CREATE TABLE IF NOT EXISTS duel_invites (
                code TEXT PRIMARY KEY,
                host_tg_id INTEGER NOT NULL,
                host_chat_id INTEGER,
                host_lang TEXT DEFAULT 'ru',
                category_id INTEGER,         -- раздел дуэли (NULL = все)
                guest_tg_id INTEGER,
                duel_id INTEGER,
                status TEXT DEFAULT 'waiting', -- waiting | started | expired
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        # Раздел в дуэли
        try:
            cur.execute("ALTER TABLE duels ADD COLUMN category_id INTEGER")
        except Exception:
            pass

        # --- Предупреждения за ссылки ---
        cur.execute("""
            CREATE TABLE IF NOT EXISTS link_warnings (
                chat_id INTEGER NOT NULL,
                user_tg_id INTEGER NOT NULL,
                warns INTEGER DEFAULT 0,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (chat_id, user_tg_id)
            )
        """)

        # --- Очередь автопубликации (дублируем тут для надёжности) ---
        cur.execute("""
            CREATE TABLE IF NOT EXISTS autopub_queue (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                test_id INTEGER NOT NULL,
                run_at TEXT NOT NULL,
                status TEXT DEFAULT 'pending',
                error TEXT DEFAULT '',
                created_by INTEGER,
                series_id TEXT DEFAULT '',
                series_pos INTEGER DEFAULT 0,
                series_total INTEGER DEFAULT 1,
                series_test_ids TEXT DEFAULT '',
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_autopub_status_time "
                    "ON autopub_queue(status, run_at)")

        # --- Серии тестов (v75). Канал анонса и чат тестов — РАЗНЫЕ поля:
        # announcement_channel_id — только анонсы; test_chat_id — лобби и вопросы.
        # Серия живёт в базе, а не в памяти: переживает перезапуск бота.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS autopub_series (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                status TEXT NOT NULL DEFAULT 'draft',  -- draft|scheduled|running|waiting_next|completed|cancelled|failed
                launch_mode TEXT NOT NULL,             -- now|seconds|minutes|exact_time|datetime|legacy
                delay_seconds INTEGER DEFAULT 0,
                scheduled_at TEXT NOT NULL,            -- UTC: когда стартует первый тест
                announcement_channel_id TEXT,          -- NULL = админ выбрал «без анонса»
                announcement_channel_title TEXT,
                test_chat_id TEXT NOT NULL,            -- где идут лобби и вопросы
                test_chat_title TEXT,
                mode TEXT DEFAULT 'full',              -- full | mix
                template_id INTEGER DEFAULT 0,
                bot_announce INTEGER DEFAULT 0,
                source_titles TEXT DEFAULT '[]',
                current_pos INTEGER DEFAULT 0,
                next_run_at TEXT,                      -- UTC: следующий тест (после паузы)
                busy_since TEXT,
                start_announced_at TEXT,
                chat_locked INTEGER DEFAULT 0,
                started_at TEXT,                       -- фактический старт
                finished_at TEXT,
                error TEXT DEFAULT '',
                op_key TEXT UNIQUE,                    -- двойное нажатие «Запланировать» — одна серия
                created_by INTEGER,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_aps_status ON autopub_series(status, scheduled_at)")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS autopub_series_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                series_id INTEGER NOT NULL,
                order_index INTEGER NOT NULL,          -- порядок, заданный админом
                test_id INTEGER NOT NULL,
                title TEXT,
                status TEXT NOT NULL DEFAULT 'pending',  -- pending|launching|running|done|skipped|failed|cancelled
                group_quiz_id INTEGER,
                launch_attempts INTEGER DEFAULT 0,
                launched_at TEXT,
                finished_at TEXT,
                error TEXT DEFAULT '',
                UNIQUE(series_id, order_index)
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_apsi_gq ON autopub_series_items(group_quiz_id)")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS autopub_series_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                series_id INTEGER NOT NULL,
                event TEXT NOT NULL,
                position INTEGER DEFAULT -1,
                test_id INTEGER,
                status TEXT,
                details TEXT DEFAULT '',
                created_at TEXT NOT NULL
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_apse_series ON autopub_series_events(series_id, id)")
        # Событие запуска/окончания теста серии — одно: повторный вызов планировщика его не повторит
        cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS ux_apse_once ON autopub_series_events(series_id, event, position) "
                    "WHERE event IN ('SERIES_STARTED','ITEM_LAUNCHED','ITEM_FINISHED','SERIES_COMPLETED')")

        # === Раздел "Начать обучение" (сайт) ===
        cur.execute("""
            CREATE TABLE IF NOT EXISTS subjects (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                description TEXT DEFAULT '',
                cover_url TEXT,
                sort_order INTEGER DEFAULT 0,
                is_open INTEGER DEFAULT 0,     -- 0=нужен доступ, 1=открыт всем
                status TEXT DEFAULT 'active',  -- active | hidden
                created_by INTEGER,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        # Приватный предмет: не показывается в общем каталоге вообще,
        # виден и открывается только тем, кому выдан доступ (subject_access).
        try:
            cur.execute("ALTER TABLE subjects ADD COLUMN is_private INTEGER DEFAULT 0")
        except Exception:
            pass
        # Стоп-уроки: настройки прогрессии обучения (каждый предмет отдельно)
        for _col, _sql in (
            ("min_read_min", "ALTER TABLE subjects ADD COLUMN min_read_min INTEGER DEFAULT 0"),      # мин. минут чтения до теста (0=выкл)
            ("require_sequential", "ALTER TABLE subjects ADD COLUMN require_sequential INTEGER DEFAULT 0"),  # следующий урок после сдачи ДЗ
            ("pass_percent", "ALTER TABLE subjects ADD COLUMN pass_percent INTEGER DEFAULT 0"),       # порог сдачи % (0=любой результат)
            ("live_code_enabled", "ALTER TABLE subjects ADD COLUMN live_code_enabled INTEGER DEFAULT 0"),  # инлайн-ввод кода Live внутри предмета
            ("is_pinned", "ALTER TABLE subjects ADD COLUMN is_pinned INTEGER DEFAULT 0"),             # закреплён первым в каталоге у всех
        ):
            try:
                cur.execute(_sql)
            except Exception:
                pass
        # Разрешить ученику прогнать заново только те вопросы, где он ошибся.
        # Включается отдельно у каждого теста: не всякий тест этого хочет.
        for _col, _sql in (
            ("allow_retry_wrong", "ALTER TABLE tests ADD COLUMN allow_retry_wrong INTEGER DEFAULT 0"),
        ):
            try:
                cur.execute(_sql)
            except Exception:
                pass
        # Обязательная подписка на канал для предмета сайта (required_channels.subject_id)
        try:
            cur.execute("ALTER TABLE required_channels ADD COLUMN subject_id INTEGER")
        except Exception:
            pass
        # Ручное отключение обязательной подписки у предмета: 1 — в этом предмете
        # не требуем никакие каналы, ни глобальные, ни привязанные к предмету.
        try:
            cur.execute("ALTER TABLE subjects ADD COLUMN skip_required_channels INTEGER DEFAULT 0")
        except Exception:
            pass
        # --- Уровень бот-админа (1 базовый / 2 расширенный). Владелец из ADMIN_IDS = выше всех ---
        try:
            cur.execute("ALTER TABLE admins ADD COLUMN level INTEGER DEFAULT 1")
        except Exception:
            pass
        # --- Сайт-админы: доступ к админке САЙТА отдельно от бота ---
        cur.execute("""
            CREATE TABLE IF NOT EXISTS site_admins (
                tg_id INTEGER PRIMARY KEY,
                username TEXT,
                granted_by INTEGER,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        # v89: право создавать и менять интерактивные задания (1 — как у всех админов сайта раньше)
        try:
            cur.execute("ALTER TABLE site_admins ADD COLUMN perm_interactive INTEGER DEFAULT 1")
        except Exception:
            pass
        # v92: права на корзину. Удалять (в корзину) могут все, как раньше; смотреть
        # корзину и возвращать своё — по умолчанию да; чужое, массово и навсегда — нет.
        for _col, _def in (("perm_delete", 1), ("perm_trash_view", 1), ("perm_trash_restore_own", 1),
                           ("perm_trash_restore_any", 0), ("perm_trash_mass", 0),
                           ("perm_trash_purge", 0), ("perm_trash_history", 0)):
            try:
                cur.execute(f"ALTER TABLE site_admins ADD COLUMN {_col} INTEGER DEFAULT {_def}")
            except Exception:
                pass
        try:
            cur.execute("ALTER TABLE users ADD COLUMN admin_session_reset INTEGER DEFAULT 0")
        except Exception:
            pass
        try:
            cur.execute("ALTER TABLE site_admins ADD COLUMN trash_subjects TEXT DEFAULT ''")
        except Exception:
            pass

        # v94: картинка у варианта ответа (текст варианта остаётся обязательным: бот показывает его)
        try:
            cur.execute("ALTER TABLE question_options ADD COLUMN image_path TEXT")
        except Exception:
            pass
        # --- v96: устройства и входы ---
        cur.execute("""
            CREATE TABLE IF NOT EXISTS user_sessions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sid TEXT UNIQUE NOT NULL,
                user_tg INTEGER NOT NULL,
                created_at TEXT,
                last_seen_at TEXT,
                ip TEXT,
                last_ip TEXT,
                ua TEXT,
                device_label TEXT,
                device_key TEXT,
                source TEXT,
                ended_at TEXT,
                end_reason TEXT
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_user_sessions_user ON user_sessions(user_tg, ended_at)")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS device_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_tg INTEGER NOT NULL,
                ts TEXT,
                event TEXT,
                device_label TEXT,
                ip TEXT,
                source TEXT,
                device_key TEXT,
                details TEXT
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_device_log_user ON device_log(user_tg, ts)")
        for _sql in ("ALTER TABLE users ADD COLUMN device_limit INTEGER",
                     "ALTER TABLE users ADD COLUMN suspicious_at TEXT",
                     "ALTER TABLE users ADD COLUMN suspicious_note TEXT"):
            try:
                cur.execute(_sql)
            except Exception:
                pass
        # v100: главное меню бота под управлением владельца и свои тексты разделов
        cur.execute("""
            CREATE TABLE IF NOT EXISTS menu_buttons (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                builtin_key TEXT UNIQUE,
                kind TEXT NOT NULL,
                label_ru TEXT,
                label_kz TEXT,
                url TEXT,
                body_ru TEXT,
                body_kz TEXT,
                photo_file_id TEXT,
                links TEXT,
                action TEXT,
                full_row INTEGER DEFAULT 1,
                enabled INTEGER DEFAULT 1,
                sort_order INTEGER DEFAULT 0,
                show_from TEXT,
                show_until TEXT,
                created_at TEXT
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS bot_texts (
                key TEXT NOT NULL,
                lang TEXT NOT NULL,
                value TEXT,
                updated_at TEXT,
                PRIMARY KEY (key, lang)
            )
        """)
        # v98: предмет без кнопки «Начать обучение» (обучение начинается само)
        try:
            cur.execute("ALTER TABLE subjects ADD COLUMN start_auto INTEGER DEFAULT 0")
        except Exception:
            pass
        # --- v95: учебные аккаунты (создаёт только админ) и водяные знаки по ученику ---
        for _sql in (
            "ALTER TABLE users ADD COLUMN study_account INTEGER DEFAULT 0",
            "ALTER TABLE users ADD COLUMN study_login TEXT",
            "ALTER TABLE users ADD COLUMN study_status TEXT DEFAULT 'active'",
            "ALTER TABLE users ADD COLUMN study_created_at TEXT",
            "ALTER TABLE users ADD COLUMN study_created_by INTEGER",
            "ALTER TABLE users ADD COLUMN watermark_mode TEXT DEFAULT 'on'",
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_users_study_login ON users(study_login) WHERE study_login IS NOT NULL",
        ):
            try:
                cur.execute(_sql)
            except Exception:
                pass
        cur.execute("""
            CREATE TABLE IF NOT EXISTS account_setup_tokens (
                token_hash TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                purpose TEXT,
                expires_at TEXT,
                used_at TEXT,
                created_at TEXT
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS study_invites (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL,
                tg_id INTEGER,
                subjects TEXT,
                premium TEXT,
                watermark_mode TEXT,
                created_by INTEGER,
                created_at TEXT,
                status TEXT DEFAULT 'waiting',
                done_at TEXT
            )
        """)
        # --- v101: пароль от админа (зашифрованная копия для Excel), настройки приглашений ---
        for _sql in (
            "ALTER TABLE users ADD COLUMN study_pw_enc TEXT",
            "ALTER TABLE study_invites ADD COLUMN term TEXT",
            "ALTER TABLE study_invites ADD COLUMN device_limit TEXT",
            "ALTER TABLE study_invites ADD COLUMN pw_mode TEXT",
            "ALTER TABLE study_invites ADD COLUMN pw_enc TEXT",
        ):
            try:
                cur.execute(_sql)
            except Exception:
                pass
        # --- v93: кому открыто приватное интерактивное задание ---
        cur.execute("""
            CREATE TABLE IF NOT EXISTS interactive_access (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id INTEGER NOT NULL,
                tg_id INTEGER NOT NULL,
                granted_by INTEGER,
                granted_at TEXT DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(task_id, tg_id),
                FOREIGN KEY (task_id) REFERENCES interactive_tasks(id) ON DELETE CASCADE
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_ia_access_tg ON interactive_access(tg_id)")
        # --- v92: единая корзина сайта и бота ---
        # Перед удалением сервер снимает полный снимок объекта (строки всех таблиц,
        # которые уйдут вместе с ним, и файлы) и хранит его 48 часов. Восстановление
        # возвращает строки с теми же номерами: объект встаёт на прежнее место, и к
        # нему снова подцепляются прежние ссылки (результаты, оплаты, избранное).
        cur.execute("""
            CREATE TABLE IF NOT EXISTS trash_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kind TEXT NOT NULL,
                title TEXT,
                subject_id INTEGER,
                subject_title TEXT,
                location TEXT,
                root_table TEXT,
                root_id INTEGER,
                parent_table TEXT,
                parent_id INTEGER,
                group_id TEXT,
                deleted_by INTEGER,
                deleted_by_name TEXT,
                source TEXT,
                deleted_at TEXT,
                purge_at TEXT,
                status TEXT DEFAULT 'trashed',
                snapshot TEXT,
                rows_count INTEGER DEFAULT 0,
                files_count INTEGER DEFAULT 0,
                size_bytes INTEGER DEFAULT 0,
                restored_at TEXT,
                restored_by INTEGER,
                purged_at TEXT,
                purged_by INTEGER,
                purge_reason TEXT,
                note TEXT
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_trash_status ON trash_items(status, purge_at)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_trash_root ON trash_items(root_table, root_id)")
        # Журнал действий администраторов: не чистится вместе с корзиной
        cur.execute("""
            CREATE TABLE IF NOT EXISTS admin_audit (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT,
                actor_tg INTEGER,
                actor_name TEXT,
                source TEXT,
                action TEXT,
                kind TEXT,
                title TEXT,
                item_id INTEGER,
                details TEXT
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_admin_audit_ts ON admin_audit(ts)")
        # --- v92: вход владельца на сайте по паролю ---
        cur.execute("""
            CREATE TABLE IF NOT EXISTS owner_security (
                tg_id INTEGER PRIMARY KEY,
                pw_hash TEXT,
                pw_set_at TEXT,
                twofa INTEGER DEFAULT 0,
                session_ver INTEGER DEFAULT 1,
                idle_min INTEGER DEFAULT 120
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS owner_login_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT,
                tg_id INTEGER,
                ip TEXT,
                ua TEXT,
                ok INTEGER,
                reason TEXT
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_owner_login_ts ON owner_login_log(ts)")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS owner_reset_tokens (
                token_hash TEXT PRIMARY KEY,
                tg_id INTEGER,
                expires_at TEXT,
                used_at TEXT
            )
        """)
        # --- Фото в конспекте урока (несколько на урок) ---
        cur.execute("""
            CREATE TABLE IF NOT EXISTS lesson_images (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                lesson_id INTEGER NOT NULL,
                image_path TEXT NOT NULL,
                sort_order INTEGER DEFAULT 0,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (lesson_id) REFERENCES lessons(id) ON DELETE CASCADE
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_lesson_images_lesson "
                    "ON lesson_images(lesson_id)")
        # v125: загрузки конспектов ZIP-ом (для отчёта и «↩️ Отменить загрузку»)
        cur.execute("""CREATE TABLE IF NOT EXISTS conspect_zip_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            actor INTEGER, file_name TEXT, mode TEXT, status TEXT DEFAULT 'running',
            created_at TEXT DEFAULT CURRENT_TIMESTAMP, finished_at TEXT,
            report TEXT, undo TEXT)""")
        # Хранилище в Telegram: страница конспекта может лежать не файлом на
        # диске, а file_id в Telegram — место на сервере не тратится.
        # image_path тогда пустой, а источник указан в storage.
        for _sql in (
            "ALTER TABLE lesson_images ADD COLUMN file_id TEXT",
            "ALTER TABLE lesson_images ADD COLUMN file_unique_id TEXT",
            "ALTER TABLE lesson_images ADD COLUMN storage TEXT DEFAULT 'disk'",
            "ALTER TABLE lesson_images ADD COLUMN as_document INTEGER DEFAULT 0",
            "ALTER TABLE lesson_images ADD COLUMN file_name TEXT",
            "ALTER TABLE lesson_images ADD COLUMN added_by INTEGER",
        ):
            try:
                cur.execute(_sql)
            except Exception:
                pass
        try:
            cur.execute("UPDATE lesson_images SET storage='disk' "
                        "WHERE storage IS NULL OR storage=''")
        except Exception:
            pass
        # Журнал выдачи Премиума: кто, каким способом, когда и за сколько.
        # Нужен, чтобы было видно, кто купил за звёзды, кому выдали руками,
        # а кто получил за приглашённых друзей.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS premium_grants (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                tg_id INTEGER,
                source TEXT NOT NULL,        -- manual | stars | money | referral
                days INTEGER DEFAULT 0,      -- 0 = бессрочно
                amount INTEGER DEFAULT 0,    -- сколько заплатил (звёзды/деньги)
                currency TEXT DEFAULT '',
                granted_by INTEGER,          -- кто выдал (админ), если вручную
                comment TEXT DEFAULT '',
                expires_at TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_prem_grants "
                    "ON premium_grants(created_at DESC)")

        # Отдельно продаваемый предмет: его платные уроки НЕ открываются общим
        # Премиумом — только доступом, выданным именно на этот предмет.
        try:
            cur.execute("ALTER TABLE subjects ADD COLUMN premium_ignored INTEGER DEFAULT 0")
        except Exception:
            pass
        try:
            cur.execute("ALTER TABLE subjects ADD COLUMN own_price TEXT DEFAULT ''")
        except Exception:
            pass
        # Карточка продажи такого предмета: цена за звёзды за весь курс, срок
        # доступа после покупки (0 — бессрочно) и что получает купивший
        for _sql in ("ALTER TABLE subjects ADD COLUMN own_price_stars INTEGER DEFAULT 0",
                     "ALTER TABLE subjects ADD COLUMN own_access_days INTEGER DEFAULT 0",
                     "ALTER TABLE subjects ADD COLUMN own_benefits TEXT DEFAULT ''"):
            try:
                cur.execute(_sql)
            except Exception:
                pass

        # --- Единый аккаунт: пароль для входа с сайта + привязка Telegram ---
        # tg_id остаётся ключом (его NOT NULL/UNIQUE не трогаем, чтобы не
        # перестраивать таблицу на живых данных). У аккаунта, созданного на
        # сайте без Telegram, там временный отрицательный номер, а tg_linked=0.
        for _col, _sql in (
            ("password_hash", "ALTER TABLE users ADD COLUMN password_hash TEXT"),
            ("password_set_at", "ALTER TABLE users ADD COLUMN password_set_at TEXT"),
            ("tg_linked", "ALTER TABLE users ADD COLUMN tg_linked INTEGER DEFAULT 0"),
            ("tg_linked_at", "ALTER TABLE users ADD COLUMN tg_linked_at TEXT"),
            ("login_fail_count", "ALTER TABLE users ADD COLUMN login_fail_count INTEGER DEFAULT 0"),
            ("lockout_until", "ALTER TABLE users ADD COLUMN lockout_until TEXT"),
            ("session_epoch", "ALTER TABLE users ADD COLUMN session_epoch INTEGER DEFAULT 0"),
        ):
            try:
                cur.execute(_sql)
            except Exception:
                pass
        # У всех, кто пришёл из Telegram, привязка уже есть по факту
        try:
            cur.execute("UPDATE users SET tg_linked=1 WHERE tg_id > 0 "
                        "AND COALESCE(tg_linked,0)=0")
        except Exception:
            pass
        cur.execute("CREATE INDEX IF NOT EXISTS idx_users_uname "
                    "ON users(LOWER(username))")

        # Одноразовые коды: вход по паролю с сайта и сброс пароля
        cur.execute("""
            CREATE TABLE IF NOT EXISTS login_codes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                purpose TEXT DEFAULT 'login',   -- login | reset
                code_hash TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                attempts INTEGER DEFAULT 0,
                used_at TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_login_codes "
                    "ON login_codes(user_id, purpose, used_at)")

        # Журнал важных событий входа. Пароли и коды сюда не попадают.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS auth_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                tg_id INTEGER,
                event TEXT NOT NULL,
                details TEXT DEFAULT '',
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_auth_events "
                    "ON auth_events(created_at DESC)")

        # --- Кампании сообщений (ручное «Конспекты ЕНТ» и автонапоминания) ---
        # Одна таблица на оба случая: у них одинаковый набор полей (текст,
        # подпись кнопки, ссылка). Отличаются только ключом кампании.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS reminder_campaigns (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                campaign_key TEXT NOT NULL,        -- notes_manual | notes_reminder
                version INTEGER DEFAULT 1,
                enabled INTEGER DEFAULT 1,
                message_text TEXT NOT NULL,
                button_text TEXT NOT NULL,
                button_url TEXT NOT NULL,
                cooldown_seconds INTEGER DEFAULT 259200,   -- 3 суток
                safe_delay_seconds INTEGER DEFAULT 600,    -- 10 минут после активности
                status TEXT DEFAULT 'active',      -- active | archived
                created_by INTEGER,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        # Второй кнопке место нашлось не сразу: сообщение после покупки
        # Премиума ведёт и в конспекты, и в платные тесты.
        for _c, _sql in (
            ("button2_text", "ALTER TABLE reminder_campaigns ADD COLUMN button2_text TEXT"),
            ("button2_url", "ALTER TABLE reminder_campaigns ADD COLUMN button2_url TEXT"),
            ("sort_order", "ALTER TABLE reminder_campaigns ADD COLUMN sort_order INTEGER DEFAULT 0"),
        ):
            try:
                cur.execute(_sql)
            except Exception:
                pass
        cur.execute("CREATE INDEX IF NOT EXISTS idx_camp_key "
                    "ON reminder_campaigns(campaign_key, status)")

        # Кому и когда уже отправляли — переживает рестарт и восстановление
        cur.execute("""
            CREATE TABLE IF NOT EXISTS user_reminder_state (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_tg_id INTEGER NOT NULL,
                campaign_id INTEGER NOT NULL,
                last_sent_at TEXT,
                next_allowed_at TEXT,
                send_count INTEGER DEFAULT 0,
                last_status TEXT DEFAULT '',    -- sent | deferred | sending | failed | blocked
                last_skip_reason TEXT DEFAULT '',
                last_attempt_at TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(user_tg_id, campaign_id)
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_urs_due "
                    "ON user_reminder_state(campaign_id, next_allowed_at)")

        # Активность внутри SmartENT — Bot API не отдаёт online/offline,
        # поэтому «занят ли человек» считаем по своим отметкам.
        for _col, _sql in (
            ("last_activity_at", "ALTER TABLE users ADD COLUMN last_activity_at TEXT"),
            ("last_test_activity_at", "ALTER TABLE users ADD COLUMN last_test_activity_at TEXT"),
            ("bot_blocked", "ALTER TABLE users ADD COLUMN bot_blocked INTEGER DEFAULT 0"),
        ):
            try:
                cur.execute(_sql)
            except Exception:
                pass

        # Сессии приёма частей и журнал восстановлений живут НЕ здесь, а в
        # отдельном файле restore_state.db рядом с базой (services/
        # restore_service.py). Иначе восстановление, которое подменяет этот
        # файл целиком, стирало бы собственный журнал в момент работы.

        # Предмет сайта ↔ раздел бота: создаём предмет на сайте — в боте
        # автоматически появляется одноимённый раздел для тестов.
        try:
            cur.execute("ALTER TABLE subjects ADD COLUMN bot_category_id INTEGER")
        except Exception:
            pass

        # --- Отложенная выдача доступа (тем, кто ещё не нажал /start) ---
        cur.execute("""
            CREATE TABLE IF NOT EXISTS pending_access (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL,          -- lower, без @
                kind TEXT DEFAULT 'private',     -- private | premium
                test_id INTEGER,
                days INTEGER DEFAULT 0,
                granted_by INTEGER,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                fulfilled INTEGER DEFAULT 0,
                fulfilled_at TEXT
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_pending_uname "
                    "ON pending_access(username, fulfilled)")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS site_channels (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                url TEXT NOT NULL,
                sort_order INTEGER DEFAULT 0,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS subject_access (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                subject_id INTEGER NOT NULL,
                user_tg_id INTEGER NOT NULL,
                granted_at TEXT DEFAULT CURRENT_TIMESTAMP,
                expires_at TEXT,
                granted_by_admin INTEGER,
                UNIQUE(subject_id, user_tg_id),
                FOREIGN KEY (subject_id) REFERENCES subjects(id) ON DELETE CASCADE
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_subj_access_user "
                    "ON subject_access(user_tg_id)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_subj_access_pair "
                    "ON subject_access(subject_id, user_tg_id)")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS sections (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                subject_id INTEGER NOT NULL,
                title TEXT NOT NULL,
                sort_order INTEGER DEFAULT 0,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (subject_id) REFERENCES subjects(id) ON DELETE CASCADE
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_sections_subject "
                    "ON sections(subject_id)")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS lessons (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                section_id INTEGER NOT NULL,
                title TEXT NOT NULL,
                description TEXT DEFAULT '',
                content_html TEXT DEFAULT '',
                test_id INTEGER,
                sort_order INTEGER DEFAULT 0,
                status TEXT DEFAULT 'open',    -- open | closed
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (section_id) REFERENCES sections(id) ON DELETE CASCADE
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_lessons_section "
                    "ON lessons(section_id)")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS lesson_progress (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_tg_id INTEGER NOT NULL,
                lesson_id INTEGER NOT NULL,
                viewed_at TEXT DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(user_tg_id, lesson_id),
                FOREIGN KEY (lesson_id) REFERENCES lessons(id) ON DELETE CASCADE
            )
        """)
        # Когда пользователь впервые открыл урок — для отсчёта времени чтения (стоп-уроки)
        try:
            cur.execute("ALTER TABLE lesson_progress ADD COLUMN read_started_at TEXT")
        except Exception:
            pass
        # Ручные послабления стоп-уроков для конкретного ученика (админ):
        # off — стоп-уроки в предмете отключены, unlock — уроки до указанного
        # включительно считаются пройденными (см. services/stop_override_service.py)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS stop_lesson_overrides (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_tg_id INTEGER NOT NULL,
                subject_id INTEGER NOT NULL,
                kind TEXT NOT NULL,
                lesson_id INTEGER DEFAULT 0,
                granted_by INTEGER,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(user_tg_id, subject_id, kind)
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_stop_over_user "
                    "ON stop_lesson_overrides(user_tg_id, subject_id)")

        # === Симулятор зачётов: урок может быть зачётом (банк вопросов по темам) ===
        for _sql in (
            "ALTER TABLE lessons ADD COLUMN is_zachet INTEGER DEFAULT 0",
            "ALTER TABLE lessons ADD COLUMN zachet_per_attempt INTEGER DEFAULT 20",   # вопросов на попытку
            "ALTER TABLE lessons ADD COLUMN zachet_topic_threshold INTEGER DEFAULT 65",  # % «нужно повторить» по теме
            "ALTER TABLE lessons ADD COLUMN zachet_pass_percent INTEGER DEFAULT 70",  # общий проходной %
        ):
            try:
                cur.execute(_sql)
            except Exception:
                pass
        cur.execute("""
            CREATE TABLE IF NOT EXISTS zachet_questions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                lesson_id INTEGER NOT NULL,
                topic TEXT NOT NULL,
                question TEXT NOT NULL,
                answer TEXT NOT NULL,
                order_num INTEGER DEFAULT 0,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (lesson_id) REFERENCES lessons(id) ON DELETE CASCADE
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_zq_lesson ON zachet_questions(lesson_id)")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS zachet_attempts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                lesson_id INTEGER NOT NULL,
                user_tg_id INTEGER NOT NULL,
                question_ids TEXT,          -- JSON: id вопросов этой попытки
                answers_json TEXT,          -- JSON {qid: {"user":..,"ok":0/1}}
                per_topic_json TEXT,        -- JSON {тема: {total,correct,percent}}
                total INTEGER DEFAULT 0,
                correct INTEGER DEFAULT 0,
                percent REAL DEFAULT 0,
                passed INTEGER DEFAULT 0,
                status TEXT DEFAULT 'in_progress',  -- in_progress | finished
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                finished_at TEXT
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_za_lesson_user "
                    "ON zachet_attempts(lesson_id, user_tg_id)")

        # === Live-режим (Kahoot-style онлайн-викторина в реальном времени) ===
        cur.execute("""
            CREATE TABLE IF NOT EXISTS live_rooms (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                code TEXT UNIQUE NOT NULL,
                test_id INTEGER NOT NULL,
                host_tg_id INTEGER NOT NULL,
                status TEXT DEFAULT 'lobby',      -- lobby | question | stats | finished
                current_index INTEGER DEFAULT -1,
                question_started_at TEXT,          -- серверное время старта вопроса (UTC iso)
                time_per_question INTEGER DEFAULT 20,
                mode TEXT DEFAULT 'competitive',   -- competitive | study
                locked INTEGER DEFAULT 0,          -- запрет входа новых
                rating_visibility TEXT DEFAULT 'full',  -- full | top5 | self | hidden
                question_order TEXT,               -- JSON список question_id
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_live_code ON live_rooms(code)")

        # Авто-переход к следующему заданию Live: включается для каждой комнаты
        # отдельно. advance_lock — метка идущего перехода, защита от того, что
        # таймер и админ переключат вопрос одновременно и один пропадёт.
        for _sql in (
            "ALTER TABLE live_rooms ADD COLUMN auto_advance INTEGER DEFAULT 1",
            "ALTER TABLE live_rooms ADD COLUMN stats_started_at TEXT",
            "ALTER TABLE live_rooms ADD COLUMN advance_lock TEXT",
        ):
            try:
                cur.execute(_sql)
            except Exception:
                pass

        # Фоновая музыка на время тестов. Файлы лежат рядом с базой,
        # в таблице — только имя файла и порядок в плейлисте.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS music_tracks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                filename TEXT NOT NULL,
                source TEXT DEFAULT '',
                order_num INTEGER DEFAULT 0,
                enabled INTEGER DEFAULT 1,
                size_bytes INTEGER DEFAULT 0,
                uploaded_by INTEGER,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_music_order "
                    "ON music_tracks(order_num, id)")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS live_players (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                room_id INTEGER NOT NULL,
                tg_id INTEGER NOT NULL,
                name TEXT,
                score INTEGER DEFAULT 0,
                correct INTEGER DEFAULT 0,
                streak INTEGER DEFAULT 0,
                best_streak INTEGER DEFAULT 0,
                total_time_ms INTEGER DEFAULT 0,
                kicked INTEGER DEFAULT 0,
                last_seen TEXT DEFAULT CURRENT_TIMESTAMP,
                joined_at TEXT DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(room_id, tg_id)
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_live_players_room ON live_players(room_id)")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS live_answers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                room_id INTEGER NOT NULL,
                question_index INTEGER NOT NULL,
                question_id INTEGER,
                tg_id INTEGER NOT NULL,
                option_id INTEGER,
                is_correct INTEGER DEFAULT 0,
                answer_ms INTEGER DEFAULT 0,
                points INTEGER DEFAULT 0,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(room_id, question_index, tg_id)
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_live_ans_room ON live_answers(room_id, question_index)")
        # В Live игрок тоже может отметить несколько вариантов
        try:
            cur.execute("ALTER TABLE live_answers ADD COLUMN option_ids TEXT")
        except Exception:
            pass

        # Журнал выдачи конспектов в Telegram
        cur.execute("""
            CREATE TABLE IF NOT EXISTS lesson_note_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tg_id INTEGER NOT NULL,
                lesson_id INTEGER NOT NULL,
                test_id INTEGER,
                images_sent INTEGER DEFAULT 0,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_note_log ON lesson_note_log(tg_id, lesson_id)")

        # Журнал просмотра конспектов: кто, когда и на каком основании открыл.
        # Данные пишем СНИМКОМ — чтобы история осталась верной, даже если
        # пользователь потом сменит ник, а урок переименуют.
        for _sql in (
            "ALTER TABLE users ADD COLUMN phone TEXT",
            "ALTER TABLE lesson_note_log ADD COLUMN subject_id INTEGER",
            "ALTER TABLE lesson_note_log ADD COLUMN subject_title TEXT",
            "ALTER TABLE lesson_note_log ADD COLUMN section_title TEXT",
            "ALTER TABLE lesson_note_log ADD COLUMN lesson_title TEXT",
            "ALTER TABLE lesson_note_log ADD COLUMN username TEXT",
            "ALTER TABLE lesson_note_log ADD COLUMN first_name TEXT",
            "ALTER TABLE lesson_note_log ADD COLUMN last_name TEXT",
            "ALTER TABLE lesson_note_log ADD COLUMN phone TEXT",
            "ALTER TABLE lesson_note_log ADD COLUMN access_type TEXT",
            "ALTER TABLE lesson_note_log ADD COLUMN access_since TEXT",
            "ALTER TABLE lesson_note_log ADD COLUMN opened_at_local TEXT",
            "ALTER TABLE lesson_note_log ADD COLUMN source TEXT",
        ):
            try:
                cur.execute(_sql)
            except Exception:
                pass
        cur.execute("CREATE INDEX IF NOT EXISTS idx_note_log_time "
                    "ON lesson_note_log(created_at DESC)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_note_log_subj "
                    "ON lesson_note_log(subject_id)")

        # Сообщения с конспектами — для тихого автоудаления через сутки
        cur.execute("""
            CREATE TABLE IF NOT EXISTS note_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                lesson_id INTEGER,
                sent_at TEXT DEFAULT CURRENT_TIMESTAMP,
                deleted INTEGER DEFAULT 0
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_note_msgs ON note_messages(deleted, sent_at)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_note_msgs_chat "
                    "ON note_messages(chat_id, deleted)")

        # Ссылка на карточки Quizlet: у урока своя, у предмета — общая (fallback)
        for _sql in ("ALTER TABLE lessons ADD COLUMN quizlet_url TEXT",
                     "ALTER TABLE subjects ADD COLUMN quizlet_url TEXT"):
            try:
                cur.execute(_sql)
            except Exception:
                pass

        # Веб-путь к картинке вопроса (для сайта, отдельно от Telegram file_id)
        try:
            cur.execute("ALTER TABLE questions ADD COLUMN web_image_path TEXT")
        except Exception:
            pass

        # --- Копии-ярлыки и режим доступа предмета ---
        # original_id: запись-ссылка. Контента не хранит — только обложку
        # (название, описание, свои настройки платности). Всё содержимое,
        # прогресс и доступ берутся у оригинала.
        # access_mode: open | closed | premium | private
        #   open     — открыт всем без выдачи доступа
        #   closed   — виден в каталоге, но весь контент только по доступу
        #   premium  — виден в каталоге, бесплатные уроки открыты,
        #              платные — по Премиуму или выданному доступу
        #   private  — не виден в каталоге, только по выданному доступу
        # free_override: админ вручную сделал урок бесплатным в платном
        # (премиум) предмете — при смене режима такой урок не запирается снова
        try:
            cur.execute("ALTER TABLE lessons ADD COLUMN free_override INTEGER DEFAULT 0")
        except Exception:
            pass
        for _sql in ("ALTER TABLE subjects ADD COLUMN original_id INTEGER",
                     "ALTER TABLE sections ADD COLUMN original_id INTEGER",
                     "ALTER TABLE lessons ADD COLUMN original_id INTEGER",
                     "ALTER TABLE subjects ADD COLUMN access_mode TEXT"):
            try:
                cur.execute(_sql)
            except Exception:
                pass
        for _sql in ("CREATE INDEX IF NOT EXISTS idx_subj_orig ON subjects(original_id)",
                     "CREATE INDEX IF NOT EXISTS idx_sec_orig ON sections(original_id)",
                     "CREATE INDEX IF NOT EXISTS idx_les_orig ON lessons(original_id)"):
            try:
                cur.execute(_sql)
            except Exception:
                pass
        # Проставляем режим уже существующим предметам
        try:
            cur.execute(
                "UPDATE subjects SET access_mode = CASE "
                "  WHEN COALESCE(is_private,0)=1 THEN 'private' "
                "  WHEN COALESCE(is_open,0)=1 THEN 'open' "
                "  ELSE 'closed' END "
                "WHERE access_mode IS NULL OR access_mode=''")
        except Exception:
            pass

        # Показывать ли результаты (счёт/процент) ученику после теста
        try:
            cur.execute("ALTER TABLE tests ADD COLUMN show_results INTEGER DEFAULT 1")
        except Exception:
            pass

        # Черновики импорта теста для урока — превью перед подтверждением
        cur.execute("""
            CREATE TABLE IF NOT EXISTS lesson_test_drafts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                admin_tg_id INTEGER NOT NULL,
                section_id INTEGER NOT NULL,
                lesson_id INTEGER,              -- NULL = новый урок, иначе замена теста существующего
                lesson_title TEXT NOT NULL,
                lesson_description TEXT DEFAULT '',
                lesson_content TEXT DEFAULT '',
                questions_json TEXT NOT NULL,   -- распарсенные вопросы (текст+варианты+картинка)
                errors_json TEXT DEFAULT '[]',
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # Видео урока: своё загруженное (video_url, отдаётся с диска рядом с БД)
        # или встроенное с YouTube (youtube_id)
        try:
            cur.execute("ALTER TABLE lessons ADD COLUMN video_url TEXT")
        except Exception:
            pass
        try:
            cur.execute("ALTER TABLE lessons ADD COLUMN youtube_id TEXT")
        except Exception:
            pass
        # Видео, загруженное через бота: файл живёт в Telegram по file_id,
        # на сервере места не занимает — как и страницы конспектов.
        try:
            cur.execute("ALTER TABLE lessons ADD COLUMN video_file_id TEXT")
        except Exception:
            pass
        try:
            cur.execute("ALTER TABLE lessons ADD COLUMN video_file_unique TEXT")
        except Exception:
            pass
        try:
            cur.execute("ALTER TABLE lesson_test_drafts ADD COLUMN video_url TEXT")
        except Exception:
            pass
        try:
            cur.execute("ALTER TABLE lesson_test_drafts ADD COLUMN youtube_id TEXT")
        except Exception:
            pass

        # --- Платные конспекты (отдельно от доступа к предмету) ---
        try:
            cur.execute("ALTER TABLE lessons ADD COLUMN is_paid INTEGER DEFAULT 0")
        except Exception:
            pass
        cur.execute("""
            CREATE TABLE IF NOT EXISTS test_publications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT DEFAULT '',
                lesson_id INTEGER,
                test_id INTEGER NOT NULL,
                question_ids TEXT DEFAULT '[]',   -- JSON: выбранные вопросы В ПОРЯДКЕ АДМИНА
                snapshot TEXT DEFAULT '',         -- JSON: копия вопросов на момент публикации
                status TEXT DEFAULT 'draft',      -- draft | published
                created_by INTEGER,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                published_at TEXT,
                channel_id TEXT,
                channel_message_id INTEGER,
                intro_text TEXT DEFAULT ''
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_test_pub_status "
                    "ON test_publications(status, id DESC)")
        # Попытка, запущенная по ссылке-публикации: набор вопросов урезан,
        # поэтому её нельзя подхватывать как «незавершённый тест урока».
        try:
            cur.execute("ALTER TABLE test_attempts ADD COLUMN publication_id INTEGER")
        except Exception:
            pass
        cur.execute("""
            CREATE TABLE IF NOT EXISTS lesson_access (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                lesson_id INTEGER NOT NULL,
                user_tg_id INTEGER NOT NULL,
                granted_at TEXT DEFAULT CURRENT_TIMESTAMP,
                granted_by_admin INTEGER,
                UNIQUE(lesson_id, user_tg_id),
                FOREIGN KEY (lesson_id) REFERENCES lessons(id) ON DELETE CASCADE
            )
        """)
        # Таблицы lessons и lesson_access создаются выше, поэтому дополнения v97 стоят здесь
        # --- v97: платформы, ссылки на урок, материалы кодом ---
        for _sql in (
            "ALTER TABLE lessons ADD COLUMN platforms TEXT DEFAULT 'all'",
            "ALTER TABLE lessons ADD COLUMN share_enabled INTEGER DEFAULT 1",
            "ALTER TABLE tests ADD COLUMN web_platforms TEXT DEFAULT 'all'",
            "ALTER TABLE interactive_tasks ADD COLUMN platforms TEXT DEFAULT 'all'",
            "ALTER TABLE interactive_tasks ADD COLUMN material TEXT DEFAULT 'task'",
            "ALTER TABLE lesson_access ADD COLUMN source TEXT DEFAULT 'admin'",
            "ALTER TABLE lesson_access ADD COLUMN expires_at TEXT",
        ):
            try:
                cur.execute(_sql)
            except Exception:
                pass
        cur.execute("""
            CREATE TABLE IF NOT EXISTS lesson_links (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                lesson_id INTEGER NOT NULL,
                code TEXT UNIQUE NOT NULL,
                kind TEXT DEFAULT 'general',
                label TEXT,
                allowed TEXT,
                grant_access INTEGER DEFAULT 1,
                access_days INTEGER DEFAULT 0,
                max_uses INTEGER DEFAULT 0,
                expires_at TEXT,
                revoked INTEGER DEFAULT 0,
                created_by INTEGER,
                created_at TEXT,
                FOREIGN KEY (lesson_id) REFERENCES lessons(id) ON DELETE CASCADE
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS lesson_link_uses (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                link_id INTEGER NOT NULL,
                user_tg INTEGER NOT NULL,
                used_at TEXT,
                opens INTEGER DEFAULT 1,
                last_at TEXT,
                UNIQUE(link_id, user_tg),
                FOREIGN KEY (link_id) REFERENCES lesson_links(id) ON DELETE CASCADE
            )
        """)

        # --- Продажа уроков и разделов за звёзды ---
        # Включается админом на уровне предмета; цены — общие по предмету,
        # свои на раздел и свои на урок (что задано ниже — то и главнее).
        for _c, _sql in (
            ("unit_sale_enabled", "ALTER TABLE subjects ADD COLUMN unit_sale_enabled INTEGER DEFAULT 0"),
            ("unit_price_stars", "ALTER TABLE subjects ADD COLUMN unit_price_stars INTEGER DEFAULT 0"),
            ("sec_price_stars", "ALTER TABLE sections ADD COLUMN price_stars INTEGER"),
            ("sec_sale_enabled", "ALTER TABLE sections ADD COLUMN sale_enabled INTEGER DEFAULT 1"),
            ("les_price_stars", "ALTER TABLE lessons ADD COLUMN price_stars INTEGER"),
            # Рабочая тетрадь урока: отдельный файл, который ученик скачивает.
            # Это не конспект внутри платформы, а именно материал на руки.
            ("wb_file", "ALTER TABLE lessons ADD COLUMN workbook_path TEXT"),
            ("wb_name", "ALTER TABLE lessons ADD COLUMN workbook_name TEXT"),
            ("wb_size", "ALTER TABLE lessons ADD COLUMN workbook_size INTEGER DEFAULT 0"),
        ):
            try:
                cur.execute(_sql)
            except Exception:
                pass
        # Купленные разделы (уроки пишутся в существующую lesson_access)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS section_access (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                section_id INTEGER NOT NULL,
                user_tg_id INTEGER NOT NULL,
                granted_at TEXT DEFAULT CURRENT_TIMESTAMP,
                granted_by_admin INTEGER,
                charge_id TEXT,
                UNIQUE(section_id, user_tg_id)
            )
        """)

        cur.execute("CREATE INDEX IF NOT EXISTS idx_lesson_access_user "
                    "ON lesson_access(user_tg_id)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_lesson_access_pair "
                    "ON lesson_access(lesson_id, user_tg_id)")
        try:
            cur.execute("ALTER TABLE lesson_test_drafts ADD COLUMN is_paid INTEGER DEFAULT 0")
        except Exception:
            pass

        # Глобальная рассылка всем пользователям (services/broadcast_service.py)
        from services.broadcast_service import SCHEMA as _BC_SCHEMA
        for _sql in _BC_SCHEMA:
            cur.execute(_sql)

        # ===== Денежные вознаграждения по предметам (services/reward_service.py) =====
        # Настройки предмета: система выключена, пока админ её сам не включит
        for _sql in (
            "ALTER TABLE subjects ADD COLUMN rewards_enabled INTEGER DEFAULT 0",
            "ALTER TABLE subjects ADD COLUMN rewards_enabled_at TEXT",
            "ALTER TABLE subjects ADD COLUMN reward_pay_prior INTEGER DEFAULT 0",
            # Цена урока — в тиынах (1 ₸ = 100), чтобы штрафы с копейками
            # (62,50 ₸) считались без ошибок округления
            "ALTER TABLE lessons ADD COLUMN reward_price INTEGER DEFAULT 0",
            "ALTER TABLE lessons ADD COLUMN reward_required INTEGER DEFAULT 1",
        ):
            try:
                cur.execute(_sql)
            except Exception:
                pass
        # Участие ученика в предмете: одна запись на пару «ученик + предмет».
        # Появляется по кнопке «Начать обучение»; в ней же — рейтинговые поля.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS subject_participants (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                tg_id INTEGER NOT NULL,
                subject_id INTEGER NOT NULL,
                status TEXT DEFAULT 'active',          -- active | completed | annulled
                is_active INTEGER DEFAULT 1,           -- участвует в рейтинге
                started_at TEXT NOT NULL,              -- нажал «Начать обучение» (UTC)
                first_started_at TEXT,
                joined_rating_at TEXT,
                prior_lessons TEXT DEFAULT '[]',       -- пройдены ДО старта (JSON)
                prior_first_activity_at TEXT,
                total_points INTEGER DEFAULT 0,
                lessons_completed INTEGER DEFAULT 0,
                lessons_total INTEGER DEFAULT 0,
                homework_completed INTEGER DEFAULT 0,
                achievements INTEGER DEFAULT 0,
                current_rank INTEGER DEFAULT 0,
                rank_total INTEGER DEFAULT 0,
                earned INTEGER DEFAULT 0,              -- тиыны
                penalties INTEGER DEFAULT 0,
                adjustments INTEGER DEFAULT 0,
                balance INTEGER DEFAULT 0,
                learning_days INTEGER DEFAULT 0,
                last_activity_at TEXT,
                completed_at TEXT,
                completion_rank INTEGER,
                annulled_at TEXT,
                annul_reason TEXT,
                last_updated_at TEXT,
                UNIQUE(user_id, subject_id)
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_sp_subject ON subject_participants(subject_id, is_active)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_sp_tg ON subject_participants(tg_id)")
        for _sql in (
            # Учёт пропусков: каждый прошедший день оценивается один раз.
            # Раньше все дни с начала пересчитывались каждые 5 минут по
            # текущему каталогу, и правка урока задним числом давала штрафы
            # за дни, когда ученик на самом деле учился.
            "ALTER TABLE subject_participants ADD COLUMN days_checked_through TEXT",
            "ALTER TABLE subject_participants ADD COLUMN absence_run INTEGER DEFAULT 0",
            # Пауза: доступ пропал из-за настроек предмета, а не у ученика —
            # деньги не обнуляются, штрафов нет, из рейтинга временно выходит
            "ALTER TABLE subject_participants ADD COLUMN paused_at TEXT",
        ):
            try:
                cur.execute(_sql)
            except Exception:
                pass
        # Цена и обязательность урока — отдельно для каждого предмета. Урок-ярлык
        # делит строку lessons с оригиналом, поэтому цена в самом уроке менялась
        # сразу во всех предметах, где он стоит.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS reward_prices (
                subject_id INTEGER NOT NULL,           -- предмет-оригинал
                lesson_id INTEGER NOT NULL,            -- урок-оригинал
                price INTEGER NOT NULL DEFAULT 0,      -- тиыны
                required INTEGER NOT NULL DEFAULT 1,
                updated_at TEXT,
                PRIMARY KEY (subject_id, lesson_id)
            )
        """)
        # Перенос цен v67 (lessons.reward_price) — только в предмет самого урока
        # и ОДИН раз: иначе при каждом запуске старые цены из колонок урока
        # подмешивались бы в копии, сделанные позже (копия наследует колонки).
        _done = cur.execute("SELECT value FROM settings WHERE key='reward_prices_legacy_done'").fetchone()
        if not _done:
            cur.execute("""
                INSERT OR IGNORE INTO reward_prices (subject_id, lesson_id, price, required, updated_at)
                SELECT COALESCE(sub.original_id, sub.id), l.id, COALESCE(l.reward_price, 0),
                       COALESCE(l.reward_required, 1), CURRENT_TIMESTAMP
                FROM lessons l JOIN sections s ON s.id = l.section_id
                               JOIN subjects sub ON sub.id = s.subject_id
                WHERE l.original_id IS NULL
                  AND (COALESCE(l.reward_price, 0) > 0 OR COALESCE(l.reward_required, 1) = 0)
            """)
            cur.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('reward_prices_legacy_done', '1')")
        # Каждая денежная операция — отдельной строкой. ref делает операцию
        # единственной: урок оплачивается один раз, день пропуска штрафуется один раз.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS reward_transactions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                tg_id INTEGER NOT NULL,
                subject_id INTEGER NOT NULL,
                lesson_id INTEGER,
                type TEXT NOT NULL CHECK (type IN
                    ('reward','penalty','bonus','manual_adjustment','correction')),
                amount INTEGER NOT NULL,               -- тиыны, со знаком
                ref TEXT NOT NULL,
                reason TEXT DEFAULT '',
                meta TEXT DEFAULT '',
                created_by INTEGER,
                created_at TEXT NOT NULL,
                UNIQUE(user_id, subject_id, type, ref)
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_rt_user_subject ON reward_transactions(user_id, subject_id, created_at)")
        # v74: баланс до/после каждой операции, учёт заданий (одна строка на
        # «ученик + урок»), закрытие денежной акции для новых учеников, первые
        # и повторные попытки, первое/последнее открытие конспекта.
        for _sql in (
            "ALTER TABLE reward_transactions ADD COLUMN balance_before INTEGER",
            "ALTER TABLE reward_transactions ADD COLUMN balance_after INTEGER",
            "ALTER TABLE subjects ADD COLUMN reward_new_closed_at TEXT",
            "ALTER TABLE subject_participants ADD COLUMN money_off INTEGER DEFAULT 0",
            "ALTER TABLE subject_participants ADD COLUMN money_since TEXT",
            "ALTER TABLE lesson_progress ADD COLUMN first_opened_at TEXT",
            "ALTER TABLE lesson_progress ADD COLUMN last_opened_at TEXT",
            "ALTER TABLE lesson_progress ADD COLUMN open_count INTEGER DEFAULT 1",
            "ALTER TABLE lessons ADD COLUMN opened_at TEXT",
            "ALTER TABLE test_attempts ADD COLUMN reward_tx_id INTEGER",
            "ALTER TABLE zachet_attempts ADD COLUMN reward_tx_id INTEGER",
        ):
            try:
                cur.execute(_sql)
            except Exception:
                pass
        cur.execute("""
            CREATE TABLE IF NOT EXISTS reward_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                tg_id INTEGER NOT NULL,
                subject_id INTEGER NOT NULL,           -- программа (корень группы копий)
                lesson_key INTEGER NOT NULL,           -- урок (он и все его копии — одно задание)
                lesson_id INTEGER,
                test_id INTEGER,
                kind TEXT,                             -- test | zachet | notes
                first_opened_at TEXT,
                last_opened_at TEXT,
                opens INTEGER DEFAULT 0,
                first_attempt_at TEXT,                 -- первое выполнение
                attempts INTEGER DEFAULT 0,
                completed_at TEXT,                     -- принято: впервые пройдено
                status TEXT,                           -- opened | in_progress | completed
                reward_granted INTEGER DEFAULT 0,
                reward_amount INTEGER DEFAULT 0,       -- тиыны
                reward_tx_id INTEGER,
                reward_at TEXT,
                reward_note TEXT,
                updated_at TEXT,
                UNIQUE(user_id, lesson_key)
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_ri_subject ON reward_items(subject_id, user_id)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_ta_user_test ON test_attempts(user_id, test_id, id)")
        # Одна награда на «ученик + урок» — на уровне базы, в любом предмете программы
        try:
            cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS ux_rt_reward_once "
                        "ON reward_transactions(user_id, ref) WHERE type='reward'")
        except Exception as _e:
            logger.warning("уникальность наград по уроку: %s (в старой истории есть повторы — "
                           "действует уникальность по предмету)", _e)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS reward_certificates (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                serial TEXT UNIQUE NOT NULL,
                user_id INTEGER NOT NULL,
                tg_id INTEGER NOT NULL,
                subject_id INTEGER NOT NULL,
                full_name TEXT NOT NULL,
                subject_title TEXT NOT NULL,
                started_at TEXT, completed_at TEXT,
                days INTEGER, lessons INTEGER,
                earned INTEGER, penalties INTEGER, adjustments INTEGER, payout INTEGER,
                rank INTEGER, rank_total INTEGER,
                issued_at TEXT NOT NULL,
                revoked INTEGER DEFAULT 0,
                UNIQUE(user_id, subject_id)
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_rc_tg ON reward_certificates(tg_id)")
        # Уведомления ученику уходят через очередь: страница не ждёт Telegram,
        # а повтор события не шлёт второе сообщение (dedup).
        cur.execute("""
            CREATE TABLE IF NOT EXISTS reward_notifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tg_id INTEGER NOT NULL,
                text TEXT NOT NULL,
                dedup TEXT UNIQUE,
                created_at TEXT NOT NULL,
                sent_at TEXT,
                attempts INTEGER DEFAULT 0
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_rn_pending ON reward_notifications(sent_at, id)")

        # ===== Независимые копии (services/deep_copy_service.py, copy_convert.py) =====
        # Откуда копия и когда в ней что-то меняли. original_id для этого не
        # годится: по нему весь код понимает «ярлык — бери контент у оригинала».
        for _sql in (
            "ALTER TABLE subjects ADD COLUMN copied_from_subject_id INTEGER",
            "ALTER TABLE subjects ADD COLUMN copied_at TEXT",
            "ALTER TABLE subjects ADD COLUMN copy_modified_at TEXT",
            "ALTER TABLE subjects ADD COLUMN copy_group_id INTEGER",   # переведённый ярлык: его оригинал
            "ALTER TABLE subjects ADD COLUMN converted_at TEXT",
            # 1 — у копии свой рейтинг, а не общий с оригиналом (gamification.rating_group)
            "ALTER TABLE subjects ADD COLUMN separate_rating INTEGER DEFAULT 0",
            "ALTER TABLE sections ADD COLUMN copied_from_section_id INTEGER",
            "ALTER TABLE lessons ADD COLUMN copied_from_lesson_id INTEGER",
            "ALTER TABLE lessons ADD COLUMN copy_modified_at TEXT",
            # переведённый ярлык: id урока-оригинала, на который до перевода
            # писались учебные события (серия, последняя активность)
            "ALTER TABLE lessons ADD COLUMN legacy_lesson_id INTEGER",
            "ALTER TABLE tests ADD COLUMN copied_from_test_id INTEGER",
            "ALTER TABLE questions ADD COLUMN copied_from_question_id INTEGER",
            # перенесённый результат: в общий рейтинг, достижения и статистику не идёт
            "ALTER TABLE test_attempts ADD COLUMN cloned_from_attempt_id INTEGER",
            "ALTER TABLE zachet_attempts ADD COLUMN cloned_from_id INTEGER",
        ):
            try:
                cur.execute(_sql)
            except Exception:
                pass
        for _sql in (
            "CREATE INDEX IF NOT EXISTS idx_lessons_test ON lessons(test_id)",
            # поиск «всё про этот урок» — без них перевод ярлыков на большой
            # базе шёл минутами (полный просмотр таблицы на каждый урок)
            "CREATE INDEX IF NOT EXISTS idx_lp_lesson ON lesson_progress(lesson_id)",
            "CREATE INDEX IF NOT EXISTS idx_note_msgs_lesson ON note_messages(lesson_id)",
            "CREATE INDEX IF NOT EXISTS idx_za_lesson ON zachet_attempts(lesson_id)",
            "CREATE INDEX IF NOT EXISTS idx_subj_copied ON subjects(copied_from_subject_id)",
            "CREATE INDEX IF NOT EXISTS idx_les_copied ON lessons(copied_from_lesson_id)",
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_ta_clone ON test_attempts(test_id, cloned_from_attempt_id) "
            "WHERE cloned_from_attempt_id IS NOT NULL",
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_za_clone ON zachet_attempts(lesson_id, cloned_from_id) "
            "WHERE cloned_from_id IS NOT NULL",
        ):
            try:
                cur.execute(_sql)
            except Exception:
                pass
        # --- v104: витрина — отдельный сайт со своим адресом, покупка курса по чеку Kaspi ---
        # Курсы витрины — это предметы Smart ENT: уроки, видео и отметки «бесплатно»
        # берутся оттуда же. Покупка = обычный доступ к предмету (subject_access).
        cur.execute("""
            CREATE TABLE IF NOT EXISTS store_courses (
                subject_id INTEGER PRIMARY KEY,
                enabled INTEGER DEFAULT 1,
                price INTEGER DEFAULT 0,          -- тенге
                access_days INTEGER DEFAULT 0,    -- 0 = навсегда
                blurb TEXT DEFAULT '',            -- описание на витрине (пусто — описание предмета)
                sort_order INTEGER DEFAULT 0,
                updated_at TEXT
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS store_orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_tg_id INTEGER NOT NULL,
                subject_id INTEGER NOT NULL,
                amount INTEGER DEFAULT 0,
                access_days INTEGER DEFAULT 0,
                status TEXT DEFAULT 'pending',    -- pending | approved | rejected | cancelled
                receipt_path TEXT,
                receipt_name TEXT,
                receipt_type TEXT,
                buyer_note TEXT DEFAULT '',
                admin_note TEXT DEFAULT '',
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                decided_at TEXT,
                decided_by INTEGER,
                access_until TEXT
            )
        """)
        for _sql in (
            "CREATE INDEX IF NOT EXISTS idx_store_orders_status ON store_orders(status, id)",
            "CREATE INDEX IF NOT EXISTS idx_store_orders_user ON store_orders(user_tg_id)",
            "ALTER TABLE users ADD COLUMN store_user INTEGER DEFAULT 0",
            # покупка одного урока: цена урока у курса и урок в заявке (пусто — весь курс)
            "ALTER TABLE store_courses ADD COLUMN lesson_price INTEGER DEFAULT 0",
            "ALTER TABLE store_orders ADD COLUMN lesson_id INTEGER",
            # что выдал админ вместе с покупкой: Premium (срок в днях, 0 — навсегда) и доп. предметы (id через запятую)
            "ALTER TABLE store_orders ADD COLUMN grant_premium TEXT",
            "ALTER TABLE store_orders ADD COLUMN grant_extra TEXT",
            # v105: покупатель витрины привязывает свой Telegram по ссылке на бота (юзернейм не нужен):
            # туда приходят уведомления «доступ открыт / чек отклонён»
            "ALTER TABLE users ADD COLUMN store_tg_chat INTEGER",
            "ALTER TABLE users ADD COLUMN store_link_token TEXT",
            "CREATE INDEX IF NOT EXISTS idx_users_store_token ON users(store_link_token)",
            # v107: «все уроки платные» у курса (только витрина) и фото курса на витрине
            "ALTER TABLE store_courses ADD COLUMN no_free INTEGER DEFAULT 0",
            "ALTER TABLE store_courses ADD COLUMN photo TEXT",
        ):
            try:
                cur.execute(_sql)
            except Exception:
                pass
        try:
            cur.execute("CREATE INDEX IF NOT EXISTS idx_users_store_phone ON users(phone) WHERE store_user=1")
        except Exception:
            pass
        # Цена урока по уровням: предмет (store_courses.lesson_price) → раздел → урок.
        # price NULL — берётся с уровня выше; 0 — отдельно не продаётся. hidden — не показывать на витрине.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS store_section_cfg (
                section_id INTEGER PRIMARY KEY,
                price INTEGER,
                hidden INTEGER DEFAULT 0,
                updated_at TEXT
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS store_lesson_cfg (
                lesson_id INTEGER PRIMARY KEY,
                price INTEGER,
                hidden INTEGER DEFAULT 0,
                updated_at TEXT
            )
        """)
        # v107: фото раздела на витрине; пробный ли урок на витрине (NULL — как на Smart ENT)
        for _sql in (
            "ALTER TABLE store_section_cfg ADD COLUMN photo TEXT",
            "ALTER TABLE store_lesson_cfg ADD COLUMN trial INTEGER",
        ):
            try:
                cur.execute(_sql)
            except Exception:
                pass

        # --- v109: ответы группового теста в чате по каждому вопросу (для экспорта по темам) ---
        cur.execute("""
            CREATE TABLE IF NOT EXISTS group_quiz_poll_answers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                group_quiz_id INTEGER NOT NULL,
                tg_id INTEGER NOT NULL,
                question_id INTEGER NOT NULL,
                option_index INTEGER,
                is_correct INTEGER DEFAULT 0,
                answered_at TEXT DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(group_quiz_id, tg_id, question_id)
            )
        """)
        for _sql in (
            "CREATE INDEX IF NOT EXISTS idx_gqpa_gq ON group_quiz_poll_answers(group_quiz_id)",
            # v120: вопрос с несколькими правильными — все выбранные варианты ученика ("[0, 2]")
            "ALTER TABLE group_quiz_poll_answers ADD COLUMN option_ids TEXT",
            "ALTER TABLE group_quizzes ADD COLUMN current_question_id INTEGER",
            # v109: честный подсчёт пользователей (services/user_census.py)
            "ALTER TABLE users ADD COLUMN bot_status TEXT",       # ok | blocked | not_started | deactivated
            "ALTER TABLE users ADD COLUMN bot_checked_at TEXT",
            "ALTER TABLE users ADD COLUMN pm_started_at TEXT",    # первый раз что-то сделал в личке с ботом
            "CREATE INDEX IF NOT EXISTS idx_users_bot_status ON users(bot_status)",
        ):
            try:
                cur.execute(_sql)
            except Exception:
                pass

        # --- v110: к какому тесту и вопросу относится опрос Telegram (services/poll_routes.py).
        # Раньше это знала только память процесса: после перезапуска ответ в личке пропадал,
        # а в чате ответ, доставленный Telegram с опозданием, отбрасывался.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS poll_routes (
                poll_id TEXT PRIMARY KEY,
                kind TEXT NOT NULL,
                data TEXT NOT NULL,
                created_at TEXT
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_poll_routes_created ON poll_routes(created_at)")
        # v110: после теста в чате (после ТОП-20) прислать Excel со всеми участниками — включается у раздела
        try:
            cur.execute("ALTER TABLE test_categories ADD COLUMN chat_results_xlsx INTEGER DEFAULT 0")
        except Exception:
            pass

        # --- v111: доступ к тесту по каналу или по ссылке, вопросы картинками (services/channel_tests.py) ---
        cur.execute("""
            CREATE TABLE IF NOT EXISTS test_access (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                test_id INTEGER NOT NULL,
                kind TEXT NOT NULL DEFAULT 'channel',      -- channel | all
                channel_id INTEGER,
                channel_title TEXT DEFAULT '',
                fmt TEXT DEFAULT 'text',                   -- text | image
                period TEXT DEFAULT 'forever',             -- 1h | 24h | day | custom | forever
                start_at TEXT,                             -- UTC, NULL — сразу
                end_at TEXT,                               -- UTC, NULL — бессрочно
                attempts INTEGER DEFAULT 1,                -- 0 — без ограничений
                attempt_minutes INTEGER DEFAULT 0,         -- 0 — без ограничения времени
                mistakes TEXT DEFAULT 'allow',             -- allow | deny | timed | after_end
                mistakes_minutes INTEGER DEFAULT 0,
                status TEXT DEFAULT 'draft',               -- draft | active | closed
                code TEXT UNIQUE,
                post_chat_id INTEGER,
                post_message_id INTEGER,
                created_by INTEGER,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                closed_at TEXT
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_test_access_test ON test_access(test_id)")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS access_channels (
                chat_id INTEGER PRIMARY KEY,
                title TEXT DEFAULT '',
                username TEXT DEFAULT '',
                added_by INTEGER,
                added_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS test_access_extra (
                access_id INTEGER NOT NULL,
                tg_id INTEGER NOT NULL,
                extra INTEGER DEFAULT 0,
                PRIMARY KEY (access_id, tg_id)
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS bot_msg_cleanup (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                delete_at TEXT NOT NULL
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_bot_msg_cleanup_at ON bot_msg_cleanup(delete_at)")
        # v113: к какому доступу/тесту/попытке относится сообщение — для «🧹 Удалить у всех сейчас»
        for _sql in (
            "ALTER TABLE bot_msg_cleanup ADD COLUMN access_id INTEGER",
            "ALTER TABLE bot_msg_cleanup ADD COLUMN attempt_id INTEGER",
            "ALTER TABLE bot_msg_cleanup ADD COLUMN test_id INTEGER",
            "ALTER TABLE bot_msg_cleanup ADD COLUMN state TEXT DEFAULT 'wait'",      # wait | done | fail
            "ALTER TABLE bot_msg_cleanup ADD COLUMN tries INTEGER DEFAULT 0",
            "ALTER TABLE bot_msg_cleanup ADD COLUMN done_at TEXT",
            "ALTER TABLE bot_msg_cleanup ADD COLUMN note TEXT",
            "CREATE INDEX IF NOT EXISTS idx_bmc_state_at ON bot_msg_cleanup(state, delete_at)",
            "CREATE INDEX IF NOT EXISTS idx_bmc_access ON bot_msg_cleanup(access_id, state)",
            "CREATE INDEX IF NOT EXISTS idx_bmc_test ON bot_msg_cleanup(test_id, state)",
            "CREATE INDEX IF NOT EXISTS idx_bmc_attempt ON bot_msg_cleanup(attempt_id)",
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_bmc_msg ON bot_msg_cleanup(chat_id, message_id)",
        ):
            try:
                cur.execute(_sql)
            except Exception:
                pass
        cur.execute("""
            CREATE TABLE IF NOT EXISTS msg_purges (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                scope TEXT NOT NULL,                  -- access | test
                ref_id INTEGER NOT NULL,
                include_active INTEGER DEFAULT 0,
                requested_by INTEGER,
                requested_at TEXT,
                notify_chat INTEGER,
                total INTEGER DEFAULT 0,
                finished_at TEXT
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS group_quiz_mistakes (
                group_quiz_id INTEGER NOT NULL,
                tg_id INTEGER NOT NULL,
                used_at TEXT,
                PRIMARY KEY (group_quiz_id, tg_id)
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS group_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                test_id INTEGER NOT NULL,
                chat_id INTEGER NOT NULL,
                chat_title TEXT DEFAULT '',
                fmt TEXT DEFAULT 'text',
                tpq INTEGER,
                mistakes TEXT DEFAULT 'allow',
                start_at TEXT,
                status TEXT DEFAULT 'draft',          -- draft | planned | started | failed | cancelled
                group_quiz_id INTEGER,
                note TEXT,
                created_by INTEGER,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS test_access_final (
                access_id INTEGER PRIMARY KEY,
                saved_at TEXT,
                rows TEXT
            )
        """)
        for _sql in (
            "ALTER TABLE tests ADD COLUMN question_format TEXT DEFAULT 'text'",   # text | image
            "ALTER TABLE test_attempts ADD COLUMN access_id INTEGER",
            "ALTER TABLE test_attempts ADD COLUMN ct_deadline_at TEXT",
            "ALTER TABLE test_attempts ADD COLUMN end_reason TEXT",              # time | closed | left
            "CREATE INDEX IF NOT EXISTS idx_attempts_access ON test_attempts(access_id)",
            # v113: итог попытки по доступу хранится сразу — рейтинг одним запросом, без пересчёта
            "ALTER TABLE test_attempts ADD COLUMN finalized_at TEXT",
            "ALTER TABLE test_attempts ADD COLUMN result_sent_at TEXT",      # итог ученику доставлен
            "ALTER TABLE test_attempts ADD COLUMN result_msg_id INTEGER",    # сообщение с итогом (для правки)
            # v114: разбор ошибок — один раз; все картинки попытки удаляются в одно время (начало + 24 ч)
            "ALTER TABLE test_attempts ADD COLUMN mistakes_used_at TEXT",
            "ALTER TABLE test_attempts ADD COLUMN media_delete_at TEXT",
            # v114: тест в чате картинками, своё время на вопрос, разбор ошибок в личке
            "ALTER TABLE tests ADD COLUMN group_format TEXT DEFAULT 'text'",      # text | image
            "ALTER TABLE group_quizzes ADD COLUMN fmt TEXT",
            "ALTER TABLE group_quizzes ADD COLUMN tpq INTEGER",
            "ALTER TABLE group_quizzes ADD COLUMN mistakes TEXT DEFAULT 'allow'",  # allow | deny
            "ALTER TABLE group_quizzes ADD COLUMN media_delete_at TEXT",
            "ALTER TABLE group_quizzes ADD COLUMN run_id INTEGER",
            # v123: порядок вопросов и вариантов теста в чате — один на весь тест (по настройке теста)
            "ALTER TABLE group_quizzes ADD COLUMN question_order TEXT",
            "ALTER TABLE group_quizzes ADD COLUMN options_order TEXT",
            "ALTER TABLE bot_msg_cleanup ADD COLUMN group_quiz_id INTEGER",
            "CREATE INDEX IF NOT EXISTS idx_bmc_gq ON bot_msg_cleanup(group_quiz_id)",
            "ALTER TABLE test_attempts ADD COLUMN ct_score REAL",
            "ALTER TABLE test_attempts ADD COLUMN ct_max REAL",
            "ALTER TABLE test_attempts ADD COLUMN ct_seconds INTEGER",
            "ALTER TABLE test_attempts ADD COLUMN ct_net_seconds INTEGER",
            "CREATE INDEX IF NOT EXISTS idx_attempts_access_st ON test_attempts(access_id, status, user_id)",
        ):
            try:
                cur.execute(_sql)
            except Exception:
                pass

        # «Копия изменена» — триггеры: ловят любую правку (сайт, бот, импорт)
        # без правок в каждом обработчике. Создаются последними, после всех ALTER.
        try:
            _create_copy_triggers(cur)
            _create_lesson_category_triggers(cur)
            _create_reward_triggers(cur)
        except Exception as e:
            logger.error("триггеры отметки изменений копий: %s", e)

        logger.info("База данных инициализирована")
    _normalize_deadlines()
    _convert_legacy_copies()
    _unify_reward_groups()
    _reward_backfill()


# ===== Отметка «Копия изменена» =====
# Любая правка контента копии (предмета или урока) ставит copy_modified_at.
# Только настоящие поля контента: технические (порядок в каталоге, серийные
# номера вопросов, приватность тестов, служебные даты) и действия учеников
# сюда не попадают. UPDATE срабатывает, только если значение правда
# изменилось. Копия, созданная или переведённая только что, отметку не
# получает — её снимают в конце копирования.
_COPY_NOW = "strftime('%Y-%m-%dT%H:%M:%S','now')"
_COPY_TRIGGER_PREFIX = "trg_copymod_"
_COPY_SUBJECT_COLS = ("title", "description", "cover_url", "is_open", "is_private", "access_mode",
                      "status", "min_read_min", "require_sequential", "pass_percent",
                      "live_code_enabled", "quizlet_url", "premium_ignored", "own_price",
                      "unit_sale_enabled", "unit_price_stars", "rewards_enabled", "reward_pay_prior",
                      "own_price_stars", "own_access_days", "own_benefits")
_COPY_LESSON_COLS = ("title", "description", "content_html", "test_id", "sort_order", "status",
                     "is_zachet", "zachet_per_attempt", "zachet_topic_threshold",
                     "zachet_pass_percent", "quizlet_url", "free_override", "is_paid", "price_stars",
                     "video_url", "youtube_id", "video_file_id", "video_file_unique",
                     "workbook_path", "workbook_name", "workbook_size", "section_id")
_COPY_TEST_COLS = ("title", "description", "is_paid", "price", "price_stars", "attempts_limit",
                   "first_attempt_only", "deadline", "shuffle_questions", "shuffle_options",
                   "show_correct", "show_explanation", "show_results", "time_per_question",
                   "allow_retry_wrong", "display_mode", "required_subscription",
                   "required_channel", "allow_in_group", "allow_duel", "allow_daily",
                   "allow_tournament", "status")
_COPY_QUESTION_COLS = ("test_id", "text", "explanation", "score", "topic", "difficulty",
                       "order_num", "photo_file_id", "web_image_path", "image_file_id",
                       "accepted_answers")
_COPY_MODE_COLS = ("flashcards_enabled", "learning_enabled", "fc_price_1", "fc_price_10",
                   "fc_price_redo", "ln_price_1", "ln_price_10", "ln_price_redo", "is_free")


def _copy_stamp_subject(expr: str) -> str:
    return (f"UPDATE subjects SET copy_modified_at={_COPY_NOW} "
            f"WHERE id=({expr}) AND copied_from_subject_id IS NOT NULL;")


def _copy_stamp_section(expr: str) -> str:
    return _copy_stamp_subject(f"SELECT subject_id FROM sections WHERE id=({expr})")


def _copy_stamp_lesson(expr: str) -> str:
    return (f"UPDATE lessons SET copy_modified_at={_COPY_NOW} "
            f"WHERE id=({expr}) AND copied_from_lesson_id IS NOT NULL;"
            + _copy_stamp_subject("SELECT s.subject_id FROM lessons l JOIN sections s "
                                  f"ON s.id=l.section_id WHERE l.id=({expr})"))


def _copy_stamp_test(expr: str) -> str:
    return (f"UPDATE lessons SET copy_modified_at={_COPY_NOW} "
            f"WHERE test_id=({expr}) AND copied_from_lesson_id IS NOT NULL;"
            f"UPDATE subjects SET copy_modified_at={_COPY_NOW} WHERE copied_from_subject_id IS NOT NULL "
            f"AND id IN (SELECT s.subject_id FROM lessons l JOIN sections s ON s.id=l.section_id "
            f"WHERE l.test_id=({expr}));")


def _create_reward_triggers(cur) -> None:
    """Триггеры учёта наград (v74), пересоздаются при каждом запуске:
    • trg_rw_lesson_opened — когда админ ОТКРЫЛ закрытый урок: правило
      «нет доступного задания — нет штрафа» считает урок доступным с этого момента;
    • trg_rw_ta_first_i / _u — первая или повторная попытка теста
      (test_attempts.is_first_attempt: 1 — первое выполнение, 0 — повтор,
      пустая попытка без ответов или повтор ошибок)."""
    def cols(table):
        try:
            rows = cur.execute(f"PRAGMA table_info({table})").fetchall()
        except Exception:
            return set()
        return {(r[1] if isinstance(r, tuple) else r["name"]) for r in rows}

    for name in ("trg_rw_lesson_opened", "trg_rw_ta_first_i", "trg_rw_ta_first_u"):
        cur.execute(f"DROP TRIGGER IF EXISTS {name}")
    if "opened_at" in cols("lessons"):
        cur.execute("CREATE TRIGGER trg_rw_lesson_opened AFTER UPDATE OF status ON lessons "
                    "WHEN NEW.status='open' AND COALESCE(OLD.status,'')<>'open' "
                    "BEGIN UPDATE lessons SET opened_at=strftime('%Y-%m-%d %H:%M:%S','now') "
                    "WHERE id=NEW.id; END")
    tc = cols("test_attempts")
    if "is_first_attempt" in tc:
        pub_new = "OR COALESCE(NEW.publication_id,0)<>0 " if "publication_id" in tc else ""
        pub_old = "AND COALESCE(t.publication_id,0)=0 " if "publication_id" in tc else ""
        expr = ("CASE WHEN COALESCE(NEW.attempt_num,1)=999 " + pub_new +
                "OR (COALESCE(NEW.correct_answers,0)+COALESCE(NEW.wrong_answers,0))=0 THEN 0 "
                "WHEN EXISTS (SELECT 1 FROM test_attempts t WHERE t.user_id=NEW.user_id "
                "AND t.test_id=NEW.test_id AND t.id<NEW.id AND t.status='finished' "
                "AND COALESCE(t.attempt_num,1)<>999 " + pub_old +
                "AND (COALESCE(t.correct_answers,0)+COALESCE(t.wrong_answers,0))>0) THEN 0 ELSE 1 END")
        cur.execute(f"CREATE TRIGGER trg_rw_ta_first_i AFTER INSERT ON test_attempts "
                    f"WHEN NEW.status='finished' BEGIN UPDATE test_attempts SET is_first_attempt={expr} "
                    f"WHERE id=NEW.id; END")
        # и при смене ответов уже завершённой попытки — порядок записи в коде теста не важен
        cur.execute(f"CREATE TRIGGER trg_rw_ta_first_u AFTER UPDATE OF status, correct_answers, "
                    f"wrong_answers ON test_attempts WHEN NEW.status='finished' "
                    f"BEGIN UPDATE test_attempts SET is_first_attempt={expr} WHERE id=NEW.id; END")


def _reward_backfill() -> None:
    """Учёт наград v74: первые/повторные попытки, открытия конспектов,
    баланс до/после у старых операций (services/reward_service.backfill_v74)."""
    try:
        from services import reward_service
        reward_service.backfill_v74()
    except ImportError:
        logger.error("services/reward_service.py нет на сервере — замените папку проекта целиком.")
    except Exception:
        logger.exception("учёт наград v74")


def _create_lesson_category_triggers(cur) -> None:
    """v118: тест, прикреплённый к уроку на сайте, сам попадает в раздел бота его предмета
    (subjects.bot_category_id), а не в «📭 Без раздела». Уже разложенный тест не трогаем."""
    pick = ("(SELECT s.bot_category_id FROM sections sec JOIN subjects s ON s.id=sec.subject_id "
            "JOIN test_categories c ON c.id=s.bot_category_id WHERE sec.id=NEW.section_id)")
    for name, event in (("trg_lesson_test_cat_ins", "AFTER INSERT ON lessons"),
                        ("trg_lesson_test_cat_upd", "AFTER UPDATE OF test_id ON lessons")):
        cur.execute(f"DROP TRIGGER IF EXISTS {name}")
        cur.execute(f"CREATE TRIGGER {name} {event} WHEN NEW.test_id IS NOT NULL BEGIN "
                    f"UPDATE tests SET category_id={pick} WHERE id=NEW.test_id AND category_id IS NULL "
                    f"AND {pick} IS NOT NULL; END")


def _create_copy_triggers(cur) -> None:
    """Пересоздать триггеры (DROP + CREATE): восстановленный бэкап мог
    принести свою, более старую версию. Колонки проверяются по схеме —
    триггер со ссылкой на несуществующую колонку сломал бы любую запись."""
    def cols(table):
        try:
            rows = cur.execute(f"PRAGMA table_info({table})").fetchall()
        except Exception:
            return set()
        return {(r[1] if isinstance(r, tuple) else r["name"]) for r in rows}

    for r in cur.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND name LIKE ?",
                         (_COPY_TRIGGER_PREFIX + "%",)).fetchall():
        cur.execute(f"DROP TRIGGER IF EXISTS {r[0] if isinstance(r, tuple) else r['name']}")
    if not ({"copied_from_subject_id", "copy_modified_at"} <= cols("subjects")
            and {"copied_from_lesson_id", "copy_modified_at"} <= cols("lessons")):
        return

    specs = []

    def add(name, table, event, body, when=None, of=None):
        if not cols(table):
            return
        of_sql = f" OF {', '.join(of)}" if of else ""
        when_sql = f" WHEN {when}" if when else ""
        specs.append(f"CREATE TRIGGER {_COPY_TRIGGER_PREFIX}{name} AFTER {event}{of_sql} "
                     f"ON {table}{when_sql} BEGIN {body} END")

    def add_update(name, table, wanted, body, guards=None, extra_when=None):
        use = [c for c in wanted if c in cols(table)]
        if not use:
            return
        cond = " OR ".join((guards or {}).get(c, f"OLD.{c} IS NOT NEW.{c}") for c in use)
        add(name, table, "UPDATE", body, f"({cond})" + (f" AND {extra_when}" if extra_when else ""), use)

    add_update("subj_u", "subjects", _COPY_SUBJECT_COLS,
               f"UPDATE subjects SET copy_modified_at={_COPY_NOW} WHERE id=NEW.id;",
               guards={"access_mode": "(OLD.access_mode IS NOT NEW.access_mode "
                                      "AND COALESCE(OLD.access_mode,'')<>'')"},
               extra_when="NEW.copied_from_subject_id IS NOT NULL")
    add("sec_i", "sections", "INSERT", _copy_stamp_subject("NEW.subject_id"))
    add("sec_d", "sections", "DELETE", _copy_stamp_subject("OLD.subject_id"))
    add_update("sec_u", "sections", ("title", "sort_order", "price_stars", "sale_enabled", "subject_id"),
               _copy_stamp_subject("NEW.subject_id") + _copy_stamp_subject("OLD.subject_id"))
    add("les_i", "lessons", "INSERT", _copy_stamp_section("NEW.section_id"))
    add("les_d", "lessons", "DELETE", _copy_stamp_section("OLD.section_id"))
    add_update("les_u", "lessons", [c for c in _COPY_LESSON_COLS if c not in ("sort_order", "section_id")],
               f"UPDATE lessons SET copy_modified_at={_COPY_NOW} WHERE id=NEW.id "
               f"AND copied_from_lesson_id IS NOT NULL;"
               + _copy_stamp_section("NEW.section_id") + _copy_stamp_section("OLD.section_id"))
    # Порядок и раздел урока — изменение предмета, а не самого урока: при
    # перестановке номера переписываются у всех уроков раздела
    add_update("les_ord", "lessons", ("sort_order", "section_id"),
               _copy_stamp_section("NEW.section_id") + _copy_stamp_section("OLD.section_id"))
    add("img_i", "lesson_images", "INSERT", _copy_stamp_lesson("NEW.lesson_id"))
    add("img_d", "lesson_images", "DELETE", _copy_stamp_lesson("OLD.lesson_id"))
    add_update("img_u", "lesson_images",
               ("lesson_id", "image_path", "sort_order", "file_id", "storage", "as_document", "file_name"),
               _copy_stamp_lesson("NEW.lesson_id") + _copy_stamp_lesson("OLD.lesson_id"),
               guards={"storage": "(OLD.storage IS NOT NEW.storage AND COALESCE(OLD.storage,'')<>'')"})
    add("zq_i", "zachet_questions", "INSERT", _copy_stamp_lesson("NEW.lesson_id"))
    add("zq_d", "zachet_questions", "DELETE", _copy_stamp_lesson("OLD.lesson_id"))
    add_update("zq_u", "zachet_questions", ("lesson_id", "topic", "question", "answer", "order_num"),
               _copy_stamp_lesson("NEW.lesson_id") + _copy_stamp_lesson("OLD.lesson_id"))
    add_update("test_u", "tests", _COPY_TEST_COLS, _copy_stamp_test("NEW.id"))
    add("test_d", "tests", "DELETE", _copy_stamp_test("OLD.id"))
    add("q_i", "questions", "INSERT", _copy_stamp_test("NEW.test_id"))
    add("q_d", "questions", "DELETE", _copy_stamp_test("OLD.test_id"))
    add_update("q_u", "questions", _COPY_QUESTION_COLS,
               _copy_stamp_test("NEW.test_id") + _copy_stamp_test("OLD.test_id"))
    add("opt_i", "question_options", "INSERT",
        _copy_stamp_test("SELECT test_id FROM questions WHERE id=NEW.question_id"))
    add("opt_d", "question_options", "DELETE",
        _copy_stamp_test("SELECT test_id FROM questions WHERE id=OLD.question_id"))
    add_update("opt_u", "question_options", ("question_id", "text", "is_correct", "order_num"),
               _copy_stamp_test("SELECT test_id FROM questions WHERE id=NEW.question_id")
               + _copy_stamp_test("SELECT test_id FROM questions WHERE id=OLD.question_id"))
    add_update("mode_u", "test_modes", _COPY_MODE_COLS, _copy_stamp_test("NEW.test_id"))
    _rp_body = (_copy_stamp_subject("NEW.subject_id")
                + f"UPDATE lessons SET copy_modified_at={_COPY_NOW} WHERE id=NEW.lesson_id "
                  f"AND copied_from_lesson_id IS NOT NULL;")
    add_update("rp_u", "reward_prices", ("price", "required"), _rp_body)
    add("rp_i", "reward_prices", "INSERT", _rp_body, when="NEW.price<>0 OR NEW.required<>1")
    if "subject_id" in cols("required_channels"):
        add("rc_i", "required_channels", "INSERT", _copy_stamp_subject("NEW.subject_id"),
            when="NEW.subject_id IS NOT NULL")
        add("rc_d", "required_channels", "DELETE", _copy_stamp_subject("OLD.subject_id"),
            when="OLD.subject_id IS NOT NULL")
        add_update("rc_u", "required_channels", ("channel_username", "title", "is_active", "subject_id"),
                   _copy_stamp_subject("NEW.subject_id") + _copy_stamp_subject("OLD.subject_id"),
                   extra_when="(NEW.subject_id IS NOT NULL OR OLD.subject_id IS NOT NULL)")
    for sql in specs:
        cur.execute(sql)


def _unify_reward_groups() -> None:
    """Предмет и его копии — одна программа: цены, настройки и счета учеников
    сводятся к корню (services/reward_service.unify_ledgers). Идемпотентно."""
    try:
        from services import reward_service
        reward_service.unify_ledgers()
    except ImportError:
        logger.error("services/reward_service.py нет на сервере — замените папку проекта целиком.")
    except Exception:
        logger.exception("объединение счетов программ")


def _convert_legacy_copies() -> None:
    """Старые копии-ярлыки → независимые копии с сохранением прогресса
    учеников (services/copy_convert.py). Срабатывает, пока в базе есть
    ярлыки: при первом запуске v69 и после восстановления старого бэкапа."""
    try:
        left = fetchone("SELECT (SELECT COUNT(*) FROM subjects WHERE original_id IS NOT NULL)"
                        " + (SELECT COUNT(*) FROM sections WHERE original_id IS NOT NULL)"
                        " + (SELECT COUNT(*) FROM lessons WHERE original_id IS NOT NULL) AS c")
        if not left or not left["c"]:
            return
    except Exception:
        return
    try:
        from services import copy_convert
    except ImportError:
        logger.error("services/copy_convert.py нет на сервере — старые копии не переведены. "
                     "Замените папку проекта целиком.")
        return
    try:
        logger.info("Копии-ярлыки переведены в независимые: %s", copy_convert.convert_all())
    except Exception:
        logger.exception("перевод копий-ярлыков в независимые")


# Сроки доступа храним в одном формате (naive UTC «ГГГГ-ММ-ДДTЧЧ:ММ:СС»).
# Разные части бота годами писали их по-разному — с часовым поясом, с
# микросекундами, без них, — и проверки расходились: где-то доступ считался
# живым, где-то истёкшим, где-то всё падало. При каждом запуске приводим к
# одному виду всё, что уже лежит в базе. Повторный запуск ничего не меняет.
_DEADLINE_COLUMNS = (
    ("premium_users", "expires_at"),
    ("private_test_access", "expires_at"),
    ("subject_access", "expires_at"),
    ("premium_grants", "expires_at"),
)


def _normalize_deadlines() -> int:
    try:
        from utils import parse_utc_naive, to_utc_iso
    except ImportError:
        logger.error("utils.py на сервере старее database.py — сроки доступа "
                     "не проверены. Замените папку проекта целиком.")
        return 0
    fixed = 0
    for table, col in _DEADLINE_COLUMNS:
        try:
            rows = fetchall(f"SELECT id, {col} AS v FROM {table} "
                            f"WHERE {col} IS NOT NULL AND TRIM({col}) <> ''")
        except Exception:
            continue                       # таблицы ещё нет — нечего чинить
        for r in rows:
            raw = r["v"]
            dt = parse_utc_naive(raw)
            if dt is None:
                logger.warning("Нечитаемый срок доступа: %s.id=%s %s=%r — доступ "
                               "считается истёкшим", table, r["id"], col, raw)
                continue
            canon = to_utc_iso(dt)
            if canon != raw:
                execute(f"UPDATE {table} SET {col}=? WHERE id=?", (canon, r["id"]))
                fixed += 1
    if fixed:
        logger.info("Сроки доступа приведены к одному формату: %d записей", fixed)
    return fixed
