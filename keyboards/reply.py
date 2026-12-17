from aiogram.types import ReplyKeyboardRemove


def main_reply_keyboard() -> ReplyKeyboardRemove:
    """Совместимость со старыми импортами: удаляет нижнюю клавиатуру."""
    return ReplyKeyboardRemove()
