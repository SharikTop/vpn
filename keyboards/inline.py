from services.i18n import tr
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton


def menu_button() -> InlineKeyboardButton:
    return InlineKeyboardButton(text=tr('‹ Главное меню'), callback_data="menu:home")


def main_inline_keyboard() -> InlineKeyboardMarkup:
    """Единая навигация NordKey."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=tr('▣ Моя подписка'), callback_data="subscription:refresh")],
        [
            InlineKeyboardButton(text=tr('Тарифы'), callback_data="tariff:list"),
            InlineKeyboardButton(text=tr('Профиль'), callback_data="balance:back"),
        ],
        [
            InlineKeyboardButton(text=tr('Помощь'), callback_data="menu:help"),
            InlineKeyboardButton(text=tr('Поддержка'), callback_data="menu:support"),
        ],
        [
            InlineKeyboardButton(text=tr('Язык'), callback_data="menu:language"),
            InlineKeyboardButton(text=tr('О NordKey'), callback_data="menu:about"),
        ],
    ])


def home_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[menu_button()]])


def balance_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=tr('Пополнить баланс'), callback_data="balance:top_up")],
        [InlineKeyboardButton(text=tr('🎁 Пригласить друга'), callback_data="profile:referral")],
        [
            InlineKeyboardButton(text=tr('История'), callback_data="balance:history"),
            InlineKeyboardButton(text=tr('↻ Обновить'), callback_data="balance:refresh"),
        ],
        [menu_button()],
    ])


def deposit_amount_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="100 ₽", callback_data="deposit:100"),
            InlineKeyboardButton(text="300 ₽", callback_data="deposit:300"),
        ],
        [
            InlineKeyboardButton(text="500 ₽", callback_data="deposit:500"),
            InlineKeyboardButton(text="1000 ₽", callback_data="deposit:1000"),
        ],
        [InlineKeyboardButton(text=tr('‹ К профилю'), callback_data="balance:back")],
        [menu_button()],
    ])


def history_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text=tr('‹ К профилю'), callback_data="balance:back"),
            InlineKeyboardButton(text=tr('↻ Обновить'), callback_data="balance:history"),
        ],
        [menu_button()],
    ])


def referral_keyboard(share_url: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=tr('Поделиться ссылкой'), url=share_url)],
        [InlineKeyboardButton(text=tr('‹ К профилю'), callback_data="balance:back")],
        [menu_button()],
    ])
