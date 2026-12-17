
import asyncio
from contextlib import suppress
import logging
import math
import os
from urllib.parse import urlencode
from datetime import datetime, timezone
from html import escape

from aiogram import Bot, Dispatcher, F, BaseMiddleware
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton, ReplyKeyboardRemove, LabeledPrice

from config import BOT_TOKEN

from database.db import (
    init_db,
    maintenance_enabled, set_maintenance, MaintenanceError, MAINTENANCE_MESSAGE,
    register_user,
    get_user,
    get_balance,
    get_transactions,
    get_tariffs,
    get_active_subscription,
    get_subscription_devices,
    create_purchase_intent,
    confirm_purchase,
    cancel_purchase_intent,
    PurchaseConfirmationError,
    PurchaseAlreadyConfirmedError,
    PURCHASE_CONFIRM_MINUTES,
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
)

from services.xui import XUIConfig, XUIClient, XUIError, reality_link
from services.vpn import VPNService
from services.notices import notice_worker, referral_notice_worker
from services import operations as ops
from services import servers as registry
from services.i18n import tr, english, language, safe_error, UserLanguageMiddleware
from services import info, monitoring, finance, security, readiness, visual, encrypted_backup, stars_demo_ui, stars, stars_live, commerce_docs, growth
from services.ratelimit import RateLimitMiddleware
from database.db import set_user_language

from keyboards.inline import (
    balance_keyboard,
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
class PrivateIdentityMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        if not security.private_actor(event):
            return None
        return await handler(event,data)


dp.message.outer_middleware(PrivateIdentityMiddleware())
dp.callback_query.outer_middleware(PrivateIdentityMiddleware())
dp.message.filter(security.private_actor)
dp.callback_query.filter(security.private_actor)
rate_limit = RateLimitMiddleware(lambda uid: is_owner(uid))
dp.message.outer_middleware(rate_limit)
dp.callback_query.outer_middleware(rate_limit)
dp.message.middleware(UserLanguageMiddleware())
dp.callback_query.middleware(UserLanguageMiddleware())
vpn_service: VPNService | None = None


@dp.errors()
async def safe_update_error(event):
    # Avoid dumping an Update, request URL or a Telegram method containing a key.
    logger.error("Ошибка обработки Telegram: %s",type(event.exception).__name__)
    return True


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
        return tr('Неизвестно')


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
        return tr('Неизвестно')


def format_data_size(size_bytes: int) -> str:
    """Преобразует байты в удобный формат."""

    for scale, unit in ((1024 ** 3, tr('ГБ')), (1024 ** 2, tr('МБ')), (1024, tr('КБ'))):
        if size_bytes >= scale:
            number = f"{size_bytes / scale:.2f}".rstrip("0").rstrip(".")
            if not english():
                number = number.replace(".", ",")
            return f"{number} {unit}"
    return (
        format(size_bytes, '') +
        format(tr(' Б'), '')
    )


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
        return tr('Неизвестно')
    if english():
        return f"{days} {'day' if days == 1 else 'days'}"
    if days % 100 not in (11, 12, 13, 14):
        if days % 10 == 1:
            return (
                format(days, '') +
                format(tr(' день'), '')
            )
        if days % 10 in (2, 3, 4):
            return (
                format(days, '') +
                format(tr(' дня'), '')
            )
    return (
        format(days, '') +
        format(tr(' дней'), '')
    )


async def edit_screen(callback: CallbackQuery, text: str, reply_markup: InlineKeyboardMarkup) -> None:
    """Повторное открытие того же экрана не вызывает ошибку Telegram."""
    try:
        await visual.send_text(callback.message.edit_text,text,reply_markup=reply_markup)
    except TelegramBadRequest as error:
        if "message is not modified" not in str(error).lower():
            raise


async def get_home_text(telegram_id: int) -> str:
    user=await get_user(telegram_id)
    if user is None:
        return section_title(tr("Главное меню")) + tr("\n\nОтправь /start, чтобы создать профиль.")
    name=escape(str(user["first_name"] or tr("друг"))[:80])
    subscription=await get_active_subscription(telegram_id)
    if subscription:
        status=(visual.icon("success")+" <b>"+escape(subscription["tariff_name"])+
                tr("</b> · Активна\nОсталось: <b>","</b> · Active\nRemaining: <b>")+
                day_label(days_remaining(subscription["expires_at"]))+"</b>\n"+
                tr("До ","Until ")+format_subscription_date(subscription["expires_at"]))
    else:
        status=tr("⚪ <b>Нет активной подписки</b>\nВыбери тариф, чтобы начать.",
                  "⚪ <b>No active subscription</b>\nChoose a plan to get started.")
    return ("<b>NORDKEY</b>  "+visual.icon("welcome")+"\n"+
            tr("<i>Приватность без границ.</i>\n\nПривет, <b>","<i>Privacy without borders.</i>\n\nHi, <b>")+
            name+"</b>!\n\n<blockquote>"+status+"</blockquote>\n\n"+
            tr("Баланс  <b>","Balance  <b>")+format_money(user["balance"])+"</b>"+
            await maintenance_banner())


async def welcome_screen(telegram_id: int):
    user=await get_user(telegram_id)
    name=escape(str((user or {}).get("first_name") or tr("друг"))[:80])
    start=next((t for t in await get_tariffs() if t["code"]=="START" and t["price"]==0),None)
    maintenance=await maintenance_enabled()
    available=start is not None and not await has_used_start(telegram_id)
    text=("<b>NORDKEY</b>  "+visual.icon("welcome")+"\n"+
          tr("<i>Приватность без границ.</i>\n\nДобро пожаловать, <b>",
             "<i>Privacy without borders.</i>\n\nWelcome, <b>")+
          name+"</b>!\n\n"+
          tr("Твой VPN-доступ — в одном месте. Выбирай тариф, получай ключ и подключайся из удобного приложения.",
             "Your VPN access in one place. Choose a plan, get your key and connect in a compatible app."))
    rows=[]
    if available:
        text+="\n\n<blockquote>"+visual.icon("start")+" "+tr("<b>Твой бесплатный START</b>","<b>Your free START</b>")+"\n"
        text+=day_label(start["duration_days"])+" · "+tariff_traffic(start)+" · "+str(start["device_limit"])+" IP</blockquote>"
        if not maintenance:
            text+=tr("\n\nНачни с пробного доступа.","\n\nStart with trial access.")
            rows.append([info.button("Активировать START","Activate START","tariff:select:START")])
    text+=await maintenance_banner()
    rows += [[info.button("Тарифы","Plans","tariff:list"),info.button("О NordKey","About NordKey","menu:about")],
             [menu_button()]]
    return text,InlineKeyboardMarkup(inline_keyboard=rows)


async def maintenance_banner():
    if not await maintenance_enabled():
        return ""
    return tr("\n\n⚠️ <b>Технические работы</b>\nПокупки, продления и промокоды временно недоступны. Действующие ключи не отключаются.",
              "\n\n⚠️ <b>Maintenance</b>\nPurchases, renewals and promo codes are temporarily unavailable. Existing keys are not disabled.")


def subscription_keyboard(tariff_code: str | None = None) -> InlineKeyboardMarkup:
    action = tr('Улучшить тариф') if tariff_code == "START" else tr('Продлить подписку')
    target = f"tariff:select:{tariff_code}" if tariff_code in PAID_TARIFF_CODES else "tariff:list"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=tr('🔑 Получить VPN-ключ'), callback_data="vpn:key")],
        [InlineKeyboardButton(text=tr('🌐 Серверы'), callback_data="server:list")],
        [InlineKeyboardButton(text=action, callback_data=target)],
        [
            InlineKeyboardButton(text=tr("Подключения","Connections") if vpn_service else tr('Устройства'), callback_data="subscription:devices"),
            InlineKeyboardButton(text=tr('↻ Обновить'), callback_data="subscription:refresh"),
        ],
        [menu_button()],
    ])


def subscription_empty_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=tr('Выбрать тариф'), callback_data="tariff:list")],
        [menu_button()],
    ])


async def get_subscription_text(telegram_id: int, subscription: dict | None = None) -> str:
    """Карточка NordKey: срок, лимиты, текущий трафик."""
    if subscription is None:
        subscription = await get_active_subscription(telegram_id)
    if subscription is None:
        return (
            section_title(tr('Подписка')) + tr('\n\n⚪ <b>Нет активной подписки</b>\n\nВыбери тариф, чтобы получить доступ к NordKey.')
        )

    tariff_name = escape(subscription["tariff_name"])
    started_at = format_subscription_date(subscription["started_at"])
    expires_at = format_subscription_date(subscription["expires_at"])
    remaining_text = day_label(days_remaining(subscription["expires_at"]))

    traffic_used = subscription.get("traffic_used_bytes") or 0
    traffic_limit = subscription.get("period_traffic_limit")
    traffic_title = tr('Трафик за период')
    measured = None
    if vpn_service is not None:
        remote = await vpn_service.current_identity(telegram_id, subscription)
        measured = await ops.snapshot(remote["client_id"]) if remote else None
        traffic_used = measured["used"] if measured else None
        traffic_limit = subscription.get("traffic_limit_bytes")
        traffic_title = tr('Трафик VPN-ключа')
    if traffic_used is None:
        traffic_text = tr('Ожидает синхронизации с VPN-сервером')
    elif vpn_service is None and subscription.get("period_id") is None:
        traffic_text = tr('Данные текущего периода недоступны')
    elif traffic_limit is None:
        traffic_text = (
            format(tr('<b>Безлимит</b>\nИспользовано '), '') +
            format(format_data_size(traffic_used), '')
        )
    else:
        percent = min(100, max(0, traffic_used / traffic_limit * 100)) if traffic_limit > 0 else 0
        traffic_text = (
            (
                '<b>' +
                format(format_data_size(traffic_used), '') +
                '</b> / ' +
                format(format_data_size(traffic_limit), '') +
                '\n<code>' +
                format(progress_bar(traffic_used, traffic_limit), '') +
                '</code>  ' +
                format(percent, ('.0f')) +
                format(tr('%\nДоступно '), '') +
                format(format_data_size(max(0, traffic_limit - traffic_used)), '')
            )
        )

    if measured:
        stamp = datetime.fromisoformat(measured["measured_at"])
        traffic_text += (
            format(tr('\n<i>Замер: '), '') +
            format(stamp.strftime('%d.%m %H:%M'), '') +
            ' UTC</i>'
        )
        if (datetime.now(timezone.utc) - stamp).total_seconds() > 600:
            traffic_text += tr('\n<i>Данные могут быть устаревшими.</i>')
        if traffic_limit and traffic_used >= traffic_limit:
            traffic_text += tr('\n⚠️ Лимит исчерпан')
    devices = await get_subscription_devices(telegram_id)
    location = ""
    if vpn_service:
        chosen = await vpn_service.desired(telegram_id, subscription["tariff_code"])
        location = (
            format(tr('Сервер  <b>'), '') +
            format(escape(tr(chosen.label)), '') +
            '</b>\n\n'
        )
    return (
        section_title(tr('Подписка')) + (
            '\n\n🟢 <b>' +
            format(tariff_name, '') +
            format(tr('</b>  ·  Активна\n\n<blockquote>Осталось  <b>'), '') +
            format(remaining_text, '') +
            format(tr('</b>\nНачало  '), '') +
            format(started_at, '') +
            format(tr('\nДо  <b>'), '') +
            format(expires_at, '') +
            '</b></blockquote>\n\n' +
            format(location, '') +
            '<b>' +
            format(traffic_title, '') +
            '</b>\n' +
            format(traffic_text, '') +
            '\n\n'
        )
        + (
            (
                format(tr('<b>Одновременные IP</b>\nДо '), '') +
                format(subscription['device_limit'], '')
            )
            if vpn_service is not None else
            (
                format(tr('<b>Устройства</b>\n'), '') +
                format(len(devices), '') +
                format(tr(' из '), '') +
                format(subscription['device_limit'], '')
            )
        )
    )


TARIFF_ICONS = {"START": "◇", "STANDARD": "◆", "PREMIUM": "✦"}
SERVER_ACCESS_LABELS = {
    "basic": "Основной VPN-сервер",
    "extended": "Основной и STANDARD (по доступности)",
    "all": "Все доступные серверы NordKey",
}


def format_tariff_price(price: int) -> str:
    if price == 0:
        return tr('Бесплатно')
    if price % 100 == 0:
        return f"{price // 100:,}".replace(",", " ") + " ₽"
    return format_money(price)


def tariff_traffic(tariff: dict) -> str:
    limit = tariff.get("traffic_limit_bytes")
    return tr('Безлимит') if limit is None else format_data_size(limit)


def display_plan_price(tariff):
    code=tariff["code"].upper()
    if stars_live.public_configured() and code in stars.STARS_PRICES:
        return f"{stars.STARS_PRICES[code]} ⭐"
    return format_tariff_price(tariff["price"])


def tariffs_keyboard(tariffs: list[dict], used_start: bool = False) -> InlineKeyboardMarkup:
    buttons = []
    for tariff in tariffs:
        code = tariff["code"].upper()
        if code == "START" and used_start:
            continue
        buttons.append([InlineKeyboardButton(
            text=f"{TARIFF_ICONS.get(code, '◇')} {tariff['name']} — {display_plan_price(tariff)}",
            callback_data=f"tariff:select:{code}",
        )])
    if stars_live.public_configured():
        buttons.append([info.button("История платежей Stars","Stars payment history","stars:history")])
    buttons.append([info.button("Правила доступа","Access rules","menu:rules")])
    buttons.append([menu_button()])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def get_tariffs_text(tariffs: list[dict], used_start: bool = False) -> str:
    """Карточки отражают актуальные цены и лимиты из БД."""
    cards = []
    for tariff in tariffs:
        code = tariff["code"].upper()
        name = escape(tariff["name"])
        price = display_plan_price(tariff)
        access = tr(SERVER_ACCESS_LABELS.get(tariff.get("server_access"), "Серверы NordKey"))
        suffix = ""
        if code == "START":
            suffix = tr('\n<i>Уже активирован</i>') if used_start else tr('\n<i>Только одна активация</i>')
        elif code == "STANDARD":
            suffix = tr('\n<i>Для ежедневного использования</i>')
        elif code == "PREMIUM":
            suffix = tr('\n<i>Максимум возможностей NordKey</i>','\n<i>All available NordKey locations</i>')
        cards.append(
            (
                '<blockquote>' +
                (visual.icon(code.lower()) if code in TARIFF_ICONS else "◇") +
                ' <b>' +
                format(name, '') +
                '</b>\n<b>' +
                format(price, '') +
                '</b>  /  ' +
                format(day_label(tariff['duration_days']), '') +
                format(tr('\nОдновременные IP: '), '') +
                format(tariff['device_limit'], '') +
                ' · ' +
                format(tariff_traffic(tariff), '') +
                '\n' +
                format(access, '') +
                format(suffix, '') +
                '</blockquote>'
            )
        )
    note = (tr("\n\n<i>Платные тарифы — одноразовая оплата Telegram Stars на 30 дней, без автопродления.</i>",
               "\n\n<i>Paid plans: one-time Telegram Stars payment for 30 days, without auto-renewal.</i>")
            if stars_live.public_configured() else
            tr("\n\n<i>Онлайн-оплата недоступна. Платные тарифы оформляются только за имеющийся внутренний баланс.</i>", "\n\n<i>Online payments are unavailable. Paid plans only use an existing internal balance.</i>"))
    return section_title(tr('Тарифы')) + "\n\n" + "\n\n".join(cards) + note


def tariff_confirm_keyboard(tariff_code: str, token: str) -> InlineKeyboardMarkup:
    action = tr('Активировать бесплатно') if tariff_code == "START" else tr('Подтвердить покупку')
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=action, callback_data=f"tariff:buy:{token}")],
        [InlineKeyboardButton(text=tr("‹ Отменить","‹ Cancel"), callback_data=f"tariff:cancel:{token}"),
         InlineKeyboardButton(text=tr("‹ Главное меню"), callback_data=f"tariff:cancelhome:{token}")],
    ])


def tariff_description(tariff: dict) -> str:
    code = tariff["code"].upper()
    access = tr(SERVER_ACCESS_LABELS.get(tariff.get("server_access"), "Серверы NordKey"))
    extra = tr('\n\n<i>START доступен только один раз.</i>') if code == "START" else ""
    return (
        section_title(tr('Тариф')) + (
            '\n\n' +
            (visual.icon(code.lower()) if code in TARIFF_ICONS else "◇") +
            ' <b>' +
            format(escape(tariff['name']), '') +
            '</b>\n<b>' +
            format(display_plan_price(tariff), '') +
            '</b>  /  ' +
            format(day_label(tariff['duration_days']), '') +
            format(tr('\n\n<blockquote>Одновременные IP  '), '') +
            format(tariff['device_limit'], '') +
            format(tr('\nТрафик  '), '') +
            format(tariff_traffic(tariff), '') +
            format(tr('\nДоступ  '), '') +
            format(access, '') +
            '</blockquote>'
        ) + extra
    )


async def get_profile_text(telegram_id: int) -> str | None:
    user = await get_user(telegram_id)
    if user is None:
        return None
    name = escape(user["first_name"] or tr('Не указано'))
    username = f"@{escape(user['username'])}" if user["username"] else tr('Не указан')
    subscription = await get_active_subscription(telegram_id)
    if subscription:
        status = (
            (
                '🟢 <b>' +
                format(escape(subscription['tariff_name']), '') +
                format(tr('</b> · Активна\nДо <b>'), '') +
                format(format_subscription_date(subscription['expires_at']), '') +
                '</b> · ' +
                format(day_label(days_remaining(subscription['expires_at'])), '')
            )
        )
    else:
        status = tr('⚪ Нет активной подписки')
    return (
        section_title(tr('Профиль')) + (
            '\n\n👤 <b>' +
            format(name, '') +
            '</b>\n' +
            format(username, '') +
            (tr('\n\n<blockquote>💳 Оплата через Telegram Stars</blockquote>','\n\n<blockquote>💳 Payments via Telegram Stars</blockquote>') if stars_live.public_configured() and not user['balance'] else
             tr('\n\n<blockquote>💳 <b>Внутренний баланс</b>\n<b>','\n\n<blockquote>💳 <b>Internal balance</b>\n<b>')+format_money(user['balance'])+'</b></blockquote>') +
            tr('\n\n<b>🛡 Подписка</b>\n','\n\n<b>🛡 Subscription</b>\n') +
            format(status, '') +
            format(tr('\n\n<b>Аккаунт</b>\nTelegram ID: <code>'), '') +
            format(telegram_id, '') +
            format(tr('</code>\nВ NordKey с '), '') +
            format(format_registration_date(user['created_at']), '')
        )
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
    created = await register_user(
        telegram_id=telegram_id,
        username=username,
        first_name=first_name,
        referral_token=referral_token,
    )
    if created:
        banner=visual.banner_file_id()
        if banner:
            try:
                await message.answer_photo(banner)
            except Exception:
                # Cosmetic delivery must never block the actual welcome.
                logger.warning("Не удалось отправить приветственный баннер.")
        text,kb=await welcome_screen(telegram_id)
        await visual.send_text(message.answer,text,reply_markup=kb)
    else:
        await show_home(message, telegram_id)


async def show_home(message: Message, telegram_id: int) -> None:
    # Telegram требует отдельного сообщения для ReplyKeyboardRemove:
    # нельзя одновременно удалить ReplyKeyboard и приложить inline-кнопки.
    await message.answer(tr('Меню NordKey'), reply_markup=ReplyKeyboardRemove())
    await visual.send_text(message.answer,await get_home_text(telegram_id),reply_markup=main_inline_keyboard())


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
        return section_title(tr('Приглашения')) + tr('\n\nСначала отправь /start.'), home_keyboard()
    available,used,revoked=await growth.balance(telegram_id)
    me = await bot.me()
    link = f"https://t.me/{me.username}?start=ref_{stats['token']}"
    share = "https://t.me/share/url?" + urlencode({"url": link, "text": tr('Приглашаю в NordKey VPN')})
    text = (
        section_title(tr('Приглашения')) + (
            format(tr('\n\nПриглашай друзей по своей персональной ссылке.\n\n<blockquote>Приглашено: <b>'), '') +
            format(stats['invited'], '') +
            format(tr('</b>\nПолучено бонусов: <b>'), '') +
            format(stats['rewarded'], '') +
            format(tr('</b>\nБонусных дней: <b>'), '') +
            format(stats['reward_days'], '') +
            format(tr('</b>\nБез начисленного бонуса: <b>'), '') +
            format(stats['invited'] - stats['rewarded'], '') +
            '</b></blockquote>' +
            tr(f'\nДоступно для следующей покупки: <b>{available} дн.</b>\nИспользовано: {used}\nОтозвано / на проверке: {revoked}',
               f'\nAvailable for next purchase: <b>{available} days</b>\nUsed: {used}\nRevoked / under review: {revoked}') +
            (tr('\n\n+3 дня за первую подтверждённую покупку друга после 21 дня без возврата. Бонус добавляется к следующей покупке Stars (до 30 дней за раз). START, промокоды и тесты не учитываются.',
                '\n\n+3 days for a friend’s first confirmed purchase after 21 days without refund. Credit applies to your next Stars purchase (up to 30 days at a time). Trials, promo codes and tests do not count.')
             if growth.enabled() else tr('\n\nНовые бонусы пока отключены. Уже доступные бонусы сохраняются.',
                                         '\n\nNew bonuses are paused. Available credits are preserved.')) +
            tr('\n\nТвоя ссылка:\n<code>','\n\nYour link:\n<code>') +
            format(escape(link), '') +
            '</code>'
        )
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
        return section_title(tr('Тарифы')) + tr('\n\nНет доступных тарифов.'), home_keyboard()
    used_start = await has_used_start(telegram_id)
    return get_tariffs_text(tariffs, used_start) + await maintenance_banner(), tariffs_keyboard(tariffs, used_start)


@dp.callback_query(F.data == "tariff:list")
async def tariff_list_handler(callback: CallbackQuery):
    text, keyboard = await tariff_screen(callback.from_user.id)
    await edit_screen(callback, text, keyboard)
    await callback.answer()


@dp.callback_query(F.data.startswith("tariff:select:"))
async def tariff_select_handler(callback: CallbackQuery):
    """Persist an offer with exact terms before displaying its confirmation."""
    tariff_code = callback.data.split(":",2)[2].upper()
    if stars_live.public_configured() and tariff_code in stars.STARS_PRICES:
        await public_stars_offer(callback,tariff_code)
        return
    try:
        intent = await create_purchase_intent(callback.from_user.id,tariff_code)
    except StartAlreadyUsedError as error:
        await callback.answer(safe_error(error,"The START plan can only be used once."),show_alert=True)
        return
    except ValueError as error:
        await callback.answer(safe_error(error,"This plan is unavailable. Check your subscription."),show_alert=True)
        return
    except Exception:
        logger.error("Ошибка подготовки подтверждения покупки.")
        await callback.answer(tr("Не удалось открыть тариф. Повтори позже.",
                                 "Could not open this plan. Please try again."),show_alert=True)
        return
    description = tariff_description(intent["tariff"])
    if tariff_code in PAID_TARIFF_CODES:
        description += tr("\n\nОплата спишется с внутреннего баланса; новых денежных платежей не будет.", "\n\nThe amount is debited from your internal balance; no external payment is made.")
    if intent["active"] and intent["active"][1] == "START" and tariff_code in PAID_TARIFF_CODES:
        description += tr("\n\n⚠️ Оставшиеся дни START не переносятся. Платный тариф начнёт действовать сразу после покупки.")
    description += tr(
        "\n\n<i>Подтверждение одноразовое, действует до {} минут. Для следующего продления открой тариф заново.</i>".format(PURCHASE_CONFIRM_MINUTES),
        "\n\n<i>This confirmation is single-use and valid for up to {} minutes. Reopen the plan for another renewal.</i>".format(PURCHASE_CONFIRM_MINUTES))
    await edit_screen(callback,description,tariff_confirm_keyboard(tariff_code,intent["token"]))
    await callback.answer()


async def public_panel_ready(uid,code):
    server=await vpn_service.desired(uid,code)
    status=vpn_service.health.get(server.id)
    if not status or not status.ok or status.xray_state in {"stop","error"} or not 0 <= (datetime.now(timezone.utc)-status.checked_at).total_seconds() <= 600 or code not in server.client.config.inbounds:
        raise ValueError("Нет свежей успешной проверки выбранной панели.")


async def public_stars_offer(callback,code):
    uid=callback.from_user.id
    try:
        reason=await stars_live.public_reason(vpn_service)
        docs=commerce_docs.load()
        if reason or not docs:
            await callback.answer(tr("Оплата временно недоступна. Попробуй позже или напиши в поддержку.",
                                     "Payment is temporarily unavailable. Try later or contact support."),show_alert=True)
            return
        async with ops.db.db_connection() as conn:
            if await ops.db.maintenance_enabled(conn):
                raise MaintenanceError()
            quote=await ops.db._purchase_quote(conn,uid,code,ops.db.get_current_time())
        description=tariff_description(quote["tariff"])
        available,_,_=await growth.balance(uid)
        if available:
            description+=tr(f"\n\nДоступный бонус: до {min(available,growth.MAX_REDEEM)} дн. при успешной оплате (при наличии на момент оплаты).",
                            f"\n\nAvailable bonus: up to {min(available,growth.MAX_REDEEM)} days on successful payment (subject to availability at settlement).")
        if quote["active"] and quote["active"][1]=="START":
            description+=tr("\n\n⚠️ Оставшиеся дни START не переносятся.",
                            "\n\n⚠️ Remaining START days will not carry over.")
        description+=tr("\n\n<b>Оплата Telegram Stars</b>\nОдин платёж на 30 дней, без автопродления. Для получения счёта ознакомься с условиями и политикой.",
                        "\n\n<b>Telegram Stars payment</b>\nOne payment for 30 days, no auto-renewal. Read the terms and privacy policy before receiving an invoice.")
        kb=InlineKeyboardMarkup(inline_keyboard=[
            [info.button("Условия продажи","Terms of sale","menu:rules"),
             info.button("Конфиденциальность","Privacy","menu:privacy")],
            [InlineKeyboardButton(text=tr(f"Принимаю условия · {stars.STARS_PRICES[code]} ⭐",
                                          f"Accept terms · {stars.STARS_PRICES[code]} ⭐"),
                                  callback_data=f"stars:accept:{code}:{docs.digest[:32]}")],
            [info.button("‹ К тарифам","‹ Plans","tariff:list")]])
        await edit_screen(callback,description,kb)
        await callback.answer()
    except ValueError as exc:
        await callback.answer(safe_error(exc,"Check your existing subscription or contact support."),show_alert=True)
    except Exception:
        logger.warning("Не удалось открыть покупку Stars.")
        await callback.answer(tr("Не удалось открыть тариф.","Unable to open the plan."),show_alert=True)


@dp.callback_query(F.data.startswith("stars:accept:"))
async def public_stars_accept(callback: CallbackQuery):
    if not security.private_actor(callback):
        return
    parts=callback.data.split(":")
    if len(parts)!=4 or parts[2] not in stars.STARS_PRICES:
        await callback.answer(tr("Счёт устарел.","Invoice expired."),show_alert=True)
        return
    uid=callback.from_user.id
    code=parts[2]
    try:
        reason=await stars_live.public_reason(vpn_service)
        docs=commerce_docs.load()
        if reason or not docs or docs.digest[:32]!=parts[3]:
            raise ValueError("Оплата недоступна или условия изменились. Открой тариф заново.")
        await public_panel_ready(uid,code)
        payload,price=await stars_live.create(uid,code,documents=docs)
    except ValueError as exc:
        await callback.answer(safe_error(exc,"Payment unavailable or terms changed. Reopen the plan."),show_alert=True)
        return
    except Exception:
        await callback.answer(tr("Не удалось создать счёт.","Unable to create the invoice."),show_alert=True)
        return
    await callback.answer()
    try:
        await bot.send_invoice(chat_id=uid,title=tr(f"NordKey {code} · 30 дней",f"NordKey {code} · 30 days"),
            description=tr("Одноразовый доступ на 30 дней, без автопродления. Поддержка: @NordKeySupport.",
                           "One-time access for 30 days, no auto-renewal. Support: @NordKeySupport."),
            payload=payload,currency="XTR",prices=[LabeledPrice(label=code,amount=price)],
            provider_token="",start_parameter="nordkey-stars")
    except Exception:
        logger.warning("Отправка публичного счёта Stars не подтверждена.")
        await callback.message.answer(tr("Не удалось подтвердить отправку счёта. Если он появился, не оплачивай повторно. Проверь историю.",
                                         "Invoice delivery was not confirmed. If it appeared, do not pay twice. Check your payment history."))


@dp.callback_query(F.data.startswith("tariff:cancel:") | F.data.startswith("tariff:cancelhome:"))
async def tariff_cancel_handler(callback: CallbackQuery):
    _,action,token = callback.data.split(":",2)
    await cancel_purchase_intent(callback.from_user.id,token)
    if action == "cancelhome":
        text,keyboard = await get_home_text(callback.from_user.id),main_inline_keyboard()
    else:
        text,keyboard = await tariff_screen(callback.from_user.id)
    await edit_screen(callback,text,keyboard)
    await callback.answer()


@dp.callback_query(F.data.startswith("tariff:buy:"))
async def tariff_purchase_handler(callback: CallbackQuery):
    """Покупает тариф через атомарную функцию базы данных."""
    token = callback.data.split(":",2)[2]

    try:
        purchase = await confirm_purchase(callback.from_user.id,token)
    except PurchaseAlreadyConfirmedError:
        # Do not overwrite the successful key/subscription screen when a
        # concurrent duplicate click arrives after the original commit.
        await callback.answer(tr("Эта покупка уже подтверждена. Повторного списания нет.",
                                 "This purchase was already confirmed. No additional charge."),show_alert=True)
        return
    except MaintenanceError as error:
        await callback.answer(safe_error(error, "Maintenance is in progress."), show_alert=True)
        return
    except PurchaseConfirmationError as error:
        await callback.answer(safe_error(error,"Confirmation expired or terms changed. Reopen the plan."),
                              show_alert=True)
        return
    except StartAlreadyUsedError as error:
        await callback.answer(safe_error(error, "The START plan can only be used once."), show_alert=True)
        return
    except ValueError as error:
        error_text = str(error)
        if "баланс" in error_text.lower() or "недостаточно" in error_text.lower():
            message_text = (
                tr('❌ <b>Недостаточно средств</b>\n\nПополнить баланс пока нельзя: платёжная система ещё не подключена. Вернись позже или выбери START, если ещё не активировал его.')
            )
        else:
            message_text = (
                format(tr('⚠️ <b>Не удалось оформить подписку</b>\n\n'), '') +
                format(escape(safe_error(error, 'Check your plan or contact support.')), '')
            )
        await edit_screen(
            callback,
            message_text,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text=tr('‹ К тарифам'), callback_data="tariff:list")],
                [menu_button()],
            ])
        )
        await callback.answer(tr('Покупка не выполнена.'), show_alert=True)
        return
    except Exception:
        logger.error("Ошибка подтверждения покупки для user=%s",callback.from_user.id)
        await edit_screen(
            callback,
            tr("❌ Не удалось подтвердить результат покупки. Проверь подписку и историю операций. Не покупай повторно, пока результат не ясен.",
               "❌ Could not confirm the purchase result. Check your subscription and transaction history before buying again."),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text=tr('‹ К тарифам'), callback_data="tariff:list")],
                [menu_button()],
            ])
        )
        await callback.answer(tr('Техническая ошибка.'), show_alert=True)
        return

    expires_text = format_subscription_date(purchase["expires_at"])
    tariff_name = escape(purchase["tariff_name"])
    await callback.answer(tr('Подписка оформлена!'))
    await edit_screen(
        callback,
        section_title(tr('Подписка')) + (
            '\n\n'+visual.icon('success')+' '+tr('<b>Подписка оформлена</b>','<b>Subscription activated</b>')+'\n\n<blockquote><b>' +
            format(tariff_name, '') +
            format(tr('</b>\nДействует до  <b>'), '') +
            format(escape(expires_text), '') +
            '</b></blockquote>\n\n'
        )
        + (tr('Готовим VPN-ключ…') if vpn_service else tr('Выдача ключей пока не настроена.')),
        reply_markup=vpn_key_keyboard()
    )
    if vpn_service:
        await show_vpn_key(callback)


def vpn_key_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=tr('🔑 Получить VPN-ключ'), callback_data="vpn:key")],
        [InlineKeyboardButton(text=tr('🌐 Серверы'), callback_data="server:list")],
        [InlineKeyboardButton(text=tr('‹ К подписке'), callback_data="subscription:refresh")],
        [info.button("Как подключиться","How to connect","menu:help")],
        [menu_button()],
    ])


def key_ready_text(link):
    return (section_title(tr("VPN-ключ"))+"\n\n"+visual.icon("key")+" "+
            tr("<b>Ключ готов</b>","<b>Your key is ready</b>")+"\n\n"+
            "<code>"+escape(link)+"</code>\n\n"+
            tr("<b>Как подключиться</b>\n1. Нажми на ключ, чтобы скопировать.\n2. Импортируй его в VPN-приложение.\n3. Включи подключение.\n\n<i>Твой ключ — личный. Не передавай его другим.</i>",
               "<b>How to connect</b>\n1. Tap the key to copy it.\n2. Import it into your VPN app.\n3. Connect.\n\n<i>Your key is personal. Never share it.</i>"))


async def show_vpn_key(callback: CallbackQuery) -> None:
    telegram_id = callback.from_user.id
    # Дополнительная проверка в месте выдачи секрета (поверх фильтров Dispatcher).
    if callback.message.chat.type != "private":
        return
    if vpn_service is None:
        text = section_title(tr('VPN-ключ')) + tr('\n\nВыдача ключей ещё не настроена.')
    else:
        try:
            link = await vpn_service.sync_user(telegram_id)
        except XUIError:
            text = (
                section_title(tr('VPN-ключ')) + tr('\n\nКлюч пока не готов: VPN-сервер временно недоступен или ожидает настройки.\n\nЕсли подписка уже оформлена, повторная попытка бесплатна.')
            )
        except Exception:
            logger.error("Ошибка подготовки ключа VPN.")
            text = section_title(tr('VPN-ключ')) + tr('\n\nНе удалось подготовить ключ. Повтори попытку позже.')
        else:
            if link is None:
                text = section_title(tr('VPN-ключ')) + tr('\n\nАктивной подписки нет.')
            else:
                text=key_ready_text(link)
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
            await vpn_service.refresh_traffic(callback.from_user.id)
        except XUIError:
            pass
        except Exception:
            logger.warning("Не удалось обновить VPN-данные.")
    text, keyboard = await subscription_screen(callback.from_user.id)
    await edit_screen(callback, text, keyboard)


@dp.callback_query(F.data == "subscription:devices")
async def devices_handler(callback: CallbackQuery):
    uid = callback.from_user.id
    subscription = await get_active_subscription(uid)
    if subscription is None:
        await callback.answer(tr('Нет активной подписки.'), show_alert=True)
        return
    if vpn_service is not None:
        chosen = await vpn_service.desired(uid, subscription["tariff_code"])
        identity = await vpn_service.current_identity(uid, subscription)
        state = tr('✅ Настроен') if identity else tr('Ожидает синхронизации')
        text = (
            section_title(tr('Подключения')) + (
                format(tr('\n\nТариф: <b>'), '') +
                format(escape(subscription['tariff_code']), '') +
                format(tr('</b>\nСервер: <b>'), '') +
                format(escape(tr(chosen.label)), '') +
                format(tr('</b>\nVPN-ключ: '), '') +
                format(state, '') +
                format(tr(' (по данным бота)\nЛимит подключений: <b>'), '') +
                format(subscription['device_limit'], '') +
                format(tr(' IP</b>\n\nОдин ключ можно использовать на своих устройствах. Лимит применяется к IP-адресам, а не физическим устройствам.'), '')
            )
        )
        await edit_screen(callback, text, InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=tr('‹ К подписке'), callback_data="subscription:refresh")],
            [menu_button()],
        ]))
        await callback.answer()
        return
    devices = await get_subscription_devices(uid)
    lines = [
        section_title(tr('Устройства')), "",
        (
            '<b>' +
            format(len(devices), '') +
            format(tr(' из '), '') +
            format(subscription['device_limit'], '') +
            format(tr('</b> подключено'), '')
        ),
        f"<code>{progress_bar(len(devices), subscription['device_limit'])}</code>",
        "",
    ]
    if devices:
        for index, device in enumerate(devices[:20], 1):
            label = escape(str(device.get("label") or (
                format(tr('Устройство '), '') +
                format(index, '')
            ))[:80])
            lines.append(f"● {label}")
        if len(devices) > 20:
            lines.append((
                format(tr('… и ещё '), '') +
                format(len(devices) - 20, '')
            ))
    else:
        lines.append(tr('Пока нет подключённых устройств.'))
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=tr('‹ К подписке'), callback_data="subscription:refresh")],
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
            tr('Пользователь не найден.'),
            show_alert=True
        )
        return

    await edit_screen(
        callback,
        profile_text,
        reply_markup=balance_keyboard()
    )

    await callback.answer(tr('Обновлено') if callback.data == "balance:refresh" else None)


# ==========================================
# БАЛАНС: ПОПОЛНЕНИЕ
# ==========================================

def unavailable_top_up_screen():
    if stars_live.public_configured():
        return (section_title(tr("Оплата","Payment"))+tr("\n\nПополнять внутренний баланс не нужно. Подписку можно оплатить напрямую через Telegram Stars в разделе тарифов.",
              "\n\nNo balance top-up is needed. Pay for a subscription directly in Telegram Stars from Plans."),
              InlineKeyboardMarkup(inline_keyboard=[[info.button("Тарифы","Plans","tariff:list")],[info.button("История Stars","Stars history","stars:history")],[menu_button()]]))
    text = section_title(tr("Пополнение")) + tr(
        "\n\n<b>Онлайн-пополнение пока недоступно.</b>\n\n"
        "Платёжная система не подключена. Деньги и платёжные данные не принимаются.\n"
        "Если START ещё не активирован, его можно выбрать бесплатно в разделе тарифов.",
        "\n\n<b>Online top-ups are not available yet.</b>\n\n"
        "The payment system is not connected. No money or payment details are accepted.\n"
        "If you have not used START yet, you can select it for free in Plans.")
    kb=InlineKeyboardMarkup(inline_keyboard=[
        [info.button("Тарифы","Plans","tariff:list")],
        [info.support_button()],
        [info.button("‹ К профилю","‹ Profile","balance:back")],
        [menu_button()]])
    return text,kb


@dp.callback_query(F.data == "balance:top_up")
async def balance_top_up_handler(callback: CallbackQuery):
    await edit_screen(callback,*unavailable_top_up_screen())
    await callback.answer()


@dp.callback_query(F.data.startswith("deposit:"))
async def deposit_amount_handler(callback: CallbackQuery):
    # Old keyboards may persist in Telegram; no amount creates a payment.
    await edit_screen(callback,*unavailable_top_up_screen())
    await callback.answer()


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
            section_title(tr('История')) + tr('\n\nПока у тебя нет финансовых операций.\n\n<i>Здесь будут отображаться пополнения и списания за VPN.</i>')
        )

    else:
        text = section_title(tr('История')) + "\n\n"

        for transaction in transactions:

            amount = format_money(
                transaction["amount"]
            )

            description = escape(
                (transaction.get("description") or tr('Операция'))[:200]
            )

            transaction_type = transaction.get(
                "transaction_type",
                ""
            )

            if transaction_type == "test_debit":
                operation_icon = "🧪"
                operation_name = tr('Тестовое списание')
                amount_prefix = "−"

            elif transaction_type == "test_credit":

                operation_icon = "🧪"
                operation_name = tr('Тестовое начисление (не платёж)')
                amount_prefix = "+"

            elif transaction_type == "deposit":
                operation_icon = "🟢"
                operation_name = tr('Пополнение')
                amount_prefix = "+"

            elif transaction_type == "purchase":
                operation_icon = "🔴"
                operation_name = tr('Покупка')
                amount_prefix = "-"

            else:
                operation_icon = "💰"
                operation_name = tr('Операция')
                amount_prefix = ""

            if english():
                # Legacy free-text descriptions are stored in Russian. Preserve
                # their structured operation and plan without translating arbitrary text.
                raw_description = transaction.get("description") or ""
                plan = next((p for p in ("STANDARD","PREMIUM","START") if p in raw_description), None)
                if plan and transaction_type == "purchase":
                    title = "Renewal" if raw_description.startswith("Продление") else "Purchase"
                    description = f"{title} · {plan}"
                else:
                    description = operation_name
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

@dp.callback_query(F.data.in_({"menu:help", "menu:support", "menu:language", "menu:about", "menu:documents", "menu:rules", "menu:privacy"}))
async def info_handler(callback: CallbackQuery):
    section = callback.data.split(":", 1)[1]
    text, keyboard = info.screen(section)
    await edit_screen(callback, text, keyboard)
    await callback.answer()


@dp.callback_query(F.data.startswith("help:"))
async def help_detail_handler(callback: CallbackQuery):
    topic = callback.data.split(":",1)[1]
    result = info.help_detail(topic)
    if result is None:
        await callback.answer(tr("Раздел не найден.", "Section not found."), show_alert=True)
        return
    await edit_screen(callback, *result)
    await callback.answer()


@dp.callback_query(F.data.startswith("lang:set:"))
async def language_set_handler(callback: CallbackQuery):
    code = callback.data.split(":",2)[2]
    if code not in {"ru","en"}:
        await callback.answer(tr("Язык недоступен.", "Language unavailable."), show_alert=True)
        return
    if not await set_user_language(callback.from_user.id, code):
        await callback.answer(tr("Сначала отправь /start.", "Send /start first."), show_alert=True)
        return
    token = language.set(code)
    try:
        await edit_screen(callback, await get_home_text(callback.from_user.id), main_inline_keyboard())
        await callback.answer(tr("Язык сохранён!", "Language saved!"))
    finally:
        language.reset(token)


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
    return security.is_owner(telegram_id)


@dp.message(Command("myid"))
async def myid_handler(message: Message):
    if message.chat.type == "private" and message.from_user is not None:
        await message.answer((
            format(tr('Твой Telegram ID: <code>'), '') +
            format(message.from_user.id, '') +
            '</code>'
        ))


@dp.message(Command("admin"))
async def admin_handler(message: Message):
    if not await require_owner(message):
        return
    stats = await get_admin_stats()
    active = stats["active"]
    pending = (len(await vpn_service.pending_users())
               if vpn_service is not None else None)
    backend = "Включена" if vpn_service is not None else "Отключена"
    notifications = "Включены" if os.getenv("NOTIFICATIONS_ENABLED", "true").strip().lower() in {"1", "true", "yes"} else "Отключены"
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
        "/admin_export_backup CONFIRM — зашифрованный экспорт",
        "/admin_export_check CONFIRM — проверка экспорта",
        "/admin_launch_confirm BACKUP/VPN CONFIRM — ручная отметка проверки",
        "/admin_referrals — сводка приглашений",
        "/admin_status — состояние сервиса",
        "/admin_finance — финансовая аналитика",
        "/admin_stars — состояние платежей Stars",
        "/admin_stars_live — реальный пилот Stars (только владелец)",
        "/admin_stars_reconcile — сверка операций Telegram",
        "/admin_stars_orders — реальные платежи",
        "/admin_sales — аналитика продаж Stars",
        "/admin_security — безопасность",
        "/admin_audit — журнал действий",
        "/admin_preflight — готовность к запуску",
        "/admin_emoji — оформление и премиум-эмодзи",
        "/admin_maintenance ON/OFF CONFIRM — режим техработ",
        "/admin_servers — серверы и состояние",
        "/admin_server ID ON/OFF CONFIRM — включить/отключить дополнительный сервер",
    ]
    if not stars_live.flag("ADMIN_TEST_CREDIT_ENABLED"):
        lines=[line for line in lines if not line.startswith(("/admin_credit ","/admin_debit "))]
    await message.answer("\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Пользователи", callback_data="owner:users"),
         InlineKeyboardButton(text="Промокоды", callback_data="owner:promos")],
        [InlineKeyboardButton(text="Приглашения", callback_data="owner:referrals"),
         InlineKeyboardButton(text="Резервные копии", callback_data="owner:backup")],
        [InlineKeyboardButton(text="Рассылки", callback_data="owner:broadcast"),
         InlineKeyboardButton(text="Серверы", callback_data="owner:servers")],
        [InlineKeyboardButton(text="Состояние", callback_data="owner:status"),
         InlineKeyboardButton(text="Техработы", callback_data="owner:maintenance")],
        [InlineKeyboardButton(text="Финансы", callback_data="owner:finance"),
         InlineKeyboardButton(text="Безопасность", callback_data="owner:security")],
        [InlineKeyboardButton(text="Готовность к запуску", callback_data="owner:preflight"),
         InlineKeyboardButton(text="Оформление", callback_data="owner:visual")],
        [InlineKeyboardButton(text="⭐ Продажи Stars",callback_data="owner:sales:30")],
    ]))


async def require_owner(message: Message) -> bool:
    if not security.private_actor(message):
        return False
    if not is_owner(message.from_user.id):
        await message.answer("Команда недоступна.")
        return False
    return True


async def maintenance_text():
    state = "ВКЛЮЧЕНЫ" if await maintenance_enabled() else "ВЫКЛЮЧЕНЫ"
    return (section_title("Техработы") + f"\n\nТехработы: <b>{state}</b>"
            "\nПокупки, START, продления и промокоды приостановлены при включении."
            "\nСтарые подтверждения отменяются. VPN, ключи, фоновые синхронизации и обычное истечение подписок продолжают работать."
            "\n\n/admin_maintenance ON CONFIRM — включить"
            "\n/admin_maintenance OFF CONFIRM — выключить")


@dp.message(Command("admin_maintenance"))
async def admin_maintenance_handler(message: Message):
    if not await require_owner(message):
        return
    args = (message.text or "").split()
    if len(args) == 1:
        await message.answer(await maintenance_text())
        return
    if len(args) != 3 or args[1].upper() not in {"ON", "OFF"} or args[2] != "CONFIRM":
        await message.answer("Используй /admin_maintenance ON CONFIRM или /admin_maintenance OFF CONFIRM.")
        return
    changed = await set_maintenance(message.from_user.id, args[1].upper() == "ON")
    await message.answer(("Режим изменён.\n" if changed else "Режим уже установлен.\n") + await maintenance_text())


async def admin_status_text():
    stats = await get_admin_stats()
    states, pending = await monitoring.snapshot()
    lines = [section_title("Состояние"), "",
             "Техработы: " + ("включены" if await maintenance_enabled() else "выключены"),
             f"Пользователи: {stats['users']} · новых за 24ч: {stats['new_24h']} · за 7д: {stats['new_7d']}",
             f"Активные подписки: {sum(stats['active'].values())}",
             f"Антиспам: отклонено запросов с запуска — {rate_limit.blocked}",
             "VPN-интеграция: " + ("включена" if vpn_service else "отключена / диагностика"),
             f"Уведомления в очереди: {pending}", ""]
    if vpn_service:
        lines.append(f"Ожидают синхронизации: {len(await vpn_service.pending_users())}")
        enabled, counts = await registry.enabled_servers(), await registry.counts()
        for sid in vpn_service.servers:
            if sid not in enabled and not counts.get(sid,0):
                lines.append(f"⚪ {sid} — отключён")
                continue
            row = states.get(sid)
            if not row:
                lines.append(f"⚪ {sid} — ожидает замера")
                continue
            state, good, bad, checked = row
            fresh = (datetime.now(timezone.utc)-datetime.fromisoformat(checked)).total_seconds() <= 600
            label = {"up":"🟢 доступна", "down":"🔴 сбой", "unknown":"⚪ уточняется"}[state]
            if not fresh:
                label = "⚪ замер устарел"
            elif good == 1 or bad == 1:
                label += " (повторная проверка)"
            lines.append(f"{sid} — {label} · {escape(checked)}")
    payment=states.get("@stars")
    if payment:
        fresh=0 <= (datetime.now(timezone.utc)-datetime.fromisoformat(payment[3])).total_seconds() <= 600
        lines.append("Сверка Stars: "+({"up":"🟢 успешна","down":"🔴 ошибка","unknown":"⚪ уточняется"}[payment[0]] if fresh else "⚪ замер устарел"))
    lines += ["", "Мониторинг проверяет API панели и доступный статус Xray, не сам VPN-туннель."]
    return "\n".join(lines)


@dp.message(Command("admin_status"))
async def admin_status_handler(message: Message):
    if await require_owner(message):
        await message.answer(await admin_status_text())


def admin_number(value: str, maximum: int = 2**63 - 1) -> int | None:
    if not value.isascii() or not value.isdecimal() or len(value) > 19:
        return None
    number = int(value)
    return number if 0 < number <= maximum else None


def visual_admin_text():
    lines=[section_title("Оформление"),"",
           "Выбери премиум-эмодзи из Telegram и отправь его одним сообщением:",
           "<code>/admin_emoji welcome</code> + эмодзи после пробела.",
           "Для других мест замени welcome на нужное название:", ""]
    lines += [visual.icon(role)+" · <code>"+role+"</code>" for role in visual.ROLES]
    lines += ["", "/admin_emoji ROLE OFF — вернуть обычный значок.",
              "Для баннера: отправь фото с подписью /admin_banner.",
              "/admin_banner OFF — отключить баннер.",
              "Баннер: "+("установлен" if visual.banner_file_id() else "не установлен"),
              "Кастомные эмодзи доступны при разрешении Telegram; при отказе используется обычный значок."]
    return "\n".join(lines)


@dp.message(Command("admin_emoji"))
async def admin_emoji_handler(message: Message):
    if not await require_owner(message):
        return
    args=(message.text or "").split(maxsplit=2)
    if len(args)==1:
        await visual.send_text(message.answer,visual_admin_text())
        return
    role=args[1].lower()
    if role not in visual.ROLES or len(args)!=3:
        await message.answer("Формат: /admin_emoji ROLE [премиум-эмодзи или OFF]. Список: /admin_emoji.")
        return
    if args[2].upper()=="OFF":
        await visual.reset_emoji(message.from_user.id,role)
        await message.answer("Обычный значок восстановлен.")
        return
    entities=[e for e in (message.entities or []) if e.type=="custom_emoji" and visual.valid_id(e.custom_emoji_id)]
    if len(entities)!=1:
        await message.answer("Отправь ровно один кастомный эмодзи после команды и названия раздела.")
        return
    emoji_id=entities[0].custom_emoji_id
    try:
        stickers=await bot.get_custom_emoji_stickers(custom_emoji_ids=[emoji_id])
        sticker=next((item for item in stickers if item.custom_emoji_id==emoji_id and item.type=="custom_emoji"),None)
        if sticker is None or not visual.valid_fallback(sticker.emoji):
            await message.answer("Telegram не подтвердил этот эмодзи. Попробуй другой значок.")
            return
        await visual.set_emoji(message.from_user.id,role,emoji_id,sticker.emoji)
    except Exception:
        logger.warning("Не удалось сохранить кастомный эмодзи.")
        await message.answer("Эмодзи не сохранён. Проверь доступность Telegram и повтори позже.")
        return
    await visual.send_text(message.answer,"Эмодзи сохранён: "+visual.icon(role)+" · <code>"+role+"</code>")


@dp.message(Command("admin_banner"))
async def admin_banner_handler(message: Message):
    if not await require_owner(message):
        return
    args=(message.text or message.caption or "").split()
    if len(args)==2 and args[1].upper()=="OFF":
        await visual.set_banner(message.from_user.id,None)
        await message.answer("Приветственный баннер отключён.")
        return
    photos=message.photo or (message.reply_to_message.photo if message.reply_to_message else None)
    if len(args)!=1 or not photos:
        await message.answer("Отправь фото с подписью /admin_banner или ответь на фото этой командой. /admin_banner OFF — выключить.")
        return
    try:
        await visual.set_banner(message.from_user.id,photos[-1].file_id)
    except ValueError:
        await message.answer("Фото не удалось сохранить. Попробуй другое.")
        return
    await message.answer("Баннер установлен. Он появится только у новых пользователей.")


async def preflight_screen():
    state=await readiness.snapshot(vpn_service)
    launch=await readiness.launch_checks()
    def mark(ok):
        return "✓" if ok else "⚠️"
    lines=[section_title("Готовность к запуску"),"",
           f"{mark(state['schema'])} Схема базы: {'на месте' if state['schema'] else 'неполная'}",
           f"{mark(state['owner'])} Владелец: {'настроен' if state['owner'] else 'не задан'}",
           f"{mark(state['private_db'] and state['private_dir'])} Права файлов базы",
           f"{mark(not state['maintenance'])} Техработы: {'включены' if state['maintenance'] else 'выключены'}",
           f"{mark(not state['test_money'])} Тестовые операции: {'включены (выключить перед продажами)' if state['test_money'] else 'выключены'}",
           f"{mark(state['copies'])} Локальные копии: {state['copies']}"]
    age=state["backup_age_hours"]
    if age is not None:
        lines.append(f"{mark(age<=48)} Последняя копия: {age:.1f} ч назад")
    restore=state["restore"]
    if restore:
        lines.append(f"{mark(restore[0]=='restore_check_ok')} Последняя проверка восстановления: "+
                     ("успешна" if restore[0]=="restore_check_ok" else "ошибка")+" · "+escape(restore[1]))
    else:
        lines.append("⚠️ Проверка восстановления ещё не проводилась")
    lines += ["", "<b>Серверы (последние замеры API)</b>"]
    if not state["panels"]:
        lines.append("⚠️ VPN отключён / диагностика")
    for item in state["panels"]:
        label={"ok":"панель отвечает","failed":"сбой","unknown":"нет свежего замера"}[item["state"]]
        lines.append(f"{escape(item['id'])}: {label} · "+("включён" if item["enabled"] else "отключён")+
                     (" · ⚠️ HTTP" if item["http"] else ""))
    if state["pending"] is not None:
        lines.append(f"Ожидают синхронизации: {state['pending']}")
    labels={"ready":"настроен","missing":"не задан","invalid":"неверный формат","dependency":"нет библиотеки"}
    lines += ["", "<b>Контроль перед запуском</b>",
              f"{mark(launch['integrity'])} Целостность рабочей БД",
              f"{mark(not launch['negative'] and not launch['duplicates'])} Отрицательные балансы: {launch['negative']} · дубли подписок: {launch['duplicates']}",
              f"{mark(launch['key']=='ready')} Ключ экспорта: {labels[launch['key']]}",
              "Локальный зашифрованный экспорт: "+escape(launch['latest'] or "нет"),
              "Внешняя копия (отметка владельца): "+(" · ".join(map(escape, launch['attestations']['offsite_confirm'])) if launch['attestations']['offsite_confirm'] else "не подтверждена"),
              "VPN на устройстве (отметка владельца): "+(escape(launch['attestations']['vpn_confirm'][1]) if launch['attestations']['vpn_confirm'] else "не подтверждён"),
              "", "<b>До коммерческого запуска</b>",
              "⚠️ Утвердить документы и сведения об операторе",
              "Повторять реальные тесты VPN и проверку внешней копии после изменений.",
              ("Публичные платежи настроены · см. /admin_stars_live" if stars_live.public_configured() else ("⚠️ Публичные платежи отключены · пилот настроен" if stars_live.configured() else "⚠️ Платёжная система отключена")),
              "<i>Это техническая сводка, не автоматический допуск к продажам.</i>"]
    kb=InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Серверы",callback_data="owner:servers"),
         InlineKeyboardButton(text="Безопасность",callback_data="owner:security")],
        [InlineKeyboardButton(text="Копии",callback_data="owner:backup")]])
    return "\n".join(lines),kb


@dp.message(Command("paysupport"))
async def pay_support_handler(message: Message):
    await message.answer(tr("NORDKEY / Платёжная поддержка\n\nПо вопросам платежей, возвратов и внутреннего баланса: @NordKeySupport. Укажи ID операции из /stars_payments, если он есть. Не отправляй пароли или VPN-ключи.",
                            "NORDKEY / Payment support\n\nFor payments, refunds and internal balance, contact @NordKeySupport. Include the operation ID from /stars_payments if available. Never send passwords or VPN keys."))


@dp.message(Command("admin_stars"))
async def admin_stars_status(message: Message):
    if await require_owner(message):
        text,kb=await stars_pilot_screen(message.from_user.id)
        await message.answer(text,reply_markup=kb)


LIVE_STATES={"granted":"Подписка оплачена","needs_refund":"Нужен возврат",
             "refund_pending":"Возврат ожидает сверки","refunded":"Возвращено",
             "refunded_review":"Возвращено; требуется сверка доступа"}


async def stars_pilot_screen(uid):
    reason=await stars_live.pilot_reason(uid,vpn_service)
    lines=[section_title("Stars · Управление оплатой"),"",
           "<b>Внимание: настоящие Stars.</b> Не демонстрация.",
           ("Публичные покупки настроены." if stars_live.public_configured() else "Публичные покупки закрыты.")+" Один платёж — 30 дней, без автопродления.",
           f"STANDARD — <b>{stars.STARS_PRICES['STANDARD']} ⭐</b>",
           f"PREMIUM — <b>{stars.STARS_PRICES['PREMIUM']} ⭐</b>","",
           ("⚠️ "+escape(reason)) if reason else "✓ Пилот готов к выставлению счёта."]
    public=await stars_live.public_reason(vpn_service)
    lines += ["","Публичный режим: "+(escape(public) if public else "✓ готов."),
              "Реальный пилотный возврат: "+("✓ подтверждён" if await stars_live.pilot_refunded() else "не подтверждён")]
    totals=await stars_live.totals()
    if totals:
        lines += ["","<b>Реальные операции (XTR, не рубли)</b>"]
        for state,count,amount in totals:
            lines.append(f"{LIVE_STATES.get(state,state)}: {count} · {amount} XTR")
    lines += ["","История: /stars_payments","Сверка: /admin_stars_reconcile",
              "Возврат: /admin_stars_refund ID CONFIRM","Все платежи: /admin_stars_orders"]
    buttons=[]
    if not reason:
        buttons += [[InlineKeyboardButton(text=f"Реальный счёт · {code} · {price} ⭐",callback_data=f"owner:sl:plan:{code}")] for code,price in stars.STARS_PRICES.items()]
    buttons += [[InlineKeyboardButton(text="Обновить",callback_data="owner:sl:home")]]
    return "\n".join(lines),InlineKeyboardMarkup(inline_keyboard=buttons)


@dp.message(Command("admin_stars_live"))
async def admin_stars_live_handler(message: Message):
    if await require_owner(message):
        text,kb=await stars_pilot_screen(message.from_user.id)
        await message.answer(text,reply_markup=kb)


@dp.callback_query(F.data.startswith("owner:sl:"))
async def stars_live_callback(callback: CallbackQuery):
    if not security.private_actor(callback) or not is_owner(callback.from_user.id):
        await callback.answer("Недоступно.",show_alert=True)
        return
    uid=callback.from_user.id
    action=callback.data[len("owner:sl:"):]
    if action=="home":
        text,kb=await stars_pilot_screen(uid)
        await callback.answer()
        await edit_screen(callback,text,kb)
        return
    if not action.startswith("plan:") or action[5:] not in stars.STARS_PRICES:
        await callback.answer("Недоступный тариф.",show_alert=True)
        return
    reason=await stars_live.pilot_reason(uid,vpn_service)
    if reason:
        await callback.answer(reason,show_alert=True)
        return
    code=action[5:]
    try:
        # Verify the desired panel, not just primary (future extra servers).
        server=await vpn_service.desired(uid,code)
        status=vpn_service.health.get(server.id)
        if not status or not status.ok or status.xray_state in {"stop","error"} or not 0 <= (datetime.now(timezone.utc)-status.checked_at).total_seconds() <= 600 or code not in server.client.config.inbounds:
            raise ValueError("Нет свежей успешной проверки выбранной панели.")
        payload,price=await stars_live.create(uid,code)
    except ValueError as exc:
        await callback.answer(str(exc),show_alert=True)
        return
    except Exception:
        await callback.answer("Не удалось создать счёт.",show_alert=True)
        return
    await callback.answer()
    try:
        await bot.send_invoice(chat_id=uid,title=f"NordKey {code} · 30 дней",
            description="Реальная оплата Telegram Stars. Одноразовый доступ на 30 дней, без автопродления. Поддержка: @NordKeySupport.",
            payload=payload,currency="XTR",prices=[LabeledPrice(label=f"{code} · 30 дней",amount=price)],
            provider_token="",start_parameter="nordkey-stars-pilot")
    except Exception:
        logger.warning("Отправка реального счёта Stars не подтверждена.")
        await callback.message.answer("Не удалось подтвердить отправку счёта. Если счёт появился, не оплачивай его повторно. Проверь историю.")


@dp.pre_checkout_query()
async def stars_pre_checkout(query):
    ok=False
    try:
        uid=query.from_user.id
        details=await stars_live.order_details(uid,query.invoice_payload)
        if details:
            code,digest=details
            if digest:
                docs=commerce_docs.load()
                if docs and docs.digest==digest and not await stars_live.public_reason(vpn_service):
                    await public_panel_ready(uid,code)
                    ok=await stars_live.approve(uid,query.invoice_payload,query.total_amount,query.currency,query.id,terms_digest=digest)
            elif not await stars_live.pilot_reason(uid,vpn_service):
                ok=await stars_live.approve(uid,query.invoice_payload,query.total_amount,query.currency,query.id)
    except Exception:
        logger.warning("Проверка Stars не пройдена.")
    if ok:
        await query.answer(ok=True)
    else:
        await query.answer(ok=False,error_message="Оплата недоступна, счёт устарел или изменился. Открой новый счёт.")


@dp.message(F.successful_payment)
async def stars_successful_payment(message: Message):
    p=message.successful_payment
    if p.currency!="XTR":
        return
    uid=message.from_user.id
    # Never require enabled flag now: an approved charge may settle after pause.
    try:
        result=await stars_live.receive(uid,p.invoice_payload,p.total_amount,p.currency,p.telegram_payment_charge_id,
                                  bool(getattr(p,"is_recurring",False)))
    except Exception:
        logger.error("Подтверждённый платёж Stars не сохранён; требуется сверка.")
        await message.answer("Результат не подтверждён внутренним учётом. Не плати повторно. /paysupport")
        return
    if result["state"]=="granted":
        await message.answer(section_title("Оплата Stars")+"\n\n"
            +("✓ Платёж уже учтён." if result["duplicate"] else "✓ Платёж получен, подписка оформлена.")
            +(f"\nРеферальный бонус: +{result['bonus_days']} дн." if result.get("bonus_days") else "")
            +f"\nСумма: {p.total_amount} XTR\nДо: {format_subscription_date(result['end'])}\nID: <code>{result['id']}</code>"
            +"\n\nПолучить или обновить VPN-ключ можно по кнопке. /paysupport",
            reply_markup=vpn_key_keyboard())
    else:
        await message.answer(f"Платёж {p.total_amount} XTR записан: {LIVE_STATES.get(result['state'],result['state'])}.\n"
                             f"ID: <code>{result['id']}</code>\nНе оплачивай повторно. /paysupport")


@dp.message(F.refunded_payment)
async def stars_refunded_payment(message: Message):
    p=message.refunded_payment
    if p.currency!="XTR":
        return
    status=await stars.finish_refund(message.from_user.id,p.telegram_payment_charge_id,p.total_amount,p.invoice_payload)
    if status:
        await message.answer(f"Возврат {p.total_amount} XTR: {LIVE_STATES.get(status,status)}. /paysupport")


async def stars_history_text(uid):
    rows=await stars_live.history(uid)
    lines=[section_title(tr("Платежи Stars","Stars payments")),""]
    for receipt,amount,state,created,end in rows:
        lines += [f"{amount} XTR · {escape(LIVE_STATES.get(state,state))}",
                  f"<code>{receipt}</code> · {escape(created[:10])}",""]
    if not rows:
        lines.append(tr("Реальных платежей нет.","No real payments."))
    return "\n".join(lines)+"\n/paysupport"


@dp.message(Command("stars_payments"))
async def stars_payment_history(message: Message):
    await message.answer(await stars_history_text(message.from_user.id))


@dp.callback_query(F.data=="stars:history")
async def stars_history_callback(callback: CallbackQuery):
    await edit_screen(callback,await stars_history_text(callback.from_user.id),
                      InlineKeyboardMarkup(inline_keyboard=[[info.button("‹ К тарифам","‹ Plans","tariff:list")],[menu_button()]]))
    await callback.answer()


@dp.message(Command("terms","privacy"))
async def public_documents_command(message: Message):
    section="privacy" if (message.text or "").split()[0].split("@")[0]=="/privacy" else "rules"
    text,kb=info.screen(section)
    await message.answer(text,reply_markup=kb)


@dp.message(Command("admin_stars_orders"))
async def admin_stars_orders(message: Message):
    if not await require_owner(message):
        return
    rows=await stars_live.recent_transactions()
    lines=[section_title("Реальные платежи Stars"),""]
    for receipt,uid,amount,state,created,code in rows:
        lines += [f"{escape(code or '—')} · {amount} XTR · {escape(LIVE_STATES.get(state,state))}",
                  f"Пользователь: <code>{uid}</code> · {escape(created[:10])}",f"ID: <code>{receipt}</code>",""]
    if not rows:
        lines.append("Реальных платежей нет.")
    await message.answer("\n".join(lines))


@dp.message(Command("admin_stars_reconcile"))
async def admin_stars_reconcile(message: Message):
    if not await require_owner(message):
        return
    await message.answer("Сверяю реальные операции Telegram Stars...")
    complete,issues=await stars_live.reconcile(bot)
    await message.answer(f"Сверка: {'завершена' if complete else 'неполная'}; требуют проверки: {issues}.\n/admin_stars_live")


@dp.message(Command("admin_stars_refund"))
async def admin_stars_refund(message: Message):
    if not await require_owner(message):
        return
    args=(message.text or "").split()
    if len(args)!=3 or len(args[1])!=32 or any(ch not in "0123456789abcdef" for ch in args[1]) or args[2]!="CONFIRM":
        await message.answer("Формат: /admin_stars_refund ID_ИЗ_STARS_PAYMENTS CONFIRM. Это настоящий полный возврат.")
        return
    try:
        uid,status=await stars_live.refund(bot,args[1])
    except ValueError as exc:
        await message.answer(escape(str(exc)))
        return
    except Exception:
        await message.answer("Результат возврата неизвестен. Не повторяй запрос; выполни /admin_stars_reconcile.")
        return
    await message.answer(f"Статус возврата: {LIVE_STATES.get(status,status)}. Сверка: /admin_stars_reconcile.")
    # Existing VPN worker reconciles absolute subscription expiry after refund.


_stars_demo_lock=asyncio.Lock()


@dp.message(Command("admin_stars_demo"))
async def admin_stars_demo_handler(message: Message):
    if not await require_owner(message):
        return
    if not stars_live.flag("NORDKEY_STARS_DEMO_ENABLED"):
        await message.answer("Демо Stars отключено. Рабочие данные сохранены.")
        return
    try:
        async with _stars_demo_lock:
            text,kb=await stars_demo_ui.dashboard(message.from_user.id)
        await message.answer(text,reply_markup=kb)
    except Exception:
        logger.warning("Не удалось открыть демо Stars.")
        await message.answer("Демо недоступно. Рабочие данные не затронуты.")


@dp.callback_query(F.data.startswith(stars_demo_ui.PREFIX))
async def admin_stars_demo_callback(callback: CallbackQuery):
    if not security.private_actor(callback) or not is_owner(callback.from_user.id):
        await callback.answer("Недоступно.",show_alert=True)
        return
    if not stars_live.flag("NORDKEY_STARS_DEMO_ENABLED"):
        await callback.answer("Демо отключено.",show_alert=True)
        return
    try:
        async with _stars_demo_lock:
            text,kb=await stars_demo_ui.dispatch(callback.from_user.id,callback.data[len(stars_demo_ui.PREFIX):])
    except ValueError as exc:
        await callback.answer(str(exc),show_alert=True)
        return
    except Exception:
        logger.warning("Ошибка демонстрации Stars.")
        await callback.answer("Ошибка демо. Проверь историю; рабочие данные не затронуты.",show_alert=True)
        return
    await callback.answer()
    await edit_screen(callback,text,kb)


@dp.message(Command("admin_preflight"))
async def admin_preflight_handler(message: Message):
    if await require_owner(message):
        text,kb=await preflight_screen()
        await message.answer(text,reply_markup=kb)


AUDIT_LABELS = {
    "test_credit":"Тестовое начисление", "test_debit":"Тестовое списание",
    "extend":"Продление доступа", "revoke":"Отключение доступа",
    "maintenance_on":"Включены техработы", "maintenance_off":"Выключены техработы",
    "promo_create":"Создан промокод", "promo_disable":"Отключён промокод",
    "server_on":"Сервер включён", "server_off":"Сервер отключён",
    "broadcast_draft":"Черновик рассылки", "broadcast_queue":"Рассылка в очереди",
    "finance_income":"Записано поступление", "finance_expense":"Записан расход",
    "finance_void":"Отменена запись финансов", "sync_ok":"Синхронизация выполнена",
    "sync_failed":"Синхронизация не выполнена", "backup_ok":"Резервная копия создана",
    "backup_failed":"Ошибка копирования", "restore_check_ok":"Проверка восстановления пройдена",
    "restore_check_failed":"Ошибка проверки восстановления",
    "export_ok":"Зашифрованный экспорт", "export_failed":"Ошибка экспорта",
    "export_check_ok":"Экспорт проверен", "export_check_failed":"Ошибка проверки экспорта",
    "offsite_confirm":"Владелец подтвердил внешнюю копию", "vpn_confirm":"Владелец подтвердил тест VPN",
    "emoji_set":"Эмодзи изменён", "emoji_reset":"Эмодзи сброшен",
    "banner_set":"Баннер установлен", "banner_reset":"Баннер отключён",
}


async def audit_screen(page=1):
    rows,total,page,pages=await security.audit_page(page)
    lines=[section_title("Журнал действий"),f"Страница {page}/{pages} · записей: {total}",""]
    for row_id,owner,action,target,value,created in rows:
        details=[]
        if target:
            details.append(escape(target))
        if value is not None:
            if action in {"test_credit","test_debit","finance_income","finance_expense"}:
                details.append(format_money(value))
            elif action in {"extend","promo_create"}:
                details.append(f"{value} дн.")
            elif action=="broadcast_draft":
                details.append(f"получателей: {value}")
        lines += [f"<b>#{row_id} · {AUDIT_LABELS.get(action,'Действие')}</b>" +
                  (" · "+ " · ".join(details) if details else ""),
                  f"{escape(created)} · владелец <code>{owner}</code>"]
    if not rows:
        lines.append("Пока нет записей.")
    lines.append("\nЖурнал действует с версии 2.6. Старые операции не реконструируются.")
    nav=[]
    if page>1:
        nav.append(InlineKeyboardButton(text="‹ Назад",callback_data=f"owner:audit:{page-1}"))
    if page<pages:
        nav.append(InlineKeyboardButton(text="Далее ›",callback_data=f"owner:audit:{page+1}"))
    kb=InlineKeyboardMarkup(inline_keyboard=([nav] if nav else [])+[
        [InlineKeyboardButton(text="‹ Безопасность",callback_data="owner:security")]])
    return "\n".join(lines),kb


async def security_screen():
    def perm_label(path,mode):
        status=security.private_file_status(path,mode)
        return "ограничены" if status is True else "требуют проверки" if status is False else "нет данных"
    copies=security.backup_files(ops.db.DB_PATH.parent/"backups")
    last=await security.last_restore_check()
    _,total,_,_=await security.audit_page()
    test_mode=os.getenv("ADMIN_TEST_CREDIT_ENABLED","false").strip().lower() in {"1","true","yes"}
    http_panels=sum(server.client.config.panel_url.startswith("http:") for server in vpn_service.servers.values()) if vpn_service else None
    lines=[section_title("Безопасность"),"",
           "Доступ: только владелец, личный чат",
           "Права папки БД: "+perm_label(ops.db.DATA_DIR,0o700),
           "Права файла БД: "+perm_label(ops.db.DB_PATH,0o600),
           f"Тестовые финансовые команды: {'включены' if test_mode else 'выключены'}",
           "Панели через HTTP: "+(str(http_panels) if http_panels is not None else "нет данных"),
           f"Журнал действий: {total} записей",
           f"Резервные копии: {len(copies)}",
           "Последняя проверка восстановления: "+(("пройдена" if last[0]=="restore_check_ok" else "ошибка")+" · "+escape(last[1]) if last else "ещё не проводилась"),
           "", "Команды: /admin_backup и /admin_restore_check CONFIRM",
           "<i>Ежедневные локальные копии не зашифрованы. Для выгрузки используй /admin_export_backup CONFIRM. Проверка не восстанавливает рабочую базу и не обращается к VPN. Журнал не защищён от изменения человеком с доступом к серверу.</i>"]
    return "\n".join(lines),InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Журнал действий",callback_data="owner:audit:1")]])


@dp.message(Command("admin_security"))
async def admin_security_handler(message: Message):
    if await require_owner(message):
        text,kb=await security_screen()
        await message.answer(text,reply_markup=kb)


@dp.message(Command("admin_audit"))
async def admin_audit_handler(message: Message):
    if not await require_owner(message):
        return
    args=(message.text or "").split()
    page=admin_number(args[1],1000000) if len(args)==2 else 1
    if len(args)>2 or not page:
        await message.answer("Формат: /admin_audit [страница].")
        return
    text,kb=await audit_screen(page)
    await message.answer(text,reply_markup=kb)


async def external_audit(message,action,target=""):
    try:
        await ops.db.record_admin_audit(message.from_user.id,action,target)
    except Exception:
        logger.warning("Внешнее действие завершилось, но журнал недоступен.")
        await message.answer("⚠️ Запись в журнале не подтверждена. Проверь состояние операции.")


@dp.message(Command("admin_export_backup", "admin_export_check"))
async def admin_export_handler(message: Message):
    if not await require_owner(message):
        return
    args=(message.text or "").split()
    if len(args)!=2 or args[1]!="CONFIRM":
        await message.answer("Команды: /admin_export_backup CONFIRM или /admin_export_check CONFIRM.")
        return
    if encrypted_backup.key_status()!="ready":
        await message.answer("Ключ экспорта не настроен или недоступна библиотека. Проверь NORDKEY_BACKUP_KEY в окружении. Не присылай ключ в Telegram.")
        return
    checking=args[0].split("@")[0]=="/admin_export_check"
    action="export_check" if checking else "export"
    try:
        if checking:
            path, _, digest=await ops.check_encrypted_export()
        else:
            path, digest=await ops.make_encrypted_export()
    except Exception:
        await external_audit(message,action+"_failed")
        await message.answer("❌ Экспорт не выполнен или не прошёл проверку. Проверь ключ, целостность базы, свободное место и лимит 16 МиБ. Рабочая база не изменена.")
        return
    await external_audit(message,action+"_ok",path.name.split(".")[0])
    await message.answer("✓ Зашифрованная копия проверена.\n"
                         f"<code>data/exports/{escape(path.name)}</code>\n"
                         f"SHA-256: <code>{digest}</code>\n\n"
                         "Выгрузи файл через BotHost на доверенное отдельное устройство. Ключ храни отдельно. "
                         "После независимой проверки выгруженной копии: /admin_launch_confirm BACKUP CONFIRM.")


@dp.message(Command("admin_launch_confirm"))
async def admin_launch_confirm_handler(message: Message):
    if not await require_owner(message):
        return
    args=(message.text or "").split()
    if len(args)!=3 or args[1] not in {"BACKUP","VPN"} or args[2]!="CONFIRM":
        await message.answer("Формат: /admin_launch_confirm BACKUP CONFIRM (выгрузка и независимая проверка последнего экспорта) или /admin_launch_confirm VPN CONFIRM (реальный тест на своём устройстве).")
        return
    if args[1]=="BACKUP":
        try:
            path, _, _=await ops.check_encrypted_export()
        except Exception:
            await message.answer("Нет проверенного последнего экспорта. Сначала /admin_export_backup CONFIRM.")
            return
        action,target="offsite_confirm",path.name.split(".")[0]
    else:
        action,target="vpn_confirm",""
    try:
        await ops.db.record_admin_audit(message.from_user.id,action,target)
    except Exception:
        await message.answer("Отметку не удалось сохранить.")
        return
    await message.answer("✓ Отметка владельца сохранена. Бот не проверяет внешнее хранилище и устройство напрямую. /admin_preflight")


@dp.message(Command("admin_restore_check"))
async def admin_restore_check_handler(message: Message):
    if not await require_owner(message):
        return
    args=(message.text or "").split()
    if len(args)!=2 or args[1]!="CONFIRM":
        await message.answer("Формат: /admin_restore_check CONFIRM. Только проверка отдельной копии, без изменения рабочей базы.")
        return
    try:
        result=await ops.check_latest_backup()
    except FileNotFoundError:
        await message.answer("Копий пока нет. Сначала /admin_backup.")
        return
    except Exception:
        await external_audit(message,"restore_check_failed")
        await message.answer("❌ Копия не прошла проверку. Рабочая база не изменена. Создай свежую копию и повтори.")
        return
    await external_audit(message,"restore_check_ok")
    counts=result["counts"]
    lines=[section_title("Проверка восстановления"),"✓ Копия успешно восстановлена во временную SQLite.",
           "Целостность, внешние ключи, базовая схема, количество записей и пробная запись проверены.",
           f"Копия: <code>{escape(result['name'])}</code>",
           f"Пользователи: {counts['users']} · подписки: {counts['subscriptions']} · операции: {counts['transactions']}"]
    if result["missing"]:
        lines.append("Копия старой схемы, отсутствуют таблицы: "+escape(", ".join(result["missing"]))+".")
    lines.append("Временная база удалена. Рабочая база и VPN не изменены.")
    await message.answer("\n".join(lines))


def signed_money(amount):
    return ("−" if amount < 0 else "") + format_money(abs(amount))


async def finance_screen(period="30"):
    stats = await finance.summary(period)
    wallet, cash = stats["wallet"], stats["cash"]
    def amounts(source, kind):
        row = source.get(kind, {})
        return row.get("count",0), row.get("sum",0)
    income_count, income = amounts(cash,"income")
    expense_count, expense = amounts(cash,"expense")
    purchases, spent = amounts(wallet,"purchase")
    credit_count, credit = amounts(wallet,"test_credit")
    debit_count, debit = amounts(wallet,"test_debit")
    deposits, deposit_sum = stats["paid_deposits"]
    pending, pending_sum = stats["pending"]
    label = {"7":"7 дней","30":"30 дней","all":"Всё время"}[period]
    lines = [section_title("Финансы"), f"Период: <b>{label}</b> · UTC", "",
             "<b>Денежный журнал (ручной учёт)</b>",
             f"Поступления: {format_money(income)} · {income_count} записей",
             f"Расходы: {format_money(expense)} · {expense_count} записей",
             f"Денежный результат: <b>{signed_money(income-expense)}</b>",
             "<i>Только внесённые владельцем записи, не бухгалтерская прибыль. Stars учитываются отдельно.</i>",
             "", "<b>Внутренний баланс — не выручка</b>",
             f"Покупки и продления: {purchases} · {format_money(spent)}",
             f"Уникальных покупателей: {stats['buyers']}",
             f"Тестовые начисления: {credit_count} · {format_money(credit)}",
             f"Тестовые списания: {debit_count} · {format_money(debit)}",
             f"Пополнения со статусом paid: {deposits} · {format_money(deposit_sum)}",
             "<i>История БД не подтверждает реальный платёж и не разделяет покупки по источнику средств.</i>",
             "", "<b>На текущий момент</b>",
             f"Баланс всех пользователей: {format_money(stats['balance'])}",
             f"Ожидающие пополнения: {pending} · {format_money(pending_sum)}",
             "Активные тарифы: " + " · ".join(f"{code}: {stats['active'].get(code,0)}" for code in ("START","STANDARD","PREMIUM"))]
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=("✓ " if period==key else "")+name,callback_data="owner:finance:"+key)
         for key,name in (("7","7 дней"),("30","30 дней"),("all","Всё время"))],
        [InlineKeyboardButton(text="Денежный журнал",callback_data="owner:ledger:1")],
    ])
    return "\n".join(lines),kb


async def sales_screen(period="30"):
    stats=await growth.analytics(period)
    states=stats["states"]
    good,amount=states.get("granted",(0,0))
    refunded=sum(states.get(k,(0,0))[1] for k in ("refunded","refunded_review"))
    pending=sum(states.get(k,(0,0))[0] for k in ("needs_refund","refund_pending","refunded_review"))
    lines=[section_title("Продажи Stars"),"Период: "+{"7":"7 дней","30":"30 дней","all":"Всё время"}[period]+" · UTC","",
        f"Оплаченные и не возвращённые покупки: <b>{good} · {amount} XTR</b>",
        f"Покупателей: {stats['buyers']} · продлений: {stats['renewals']}",
        f"Возвращено по покупкам периода: {refunded} XTR",
        f"Требуют проверки: {pending}","",
        *[f"{code}: {n} · {total} XTR" for code,n,total in stats["tiers"]],
        "","<i>По дате исходной покупки и текущему статусу. Только публичные счета, без пилота. Не баланс Telegram и не чистая прибыль.</i>"]
    kb=InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=("✓ " if period==k else "")+label,callback_data="owner:sales:"+k) for k,label in (("7","7 дней"),("30","30 дней"),("all","Всё время"))],
        [InlineKeyboardButton(text="Реальные операции",callback_data="owner:sl:home")]])
    return "\n".join(lines),kb


@dp.message(Command("admin_sales"))
async def admin_sales(message: Message):
    if await require_owner(message):
        parts=(message.text or "").split()
        period=parts[1] if len(parts)==2 else "30"
        if period not in {"7","30","all"}:
            await message.answer("/admin_sales 7/30/all")
            return
        text,kb=await sales_screen(period)
        await message.answer(text,reply_markup=kb)


async def ledger_screen(page=1):
    rows,total = await finance.recent_entries(page)
    pages = max(1,(total+finance.PAGE_SIZE-1)//finance.PAGE_SIZE)
    if page > pages:
        page = pages
        rows,total = await finance.recent_entries(page)
    lines = [section_title("Денежный журнал"),f"Страница {page}/{pages} · записей: {total}",""]
    for entry_id,kind,amount,note,created,voided in rows:
        label = "Поступление" if kind=="income" else "Расход"
        suffix = " · отменена" if voided else ""
        lines += [f"<b>#{entry_id}</b> · {label} · {format_money(amount)}{suffix}",
                  escape(created[:10])+" · "+escape(note)]
    if not rows:
        lines.append("Пока нет записей.")
    lines += ["", "/admin_expense СУММА ОПИСАНИЕ CONFIRM — расход",
              "/admin_income СУММА ОПИСАНИЕ CONFIRM — фактически полученные деньги (ручная запись)",
              "/admin_finance_void ID CONFIRM — исправить ошибочную запись",
              "<i>Журнал не меняет балансы, не принимает платежи и не выполняет возвраты. Не записывай тестовые деньги.</i>"]
    nav=[]
    if page>1:
        nav.append(InlineKeyboardButton(text="‹ Назад",callback_data=f"owner:ledger:{page-1}"))
    if page<pages:
        nav.append(InlineKeyboardButton(text="Далее ›",callback_data=f"owner:ledger:{page+1}"))
    kb = InlineKeyboardMarkup(inline_keyboard=([nav] if nav else [])+[
        [InlineKeyboardButton(text="‹ Финансы",callback_data="owner:finance:30")]])
    return "\n".join(lines),kb


@dp.message(Command("admin_finance"))
async def admin_finance_handler(message: Message):
    if not await require_owner(message):
        return
    args=(message.text or "").split()
    period=args[1].lower() if len(args)==2 else "30"
    if len(args)>2 or period not in finance.PERIODS:
        await message.answer("Формат: /admin_finance [7|30|all].")
        return
    text,kb=await finance_screen(period)
    await message.answer(text,reply_markup=kb)


@dp.message(Command("admin_ledger"))
async def admin_ledger_handler(message: Message):
    if not await require_owner(message):
        return
    args=(message.text or "").split()
    page=admin_number(args[1],1000000) if len(args)==2 else 1
    if len(args)>2 or not page:
        await message.answer("Формат: /admin_ledger [страница].")
        return
    text,kb=await ledger_screen(page)
    await message.answer(text,reply_markup=kb)


@dp.message(Command("admin_expense","admin_income"))
async def admin_finance_entry_handler(message: Message):
    if not await require_owner(message):
        return
    args=(message.text or "").split(maxsplit=2)
    kind="expense" if args and args[0].split("@")[0]=="/admin_expense" else "income"
    note, sep, confirmation = args[2].rpartition(" ") if len(args)==3 else ("","","")
    if confirmation!="CONFIRM" or not note.strip():
        await message.answer("Формат: /admin_"+kind+" СУММА ОПИСАНИЕ CONFIRM. Только реальные деньги; баланс не изменится.")
        return
    try:
        amount=finance.parse_amount(args[1])
        entry=await finance.add_entry(message.from_user.id,kind,amount,note,
                                     f"finance:{message.from_user.id}:{message.message_id}")
    except ValueError as error:
        await message.answer(escape(str(error)))
        return
    await message.answer(f"Запись #{entry} сохранена в денежном журнале: {format_money(amount)}. Баланс не изменён.")


@dp.message(Command("admin_finance_void"))
async def admin_finance_void_handler(message: Message):
    if not await require_owner(message):
        return
    args=(message.text or "").split()
    entry=admin_number(args[1]) if len(args)==3 else None
    if not entry or args[-1]!="CONFIRM":
        await message.answer("Формат: /admin_finance_void ID CONFIRM. Это исправление записи, не возврат средств.")
        return
    try:
        changed=await finance.void_entry(message.from_user.id,entry)
    except ValueError as error:
        await message.answer(escape(str(error)))
        return
    await message.answer("Запись исключена из расчётов, история сохранена." if changed else "Запись уже отменена.")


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
        lines.append(f"• {escape(row['server_id'])} / inbound {row['inbound_id']}: "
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
        await external_audit(message,"sync_failed",str(uid))
        await message.answer("Синхронизация пока не выполнена. Фоновая задача повторит попытку.")
    except Exception:
        logger.warning("Ошибка административной синхронизации.")
        await external_audit(message,"sync_failed",str(uid))
        await message.answer("Временная ошибка синхронизации.")
    else:
        await external_audit(message,"sync_ok",str(uid))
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
        code = await create_promo(args[1], args[2], days, count, owner_id=message.from_user.id)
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
        changed = await disable_promo(args[1], owner_id=message.from_user.id)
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
        await message.answer(tr('Чтобы активировать промокод, отправь /promo КОД.'))
        return
    try:
        result = await redeem_promo(message.from_user.id, args[1])
    except ValueError as error:
        await message.answer(escape(safe_error(error, "Unable to redeem this promo code. Check it or contact support.")))
        return
    # SQLite уже обновлена; VPN worker или кнопка ключа подхватит изменение.
    await visual.send_text(message.answer,
        section_title(tr('Промокод')) + (
            '\n\n'+visual.icon('success')+' <b>' +
            format(result['tariff_code'], '') +
            '</b> · +' +
            format(day_label(result['days']), '') +
            format(tr('\nДоступ до '), '') +
            format(format_subscription_date(result['expires_at']), '') +
            format(tr('\n\nПолучить обновлённый VPN-ключ можно по кнопке ниже.'), '')
        ),
        reply_markup=vpn_key_keyboard()
    )



async def referral_admin_text():
    async with ops.db.db_connection() as conn:
        cur = await conn.execute("""
            SELECT COUNT(*), COUNT(DISTINCT inviter_id), COUNT(awarded_at),
                   COALESCE(SUM(reward_days),0) FROM referral_invites
        """)
        count, owners, rewarded, days = await cur.fetchone()
    rewards=await growth.counts()
    text=(section_title("Приглашения") + f"\n\nДоступных бонусов: {rewards.get('available',0)} · использовано: {rewards.get('used',0)} · на проверке: {rewards.get('review',0)} · отозвано: {rewards.get('revoked',0)}\nРегистрации: <b>{count}</b>\nПригласившие: {owners}"
            f"\nС историческим начислением: {rewarded}\nБез начисления: {count-rewarded}\nИсторически начислено дней: {days}")
    review=await growth.review_rows()
    if review:
        text+="\n\n<b>Ручная проверка (до 10)</b>"
        for inviter,invited,source,applied in review:
            text+=f"\nПригласивший {inviter} · друг {invited}\nИсточник: <code>{escape(source)}</code>\nПрименён: <code>{escape(applied or '—')}</code>"
    return text



@dp.callback_query(F.data.startswith("owner:"))
async def owner_menu_handler(callback: CallbackQuery):
    if not security.private_actor(callback) or not is_owner(callback.from_user.id):
        await callback.answer("Недоступно.", show_alert=True)
        return
    action = callback.data.split(":",1)[1]
    await callback.answer()
    if action == "visual":
        await visual.send_text(callback.message.answer,visual_admin_text())
        return
    if action == "preflight":
        text,kb=await preflight_screen()
        await callback.message.answer(text,reply_markup=kb)
        return
    if action == "security":
        text,kb=await security_screen()
        await callback.message.answer(text,reply_markup=kb)
        return
    if action.startswith("audit:"):
        page=admin_number(action.split(":",1)[1],1000000)
        if page:
            text,kb=await audit_screen(page)
            await edit_screen(callback,text,kb)
        return
    if action.startswith("sales:"):
        period=action.split(":",1)[1]
        if period in {"7","30","all"}:
            text,kb=await sales_screen(period)
            await edit_screen(callback,text,kb)
        return
    if action == "finance":
        text,kb=await finance_screen()
        await callback.message.answer(text,reply_markup=kb)
        return
    if action.startswith("finance:"):
        period=action.split(":",1)[1]
        if period in finance.PERIODS:
            text,kb=await finance_screen(period)
            await edit_screen(callback,text,kb)
        return
    if action.startswith("ledger:"):
        page=admin_number(action.split(":",1)[1],1000000)
        if page:
            text,kb=await ledger_screen(page)
            await edit_screen(callback,text,kb)
        return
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
        files = security.backup_files(ops.db.DB_PATH.parent / "backups")
        latest = escape(files[0].name) if files else "ещё нет"
        text = (section_title("Копии") + f"\n\nЛокальных копий: {len(files)}\nПоследняя: {latest}"
                "\nЕжедневно, до 7 копий на диске бота.\n/admin_backup — создать сейчас.\n/admin_restore_check CONFIRM — проверить восстановление.\n/admin_export_backup CONFIRM — экспорт в data/exports.\n/admin_export_check CONFIRM — проверка экспорта.\n/admin_launch_confirm BACKUP CONFIRM — после проверки выгруженной копии.")
    elif action == "status":
        text = await admin_status_text()
    elif action == "maintenance":
        text = await maintenance_text()
    elif action == "servers":
        text = await admin_servers_text()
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
        await external_audit(message,"backup_failed")
        await message.answer("Ошибка резервного копирования. Проверь диск и логи.")
        return
    await external_audit(message,"backup_ok")
    await message.answer(f"Локальная копия создана: <code>{escape(path.name)}</code>\n"
                         "Проверка SQLite пройдена. Копии содержат секретные данные; не отправляются в Telegram.")


@dp.message(Command("admin_referrals"))
async def admin_referrals_handler(message: Message):
    if await require_owner(message):
        await message.answer(await referral_admin_text())


def health_label(server_id: str) -> str:
    status = vpn_service.health.get(server_id) if vpn_service else None
    if not status:
        return tr('Не проверен')
    age = (datetime.now(timezone.utc) - status.checked_at).total_seconds()
    if age > 600:
        return tr('Замер устарел')
    if status.xray_state in {"stop", "error"}:
        return tr('Xray остановлен / ошибка')
    return tr('Панель доступна') if status.ok else tr('Проверка панели не пройдена')


@dp.callback_query(F.data == "server:list")
async def server_list_handler(callback: CallbackQuery):
    uid = callback.from_user.id
    sub = await get_active_subscription(uid)
    if not sub:
        await callback.answer(tr('Нужна активная подписка.'), show_alert=True)
        return
    if not vpn_service:
        await callback.answer(tr('VPN пока не настроен.'), show_alert=True)
        return
    chosen = await vpn_service.desired(uid, sub["tariff_code"])
    enabled = await registry.enabled_servers()
    lines = [section_title(tr('Серверы')), "",
             (
                 format(tr('Тариф: <b>'), '') +
                 format(escape(sub['tariff_code']), '') +
                 '</b>'
             ),
             (
                 format(tr('Выбран: <b>'), '') +
                 format(escape(tr(chosen.label)), '') +
                 '</b>'
             ), ""]
    buttons = []
    for id_, server in vpn_service.servers.items():
        if id_ not in enabled:
            continue
        if not server.permits(sub["tariff_code"]):
            lines.append((
                '🔒 ' +
                format(escape(tr(server.label)), '') +
                ' — ' +
                format(server.tier.upper(), '')
            ))
            continue
        lines.append((
            format('✓' if chosen.id == id_ else '•', '') +
            ' ' +
            format(escape(tr(server.label)), '') +
            ' — ' +
            format(health_label(id_), '')
        ))
        if chosen.id != id_:
            buttons.append([InlineKeyboardButton(text=tr(server.label), callback_data=f"server:select:{id_}")])
    if sub["tariff_code"] == "START":
        lines += ["", tr('START использует основной сервер; смена локации доступна на платном тарифе.')]
    else:
        lines += ["", tr('При смене локации прежний ключ будет отключён. Срок и цена подписки не меняются.')]
    buttons += [[InlineKeyboardButton(text=tr('🔑 Получить ключ'), callback_data="vpn:key")],
                [InlineKeyboardButton(text=tr('‹ К подписке'), callback_data="subscription:refresh")], [menu_button()]]
    await edit_screen(callback, "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=buttons))
    await callback.answer()


@dp.callback_query(F.data.startswith("server:select:"))
async def server_select_handler(callback: CallbackQuery):
    id_ = callback.data.split(":",2)[2]
    sub = await get_active_subscription(callback.from_user.id)
    server = vpn_service.servers.get(id_) if vpn_service else None
    if not sub or not server or not server.permits(sub["tariff_code"]) or id_ not in await registry.enabled_servers():
        await callback.answer(tr('Сервер недоступен для твоего тарифа.'), show_alert=True)
        return
    text = (section_title(tr('Смена сервера')) + (
        format(tr('\n\nПереключиться на <b>'), '') +
        format(escape(tr(server.label)), '') +
        format(tr('</b>?\n\nСтарый ключ будет отключён до активации нового. Срок и баланс не изменятся.'), '')
    ))
    await edit_screen(callback, text, InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=tr('Подтвердить'), callback_data=f"server:confirm:{id_}")],
        [InlineKeyboardButton(text=tr('‹ Серверы'), callback_data="server:list")],
    ]))
    await callback.answer()


@dp.callback_query(F.data.startswith("server:confirm:"))
async def server_confirm_handler(callback: CallbackQuery):
    if not vpn_service or callback.message.chat.type != "private":
        await callback.answer(tr('VPN недоступен.'), show_alert=True)
        return
    id_ = callback.data.split(":",2)[2]
    await callback.answer(tr('Проверяем сервер…'))
    try:
        link = await vpn_service.select_server(callback.from_user.id, id_)
        if not link:
            raise XUIError("Нет активной подписки.")
        text=key_ready_text(link)
    except XUIError as exc:
        # Only adapter/service-generated safe errors, no raw panel payload.
        text = section_title(tr('Серверы')) + (
            '\n\n' +
            format(escape(safe_error(exc, 'Could not switch servers.')), '') +
            format(tr('\n\nПроверь выбранный сервер и повтори без оплаты.'), '')
        )
    except Exception:
        logger.error("Ошибка переключения сервера.")
        text = section_title(tr('Серверы')) + tr('\n\nНе удалось завершить переключение. Попробуй позже.')
    await edit_screen(callback, text, vpn_key_keyboard())


async def admin_servers_text() -> str:
    if not vpn_service:
        return section_title("Серверы") + "\n\nVPN отключён или включён диагностический режим."
    enabled = await registry.enabled_servers()
    counts = await registry.counts()
    lines = [section_title("Серверы"), ""]
    for id_, server in vpn_service.servers.items():
        health = vpn_service.health.get(id_)
        lines += [(
            '<b>' +
            format(escape(tr(server.label)), '') +
            '</b> · <code>' +
            format(escape(id_), '') +
            '</code>'
        ),
                  f"Доступ: {server.tier} · {'Включён' if id_ in enabled else 'Отключён'}",
                  f"{health_label(id_)}" + (f" · проверка {health.elapsed_ms} мс" if health else ""),
                  f"Потенциально активных ключей в БД: {counts.get(id_,0)}"]
        fresh = health and (datetime.now(timezone.utc)-health.checked_at).total_seconds() <= 600
        cpu = f"{health.cpu_percent:.1f}%" if fresh and health.cpu_percent is not None else "нет данных"
        ram = f"{health.ram_percent:.1f}%" if fresh and health.ram_percent is not None else "нет данных"
        lines += [f"CPU: {cpu} · RAM: {ram}", ""]
    lines += ["Счётчик ключей не равен онлайн-клиентам; проверка API не является тестом скорости VPN.",
              "Добавь панель в .env и перезапусти бота.",
              "/admin_server_check ID — проверить панель без включения",
              "/admin_server ID ON CONFIRM — открыть доступ",
              "/admin_server ID OFF CONFIRM — закрыть доступ и начать перенос на основной.",
              "Не удаляй старую панель из .env, пока остаются активные ключи."]
    return "\n".join(lines)


@dp.message(Command("admin_servers"))
async def admin_servers_handler(message: Message):
    if await require_owner(message):
        await message.answer(await admin_servers_text())


_server_check_lock=asyncio.Lock()


@dp.message(Command("admin_server_check"))
async def admin_server_check_handler(message: Message):
    if not await require_owner(message):
        return
    args=(message.text or "").split()
    if len(args)!=2:
        await message.answer("Формат: /admin_server_check ID (например primary).")
        return
    server=vpn_service.servers.get(args[1].lower()) if vpn_service else None
    if not server:
        await message.answer("Панель не найдена в активной конфигурации.")
        return
    if _server_check_lock.locked():
        await message.answer("Проверка панели уже выполняется.")
        return
    async with _server_check_lock:
        await message.answer("Проверяю API панели без изменения доступа…")
        result=await registry.probe(server)
        vpn_service.health[server.id]=result
        enabled=server.id in await registry.enabled_servers()
        state="пройдена" if result.ok and result.xray_state not in {"stop","error"} else "не пройдена"
        await message.answer(section_title("Проверка сервера")+f"\n\nСервер: <code>{escape(server.id)}</code>"
                             f"\nПроверка: <b>{state}</b> · {result.elapsed_ms} мс"
                             f"\nXray: {escape(result.xray_state or 'нет данных')}"
                             f"\nДоступ пользователям: {'включён' if enabled else 'отключён'}"
                             "\n\nНастройки, подписки и ключи не изменены. Это проверка API, не скорости VPN.")


@dp.message(Command("admin_server"))
async def admin_server_handler(message: Message):
    if not await require_owner(message):
        return
    args = (message.text or "").split()
    if len(args) != 4 or args[2].upper() not in {"ON", "OFF"} or args[3] != "CONFIRM":
        await message.answer("Формат: /admin_server ID ON/OFF CONFIRM")
        return
    if not vpn_service:
        await message.answer("VPN отключён.")
        return
    try:
        enabled = args[2].upper() == "ON"
        await vpn_service.set_server_enabled(args[1].lower(), enabled, message.from_user.id)
        await message.answer("Сервер открыт для выбора." if enabled else
            "Выбор сервера закрыт. Фоновая сверка отключит старые ключи и перенесёт пользователей на основной. "
            "Если панель недоступна, перенос ожидает подтверждённого отключения. Не удаляй панель из .env.")
    except XUIError as exc:
        await message.answer(escape(str(exc)))
    except Exception:
        logger.error("Ошибка изменения состояния сервера.")
        await message.answer("Не удалось изменить состояние сервера.")


async def check_xui_connection() -> None:
    """Read-only diagnostic for all configured panels."""
    servers = {}
    try:
        config = XUIConfig.from_env(check_only=True)
        servers = registry.read_servers(config)
        for id_, server in servers.items():
            status = await registry.probe(server)
            logger.info("XUI CHECK %s: %s (%d ms). Выдача ключей отключена.",
                        id_, "OK" if status.ok and status.xray_state not in {"stop","error"} else "FAIL", status.elapsed_ms)
    except XUIError as error:
        logger.warning("XUI CHECK: %s", str(error))
    except Exception:
        logger.warning("XUI CHECK: ошибка диагностики (без вывода секретов).")
    finally:
        for server in servers.values():
            await server.client.close()


async def main():
    global vpn_service
    logger.info("Запуск NordKey...")
    os.umask(0o077)
    await init_db()
    await stars_live.init()
    await growth.init()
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
                servers = registry.read_servers(config)
                vpn_service = VPNService(servers["primary"].client, servers)
                await vpn_service.initialize()
                worker = asyncio.create_task(vpn_service.worker())
                extra_tasks.append(asyncio.create_task(vpn_service.health_worker()))
                logger.info("Интеграция 3X-UI включена.")
            else:
                logger.info("Интеграция 3X-UI отключена в .env.")
        if os.getenv("NOTIFICATIONS_ENABLED", "true").strip().lower() in {"1", "true", "yes"}:
            notices_task = asyncio.create_task(notice_worker(bot))
            logger.info("Уведомления о подписках NordKey включены.")
        extra_tasks.append(asyncio.create_task(monitoring.notification_worker(
            bot,security.configured_owner(),set(vpn_service.servers) if vpn_service else set())))
        extra_tasks.append(asyncio.create_task(growth.worker()))
        referral_task = asyncio.create_task(referral_notice_worker(bot))
        logger.info("Реферальные уведомления NordKey включены.")
        extra_tasks.append(asyncio.create_task(ops.backup_worker()))
        extra_tasks.append(asyncio.create_task(stars_live.worker(bot)))
        extra_tasks.append(asyncio.create_task(ops.broadcast_worker(bot)))
        if vpn_service is not None:
            extra_tasks.append(asyncio.create_task(ops.traffic_worker(vpn_service, bot, notices_task is not None)))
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
