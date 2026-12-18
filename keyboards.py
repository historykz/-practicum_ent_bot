"""
InlineKeyboard - все клавиатуры бота.
"""
from typing import Optional

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder

from locales import t


# ---------- Базовые ----------

def language_kb() -> InlineKeyboardMarkup:
    """Выбор языка при первом старте/смене."""
    kb = InlineKeyboardBuilder()
    kb.button(text="🇰🇿 Қазақша", callback_data="setlang:kz")
    kb.button(text="🇷🇺 Русский", callback_data="setlang:ru")
    kb.adjust(2)
    return kb.as_markup()


def main_menu_kb(lang: str, is_admin: bool = False) -> InlineKeyboardMarkup:
    """Главное меню пользователя. Кнопки настраивает владелец (services/main_menu.py);
    если настройки недоступны, меню собирается по-старому."""
    try:
        from services import main_menu as _mm
        return _mm.keyboard(lang, is_admin)
    except Exception as e:
        import logging
        logging.getLogger(__name__).warning("главное меню из настроек: %s", e)
    return _default_main_menu_kb(lang, is_admin)


def _default_main_menu_kb(lang: str, is_admin: bool = False) -> InlineKeyboardMarkup:
    """Прежнее меню — запасной вариант."""
    kb = InlineKeyboardBuilder()
    # 🔥 Заметные кнопки — каждая на всю ширину, вверху
    kb.row(InlineKeyboardButton(
        text="📚✨ ПРОЙТИ ТЕСТЫ ✨📚", callback_data="m:tests"))
    kb.row(InlineKeyboardButton(
        text="📖🔥 КОНСПЕКТЫ ЕНТ 🔥📖", callback_data="m:conspects"))
    kb.row(InlineKeyboardButton(
        text="💎🔥 ПРЕМИУМ-ПОДПИСКА 🔥💎", callback_data="buy:premium"))
    # Остальные — по 2 в ряд
    kb.row(
        InlineKeyboardButton(text=t("btn_duel", lang), callback_data="m:duel"),
        InlineKeyboardButton(text=t("btn_profile", lang), callback_data="m:profile"))
    kb.row(
        InlineKeyboardButton(text="🎁 Пригласить друзей", callback_data="m:referral"),
        InlineKeyboardButton(text=t("btn_support", lang), callback_data="m:support"))
    kb.row(InlineKeyboardButton(text=t("btn_help", lang), callback_data="m:help"))
    if is_admin:
        kb.row(InlineKeyboardButton(text="🛠 Admin", callback_data="m:admin"))
    return kb.as_markup()


def back_kb(lang: str, callback: str = "m:menu") -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text=t("btn_back", lang), callback_data=callback)
    return kb.as_markup()


def yes_no_kb(prefix: str, lang: str) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text=t("yes", lang), callback_data=f"{prefix}:1")
    kb.button(text=t("no", lang), callback_data=f"{prefix}:0")
    kb.adjust(2)
    return kb.as_markup()


def cancel_kb(lang: str, callback: str = "cancel") -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text=t("btn_cancel", lang), callback_data=callback)
    return kb.as_markup()


# ---------- Профиль ----------

def profile_kb(lang: str, show_guide: bool = False) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text=t("btn_change_lang", lang), callback_data="profile:lang")
    kb.button(
        text=("🛒 Менің сатып алуларым" if lang == "kz" else "🛒 Мои покупки"),
        callback_data="profile:purchases")
    kb.button(
        text=("📊 Менің нәтижелерім" if lang == "kz" else "📊 Мои результаты"),
        callback_data="myresults")
    kb.button(
        text=("🎓 Бейіндік пәндерді ауыстыру" if lang == "kz"
              else "🎓 Сменить профильные предметы"),
        callback_data="m:change_subjects")
    # Инструкция — для пользователей с Premium: в ней разбираются уроки, ДЗ и
    # материалы, доступные по подписке. Пересмотреть можно в любой момент —
    # админ мог обновить видео
    if show_guide:
        kb.button(
            text=("🎥 Платформаны қалай пайдалану" if lang == "kz"
                  else "🎥 Как пользоваться платформой"),
            callback_data="onb:again")
    kb.button(text=t("btn_back", lang), callback_data="m:menu")
    kb.adjust(1)
    return kb.as_markup()


# ---------- Каталог тестов / заметок ----------

def tests_list_kb(tests: list[dict], lang: str, page: int = 0,
                  per_page: int = 8) -> InlineKeyboardMarkup:
    """Список тестов с пагинацией."""
    kb = InlineKeyboardBuilder()
    start = page * per_page
    chunk = tests[start:start + per_page]
    for tst in chunk:
        label = f"{tst['title']} ({tst['language'].upper()})"
        kb.button(text=label, callback_data=f"test:{tst['id']}")
    nav: list[InlineKeyboardButton] = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="◀️", callback_data=f"tests_page:{page-1}"))
    if start + per_page < len(tests):
        nav.append(InlineKeyboardButton(text="▶️", callback_data=f"tests_page:{page+1}"))
    kb.adjust(1)
    if nav:
        kb.row(*nav)
    kb.row(InlineKeyboardButton(text=t("btn_back", lang), callback_data="m:menu"))
    return kb.as_markup()


def test_card_kb(test_id: int, lang: str, allow_group: bool = True,
                 has_access: bool = True) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    if has_access:
        kb.button(text=t("btn_start_test", lang), callback_data=f"run:{test_id}")
        # Режимы Карточки/Заучивание (только в личке, проверки внутри)
        try:
            from services import modes_service as _ms
            if _ms.is_mode_enabled(test_id, 'flashcards'):
                kb.button(text="🃏 Карточки", callback_data=f"mode:fc:{test_id}")
            if _ms.is_mode_enabled(test_id, 'learning'):
                kb.button(text="🧠 Заучивание", callback_data=f"mode:ln:{test_id}")
        except Exception:
            pass
    if allow_group:
        kb.button(text=t("btn_start_in_group", lang),
                  callback_data=f"share_group:{test_id}")
    kb.button(text=t("btn_share_test", lang), callback_data=f"share:{test_id}")
    kb.button(text=t("btn_back", lang), callback_data="m:tests")
    kb.adjust(1)
    return kb.as_markup()


def paid_test_kb(test_id: int, lang: str, manager: str,
                  price_stars: int = 0,
                  section_offer: dict = None) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    if price_stars and price_stars > 0:
        kb.button(text=f"⭐️ Купить этот тест — {price_stars} ⭐️",
                  callback_data=f"buy:test:{test_id}")
        kb.button(text=f"🎁 Купить другу — {price_stars} ⭐️",
                  callback_data=f"buy:gift:{test_id}")
    if section_offer:
        kb.button(
            text=(f"⭐️ Весь раздел {section_offer['name']} "
                  f"({section_offer['tests_count']} тестов) — "
                  f"{section_offer['price']} ⭐️ (−20%)"),
            callback_data=f"buy:cat:{section_offer['category_id']}")
    kb.button(text=t("btn_write_manager", lang), url=f"https://t.me/{manager}")
    kb.button(text=t("btn_check_access", lang), callback_data=f"checkacc:{test_id}")
    kb.button(text=t("btn_back", lang), callback_data="m:tests")
    kb.adjust(1)
    return kb.as_markup()


def paid_note_kb(note_id: int, lang: str, manager: str, is_premium: bool = False) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    if is_premium:
        kb.button(text=t("btn_buy_premium", lang), url=f"https://t.me/{manager}")
    kb.button(text=t("btn_write_manager", lang), url=f"https://t.me/{manager}")
    kb.button(text=t("btn_check_access", lang), callback_data=f"checknote:{note_id}")
    kb.button(text=t("btn_back", lang), callback_data="m:notes")
    kb.adjust(1)
    return kb.as_markup()


# ---------- Подписка на канал ----------

def subscription_kb(channel: str, lang: str, action_callback: str) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    # Канал может быть с @ или без
    ch = channel.lstrip("@")
    kb.button(text=t("btn_subscribe", lang), url=f"https://t.me/{ch}")
    kb.button(text=t("btn_check_sub", lang), callback_data=action_callback)
    kb.adjust(1)
    return kb.as_markup()


# ---------- Вопрос с вариантами ----------

def question_controls_kb(attempt_id: int, question_id: int, lang: str,
                         allow_pause: bool = True) -> InlineKeyboardMarkup:
    """Управление тестом над родным опросом: пауза, апелляция, стоп.

    Варианты ответа здесь не выбираются — для этого сам Telegram Poll.
    v112: в тесте по доступу (канал/ссылка) паузы нет — только апелляция и стоп,
    чтобы нельзя было остановить время и искать ответы.
    """
    kb = InlineKeyboardBuilder()
    if allow_pause:
        kb.button(text=t("btn_pause_test", lang), callback_data=f"tpz:{attempt_id}")
    kb.button(text=t("btn_appeal", lang), callback_data=f"tap:{attempt_id}:{question_id}")
    kb.button(text=t("btn_stop_test", lang), callback_data=f"abort:{attempt_id}")
    kb.adjust(2, 1) if allow_pause else kb.adjust(2)
    return kb.as_markup()


def group_options_kb(group_quiz_id: int, question_id: int,
                     options: list[dict]) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for i, opt in enumerate(options):
        kb.button(
            text=f"{chr(ord('A') + i)}) {opt['text'][:60]}",
            callback_data=f"gans:{group_quiz_id}:{question_id}:{opt['id']}",
        )
    kb.adjust(1)
    return kb.as_markup()


def duel_options_kb(duel_id: int, question_id: int, options: list[dict]) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for i, opt in enumerate(options):
        kb.button(
            text=f"{chr(ord('A') + i)}) {opt['text'][:60]}",
            callback_data=f"duelans:{duel_id}:{question_id}:{opt['id']}",
        )
    kb.adjust(1)
    return kb.as_markup()


# ---------- Пауза ----------

def pause_personal_kb(attempt_id: int, lang: str) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text=t("btn_continue_test", lang), callback_data=f"resume:{attempt_id}")
    kb.button(text=t("btn_finish_test", lang), callback_data=f"abort:{attempt_id}")
    kb.adjust(1)
    return kb.as_markup()


def pause_group_kb(group_quiz_id: int, lang: str) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text=t("btn_continue_quiz", lang), callback_data=f"gresume:{group_quiz_id}")
    kb.button(text=t("btn_finish_quiz", lang), callback_data=f"gabort:{group_quiz_id}")
    kb.adjust(1)
    return kb.as_markup()


# ---------- Группа: набор участников ----------

def group_join_kb(group_quiz_id: int, lang: str) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text=t("btn_join_quiz", lang), callback_data=f"gjoin:{group_quiz_id}")
    kb.button(text=t("btn_start_quiz_now", lang), callback_data=f"gstart:{group_quiz_id}")
    kb.adjust(1)
    return kb.as_markup()


# ---------- Daily ----------

def daily_kb(lang: str) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text=t("btn_start_daily", lang), callback_data="daily:start")
    kb.button(text=t("btn_daily_streak", lang), callback_data="daily:streak")
    kb.button(text=t("btn_daily_rating", lang), callback_data="daily:rating")
    kb.button(text=t("btn_back", lang), callback_data="m:menu")
    kb.adjust(1)
    return kb.as_markup()


# ---------- Дуэль ----------

def duel_menu_kb(lang: str) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text=t("btn_duel_fast", lang), callback_data="duel:fast")
    kb.button(text=t("btn_duel_subject", lang), callback_data="duel:subject")
    kb.button(
        text=("🔗 Досқа сілтеме жіберу" if lang == "kz"
              else "🔗 Пригласить на дуэль"),
        callback_data="duel:invite")
    kb.button(text=t("btn_duel_history", lang), callback_data="duel:history")
    kb.button(text=t("btn_back", lang), callback_data="m:menu")
    kb.adjust(1)
    return kb.as_markup()


def duel_cancel_kb(lang: str) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text=t("btn_cancel", lang), callback_data="duel:cancel")
    return kb.as_markup()


# ---------- Рейтинг ----------

def rating_menu_kb(lang: str) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text=t("btn_rating_overall", lang), callback_data="rating:overall")
    kb.button(text=t("btn_rating_week", lang), callback_data="rating:week")
    kb.button(text=t("btn_back", lang), callback_data="m:menu")
    kb.adjust(1)
    return kb.as_markup()


# ---------- Заметки ----------

def notes_list_kb(notes: list[dict], lang: str, page: int = 0,
                  per_page: int = 8) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    start = page * per_page
    chunk = notes[start:start + per_page]
    for n in chunk:
        kb.button(text=n["title"], callback_data=f"note:{n['id']}")
    nav: list[InlineKeyboardButton] = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="◀️", callback_data=f"notes_page:{page-1}"))
    if start + per_page < len(notes):
        nav.append(InlineKeyboardButton(text="▶️", callback_data=f"notes_page:{page+1}"))
    kb.adjust(1)
    if nav:
        kb.row(*nav)
    kb.row(InlineKeyboardButton(text=t("btn_back", lang), callback_data="m:menu"))
    return kb.as_markup()


def note_card_kb(note_id: int, lang: str, has_homework: bool,
                 has_access: bool) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    if has_access:
        kb.button(text=t("btn_read_note", lang), callback_data=f"noteread:{note_id}:0")
    if has_homework:
        kb.button(text=t("btn_start_hw", lang), callback_data=f"hw:{note_id}")
    kb.button(text=t("btn_back", lang), callback_data="m:notes")
    kb.adjust(1)
    return kb.as_markup()


def note_page_kb(note_id: int, page_idx: int, total_pages: int,
                 lang: str) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    nav: list[InlineKeyboardButton] = []
    if page_idx > 0:
        nav.append(InlineKeyboardButton(
            text=t("btn_prev_page", lang),
            callback_data=f"noteread:{note_id}:{page_idx-1}",
        ))
    if page_idx + 1 < total_pages:
        nav.append(InlineKeyboardButton(
            text=t("btn_next_page", lang),
            callback_data=f"noteread:{note_id}:{page_idx+1}",
        ))
    if nav:
        kb.row(*nav)
    kb.row(InlineKeyboardButton(text=t("btn_back", lang),
                                callback_data=f"note:{note_id}"))
    return kb.as_markup()


# ---------- Языки для админа ----------

def admin_lang_kb(prefix: str = "newtest_lang") -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="🇰🇿 Қазақша", callback_data=f"{prefix}:kz")
    kb.button(text="🇷🇺 Русский", callback_data=f"{prefix}:ru")
    kb.adjust(2)
    return kb.as_markup()


def test_type_kb() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for code, name in [
        ("regular", "Обычный тест"),
        ("mock", "Пробник"),
        ("quiz", "Викторина"),
        ("daily", "Daily"),
        ("duel", "Дуэльный"),
        ("tournament", "Турнирный"),
        ("adaptive", "Адаптивный"),
    ]:
        kb.button(text=name, callback_data=f"newtest_type:{code}")
    kb.adjust(1)
    return kb.as_markup()


# ---------- Админ-меню ----------

def admin_menu_kb(lang: str, tg_id: int = None) -> InlineKeyboardMarkup:
    # Уровень доступа: 3 = владелец (всё), 2 = тесты + импорт txt, 1 = только тесты
    import utils
    level = utils.admin_level(tg_id) if tg_id else 3

    kb = InlineKeyboardBuilder()
    # Базовое — доступно всем админам
    kb.button(text=t("btn_admin_create_test", lang), callback_data="adm:create_test")
    kb.button(text=t("btn_admin_my_tests", lang), callback_data="adm:my_tests")

    if level >= 2:
        # Расширенный: импорт тестов текстом/файлом
        kb.button(text=t("btn_admin_import_text", lang), callback_data="adm:import_text")
        kb.button(text="📥 Импорт QuizPoll", callback_data="adm:import_poll")

    if level >= 3:
        # Полный доступ — только владелец
        kb.button(text="📥 Импорт из файла", callback_data="adm:import_file")
        kb.button(text="📅 Авто-публикация", callback_data="adm:autopub")
        kb.button(text="⚠️ Апелляции", callback_data="adm:appeals")
        kb.button(text="📂 Разделы", callback_data="adm:categories")
        kb.button(text="📦 Импорт / экспорт тестов", callback_data="bk:home")
        kb.button(text="🎯 Контроль обучения", callback_data="adm:study")
        kb.button(text="📣 Рассылка всем", callback_data="adm:broadcast")
        kb.button(text="📊 Статистика", callback_data="adm:stats")
        kb.button(text="📟 Нагрузка и память", callback_data="ld:show:0")   # v122: тревоги «Бот под нагрузкой»
        kb.button(text="📖 Конспекты уроков", callback_data="na:home")
        kb.button(text="📕 Конспекты ЕНТ (продажа)", callback_data="adm:conspects")
        kb.button(text="📚 Тексты и автонапоминания", callback_data="adm:notes_msgs")
        kb.button(text="💾 Резервная копия", callback_data="adm:backup")
        kb.button(text="♻️ Восстановить бэкап", callback_data="adm:restore")
        kb.button(text="🖼 Генератор формул", callback_data="adm:formulas")
        kb.button(text="🔧 Режим обслуживания", callback_data="adm:maintenance")
        kb.button(text=t("btn_admin_premium", lang), callback_data="adm:premium")
        kb.button(text=t("btn_admin_block", lang), callback_data="adm:block")
        kb.button(text=t("btn_admin_channels", lang), callback_data="adm:channels")
        kb.button(text="🔐 Подписка в группах", callback_data="sg:menu")
        kb.button(text=t("btn_admin_export", lang), callback_data="adm:export")
        kb.button(text="🛠 Управление админами", callback_data="adm:admins")
        kb.button(text="🗑 Корзина", callback_data="adm:trash")
        kb.button(text="📢 Анонсы и автотесты", callback_data="ann:menu")
        kb.button(text="👤 Аккаунты", callback_data="acc:menu")
        kb.button(text="🏠 Главное меню бота", callback_data="mmadm:menu")
        kb.button(text="🛒 Витрина", callback_data="stm:home")
        kb.button(text="🎨 Фон сайта", callback_data="sbg:home")
        kb.button(text="🎨 Цвета кнопок", callback_data="btc:home")

    kb.button(text=t("btn_back", lang), callback_data="m:menu")
    kb.adjust(2)
    return kb.as_markup()


def admin_tests_list_kb(tests: list[dict], lang: str) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for tst in tests[:30]:
        kb.button(text=f"{tst['id']}. {tst['title']}",
                  callback_data=f"admtest:{tst['id']}")
    kb.button(text=t("btn_back", lang), callback_data="m:admin")
    kb.adjust(1)
    return kb.as_markup()


def shuffle_choice_kb(prefix: str) -> InlineKeyboardMarkup:
    """v123: мастер создания теста — «🔀 Вразброс» / «🔢 По порядку»."""
    kb = InlineKeyboardBuilder()
    kb.button(text="🔀 Вразброс", callback_data=f"{prefix}:1")
    kb.button(text="🔢 По порядку", callback_data=f"{prefix}:0")
    kb.button(text="❌ Отмена", callback_data="cancel")
    kb.adjust(2, 1)
    return kb.as_markup()


def admin_test_actions_kb(test_id: int, lang: str, is_private: bool = False,
                          hide_author: bool = False) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="✏️ Редактировать вопросы", callback_data=f"qe:list:{test_id}")
    kb.button(text="📝 Изменить название", callback_data=f"admedit_title:{test_id}")
    kb.button(text="⏱ Изменить таймер", callback_data=f"admedit_timer:{test_id}")
    # v123: порядок вопросов и вариантов — в личке, в чатах, на сайте и в приложении
    try:
        import database as _db0
        _sh = _db0.fetchone("SELECT shuffle_questions, shuffle_options FROM tests WHERE id=?", (test_id,)) or {}
    except Exception:
        _sh = {}
    kb.button(text=("🔀 Вопросы: вразброс" if _sh.get("shuffle_questions") else "🔢 Вопросы: по порядку"),
              callback_data=f"shuf:q:{test_id}")
    kb.button(text=("🔀 Варианты ответа: вразброс" if _sh.get("shuffle_options") else "🔢 Варианты ответа: по порядку"),
              callback_data=f"shuf:o:{test_id}")
    kb.button(text="📝 Импорт текстом", callback_data=f"admimport_text:{test_id}")
    kb.button(text="📥 Импорт Quiz Poll", callback_data=f"admimport_poll:{test_id}")
    kb.button(text="🖼 Импорт ZIP (с картинками)", callback_data=f"admimport_zip:{test_id}")
    kb.button(text="📦 Экспорт ZIP (с картинками)", callback_data=f"admexport_zip:{test_id}")
    kb.button(text="💎 Платный тест / цены", callback_data=f"admpaid:{test_id}")
    kb.button(text="📢 Анонсировать тест", callback_data=f"admannounce:{test_id}")
    kb.button(text="🃏🧠 Режимы (Карточки/Заучивание)", callback_data=f"admmodes:{test_id}")
    kb.button(text="➕ Дописать вопросы из .txt", callback_data=f"admappend_star:{test_id}")
    kb.button(text="📤 Экспорт в .txt (со *)", callback_data=f"admexport_star:{test_id}")
    kb.button(text="📊 Результаты в Excel (по темам)", callback_data=f"rexp:t:{test_id}")
    # v111: доступ по каналу / ссылке и вопросы картинками с водяным знаком
    kb.button(text="🔑 Доступ: канал / ссылка (срок, попытки)", callback_data=f"ta:menu:{test_id}")
    try:
        import database as _db
        _fmt = (_db.fetchone("SELECT question_format FROM tests WHERE id=?", (test_id,)) or {}).get("question_format")
    except Exception:
        _fmt = None
    kb.button(text=("🖼 Вопросы картинками: ✅ вкл" if _fmt == "image" else "🖼 Вопросы картинками: выкл"),
              callback_data=f"qfmt:{test_id}")
    # v124: кнопки «👥 В чате: картинками / опросами» нет — в чатах всегда квиз-опросы Telegram
    kb.button(text="👥 Провести в групповом чате", callback_data=f"gr:new:{test_id}")
    kb.button(text="📤 Экспорт JSON", callback_data=f"admexport_json:{test_id}")
    kb.button(text="📋 Черновики", callback_data=f"admdrafts:{test_id}")
    if is_private:
        kb.button(text="🔓 Снять приватный режим", callback_data=f"admpriv:{test_id}:0")
    else:
        kb.button(text="🔐 Сделать приватным", callback_data=f"admpriv:{test_id}:1")
    # Автор (@канал) в карточке при отправке друзьям, в канал и в лобби группы
    if hide_author:
        kb.button(text="👤 Показывать автора", callback_data=f"admhideauthor:{test_id}:0")
    else:
        kb.button(text="🙈 Скрыть автора", callback_data=f"admhideauthor:{test_id}:1")
    kb.button(text="🗑 Удалить тест", callback_data=f"admdel:{test_id}")
    kb.button(text=t("btn_back", lang), callback_data="adm:my_tests")
    kb.adjust(1)
    return kb.as_markup()


def import_done_kb(lang: str) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text=t("btn_import_done", lang), callback_data="import:done")
    kb.button(text=t("btn_cancel", lang), callback_data="cancel")
    kb.adjust(1)
    return kb.as_markup()


def draft_fix_kb(draft_id: int, option_count: int) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for i in range(option_count):
        kb.button(text=f"{chr(ord('A') + i)}", callback_data=f"draftfix:{draft_id}:{i}")
    kb.button(text="🗑 Удалить черновик", callback_data=f"draftdel:{draft_id}")
    kb.adjust(min(option_count, 4))
    return kb.as_markup()


def note_access_kb(lang: str) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="🆓 Бесплатно", callback_data="newnote_access:free")
    kb.button(text="💰 Платно", callback_data="newnote_access:paid")
    kb.button(text="👑 Premium", callback_data="newnote_access:premium")
    kb.adjust(1)
    return kb.as_markup()


def note_pages_done_kb(lang: str) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text=t("btn_import_done", lang), callback_data="newnote_done")
    kb.button(text=t("btn_cancel", lang), callback_data="cancel")
    kb.adjust(1)
    return kb.as_markup()
