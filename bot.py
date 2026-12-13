
import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import CommandStart
from aiogram.types import Message

from config import BOT_TOKEN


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

# Устанавливаем HTML как стандартный режим форматирования.
# Теперь все сообщения по умолчанию поддерживают HTML.
bot = Bot(
    token=BOT_TOKEN,
    default=DefaultBotProperties(
        parse_mode=ParseMode.HTML
    )
)

# Диспетчер отвечает за обработку сообщений и команд.
dp = Dispatcher()


# ==========================================
# ОБРАБОТЧИК КОМАНДЫ /START
# ==========================================

@dp.message(CommandStart())
async def start_handler(message: Message):
    """
    Приветственное сообщение NordKey.
    Поддерживает HTML-разметку Telegram.
    """

    # Получаем имя пользователя.
    # Экранируем его, чтобы пользовательский текст
    # не мог нарушить HTML-разметку сообщения.
    from html import escape

    user_name = escape(message.from_user.first_name or "пользователь")

    welcome_text = (
        f"👋 <b>Добро пожаловать в NordKey, {user_name}!</b>\n\n"

        "🔐 <b>Твой личный доступ к свободному интернету.</b>\n\n"

        "Мы предлагаем современное VPN-подключение "
        "на базе технологии <b>VLESS</b>.\n\n"

        "<blockquote>"
        "🚀 Высокая скорость.\n"
        "🛡 Надёжное шифрование.\n"
        "🌍 Свобода доступа к интернету."
        "</blockquote>\n\n"

        "Выбирай подходящий тариф и наслаждайся "
        "стабильным подключением вместе с <b>NordKey</b>!\n\n"

        "<i>Твоя приватность — наш приоритет.</i>"
    )

    await message.answer(welcome_text)


# ==========================================
# ЗАПУСК БОТА
# ==========================================

async def main():
    """
    Главная асинхронная функция запуска бота.
    """

    logger.info("NordKey запускается...")

    try:
        # Удаляем накопившиеся обновления и запускаем polling.
        await dp.start_polling(bot)

    finally:
        # Корректно закрываем сессию бота.
        await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())

    except KeyboardInterrupt:
        logger.info("NordKey остановлен.")
