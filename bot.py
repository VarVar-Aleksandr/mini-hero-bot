import asyncio
import logging
import os
import uuid

import aiohttp
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

logging.basicConfig(level=logging.INFO)

BOT_TOKEN = os.getenv("BOT_TOKEN")
PROXYAPI_KEY = os.getenv("PROXYAPI_KEY")

if not BOT_TOKEN:
    raise ValueError("Не задана переменная окружения BOT_TOKEN")

PROXYAPI_URL = "https://api.proxyapi.ru/openai/v1/chat/completions"
PROXYAPI_TTS_URL = "https://api.proxyapi.ru/openai/v1/audio/speech"

TEXT_MODEL = "gpt-4o"
TTS_MODEL = "tts-1-hd"  # более естественные и плавные интонации
TTS_VOICE = "nova"      # более тёплый и живой женский голос
TTS_SPEED = 0.8         # неторопливый темп для сказки на ночь

# Когда будет готова ссылка на оферту (например, Telegraph), вставь её сюда:
OFFER_URL = ""

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher(storage=MemoryStorage())

# Временное хранилище текстов аудиосказок для кнопки «Показать текст»
AUDIO_TEXTS: dict[str, str] = {}


class OrderState(StatesGroup):
    waiting_survey = State()


PRODUCTS = {
    "gift": {
        "title": "🎉 Комикс в подарок",
        "point5": "Повод и пожелание (какой праздник и что хотите пожелать ребёнку)",
    },
    "motiv": {
        "title": "🦸 Комикс «Мотивация»",
        "point5": "Задача и награда (какую привычку закрепляем и какая награда ждёт в финале)",
    },
    "story": {
        "title": "📖 Сказка (текст)",
        "point5": "Любимая тема или сюжет сказки",
    },
    "audio": {
        "title": "🎧 Сказка (аудио)",
        "point5": "Любимая тема или сюжет сказки",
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

    safe_text = text[:4000]

    payload = {
        "model": TTS_MODEL,
        "input": safe_text,
        "voice": TTS_VOICE,
        "speed": TTS_SPEED,
        "response_format": "mp3",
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
                logging.error("ProxyAPI TTS error %s: %s", resp.status, err_text)
                raise RuntimeError(f"Ошибка озвучки ({resp.status})")
            return await resp.read()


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
        "но при высокой нагрузке генерация текста и особенно озвучки может занять чуть больше времени.\n\n"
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
        f"5. {product['point5']}\n\n"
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


@dp.message(OrderState.waiting_survey)
async def got_survey(message: Message, state: FSMContext):
    data = await state.get_data()
    key = data.get("product_key")
    title = data.get("product_title", "Заказ")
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

    await message.answer(
        f"✅ Анкета для «{title}» принята!\n\n"
        "Этот формат подключим следующим шагом — пока можно протестировать "
        "разделы «Сказка (текст)» и «Сказка (аудио)».",
        reply_markup=main_menu(),
    )


async def main():
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
