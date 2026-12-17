
import asyncio
import logging
from datetime import datetime, timezone
from html import escape

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import CommandStart
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton

from config import BOT_TOKEN

from database.db import (
    init_db,
    register_user,
    get_user,
    get_balance,
    get_transactions,
    get_tariffs,
    get_tariff,
    get_active_subscription,
    get_subscription_devices,
    purchase_tariff,
    has_used_start,
    StartAlreadyUsedError,
    PAID_TARIFF_CODES,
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

def format_subscription_date(date_string: str) -> str:
    """Форматирует дату подписки в формате ДД.ММ.ГГГГ."""

    try:
        date_object = datetime.fromisoformat(date_string)
        return date_object.strftime("%d.%m.%Y")

    except (ValueError, TypeError):
        return "Неизвестно"


def format_data_size(size_bytes: int) -> str:
    """Преобразует байты в удобный формат."""

    if size_bytes >= 1024 ** 3:
        return f"{size_bytes / (1024 ** 3):.2f} ГБ"

    if size_bytes >= 1024 ** 2:
        return f"{size_bytes / (1024 ** 2):.2f} МБ"

    if size_bytes >= 1024:
        return f"{size_bytes / 1024:.2f} КБ"

    return f"{size_bytes} Б"


def subscription_keyboard() -> InlineKeyboardMarkup:
    """Клавиатура управления подпиской."""

    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text="🔄 Обновить",
                callback_data="subscription:refresh"
            )
        ],
        [
            InlineKeyboardButton(
                text="🛒 Тарифы",
                callback_data="tariff:list"
            )
        ]
    ])


def subscription_empty_keyboard() -> InlineKeyboardMarkup:
    """Клавиатура, если подписки нет."""

    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text="🛒 Выбрать тариф",
                callback_data="tariff:list"
            )
        ]
    ])


async def get_subscription_text(telegram_id: int) -> str:
    """Формирует информацию об активной подписке."""

    subscription = await get_active_subscription(telegram_id)

    if subscription is None:
        return (
            "📦 <b>Моя подписка NordKey</b>\n\n"
            "🔴 <b>Активной подписки нет.</b>\n\n"
            "Выбери подходящий тариф, чтобы получить "
            "доступ к VPN NordKey."
        )

    # Название тарифа.
    tariff_name = escape(subscription["tariff_name"])

    # Даты подписки.
    started_at = format_subscription_date(
        subscription["started_at"]
    )

    expires_at = format_subscription_date(
        subscription["expires_at"]
    )

    # Оставшееся время.
    try:
        expiration_date = datetime.fromisoformat(
            subscription["expires_at"]
        )

        remaining_seconds = (
            expiration_date - datetime.now(timezone.utc)
        ).total_seconds()

        remaining_days = max(
            0,
            int((remaining_seconds + 86399) // 86400)
        )

        if remaining_seconds <= 0:
            remaining_text = "Подписка истекла"
        elif remaining_days == 1:
            remaining_text = "Остался 1 день"
        elif 2 <= remaining_days <= 4:
            remaining_text = f"Осталось {remaining_days} дня"
        else:
            remaining_text = f"Осталось {remaining_days} дней"

    except (ValueError, TypeError):
        remaining_text = "Неизвестно"

    # Использованный трафик.
    traffic_used = subscription.get("traffic_used_bytes") or 0
    traffic_limit = subscription.get("period_traffic_limit")

    if traffic_limit is None:
        traffic_text = (
            f"Использовано: {format_data_size(traffic_used)}\n"
            "Лимит: Без ограничений"
        )
    else:
        traffic_remaining = max(
            0,
            traffic_limit - traffic_used
        )

        traffic_percent = min(
            100,
            traffic_used / traffic_limit * 100
        ) if traffic_limit > 0 else 0

        traffic_text = (
            f"Использовано: {format_data_size(traffic_used)}\n"
            f"Осталось: {format_data_size(traffic_remaining)}\n"
            f"Лимит: {format_data_size(traffic_limit)}\n"
            f"Загрузка: {traffic_percent:.1f}%"
        )

    # Подключённые устройства.
    devices = await get_subscription_devices(telegram_id)

    devices_count = len(devices)
    device_limit = subscription["device_limit"]

    return (
        "📦 <b>Моя подписка NordKey</b>\n\n"

        "🟢 <b>Статус:</b> Активна\n"
        f"💎 <b>Тариф:</b> {tariff_name}\n\n"

        "<blockquote>"
        "📅 <b>Начало подписки</b>\n"
        f"{started_at}\n\n"
        "⏳ <b>Окончание подписки</b>\n"
        f"{expires_at}\n"
        f"🕒 {remaining_text}"
        "</blockquote>\n\n"

        "🌐 <b>Использование трафика</b>\n"
        f"{traffic_text}\n\n"

        "📱 <b>Устройства</b>\n"
        f"Подключено: {devices_count} из {device_limit}\n\n"

        "<i>Данные обновляются по информации из базы NordKey.</i>"
    )

def tariffs_keyboard(tariffs: list[dict]) -> InlineKeyboardMarkup:
    """Создаёт минималистичную inline-клавиатуру тарифов."""

    tariff_icons = {
        "START": "🔹",
        "STANDARD": "⚡️",
        "PREMIUM": "💎",
    }

    buttons = []

    for tariff in tariffs:
        code = tariff["code"].upper()
        name = tariff["name"]
        price = tariff["price"]

        icon = tariff_icons.get(code, "🔹")

        if price == 0:
            price_text = "Бесплатно"
        elif price % 100 == 0:
            rubles = price // 100
            price_text = f"{rubles:,}".replace(",", " ") + " ₽"
        else:
            price_text = format_money(price)

        buttons.append([
            InlineKeyboardButton(
                text=f"{icon} {name} — {price_text}",
                callback_data=f"tariff:select:{code}"
            )
        ])

    return InlineKeyboardMarkup(inline_keyboard=buttons)


def get_tariffs_text() -> str:
    """Формирует красивое описание тарифов NordKey."""

    return (
        "🛒 <b>Тарифы NordKey</b>\n\n"
        "Выбери подходящий план на <b>30 дней</b>. "
        "Подключение занимает 1 минуту:\n\n"

        "<blockquote>"
        "🔹 <b>START — Бесплатно</b>\n"
        "• 1 устройство\n"
        "• 10 ГБ трафика\n"
        "• Активация только один раз"
        "</blockquote>\n"

        "<blockquote>"
        "⚡️ <b>STANDARD — 300 ₽</b>\n"
        "• До 3 устройств\n"
        "• Безлимитный трафик"
        "</blockquote>\n"

        "<blockquote>"
        "💎 <b>PREMIUM — 1 500 ₽</b>\n"
        "• До 5 устройств\n"
        "• Безлимитный трафик + приоритет"
        "</blockquote>"
    )


def tariff_confirm_keyboard(tariff_code: str) -> InlineKeyboardMarkup:
    """Клавиатура подтверждения покупки выбранного тарифа."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Подтвердить покупку", callback_data=f"tariff:buy:{tariff_code}")],
        [InlineKeyboardButton(text="⬅️ К тарифам", callback_data="tariff:list")],
    ])


def tariff_description(tariff: dict) -> str:
    """Формирует описание тарифа из данных базы."""
    price = "Бесплатно" if tariff["price"] == 0 else format_money(tariff["price"])
    traffic = tariff.get("traffic_limit_bytes")
    if traffic:
        traffic_text = f"{traffic / (1024 ** 3):g} ГБ за период"
    else:
        traffic_text = "Без ограничений"

    server_access = {
        "basic": "Базовые серверы",
        "extended": "Расширенный выбор серверов",
        "all": "Все серверы NordKey",
    }.get(tariff.get("server_access"), "Серверы NordKey")

    return (
        f"📦 <b>{escape(tariff['name'])}</b>\n\n"
        f"💰 Стоимость: <b>{price}</b>\n"
        f"📅 Срок действия: <b>{tariff['duration_days']} дней</b>\n"
        f"📱 Устройства: <b>{tariff['device_limit']}</b>\n"
        f"🌐 Трафик: <b>{traffic_text}</b>\n"
        f"🗺 Доступ: <b>{server_access}</b>\n\n"
        "Нажми кнопку ниже, чтобы подтвердить покупку."
    )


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
    """Показывает тарифы, сохранённые в базе данных."""
    tariffs = await get_tariffs(active_only=True)

    if not tariffs:
        await message.answer(
            "❌ Сейчас нет доступных тарифов. Попробуй немного позже.",
            reply_markup=main_reply_keyboard()
        )
        return

    text = get_tariffs_text()
    await message.answer(text, reply_markup=tariffs_keyboard(tariffs))


@dp.callback_query(F.data == "tariff:list")
async def tariff_list_handler(callback: CallbackQuery):
    """Повторно показывает список доступных тарифов."""
    tariffs = await get_tariffs(active_only=True)
    if not tariffs:
        await callback.answer("Нет доступных тарифов.", show_alert=True)
        return

    text = get_tariffs_text()
    await callback.message.edit_text(text, reply_markup=tariffs_keyboard(tariffs))
    await callback.answer()


@dp.callback_query(F.data.startswith("tariff:select:"))
async def tariff_select_handler(callback: CallbackQuery):
    """Показывает подробности и запрашивает подтверждение покупки."""
    tariff_code = callback.data.split(":", 2)[2].upper()
    tariff = await get_tariff(tariff_code)

    if tariff is None or not tariff.get("is_active", 1):
        await callback.answer("Этот тариф сейчас недоступен.", show_alert=True)
        return

    if tariff_code == "START" and await has_used_start(callback.from_user.id):
        await callback.answer(str(StartAlreadyUsedError()), show_alert=True)
        return

    active_subscription = await get_active_subscription(callback.from_user.id)
    if active_subscription and active_subscription["tariff_code"] != tariff_code:
        if not (
            active_subscription["tariff_code"] == "START"
            and tariff_code in PAID_TARIFF_CODES
        ):
            await callback.answer(
                "У тебя уже есть активная подписка другого тарифа. Смена тарифа пока недоступна.",
                show_alert=True
            )
            return

    description = tariff_description(tariff)
    if (
        active_subscription
        and active_subscription["tariff_code"] == "START"
        and tariff_code in PAID_TARIFF_CODES
    ):
        description += (
            "\n\n⚠️ Оставшиеся дни START не переносятся. "
            "Платный тариф начнёт действовать сразу после покупки."
        )

    await callback.message.edit_text(
        description,
        reply_markup=tariff_confirm_keyboard(tariff_code)
    )
    await callback.answer()


@dp.callback_query(F.data.startswith("tariff:buy:"))
async def tariff_purchase_handler(callback: CallbackQuery):
    """Покупает тариф через атомарную функцию базы данных."""
    tariff_code = callback.data.split(":", 2)[2].upper()

    try:
        purchase = await purchase_tariff(
            telegram_id=callback.from_user.id,
            tariff_code=tariff_code
        )
    except StartAlreadyUsedError as error:
        await callback.answer(str(error), show_alert=True)
        return
    except ValueError as error:
        error_text = str(error)
        if "баланс" in error_text.lower() or "недостаточно" in error_text.lower():
            message_text = (
                "❌ <b>Недостаточно средств</b>\n\n"
                "Пополнить баланс пока нельзя: платёжная система ещё не подключена. "
                "Вернись позже или выбери START, если ещё не активировал его."
            )
        else:
            message_text = f"⚠️ <b>Не удалось оформить подписку</b>\n\n{escape(error_text)}"
        await callback.message.edit_text(
            message_text,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="⬅️ К тарифам", callback_data="tariff:list")
            ]])
        )
        await callback.answer("Покупка не выполнена.", show_alert=True)
        return
    except Exception:
        logger.exception("Ошибка при покупке тарифа %s пользователем %s", tariff_code, callback.from_user.id)
        await callback.message.edit_text(
            "❌ Произошла техническая ошибка. Средства не должны быть списаны. Попробуй ещё раз позже.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="⬅️ К тарифам", callback_data="tariff:list")
            ]])
        )
        await callback.answer("Техническая ошибка.", show_alert=True)
        return

    expires_text = format_subscription_date(purchase["expires_at"])
    tariff_name = escape(purchase["tariff_name"])
    await callback.message.edit_text(
        "🎉 <b>Подписка успешно оформлена!</b>\n\n"
        f"📦 Тариф: <b>{tariff_name}</b>\n"
        f"📅 Действует до: <b>{escape(expires_text)}</b>\n\n"
        "Спасибо, что выбираешь NordKey!",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="🛒 К тарифам", callback_data="tariff:list")
        ]])
    )
    await callback.answer("Подписка оформлена!")

# ==========================================
# КНОПКА: МОЯ ПОДПИСКА
# ==========================================

@dp.message(F.text == "📦 Моя подписка")
async def my_subscription_handler(message: Message):
    """Показывает информацию об активной подписке."""

    text = await get_subscription_text(
        message.from_user.id
    )

    subscription = await get_active_subscription(
        message.from_user.id
    )

    keyboard = (
        subscription_keyboard()
        if subscription
        else subscription_empty_keyboard()
    )

    await message.answer(
        text,
        reply_markup=keyboard
    )


@dp.callback_query(F.data == "subscription:refresh")
async def subscription_refresh_handler(callback: CallbackQuery):
    """Обновляет информацию о подписке."""

    text = await get_subscription_text(
        callback.from_user.id
    )

    subscription = await get_active_subscription(
        callback.from_user.id
    )

    keyboard = (
        subscription_keyboard()
        if subscription
        else subscription_empty_keyboard()
    )

    # Не редактируем сообщение, если данные не изменились.
    if callback.message.text != text:
        await callback.message.edit_text(
            text,
            reply_markup=keyboard
        )

    await callback.answer("Информация обновлена!")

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
