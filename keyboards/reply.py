
from aiogram.types import ReplyKeyboardMarkup, KeyboardButton


def main_reply_keyboard() -> ReplyKeyboardMarkup:
    """Главная клавиатура NordKey."""

    return ReplyKeyboardMarkup(
        keyboard=[
            [
                KeyboardButton(text="🛒 Купить VPN"),
                KeyboardButton(text="👤 Профиль"),
            ],
            [
                KeyboardButton(text="❓ Помощь"),
                KeyboardButton(text="🎧 Поддержка"),
            ],
            [
                KeyboardButton(text="🌐 Сменить язык"),
                KeyboardButton(text="ℹ️ О нас"),
            ],
            [
                KeyboardButton(text="📦 Моя подписка"),
            ],
        ],
        resize_keyboard=True,
        is_persistent=True,
        input_field_placeholder="Выберите раздел NordKey..."
    )
