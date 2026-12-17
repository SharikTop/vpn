from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton


def menu_button() -> InlineKeyboardButton:
    return InlineKeyboardButton(text="‹ Главное меню", callback_data="menu:home")


def main_inline_keyboard() -> InlineKeyboardMarkup:
    """Единая навигация NordKey."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="▣ Моя подписка", callback_data="subscription:refresh")],
        [
            InlineKeyboardButton(text="Тарифы", callback_data="tariff:list"),
            InlineKeyboardButton(text="Профиль", callback_data="balance:back"),
        ],
        [
            InlineKeyboardButton(text="Помощь", callback_data="menu:help"),
            InlineKeyboardButton(text="Поддержка", callback_data="menu:support"),
        ],
        [
            InlineKeyboardButton(text="Язык", callback_data="menu:language"),
            InlineKeyboardButton(text="О NordKey", callback_data="menu:about"),
        ],
    ])


def home_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[menu_button()]])


def balance_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Пополнить баланс", callback_data="balance:top_up")],
        [InlineKeyboardButton(text="🎁 Пригласить друга", callback_data="profile:referral")],
        [
            InlineKeyboardButton(text="История", callback_data="balance:history"),
            InlineKeyboardButton(text="↻ Обновить", callback_data="balance:refresh"),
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
        [InlineKeyboardButton(text="‹ К профилю", callback_data="balance:back")],
        [menu_button()],
    ])


def history_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="‹ К профилю", callback_data="balance:back"),
            InlineKeyboardButton(text="↻ Обновить", callback_data="balance:history"),
        ],
        [menu_button()],
    ])


def referral_keyboard(share_url: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Поделиться ссылкой", url=share_url)],
        [InlineKeyboardButton(text="‹ К профилю", callback_data="balance:back")],
        [menu_button()],
    ])
