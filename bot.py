
import asyncio
import logging
from datetime import datetime
from html import escape

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import CommandStart
from aiogram.types import Message, CallbackQuery

from config import BOT_TOKEN

from database.db import (
    init_db,
    register_user,
    get_user,
    get_balance,
    get_transactions,
)

from keyboards.reply import main_reply_keyboard

from keyboards.inline import (
    balance_keyboard,
    deposit_amount_keyboard,
    history_keyboard,
)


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
# ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ
# ==========================================

def format_registration_date(date_string: str) -> str:
    """Преобразует ISO-дату в формат ДД.ММ.ГГГГ."""

    try:
        date_object = datetime.fromisoformat(date_string)
        return date_object.strftime("%d.%m.%Y")

    except (ValueError, TypeError):
        logger.warning(
            "Не удалось обработать дату: %s",
            date_string
        )
        return "Неизвестно"


def format_money(kopecks: int) -> str:
    """
    Преобразует копейки в привычный денежный формат.

    Например:
    10000 -> 100,00 ₽
    10550 -> 105,50 ₽
    """

    rubles, remainder = divmod(kopecks, 100)

    return f"{rubles:,}".replace(",", " ") + f",{remainder:02d} ₽"


async def get_profile_text(telegram_id: int) -> str | None:
    """Формирует текст персонального профиля."""

    user = await get_user(telegram_id)

    if user is None:
        return None

    first_name = escape(user["first_name"] or "Не указано")

    if user["username"]:
        username = f"@{escape(user['username'])}"
    else:
        username = "Не указан"

    registration_date = format_registration_date(
        user["created_at"]
    )

    balance = format_money(user["balance"])

    subscription_status = "🔴 Не активна"

    return (
        "👤 <b>Профиль NordKey</b>\n\n"
        f"🆔 <b>Telegram ID:</b> <code>{telegram_id}</code>\n"
        f"👋 <b>Имя:</b> {first_name}\n"
        f"📱 <b>Username:</b> {username}\n"
        f"💰 <b>Баланс:</b> {balance}\n"
        f"📅 <b>Регистрация:</b> {registration_date}\n\n"
        f"📡 <b>Подписка:</b> {subscription_status}"
    )


# ==========================================
# КОМАНДА /START
# ==========================================

@dp.message(CommandStart())
async def start_handler(message: Message):

    telegram_id = message.from_user.id
    username = message.from_user.username
    first_name = message.from_user.first_name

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

@dp.message(F.text == "👤 Профиль")
async def profile_handler(message: Message):
    """Показывает профиль с кнопками управления балансом."""

    profile_text = await get_profile_text(
        message.from_user.id
    )

    if profile_text is None:
        await message.answer(
            "❌ Пользователь не найден.\n"
            "Пожалуйста, отправь команду /start."
        )
        return

    await message.answer(
        profile_text,
        reply_markup=balance_keyboard()
    )


# ==========================================
# БАЛАНС: ОБНОВЛЕНИЕ И ВОЗВРАТ
# ==========================================

@dp.callback_query(F.data.in_({"balance:refresh", "balance:back"}))
async def balance_refresh_handler(callback: CallbackQuery):

    profile_text = await get_profile_text(
        callback.from_user.id
    )

    if profile_text is None:
        await callback.answer(
            "Пользователь не найден.",
            show_alert=True
        )
        return

    await callback.message.edit_text(
        profile_text,
        reply_markup=balance_keyboard()
    )

    await callback.answer("Баланс обновлён!")


# ==========================================
# БАЛАНС: ПОПОЛНЕНИЕ
# ==========================================

@dp.callback_query(F.data == "balance:top_up")
async def balance_top_up_handler(callback: CallbackQuery):

    text = (
        "💳 <b>Пополнение баланса NordKey</b>\n\n"
        "Выбери сумму, на которую хочешь пополнить счёт.\n\n"
        "💡 После подключения платёжной системы "
        "здесь появится возможность безопасной оплаты."
    )

    await callback.message.edit_text(
        text,
        reply_markup=deposit_amount_keyboard()
    )

    await callback.answer()


# ==========================================
# БАЛАНС: ВЫБОР СУММЫ
# ==========================================

@dp.callback_query(F.data.startswith("deposit:"))
async def deposit_amount_handler(callback: CallbackQuery):

    try:
        amount_rubles = int(
            callback.data.split(":")[1]
        )

    except (ValueError, IndexError):
        await callback.answer(
            "Некорректная сумма.",
            show_alert=True
        )
        return

    # Разрешаем только суммы, которые есть на клавиатуре.
    allowed_amounts = (100, 300, 500, 1000)

    if amount_rubles not in allowed_amounts:
        await callback.answer(
            "Недопустимая сумма.",
            show_alert=True
        )
        return

    text = (
        "💳 <b>Выбранная сумма</b>\n\n"
        f"Сумма пополнения: <b>{amount_rubles} ₽</b>\n\n"
        "⏳ <i>Платёжная система пока подключается.</i>\n\n"
        "Сейчас оплатить и зачислить средства ещё нельзя. "
        "Мы сообщим, когда оплата станет доступна."
    )

    await callback.message.edit_text(
        text,
        reply_markup=deposit_amount_keyboard()
    )

    await callback.answer(
        "Сумма выбрана."
    )


# ==========================================
# БАЛАНС: ИСТОРИЯ ОПЕРАЦИЙ
# ==========================================

@dp.callback_query(F.data == "balance:history")
async def balance_history_handler(callback: CallbackQuery):

    transactions = await get_transactions(
        telegram_id=callback.from_user.id,
        limit=10
    )

    if not transactions:
        text = (
            "📜 <b>История операций</b>\n\n"
            "Пока у тебя нет финансовых операций.\n\n"
            "<i>Здесь будут отображаться пополнения "
            "и списания за VPN.</i>"
        )

    else:
        text = "📜 <b>История операций NordKey</b>\n\n"

        for transaction in transactions:

            amount = format_money(
                transaction["amount"]
            )

            description = escape(
                transaction.get("description") or "Операция"
            )

            transaction_type = transaction.get(
                "transaction_type",
                ""
            )

            if transaction_type == "deposit":
                operation_icon = "🟢"
                operation_name = "Пополнение"
                amount_prefix = "+"

            elif transaction_type == "purchase":
                operation_icon = "🔴"
                operation_name = "Покупка"
                amount_prefix = "-"

            else:
                operation_icon = "💰"
                operation_name = "Операция"
                amount_prefix = ""

            created_at = format_registration_date(
                transaction.get("created_at")
            )

            text += (
                f"{operation_icon} <b>{operation_name}</b>\n"
                f"💵 Сумма: {amount_prefix}{amount}\n"
                f"📝 {description}\n"
                f"📅 {created_at}\n\n"
            )

    await callback.message.edit_text(
        text,
        reply_markup=history_keyboard()
    )

    await callback.answer()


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

    await init_db()

    logger.info("База данных подключена.")

    try:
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
