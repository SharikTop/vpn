import asyncio
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from types import SimpleNamespace
from database import db
from services import stars, stars_demo as demo, stars_demo_ui as ui


class DemoTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for k in ("DATA_DIR","DB_PATH"):
            self.addCleanup(setattr,db,k,getattr(db,k))
        db.DATA_DIR=Path(tmp.name)
        db.DB_PATH=db.DATA_DIR/"live.db"
        await db.init_db()
        await db.register_user(123,"real_user","Real Name")
        await db.admin_credit_test_balance(1,123,100000,"fixture")
        await db.purchase_tariff(123,"STANDARD")
        self.before=db.DB_PATH.read_bytes()
        self.live=db.DB_PATH

    def assert_live_unchanged(self):
        self.assertEqual(db.DB_PATH,self.live)
        self.assertEqual(self.live.read_bytes(),self.before)
        with sqlite3.connect(self.live) as c:
            self.assertIsNone(c.execute("SELECT 1 FROM sqlite_master WHERE name='stars_payments'").fetchone())

    async def test_purchase_replay_extension_refund_reset_live_unchanged(self):
        token,price=await demo.order(123,"STANDARD")
        self.assertEqual(price,200)
        results=await asyncio.gather(*(demo.simulate_payment(123,token) for _ in range(5)))
        self.assertEqual(sum(not x["duplicate"] for x in results),1)
        self.assertEqual(len({x["id"] for x in results}),1)
        first=results[0]
        self.assertEqual((await demo.dashboard(123))[0][0],"STANDARD")
        token2,_=await demo.order(123,"STANDARD")
        second=await demo.simulate_payment(123,token2)
        self.assertEqual(second["end"],db.get_datetime_after_days(30,first["end"]))
        self.assertEqual(await demo.simulate_refund(123,second["id"]),"refunded")
        self.assertEqual(await demo.simulate_refund(123,second["id"]),"refunded")
        self.assertEqual((await demo.dashboard(123))[0][1],first["end"])
        self.assertEqual(len(await demo.history(123)),2)
        await demo.reset(123)
        self.assertEqual(await demo.history(123),[])
        self.assertIsNone((await demo.dashboard(123))[0])
        with self.assertRaises(ValueError):
            await demo.simulate_payment(123,token)
        p,price=await demo.order(123,"PREMIUM")
        self.assertEqual(price,1000)
        await demo.simulate_payment(123,p)
        self.assertEqual((await demo.dashboard(123))[0][0],"PREMIUM")
        self.assert_live_unchanged()
        self.assertEqual(await db.get_balance(123),70000)

    async def test_cancel_and_owner_scope(self):
        token,_=await demo.order(123,"STANDARD")
        with self.assertRaises(ValueError):
            await demo.simulate_payment(456,token)
        self.assertFalse(await demo.cancel(456,token))
        self.assertTrue(await demo.cancel(123,token))
        with self.assertRaises(ValueError):
            await demo.simulate_payment(123,token)
        token,_=await demo.order(123,"STANDARD")
        result=await demo.simulate_payment(123,token)
        self.assertEqual(await demo.history(456),[])
        with self.assertRaises(ValueError):
            await demo.simulate_refund(456,result["id"])
        await demo.reset(456)
        self.assertEqual(len(await demo.history(123)),1)
        self.assert_live_unchanged()

    async def test_wrong_demo_file_is_not_overwritten(self):
        target=demo.path()
        target.parent.mkdir()
        with sqlite3.connect(target) as c:
            c.execute("CREATE TABLE unrelated(a)")
        old=target.read_bytes()
        with self.assertRaises(RuntimeError):
            await demo.prepare(123)
        self.assertEqual(target.read_bytes(),old)
        self.assert_live_unchanged()

    async def test_hardlink_rejected(self):
        target=demo.path()
        target.parent.mkdir()
        os.link(self.live,target)
        with self.assertRaises(RuntimeError):
            await demo.prepare(123)
        self.assert_live_unchanged()

    async def test_ui_confirmation_labels_and_callback_size(self):
        text,kb=await ui.dashboard(123)
        self.assertIn("Имитация",text)
        self.assertIn("не активна",text)
        text,kb=await ui.dispatch(123,"plan:STANDARD")
        self.assertIn("Демонстрационный счёт",text)
        pay=kb.inline_keyboard[0][0].callback_data
        self.assertLessEqual(len(pay.encode()),64)
        text,kb=await ui.dispatch(123,pay[len(ui.PREFIX):])
        self.assertIn("Демо-оплата успешна",text)
        text2,kb2=await ui.dispatch(123,pay[len(ui.PREFIX):])
        self.assertIn("Срок не увеличился",text2)
        refund=kb.inline_keyboard[1][0].callback_data
        text,kb=await ui.dispatch(123,refund[len(ui.PREFIX):])
        self.assertIn("Подтвердить имитацию возврата",text)
        self.assertEqual((await demo.history(123))[0][2],"granted")
        confirm=kb.inline_keyboard[0][0].callback_data
        self.assertLessEqual(len(confirm.encode()),64)
        text,kb=await ui.dispatch(123,confirm[len(ui.PREFIX):])
        self.assertIn("Возвращено",text)
        self.assert_live_unchanged()

    async def test_bot_owner_guard(self):
        with patch.dict(os.environ,{"BOT_TOKEN":"123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi","ADMIN_TELEGRAM_ID":"123","NORDKEY_STARS_DEMO_ENABLED":"true"}):
            import bot
            def msg(uid,kind="private"):
                return SimpleNamespace(from_user=SimpleNamespace(id=uid),
                    chat=SimpleNamespace(id=uid,type=kind),answer=AsyncMock(),text="/admin_stars_demo")
            for uid,kind in ((456,"private"),(123,"group")):
                m=msg(uid,kind)
                await bot.admin_stars_demo_handler(m)
                c=SimpleNamespace(from_user=m.from_user,message=m,data=ui.PREFIX+"home",answer=AsyncMock())
                await bot.admin_stars_demo_callback(c)
                self.assertEqual(c.answer.call_args.kwargs["show_alert"],True)
            self.assertFalse(demo.path().exists())
            m=msg(123)
            await bot.admin_stars_status(m)
            status=m.answer.call_args.args[0]
            self.assertIn("STANDARD — <b>200 ⭐</b>",status)
            self.assertIn("PREMIUM — <b>1000 ⭐</b>",status)
            self.assertIn("Публичные покупки закрыты",status)
            await bot.admin_stars_demo_handler(m)
            self.assertIn("ДЕМО",m.answer.call_args.args[0])
            self.assertTrue(demo.path().exists())
            self.assert_live_unchanged()

    async def test_price_upgrade_keeps_old_history_and_cancels_stale_demo(self):
        with patch.object(stars,"STARS_PRICES",{"STANDARD":1,"PREMIUM":5}):
            historic,_=await demo.order(123,"STANDARD")
            old=await demo.simulate_payment(123,historic)
            pending,_=await demo.order(123,"STANDARD")
        text,kb=await ui.dashboard(123)
        self.assertIn("STANDARD · 200 ⭐",kb.inline_keyboard[0][0].text)
        self.assertIn("PREMIUM · 1000 ⭐",kb.inline_keyboard[1][0].text)
        with self.assertRaises(ValueError):
            await demo.simulate_payment(123,pending)
        duplicate=await demo.simulate_payment(123,historic)
        self.assertEqual(duplicate["id"],old["id"])
        self.assertTrue(duplicate["duplicate"])
        self.assertEqual((await demo.history(123))[0][1],1)
        token,price=await demo.order(123,"STANDARD")
        self.assertEqual(price,200)
        result=await demo.simulate_payment(123,token)
        self.assertEqual(result["end"],db.get_datetime_after_days(30,old["end"]))
        self.assertEqual([r[1] for r in await demo.history(123)],[200,1])
        self.assert_live_unchanged()
