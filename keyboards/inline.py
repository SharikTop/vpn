
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton


def balance_keyboard() -> InlineKeyboardMarkup:
    """
    Клавиатура главного раздела «Мой баланс».

    Кнопки:
    - Пополнить баланс
    - История операций
    - Обновить баланс
    """

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="💳 Пополнить баланс",
                    callback_data="balance:top_up"
                )
            ],
            [
                InlineKeyboardButton(
                    text="📜 История операций",
                    callback_data="balance:history"
                )
            ],
            [
                InlineKeyboardButton(
                    text="🔄 Обновить баланс",
                    callback_data="balance:refresh"
                )
            ],
        ]
    )


def deposit_amount_keyboard() -> InlineKeyboardMarkup:
    """
    Клавиатура выбора суммы пополнения.

    Суммы указаны в рублях.
    Пока это только выбор суммы — оплата ещё не проводится.
    """

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="100 ₽",
                    callback_data="deposit:100"
                ),
                InlineKeyboardButton(
                    text="300 ₽",
                    callback_data="deposit:300"
                ),
            ],
            [
                InlineKeyboardButton(
                    text="500 ₽",
                    callback_data="deposit:500"
                ),
                InlineKeyboardButton(
                    text="1000 ₽",
                    callback_data="deposit:1000"
                ),
            ],
            [
                InlineKeyboardButton(
                    text="⬅️ К балансу",
                    callback_data="balance:back"
                )
            ],
        ]
    )


def history_keyboard() -> InlineKeyboardMarkup:
    """
    Клавиатура раздела истории операций.
    """

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🔄 Обновить историю",
                    callback_data="balance:history"
                )
            ],
            [
                InlineKeyboardButton(
                    text="⬅️ К балансу",
                    callback_data="balance:back"
                )
            ],
        ]
    )
