"""Сервисные уведомления о подписках для одного экземпляра NordKey."""
import asyncio
import logging
from datetime import datetime
from html import escape

from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter, TelegramBadRequest
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton

from database import db

logger = logging.getLogger(__name__)


def notice_text(notice: dict) -> str:
    name = escape(notice["tariff_code"])
    date = datetime.fromisoformat(notice["expires_at"]).strftime("%d.%m.%Y")
    if notice["stage"] == "expired":
        return f"<b>NORDKEY / Подписка</b>\n\nСрок тарифа <b>{name}</b> закончился {date}.\nОткрой подписку, чтобы выбрать дальнейший тариф."
    return f"<b>NORDKEY / Подписка</b>\n\nТариф <b>{name}</b> заканчивается {date}.\nПроверь подписку, чтобы сохранить доступ."


async def send_due_notices(bot, *, pause: float = 0.1) -> int:
    sent = 0
    for notice in await db.get_due_subscription_notices():
        if not await db.notice_is_current(notice):
            continue
        try:
            await bot.send_message(
                notice["telegram_id"], notice_text(notice),
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="Моя подписка", callback_data="subscription:refresh")]
                ]),
            )
        except TelegramRetryAfter:
            break
        except (TelegramForbiddenError, TelegramBadRequest):
            # Недоступный чат не должен блокировать очередь других пользователей.
            await db.save_subscription_notice(notice)
        except Exception:
            logger.warning("NordKey: не удалось отправить уведомление, повторим позже.")
        else:
            await db.save_subscription_notice(notice)
            sent += 1
        await asyncio.sleep(pause)
    return sent


async def notice_worker(bot) -> None:
    while True:
        try:
            await send_due_notices(bot)
        except Exception:
            logger.warning("NordKey: временная ошибка фоновых уведомлений.")
        await asyncio.sleep(60)
