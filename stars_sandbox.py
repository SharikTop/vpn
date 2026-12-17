"""Standalone Telegram TEST-server bot. Never uses the production token or VPN."""
import asyncio
import logging
import os
import re
from pathlib import Path
from dotenv import load_dotenv
from aiogram import Bot, Dispatcher, F
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.filters import Command, CommandStart
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, LabeledPrice
from database import db
from services import stars

log=logging.getLogger(__name__)
TEST_API=TelegramAPIServer(
    base="https://api.telegram.org/bot{token}/test/{method}",
    file="https://api.telegram.org/file/bot{token}/test/{path}",
)
dp=Dispatcher()


def owner():
    raw=os.getenv("NORDKEY_STARS_TEST_OWNER_ID","")
    return int(raw) if re.fullmatch(r"[0-9]{1,19}",raw) and 0<int(raw)<=2**63-1 else 0


def allowed(event):
    user=event.from_user
    message=getattr(event,"message",event)
    return bool(user and user.id==owner() and message and message.chat.type=="private" and message.chat.id==user.id)


def plans():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"{plan} · {price} тест. ⭐ / 30 дней",callback_data=f"stars:{plan}")]
        for plan,price in stars.STARS_PRICES.items()
    ])


@dp.message(Command("myid"))
async def myid(message):
    if message.chat.type=="private" and message.from_user.id==message.chat.id:
        await message.answer(f"Твой ID в тестовом Telegram: {message.from_user.id}")


@dp.message(CommandStart())
@dp.message(Command("stars"))
async def start(message):
    if not allowed(message):
        return
    await db.register_user(message.from_user.id,None,None)
    await message.answer("NORDKEY / ТЕСТ STARS\n\nТестовые звёзды и отдельная база. Реальные деньги и VPN не используются.\n"
                         "Выбери тариф на 30 дней.\n\n/subscription — подписка\n/payments — операции\n/paysupport — помощь",
                         reply_markup=plans())


@dp.callback_query(F.data.startswith("stars:"))
async def invoice(callback,bot:Bot):
    if not allowed(callback):
        await callback.answer("Недоступно.",show_alert=True)
        return
    plan=callback.data.split(":",1)[1]
    try:
        payload,price=await stars.create_order(callback.from_user.id,plan)
    except ValueError as e:
        await callback.answer(str(e),show_alert=True)
        return
    await callback.answer()
    try:
        await bot.send_invoice(chat_id=callback.from_user.id,title=f"NordKey TEST {plan}",
            description="Тестовая подписка на 30 дней. Без реального VPN и денежных платежей.",
            payload=payload,currency="XTR",prices=[LabeledPrice(label=f"TEST {plan}",amount=price)],
            provider_token="",start_parameter="nordkey-test")
    except Exception:
        log.warning("Test invoice not confirmed.")
        await callback.message.answer("Не удалось подтвердить отправку счёта. Открой /stars повторно.")


@dp.pre_checkout_query()
async def checkout(query):
    ok=False
    if query.from_user.id==owner():
        try:
            ok=await stars.approve(query.from_user.id,query.invoice_payload,query.total_amount,query.currency,query.id)
        except Exception:
            log.warning("Test checkout rejected.")
    if ok:
        await query.answer(ok=True)
    else:
        await query.answer(ok=False,error_message="Счёт устарел или изменился. Открой /stars заново.")


@dp.message(F.successful_payment)
async def paid(message):
    # This process is connected to the TEST API only. Process payments even if
    # the configured test owner changes after the pre-checkout was approved.
    p=message.successful_payment
    uid=message.from_user.id
    if message.chat.type!="private" or message.chat.id!=uid:
        return
    try:
        result=await stars.receive(uid,p.invoice_payload,p.total_amount,p.currency,p.telegram_payment_charge_id,
                                  bool(getattr(p,"is_recurring",False)))
    except Exception:
        log.error("Test payment could not be persisted; inspect Telegram test transaction history.")
        await message.answer("Не удалось подтвердить запись платежа. Не оплачивай повторно. /paysupport")
        return
    if result["state"]=="granted":
        await message.answer(f"✓ {'Уже учтено' if result['duplicate'] else 'Тестовая оплата получена'}\n"
                             f"Подписка до {result['end'][:10]}\nОперация: {result['id']}\n/payments")
    else:
        await message.answer(f"Тестовая операция {result['id']}: {result['state']}. Не повторяй оплату. /paysupport")


@dp.message(F.refunded_payment)
async def refunded(message):
    p=message.refunded_payment
    if p.currency!="XTR" or message.chat.type!="private" or message.chat.id!=message.from_user.id:
        return
    status=await stars.finish_refund(message.from_user.id,p.telegram_payment_charge_id,p.total_amount,p.invoice_payload)
    if status:
        await message.answer(f"Возврат тестовых Stars учтён: {status}.")


@dp.message(Command("subscription"))
async def subscription(message):
    if not allowed(message):
        return
    sub=await db.get_active_subscription(message.from_user.id)
    await message.answer(f"Тестовая подписка: {sub['tariff_code']} до {sub['expires_at'][:10]}" if sub else "Нет активной тестовой подписки.")


@dp.message(Command("payments"))
async def payments(message):
    if not allowed(message):
        return
    rows=await stars.history(message.from_user.id)
    await message.answer("NORDKEY / ТЕСТОВЫЕ ОПЕРАЦИИ\n\n"+("\n\n".join(f"{r[0]}\n{r[1]} XTR · {r[2]} · {r[3][:10]}" for r in rows) or "Операций нет."))


@dp.message(Command("admin_stars"))
async def stats(message):
    if not allowed(message):
        return
    rows=await stars.totals()
    await message.answer("Тестовая статистика (не выручка)\n"+("\n".join(f"{state}: {count} · {amount} XTR" for state,count,amount in rows) or "Операций нет."))


@dp.message(Command("refund"))
async def refund(message,bot:Bot):
    if not allowed(message):
        return
    args=(message.text or "").split()
    if len(args)!=3 or not re.fullmatch(r"[0-9a-f]{32}",args[1]) or args[2]!="CONFIRM":
        await message.answer("Формат: /refund ID_ИЗ_PAYMENTS CONFIRM")
        return
    uid=message.from_user.id
    try:
        charge=await stars.begin_refund(uid,args[1])
    except ValueError as e:
        await message.answer(str(e))
        return
    try:
        ok=await bot.refund_star_payment(user_id=uid,telegram_payment_charge_id=charge)
        if not ok:
            raise RuntimeError("Refund not confirmed")
    except Exception:
        log.warning("Test refund result uncertain.")
        await message.answer("Результат возврата неизвестен. Повторный возврат заблокирован до сверки с тестовой историей Telegram.")
        return
    status=await stars.finish_refund(uid,charge)
    await message.answer(f"Тестовые Stars возвращены. Статус: {status}. /subscription")


@dp.message(Command("paysupport"))
async def support(message):
    if allowed(message):
        await message.answer("Это изолированный тест. Проверь /payments, /subscription и историю Stars тестового аккаунта. "
                             "Для тестового возврата: /refund ID CONFIRM. Не отправляй ключи или токены.")


@dp.errors()
async def error(event):
    log.error("Ошибка тестового бота: %s",type(event.exception).__name__)
    return True


def configure_database():
    root=Path(__file__).resolve().parent
    folder=root/"data"/"stars-sandbox"
    # Fail closed for redirected/symlinked paths, including a symlink to the live DB.
    if folder.resolve()!=folder or (folder/"test.db").resolve()!=folder/"test.db":
        raise RuntimeError("Unsafe sandbox database path")
    live=root/"data"/"bot.db"
    if live.exists() and (folder/"test.db").exists() and live.samefile(folder/"test.db"):
        raise RuntimeError("Sandbox shares production database")
    db.DATA_DIR=folder
    db.DB_PATH=folder/"test.db"


async def main():
    load_dotenv()
    token=os.getenv("NORDKEY_STARS_TEST_TOKEN","")
    if not token or token==os.getenv("BOT_TOKEN"):
        raise RuntimeError("Require a separate Telegram TEST token in NORDKEY_STARS_TEST_TOKEN")
    configure_database()
    os.umask(0o077)
    await db.init_db()
    await stars.init()
    async with Bot(token=token,session=AiohttpSession(api=TEST_API)) as bot:
        await dp.start_polling(bot,handle_as_tasks=False,close_bot_session=False)


if __name__=="__main__":
    logging.basicConfig(level=logging.INFO,format="%(levelname)s | %(name)s | %(message)s")
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        # Never dump raw request URLs containing token.
        log.error("Тестовый бот не запущен: %s",type(exc).__name__)
        raise SystemExit(1) from None
