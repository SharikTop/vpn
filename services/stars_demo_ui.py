"""Private owner demo screens. Every simulated payment is labelled DEMO."""
from html import escape
from datetime import date
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from services import stars, stars_demo as demo

PREFIX="owner:sd:"
HEADER="<b>NORDKEY</b>  /  Stars · ДЕМО"
DISCLAIMER="<i>Имитация. Реальные звёзды, деньги и VPN-ключи не используются.</i>"


def day(value):
    return date.fromisoformat(value[:10]).strftime("%d.%m.%Y")


def btn(label,action):
    return InlineKeyboardButton(text=label,callback_data=PREFIX+action)


def kb(*rows):
    return InlineKeyboardMarkup(inline_keyboard=list(rows))


def back():
    return [btn("‹ В демо-меню","home")]


async def dashboard(uid):
    sub,counts=await demo.dashboard(uid)
    granted=counts.get("granted",(0,0))
    refunded=counts.get("refunded",(0,0))
    review=counts.get("refunded_review",(0,0))
    pending=sum(counts.get(k,(0,0))[0] for k in ("needs_refund","refund_pending","refunded_review"))
    lines=[HEADER,"",DISCLAIMER,"",
           "Демо-подписка: "+(f"<b>{escape(sub[0])}</b> · до {escape(day(sub[1]))}" if sub else "не активна"),
           f"Оплачено (демо): {granted[0]} · {granted[1]} XTR",
           f"Возвращено (демо): {refunded[0]+review[0]} · {refunded[1]+review[1]} XTR",
           f"Требуют проверки: {pending}","",
           "Выбери тариф по согласованному прайсу (30 дней):"]
    return "\n".join(lines),kb(
        *[[btn(f"{plan} · {price} ⭐ (демо)",f"plan:{plan}")] for plan,price in stars.STARS_PRICES.items()],
        [btn("История демо-платежей","history"),btn("Обновить","home")],
        [btn("Сбросить демо","reset")],
    )


async def dispatch(uid,action):
    if action=="home":
        return await dashboard(uid)
    if action=="history":
        rows=await demo.history(uid)
        lines=[HEADER,"",DISCLAIMER,"","<b>История демо-операций</b>"]
        buttons=[]
        for receipt,amount,state,created,end in rows:
            lines += ["",f"<b>{amount} XTR</b> · {escape(demo.STATES.get(state,state))}",
                      f"Дата: {escape(day(created))} · ID <code>{escape(receipt[:8])}</code>"]
            if state in ("granted","needs_refund","refund_pending"):
                buttons.append([btn(f"Возврат · {amount} ⭐ · {receipt[:8]}","refund:"+receipt)])
        if not rows:
            lines.append("Пока нет операций.")
        return "\n".join(lines),kb(*buttons,back())
    if action.startswith("plan:"):
        plan=action.split(":",1)[1]
        token,price=await demo.order(uid,plan)
        return ("\n".join([HEADER,"",DISCLAIMER,"","<b>Демонстрационный счёт</b>",
                 f"Тариф: <b>{escape(plan)}</b>","Период: 30 дней",f"Сумма: <b>{price} условных XTR</b>",
                 "","Кнопка ниже имитирует подтверждение успешной оплаты."]),kb(
                 [btn(f"Имитировать оплату · {price} ⭐","pay:"+token)],
                 [btn("Отменить счёт","cancel:"+token)],back()))
    if action.startswith("pay:"):
        token=action.split(":",1)[1]
        r=await demo.simulate_payment(uid,token)
        state=r["state"]
        if state=="granted":
            text="Повторное событие учтено ранее. Срок не увеличился." if r["duplicate"] else "✓ Демо-оплата успешна. Подписка активирована или продлена."
        else:
            text=f"Состояние демо-операции: {demo.STATES.get(state,state)}."
        lines=[HEADER,"",DISCLAIMER,"",escape(text),f"Операция: <code>{escape(r['id'][:8])}</code>"]
        if state=="granted" and r["end"]:
            lines.append("Демо-период до: "+escape(day(r["end"])))
        actions=[[btn("Повторить событие (проверка защиты)","pay:"+token)]]
        if state in ("granted","needs_refund","refund_pending"):
            actions.append([btn("Имитировать возврат","refund:"+r["id"])])
        return "\n".join(lines),kb(*actions,[btn("История","history")],back())
    if action.startswith("cancel:"):
        token=action.split(":",1)[1]
        changed=await demo.cancel(uid,token)
        return HEADER+"\n\n"+DISCLAIMER+"\n\n"+("Демо-счёт отменён." if changed else "Счёт уже не ожидает оплаты."),kb(back())
    if action.startswith("refund:"):
        receipt=action.split(":",1)[1]
        row=await demo.receipt(uid,receipt)
        if not row or row[1] not in ("granted","needs_refund","refund_pending"):
            raise ValueError("Демо-возврат недоступен.")
        return (HEADER+"\n\n"+DISCLAIMER+f"\n\nПодтвердить имитацию возврата <b>{row[0]} XTR</b>?\n"
                "Если это последний оплаченный период, он будет отменён только в демо-базе.",
                kb([btn("Подтвердить демо-возврат","confirmrefund:"+receipt)],[btn("‹ История","history")],back()))
    if action.startswith("confirmrefund:"):
        state=await demo.simulate_refund(uid,action.split(":",1)[1])
        return HEADER+"\n\n"+DISCLAIMER+"\n\n"+escape(demo.STATES.get(state,state))+".",kb([btn("История","history")],back())
    if action=="reset":
        return (HEADER+"\n\n"+DISCLAIMER+"\n\nУдалить только твою историю демо-платежей и демо-подписку?\n"
                "Рабочие данные и подписки останутся без изменений.",kb([btn("Подтвердить сброс демо","confirmreset")],back()))
    if action=="confirmreset":
        await demo.reset(uid)
        return HEADER+"\n\n"+DISCLAIMER+"\n\nДемо-данные сброшены.",kb(back())
    raise ValueError("Неизвестный раздел демо.")
