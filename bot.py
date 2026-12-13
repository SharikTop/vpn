
import asyncio
import logging
from html import escape

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import CommandStart
from aiogram.types import Message

from config import BOT_TOKEN
from database.db import init_db, register_user, get_user
from keyboards.reply import main_reply_keyboard

from datetime import datetime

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
# КОМАНДА /START
# ==========================================

@dp.message(CommandStart())
async def start_handler(message: Message):

    telegram_id = message.from_user.id
    username = message.from_user.username
    first_name = message.from_user.first_name

    # Регистрируем пользователя.
    is_new_user = await register_user(
        telegram_id=telegram_id,
        username=username,
        first_name=first_name
    )

    user_name = escape(first_name or "пользователь")

    if is_new_user:
        registration_text = "🎉 <b>Ты успешно зарегистрирован!</b>\n\n"
    else:
        registration_text = "👋 <b>С возвращением в NordKey!</b>\n\n"

    welcome_text = (
        f"{registration_text}"
        f"Привет, <b>{user_name}</b>!\n\n"
        "🔐 <b>Добро пожаловать в NordKey!</b>\n\n"
        "Твой личный доступ к интернету "
        "на базе современной технологии <b>VLESS</b>.\n\n"
        "<blockquote>"
        "🚀 Высокая скорость.\n"
        "🛡 Надёжное шифрование.\n"
        "🌍 Свобода доступа к интернету."
        "</blockquote>\n\n"
        "Выбирай нужный раздел в меню ниже.\n\n"
        "<i>Твоя приватность — наш приоритет.</i>"
    )

    await message.answer(
        welcome_text,
        reply_markup=main_reply_keyboard()
    )


# ==========================================
# КНОПКА: КУПИТЬ VPN
# ==========================================

@dp.message(F.text == "🛒 Купить VPN")
async def buy_vpn_handler(message: Message):

    text = (
        "🛒 <b>Покупка VPN</b>\n\n"
        "Здесь ты сможешь выбрать подходящий тариф NordKey.\n\n"
        "Мы подготовим несколько вариантов подписки "
        "с разными сроками действия.\n\n"
        "<i>Раздел покупки находится в разработке.</i>"
    )

    await message.answer(
        text,
        reply_markup=main_reply_keyboard()
    )



# ==========================================
# КНОПКА: ПРОФИЛЬ
# ==========================================

def format_registration_date(date_string: str) -> str:
    """
    Преобразует дату регистрации из ISO-формата
    в привычный формат ДД.ММ.ГГГГ.
    """

    try:
        date_object = datetime.fromisoformat(date_string)
        return date_object.strftime("%d.%m.%Y")

    except (ValueError, TypeError):
        logger.warning("Не удалось обработать дату регистрации: %s", date_string)
        return "Неизвестно"


@dp.message(F.text == "👤 Профиль")
async def profile_handler(message: Message):
    """
    Показывает персональную карточку пользователя NordKey.
    """

    telegram_id = message.from_user.id

    # Получаем данные пользователя из SQLite.
    user = await get_user(telegram_id)

    if user is None:
        await message.answer(
            "❌ Пользователь не найден.\n"
            "Пожалуйста, отправь команду /start."
        )
        return

    # Безопасно обрабатываем пользовательские данные.
    first_name = escape(user["first_name"] or "Не указано")

    if user["username"]:
        username = f"@{escape(user['username'])}"
    else:
        username = "Не указан"

    # Форматируем дату регистрации.
    registration_date = format_registration_date(
        user["created_at"]
    )

    # Получаем баланс.
    balance = user["balance"]

    # Пока система VPN-подписок не подключена.
    subscription_status = "🔴 Не активна"

    # Формируем карточку профиля.
    profile_text = (
        "👤 <b>Профиль NordKey</b>\n\n"

        f"🆔 <b>Telegram ID:</b> "
        f"<code>{telegram_id}</code>\n"

        f"👋 <b>Имя:</b> {first_name}\n"

        f"📱 <b>Username:</b> {username}\n"

        f"💰 <b>Баланс:</b> {balance} ₽\n"

        f"📅 <b>Регистрация:</b> {registration_date}\n\n"

        f"📡 <b>Подписка:</b> {subscription_status}"
    )

    await message.answer(
        profile_text,
        reply_markup=main_reply_keyboard()
    )

# ==========================================
# КНОПКА: ПОМОЩЬ
# ==========================================

@dp.message(F.text == "❓ Помощь")
async def help_handler(message: Message):

    text = (
        "❓ <b>Центр помощи NordKey</b>\n\n"
        "Здесь мы соберём полезные инструкции "
        "и ответы на частые вопросы.\n\n"
        "📖 Как пользоваться VPN?\n"
        "📱 Как установить приложение?\n"
        "🔑 Как добавить VLESS-ключ?\n"
        "💡 Что делать, если VPN не подключается?\n\n"
        "<i>Подробные инструкции скоро появятся.</i>"
    )

    await message.answer(
        text,
        reply_markup=main_reply_keyboard()
    )


# ==========================================
# КНОПКА: ПОДДЕРЖКА
# ==========================================

@dp.message(F.text == "🎧 Поддержка")
async def support_handler(message: Message):

    text = (
        "🎧 <b>Поддержка NordKey</b>\n\n"
        "Возникли проблемы или есть вопросы?\n\n"
        "Мы поможем разобраться с подключением, "
        "оплатой и использованием VPN.\n\n"
        "💬 <i>Скоро здесь появится возможность "
        "написать оператору прямо через бота.</i>"
    )

    await message.answer(
        text,
        reply_markup=main_reply_keyboard()
    )


# ==========================================
# КНОПКА: СМЕНИТЬ ЯЗЫК
# ==========================================

@dp.message(F.text == "🌐 Сменить язык")
async def language_handler(message: Message):

    text = (
        "🌐 <b>Язык интерфейса NordKey</b>\n\n"
        "В будущем здесь можно будет выбрать язык:\n\n"
        "🇷🇺 Русский\n"
        "🇬🇧 English\n"
        "🇺🇦 Українська\n\n"
        "<i>Выбор языка пока находится в разработке.</i>"
    )

    await message.answer(
        text,
        reply_markup=main_reply_keyboard()
    )


# ==========================================
# КНОПКА: О НАС
# ==========================================

@dp.message(F.text == "ℹ️ О нас")
async def about_handler(message: Message):

    text = (
        "ℹ️ <b>О проекте NordKey</b>\n\n"
        "NordKey — сервис VPN-доступа "
        "на базе современной технологии VLESS.\n\n"
        "<blockquote>"
        "🔐 Безопасное соединение.\n"
        "🚀 Стабильная работа.\n"
        "🌍 Удобное подключение."
        "</blockquote>\n\n"
        "<i>NordKey — свобода начинается с подключения.</i>"
    )

    await message.answer(
        text,
        reply_markup=main_reply_keyboard()
    )


# ==========================================
# ЗАПУСК ПРИЛОЖЕНИЯ
# ==========================================

async def main():

    logger.info("Запуск NordKey...")

    # Инициализируем базу данных.
    await init_db()

    logger.info("База данных подключена.")

    try:
        # Запускаем обработку сообщений.
        await dp.start_polling(bot)

    finally:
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
