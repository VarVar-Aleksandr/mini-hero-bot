import asyncio
import base64
from datetime import datetime
import io
import json
import logging
import os
import sqlite3
import textwrap
import uuid

import aiohttp
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BotCommand,
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    LabeledPrice,
    Message,
    PreCheckoutQuery,
)
from PIL import Image, ImageDraw, ImageFont, ImageOps

try:
    import gspread
    from google.oauth2.service_account import Credentials
except ImportError:
    gspread = None
    Credentials = None

logging.basicConfig(level=logging.INFO)

BOT_TOKEN = os.getenv("BOT_TOKEN")
PROXYAPI_KEY = os.getenv("PROXYAPI_KEY")
PAYMENT_PROVIDER_TOKEN = os.getenv("PAYMENT_PROVIDER_TOKEN", "").strip()
DB_PATH = os.getenv("DB_PATH", "bot.db")

# Временная ручная оплата по СБП (работает, пока PAYMENT_PROVIDER_TOKEN пустой)
SBP_PHONE = os.getenv("SBP_PHONE", "89067823421").strip()
SBP_BANK = os.getenv("SBP_BANK", "Альфа-Банк").strip()
SBP_RECIPIENT = os.getenv("SBP_RECIPIENT", "Александр В.").strip()

GOOGLE_SHEETS_ID = os.getenv("GOOGLE_SHEETS_ID", "").strip()
GOOGLE_CREDS_JSON = os.getenv("GOOGLE_CREDS_JSON", "").strip()

ADMIN_CHAT_ID = int(os.getenv("ADMIN_CHAT_ID", "790323892"))

if not BOT_TOKEN:
    raise ValueError("Не задана переменная окружения BOT_TOKEN")

PROXYAPI_URL = "https://api.proxyapi.ru/openai/v1/chat/completions"
PROXYAPI_TTS_URL = "https://api.proxyapi.ru/v1/audio/speech"
PROXYAPI_IMG_URL = "https://api.proxyapi.ru/v1/images/generations"

TEXT_MODEL = "gpt-4o"
TTS_MODEL = "elevenlabs/eleven-v4-turbo"
TTS_VOICE = "sarah"
IMAGE_MODEL = "recraft/recraft-v4.1-flash-v2"

BOT_USERNAME = "@TvoyMiniHeroBot"
REVIEWS_CHANNEL_ID = "@TvoyMiniHero_otzyvy"
REVIEWS_CHANNEL_URL = "https://t.me/TvoyMiniHero_otzyvy"

# Названия листов в Google Таблице
SHEET_BALANCES = "Балансы"
SHEET_PENDING = "Ожидают оплаты"
SHEET_HISTORY = "История"

# Единый фирменный стиль комиксов
FIXED_COMIC_STYLE_EN = (
    "Warm modern children's comic book illustration, cohesive hand-drawn dark ink outlines, "
    "soft vibrant storybook colors, consistent warm lighting and identical character proportions across every panel"
)

# Универсальные правила качества для любых персонажей и предметов
DETAIL_QUALITY_EN = (
    "All living characters and creatures must have cute, expressive, friendly eyes with clear round pupils and bright white catchlights (never blank or creepy eyes), "
    "natural body proportions, and anatomically correct hands with 5 fingers. "
    "All objects, props, and equipment must have clean, realistic, symmetrical geometry without warping or messy patterns. "
    "Draw STRICTLY ONLY the characters and objects explicitly mentioned in the scene description — never add random extra items, duplicate characters, or clones in the background."
)

# Цены в рублях (активируются автоматически, когда задан PAYMENT_PROVIDER_TOKEN на Bothost)
PRODUCT_PRICES_RUB = {
    "gift": 399,
    "motiv": 399,
    "story_1": 149,
    "story_3": 299,
    "audio": 199,
    "coloring": 129,
}

# Пакеты абонементов (автоматическое зачисление и списание с баланса)
SUBSCRIPTION_PACKS = {
    "pack_3comics": {
        "title": "3 комикса",
        "price_rub": 990,
        "desc": "3 любых комикса (подарок или мотивация)",
        "credits": {"comics": 3, "coloring": 0, "audio": 0, "story": 0},
    },
    "pack_big": {
        "title": "Большой запас",
        "price_rub": 1490,
        "desc": "5 комиксов + 1 аудиосказка",
        "credits": {"comics": 5, "coloring": 0, "audio": 1, "story": 0},
    },
    "pack_all": {
        "title": "Всё включено",
        "price_rub": 1890,
        "desc": "3 комикса + 3 раскраски + 2 аудиосказки + 3 текстовые сказки",
        "credits": {"comics": 3, "coloring": 3, "audio": 2, "story": 3},
    },
}

# Количество листов в персональной раскраске
COLORING_PAGES_COUNT = 4

# Целевой диапазон страниц комикса (не считая обложки)
MIN_COMIC_PAGES = 5
MAX_COMIC_PAGES = 6

# Минимальная длина текстовой анкеты
MIN_SURVEY_LENGTH = 25

# Ссылка на опубликованную публичную оферту
OFFER_URL = "https://telegra.ph/Publichnaya-oferta-servisa-Tvoj-mini-geroj-12-28"

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher(storage=MemoryStorage())

# Временное хранилище отзывов на модерации
PENDING_REVIEWS: dict[str, dict] = {}

_FONT_CACHE: dict[tuple[int, bool], ImageFont.FreeTypeFont | ImageFont.ImageFont] = {}
_RESOLVED_FONT_BOLD: str | None = None
_RESOLVED_FONT_REG: str | None = None

# Кэш подключённой Google Таблицы
_GSHEET_BOOK = None
_WS_BALANCES = None
_WS_PENDING = None
_WS_HISTORY = None


# ==================== УТИЛИТЫ: RETRY, УВЕДОМЛЕНИЯ, РАЗБИЕНИЕ ТЕКСТА ====================

async def with_retry(coro_factory, retries: int = 1, delay_sec: float = 4.0):
    last_exc = None
    for attempt in range(retries + 1):
        try:
            return await coro_factory()
        except Exception as e:
            last_exc = e
            if attempt < retries:
                logging.warning("Попытка %d не удалась (%s). Повтор через %.1f сек...", attempt + 1, e, delay_sec)
                await asyncio.sleep(delay_sec)
    raise last_exc


async def notify_admin(text: str, reply_markup: InlineKeyboardMarkup | None = None):
    if not ADMIN_CHAT_ID:
        return
    try:
        await bot.send_message(ADMIN_CHAT_ID, text[:4000], reply_markup=reply_markup)
    except Exception as e:
        logging.warning("Не удалось отправить уведомление админу: %s", e)


def split_text_chunks(text: str, limit: int = 3900) -> list[str]:
    clean = (text or "").strip()
    if len(clean) <= limit:
        return [clean] if clean else []
    chunks = []
    remaining = clean
    while len(remaining) > limit:
        cut = remaining.rfind("\n\n", 0, limit)
        if cut < limit // 2:
            cut = remaining.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = remaining.rfind(" ", 0, limit)
        if cut <= 0:
            cut = limit
        chunks.append(remaining[:cut].strip())
        remaining = remaining[cut:].strip()
    if remaining:
        chunks.append(remaining)
    return chunks


# ==================== GOOGLE SHEETS + SQLite FALLBACK ====================

def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _safe_int(val) -> int:
    try:
        return int(str(val).strip())
    except Exception:
        return 0


def init_gsheets() -> bool:
    global _GSHEET_BOOK, _WS_BALANCES, _WS_PENDING, _WS_HISTORY

    if not GOOGLE_SHEETS_ID or not GOOGLE_CREDS_JSON:
        logging.warning("GOOGLE_SHEETS_ID или GOOGLE_CREDS_JSON не заданы — работаю через SQLite.")
        return False

    if gspread is None or Credentials is None:
        logging.warning("Библиотеки gspread/google-auth не установлены — работаю через SQLite.")
        return False

    try:
        creds_dict = json.loads(GOOGLE_CREDS_JSON)
        scopes = [
            "https://www.googleapis.com/auth/spreadsheets",
            "https://www.googleapis.com/auth/drive",
        ]
        creds = Credentials.from_service_account_info(creds_dict, scopes=scopes)
        client = gspread.authorize(creds)
        book = client.open_by_key(GOOGLE_SHEETS_ID)

        _WS_BALANCES = book.worksheet(SHEET_BALANCES)
        _WS_PENDING = book.worksheet(SHEET_PENDING)
        _WS_HISTORY = book.worksheet(SHEET_HISTORY)
        _GSHEET_BOOK = book
        logging.info("Успешно подключена Google Таблица: %s", book.title)
        return True
    except Exception as e:
        logging.exception("Ошибка подключения к Google Таблице (%s). Перехожу на SQLite.", e)
        _GSHEET_BOOK = None
        _WS_BALANCES = None
        _WS_PENDING = None
        _WS_HISTORY = None
        return False


def _sheets_ready() -> bool:
    return _WS_BALANCES is not None and _WS_PENDING is not None and _WS_HISTORY is not None


def _find_balance_row(user_id: int) -> tuple[int | None, list[str] | None]:
    if not _sheets_ready():
        return None, None
    rows = _WS_BALANCES.get_all_values()
    uid_str = str(user_id)
    for idx, row in enumerate(rows[1:], start=2):
        if row and str(row[0]).strip() == uid_str:
            return idx, row
    return None, None


def init_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS balances (
                user_id INTEGER PRIMARY KEY,
                comics INTEGER NOT NULL DEFAULT 0,
                coloring INTEGER NOT NULL DEFAULT 0,
                audio INTEGER NOT NULL DEFAULT 0,
                story INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS pending_orders (
                order_id TEXT PRIMARY KEY,
                payload_json TEXT NOT NULL
            )
            """
        )
        conn.commit()
    init_gsheets()


def log_history(
    user_id: int,
    username: str,
    action: str,
    item: str,
    amount_rub: int | str = 0,
    payment_method: str = "",
    status: str = "OK",
):
    if not _sheets_ready():
        return
    try:
        uname = f"@{username}" if username else ""
        _WS_HISTORY.append_row(
            [
                _now_str(),
                str(user_id),
                uname,
                action,
                item,
                amount_rub,
                payment_method,
                status,
            ],
            value_input_option="USER_ENTERED",
        )
    except Exception as e:
        logging.warning("Не удалось записать строку в лист «%s»: %s", SHEET_HISTORY, e)


def get_balance(user_id: int) -> dict[str, int]:
    if _sheets_ready():
        try:
            _, row = _find_balance_row(user_id)
            if not row:
                return {"comics": 0, "coloring": 0, "audio": 0, "story": 0}
            return {
                "comics": _safe_int(row[2]) if len(row) > 2 else 0,
                "coloring": _safe_int(row[3]) if len(row) > 3 else 0,
                "audio": _safe_int(row[4]) if len(row) > 4 else 0,
                "story": _safe_int(row[5]) if len(row) > 5 else 0,
            }
        except Exception as e:
            logging.warning("Ошибка чтения баланса из Google Sheets: %s", e)

    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT comics, coloring, audio, story FROM balances WHERE user_id = ?",
            (user_id,),
        ).fetchone()
    if not row:
        return {"comics": 0, "coloring": 0, "audio": 0, "story": 0}
    return {"comics": row[0], "coloring": row[1], "audio": row[2], "story": row[3]}


def add_balance(
    user_id: int,
    comics: int = 0,
    coloring: int = 0,
    audio: int = 0,
    story: int = 0,
    username: str = "",
):
    if _sheets_ready():
        try:
            row_idx, row = _find_balance_row(user_id)
            cur_comics = _safe_int(row[2]) if row and len(row) > 2 else 0
            cur_coloring = _safe_int(row[3]) if row and len(row) > 3 else 0
            cur_audio = _safe_int(row[4]) if row and len(row) > 4 else 0
            cur_story = _safe_int(row[5]) if row and len(row) > 5 else 0
            cur_uname = row[1] if row and len(row) > 1 else ""
            uname_out = f"@{username}" if username else cur_uname

            new_values = [
                str(user_id),
                uname_out,
                cur_comics + comics,
                cur_coloring + coloring,
                cur_audio + audio,
                cur_story + story,
                _now_str(),
            ]
            if row_idx is not None:
                _WS_BALANCES.update(range_name=f"A{row_idx}:G{row_idx}", values=[new_values])
            else:
                _WS_BALANCES.append_row(new_values, value_input_option="USER_ENTERED")
            return
        except Exception as e:
            logging.warning("Ошибка пополнения баланса в Google Sheets: %s", e)

    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO balances (user_id, comics, coloring, audio, story)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                comics = comics + excluded.comics,
                coloring = coloring + excluded.coloring,
                audio = audio + excluded.audio,
                story = story + excluded.story
            """,
            (user_id, comics, coloring, audio, story),
        )
        conn.commit()


def spend_balance(user_id: int, item_type: str, amount: int = 1, username: str = "") -> bool:
    if item_type not in ("comics", "coloring", "audio", "story"):
        return False

    if _sheets_ready():
        try:
            row_idx, row = _find_balance_row(user_id)
            if row_idx is None or not row:
                return False

            bal = {
                "comics": _safe_int(row[2]) if len(row) > 2 else 0,
                "coloring": _safe_int(row[3]) if len(row) > 3 else 0,
                "audio": _safe_int(row[4]) if len(row) > 4 else 0,
                "story": _safe_int(row[5]) if len(row) > 5 else 0,
            }
            if bal[item_type] < amount:
                return False

            bal[item_type] -= amount
            cur_uname = row[1] if row and len(row) > 1 else ""
            uname_out = f"@{username}" if username else cur_uname
            new_values = [
                str(user_id),
                uname_out,
                bal["comics"],
                bal["coloring"],
                bal["audio"],
                bal["story"],
                _now_str(),
            ]
            _WS_BALANCES.update(range_name=f"A{row_idx}:G{row_idx}", values=[new_values])
            return True
        except Exception as e:
            logging.warning("Ошибка списания баланса в Google Sheets: %s", e)

    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute(
            f"UPDATE balances SET {item_type} = {item_type} - ? WHERE user_id = ? AND {item_type} >= ?",
            (amount, user_id, amount),
        )
        conn.commit()
        return cur.rowcount > 0


def save_pending_order(order_id: str, data: dict, user_id: int = 0):
    payload_str = json.dumps(data, ensure_ascii=False)
    if _sheets_ready():
        try:
            _WS_PENDING.append_row(
                [order_id, str(user_id or data.get("user_id", "")), payload_str, _now_str()],
                value_input_option="RAW",
            )
            return
        except Exception as e:
            logging.warning("Ошибка записи заказа в Google Sheets: %s", e)

    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO pending_orders (order_id, payload_json) VALUES (?, ?)",
            (order_id, payload_str),
        )
        conn.commit()


def pop_pending_order(order_id: str) -> dict | None:
    if _sheets_ready():
        try:
            rows = _WS_PENDING.get_all_values()
            for idx, row in enumerate(rows[1:], start=2):
                if row and str(row[0]).strip() == str(order_id).strip():
                    raw_json = row[2] if len(row) > 2 else ""
                    _WS_PENDING.delete_rows(idx)
                    return json.loads(raw_json)
            return None
        except Exception as e:
            logging.warning("Ошибка чтения заказа из Google Sheets: %s", e)

    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT payload_json FROM pending_orders WHERE order_id = ?",
            (order_id,),
        ).fetchone()
        if not row:
            return None
        conn.execute("DELETE FROM pending_orders WHERE order_id = ?", (order_id,))
        conn.commit()
    try:
        return json.loads(row[0])
    except Exception:
        return None


def get_pending_order(order_id: str) -> dict | None:
    if _sheets_ready():
        try:
            rows = _WS_PENDING.get_all_values()
            for row in rows[1:]:
                if row and str(row[0]).strip() == str(order_id).strip():
                    raw_json = row[2] if len(row) > 2 else ""
                    return json.loads(raw_json)
            return None
        except Exception as e:
            logging.warning("Ошибка чтения заказа из Google Sheets: %s", e)

    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT payload_json FROM pending_orders WHERE order_id = ?",
            (order_id,),
        ).fetchone()
    if not row:
        return None
    try:
        return json.loads(row[0])
    except Exception:
        return None


class _UserProxy:
    def __init__(self, user_id: int, username: str = ""):
        self.id = user_id
        self.username = username


class _MessageProxy:
    """Позволяет вызывать fulfill_order() от имени админа, но отправлять всё клиенту."""
    def __init__(self, user_id: int, username: str = ""):
        self.from_user = _UserProxy(user_id, username)
        self.chat_id = user_id

    async def answer(self, text: str, **kwargs):
        return await bot.send_message(self.chat_id, text, **kwargs)

    async def answer_audio(self, **kwargs):
        return await bot.send_audio(self.chat_id, **kwargs)

    async def answer_media_group(self, **kwargs):
        return await bot.send_media_group(self.chat_id, **kwargs)

    async def answer_document(self, **kwargs):
        return await bot.send_document(self.chat_id, **kwargs)


def sbp_client_kb(order_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="✅ Я оплатил", callback_data=f"sbp_paid:{order_id}")],
            [InlineKeyboardButton(text="❌ Отмена", callback_data=f"sbp_cancel:{order_id}")],
        ]
    )


def sbp_admin_kb(order_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="✅ Подтвердить оплату", callback_data=f"sbp_ok:{order_id}")],
            [InlineKeyboardButton(text="❌ Отклонить", callback_data=f"sbp_no:{order_id}")],
        ]
    )


async def send_sbp_instructions(message: Message, order_id: str, title: str, price_rub: int):
    await message.answer(
        f"💳 Оплата заказа по СБП\n\n"
        f"• Товар: {title}\n"
        f"• Сумма: {price_rub} ₽\n"
        f"• Телефон: `{SBP_PHONE}`\n"
        f"• Банк: {SBP_BANK}\n"
        f"• Получатель: {SBP_RECIPIENT}\n"
        f"• Комментарий к переводу: `{order_id}`\n\n"
        "После перевода нажмите кнопку «✅ Я оплатил» ниже — мы проверим поступление "
        "и сразу запустим выполнение заказа!",
        parse_mode="Markdown",
        reply_markup=sbp_client_kb(order_id),
    )


def format_balance_text(bal: dict[str, int]) -> str:
    return (
        f"• Комиксов: {bal['comics']}\n"
        f"• Раскрасок: {bal['coloring']}\n"
        f"• Аудиосказок: {bal['audio']}\n"
        f"• Текстовых сказок: {bal['story']}"
    )


def credit_info_for_order(key: str, story_count: int = 1) -> tuple[str, int, str]:
    if key in ("gift", "motiv"):
        return "comics", 1, "1 комикс"
    if key == "coloring":
        return "coloring", 1, "1 раскраска"
    if key == "audio":
        return "audio", 1, "1 аудиосказка"
    return "story", story_count, f"{story_count} сказ."


# ==================== ШРИФТЫ ====================

def _find_font_path(bold: bool = True) -> str | None:
    global _RESOLVED_FONT_BOLD, _RESOLVED_FONT_REG
    cached = _RESOLVED_FONT_BOLD if bold else _RESOLVED_FONT_REG
    if cached and os.path.exists(cached):
        return cached

    candidates = []

    try:
        import matplotlib

        mpl_ttf_dir = os.path.join(os.path.dirname(matplotlib.__file__), "mpl-data", "fonts", "ttf")
        if bold:
            candidates.append(os.path.join(mpl_ttf_dir, "DejaVuSans-Bold.ttf"))
        candidates.append(os.path.join(mpl_ttf_dir, "DejaVuSans.ttf"))
    except Exception:
        pass

    if bold:
        candidates.extend([
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
            "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
        ])
    else:
        candidates.extend([
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
            "/usr/share/fonts/truetype/freefont/FreeSans.ttf",
        ])

    for path in candidates:
        if path and os.path.exists(path):
            if bold:
                _RESOLVED_FONT_BOLD = path
            else:
                _RESOLVED_FONT_REG = path
            logging.info("Использую шрифт с кириллицей: %s", path)
            return path

    for root_dir in ("/usr/share/fonts", "/usr/local/share/fonts"):
        if not os.path.isdir(root_dir):
            continue
        for dirpath, _, filenames in os.walk(root_dir):
            for name in filenames:
                low = name.lower()
                if bold and "dejavusans-bold" in low and low.endswith(".ttf"):
                    found = os.path.join(dirpath, name)
                    _RESOLVED_FONT_BOLD = found
                    return found
                if not bold and low == "dejavusans.ttf":
                    found = os.path.join(dirpath, name)
                    _RESOLVED_FONT_REG = found
                    return found

    return None


def load_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    key = (size, bold)
    if key in _FONT_CACHE:
        return _FONT_CACHE[key]

    path = _find_font_path(bold=bold)
    if path:
        try:
            font = ImageFont.truetype(path, size=size)
            _FONT_CACHE[key] = font
            return font
        except Exception as e:
            logging.warning("Не удалось открыть шрифт %s: %s", path, e)

    logging.warning("Не найден системный шрифт с кириллицей, использую стандартный.")
    font = ImageFont.load_default()
    _FONT_CACHE[key] = font
    return font


# ==================== СОСТОЯНИЯ И МЕНЮ ====================

class OrderState(StatesGroup):
    waiting_survey = State()


class ReviewState(StatesGroup):
    waiting_review = State()


PRODUCTS = {
    "gift": {
        "title": "🎉 Комикс в подарок",
        "extra_points": (
            "5. Жанр (например: приключения, фантастика, космос, детектив, магия) и повод/пожелание"
        ),
    },
    "motiv": {
        "title": "🦸 Комикс «Мотивация»",
        "extra_points": (
            "5. Задача или страх (например: поход к врачу, уборка игрушек, "
            "плохая учёба / лень делать уроки, боязнь темноты, ссоры с друзьями)\n"
            "6. Финал на ваш выбор: конкретная награда в конце ИЛИ «без награды — просто счастливый конец и победа над страхом»"
        ),
    },
    "story": {
        "title": "📖 Сказка (текст)",
        "extra_points": "5. Любимая тема или сюжет сказки",
    },
    "audio": {
        "title": "🎧 Сказка (аудио)",
        "extra_points": "5. Любимая тема или сюжет сказки",
    },
    "coloring": {
        "title": "🖍 Персональная раскраска (4 листа)",
        "extra_points": (
            "5. Какие сюжеты и детали нарисовать на 4 листах "
            "(например: футбол, динозавры, космос, принцессы, машины, волшебный лес — цвета указывать не нужно, раскраска чёрно-белая)"
        ),
    },
}

STORY_MODES = [
    "весёлое приключение с волшебным предметом или смешным недоразумением",
    "захватывающий квест с тайной, загадкой и неожиданным поворотом",
    "тёплая, уютная, чуть мечтательная сказка для чтения перед сном",
]


def offer_line() -> str:
    if OFFER_URL:
        return f"Публичная оферта: {OFFER_URL}"
    return "Публичная оферта: будет добавлена перед запуском оплат."


def main_menu_text(with_greeting: bool = False) -> str:
    head = (
        "Привет! Я — «Твой мини-герой» ✨\n"
        if with_greeting
        else "🏠 Главное меню — «Твой мини-герой»\n"
    )
    return (
        f"{head}"
        "Создаю персональные истории, где главным героем становится ваш ребёнок — нужно просто заполнить короткую анкету (фото не требуется).\n\n"
        "• Сказки и аудиосказки — 15–60 сек.\n"
        "• Раскраска (4 листа PDF A4) — ~1 мин.\n"
        "• Комикс (обложка + 5–6 стр. PDF A4) — 1–3 мин.\n\n"
        "Выберите формат ниже 👇\n\n"
        f"Продолжая пользоваться ботом, вы соглашаетесь с условиями оферты. {offer_line()}"
    )


def main_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=f"🎉 Комикс в подарок — {PRODUCT_PRICES_RUB['gift']} ₽", callback_data="pick:gift")],
            [InlineKeyboardButton(text=f"🦸 Комикс «Мотивация» — {PRODUCT_PRICES_RUB['motiv']} ₽", callback_data="pick:motiv")],
            [InlineKeyboardButton(text=f"🖍 Раскраска (4 листа) — {PRODUCT_PRICES_RUB['coloring']} ₽", callback_data="pick:coloring")],
            [InlineKeyboardButton(text=f"📖 Сказка (текст) — от {PRODUCT_PRICES_RUB['story_1']} ₽", callback_data="pick:story")],
            [InlineKeyboardButton(text=f"🎧 Сказка (аудио) — {PRODUCT_PRICES_RUB['audio']} ₽", callback_data="pick:audio")],
            [InlineKeyboardButton(text="🎟 Абонементы — от 990 ₽", callback_data="pick:club")],
            [InlineKeyboardButton(text="⭐ Отзывы и примеры", url=REVIEWS_CHANNEL_URL)],
            [InlineKeyboardButton(text="ℹ️ Информация", callback_data="pick:info")],
        ]
    )


def after_order_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="⭐ Оставить отзыв", callback_data="leave_review")],
            [InlineKeyboardButton(text="⬅️ В главное меню", callback_data="back_main")],
        ]
    )


def review_moderation_kb(review_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="✅ Опубликовать в канал", callback_data=f"pub_review:{review_id}")],
            [InlineKeyboardButton(text="❌ Не публиковать", callback_data=f"skip_review:{review_id}")],
        ]
    )


def club_menu() -> InlineKeyboardMarkup:
    rows = []
    for pack_id, pack in SUBSCRIPTION_PACKS.items():
        rows.append([
            InlineKeyboardButton(
                text=f"🎟 {pack['title']} — {pack['price_rub']} ₽",
                callback_data=f"buy_pack:{pack_id}",
            )
        ])
    rows.append([InlineKeyboardButton(text="⬅️ Назад в меню", callback_data="back_main")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def restart_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="⬅️ Назад в меню", callback_data="back_main")],
        ]
    )


def story_tariff_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=f"📖 Пробная сказка — {PRODUCT_PRICES_RUB['story_1']} ₽", callback_data="story_mode:1")],
            [InlineKeyboardButton(text=f"📚 Сборник из 3 сказок — {PRODUCT_PRICES_RUB['story_3']} ₽", callback_data="story_mode:3")],
            [InlineKeyboardButton(text="⬅️ Назад в меню", callback_data="back_main")],
        ]
    )


# ==================== ГЕНЕРАЦИЯ КОНТЕНТА ====================

async def generate_story(
    survey_text: str,
    story_index: int = 0,
    used_titles: list[str] | None = None,
    for_audio: bool = False,
) -> str:
    if not PROXYAPI_KEY:
        raise ValueError("Не задана переменная PROXYAPI_KEY в настройках Bothost")

    if for_audio:
        mood = (
            "нежная, уютная, спокойная сказка для прослушивания перед сном, "
            "с мягким темпом и доброй, убаюкивающей концовкой"
        )
        length_rule = (
            "- Объём: 650–800 слов (примерно 4200–5200 символов, на 5–6 минут спокойного чтения вслух). "
            "Не растягивай «водой» — сделай 3–4 насыщенных этапа приключения и мягкую концовку."
        )
        max_tokens = 2400
    else:
        mood = STORY_MODES[story_index % len(STORY_MODES)]
        length_rule = "- Объём: 500–600 слов (примерно 3200–3700 символов), строго без markdown-звёздочек."
        max_tokens = 1800

    avoid_block = ""
    if used_titles:
        avoid_block = (
            f"\n- Не повторяй сюжеты и названия предыдущих сказок из сборника: "
            f"{', '.join(used_titles)}."
        )

    system_prompt = (
        "Ты талантливый современный детский писатель проекта «Твой мини-герой». "
        "Напиши яркую, оригинальную, живую персональную сказку на русском языке "
        "по анкете ребёнка.\n"
        f"Настроение этой сказки: {mood}.\n"
        "Правила:\n"
        "- НЕ используй слово «Заголовок:» — сразу начни с красивого названия в первой строке.\n"
        "- Запрещены банальные сюжеты (поиски потерявшихся котят/щенков в парке, обычная прогулка, мораль в лоб в последнем абзаце).\n"
        "- Придумай необычную завязку (волшебный предмет, тайный портал в обычном месте, смешное недоразумение, загадку или приключение с характером).\n"
        "- Вплетай детали из анкеты (внешность, характер, увлечения, любимого героя/животное) естественно в действие и диалоги, а не списком в начале.\n"
        "- Добавь живые диалоги, лёгкий юмор, неожиданный поворот и тёплую, ненавязчивую концовку.\n"
        "- Пиши на безупречном, естественном русском языке без опечаток, склеенных слов и странных оборотов.\n"
        "- Тщательно проверяй сочетаемость слов, падежи, предлоги и слитное/раздельное написание «не».\n"
        "- Первую строку (название) пиши обычным текстом, без звёздочек ** и кавычек.\n"
        f"{length_rule}\n"
        "- Строго без markdown-звёздочек."
        f"{avoid_block}"
    )

    payload = {
        "model": TEXT_MODEL,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": f"Анкета ребёнка:\n{survey_text}"},
        ],
        "temperature": 0.65,
        "max_tokens": max_tokens,
    }

    headers = {
        "Authorization": f"Bearer {PROXYAPI_KEY}",
        "Content-Type": "application/json",
    }

    timeout = aiohttp.ClientTimeout(total=100)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(PROXYAPI_URL, headers=headers, json=payload) as resp:
            data = await resp.json()
            if resp.status != 200:
                logging.error("ProxyAPI error %s: %s", resp.status, data)
                raise RuntimeError(f"Ошибка API ({resp.status})")
            text = data["choices"][0]["message"]["content"].strip()
            return text.replace("**", "")


async def generate_audio(text: str) -> bytes:
    if not PROXYAPI_KEY:
        raise ValueError("Не задана переменная PROXYAPI_KEY в настройках Bothost")

    payload = {
        "model": TTS_MODEL,
        "input": text,
        "voice": TTS_VOICE,
    }

    headers = {
        "Authorization": f"Bearer {PROXYAPI_KEY}",
        "Content-Type": "application/json",
    }

    timeout = aiohttp.ClientTimeout(total=150)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(PROXYAPI_TTS_URL, headers=headers, json=payload) as resp:
            if resp.status != 200:
                err_text = await resp.text()
                logging.error("ProxyAPI ElevenLabs TTS error %s: %s", resp.status, err_text)
                raise RuntimeError(f"Ошибка озвучки ({resp.status}): {err_text[:200]}")
            return await resp.read()


async def generate_coloring_plan(survey_text: str, pages_count: int = COLORING_PAGES_COUNT) -> dict:
    if not PROXYAPI_KEY:
        raise ValueError("Не задана переменная PROXYAPI_KEY в настройках Bothost")

    system_prompt = (
        f"Ты художник-иллюстратор детских раскрасок проекта «Твой мини-герой». "
        f"По анкете придумай план из РОВНО {pages_count} разных, добрых и насыщенных сцен "
        "для персональной раскраски в формате СТРОГОГО JSON:\n"
        "- child_name: имя в именительном падеже (например: «Артём», «Алиса», «Саша»).\n"
        "- hero_description_en: ЧЁТКОЕ и НЕИЗМЕННОЕ описание главного героя на английском для чёрно-белой раскраски. "
        "Обязательно явно укажи ПОЛ (boy/girl) и возраст из анкеты (если указан), "
        "короткую/длинную причёску (точно как в анкете), 'no glasses' (если очки НЕ указаны в анкете), "
        "простую одежду без мелких логотипов и без указания цветов.\n"
        f"- scenes: массив РОВНО из {pages_count} объектов, у каждого:\n"
        "    - title_ru: короткое название сцены (2–4 слова на русском).\n"
        "    - prompt_en: описание ОДНОЙ крупной, вертикальной (portrait) сцены на английском во весь лист "
        "(главный герой крупным планом с выразительным лицом и обеими руками в естественных позах + тема из анкеты; "
        "достаточно крупных деталей для интересного раскрашивания; "
        "все существа должны иметь добрые выразительные глаза со зрачками, а предметы — ровную симметричную форму; "
        "рисуй ТОЛЬКО то, что относится к этой конкретной сцене, без лишних случайных предметов; "
        "без текста, букв, цифр, логотипов и защищённых персонажей Marvel/DC/Disney).\n"
        "Верни ТОЛЬКО валидный JSON."
    )

    payload = {
        "model": TEXT_MODEL,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": f"Анкета ребёнка:\n{survey_text}"},
        ],
        "response_format": {"type": "json_object"},
        "temperature": 0.7,
        "max_tokens": 1500,
    }

    headers = {
        "Authorization": f"Bearer {PROXYAPI_KEY}",
        "Content-Type": "application/json",
    }

    timeout = aiohttp.ClientTimeout(total=90)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(PROXYAPI_URL, headers=headers, json=payload) as resp:
            data = await resp.json()
            if resp.status != 200:
                logging.error("ProxyAPI coloring plan error %s: %s", resp.status, data)
                raise RuntimeError(f"Ошибка плана раскраски ({resp.status})")
            return json.loads(data["choices"][0]["message"]["content"])


async def generate_comic_script(survey_text: str, mode: str) -> dict:
    if not PROXYAPI_KEY:
        raise ValueError("Не задана переменная PROXYAPI_KEY в настройках Bothost")

    if mode == "gift":
        mode_desc = (
            "праздничный подарочный комикс-приключение. Строго учитывай указанный в анкете ЖАНР "
            "(если он указан) и повод/пожелание."
        )
    else:
        mode_desc = (
            "мотивирующий комикс про то, как ребёнок героически и смело преодолевает "
            "указанную в анкете ситуацию/страх (например, поход к врачу, уборку, плохую учёбу). "
            "В ФИНАЛЕ строго следуй выбору родителя: если указана конкретная награда — "
            "покажи её. Если родитель указал «без награды» или не хочет материального "
            "поощрения — сделай просто тёплый счастливый финал (гордость за свою смелость, "
            "радость, поддержка близких) БЕЗ подарков, покупок и сладостей."
        )

    system_prompt = (
        f"Ты талантливый сценарист детских комиксов проекта «Твой мини-герой». Создай полноценный {mode_desc} "
        f"в формате СТРОГОГО JSON: обложка + РОВНО от {MIN_COMIC_PAGES} до {MAX_COMIC_PAGES} ЗАКОНЧЕННЫХ страниц "
        f"(СТРОГО НЕ МЕНЕЕ {MIN_COMIC_PAGES} страниц, чтобы сюжет не был скомканным!), "
        "на КАЖДОЙ странице РОВНО 5 кадров в вёрстке 1+4 "
        "(Panel 1 — широкий верхний кадр на всю ширину, Panels 2–5 — сетка 2×2 ниже).\n"
        "Сюжетная дуга:\n"
        "- Страница 1: яркое знакомство с героем, его миром и завязка/проблема.\n"
        "- Средние страницы (2–4): появление помощника или препятствия, полноценное развитие событий, поворот и испытание.\n"
        "- Последняя страница: кульминация, победа и тёплый, вдохновляющий финал.\n\n"
        "Требования к полям JSON:\n"
        "- title: короткое яркое, журнальное название комикса на русском (до 4–5 слов, без кавычек).\n"
        "- subtitle: короткий цепляющий подзаголовок на русском (до 5–6 слов, например, «История одной большой победы»).\n"
        "- hero_description_en: ОЧЕНЬ конкретное и НЕИЗМЕННОЕ описание главного героя на английском: "
        "пол, ТОЧНЫЙ возраст и детские пропорции ('young child with cute round face, small child stature, slightly larger expressive head'), "
        "точный цвет и длина волос, цвет глаз, явно укажи 'no glasses' (если очки НЕ указаны в анкете), и ОДИН простой наряд с точными цветами. "
        "ВАЖНО: ЗАПРЕЩЕНО придумывать сложные принты, лица, монстров или логотипы на одежде — "
        "только однотонная вещь или ОДИН простой символ (например: 'wearing a solid bright blue hoodie with one simple white star on the chest, dark navy jeans, and white sneakers').\n"
        "- secondary_characters: объект с 1–2 второстепенными персонажами, которые логично помогают или мешают герою в этой ситуации. "
        "Для КАЖДОГО пропиши короткий ключ на латинице и ОЧЕНЬ конкретное описание внешности и ОДНОГО наряда, "
        "полностью ОТЛИЧАЮЩЕГОСЯ от одежды главного героя.\n"
        "- key_props_en: короткое неизменное описание ОДНОГО ключевого предмета сюжета на английском (укажи точную форму и ОДИН точный цвет, например, "
        "'a single small golden table lamp with a warm yellow trapezoid lampshade and brown wooden base'). Если особых предметов нет — пустая строка \"\".\n"
        "- cover_prompt_en: описание ОДНОЙ цельной, динамичной сцены для обложки на английском (без коллажа, без текста, букв и облачков).\n"
        "- В hero_description_en, secondary_characters, key_props_en, cover_prompt_en и prompt_en ЗАПРЕЩЕНО упоминать "
        "реальные торговые марки и имена героев Marvel/DC/Disney.\n"
        f"- pages: массив из {MIN_COMIC_PAGES}–{MAX_COMIC_PAGES} объектов (минимум {MIN_COMIC_PAGES}!), у каждого:\n"
        "    - chapter_title: короткий заголовок главы на русском (например, «Глава 1: Загадочный подарок»).\n"
        "    - panels: массив РОВНО из 5 объектов (1 — широкий верхний, 2 — средний левый, 3 — средний правый, 4 — нижний левый, 5 — нижний правый):\n"
        "        - prompt_en: описание сцены кадра на английском (только действие, поза, эмоция, КТО именно в кадре и фон; "
        "НЕ включай второстепенного персонажа в кадры до его знакомства по сюжету; без переодевания, без дублирования предметов или людей и без текста/облачков).\n"
        "        - narration_ru: короткий текст ОТ АВТОРА на русском (1 предложение, 35–75 символов). "
        "Обязательно заполняй для Panel 1 и там, где меняется место или время; в остальных можно оставить пустую строку \"\".\n"
        "        - dialogue_ru: живая реплика или короткий диалог на русском (1 предложение, 35–85 символов, без кавычек; "
        "если говорит второстепенный герой — начни с имени, например: «Снежный: Идём скорее!»).\n"
        "Пиши чистым, грамотным, увлекательным русским языком, тщательно проверяй падежи и согласование слов. Верни ТОЛЬКО валидный JSON."
    )

    payload = {
        "model": TEXT_MODEL,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": f"Анкета ребёнка:\n{survey_text}"},
        ],
        "response_format": {"type": "json_object"},
        "temperature": 0.65,
        "max_tokens": 6200,
    }

    headers = {
        "Authorization": f"Bearer {PROXYAPI_KEY}",
        "Content-Type": "application/json",
    }

    timeout = aiohttp.ClientTimeout(total=180)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(PROXYAPI_URL, headers=headers, json=payload) as resp:
            data = await resp.json()
            if resp.status != 200:
                logging.error("ProxyAPI comic script error %s: %s", resp.status, data)
                raise RuntimeError(f"Ошибка сценария ({resp.status})")
            raw = data["choices"][0]["message"]["content"]
            return json.loads(raw)


async def generate_image_bytes(prompt: str) -> bytes:
    if not PROXYAPI_KEY:
        raise ValueError("Не задана переменная PROXYAPI_KEY в настройках Bothost")

    payload = {
        "model": IMAGE_MODEL,
        "prompt": prompt,
    }

    headers = {
        "Authorization": f"Bearer {PROXYAPI_KEY}",
        "Content-Type": "application/json",
    }

    timeout = aiohttp.ClientTimeout(total=120)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(PROXYAPI_IMG_URL, headers=headers, json=payload) as resp:
            raw_text = await resp.text()
            try:
                data = json.loads(raw_text)
            except Exception:
                data = {}

            if resp.status != 200:
                logging.error("ProxyAPI image error %s: %s", resp.status, raw_text)
                err_msg = (
                    data.get("error", {}).get("message")
                    if isinstance(data, dict)
                    else None
                ) or raw_text
                raise RuntimeError(f"Ошибка картинки ({resp.status}): {err_msg[:300]}")

            item = data["data"][0]
            if "b64_json" in item and item["b64_json"]:
                return base64.b64decode(item["b64_json"])
            if "url" in item and item["url"]:
                async with session.get(item["url"]) as img_resp:
                    return await img_resp.read()
            raise RuntimeError("API не вернул изображение")


def format_all_characters_block(hero_en: str, secondary_chars: dict, key_props_en: str) -> str:
    parts = [
        f"Main hero (CRITICAL: keep the EXACT SAME young child age, cute round face, small child stature, "
        f"body proportions, hair, exact same outfit and accessories — never add glasses if not specified, "
        f"never duplicate the hero in the same panel or background): {hero_en}"
    ]
    if isinstance(secondary_chars, dict) and secondary_chars:
        for k, desc in list(secondary_chars.items())[:2]:
            parts.append(
                f"Supporting character '{k}' (ONLY draw when explicitly mentioned in that panel; "
                f"NEVER wear the hero's clothes; NEVER duplicate): {desc}"
            )
    if key_props_en and key_props_en.strip():
        parts.append(
            f"KEY PROP (draw ONLY ONE copy when mentioned, NEVER duplicate in the same panel; "
            f"keep exact same shape, colors and material in every panel): {key_props_en.strip()}"
        )
    return " | ".join(parts)


# ==================== СБОРКА ИЗОБРАЖЕНИЙ И PDF ====================

def build_coloring_page_image(
    art_bytes: bytes,
    child_name: str,
    page_num: int,
    total_pages: int,
) -> Image.Image:
    W, H = 1240, 1754
    canvas = Image.new("RGB", (W, H), (255, 255, 255))
    draw = ImageDraw.Draw(canvas)

    header_font = load_font(24, bold=False)
    header_text = f"Раскраска для: {child_name}  •  Лист {page_num} из {total_pages}  •  {BOT_USERNAME}"
    hb = draw.textbbox((0, 0), header_text, font=header_font)
    hw = hb[2] - hb[0]
    draw.text(((W - hw) // 2, 34), header_text, font=header_font, fill=(100, 100, 110))

    box_x1, box_y1 = 56, 82
    box_x2, box_y2 = W - 56, H - 56
    art_w = box_x2 - box_x1
    art_h = box_y2 - box_y1

    art = Image.open(io.BytesIO(art_bytes)).convert("L")
    art = art.point(lambda p: 255 if p > 235 else (0 if p < 80 else int((p - 80) * 255 / 155)))
    art_fit = ImageOps.fit(
        art.convert("RGB"),
        (art_w, art_h),
        method=Image.Resampling.LANCZOS,
    )
    canvas.paste(art_fit, (box_x1, box_y1))
    draw.rectangle([box_x1, box_y1, box_x2, box_y2], outline=(40, 40, 45), width=4)

    return canvas


def build_cover_image(cover_bytes: bytes, title: str, subtitle: str) -> Image.Image:
    W, H = 1240, 1754
    canvas = Image.new("RGB", (W, H), (255, 246, 224))
    draw = ImageDraw.Draw(canvas)

    draw.rectangle([22, 22, W - 22, H - 22], outline=(24, 24, 32), width=10)
    draw.rectangle([38, 38, W - 38, H - 38], outline=(230, 57, 70), width=4)

    badge_text = "СПЕЦВЫПУСК"
    badge_font = load_font(36, bold=True)
    bb = draw.textbbox((0, 0), badge_text, font=badge_font)
    bw = bb[2] - bb[0] + 76
    bh = bb[3] - bb[1] + 28
    bx1 = (W - bw) // 2
    by1 = 62
    draw.rounded_rectangle([bx1 + 6, by1 + 6, bx1 + bw + 6, by1 + bh + 6], radius=26, fill=(24, 24, 32))
    draw.rounded_rectangle([bx1, by1, bx1 + bw, by1 + bh], radius=26, fill=(230, 57, 70), outline=(24, 24, 32), width=5)
    draw.text((bx1 + 38, by1 + 11), badge_text, font=badge_font, fill=(255, 255, 255))

    title_font = load_font(68, bold=True)
    wrapped_title = textwrap.wrap(title.upper(), width=17)[:2]
    title_y = 158
    for line in wrapped_title:
        tb = draw.textbbox((0, 0), line, font=title_font, stroke_width=4)
        tw = tb[2] - tb[0]
        tx = (W - tw) // 2
        draw.text((tx + 5, title_y + 5), line, font=title_font, fill=(24, 24, 32))
        draw.text(
            (tx, title_y),
            line,
            font=title_font,
            fill=(255, 196, 46),
            stroke_width=4,
            stroke_fill=(24, 24, 32),
        )
        title_y += (tb[3] - tb[1]) + 16

    sub_text = (subtitle or "Персональная история • Выпуск №1").strip()
    sub_font = load_font(28, bold=True)
    sb = draw.textbbox((0, 0), sub_text, font=sub_font)
    sw = sb[2] - sb[0]
    sub_y = max(title_y + 6, 316)
    if sw > W - 140:
        sub_lines = textwrap.wrap(sub_text, width=38)[:2]
        for sline in sub_lines:
            slb = draw.textbbox((0, 0), sline, font=sub_font)
            slw = slb[2] - slb[0]
            draw.text(((W - slw) // 2, sub_y), sline, font=sub_font, fill=(55, 65, 81))
            sub_y += (slb[3] - slb[1]) + 6
    else:
        draw.text(((W - sw) // 2, sub_y), sub_text, font=sub_font, fill=(55, 65, 81))
        sub_y += (sb[3] - sb[1]) + 10

    art_box_x1, art_box_y1 = 68, max(sub_y + 24, 378)
    art_box_x2, art_box_y2 = W - 68, H - 140
    art_w = art_box_x2 - art_box_x1
    art_h = art_box_y2 - art_box_y1

    art = Image.open(io.BytesIO(cover_bytes)).convert("RGB")
    art_fit = ImageOps.fit(art, (art_w, art_h), method=Image.Resampling.LANCZOS)
    draw.rectangle([art_box_x1 + 10, art_box_y1 + 10, art_box_x2 + 10, art_box_y2 + 10], fill=(24, 24, 32))
    canvas.paste(art_fit, (art_box_x1, art_box_y1))
    draw.rectangle([art_box_x1, art_box_y1, art_box_x2, art_box_y2], outline=(24, 24, 32), width=8)

    footer_font = load_font(30, bold=True)
    footer_text = "ТВОЙ МИНИ-ГЕРОЙ  •  ВЫПУСК №1"
    fb = draw.textbbox((0, 0), footer_text, font=footer_font)
    fw = fb[2] - fb[0]
    draw.text(((W - fw) // 2, H - 98), footer_text, font=footer_font, fill=(40, 40, 52))

    return canvas


def draw_narration_box(
    draw: ImageDraw.ImageDraw,
    x1: int,
    y1: int,
    x2: int,
    y2: int,
    text: str,
    align: str = "left",
):
    clean_text = text.strip()
    if not clean_text:
        return

    panel_w = x2 - x1
    margin_x = 18
    margin_top = 18
    max_w = min(panel_w - margin_x * 2, int(panel_w * 0.76))

    font_size = 18 if panel_w > 600 else 16
    wrap_width = 46 if panel_w > 600 else 32
    font = load_font(font_size, bold=False)

    lines = textwrap.wrap(clean_text, width=wrap_width)[:3]
    if not lines:
        return

    line_heights = []
    max_line_w = 0
    for line in lines:
        bb = draw.textbbox((0, 0), line, font=font)
        lw = bb[2] - bb[0]
        lh = bb[3] - bb[1]
        max_line_w = max(max_line_w, lw)
        line_heights.append(lh)

    pad_x, pad_y = 14, 9
    bw = min(max_w, max_line_w + pad_x * 2)
    bh = sum(line_heights) + (len(lines) - 1) * 5 + pad_y * 2

    bx1 = x1 + margin_x if align == "left" else x2 - margin_x - bw
    by1 = y1 + margin_top
    bx2 = bx1 + bw
    by2 = by1 + bh

    draw.rectangle([bx1 + 3, by1 + 3, bx2 + 3, by2 + 3], fill=(24, 24, 32))
    draw.rectangle([bx1, by1, bx2, by2], fill=(255, 245, 196), outline=(24, 24, 32), width=3)

    ty = by1 + pad_y
    for i, line in enumerate(lines):
        draw.text((bx1 + pad_x, ty), line, font=font, fill=(24, 24, 32))
        ty += line_heights[i] + 5


def draw_speech_bubble(
    draw: ImageDraw.ImageDraw,
    x1: int,
    y1: int,
    x2: int,
    y2: int,
    text: str,
    align: str = "center",
):
    clean_text = text.strip()
    if not clean_text:
        return

    panel_w = x2 - x1
    margin_x = 18
    margin_bottom = 20
    bubble_max_w = min(panel_w - margin_x * 2, int(panel_w * 0.86))

    if panel_w > 600:
        font_size = 20
        wrap_width = 40
    elif len(clean_text) <= 65:
        font_size = 18
        wrap_width = 27
    else:
        font_size = 16
        wrap_width = 32

    font = load_font(font_size, bold=True)
    lines = textwrap.wrap(clean_text, width=wrap_width)[:3]
    if not lines:
        return

    line_heights = []
    max_line_w = 0
    for line in lines:
        bb = draw.textbbox((0, 0), line, font=font)
        lw = bb[2] - bb[0]
        lh = bb[3] - bb[1]
        max_line_w = max(max_line_w, lw)
        line_heights.append(lh)

    pad_x, pad_y = 18, 10
    bw = min(bubble_max_w, max_line_w + pad_x * 2)
    bh = sum(line_heights) + (len(lines) - 1) * 5 + pad_y * 2

    if align == "left":
        bx1 = x1 + margin_x
    elif align == "right":
        bx1 = x2 - margin_x - bw
    else:
        bx1 = x1 + (panel_w - bw) // 2

    by2 = y2 - margin_bottom
    by1 = by2 - bh
    bx2 = bx1 + bw

    draw.rounded_rectangle([bx1 + 3, by1 + 3, bx2 + 3, by2 + 3], radius=20, fill=(24, 24, 32))
    draw.rounded_rectangle([bx1, by1, bx2, by2], radius=20, fill=(255, 255, 255), outline=(24, 24, 32), width=3)

    ty = by1 + pad_y
    for i, line in enumerate(lines):
        bb = draw.textbbox((0, 0), line, font=font)
        lw = bb[2] - bb[0]
        tx = bx1 + (bw - lw) // 2
        draw.text((tx, ty), line, font=font, fill=(20, 20, 28))
        ty += line_heights[i] + 5


def build_grid_page_image(
    page_art_bytes: bytes,
    chapter_title: str,
    panels: list[dict],
    page_num: int = 1,
    is_last_page: bool = False,
) -> Image.Image:
    W, H = 1240, 1754
    canvas = Image.new("RGB", (W, H), (255, 250, 238))
    draw = ImageDraw.Draw(canvas)

    margin_x = 46
    header_y1 = 36
    header_y2 = 114
    draw.rectangle([margin_x + 4, header_y1 + 4, W - margin_x + 4, header_y2 + 4], fill=(24, 24, 32))
    draw.rectangle([margin_x, header_y1, W - margin_x, header_y2], fill=(255, 240, 200), outline=(24, 24, 32), width=5)

    ch_text = (chapter_title or f"Глава {page_num}").strip()
    ch_font = load_font(34, bold=True)
    cb = draw.textbbox((0, 0), ch_text, font=ch_font)
    cw = cb[2] - cb[0]
    ch_h = cb[3] - cb[1]
    if cw > W - margin_x * 2 - 40:
        ch_font = load_font(26, bold=True)
        cb = draw.textbbox((0, 0), ch_text, font=ch_font)
        cw = cb[2] - cb[0]
        ch_h = cb[3] - cb[1]
    draw.text(((W - cw) // 2, header_y1 + (header_y2 - header_y1 - ch_h) // 2 - 2), ch_text, font=ch_font, fill=(24, 24, 32))

    art_x1 = margin_x
    art_y1 = 136
    art_x2 = W - margin_x
    art_y2 = H - (108 if is_last_page else 88)
    art_w = art_x2 - art_x1
    art_h = art_y2 - art_y1

    art = Image.open(io.BytesIO(page_art_bytes)).convert("RGB")
    art_fit = ImageOps.fit(art, (art_w, art_h), method=Image.Resampling.LANCZOS)
    canvas.paste(art_fit, (art_x1, art_y1))
    draw.rectangle([art_x1, art_y1, art_x2, art_y2], outline=(24, 24, 32), width=6)

    top_h = int(art_h * 0.34)
    mid_y = art_y1 + top_h
    low_h = (art_y2 - mid_y) // 2
    half_w = art_w // 2

    panel_rects = [
        (art_x1, art_y1, art_x2, mid_y),
        (art_x1, mid_y, art_x1 + half_w, mid_y + low_h),
        (art_x1 + half_w, mid_y, art_x2, mid_y + low_h),
        (art_x1, mid_y + low_h, art_x1 + half_w, art_y2),
        (art_x1 + half_w, mid_y + low_h, art_x2, art_y2),
    ]

    for i, rect in enumerate(panel_rects):
        if i >= len(panels):
            break
        px1, py1, px2, py2 = rect
        p = panels[i] or {}
        narration = (p.get("narration_ru") or "").strip()
        dialogue = (p.get("dialogue_ru") or "").strip()

        if narration:
            draw_narration_box(draw, px1, py1, px2, py2, narration, align="left")
        if dialogue:
            d_align = "right" if i == 0 else "center"
            draw_speech_bubble(draw, px1, py1, px2, py2, dialogue, align=d_align)

    page_font = load_font(28, bold=True)
    p_text = f"— {page_num} —"
    pb = draw.textbbox((0, 0), p_text, font=page_font)
    pw = pb[2] - pb[0]
    page_y = H - 80 if is_last_page else H - 62
    draw.text(((W - pw) // 2, page_y), p_text, font=page_font, fill=(90, 90, 100))

    if is_last_page:
        sig_font = load_font(20, bold=False)
        sig_text = f"Создано в «Твой мини-герой» • {BOT_USERNAME}"
        sb = draw.textbbox((0, 0), sig_text, font=sig_font)
        sw = sb[2] - sb[0]
        draw.text(((W - sw) // 2, H - 40), sig_text, font=sig_font, fill=(130, 130, 140))

    return canvas


def image_to_jpeg_bytes(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="JPEG", quality=92)
    return buf.getvalue()


def build_pdf_bytes(images: list[Image.Image]) -> bytes:
    rgb_imgs = [im.convert("RGB") for im in images]
    buf = io.BytesIO()
    rgb_imgs[0].save(
        buf,
        format="PDF",
        save_all=True,
        append_images=rgb_imgs[1:],
        resolution=150.0,
    )
    return buf.getvalue()


# ==================== ВЫПОЛНЕНИЕ ЗАКАЗА ====================

async def _handle_generation_error(
    wait_msg: Message,
    user_id: int,
    username: str,
    key: str,
    item_label: str,
    err: Exception,
    story_count: int = 1,
    refund_on_fail: bool = False,
):
    logging.exception("Generation failed for %s", item_label)
    log_history(user_id, username, "Ошибка генерации", item_label, 0, "Генерация", str(err)[:120])

    refund_note = ""
    if refund_on_fail:
        credit_key, credit_amount, credit_label = credit_info_for_order(key, story_count=story_count)
        add_balance(user_id, username=username, **{credit_key: credit_amount})
        log_history(user_id, username, "Автовозврат", item_label, 0, "Сбой API", f"+{credit_label}")
        refund_note = (
            f"\n\n✅ На ваш баланс автоматически возвращено: {credit_label}.\n"
            "Можете попробовать создать заказ ещё раз!"
        )

    await notify_admin(
        f"⚠️ Ошибка генерации\n"
        f"Клиент: {user_id} (@{username or 'без_юзернейма'})\n"
        f"Продукт: {item_label}\n"
        f"Автовозврат: {'да' if refund_on_fail else 'нет'}\n"
        f"Ошибка: {str(err)[:300]}"
    )

    await wait_msg.edit_text(
        f"Не удалось создать заказ ({err})."
        f"{refund_note}\n"
        "Если проблема повторится — напишите @VarVar1911, мы всё быстро решим!",
        reply_markup=restart_kb(),
    )


async def fulfill_order(
    message: Message,
    key: str,
    survey_text: str,
    story_count: int = 1,
    refund_on_fail: bool = False,
):
    user_id = message.from_user.id if message.from_user else 0
    username = message.from_user.username if message.from_user else ""

    if key == "story":
        if story_count == 1:
            wait_msg = await message.answer(
                "✨ Пишу персональную сказку...\n"
                "Можно свернуть Telegram — готовая сказка сама придёт сюда."
            )
        else:
            wait_msg = await message.answer(
                "✨ Пишу сборник из 3 разных сказок (1 из 3)...\n"
                "Можно свернуть Telegram — готовые сказки сами придут сюда."
            )

        try:
            used_titles = []
            for i in range(story_count):
                if story_count > 1 and i > 0:
                    await wait_msg.edit_text(
                        f"✨ Пишу сборник из 3 разных сказок ({i + 1} из 3)...\n"
                        "Пожалуйста, подождите немного."
                    )

                story = await with_retry(
                    lambda idx=i, ut=list(used_titles): generate_story(survey_text, story_index=idx, used_titles=ut),
                    retries=1,
                    delay_sec=4.0,
                )
                first_line = story.splitlines()[0].strip() if story else ""
                if first_line:
                    used_titles.append(first_line)

                prefix = f"📖 Сказка {i + 1} из {story_count}\n\n" if story_count > 1 else ""
                chunks = split_text_chunks(prefix + story)
                for c_idx, chunk in enumerate(chunks):
                    is_very_last = (i == story_count - 1) and (c_idx == len(chunks) - 1)
                    await message.answer(chunk, reply_markup=after_order_kb() if is_very_last else None)

            await wait_msg.delete()
            log_history(user_id, username, "Выдан заказ", f"Текстовая сказка x{story_count}", 0, "Генерация", "Готово")
        except Exception as e:
            await _handle_generation_error(
                wait_msg, user_id, username, key,
                f"Текстовая сказка x{story_count}", e,
                story_count=story_count, refund_on_fail=refund_on_fail,
            )
        return

    if key == "audio":
        wait_msg = await message.answer(
            "✨ Пишу уютную сказку перед сном на 5–6 минут (шаг 1 из 2)...\n"
            "Можно свернуть Telegram — готовая сказка сама придёт сюда."
        )
        try:
            story = await with_retry(
                lambda: generate_story(survey_text, for_audio=True),
                retries=1,
                delay_sec=4.0,
            )
            first_line = story.splitlines()[0].strip() if story else "Персональная сказка"

            await wait_msg.edit_text(
                "🎧 Озвучиваю сказку мягким голосом (шаг 2 из 2)...\n"
                "Пожалуйста, подождите немного."
            )
            audio_bytes = await with_retry(
                lambda: generate_audio(story),
                retries=1,
                delay_sec=5.0,
            )
            audio_file = BufferedInputFile(audio_bytes, filename="mini_hero_story.mp3")

            await wait_msg.delete()
            await message.answer_audio(
                audio=audio_file,
                title=first_line,
                performer="Твой мини-герой",
                caption=f"🎧 {first_line}\nПриятного прослушивания и добрых снов!",
            )

            # Отправляем текст сразу следом, чтобы он остался в чате навсегда
            text_chunks = split_text_chunks(story)
            for idx, chunk in enumerate(text_chunks):
                is_last = idx == len(text_chunks) - 1
                await message.answer(chunk, reply_markup=after_order_kb() if is_last else None)

            log_history(user_id, username, "Выдан заказ", "Аудиосказка", 0, "Генерация", "Готово")
        except Exception as e:
            await _handle_generation_error(
                wait_msg, user_id, username, key,
                "Аудиосказка", e,
                story_count=1, refund_on_fail=refund_on_fail,
            )
        return

    if key == "coloring":
        wait_msg = await message.answer(
            f"🖍 Придумываю {COLORING_PAGES_COUNT} разных сюжета для раскраски...\n"
            "Можно свернуть Telegram — готовый файл сам придёт сюда."
        )
        try:
            plan = await with_retry(
                lambda: generate_coloring_plan(survey_text, pages_count=COLORING_PAGES_COUNT),
                retries=1,
                delay_sec=4.0,
            )
            child_name = (plan.get("child_name") or "нашего героя").strip()
            hero_en = plan.get(
                "hero_description_en",
                "a cute young boy with a round face, short hair, no glasses, plain t-shirt and jeans",
            )
            scenes = (plan.get("scenes") or [])[:COLORING_PAGES_COUNT]
            if not scenes:
                raise RuntimeError("Не удалось составить сцены для раскраски")

            page_imgs: list[Image.Image] = []
            total = len(scenes)
            for idx, scene in enumerate(scenes, start=1):
                await wait_msg.edit_text(
                    f"🖍 Рисую лист раскраски {idx} из {total}..."
                )
                scene_en = (scene.get("prompt_en") or "").strip()
                coloring_prompt = (
                    "High-quality vertical portrait printable coloring book page, black and white ink line art ONLY, "
                    "filling the entire vertical page composition nicely. Pure white background, clean crisp black outlines, "
                    "expressive friendly faces with clear eyes, round pupils, eyebrows, nose and smile, anatomically correct arms and hands with 5 fingers, "
                    "nice bold lines with medium detail suitable for coloring with pencils or markers. "
                    "All creatures must have cute friendly eyes with clear pupils and highlight dots (never blank or creepy eyes). "
                    "All objects must have clean accurate symmetrical geometry (white uncolored outlines only). "
                    "Draw ONLY the objects and characters explicitly described in the scene — no random extra items. "
                    "NO colors, NO shading, NO gray fills, NO hatching, NO text, NO letters, NO numbers. "
                    f"MAIN CHARACTER (STRICTLY keep the exact same gender, age, hairstyle and clothes on every page): {hero_en}. "
                    f"SCENE: {scene_en}."
                )
                art_raw = await with_retry(
                    lambda p=coloring_prompt: generate_image_bytes(p),
                    retries=1,
                    delay_sec=4.0,
                )
                page_img = build_coloring_page_image(
                    art_raw,
                    child_name=child_name,
                    page_num=idx,
                    total_pages=total,
                )
                page_imgs.append(page_img)

            await wait_msg.edit_text("📄 Собираю PDF A4 для печати...")
            pdf_bytes = build_pdf_bytes(page_imgs)

            media_group = []
            for idx, im in enumerate(page_imgs, start=1):
                jpg_bytes = image_to_jpeg_bytes(im)
                caption = (
                    f"🖍 Персональная раскраска для: {child_name} ({total} листа)"
                    if idx == 1
                    else None
                )
                media_group.append(
                    InputMediaPhoto(
                        media=BufferedInputFile(jpg_bytes, filename=f"coloring_{idx}.jpg"),
                        caption=caption,
                    )
                )

            await wait_msg.delete()
            await message.answer_media_group(media=media_group)
            await message.answer_document(
                document=BufferedInputFile(pdf_bytes, filename="mini_hero_coloring_A4.pdf"),
                caption=f"🖨 Готово! Ваша раскраска ({total} листа A4) — можно сразу отправлять на печать.",
                reply_markup=after_order_kb(),
            )
            log_history(user_id, username, "Выдан заказ", f"Раскраска ({total} листа)", 0, "Генерация", "Готово")
        except Exception as e:
            await _handle_generation_error(
                wait_msg, user_id, username, key,
                "Раскраска", e,
                story_count=1, refund_on_fail=refund_on_fail,
            )
        return

    if key in ("gift", "motiv"):
        wait_msg = await message.answer(
            "🎨 Пишу сценарий полноценного комикса...\n"
            "Это займёт 1–3 минуты. Можно свернуть Telegram — готовый журнал сам придёт сюда."
        )
        try:
            script = await with_retry(
                lambda: generate_comic_script(survey_text, mode=key),
                retries=1,
                delay_sec=4.0,
            )
            comic_title = script.get("title", "Твой мини-герой")
            subtitle = script.get("subtitle", "Персональная история • Выпуск №1")
            hero_en = script.get(
                "hero_description_en",
                "a young child with cute round face, small child stature, no glasses, wearing a solid blue hoodie with one simple white star, dark jeans, and white sneakers",
            )
            secondary_chars = script.get("secondary_characters") or {}
            key_props_en = script.get("key_props_en") or ""
            chars_block = format_all_characters_block(hero_en, secondary_chars, key_props_en)
            no_text_suffix = (
                " STRICTLY NO text, NO letters, NO words, NO speech bubbles, NO captions, NO page numbers."
            )

            raw_pages = script.get("pages") or []
            pages_data = [p for p in raw_pages if isinstance(p, dict) and p.get("panels")][:MAX_COMIC_PAGES]
            if not pages_data:
                raise RuntimeError("Сценарий не содержит страниц для генерации")
            total_pages = len(pages_data)

            await wait_msg.edit_text(f"🎨 Рисую обложку (0/{total_pages} страниц готово)...")
            cover_prompt = (
                "ONE single full-bleed vertical book cover illustration, NOT a comic page, "
                "NO panels, NO grid, NO collage, NO split screen, NO inset frames. "
                f"STYLE: {FIXED_COMIC_STYLE_EN}. {DETAIL_QUALITY_EN} "
                f"CHARACTERS AND PROPS: {chars_block}. "
                f"SCENE: {script.get('cover_prompt_en', '')}.{no_text_suffix}"
            )
            cover_raw = await with_retry(
                lambda: generate_image_bytes(cover_prompt),
                retries=1,
                delay_sec=4.0,
            )
            cover_img = build_cover_image(cover_raw, comic_title, subtitle)

            page_imgs: list[Image.Image] = []
            for p_idx, page_obj in enumerate(pages_data, start=1):
                await wait_msg.edit_text(
                    f"🎨 Рисую страницу {p_idx} из {total_pages} (целый лист 1+4)..."
                )
                panels = (page_obj.get("panels") or [])[:5]
                chapter_title = page_obj.get("chapter_title") or f"Глава {p_idx}"

                panel_descs = []
                slot_names = [
                    "Panel 1 (top wide spanning full width, top 34% height)",
                    "Panel 2 (middle-left)",
                    "Panel 3 (middle-right)",
                    "Panel 4 (bottom-left)",
                    "Panel 5 (bottom-right)",
                ]
                for s_idx, slot in enumerate(slot_names):
                    if s_idx < len(panels):
                        p_en = (panels[s_idx].get("prompt_en") or "").strip()
                        panel_descs.append(f"{slot}: {p_en}.")

                grid_prompt = (
                    "A single vertical comic book page with STRICTLY 5 rectangular panels: "
                    "1 wide horizontal panel occupying the top 34% of the page height spanning the full width, "
                    "and below it a symmetrical 2x2 grid of 4 equal rectangular panels occupying the bottom 66% of the page height. "
                    "Every single panel (including the top wide panel) has a neat straight black border and thin white gutters separating them. "
                    f"STYLE: {FIXED_COMIC_STYLE_EN}. {DETAIL_QUALITY_EN} "
                    f"CHARACTERS AND PROPS: {chars_block}. "
                    + " ".join(panel_descs)
                    + no_text_suffix
                )

                page_raw = await with_retry(
                    lambda gp=grid_prompt: generate_image_bytes(gp),
                    retries=1,
                    delay_sec=4.0,
                )
                page_img = build_grid_page_image(
                    page_raw,
                    chapter_title=chapter_title,
                    panels=panels,
                    page_num=p_idx,
                    is_last_page=(p_idx == total_pages),
                )
                page_imgs.append(page_img)

            await wait_msg.edit_text("📚 Собираю альбом и PDF-журнал A4 для печати...")
            all_images = [cover_img] + page_imgs
            pdf_bytes = build_pdf_bytes(all_images)

            media_group = []
            for idx, im in enumerate(all_images):
                jpg_bytes = image_to_jpeg_bytes(im)
                filename = "cover.jpg" if idx == 0 else f"page_{idx}.jpg"
                caption = (
                    f"📕 {comic_title} (СПЕЦВЫПУСК)\n{subtitle}"
                    if idx == 0
                    else None
                )
                media_group.append(
                    InputMediaPhoto(
                        media=BufferedInputFile(jpg_bytes, filename=filename),
                        caption=caption,
                    )
                )

            await wait_msg.delete()
            await message.answer_media_group(media=media_group)
            await message.answer_document(
                document=BufferedInputFile(pdf_bytes, filename="mini_hero_comic_A4.pdf"),
                caption=f"📄 Ваш готовый комикс ({len(page_imgs)} стр. + обложка) в формате A4!",
                reply_markup=after_order_kb(),
            )
            comic_kind = "Комикс в подарок" if key == "gift" else "Комикс «Мотивация»"
            log_history(user_id, username, "Выдан заказ", f"{comic_kind} ({len(page_imgs)} стр.)", 0, "Генерация", "Готово")
        except Exception as e:
            await _handle_generation_error(
                wait_msg, user_id, username, key,
                f"Комикс ({key})", e,
                story_count=1, refund_on_fail=refund_on_fail,
            )
        return


# ==================== ОБРАБОТЧИКИ ====================

@dp.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    await message.answer(
        main_menu_text(with_greeting=True),
        reply_markup=main_menu(),
        disable_web_page_preview=True,
    )


@dp.message(Command("reset"))
async def cmd_reset(message: Message, state: FSMContext):
    await state.clear()
    await message.answer(
        main_menu_text(with_greeting=False),
        reply_markup=main_menu(),
        disable_web_page_preview=True,
    )


@dp.message(Command("give"))
async def cmd_give(message: Message):
    if message.from_user.id != ADMIN_CHAT_ID:
        return

    parts = (message.text or "").split()
    if len(parts) != 4:
        await message.answer(
            "Использование команды:\n"
            "`/give user_id тип количество`\n\n"
            "Доступные типы: `comics`, `coloring`, `audio`, `story`\n"
            "Пример: `/give 123456789 comics 1`",
            parse_mode="Markdown",
        )
        return

    target_uid_str, item_type, amount_str = parts[1], parts[2].lower(), parts[3]
    if not target_uid_str.isdigit() or not amount_str.isdigit():
        await message.answer("user_id и количество должны быть числами.")
        return
    if item_type not in ("comics", "coloring", "audio", "story"):
        await message.answer("Неверный тип. Используй: `comics`, `coloring`, `audio` или `story`.", parse_mode="Markdown")
        return

    target_uid = int(target_uid_str)
    amount = int(amount_str)
    add_balance(target_uid, **{item_type: amount})
    bal = get_balance(target_uid)
    log_history(target_uid, "", "Выдача админом", f"{item_type} x{amount}", 0, "Промо /give", "Зачислено")

    await message.answer(
        f"✅ Начислено пользователю `{target_uid}`: {item_type} +{amount}\n\n"
        f"Текущий баланс:\n{format_balance_text(bal)}",
        parse_mode="Markdown",
    )


@dp.callback_query(F.data == "back_main")
async def back_main(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.message.answer(
        main_menu_text(with_greeting=False),
        reply_markup=main_menu(),
        disable_web_page_preview=True,
    )
    await callback.answer()


@dp.callback_query(F.data == "leave_review")
async def leave_review_start(callback: CallbackQuery, state: FSMContext):
    await state.set_state(ReviewState.waiting_review)
    await callback.message.answer(
        "⭐ Оставьте, пожалуйста, короткий отзыв — это очень помогает нам расти и становиться лучше для вас!\n"
        "Можно также приложить фото распечатанной страницы.",
        reply_markup=restart_kb(),
    )
    await callback.answer()


@dp.message(ReviewState.waiting_review)
async def got_review(message: Message, state: FSMContext):
    user_id = message.from_user.id if message.from_user else 0
    username = message.from_user.username if message.from_user else ""
    review_text = (message.text or message.caption or "").strip()
    photo_file_id = message.photo[-1].file_id if message.photo else None

    if not review_text and not photo_file_id:
        await message.answer(
            "Пожалуйста, отправьте отзыв текстом (можно с фото).",
            reply_markup=restart_kb(),
        )
        return

    await state.clear()
    log_history(user_id, username, "Отзыв", (review_text or "Фото-отзыв")[:120], 0, "Отзыв", "На модерации")

    review_id = uuid.uuid4().hex[:10]
    PENDING_REVIEWS[review_id] = {
        "text": review_text,
        "photo_file_id": photo_file_id,
    }
    mod_kb = review_moderation_kb(review_id)

    header = (
        f"⭐ Новый отзыв (на модерацию)\n"
        f"От: {user_id} (@{username or 'без_юзернейма'})\n\n"
    )
    if photo_file_id:
        try:
            await bot.send_photo(
                ADMIN_CHAT_ID,
                photo=photo_file_id,
                caption=(header + review_text)[:1000],
                reply_markup=mod_kb,
            )
        except Exception as e:
            logging.warning("Не удалось переслать фото-отзыв админу: %s", e)
    else:
        await notify_admin(header + review_text, reply_markup=mod_kb)

    await message.answer(
        "Спасибо большое за отзыв! Нам очень приятно ✨",
        reply_markup=main_menu(),
    )


@dp.callback_query(F.data.startswith("pub_review:"))
async def publish_review(callback: CallbackQuery):
    if callback.from_user.id != ADMIN_CHAT_ID:
        await callback.answer("Недостаточно прав.", show_alert=True)
        return

    review_id = callback.data.split(":", 1)[1]
    review = PENDING_REVIEWS.pop(review_id, None)
    if not review:
        await callback.answer("Этот отзыв уже обработан или бот перезапускался.", show_alert=True)
        return

    body_text = (review.get("text") or "").strip()
    photo_id = review.get("photo_file_id")

    if body_text:
        channel_post = (
            "⭐ Отзыв о сервисе «Твой мини-герой»\n\n"
            f"«{body_text}»\n\n"
            f"Создать историю для своего ребёнка → {BOT_USERNAME}"
        )
    else:
        channel_post = (
            "⭐ Фото-отзыв о сервисе «Твой мини-герой»\n\n"
            f"Создать историю для своего ребёнка → {BOT_USERNAME}"
        )

    try:
        if photo_id:
            await bot.send_photo(
                REVIEWS_CHANNEL_ID,
                photo=photo_id,
                caption=channel_post[:1000],
            )
        else:
            await bot.send_message(
                REVIEWS_CHANNEL_ID,
                channel_post[:4000],
            )

        await callback.message.edit_reply_markup(reply_markup=None)
        await callback.message.answer(f"✅ Отзыв опубликован в {REVIEWS_CHANNEL_ID}!")
        await callback.answer("Опубликовано!")
    except Exception as e:
        PENDING_REVIEWS[review_id] = review
        logging.exception("Failed to publish review to channel")
        await callback.answer(
            f"Не удалось опубликовать ({e}). Проверь, что бот добавлен в админы канала с правом публикации.",
            show_alert=True,
        )


@dp.callback_query(F.data.startswith("skip_review:"))
async def skip_review(callback: CallbackQuery):
    if callback.from_user.id != ADMIN_CHAT_ID:
        await callback.answer("Недостаточно прав.", show_alert=True)
        return

    review_id = callback.data.split(":", 1)[1]
    PENDING_REVIEWS.pop(review_id, None)
    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.message.answer("❌ Отзыв скрыт (не опубликован).")
    await callback.answer("Пропущено.")


@dp.callback_query(F.data == "pick:info")
async def pick_info(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.message.answer(
        "ℹ️ О проекте «Твой мини-герой»\n\n"
        "Мы создаём уникальные персональные сказки, аудиосказки, раскраски и комиксы "
        "в фирменном иллюстрированном стиле, где главным героем становится ваш ребёнок.\n\n"
        "⏳ Время ожидания: обычно сказка создаётся за 15–60 секунд, "
        "раскраска (4 листа A4) — около 1 минуты, "
        "а полноценный комикс (обложка + 5–6 страниц) — за 1–3 минуты.\n\n"
        "💬 Вопросы и поддержка: Александр @VarVar1911\n"
        f"⭐ Отзывы и примеры: {REVIEWS_CHANNEL_URL}\n"
        f"📄 {offer_line()}",
        reply_markup=restart_kb(),
    )
    await callback.answer()


@dp.callback_query(F.data == "pick:club")
async def pick_club(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    bal = get_balance(callback.from_user.id)
    text = (
        "🎟 Абонементы — выгодные пакеты без автосписаний!\n"
        "Купленные единицы хранятся на вашем балансе и списываются автоматически при заказе.\n\n"
        "📊 Ваш текущий баланс:\n"
        f"{format_balance_text(bal)}\n\n"
        "Доступные пакеты:\n"
        "• «3 комикса» — 990 ₽\n"
        "  3 любых комикса (вместо 1 197 ₽)\n"
        "• «Большой запас» — 1 490 ₽\n"
        "  5 комиксов + 1 аудиосказка (вместо 2 194 ₽)\n"
        "• «Всё включено» — 1 890 ₽\n"
        "  3 комикса + 3 раскраски + 2 аудиосказки + 3 текстовые сказки (вместо 2 281 ₽)\n\n"
        "Выберите пакет ниже:"
    )
    await callback.message.answer(text, reply_markup=club_menu())
    await callback.answer()


@dp.callback_query(F.data.startswith("buy_pack:"))
async def buy_pack(callback: CallbackQuery):
    pack_id = callback.data.split(":", 1)[1]
    pack = SUBSCRIPTION_PACKS.get(pack_id)
    if not pack:
        await callback.answer("Пакет не найден.", show_alert=True)
        return

    user_id = callback.from_user.id
    username = callback.from_user.username or ""

    if not PAYMENT_PROVIDER_TOKEN:
        if SBP_PHONE:
            order_id = uuid.uuid4().hex[:8]
            save_pending_order(
                order_id,
                {
                    "type": "pack",
                    "pack_id": pack_id,
                    "user_id": user_id,
                    "username": username,
                    "product_title": f"Абонемент: {pack['title']}",
                    "price_rub": pack["price_rub"],
                },
                user_id=user_id,
            )
            log_history(user_id, username, "Ожидает оплаты СБП", pack["title"], pack["price_rub"], "СБП", "Создан")
            await send_sbp_instructions(callback.message, order_id, f"Абонемент «{pack['title']}»", pack["price_rub"])
            await callback.answer()
            return

        add_balance(user_id, username=username, **pack["credits"])
        log_history(user_id, username, "Начисление абонемента", pack["title"], pack["price_rub"], "Тестовый режим", "Зачислено")
        bal = get_balance(user_id)
        await callback.message.answer(
            f"✅ [Тестовый режим] Пакет «{pack['title']}» зачислен!\n\n"
            "📊 Ваш обновлённый баланс:\n"
            f"{format_balance_text(bal)}",
            reply_markup=main_menu(),
        )
        await callback.answer()
        return

    order_id = uuid.uuid4().hex[:12]
    save_pending_order(
        order_id,
        {
            "type": "pack",
            "pack_id": pack_id,
            "user_id": user_id,
            "username": username,
        },
        user_id=user_id,
    )

    await callback.message.answer_invoice(
        title=f"Абонемент: {pack['title']}"[:32],
        description=pack["desc"],
        payload=order_id,
        provider_token=PAYMENT_PROVIDER_TOKEN,
        currency="RUB",
        prices=[LabeledPrice(label=pack["title"][:32], amount=pack["price_rub"] * 100)],
        start_parameter=f"pack_{order_id}",
    )
    await callback.answer()


@dp.callback_query(F.data == "pick:story")
async def pick_story_menu(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.message.answer(
        "📖 Выберите формат текстовой сказки:\n\n"
        f"• Пробная сказка — {PRODUCT_PRICES_RUB['story_1']} ₽ (1 большая персональная история)\n"
        f"• Сборник из 3 сказок — {PRODUCT_PRICES_RUB['story_3']} ₽ (3 разные истории по одной анкете)",
        reply_markup=story_tariff_menu(),
    )
    await callback.answer()


@dp.callback_query(F.data.startswith("story_mode:"))
async def pick_story_mode(callback: CallbackQuery, state: FSMContext):
    count = int(callback.data.split(":")[1])
    price = PRODUCT_PRICES_RUB["story_1"] if count == 1 else PRODUCT_PRICES_RUB["story_3"]
    title = f"📖 Пробная сказка ({price} ₽)" if count == 1 else f"📚 Сборник из 3 сказок ({price} ₽)"
    await state.update_data(product_key="story", product_title=title, story_count=count)
    await state.set_state(OrderState.waiting_survey)

    await callback.message.answer(
        f"Отличный выбор: {title}!\n"
        "Заполните анкету одним сообщением (фото не нужно):\n\n"
        "1. Имя, возраст и пол ребёнка\n"
        "2. Внешность (волосы, глаза, причёска, одежда)\n"
        "3. Характер и увлечения\n"
        "4. Любимая игрушка или животное\n"
        "5. Любимая тема или сюжет сказки\n\n"
        "Скопируйте список и отправьте ответы сюда.",
        reply_markup=restart_kb(),
    )
    await callback.answer()


@dp.callback_query(F.data.startswith("pick:"))
async def pick_product(callback: CallbackQuery, state: FSMContext):
    key = callback.data.split(":")[1]
    product = PRODUCTS[key]
    await state.update_data(product_key=key, product_title=product["title"], story_count=0)
    await state.set_state(OrderState.waiting_survey)

    if key == "coloring":
        point2 = "2. Внешность (причёска, длина волос, одежда — без цветов)"
    else:
        point2 = "2. Внешность (волосы, глаза, причёска, одежда)"

    await callback.message.answer(
        f"Отличный выбор: {product['title']}!\n"
        "Заполните анкету одним сообщением (фото не нужно):\n\n"
        "1. Имя, возраст и пол ребёнка\n"
        f"{point2}\n"
        "3. Характер и увлечения\n"
        "4. Любимая игрушка или животное\n"
        f"{product['extra_points']}\n\n"
        "Скопируйте список и отправьте ответы сюда.",
        reply_markup=restart_kb(),
    )
    await callback.answer()


@dp.message(OrderState.waiting_survey)
async def got_survey(message: Message, state: FSMContext):
    # Проверка, что прислан именно текст и он не слишком короткий
    if not message.text or len(message.text.strip()) < MIN_SURVEY_LENGTH:
        await message.answer(
            "Пожалуйста, отправьте анкету **текстом** (одним сообщением, не фото и не голосовое) "
            "и чуть подробнее — хотя бы несколько строк по пунктам выше.",
            reply_markup=restart_kb(),
            parse_mode="Markdown",
        )
        return

    data = await state.get_data()
    key = data.get("product_key")
    product_title = data.get("product_title", "Заказ")
    story_count = data.get("story_count", 1) or 1
    survey_text = message.text.strip()
    await state.clear()

    user_id = message.from_user.id
    username = message.from_user.username or ""

    # 1. Проверяем баланс абонемента и списываем автоматически, если хватает
    credit_key, credit_amount, credit_label = credit_info_for_order(key, story_count=story_count)
    if spend_balance(user_id, credit_key, credit_amount, username=username):
        bal = get_balance(user_id)
        log_history(user_id, username, "Списание с абонемента", product_title, 0, "Абонемент", "Списано")
        await notify_admin(
            f"🎟 Списание с абонемента\n"
            f"Клиент: {user_id} (@{username or 'без_юзернейма'})\n"
            f"Заказ: {product_title} ({credit_label})\n"
            f"Остаток ({credit_key}): {bal[credit_key]} шт."
        )
        await message.answer(
            f"🎟 Списано с вашего абонемента: {credit_label}\n"
            f"Осталось на балансе: {bal[credit_key]} шт."
        )
        await fulfill_order(message, key, survey_text, story_count=story_count, refund_on_fail=True)
        return

    # 2. Если баланса нет и токен ЮKassa не задан — ручной СБП (или тестовый режим, если SBP_PHONE пустой)
    if not PAYMENT_PROVIDER_TOKEN:
        if SBP_PHONE:
            price_key = "story_1" if (key == "story" and story_count == 1) else ("story_3" if key == "story" else key)
            price_rub = PRODUCT_PRICES_RUB.get(price_key, 399)
            order_id = uuid.uuid4().hex[:8]
            save_pending_order(
                order_id,
                {
                    "type": "order",
                    "key": key,
                    "survey_text": survey_text,
                    "story_count": story_count,
                    "user_id": user_id,
                    "username": username,
                    "product_title": product_title,
                    "price_rub": price_rub,
                },
                user_id=user_id,
            )
            log_history(user_id, username, "Ожидает оплаты СБП", product_title, price_rub, "СБП", "Создан")
            await send_sbp_instructions(message, order_id, product_title, price_rub)
            return

        log_history(user_id, username, "Новый заказ", product_title, 0, "Тестовый режим", "В работе")
        await fulfill_order(message, key, survey_text, story_count=story_count, refund_on_fail=False)
        return

    # 3. Автоматическая оплата через Telegram Payments (ЮKassa)
    price_key = "story_1" if (key == "story" and story_count == 1) else ("story_3" if key == "story" else key)
    price_rub = PRODUCT_PRICES_RUB.get(price_key, 399)
    order_id = uuid.uuid4().hex[:12]
    save_pending_order(
        order_id,
        {
            "type": "order",
            "key": key,
            "survey_text": survey_text,
            "story_count": story_count,
            "user_id": user_id,
            "username": username,
            "product_title": product_title,
            "price_rub": price_rub,
        },
        user_id=user_id,
    )

    await message.answer_invoice(
        title=product_title[:32],
        description="Персональный заказ по вашей анкете («Твой мини-герой»).",
        payload=order_id,
        provider_token=PAYMENT_PROVIDER_TOKEN,
        currency="RUB",
        prices=[LabeledPrice(label=product_title[:32], amount=price_rub * 100)],
        start_parameter=f"order_{order_id}",
    )


@dp.pre_checkout_query()
async def process_pre_checkout(pre_checkout_query: PreCheckoutQuery):
    await pre_checkout_query.answer(ok=True)


@dp.message(F.successful_payment)
async def process_successful_payment(message: Message):
    order_id = message.successful_payment.invoice_payload
    order = pop_pending_order(order_id)
    user_id = message.from_user.id
    username = message.from_user.username or ""

    if not order:
        log_history(user_id, username, "Оплата без заказа", order_id, 0, "ЮKassa", "Проверить вручную")
        await notify_admin(
            f"⚠️ Оплата без найденного заказа!\n"
            f"Клиент: {user_id} (@{username or 'без_юзернейма'})\n"
            f"order_id: {order_id}"
        )
        await message.answer(
            "Оплата получена, но данные заказа не найдены. "
            "Пожалуйста, напишите @VarVar1911 — мы сразу всё проверим и выполним!",
            reply_markup=main_menu(),
        )
        return

    if order.get("type") == "pack":
        pack = SUBSCRIPTION_PACKS.get(order.get("pack_id"))
        if pack:
            target_uid = order.get("user_id", user_id)
            target_uname = order.get("username", username)
            add_balance(target_uid, username=target_uname, **pack["credits"])
            log_history(target_uid, target_uname, "Покупка абонемента", pack["title"], pack["price_rub"], "ЮKassa", "Оплачено")
            await notify_admin(
                f"💰 Покупка абонемента!\n"
                f"Клиент: {target_uid} (@{target_uname or 'без_юзернейма'})\n"
                f"Пакет: {pack['title']} — {pack['price_rub']} ₽"
            )
            bal = get_balance(target_uid)
            await message.answer(
                f"✅ Оплата прошла! Пакет «{pack['title']}» зачислен на ваш баланс.\n\n"
                "📊 Ваш текущий баланс:\n"
                f"{format_balance_text(bal)}\n\n"
                "Выбирайте любой формат в меню — единицы спишутся автоматически!",
                reply_markup=main_menu(),
            )
            return

    price_rub = order.get("price_rub", 0)
    product_title = order.get("product_title", order.get("key", "Заказ"))
    log_history(
        user_id,
        username,
        "Оплата заказа",
        product_title,
        price_rub,
        "ЮKassa",
        "Оплачено",
    )
    await notify_admin(
        f"💰 Новая оплата заказа!\n"
        f"Клиент: {user_id} (@{username or 'без_юзернейма'})\n"
        f"Заказ: {product_title} — {price_rub} ₽"
    )
    await fulfill_order(
        message,
        key=order["key"],
        survey_text=order["survey_text"],
        story_count=order.get("story_count", 1),
        refund_on_fail=True,
    )


@dp.callback_query(F.data.startswith("sbp_paid:"))
async def sbp_paid(callback: CallbackQuery):
    order_id = callback.data.split(":", 1)[1]
    order = get_pending_order(order_id)
    if not order:
        await callback.answer("Заказ не найден или уже обработан.", show_alert=True)
        return

    user_id = order.get("user_id", callback.from_user.id)
    username = order.get("username", callback.from_user.username or "")
    title = order.get("product_title", order.get("key", "Заказ"))
    price_rub = order.get("price_rub", 0)

    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.message.answer(
        f"⏳ Спасибо! Заявка по заказу `{order_id}` отправлена на проверку.\n"
        "Обычно это занимает пару минут — как только подтвердим перевод, заказ сразу запустится!",
        parse_mode="Markdown",
        reply_markup=restart_kb(),
    )
    await notify_admin(
        f"💸 Проверка оплаты СБП\n"
        f"Код заказа: {order_id}\n"
        f"Клиент: {user_id} (@{username or 'без_юзернейма'})\n"
        f"Товар: {title}\n"
        f"Сумма: {price_rub} ₽",
        reply_markup=sbp_admin_kb(order_id),
    )
    await callback.answer("Уведомление отправлено!")


@dp.callback_query(F.data.startswith("sbp_cancel:"))
async def sbp_cancel(callback: CallbackQuery):
    order_id = callback.data.split(":", 1)[1]
    pop_pending_order(order_id)
    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.message.answer(
        "Оплата отменена. Вы можете выбрать другой формат в главном меню 👇",
        reply_markup=main_menu(),
    )
    await callback.answer("Отменено")


@dp.callback_query(F.data.startswith("sbp_ok:"))
async def sbp_confirm(callback: CallbackQuery):
    if callback.from_user.id != ADMIN_CHAT_ID:
        await callback.answer("Недостаточно прав.", show_alert=True)
        return

    order_id = callback.data.split(":", 1)[1]
    order = pop_pending_order(order_id)
    if not order:
        await callback.answer("Этот заказ уже обработан.", show_alert=True)
        return

    target_uid = order.get("user_id")
    target_uname = order.get("username", "")
    price_rub = order.get("price_rub", 0)
    await callback.message.edit_reply_markup(reply_markup=None)

    if order.get("type") == "pack":
        pack = SUBSCRIPTION_PACKS.get(order.get("pack_id"))
        if pack:
            add_balance(target_uid, username=target_uname, **pack["credits"])
            log_history(target_uid, target_uname, "Покупка абонемента", pack["title"], pack["price_rub"], "СБП", "Оплачено")
            bal = get_balance(target_uid)
            await bot.send_message(
                target_uid,
                f"✅ Оплата по заказу `{order_id}` подтверждена! Пакет «{pack['title']}» зачислен.\n\n"
                "📊 Ваш текущий баланс:\n"
                f"{format_balance_text(bal)}\n\n"
                "Выбирайте любой формат в меню — единицы спишутся автоматически!",
                parse_mode="Markdown",
                reply_markup=main_menu(),
            )
        await callback.message.answer(f"✅ Заказ {order_id} подтверждён, абонемент зачислен клиенту.")
        await callback.answer("Подтверждено!")
        return

    product_title = order.get("product_title", order.get("key", "Заказ"))
    log_history(target_uid, target_uname, "Оплата заказа", product_title, price_rub, "СБП", "Оплачено")
    await callback.message.answer(f"✅ Заказ {order_id} подтверждён! Запускаю генерацию для клиента {target_uid}.")
    await callback.answer("Подтверждено!")

    await bot.send_message(
        target_uid,
        f"✅ Оплата по заказу `{order_id}` подтверждена! Начинаю создание вашего заказа.",
        parse_mode="Markdown",
    )
    proxy_msg = _MessageProxy(target_uid, target_uname)
    asyncio.create_task(
        fulfill_order(
            proxy_msg,
            key=order["key"],
            survey_text=order["survey_text"],
            story_count=order.get("story_count", 1),
            refund_on_fail=True,
        )
    )


@dp.callback_query(F.data.startswith("sbp_no:"))
async def sbp_reject(callback: CallbackQuery):
    if callback.from_user.id != ADMIN_CHAT_ID:
        await callback.answer("Недостаточно прав.", show_alert=True)
        return

    order_id = callback.data.split(":", 1)[1]
    order = pop_pending_order(order_id)
    if not order:
        await callback.answer("Этот заказ уже обработан.", show_alert=True)
        return

    target_uid = order.get("user_id")
    target_uname = order.get("username", "")
    title = order.get("product_title", order.get("key", "Заказ"))
    price_rub = order.get("price_rub", 0)

    log_history(target_uid, target_uname, "Отклонён платёж СБП", title, price_rub, "СБП", "Отклонён")
    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.message.answer(f"❌ Заказ {order_id} отклонён.")
    await callback.answer("Отклонено")

    if target_uid:
        await bot.send_message(
            target_uid,
            f"Мы не нашли поступление по заказу `{order_id}` ({price_rub} ₽).\n"
            "Если вы уже перевели деньги — напишите, пожалуйста, @VarVar1911 и приложите чек, всё быстро решим!",
            parse_mode="Markdown",
            reply_markup=main_menu(),
        )


async def main():
    init_db()
    _find_font_path(bold=True)
    await bot.set_my_commands([
        BotCommand(command="start", description="Главное меню"),
        BotCommand(command="reset", description="Перезапустить бота"),
    ])
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
