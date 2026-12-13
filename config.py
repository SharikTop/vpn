
import os

from dotenv import load_dotenv

# Загружаем переменные окружения из файла .env
load_dotenv()

# Получаем токен Telegram-бота
BOT_TOKEN = os.getenv("BOT_TOKEN")

# Проверяем, что токен указан
if not BOT_TOKEN:
    raise ValueError(
        "Не найден BOT_TOKEN! Проверь наличие токена в файле .env"
    )
