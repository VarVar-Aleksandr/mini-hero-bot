import asyncio
import base64
import io
import json
import logging
import os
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
    Message,
)
from PIL import Image, ImageDraw, ImageFont, ImageOps

logging.basicConfig(level=logging.INFO)

BOT_TOKEN = os.getenv("BOT_TOKEN")
PROXYAPI_KEY = os.getenv("PROXYAPI_KEY")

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

# Целевой диапазон страниц комикса (не считая обложки)
MIN_COMIC_PAGES = 4
MAX_COMIC_PAGES = 6

# Когда будет готова ссылка на оферту (например, Telegraph), вставь её сюда:
OFFER_URL = ""

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher(storage=MemoryStorage())

# Временное хранилище текстов аудиосказок для кнопки «Показать текст»
AUDIO_TEXTS: dict[str, str] = {}

_FONT_CACHE: dict[tuple[int, bool], ImageFont.FreeTypeFont | ImageFont.ImageFont] = {}
_RESOLVED_FONT_BOLD: str | None = None
_RESOLVED_FONT_REG: str | None = None


def _find_font_path(bold: bool = True) -> str | None:
    global _RESOLVED_FONT_BOLD, _RESOLVED_FONT_REG
    cached = _RESOLVED_FONT_BOLD if bold else _RESOLVED_FONT_REG
    if cached and os.path.exists(cached):
        return cached

    candidates = []

    # 1. Встроенный шрифт с кириллицей внутри matplotlib (без интернета)
    try:
        import matplotlib

        mpl_ttf_dir = os.path.join(os.path.dirname(matplotlib.__file__), "mpl-data", "fonts", "ttf")
        if bold:
            candidates.append(os.path.join(mpl_ttf_dir, "DejaVuSans-Bold.ttf"))
        candidates.append(os.path.join(mpl_ttf_dir, "DejaVuSans.ttf"))
    except Exception:
        pass

    # 2. Стандартные системные пути Linux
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

    # 3. Резервный поиск DejaVuSans в системе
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


class OrderState(StatesGroup):
    waiting_survey = State()


STYLE_HINT = (
    "Стилистика рисунка (по желанию — например:\n"
    "  • классический яркий комикс;\n"
    "  • 3D-мультфильм (как Pixar);\n"
    "  • аниме / манга;\n"
    "  • акварельная книжная иллюстрация;\n"
    "  • ретро / стиль советского мультика)"
)

PRODUCTS = {
    "gift": {
        "title": "🎉 Комикс в подарок",
        "extra_points": (
            "5. Жанр (например: приключения, фантастика, космос, детектив, магия) и повод/пожелание\n"
            f"6. {STYLE_HINT}"
        ),
    },
    "motiv": {
        "title": "🦸 Комикс «Мотивация»",
        "extra_points": (
            "5. Задача или страх (например: поход к врачу, уборка игрушек, "
            "плохая учёба / лень делать уроки, боязнь темноты, ссоры с друзьями)\n"
            "6. Финал на ваш выбор: конкретная награда в конце ИЛИ «без награды — просто счастливый конец и победа над страхом»\n"
            f"7. {STYLE_HINT}"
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


def main_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🎉 Комикс в подарок", callback_data="pick:gift")],
            [InlineKeyboardButton(text="🦸 Комикс «Мотивация»", callback_data="pick:motiv")],
            [InlineKeyboardButton(text="📖 Сказка (текст)", callback_data="pick:story")],
            [InlineKeyboardButton(text="🎧 Сказка (аудио)", callback_data="pick:audio")],
            [InlineKeyboardButton(text="🎟 Абонементы", callback_data="pick:club")],
            [InlineKeyboardButton(text="ℹ️ Информация", callback_data="pick:info")],
            [
                InlineKeyboardButton(text="🧪 Тест 2×2", callback_data="test_grid:2x2"),
                InlineKeyboardButton(text="🧪 Тест 1+4", callback_data="test_grid:1x4"),
            ],
            [InlineKeyboardButton(text="🔄 Перезапустить бота", callback_data="back_main")],
        ]
    )


def restart_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🔄 Начать заново", callback_data="back_main")],
        ]
    )


def audio_result_kb(story_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📄 Показать текст сказки", callback_data=f"show_text:{story_id}")],
            [InlineKeyboardButton(text="🔄 В главное меню", callback_data="back_main")],
        ]
    )


def story_tariff_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📖 Пробная сказка — 149 ₽", callback_data="story_mode:1")],
            [InlineKeyboardButton(text="📚 Сборник из 3 сказок — 299 ₽", callback_data="story_mode:3")],
            [InlineKeyboardButton(text="🔄 Начать заново", callback_data="back_main")],
        ]
    )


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
    else:
        mood = STORY_MODES[story_index % len(STORY_MODES)]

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
        "- Объём: 500–600 слов (примерно 3200–3700 символов), строго без markdown-звёздочек."
        f"{avoid_block}"
    )

    payload = {
        "model": TEXT_MODEL,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": f"Анкета ребёнка:\n{survey_text}"},
        ],
        "temperature": 0.65,
        "max_tokens": 1800,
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

    timeout = aiohttp.ClientTimeout(total=120)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(PROXYAPI_TTS_URL, headers=headers, json=payload) as resp:
            if resp.status != 200:
                err_text = await resp.text()
                logging.error("ProxyAPI ElevenLabs TTS error %s: %s", resp.status, err_text)
                raise RuntimeError(f"Ошибка озвучки ({resp.status}): {err_text[:200]}")
            return await resp.read()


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
        f"в формате СТРОГОГО JSON: обложка + от {MIN_COMIC_PAGES} до {MAX_COMIC_PAGES} ЗАКОНЧЕННЫХ страниц "
        "(выбери сам, сколько лучше для насыщенного, логичного сюжета — обычно 5 страниц), "
        "по 4 кадра на каждой странице.\n"
        "Сюжетная дуга:\n"
        "- Страница 1: яркое знакомство с героем и завязка/проблема.\n"
        "- Средние страницы: появление помощника или препятствия, развитие событий, неожиданный поворот, испытание и смелый шаг.\n"
        "- Последняя страница: кульминация, победа и тёплый, вдохновляющий финал.\n\n"
        "Требования к полям JSON:\n"
        "- title: короткое яркое, журнальное название комикса на русском (до 4–5 слов, без кавычек).\n"
        "- subtitle: короткий цепляющий подзаголовок на русском (до 5–6 слов, например, «История одной большой победы» или «Подарочный выпуск ко дню рождения»).\n"
        "- style_en: описание ЕДИНОГО визуального стиля на английском на основе пожелания из анкеты. "
        "Обязательно укажи конкретную технику линий, покраски и палитры (например, для советского мультика: "
        "'Classic Soviet hand-drawn cartoon illustration, Soyuzmultfilm style, clean consistent dark brown outlines, "
        "soft flat gouache colors, warm muted retro palette, simple expressive faces'). "
        "Если стилистика не указана, верни: "
        "'Modern children's comic book illustration, clean consistent black ink outlines, flat vibrant cel-shaded colors, warm friendly palette'.\n"
        "- hero_description_en: ОЧЕНЬ конкретное и НЕИЗМЕННОЕ описание главного героя на английском: "
        "пол, возраст, точный цвет и длина волос, цвет глаз, и ОДИН конкретный наряд с точными цветами "
        "(ЗАПРЕЩЕНО писать расплывчато 'hoodie with a print' — всегда конкретизируй, например: "
        "'wearing a solid bright blue hoodie with one small yellow star on the chest, dark navy jeans, and white sneakers').\n"
        "- secondary_characters: объект с 1–2 второстепенными персонажами, которые логично помогают или мешают герою в этой ситуации "
        "(например, {\"mom\": \"...\", \"lazy_monster\": \"...\"} или {\"doctor\": \"...\", \"mom\": \"...\"}). "
        "Для КАЖДОГО пропиши короткий ключ на латинице и ОЧЕНЬ конкретное неизменное описание внешности и ОДНОГО наряда на английском.\n"
        "- cover_characters: массив ключей персонажей для обложки (максимум 2, обязательно включи \"hero\").\n"
        "- cover_prompt_en: описание динамичной, зрелищной сцены для обложки на английском (НЕ меняй одежду персонажей, без текста, букв и облачков).\n"
        "- В hero_description_en, secondary_characters, cover_prompt_en и prompt_en ЗАПРЕЩЕНО упоминать "
        "реальные торговые марки и имена героев Marvel/DC/Disney (Iron Man, Spider-Man и т. п.). "
        "Заменяй их на похожее описание без названий (например, 'friendly superhero in red and gold armor').\n"
        f"- pages: массив от {MIN_COMIC_PAGES} до {MAX_COMIC_PAGES} объектов, у каждого поле panels — массив РОВНО из 4 объектов:\n"
        "    - characters_in_panel: массив ключей персонажей, которые присутствуют В ЭТОМ кадре "
        "(используй \"hero\" и/или ключи из secondary_characters; максимум 2 персонажа в одном кадре, чтобы картинка была чёткой).\n"
        "    - prompt_en: описание сцены кадра на английском (НЕ переодевай персонажей, описывай только действие, позу, эмоцию и фон; без текста, букв и облачков).\n"
        "    - narration_ru: короткий, выразительный текст ОТ АВТОРА (плашка-рассказчик) на русском языке "
        "(1 предложение, 45–95 символов, например: «В ту же секунду комната озарилась тёплым золотым светом.»). "
        "Помогает связать кадры в цельную историю.\n"
        "    - dialogue_ru: живая реплика героя или короткий диалог на русском языке "
        "(1–2 предложения, 60–130 символов, без кавычек; если говорят двое — можно через имя, например: «Мама: Попробуем вместе! Саша: Я справлюсь!»).\n"
        "Пиши чистым, грамотным, увлекательным русским языком. Верни ТОЛЬКО валидный JSON."
    )

    payload = {
        "model": TEXT_MODEL,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": f"Анкета ребёнка:\n{survey_text}"},
        ],
        "response_format": {"type": "json_object"},
        "temperature": 0.65,
        "max_tokens": 5800,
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


def format_characters_block(char_keys: list[str], hero_en: str, secondary_chars: dict) -> str:
    descriptions = []
    if not isinstance(char_keys, list) or not char_keys:
        char_keys = ["hero"]

    seen = set()
    for key in char_keys[:2]:
        k = str(key).strip()
        if k in seen:
            continue
        seen.add(k)
        if k == "hero":
            descriptions.append(f"Main hero: {hero_en}")
        elif isinstance(secondary_chars, dict) and k in secondary_chars:
            descriptions.append(f"Supporting character ({k}): {secondary_chars[k]}")

    if not descriptions:
        descriptions.append(f"Main hero: {hero_en}")

    return " | ".join(descriptions)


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


def draw_narration_box(draw: ImageDraw.ImageDraw, x1: int, y1: int, x2: int, y2: int, text: str):
    clean_text = text.strip()
    if not clean_text:
        return

    panel_w = x2 - x1
    margin = 14
    max_w = panel_w - margin * 2

    font_size = 18 if len(clean_text) <= 75 else 16
    wrap_width = 38 if font_size == 18 else 43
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

    bx1 = x1 + margin
    by1 = y1 + margin
    bx2 = bx1 + bw
    by2 = by1 + bh

    draw.rectangle([bx1 + 3, by1 + 3, bx2 + 3, by2 + 3], fill=(24, 24, 32))
    draw.rectangle([bx1, by1, bx2, by2], fill=(255, 245, 196), outline=(24, 24, 32), width=3)

    ty = by1 + pad_y
    for i, line in enumerate(lines):
        draw.text((bx1 + pad_x, ty), line, font=font, fill=(24, 24, 32))
        ty += line_heights[i] + 5


def draw_speech_bubble(draw: ImageDraw.ImageDraw, x1: int, y1: int, x2: int, y2: int, text: str):
    clean_text = text.strip()
    if not clean_text:
        return

    panel_w = x2 - x1
    margin_x = 18
    margin_bottom = 16
    bubble_max_w = panel_w - margin_x * 2

    if len(clean_text) <= 70:
        font_size = 21
        wrap_width = 30
    elif len(clean_text) <= 110:
        font_size = 19
        wrap_width = 34
    else:
        font_size = 17
        wrap_width = 39

    font = load_font(font_size, bold=True)
    lines = textwrap.wrap(clean_text, width=wrap_width)[:4]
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

    pad_x, pad_y = 20, 12
    bw = min(bubble_max_w, max_line_w + pad_x * 2)
    bh = sum(line_heights) + (len(lines) - 1) * 6 + pad_y * 2

    bx1 = x1 + (panel_w - bw) // 2
    by2 = y2 - margin_bottom
    by1 = by2 - bh
    bx2 = bx1 + bw

    draw.rounded_rectangle([bx1 + 3, by1 + 3, bx2 + 3, by2 + 3], radius=22, fill=(24, 24, 32))
    draw.rounded_rectangle([bx1, by1, bx2, by2], radius=22, fill=(255, 255, 255), outline=(24, 24, 32), width=3)

    ty = by1 + pad_y
    for i, line in enumerate(lines):
        bb = draw.textbbox((0, 0), line, font=font)
        lw = bb[2] - bb[0]
        tx = bx1 + (bw - lw) // 2
        draw.text((tx, ty), line, font=font, fill=(20, 20, 28))
        ty += line_heights[i] + 6


def build_page_image(
    panel_images: list[bytes],
    dialogues: list[str],
    narrations: list[str],
    page_num: int = 1,
    is_last_page: bool = False,
) -> Image.Image:
    W, H = 1240, 1754
    canvas = Image.new("RGB", (W, H), (255, 255, 255))
    draw = ImageDraw.Draw(canvas)

    margin_x = 56
    margin_top = 64
    margin_bottom = 110 if is_last_page else 96
    gap = 34

    cell_w = (W - margin_x * 2 - gap) // 2
    cell_h = (H - margin_top - margin_bottom - gap) // 2

    positions = [
        (margin_x, margin_top),
        (margin_x + cell_w + gap, margin_top),
        (margin_x, margin_top + cell_h + gap),
        (margin_x + cell_w + gap, margin_top + cell_h + gap),
    ]

    for i, (px, py) in enumerate(positions):
        art = Image.open(io.BytesIO(panel_images[i])).convert("RGB")
        art_fit = ImageOps.fit(art, (cell_w, cell_h), method=Image.Resampling.LANCZOS)
        canvas.paste(art_fit, (px, py))
        draw.rectangle([px, py, px + cell_w, py + cell_h], outline=(20, 20, 28), width=7)

        if i < len(narrations) and narrations[i]:
            draw_narration_box(draw, px, py, px + cell_w, py + cell_h, narrations[i])

        if i < len(dialogues) and dialogues[i]:
            draw_speech_bubble(draw, px, py, px + cell_w, py + cell_h, dialogues[i])

    page_font = load_font(28, bold=True)
    p_text = f"— {page_num} —"
    pb = draw.textbbox((0, 0), p_text, font=page_font)
    pw = pb[2] - pb[0]
    page_y = H - 82 if is_last_page else H - 64
    draw.text(((W - pw) // 2, page_y), p_text, font=page_font, fill=(90, 90, 100))

    if is_last_page:
        sig_font = load_font(20, bold=False)
        sig_text = f"Создано в «Твой мини-герой» • {BOT_USERNAME}"
        sb = draw.textbbox((0, 0), sig_text, font=sig_font)
        sw = sb[2] - sb[0]
        draw.text(((W - sw) // 2, H - 42), sig_text, font=sig_font, fill=(130, 130, 140))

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


@dp.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    await message.answer(
        "Привет! Я — «Твой мини-герой» ✨\n"
        "Создаю персональные детские сказки и комиксы по вашей анкете.\n\n"
        "Выберите формат ниже:\n\n"
        f"Продолжая пользоваться ботом, вы соглашаетесь с условиями оферты. {offer_line()}",
        reply_markup=main_menu(),
    )


@dp.message(Command("reset"))
async def cmd_reset(message: Message, state: FSMContext):
    await state.clear()
    await message.answer(
        "Бот перезапущен ✨ Начинаем с чистого листа — выберите формат ниже:",
        reply_markup=main_menu(),
    )


@dp.callback_query(F.data == "back_main")
async def back_main(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.message.answer(
        "Начинаем сначала ✨ Выберите формат ниже:",
        reply_markup=main_menu(),
    )
    await callback.answer()


@dp.callback_query(F.data == "pick:info")
async def pick_info(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.message.answer(
        "ℹ️ О проекте «Твой мини-герой»\n\n"
        "Мы создаём уникальные персональные сказки, аудиосказки и комиксы, "
        "в которых главным героем становится ваш ребёнок.\n\n"
        "⏳ Время ожидания: обычно сказка создаётся за 15–60 секунд, "
        "а полноценный комикс (обложка + 4–6 страниц) — за 2–4 минуты.\n\n"
        "💬 Вопросы и поддержка: Александр @VarVar1911\n"
        f"📄 {offer_line()}",
        reply_markup=restart_kb(),
    )
    await callback.answer()


@dp.callback_query(F.data == "pick:club")
async def pick_club(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.message.answer(
        "🎟 Абонементы — это пакеты историй и комиксов без автосписаний.\n"
        "Для оформления напишите Александру @VarVar1911.",
        reply_markup=restart_kb(),
    )
    await callback.answer()


@dp.callback_query(F.data == "pick:story")
async def pick_story_menu(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.message.answer(
        "📖 Выберите формат текстовой сказки:\n\n"
        "• Пробная сказка — 149 ₽ (1 большая персональная история)\n"
        "• Сборник из 3 сказок — 299 ₽ (3 разные истории по одной анкете)",
        reply_markup=story_tariff_menu(),
    )
    await callback.answer()


@dp.callback_query(F.data.startswith("story_mode:"))
async def pick_story_mode(callback: CallbackQuery, state: FSMContext):
    count = int(callback.data.split(":")[1])
    title = "📖 Пробная сказка (149 ₽)" if count == 1 else "📚 Сборник из 3 сказок (299 ₽)"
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

    await callback.message.answer(
        f"Отличный выбор: {product['title']}!\n"
        "Заполните анкету одним сообщением (фото не нужно):\n\n"
        "1. Имя, возраст и пол ребёнка\n"
        "2. Внешность (волосы, глаза, причёска, одежда)\n"
        "3. Характер и увлечения\n"
        "4. Любимая игрушка или животное\n"
        f"{product['extra_points']}\n\n"
        "Скопируйте список и отправьте ответы сюда.",
        reply_markup=restart_kb(),
    )
    await callback.answer()


@dp.callback_query(F.data.startswith("show_text:"))
async def show_audio_text(callback: CallbackQuery):
    story_id = callback.data.split(":", 1)[1]
    story = AUDIO_TEXTS.get(story_id)
    if not story:
        await callback.answer(
            "Текст больше не хранится в памяти (бот перезапускался).",
            show_alert=True,
        )
        return

    await callback.message.answer(story, reply_markup=main_menu())
    await callback.answer()


@dp.callback_query(F.data.startswith("test_grid:"))
async def test_grid_page(callback: CallbackQuery):
    layout = callback.data.split(":")[1]
    wait_msg = await callback.message.answer(f"🧪 Генерирую тестовый лист ({layout}) одним запросом...")
    await callback.answer()

    if layout == "2x2":
        grid_desc = (
            "A single vertical comic book page with a clean 2x2 grid of 4 equal rectangular panels "
            "separated by neat straight white gutters and thin black panel borders."
        )
        panels_desc = (
            "Panel 1 (top-left): inside a cozy room near a decorated Christmas tree, the boy opens a gift box and smiles holding the glowing blue soccer ball. "
            "Panel 2 (top-right): outdoors in a snowy backyard, the glowing blue soccer ball floats in the air while the boy reaches up in amazement. "
            "Panel 3 (bottom-left): behind a snowdrift, the friendly snowman waves hello as the boy holds the glowing blue soccer ball. "
            "Panel 4 (bottom-right): the boy and the snowman run happily together down a snowy path following the floating glowing blue soccer ball."
        )
    else:
        grid_desc = (
            "A single vertical comic book page with 5 panels: 1 wide horizontal panel on top spanning the full width, "
            "and below it a clean 2x2 grid of 4 equal panels. Neat straight white gutters and thin black panel borders."
        )
        panels_desc = (
            "Panel 1 (top wide): snowy winter courtyard at twilight with a decorated Christmas tree visible in the window, the boy stands excited holding the glowing blue soccer ball. "
            "Panel 2 (middle-left): close-up of the boy watching in wonder as the glowing blue soccer ball lifts off the snow. "
            "Panel 3 (middle-right): the friendly snowman steps out from behind a snowdrift and waves cheerfully. "
            "Panel 4 (bottom-left): the boy and the snowman look together toward a shimmering icy path ahead. "
            "Panel 5 (bottom-right): the boy and the snowman run happily toward the snowy forest following the floating glowing blue soccer ball."
        )

    prompt = (
        f"{grid_desc} "
        "STYLE: Warm modern children's comic book illustration, cohesive hand-drawn ink outlines, soft vibrant storybook colors, consistent lighting across every panel. "
        "CHARACTERS (identical appearance and exact same outfits in every panel): "
        "Boy named Sasha: 8-year-old boy, short light-brown hair, bright blue eyes, wearing a solid bright red hoodie with one simple white snowflake on the chest, dark blue jeans, and white sneakers. "
        "Snowman: small cheerful round snowman with carrot nose, black coal eyes, solid red knit scarf, and solid green mittens. "
        "KEY PROP (identical in every panel): a classic round soccer ball glowing softly with icy blue light and geometric crystal patterns. "
        f"{panels_desc} "
        "STRICTLY NO text, NO letters, NO words, NO speech bubbles, NO captions, NO page numbers."
    )

    try:
        raw_img = await generate_image_bytes(prompt)
        await wait_msg.delete()
        await callback.message.answer_photo(
            photo=BufferedInputFile(raw_img, filename=f"test_{layout}.jpg"),
            caption=f"🧪 Результат теста ({layout}) — 1 запрос в Recraft",
            reply_markup=main_menu(),
        )
    except Exception as e:
        logging.exception("Grid test failed")
        await wait_msg.edit_text(f"Ошибка теста: {e}", reply_markup=restart_kb())


@dp.message(OrderState.waiting_survey)
async def got_survey(message: Message, state: FSMContext):
    data = await state.get_data()
    key = data.get("product_key")
    story_count = data.get("story_count", 1)
    await state.clear()

    if key == "story":
        if story_count == 1:
            wait_msg = await message.answer(
                "✨ Пишу персональную сказку...\n"
                "В зависимости от нагрузки это может занять до 1 минуты."
            )
        else:
            wait_msg = await message.answer(
                "✨ Пишу сборник из 3 разных сказок (1 из 3)...\n"
                "В зависимости от нагрузки это может занять 1–2 минуты."
            )

        try:
            used_titles = []
            for i in range(story_count):
                if story_count > 1 and i > 0:
                    await wait_msg.edit_text(
                        f"✨ Пишу сборник из 3 разных сказок ({i + 1} из 3)...\n"
                        "Пожалуйста, подождите немного."
                    )

                story = await generate_story(message.text or "", story_index=i, used_titles=used_titles)
                first_line = story.splitlines()[0].strip() if story else ""
                if first_line:
                    used_titles.append(first_line)

                prefix = f"📖 Сказка {i + 1} из {story_count}\n\n" if story_count > 1 else ""
                markup = main_menu() if i == story_count - 1 else None
                await message.answer(prefix + story, reply_markup=markup)

            await wait_msg.delete()
        except Exception as e:
            logging.exception("Story generation failed")
            await wait_msg.edit_text(
                f"Не удалось создать сказку ({e}).\n"
                "Проверьте баланс ProxyAPI и переменную PROXYAPI_KEY.",
                reply_markup=restart_kb(),
            )
        return

    if key == "audio":
        wait_msg = await message.answer(
            "✨ Пишу уютную сказку перед сном (шаг 1 из 2)...\n"
            "В зависимости от нагрузки это может занять до 1–2 минут."
        )
        try:
            story = await generate_story(message.text or "", for_audio=True)
            first_line = story.splitlines()[0].strip() if story else "Персональная сказка"

            await wait_msg.edit_text(
                "🎧 Озвучиваю сказку мягким голосом (шаг 2 из 2)...\n"
                "Пожалуйста, подождите немного."
            )
            audio_bytes = await generate_audio(story)
            audio_file = BufferedInputFile(audio_bytes, filename="mini_hero_story.mp3")

            story_id = uuid.uuid4().hex[:8]
            AUDIO_TEXTS[story_id] = story

            await wait_msg.delete()
            await message.answer_audio(
                audio=audio_file,
                title=first_line,
                performer="Твой мини-герой",
                caption=f"🎧 {first_line}\nПриятного прослушивания и добрых снов!",
                reply_markup=audio_result_kb(story_id),
            )
        except Exception as e:
            logging.exception("Audio story generation failed")
            await wait_msg.edit_text(
                f"Не удалось создать аудиосказку ({e}).\n"
                "Проверьте баланс ProxyAPI и переменную PROXYAPI_KEY.",
                reply_markup=restart_kb(),
            )
        return

    if key in ("gift", "motiv"):
        wait_msg = await message.answer(
            "🎨 Пишу сценарий полноценного комикса...\n"
            "Это займёт примерно 2–4 минуты. Пожалуйста, не закрывайте бота."
        )
        try:
            script = await generate_comic_script(message.text or "", mode=key)
            comic_title = script.get("title", "Твой мини-герой")
            subtitle = script.get("subtitle", "Персональная история • Выпуск №1")
            hero_en = script.get(
                "hero_description_en",
                "a cheerful child wearing a solid blue hoodie, dark jeans, and white sneakers",
            )
            secondary_chars = script.get("secondary_characters") or {}
            style_en = script.get(
                "style_en",
                "Modern children's comic book illustration, clean consistent black ink outlines, flat vibrant cel-shaded colors",
            )
            prompt_suffix = " NO text, NO letters, NO words, NO speech bubbles, NO captions."

            raw_pages = script.get("pages") or []
            pages_data = [p for p in raw_pages if isinstance(p, dict) and p.get("panels")][:MAX_COMIC_PAGES]
            if not pages_data:
                raise RuntimeError("Сценарий не содержит страниц для генерации")
            total_pages = len(pages_data)

            # 1. Обложка
            await wait_msg.edit_text(f"🎨 Рисую обложку (0/{total_pages} страниц готово)...")
            cover_chars = format_characters_block(
                script.get("cover_characters", ["hero"]), hero_en, secondary_chars
            )
            cover_prompt = (
                f"STYLE: {style_en}. "
                f"CHARACTERS (keep exact same appearance and outfits): {cover_chars}. "
                f"SCENE: {script.get('cover_prompt_en', '')}.{prompt_suffix}"
            )
            cover_raw = await generate_image_bytes(cover_prompt)
            cover_img = build_cover_image(cover_raw, comic_title, subtitle)

            # 2. Страницы комикса
            page_imgs: list[Image.Image] = []
            for p_idx, page_obj in enumerate(pages_data, start=1):
                await wait_msg.edit_text(
                    f"🎨 Рисую страницу {p_idx} из {total_pages} (по 4 кадра на лист)..."
                )
                panels = (page_obj.get("panels") or [])[:4]
                if not panels:
                    continue

                panel_bytes_list: list[bytes] = []
                dialogues: list[str] = []
                narrations: list[str] = []
                for panel in panels:
                    p_chars = format_characters_block(
                        panel.get("characters_in_panel", ["hero"]), hero_en, secondary_chars
                    )
                    p_prompt = (
                        f"STYLE: {style_en}. "
                        f"CHARACTERS (keep exact same appearance and outfits): {p_chars}. "
                        f"SCENE: {panel.get('prompt_en', '')}.{prompt_suffix}"
                    )
                    img_bytes = await generate_image_bytes(p_prompt)
                    panel_bytes_list.append(img_bytes)
                    dialogues.append(panel.get("dialogue_ru", ""))
                    narrations.append(panel.get("narration_ru", ""))

                while len(panel_bytes_list) < 4:
                    panel_bytes_list.append(panel_bytes_list[-1])
                    dialogues.append("")
                    narrations.append("")

                page_img = build_page_image(
                    panel_bytes_list,
                    dialogues,
                    narrations,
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
                reply_markup=main_menu(),
            )
        except Exception as e:
            logging.exception("Comic generation failed")
            await wait_msg.edit_text(
                f"Не удалось создать комикс ({e}).\n"
                "Проверьте баланс ProxyAPI и переменную PROXYAPI_KEY.",
                reply_markup=restart_kb(),
            )
        return


async def main():
    _find_font_path(bold=True)
    await bot.set_my_commands([
        BotCommand(command="start", description="Главное меню"),
        BotCommand(command="reset", description="Перезапустить бота"),
    ])
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
