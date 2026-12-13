
from aiogram.types import ReplyKeyboardMarkup, KeyboardButton


# ==========================================
# ГЛАВНАЯ КЛАВИАТУРА NORDKEY
# ==========================================

def main_reply_keyboard() -> ReplyKeyboardMarkup:
    """
    Создаёт основную клавиатуру NordKey.

    Клавиатура отображается внизу Telegram
    и остаётся доступной пользователю.
    """

    keyboard = ReplyKeyboardMarkup(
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
        ],

        # Кнопки располагаются постоянно.
        resize_keyboard=True,

        # Скрывать клавиатуру не нужно.
        is_persistent=True,

        # Показываем удобное название поля ввода.
        input_field_placeholder="Выберите раздел NordKey..."
    )

    return keyboard
