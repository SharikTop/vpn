
import asyncio
import logging
from html import escape

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import CommandStart
from aiogram.types import Message

from config import BOT_TOKEN

# Импортируем функции для работы с базой данных.
from database.db import init_db, register_user


# ==========================================
# НАСТРОЙКА ЛОГИРОВАНИЯ
# ==========================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)

logger = logging.getLogger(__name__)


# ==========================================
# СОЗДАНИЕ БОТА И ДИСПЕТЧЕРА
# ==========================================

bot = Bot(
    token=BOT_TOKEN,
    default=DefaultBotProperties(
        parse_mode=ParseMode.HTML
    )
)

dp = Dispatcher()


# ==========================================
# ОБРАБОТЧИК КОМАНДЫ /START
# ==========================================

@dp.message(CommandStart())
async def start_handler(message: Message):
    """
    Обрабатывает команду /start.

    При первом запуске регистрирует пользователя
    в базе данных NordKey.
    """

    # Получаем информацию из Telegram.
    telegram_id = message.from_user.id
    username = message.from_user.username
    first_name = message.from_user.first_name

    # Регистрируем пользователя в базе данных.
    is_new_user = await register_user(
        telegram_id=telegram_id,
        username=username,
        first_name=first_name
    )

    # Определяем тип приветствия.
    if is_new_user:
        logger.info(
            "Новая регистрация NordKey: %s",
            telegram_id
        )

        registration_text = (
            "🎉 <b>Ты успешно зарегистрирован!</b>\n\n"
        )

    else:
        logger.info(
            "Повторный вход пользователя: %s",
            telegram_id
        )

        registration_text = (
            "👋 <b>С возвращением в NordKey!</b>\n\n"
        )

    # Экранируем имя для безопасной HTML-разметки.
    user_name = escape(first_name or "пользователь")

    welcome_text = (
        f"{registration_text}"
        f"Привет, <b>{user_name}</b>!\n\n"

        "🔐 <b>Добро пожаловать в NordKey!</b>\n\n"

        "Твой личный доступ к свободному интернету "
        "на базе современной технологии <b>VLESS</b>.\n\n"

        "<blockquote>"
        "🚀 Высокая скорость.\n"
        "🛡 Надёжное шифрование.\n"
        "🌍 Свобода доступа к интернету."
        "</blockquote>\n\n"

        "Мы рады видеть тебя среди наших пользователей!\n\n"

        "<i>Твоя приватность — наш приоритет.</i>"
    )

    await message.answer(welcome_text)


# ==========================================
# ЗАПУСК ПРИЛОЖЕНИЯ
# ==========================================

async def main():
    """
    Главная функция запуска NordKey.
    """

    logger.info("Запуск NordKey...")

    # Сначала инициализируем базу данных.
    await init_db()

    logger.info("База данных подключена.")

    try:
        # Запускаем обработку сообщений Telegram.
        await dp.start_polling(bot)

    finally:
        # Закрываем HTTP-сессию бота.
        await bot.session.close()

        logger.info("NordKey остановлен.")


# ==========================================
# ТОЧКА ВХОДА
# ==========================================

if __name__ == "__main__":
    try:
        asyncio.run(main())

    except KeyboardInterrupt:
        logger.info("Работа бота завершена.")
