
import asyncio
from contextlib import suppress
import logging
import math
import os
from urllib.parse import urlencode
from datetime import datetime, timezone
from html import escape

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton, ReplyKeyboardRemove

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
    get_vpn_clients,
    get_admin_stats,
    get_admin_users,
    admin_credit_test_balance,
    create_promo,
    list_promos,
    disable_promo,
    redeem_promo,
    get_referral_summary,
    get_vpn_pending_users,
)

from services.xui import XUIConfig, XUIClient, XUIError, reality_link
from services.vpn import VPNService
from services.notices import notice_worker, referral_notice_worker
from services import operations as ops

from keyboards.inline import (
    balance_keyboard,
    deposit_amount_keyboard,
    history_keyboard,
    main_inline_keyboard,
    home_keyboard,
    referral_keyboard,
    menu_button,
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
# Ключ VPN и данные профиля допустимо показывать только в личном чате.
dp.message.filter(F.chat.type == "private")
dp.callback_query.filter(F.message.chat.type == "private")
vpn_service: VPNService | None = None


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

    for scale, unit in ((1024 ** 3, "ГБ"), (1024 ** 2, "МБ"), (1024, "КБ")):
        if size_bytes >= scale:
            number = f"{size_bytes / scale:.2f}".rstrip("0").rstrip(".").replace(".", ",")
            return f"{number} {unit}"
    return f"{size_bytes} Б"


def section_title(section: str) -> str:
    """Фирменная шапка для текстовых экранов Telegram."""
    return f"<b>NORDKEY</b>  /  {escape(section)}"


def progress_bar(used: int, limit: int, width: int = 12) -> str:
    """Компактная шкала с фиксированным числом сегментов."""
    fraction = min(1.0, max(0.0, used / limit)) if limit > 0 else 0.0
    filled = int(fraction * width)
    return "▓" * filled + "░" * (width - filled)


def days_remaining(expires_at: str) -> int | None:
    try:
        remaining = (
            datetime.fromisoformat(expires_at) - datetime.now(timezone.utc)
        ).total_seconds()
        return max(0, math.ceil(remaining / 86400))
    except (ValueError, TypeError):
        return None


def day_label(days: int | None) -> str:
    if days is None:
        return "Неизвестно"
    if days % 100 not in (11, 12, 13, 14):
        if days % 10 == 1:
            return f"{days} день"
        if days % 10 in (2, 3, 4):
            return f"{days} дня"
    return f"{days} дней"


async def edit_screen(callback: CallbackQuery, text: str, reply_markup: InlineKeyboardMarkup) -> None:
    """Повторное открытие того же экрана не вызывает ошибку Telegram."""
    try:
        await callback.message.edit_text(text, reply_markup=reply_markup)
    except TelegramBadRequest as error:
        if "message is not modified" not in str(error).lower():
            raise


async def get_home_text(telegram_id: int) -> str:
    user = await get_user(telegram_id)
    if user is None:
        return section_title("Главное меню") + "\n\nОтправь /start, чтобы создать профиль."
    name = escape(user["first_name"] or "друг")
    subscription = await get_active_subscription(telegram_id)
    if subscription:
        status = (
            f"🟢 <b>{escape(subscription['tariff_name'])}</b> · Активна\n"
            f"Осталось: <b>{day_label(days_remaining(subscription['expires_at']))}</b>\n"
            f"До {format_subscription_date(subscription['expires_at'])}"
        )
    else:
        status = "⚪ <b>Нет активной подписки</b>\nВыбери тариф, чтобы начать."
    return (
        "<b>NORDKEY</b>\n"
        "<i>Приватность без границ</i>\n\n"
        f"Привет, <b>{name}</b>!\n\n"
        f"<blockquote>{status}</blockquote>\n\n"
        f"Баланс  <b>{format_money(user['balance'])}</b>"
    )


def subscription_keyboard(tariff_code: str | None = None) -> InlineKeyboardMarkup:
    action = "Улучшить тариф" if tariff_code == "START" else "Продлить подписку"
    target = f"tariff:select:{tariff_code}" if tariff_code in PAID_TARIFF_CODES else "tariff:list"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔑 Получить VPN-ключ", callback_data="vpn:key")],
        [InlineKeyboardButton(text=action, callback_data=target)],
        [
            InlineKeyboardButton(text="Устройства", callback_data="subscription:devices"),
            InlineKeyboardButton(text="↻ Обновить", callback_data="subscription:refresh"),
        ],
        [menu_button()],
    ])


def subscription_empty_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Выбрать тариф", callback_data="tariff:list")],
        [menu_button()],
    ])


async def get_subscription_text(telegram_id: int, subscription: dict | None = None) -> str:
    """Карточка NordKey: срок, лимиты, текущий трафик."""
    if subscription is None:
        subscription = await get_active_subscription(telegram_id)
    if subscription is None:
        return (
            section_title("Подписка") + "\n\n"
            "⚪ <b>Нет активной подписки</b>\n\n"
            "Выбери тариф, чтобы получить доступ к NordKey."
        )

    tariff_name = escape(subscription["tariff_name"])
    started_at = format_subscription_date(subscription["started_at"])
    expires_at = format_subscription_date(subscription["expires_at"])
    remaining_text = day_label(days_remaining(subscription["expires_at"]))

    traffic_used = subscription.get("traffic_used_bytes") or 0
    traffic_limit = subscription.get("period_traffic_limit")
    traffic_title = "Трафик за период"
    measured = None
    if vpn_service is not None:
        target = vpn_service.client.config.inbounds.get(subscription["tariff_code"])
        remote = next((row for row in await get_vpn_clients(telegram_id)
                       if row["inbound_id"] == target and row["enabled"]), None)
        measured = await ops.snapshot(remote["client_id"]) if remote else None
        traffic_used = measured["used"] if measured else None
        traffic_limit = subscription.get("traffic_limit_bytes")
        traffic_title = "Трафик VPN-ключа"
    if traffic_used is None:
        traffic_text = "Ожидает синхронизации с VPN-сервером"
    elif vpn_service is None and subscription.get("period_id") is None:
        traffic_text = "Данные текущего периода недоступны"
    elif traffic_limit is None:
        traffic_text = f"<b>Безлимит</b>\nИспользовано {format_data_size(traffic_used)}"
    else:
        percent = min(100, max(0, traffic_used / traffic_limit * 100)) if traffic_limit > 0 else 0
        traffic_text = (
            f"<b>{format_data_size(traffic_used)}</b> / {format_data_size(traffic_limit)}\n"
            f"<code>{progress_bar(traffic_used, traffic_limit)}</code>  {percent:.0f}%\n"
            f"Доступно {format_data_size(max(0, traffic_limit - traffic_used))}"
        )

    if measured:
        stamp = datetime.fromisoformat(measured["measured_at"])
        traffic_text += f"\n<i>Замер: {stamp.strftime('%d.%m %H:%M')} UTC</i>"
        if (datetime.now(timezone.utc) - stamp).total_seconds() > 600:
            traffic_text += "\n<i>Данные могут быть устаревшими.</i>"
        if traffic_limit and traffic_used >= traffic_limit:
            traffic_text += "\n⚠️ Лимит исчерпан"
    devices = await get_subscription_devices(telegram_id)
    return (
        section_title("Подписка") + "\n\n"
        f"🟢 <b>{tariff_name}</b>  ·  Активна\n\n"
        "<blockquote>"
        f"Осталось  <b>{remaining_text}</b>\n"
        f"Начало  {started_at}\n"
        f"До  <b>{expires_at}</b>"
        "</blockquote>\n\n"
        f"<b>{traffic_title}</b>\n{traffic_text}\n\n"
        + (
            f"<b>Одновременные IP</b>\nДо {subscription['device_limit']}"
            if vpn_service is not None else
            f"<b>Устройства</b>\n{len(devices)} из {subscription['device_limit']}"
        )
    )


TARIFF_ICONS = {"START": "◇", "STANDARD": "◆", "PREMIUM": "✦"}
SERVER_ACCESS_LABELS = {
    "basic": "VPN-сервер — Нидерланды",
    "extended": "VPN-сервер — Нидерланды",
    "all": "VPN-сервер — Нидерланды",
}


def format_tariff_price(price: int) -> str:
    if price == 0:
        return "Бесплатно"
    if price % 100 == 0:
        return f"{price // 100:,}".replace(",", " ") + " ₽"
    return format_money(price)


def tariff_traffic(tariff: dict) -> str:
    limit = tariff.get("traffic_limit_bytes")
    return "Безлимит" if limit is None else format_data_size(limit)


def tariffs_keyboard(tariffs: list[dict], used_start: bool = False) -> InlineKeyboardMarkup:
    buttons = []
    for tariff in tariffs:
        code = tariff["code"].upper()
        if code == "START" and used_start:
            continue
        buttons.append([InlineKeyboardButton(
            text=f"{TARIFF_ICONS.get(code, '◇')} {tariff['name']} — {format_tariff_price(tariff['price'])}",
            callback_data=f"tariff:select:{code}",
        )])
    buttons.append([menu_button()])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def get_tariffs_text(tariffs: list[dict], used_start: bool = False) -> str:
    """Карточки отражают актуальные цены и лимиты из БД."""
    cards = []
    for tariff in tariffs:
        code = tariff["code"].upper()
        name = escape(tariff["name"])
        price = format_tariff_price(tariff["price"])
        access = SERVER_ACCESS_LABELS.get(tariff.get("server_access"), "Серверы NordKey")
        suffix = ""
        if code == "START":
            suffix = "\n<i>Уже активирован</i>" if used_start else "\n<i>Только одна активация</i>"
        elif code == "STANDARD":
            suffix = "\n<i>Для ежедневного использования</i>"
        cards.append(
            "<blockquote>"
            f"{TARIFF_ICONS.get(code, '◇')} <b>{name}</b>\n"
            f"<b>{price}</b>  /  {day_label(tariff['duration_days'])}\n"
            f"Одновременные IP: {tariff['device_limit']} · {tariff_traffic(tariff)}\n"
            f"{access}{suffix}"
            "</blockquote>"
        )
    return section_title("Тарифы") + "\n\n" + "\n\n".join(cards)


def tariff_confirm_keyboard(tariff_code: str) -> InlineKeyboardMarkup:
    action = "Активировать бесплатно" if tariff_code == "START" else "Подтвердить покупку"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=action, callback_data=f"tariff:buy:{tariff_code}")],
        [InlineKeyboardButton(text="‹ К тарифам", callback_data="tariff:list"), menu_button()],
    ])


def tariff_description(tariff: dict) -> str:
    code = tariff["code"].upper()
    access = SERVER_ACCESS_LABELS.get(tariff.get("server_access"), "Серверы NordKey")
    extra = "\n\n<i>START доступен только один раз.</i>" if code == "START" else ""
    return (
        section_title("Тариф") + "\n\n"
        f"{TARIFF_ICONS.get(code, '◇')} <b>{escape(tariff['name'])}</b>\n"
        f"<b>{format_tariff_price(tariff['price'])}</b>  /  {day_label(tariff['duration_days'])}\n\n"
        "<blockquote>"
        f"Одновременные IP  {tariff['device_limit']}\n"
        f"Трафик  {tariff_traffic(tariff)}\n"
        f"Доступ  {access}"
        "</blockquote>" + extra
    )


async def get_profile_text(telegram_id: int) -> str | None:
    user = await get_user(telegram_id)
    if user is None:
        return None
    name = escape(user["first_name"] or "Не указано")
    username = f"@{escape(user['username'])}" if user["username"] else "Не указан"
    subscription = await get_active_subscription(telegram_id)
    if subscription:
        status = (
            f"🟢 <b>{escape(subscription['tariff_name'])}</b> · Активна\n"
            f"До <b>{format_subscription_date(subscription['expires_at'])}</b>"
            f" · {day_label(days_remaining(subscription['expires_at']))}"
        )
    else:
        status = "⚪ Нет активной подписки"
    return (
        section_title("Профиль") + "\n\n"
        f"👤 <b>{name}</b>\n"
        f"{username}\n\n"
        "<blockquote>💳 <b>Баланс</b>\n"
        f"<b>{format_money(user['balance'])}</b></blockquote>\n\n"
        "<b>🛡 Подписка</b>\n"
        f"{status}\n\n"
        "<b>Аккаунт</b>\n"
        f"Telegram ID: <code>{telegram_id}</code>\n"
        f"В NordKey с {format_registration_date(user['created_at'])}"
    )

# ==========================================
# КОМАНДА /START
# ==========================================

@dp.message(CommandStart())
async def start_handler(message: Message):
    if message.chat.type != "private" or message.from_user is None:
        return

    telegram_id = message.from_user.id
    username = message.from_user.username
    first_name = message.from_user.first_name

    args = (message.text or "").split(maxsplit=1)
    payload = args[1].strip() if len(args) == 2 else ""
    referral_token = payload.removeprefix("ref_") if payload.startswith("ref_") else None
    await register_user(
        telegram_id=telegram_id,
        username=username,
        first_name=first_name,
        referral_token=referral_token,
    )
    await show_home(message, telegram_id)


async def show_home(message: Message, telegram_id: int) -> None:
    # Telegram требует отдельного сообщения для ReplyKeyboardRemove:
    # нельзя одновременно удалить ReplyKeyboard и приложить inline-кнопки.
    await message.answer("Меню NordKey", reply_markup=ReplyKeyboardRemove())
    await message.answer(await get_home_text(telegram_id), reply_markup=main_inline_keyboard())


@dp.message(Command("menu"))
async def menu_handler(message: Message):
    await show_home(message, message.from_user.id)


@dp.callback_query(F.data == "menu:home")
async def home_handler(callback: CallbackQuery):
    await edit_screen(
        callback, await get_home_text(callback.from_user.id), main_inline_keyboard()
    )
    await callback.answer()


# ==========================================
# КНОПКА: КУПИТЬ VPN
# ==========================================

async def referral_screen(telegram_id: int) -> tuple[str, InlineKeyboardMarkup]:
    stats = await get_referral_summary(telegram_id)
    if stats is None:
        return section_title("Приглашения") + "\n\nСначала отправь /start.", home_keyboard()
    me = await bot.me()
    link = f"https://t.me/{me.username}?start=ref_{stats['token']}"
    share = "https://t.me/share/url?" + urlencode({"url": link, "text": "Приглашаю в NordKey VPN"})
    text = (
        section_title("Приглашения") + "\n\n"
        "Приглашай друзей по своей персональной ссылке.\n\n"
        f"<blockquote>Приглашено: <b>{stats['invited']}</b>\n"
        f"Получено бонусов: <b>{stats['rewarded']}</b>\n"
        f"Бонусных дней: <b>{stats['reward_days']}</b>\n"
        f"Без начисленного бонуса: <b>{stats['invited'] - stats['rewarded']}</b></blockquote>\n\n"
        "<b>+3 дня</b> после первой реальной покупки каждого нового друга.\n"
        "Пока система оплаты не подключена, приглашения учитываются, но бонусы ещё не начисляются. "
        "START, промокоды и тестовый баланс не дают реферальный бонус.\n\n"
        "Твоя ссылка:\n"
        f"<code>{escape(link)}</code>"
    )
    return text, referral_keyboard(share)


@dp.message(Command("referral"))
async def referral_handler(message: Message):
    if message.chat.type != "private" or message.from_user is None:
        return
    text, keyboard = await referral_screen(message.from_user.id)
    await message.answer(text, reply_markup=keyboard)


@dp.callback_query(F.data == "profile:referral")
async def referral_callback(callback: CallbackQuery):
    if callback.message.chat.type != "private":
        return
    text, keyboard = await referral_screen(callback.from_user.id)
    await edit_screen(callback, text, keyboard)
    await callback.answer()


async def tariff_screen(telegram_id: int) -> tuple[str, InlineKeyboardMarkup]:
    tariffs = await get_tariffs(active_only=True)
    if not tariffs:
        return section_title("Тарифы") + "\n\nНет доступных тарифов.", home_keyboard()
    used_start = await has_used_start(telegram_id)
    return get_tariffs_text(tariffs, used_start), tariffs_keyboard(tariffs, used_start)


@dp.callback_query(F.data == "tariff:list")
async def tariff_list_handler(callback: CallbackQuery):
    text, keyboard = await tariff_screen(callback.from_user.id)
    await edit_screen(callback, text, keyboard)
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

    await edit_screen(callback, description, tariff_confirm_keyboard(tariff_code))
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
        await edit_screen(
            callback,
            message_text,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="‹ К тарифам", callback_data="tariff:list")],
                [menu_button()],
            ])
        )
        await callback.answer("Покупка не выполнена.", show_alert=True)
        return
    except Exception:
        logger.exception("Ошибка при покупке тарифа %s пользователем %s", tariff_code, callback.from_user.id)
        await edit_screen(
            callback,
            "❌ Произошла техническая ошибка. Средства не должны быть списаны. Попробуй ещё раз позже.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="‹ К тарифам", callback_data="tariff:list")],
                [menu_button()],
            ])
        )
        await callback.answer("Техническая ошибка.", show_alert=True)
        return

    expires_text = format_subscription_date(purchase["expires_at"])
    tariff_name = escape(purchase["tariff_name"])
    await callback.answer("Подписка оформлена!")
    await edit_screen(
        callback,
        section_title("Подписка") + "\n\n"
        "✓ <b>Подписка оформлена</b>\n\n"
        f"<blockquote><b>{tariff_name}</b>\n"
        f"Действует до  <b>{escape(expires_text)}</b></blockquote>\n\n"
        + ("Готовим VPN-ключ…" if vpn_service else "Выдача ключей пока не настроена."),
        reply_markup=vpn_key_keyboard()
    )
    if vpn_service:
        await show_vpn_key(callback)


def vpn_key_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔑 Получить VPN-ключ", callback_data="vpn:key")],
        [InlineKeyboardButton(text="‹ К подписке", callback_data="subscription:refresh")],
        [menu_button()],
    ])


async def show_vpn_key(callback: CallbackQuery) -> None:
    telegram_id = callback.from_user.id
    # Дополнительная проверка в месте выдачи секрета (поверх фильтров Dispatcher).
    if callback.message.chat.type != "private":
        return
    if vpn_service is None:
        text = section_title("VPN-ключ") + "\n\nВыдача ключей ещё не настроена."
    else:
        try:
            link = await vpn_service.sync_user(telegram_id)
        except XUIError:
            text = (
                section_title("VPN-ключ") + "\n\n"
                "Ключ пока не готов: VPN-сервер временно недоступен "
                "или ожидает настройки.\n\n"
                "Если подписка уже оформлена, повторная попытка бесплатна."
            )
        except Exception:
            logger.error("Ошибка подготовки ключа VPN.")
            text = section_title("VPN-ключ") + "\n\nНе удалось подготовить ключ. Повтори попытку позже."
        else:
            if link is None:
                text = section_title("VPN-ключ") + "\n\nАктивной подписки нет."
            else:
                text = (
                    section_title("VPN-ключ") + "\n\n"
                    "✓ <b>Ключ готов</b>\n\n"
                    f"<code>{escape(link)}</code>\n\n"
                    "Нажми на ключ, чтобы скопировать его, и импортируй "
                    "в приложение с поддержкой VLESS + REALITY.\n"
                    "<i>Не передавай ключ другим пользователям.</i>"
                )
    await edit_screen(callback, text, vpn_key_keyboard())


@dp.callback_query(F.data == "vpn:key")
async def vpn_key_handler(callback: CallbackQuery):
    await callback.answer()
    await show_vpn_key(callback)


# ==========================================
# КНОПКА: МОЯ ПОДПИСКА
# ==========================================

async def subscription_screen(telegram_id: int) -> tuple[str, InlineKeyboardMarkup]:
    subscription = await get_active_subscription(telegram_id)
    text = await get_subscription_text(telegram_id, subscription)
    keyboard = (
        subscription_keyboard(subscription["tariff_code"])
        if subscription else subscription_empty_keyboard()
    )
    return text, keyboard


@dp.callback_query(F.data == "subscription:refresh")
async def subscription_refresh_handler(callback: CallbackQuery):
    await callback.answer()
    if vpn_service is not None:
        try:
            uid = callback.from_user.id
            sub = await get_active_subscription(uid)
            if sub:
                target = vpn_service.client.config.inbounds.get(sub["tariff_code"])
                identity = next((r for r in await get_vpn_clients(uid)
                    if r["inbound_id"] == target and r["enabled"]
                    and r["synced_expires_at"] == sub["expires_at"]), None)
                if identity:
                    # Обычное обновление экрана не меняет конфигурацию Xray.
                    measured = await ops.snapshot(identity["client_id"])
                    if not measured or (datetime.now(timezone.utc) -
                            datetime.fromisoformat(measured["measured_at"])).total_seconds() >= 30:
                        used = await vpn_service.client.traffic(identity["email"])
                        await ops.save_snapshot(identity["client_id"], used)
                else:
                    await vpn_service.sync_user(uid)
        except XUIError:
            pass
    text, keyboard = await subscription_screen(callback.from_user.id)
    await edit_screen(callback, text, keyboard)


@dp.callback_query(F.data == "subscription:devices")
async def devices_handler(callback: CallbackQuery):
    uid = callback.from_user.id
    subscription = await get_active_subscription(uid)
    if subscription is None:
        await callback.answer("Нет активной подписки.", show_alert=True)
        return
    if vpn_service is not None:
        target = vpn_service.client.config.inbounds.get(subscription["tariff_code"])
        identity = next((r for r in await get_vpn_clients(uid) if r["inbound_id"] == target and r["enabled"]), None)
        state = "Настроен" if identity and identity["synced_expires_at"] == subscription["expires_at"] else "Ожидает синхронизации"
        text = (
            section_title("Подключения") + "\n\n"
            f"Тариф: <b>{escape(subscription['tariff_code'])}</b>\n"
            f"Ключ: {state} (по данным бота)\n"
            f"До <b>{subscription['device_limit']}</b> одновременных IP-адресов.\n\n"
            "Один ключ можно импортировать на свои устройства. "
            "Ограничение IP не является точным подсчётом физических устройств."
        )
        await edit_screen(callback, text, InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="‹ К подписке", callback_data="subscription:refresh")],
            [menu_button()],
        ]))
        await callback.answer()
        return
    devices = await get_subscription_devices(uid)
    lines = [
        section_title("Устройства"), "",
        f"<b>{len(devices)} из {subscription['device_limit']}</b> подключено",
        f"<code>{progress_bar(len(devices), subscription['device_limit'])}</code>",
        "",
    ]
    if devices:
        for index, device in enumerate(devices[:20], 1):
            label = escape(str(device.get("label") or f"Устройство {index}")[:80])
            lines.append(f"● {label}")
        if len(devices) > 20:
            lines.append(f"… и ещё {len(devices) - 20}")
    else:
        lines.append("Пока нет подключённых устройств.")
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="‹ К подписке", callback_data="subscription:refresh")],
        [menu_button()],
    ])
    await edit_screen(callback, "\n".join(lines), keyboard)
    await callback.answer()


# ==========================================
# КНОПКА: ПРОФИЛЬ
# ==========================================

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

    await edit_screen(
        callback,
        profile_text,
        reply_markup=balance_keyboard()
    )

    await callback.answer("Обновлено" if callback.data == "balance:refresh" else None)


# ==========================================
# БАЛАНС: ПОПОЛНЕНИЕ
# ==========================================

@dp.callback_query(F.data == "balance:top_up")
async def balance_top_up_handler(callback: CallbackQuery):

    text = (
        section_title("Пополнение") + "\n\n"
        "Выбери сумму, на которую хочешь пополнить счёт.\n\n"
        "💡 После подключения платёжной системы "
        "здесь появится возможность безопасной оплаты."
    )

    await edit_screen(
        callback,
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
        section_title("Пополнение") + "\n\n"
        f"Сумма пополнения: <b>{amount_rubles} ₽</b>\n\n"
        "⏳ <i>Платёжная система пока подключается.</i>\n\n"
        "Сейчас оплатить и зачислить средства ещё нельзя. "
        "Мы сообщим, когда оплата станет доступна."
    )

    await edit_screen(
        callback,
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
            section_title("История") + "\n\n"
            "Пока у тебя нет финансовых операций.\n\n"
            "<i>Здесь будут отображаться пополнения "
            "и списания за VPN.</i>"
        )

    else:
        text = section_title("История") + "\n\n"

        for transaction in transactions:

            amount = format_money(
                transaction["amount"]
            )

            description = escape(
                (transaction.get("description") or "Операция")[:200]
            )

            transaction_type = transaction.get(
                "transaction_type",
                ""
            )

            if transaction_type == "test_debit":
                operation_icon = "🧪"
                operation_name = "Тестовое списание"
                amount_prefix = "−"

            elif transaction_type == "test_credit":

                operation_icon = "🧪"
                operation_name = "Тестовое начисление (не платёж)"
                amount_prefix = "+"

            elif transaction_type == "deposit":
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
                f"{operation_icon} <b>{amount_prefix}{amount}</b>  ·  {operation_name}\n"
                f"{description}\n"
                f"{created_at}\n\n"
            )

    await edit_screen(
        callback,
        text,
        reply_markup=history_keyboard()
    )

    await callback.answer()


# ==========================================
# ИНФОРМАЦИОННЫЕ ЭКРАНЫ
# ==========================================

INFO_TEXTS = {
    "help": section_title("Помощь") + "\n\n"
        "1. Открой «Моя подписка» → «Получить VPN-ключ».\n"
        "2. Установи клиент с поддержкой VLESS + REALITY: Happ (Android/iOS) или v2rayN (Windows/macOS).\n"
        "3. Скопируй ключ, в приложении выбери импорт из буфера обмена.\n"
        "4. Подключись и разреши VPN-конфигурацию, если система попросит.\n\n"
        "Если соединение не работает, отключи другой VPN, проверь срок подписки и повтори импорт.\n"
        "<i>Не отправляй VPN-ключ в общий чат и никому не передавай его.</i>",
    "support": section_title("Поддержка") + "\n\n"
        "Связь с оператором в разработке.",
    "language": section_title("Язык") + "\n\n"
        "<b>Русский</b> · текущий язык\n\n"
        "Другие языки пока недоступны.",
    "about": section_title("О сервисе") + "\n\n"
        "NordKey — VPN-сервис на базе VLESS.\n"
        "<i>Приватность без границ.</i>",
}


@dp.callback_query(F.data.in_({"menu:help", "menu:support", "menu:language", "menu:about"}))
async def info_handler(callback: CallbackQuery):
    section = callback.data.split(":", 1)[1]
    await edit_screen(callback, INFO_TEXTS[section], home_keyboard())
    await callback.answer()


# Удаляем устаревшую клавиатуру даже у тех, кто нажал старую кнопку
# до выполнения /start или /menu. Старые разделы больше не открываются.
@dp.message(F.text.in_({
    "🛒 Купить VPN", "👤 Профиль", "❓ Помощь", "🎧 Поддержка",
    "🌐 Сменить язык", "ℹ️ О нас", "📦 Моя подписка",
}))
async def remove_legacy_keyboard(message: Message):
    await show_home(message, message.from_user.id)


# ==========================================
# ЗАПУСК ПРИЛОЖЕНИЯ
# ==========================================

def is_owner(telegram_id: int) -> bool:
    raw = os.getenv("ADMIN_TELEGRAM_ID", "").strip()
    return raw.isascii() and raw.isdecimal() and int(raw) > 0 and int(raw) == telegram_id


@dp.message(Command("myid"))
async def myid_handler(message: Message):
    if message.chat.type == "private" and message.from_user is not None:
        await message.answer(f"Твой Telegram ID: <code>{message.from_user.id}</code>")


@dp.message(Command("admin"))
async def admin_handler(message: Message):
    if message.chat.type != "private" or message.from_user is None:
        return
    if not is_owner(message.from_user.id):
        await message.answer("Команда недоступна.")
        return
    stats = await get_admin_stats()
    active = stats["active"]
    pending = (len(await get_vpn_pending_users(vpn_service.client.config.inbounds))
               if vpn_service is not None else None)
    backend = "Включена" if vpn_service is not None else "Отключена"
    notifications = "Включены" if os.getenv("NOTIFICATIONS_ENABLED", "false").strip().lower() in {"1", "true", "yes"} else "Отключены"
    lines = [
        section_title("Администрирование"),
        "",
        f"Пользователи: <b>{stats['users']}</b>",
        f"Активные подписки: <b>{sum(active.values())}</b>",
        *[f"• {code}: {active.get(code, 0)}" for code in ("START", "STANDARD", "PREMIUM")],
        f"Истёкшие подписки (история): {stats['expired']}",
        f"Реферальные регистрации: {stats['referrals']}",
        "",
        f"Ключи отмечены активными в БД: {stats['vpn_enabled']}",
        f"Интеграция 3X-UI: {backend}",
        f"Ожидают синхронизации: {pending if pending is not None else 'нет данных'}",
        f"Уведомления: {notifications}",
        "",
        "<i>Данные SQLite; доступность VPN и фактическую нагрузку проверяй в 3X-UI.</i>",
        "",
        "/admin_users — список пользователей",
        "/admin_user ID — карточка пользователя",
        "/admin_sync ID — синхронизировать доступ по базе",
        "/admin_credit ID RUB CONFIRM — тестовый баланс (при включении)",
        "/admin_promo CODE ТАРИФ ДНИ ЛИМИТ — создать промокод",
        "/admin_promos — список промокодов",
        "/admin_promo_off CODE — отключить код",
        "/admin_find ИМЯ — поиск",
        "/admin_extend ID ДНИ CONFIRM — продлить платный тариф",
        "/admin_revoke ID CONFIRM — отключить подписку без возврата средств",
        "/admin_debit ID RUB CONFIRM — тестовое списание",
        "/admin_broadcast ALL ТЕКСТ — предпросмотр рассылки",
        "/admin_broadcast_status ID — отчёт",
        "/admin_backup — локальная резервная копия",
        "/admin_referrals — сводка приглашений",
    ]
    await message.answer("\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Пользователи", callback_data="owner:users"),
         InlineKeyboardButton(text="Промокоды", callback_data="owner:promos")],
        [InlineKeyboardButton(text="Приглашения", callback_data="owner:referrals"),
         InlineKeyboardButton(text="Резервные копии", callback_data="owner:backup")],
        [InlineKeyboardButton(text="Рассылки", callback_data="owner:broadcast")],
    ]))


async def require_owner(message: Message) -> bool:
    if message.chat.type != "private" or message.from_user is None:
        return False
    if not is_owner(message.from_user.id):
        await message.answer("Команда недоступна.")
        return False
    return True


def admin_number(value: str, maximum: int = 2**63 - 1) -> int | None:
    if not value.isascii() or not value.isdecimal() or len(value) > 19:
        return None
    number = int(value)
    return number if 0 < number <= maximum else None


@dp.message(Command("admin_users"))
async def admin_users_handler(message: Message):
    if not await require_owner(message):
        return
    args = (message.text or "").split()
    page = 1 if len(args) == 1 else admin_number(args[1], 100000) if len(args) == 2 else None
    if page is None:
        await message.answer("Формат: /admin_users [номер страницы]")
        return
    users, total = await get_admin_users(page)
    pages = max(1, (total + 9) // 10)
    if page > pages:
        await message.answer(f"Такой страницы нет. Всего страниц: {pages}.")
        return
    lines = [section_title("Пользователи"), f"Страница {page}/{pages} · всего {total}", ""]
    for user in users:
        name = escape(str(user["first_name"] or "Без имени")[:80])
        uname = escape(str(user["username"] or "")[:64])
        lines.append(f"<b>{name}</b>" + (f" · @{uname}" if uname else ""))
        lines.append(f"ID: <code>{user['telegram_id']}</code>")
    lines += ["", "/admin_user ID — подробности"]
    if page < pages:
        lines.append(f"Следующая: /admin_users {page + 1}")
    if page > 1:
        lines.append(f"Предыдущая: /admin_users {page - 1}")
    await message.answer("\n".join(lines))


@dp.message(Command("admin_user"))
async def admin_user_handler(message: Message):
    if not await require_owner(message):
        return
    args = (message.text or "").split()
    uid = admin_number(args[1]) if len(args) == 2 else None
    if uid is None:
        await message.answer("Формат: /admin_user ID")
        return
    user = await get_user(uid)
    if user is None:
        await message.answer("Пользователь не найден.")
        return
    subscription = await get_active_subscription(uid)
    clients = await get_vpn_clients(uid)
    name = escape(str(user["first_name"] or "Без имени")[:80])
    lines = [section_title("Пользователь"), f"<b>{name}</b> · <code>{uid}</code>",
             f"Баланс: {format_money(user['balance'])}",
             f"START использован: {'да' if await has_used_start(uid) else 'нет'}", ""]
    if subscription:
        lines.extend([f"Тариф: <b>{escape(subscription['tariff_code'])}</b>",
                      f"До: {format_subscription_date(subscription['expires_at'])}",
                      f"Одновременные IP: {subscription['device_limit']}"])
    else:
        lines.append("Активной подписки нет.")
    lines.append("")
    lines.append(f"Ключи отмечены активными в БД: {sum(bool(c['enabled']) for c in clients)}")
    for row in clients[:10]:
        lines.append(f"• inbound {row['inbound_id']}: "
                     + ("активен в БД" if row["enabled"] else "отключён в БД"))
    lines += ["", f"/admin_sync {uid} — сверить доступ с подпиской"]
    await message.answer("\n".join(lines))


@dp.message(Command("admin_sync"))
async def admin_sync_handler(message: Message):
    if not await require_owner(message):
        return
    args = (message.text or "").split()
    uid = admin_number(args[1]) if len(args) == 2 else None
    if uid is None:
        await message.answer("Формат: /admin_sync ID")
        return
    if await get_user(uid) is None:
        await message.answer("Пользователь не найден.")
        return
    if vpn_service is None:
        await message.answer("Интеграция 3X-UI отключена.")
        return
    try:
        # Не показываем владельцу VLESS-ключи других пользователей.
        await vpn_service.sync_user(uid)
    except XUIError:
        await message.answer("Синхронизация пока не выполнена. Фоновая задача повторит попытку.")
    except Exception:
        logger.warning("Ошибка административной синхронизации.")
        await message.answer("Временная ошибка синхронизации.")
    else:
        await message.answer("Синхронизация завершена. Срок и баланс не изменены.")


@dp.message(Command("admin_credit"))
async def admin_credit_handler(message: Message):
    if not await require_owner(message):
        return
    if os.getenv("ADMIN_TEST_CREDIT_ENABLED", "false").strip().lower() not in {"1","true","yes"}:
        await message.answer("Тестовые начисления отключены.")
        return
    args = (message.text or "").split()
    uid = admin_number(args[1]) if len(args) == 4 else None
    rubles = admin_number(args[2], 10000) if len(args) == 4 else None
    if uid is None or rubles is None or args[3] != "CONFIRM":
        await message.answer("Формат: /admin_credit ID РУБЛИ CONFIRM (1–10000). Только тестовые средства.")
        return
    try:
        applied = await admin_credit_test_balance(message.from_user.id, uid, rubles*100,
                                                 f"{message.from_user.id}:{message.message_id}")
    except ValueError as error:
        await message.answer(escape(str(error)))
        return
    await message.answer(f"Тестовый баланс +{rubles} ₽ начислен. Это не реальная оплата." if applied else "Команда уже обработана.")


@dp.message(Command("admin_promo"))
async def admin_promo_handler(message: Message):
    if not await require_owner(message):
        return
    args = (message.text or "").split()
    days = admin_number(args[3], 365) if len(args) == 5 else None
    count = admin_number(args[4], 10000) if len(args) == 5 else None
    if days is None or count is None:
        await message.answer("Формат: /admin_promo CODE STANDARD ДНИ ЛИМИТ (или PREMIUM)")
        return
    try:
        code = await create_promo(args[1], args[2], days, count)
    except ValueError as error:
        await message.answer(escape(str(error)))
        return
    await message.answer(f"Промокод <code>{escape(code)}</code> создан: {args[2].upper()}, {days} дн., до {count} активаций.")


@dp.message(Command("admin_promos"))
async def admin_promos_handler(message: Message):
    if not await require_owner(message):
        return
    rows = await list_promos()
    lines = [section_title("Промокоды"), "", "Последние 20 кодов:"]
    for row in rows:
        lines.append(f"<code>{escape(row['code'])}</code> · {row['tariff_code']} · {row['days']} дн. · {row['used']}/{row['max_uses']} · {'вкл.' if row['enabled'] else 'выкл.'}")
    if not rows:
        lines.append("Промокодов пока нет.")
    await message.answer("\n".join(lines))


@dp.message(Command("admin_promo_off"))
async def admin_promo_off_handler(message: Message):
    if not await require_owner(message):
        return
    args = (message.text or "").split()
    if len(args) != 2:
        await message.answer("Формат: /admin_promo_off CODE")
        return
    try:
        changed = await disable_promo(args[1])
    except ValueError as error:
        await message.answer(escape(str(error)))
        return
    await message.answer("Новые активации отключены; выданные дни сохраняются." if changed else "Код не найден или уже отключён.")


@dp.message(Command("promo"))
async def redeem_promo_handler(message: Message):
    if message.chat.type != "private" or message.from_user is None:
        return
    args = (message.text or "").split()
    if len(args) != 2:
        await message.answer("Чтобы активировать промокод, отправь /promo КОД.")
        return
    try:
        result = await redeem_promo(message.from_user.id, args[1])
    except ValueError as error:
        await message.answer(escape(str(error)))
        return
    # SQLite уже обновлена; VPN worker или кнопка ключа подхватит изменение.
    await message.answer(
        section_title("Промокод") + f"\n\n✓ <b>{result['tariff_code']}</b> · +{day_label(result['days'])}\nДоступ до {format_subscription_date(result['expires_at'])}\n\nПолучить обновлённый VPN-ключ можно по кнопке ниже.",
        reply_markup=vpn_key_keyboard()
    )



async def referral_admin_text():
    async with ops.db.db_connection() as conn:
        cur = await conn.execute("""
            SELECT COUNT(*), COUNT(DISTINCT inviter_id), COUNT(awarded_at),
                   COALESCE(SUM(reward_days),0) FROM referral_invites
        """)
        count, owners, rewarded, days = await cur.fetchone()
    return (section_title("Приглашения") + f"\n\nРегистрации: <b>{count}</b>\nПригласившие: {owners}"
            f"\nС бонусом: {rewarded}\nБез бонуса: {count-rewarded}\nНачислено дней: {days}")


@dp.callback_query(F.data.startswith("owner:"))
async def owner_menu_handler(callback: CallbackQuery):
    if not is_owner(callback.from_user.id) or callback.message.chat.type != "private":
        await callback.answer("Недоступно.", show_alert=True)
        return
    action = callback.data.split(":",1)[1]
    await callback.answer()
    if action == "users":
        users, total = await get_admin_users()
        lines = [section_title("Пользователи"), f"Всего: {total}"]
        for u in users:
            lines.append(f"{escape(str(u['first_name'] or 'Без имени')[:80])} · <code>{u['telegram_id']}</code>")
        lines += ["", "/admin_find ИМЯ", "/admin_users [страница]", "/admin_user ID"]
        text = "\n".join(lines)
    elif action == "promos":
        rows = await list_promos()
        lines = [section_title("Промокоды"), ""]
        for r in rows:
            lines.append(f"<code>{escape(r['code'])}</code> · {r['tariff_code']} · {r['days']} дн. · {r['used']}/{r['max_uses']} · {'вкл.' if r['enabled'] else 'выкл.'}")
        if not rows:
            lines.append("Промокодов пока нет.")
        lines += ["", "/admin_promo CODE STANDARD ДНИ ЛИМИТ", "/admin_promo_off CODE — отключить"]
        text = "\n".join(lines)
    elif action == "referrals":
        text = await referral_admin_text()
    elif action == "backup":
        files = sorted((ops.db.DB_PATH.parent / "backups").glob("nordkey-*.sqlite3"), reverse=True)
        latest = escape(files[0].name) if files else "ещё нет"
        text = (section_title("Копии") + f"\n\nЛокальных копий: {len(files)}\nПоследняя: {latest}"
                "\nЕжедневно, до 7 копий на диске бота.\n/admin_backup — создать сейчас.")
    elif action == "broadcast":
        text = (section_title("Рассылки") + "\n\n/admin_broadcast ALL ТЕКСТ — предпросмотр"
                "\nВместо ALL: START, STANDARD, PREMIUM.\nОтправка только после подтверждения.")
    else:
        return
    await callback.message.answer(text)


@dp.message(Command("admin_find"))
async def admin_find_handler(message: Message):
    if not await require_owner(message):
        return
    args = (message.text or "").split(maxsplit=1)
    if len(args) != 2 or not 1 <= len(args[1].strip()) <= 80 or not args[1].strip().lstrip("@"):
        await message.answer("Формат: /admin_find ИМЯ или ID")
        return
    rows = await ops.search_users(args[1].strip())
    lines = [section_title("Поиск")]
    for r in rows:
        lines.append(f"{escape(str(r['first_name'] or 'Без имени')[:80])} · @{escape(str(r['username'] or '—')[:64])} · <code>{r['telegram_id']}</code>")
    await message.answer("\n".join(lines + (["/admin_user ID — карточка (до 10 результатов)"] if rows else ["Никого не найдено."])))


@dp.message(Command("admin_extend", "admin_revoke"))
async def admin_access_handler(message: Message):
    if not await require_owner(message):
        return
    args = (message.text or "").split()
    extend = args[0].split("@")[0] == "/admin_extend"
    valid = len(args) == (4 if extend else 3) and args[-1] == "CONFIRM"
    uid = admin_number(args[1]) if valid else None
    days = admin_number(args[2],365) if valid and extend else 0
    if not uid or days is None:
        await message.answer("Формат: /admin_extend ID ДНИ CONFIRM или /admin_revoke ID CONFIRM. Отключение без возврата средств.")
        return
    try:
        result = await ops.change_access(message.from_user.id, uid, days,
            f"access:{message.from_user.id}:{message.message_id}")
    except ValueError as e:
        await message.answer(escape(str(e)))
        return
    if result is None:
        await message.answer("Операция уже выполнена.")
        return
    await message.answer(("Подписка продлена до " + format_subscription_date(result) if days else "Подписка отключена в базе.") +
                         "\nСинхронизация VPN будет выполнена фоновой задачей; проверь /admin_sync ID. Баланс не изменён.")


@dp.message(Command("admin_debit"))
async def admin_debit_handler(message: Message):
    if not await require_owner(message):
        return
    if os.getenv("ADMIN_TEST_CREDIT_ENABLED","false").strip().lower() not in {"1","true","yes"}:
        await message.answer("Тестовые операции отключены.")
        return
    args = (message.text or "").split()
    uid = admin_number(args[1]) if len(args)==4 else None
    rub = admin_number(args[2],10000) if len(args)==4 else None
    if not uid or not rub or args[-1]!="CONFIRM":
        await message.answer("Формат: /admin_debit ID RUB CONFIRM. Только тестовые средства.")
        return
    try:
        changed = await ops.debit_test_balance(message.from_user.id,uid,rub*100,
                          f"debit:{message.from_user.id}:{message.message_id}")
    except ValueError as e:
        await message.answer(escape(str(e)))
        return
    await message.answer("Тестовый баланс уменьшен." if changed else "Операция уже выполнена.")


@dp.message(Command("admin_broadcast"))
async def admin_broadcast_handler(message: Message):
    if not await require_owner(message):
        return
    args = (message.text or "").split(maxsplit=2)
    if len(args) != 3:
        await message.answer("Формат: /admin_broadcast ALL ТЕКСТ (или START/STANDARD/PREMIUM)")
        return
    try:
        bid, count = await ops.draft_broadcast(message.from_user.id,args[1].upper(),args[2])
    except ValueError as e:
        await message.answer(escape(str(e)))
        return
    await message.answer(f"Предпросмотр ({args[1].upper()}, получателей: {count}):\n\n{args[2]}\n\n"
                         f"Для отправки в течение 15 минут: /admin_broadcast_send {bid} CONFIRM",
                         parse_mode=None)


@dp.message(Command("admin_broadcast_send"))
async def admin_broadcast_send_handler(message: Message):
    if not await require_owner(message):
        return
    args = (message.text or "").split()
    if len(args)!=3 or args[2]!="CONFIRM":
        await message.answer("Формат: /admin_broadcast_send ID CONFIRM")
        return
    changed = await ops.confirm_broadcast(message.from_user.id,args[1])
    await message.answer(f"Рассылка поставлена в очередь. /admin_broadcast_status {escape(args[1])}" if changed else
                         "Черновик не найден, просрочен или уже подтверждён.")


@dp.message(Command("admin_broadcast_status"))
async def admin_broadcast_status_handler(message: Message):
    if not await require_owner(message):
        return
    args = (message.text or "").split()
    result = await ops.broadcast_status(message.from_user.id,args[1]) if len(args)==2 else None
    if not result:
        await message.answer("Формат: /admin_broadcast_status ID (существующая рассылка)")
        return
    state, counts = result
    await message.answer(f"Рассылка: {state}\nОтправлено: {counts.get('sent',0)}\nВ очереди: {counts.get('pending',0)}"
                         f"\nНедоступно: {counts.get('failed',0)}\nНе подтверждено: {counts.get('unknown',0)+counts.get('sending',0)}")


@dp.message(Command("admin_backup"))
async def admin_backup_handler(message: Message):
    if not await require_owner(message):
        return
    try:
        path = await ops.make_backup()
    except Exception:
        await message.answer("Ошибка резервного копирования. Проверь диск и логи.")
        return
    await message.answer(f"Локальная копия создана: <code>{escape(path.name)}</code>\n"
                         "Проверка SQLite пройдена. Копии содержат секретные данные; не отправляются в Telegram.")


@dp.message(Command("admin_referrals"))
async def admin_referrals_handler(message: Message):
    if await require_owner(message):
        await message.answer(await referral_admin_text())


async def check_xui_connection() -> None:
    """Read-only diagnostic mode: no VPN provisioning and no secrets in logs."""
    client = None
    try:
        config = XUIConfig.from_env(check_only=True)
        if config is None:
            logger.error("XUI CHECK: отсутствует конфигурация.")
            return
        client = XUIClient(config)
        passed = 0
        for plan, inbound_id in config.inbounds.items():
            try:
                inbound = await client.inbound(inbound_id)
                if inbound.get("id") != inbound_id:
                    raise XUIError("API вернул другой inbound ID.")
                # Validate link generation with a dummy UUID; never log the link.
                reality_link(inbound, "00000000-0000-4000-8000-000000000000",
                             config.public_host, config.public_ports.get(plan))
                # Also validate the expected port (NAT may intentionally differ).
                port = int(inbound["port"])
                logger.info("XUI CHECK %s: OK | ID=%d | порт inbound=%d", plan, inbound_id, port)
                passed += 1
            except XUIError as error:
                logger.warning("XUI CHECK %s: FAIL | ID=%d | %s", plan, inbound_id, str(error))
            except Exception:
                logger.warning("XUI CHECK %s: FAIL | ID=%d | неожиданный формат или ошибка.", plan, inbound_id)
        if config.api_mode == "modern":
            try:
                rows = await client.request("GET", "/panel/api/clients/list")
                if not isinstance(rows, list):
                    raise XUIError("Неверный формат списка клиентов.")
                logger.info("XUI CHECK clients/list: OK")
            except XUIError as error:
                logger.warning("XUI CHECK clients/list: FAIL | %s", str(error))
        logger.info("XUI CHECK завершён: %d/3 inbound. Выдача ключей отключена.", passed)
    except XUIError as error:
        logger.warning("XUI CHECK: %s", str(error))
    except Exception:
        logger.warning("XUI CHECK: ошибка диагностики (без вывода секретов).")
    finally:
        if client is not None:
            await client.close()


async def main():
    global vpn_service
    logger.info("Запуск NordKey...")
    await init_db()
    extra_tasks = []
    worker = None
    notices_task = None
    referral_task = None
    try:
        if os.getenv("XUI_CHECK_ONLY", "false").strip().lower() in {"1", "true", "yes"}:
            logger.info("XUI CHECK: режим диагностики; выдача ключей отключена.")
            worker = asyncio.create_task(check_xui_connection())
        else:
            config = XUIConfig.from_env()
            if config is not None:
                vpn_service = VPNService(XUIClient(config))
                worker = asyncio.create_task(vpn_service.worker())
                logger.info("Интеграция 3X-UI включена.")
            else:
                logger.info("Интеграция 3X-UI отключена в .env.")
        if os.getenv("NOTIFICATIONS_ENABLED", "false").strip().lower() in {"1", "true", "yes"}:
            notices_task = asyncio.create_task(notice_worker(bot))
            logger.info("Уведомления о подписках NordKey включены.")
        referral_task = asyncio.create_task(referral_notice_worker(bot))
        logger.info("Реферальные уведомления NordKey включены.")
        extra_tasks.append(asyncio.create_task(ops.backup_worker()))
        extra_tasks.append(asyncio.create_task(ops.broadcast_worker(bot)))
        if vpn_service is not None:
            extra_tasks.append(asyncio.create_task(ops.traffic_worker(vpn_service.client, bot, notices_task is not None)))
        await dp.start_polling(bot)
    finally:
        for task in extra_tasks:
            task.cancel()
        for task in extra_tasks:
            with suppress(asyncio.CancelledError):
                await task
        if referral_task is not None:
            referral_task.cancel()
            with suppress(asyncio.CancelledError):
                await referral_task
        if notices_task is not None:
            notices_task.cancel()
            with suppress(asyncio.CancelledError):
                await notices_task
        if worker is not None:
            worker.cancel()
            with suppress(asyncio.CancelledError):
                await worker
        if vpn_service is not None:
            await vpn_service.close()
            vpn_service = None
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
