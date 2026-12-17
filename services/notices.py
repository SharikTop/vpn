"""Сервисные уведомления о подписках для одного экземпляра NordKey."""
import asyncio
import logging
from datetime import datetime
from html import escape

from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter, TelegramBadRequest
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton

from database import db
from services import visual

logger = logging.getLogger(__name__)


def notice_text(notice: dict, lang: str = "ru") -> str:
    name = escape(notice["tariff_code"])
    date = datetime.fromisoformat(notice["expires_at"]).strftime("%d.%m.%Y")
    first = escape(str(notice.get("first_name") or "")[:80])
    greeting = (first + ", " if first else "")
    icon = visual.icon("bell")
    if lang == "en":
        title = {"expired":"Your subscription has expired","1d":"Your subscription expires within 24 hours","3d":"Your subscription expires within 3 days"}[notice["stage"]]
        detail = "Expired" if notice["stage"]=="expired" else "Valid until"
        prompt = "Choose a plan to restore access." if notice["stage"]=="expired" else "Check your plan to keep connected."
        if first:
            prompt=prompt[0].lower()+prompt[1:]
        return f"<b>NORDKEY / Subscription</b>\n\n{icon} <b>{title}</b>\n\n{greeting}{prompt}\n\n<blockquote><b>{name}</b>\n{detail}: {date}</blockquote>"
    title = {"expired":"Подписка закончилась","1d":"До окончания подписки меньше суток","3d":"До окончания подписки не больше 3 дней"}[notice["stage"]]
    detail = "Закончилась" if notice["stage"]=="expired" else "Действует до"
    prompt = "выбери тариф, чтобы восстановить доступ." if notice["stage"]=="expired" else "проверь тариф, чтобы сохранить доступ."
    if not first:
        prompt=prompt.capitalize()
    return f"<b>NORDKEY / Подписка</b>\n\n{icon} <b>{title}</b>\n\n{greeting}{prompt}\n\n<blockquote><b>{name}</b>\n{detail}: {date}</blockquote>"


async def send_due_notices(bot, *, pause: float = 0.1) -> int:
    sent = 0
    for notice in await db.get_due_subscription_notices():
        if not await db.notice_is_current(notice):
            continue
        try:
            lang = await db.get_user_language(notice["telegram_id"])
            await visual.send_text(bot.send_message,notice_text(notice,lang),notice["telegram_id"],
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="Renew subscription" if lang == "en" else "Продлить подписку", callback_data="tariff:list")],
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
            return ("<b>NORDKEY / Referrals</b>\n\n"+visual.icon("success")+" <b>Bonus awarded!</b>\n\n"
                    f"Your bonus: <b>+{notice['days']} days</b> for your next eligible Stars purchase.")
        return ("<b>NORDKEY / Referrals</b>\n\n"+visual.icon("welcome")+" <b>You have a new referral!</b>\n\n"
                "A new user registered through your link.\n\nCheck My referrals for current bonus rules.")
    if notice["kind"] == "rewarded":
        return (
            "<b>NORDKEY / Приглашения</b>\n\n"
            +visual.icon("success")+" <b>Бонус начислен!</b>\n\n"
            f"Твой бонус: <b>+{notice['days']} дн.</b> к следующей подходящей покупке Stars."
        )
    return (
        "<b>NORDKEY / Приглашения</b>\n\n"
        +visual.icon("welcome")+" <b>У тебя новое приглашение!</b>\n\n"
        "Новый пользователь зарегистрировался в NordKey по твоей ссылке.\n\n"
        "Актуальные условия бонусов — в разделе приглашений."
    )


async def send_referral_notices(bot, *, pause: float = 0.1) -> int:
    sent = 0
    for notice in await db.get_pending_referral_notices():
        try:
            lang = await db.get_user_language(notice["inviter_id"])
            await visual.send_text(bot.send_message,referral_notice_text(notice,lang),notice["inviter_id"],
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
