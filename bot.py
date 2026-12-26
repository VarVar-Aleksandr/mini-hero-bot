import asyncio
import logging
import os

from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

logging.basicConfig(level=logging.INFO)

BOT_TOKEN = os.getenv("BOT_TOKEN")
if not BOT_TOKEN:
    raise ValueError("Не задана переменная окружения BOT_TOKEN")

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher(storage=MemoryStorage())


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


def main_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🎉 Комикс в подарок", callback_data="pick:gift")],
            [InlineKeyboardButton(text="🦸 Комикс «Мотивация»", callback_data="pick:motiv")],
            [InlineKeyboardButton(text="📖 Сказка (текст)", callback_data="pick:story")],
            [InlineKeyboardButton(text="🎧 Сказка (аудио)", callback_data="pick:audio")],
            [InlineKeyboardButton(text="🎟 Абонементы", callback_data="pick:club")],
        ]
    )


@dp.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    await message.answer(
        "Привет! Я — «Твой мини-герой» ✨\n"
        "Создаю персональные детские сказки и комиксы.\n\n"
        "Выберите формат ниже:",
        reply_markup=main_menu(),
    )


@dp.callback_query(F.data == "pick:club")
async def pick_club(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.message.answer(
        "🎟 Абонементы — это пакеты историй и комиксов без автосписаний.\n"
        "Для оформления напишите Александру @VarVar1911."
    )
    await callback.answer()


@dp.callback_query(F.data.startswith("pick:"))
async def pick_product(callback: CallbackQuery, state: FSMContext):
    key = callback.data.split(":")[1]
    product = PRODUCTS[key]
    await state.update_data(product_key=key, product_title=product["title"])
    await state.set_state(OrderState.waiting_survey)

    await callback.message.answer(
        f"Отличный выбор: {product['title']}!\n"
        "Заполните анкету одним сообщением (фото не нужно):\n\n"
        "1. Имя, возраст и пол ребёнка\n"
        "2. Внешность (волосы, глаза, причёска, одежда)\n"
        "3. Характер и увлечения\n"
        "4. Любимая игрушка или животное\n"
        f"5. {product['point5']}\n\n"
        "Скопируйте список и отправьте ответы сюда."
    )
    await callback.answer()


@dp.message(OrderState.waiting_survey)
async def got_survey(message: Message, state: FSMContext):
    data = await state.get_data()
    title = data.get("product_title", "Заказ")
    await state.clear()

    await message.answer(
        f"✅ Анкета для «{title}» принята!\n\n"
        "Каркас бота работает. Следующим шагом подключим сюда "
        "автоматическую оплату ЮKassa и генерацию через API.",
        reply_markup=main_menu(),
    )


async def main():
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
