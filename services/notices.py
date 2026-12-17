"""Сервисные уведомления о подписках для одного экземпляра NordKey."""
import asyncio
import logging
from datetime import datetime
from html import escape

from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter, TelegramBadRequest
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton

from database import db

logger = logging.getLogger(__name__)


def notice_text(notice: dict, lang: str = "ru") -> str:
    name = escape(notice["tariff_code"])
    date = datetime.fromisoformat(notice["expires_at"]).strftime("%d.%m.%Y")
    if lang == "en":
        if notice["stage"] == "expired":
            return f"<b>NORDKEY / Subscription</b>\n\nYour <b>{name}</b> plan expired on {date}.\nOpen your subscription to choose a plan."
        return f"<b>NORDKEY / Subscription</b>\n\nYour <b>{name}</b> plan expires on {date}.\nCheck your subscription to keep access."
    if notice["stage"] == "expired":
        return f"<b>NORDKEY / Подписка</b>\n\nСрок тарифа <b>{name}</b> закончился {date}.\nОткрой подписку, чтобы выбрать дальнейший тариф."
    return f"<b>NORDKEY / Подписка</b>\n\nТариф <b>{name}</b> заканчивается {date}.\nПроверь подписку, чтобы сохранить доступ."


async def send_due_notices(bot, *, pause: float = 0.1) -> int:
    sent = 0
    for notice in await db.get_due_subscription_notices():
        if not await db.notice_is_current(notice):
            continue
        try:
            lang = await db.get_user_language(notice["telegram_id"])
            await bot.send_message(
                notice["telegram_id"], notice_text(notice, lang),
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="My subscription" if lang == "en" else "Моя подписка", callback_data="subscription:refresh")]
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


def referral_notice_text(notice: dict, lang: str = "ru") -> str:
    if lang == "en":
        if notice["kind"] == "rewarded":
            return ("<b>NORDKEY / Referrals</b>\n\n🎁 <b>Bonus awarded!</b>\n\n"
                    f"Your friend made their first confirmed purchase. Your bonus: <b>+{notice['days']} days.</b>")
        return ("<b>NORDKEY / Referrals</b>\n\n👋 <b>You have a new referral!</b>\n\n"
                "A new user registered through your link.\n\nBonus days are awarded after their first real purchase.")
    if notice["kind"] == "rewarded":
        return (
            "<b>NORDKEY / Приглашения</b>\n\n"
            "🎁 <b>Бонус начислен!</b>\n\n"
            f"Друг совершил первую подтверждённую покупку. Твой бонус: <b>+{notice['days']} дн.</b>"
        )
    return (
        "<b>NORDKEY / Приглашения</b>\n\n"
        "👋 <b>У тебя новое приглашение!</b>\n\n"
        "Новый пользователь зарегистрировался в NordKey по твоей ссылке.\n\n"
        "Бонусные дни полагаются после первой реальной покупки."
    )


async def send_referral_notices(bot, *, pause: float = 0.1) -> int:
    sent = 0
    for notice in await db.get_pending_referral_notices():
        try:
            lang = await db.get_user_language(notice["inviter_id"])
            await bot.send_message(
                notice["inviter_id"], referral_notice_text(notice, lang),
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="My referrals" if lang == "en" else "Мои приглашения", callback_data="profile:referral")]
                ]),
            )
        except TelegramRetryAfter as error:
            await db.retry_referral_notice(notice, delay_seconds=error.retry_after)
            break
        except (TelegramForbiddenError, TelegramBadRequest):
            await db.finish_referral_notice(notice)
        except Exception:
            logger.warning("NordKey: не удалось отправить реферальное уведомление.")
            await db.retry_referral_notice(notice)
        else:
            await db.finish_referral_notice(notice)
            sent += 1
        await asyncio.sleep(pause)
    return sent


async def referral_notice_worker(bot) -> None:
    while True:
        try:
            await send_referral_notices(bot)
        except Exception:
            logger.warning("NordKey: временная ошибка реферальных уведомлений.")
        await asyncio.sleep(10)
