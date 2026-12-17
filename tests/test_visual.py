"""Visual-only features: first visit, custom emoji, fallback and banner."""
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendMessage
from database import db
from services import info, notices, visual
from services.i18n import language


class VisualTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        for key in ("DATA_DIR","DB_PATH"):
            self.addCleanup(setattr,db,key,getattr(db,key))
        db.DATA_DIR=Path(temp.name)
        db.DB_PATH=db.DATA_DIR/"test.db"
        await db.init_db()
        with patch.dict(os.environ,{"BOT_TOKEN":"123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"}):
            import bot
        self.bot=bot
        token=language.set("ru")
        self.addCleanup(language.reset,token)

    def msg(self,uid=123,text="/start",entities=None,photo=None,caption=None):
        return SimpleNamespace(from_user=SimpleNamespace(id=uid,username="tester",first_name="<Tester>"),
                               chat=SimpleNamespace(id=uid,type="private"),text=text,caption=caption,
                               entities=entities,photo=photo,reply_to_message=None,
                               answer=AsyncMock(),answer_photo=AsyncMock())

    async def test_first_welcome_and_return_no_auto_purchase(self):
        msg=self.msg()
        await self.bot.start_handler(msg)
        call=msg.answer.call_args
        self.assertIn("Добро пожаловать",call.args[0])
        self.assertIn("&lt;Tester&gt;",call.args[0])
        self.assertIn("Твой бесплатный START",call.args[0])
        callbacks=[b.callback_data for row in call.kwargs["reply_markup"].inline_keyboard for b in row]
        self.assertIn("tariff:select:START",callbacks)
        self.assertFalse(any(c and c.startswith("tariff:buy:") for c in callbacks))
        self.assertIsNone(await db.get_active_subscription(123))
        self.assertEqual(await db.get_balance(123),0)
        await self.bot.start_handler(msg)
        self.assertNotIn("Добро пожаловать",msg.answer.call_args.args[0])
        self.assertIn("Баланс",msg.answer.call_args.args[0])
        await db.set_maintenance(1,True)
        msg=self.msg(456)
        await self.bot.start_handler(msg)
        self.assertIn("Технические работы",msg.answer.call_args.args[0])
        callbacks=[b.callback_data for row in msg.answer.call_args.kwargs["reply_markup"].inline_keyboard for b in row]
        self.assertNotIn("tariff:select:START",callbacks)

    async def test_custom_emoji_owner_verification_and_persistence(self):
        entity=SimpleNamespace(type="custom_emoji",custom_emoji_id="1234567890")
        sticker=SimpleNamespace(type="custom_emoji",custom_emoji_id="1234567890",emoji="🛡️")
        with patch.dict(os.environ,{"ADMIN_TELEGRAM_ID":"123"}), patch.object(self.bot.bot,"get_custom_emoji_stickers",AsyncMock(return_value=[sticker])) as lookup:
            denied=self.msg(456,"/admin_emoji shield X",[entity])
            await self.bot.admin_emoji_handler(denied)
            lookup.assert_not_awaited()
            await self.bot.admin_emoji_handler(self.msg(123,"/admin_emoji shield X",[]))
            lookup.assert_not_awaited()
            await self.bot.admin_emoji_handler(self.msg(123,"/admin_emoji shield X",[entity]))
            lookup.assert_awaited_once_with(custom_emoji_ids=["1234567890"])
            self.assertIn('emoji-id="1234567890"',info.screen("about")[0])
            await db.init_db()
            self.assertIn('emoji-id="1234567890"',info.screen("about")[0])
            await self.bot.admin_emoji_handler(self.msg(123,"/admin_emoji shield OFF"))
            self.assertNotIn("tg-emoji",info.screen("about")[0])
            await db.init_db()
            self.assertEqual(visual.icon("shield"),"🛡️")

    async def test_markup_fallback_not_retry_unknown_delivery(self):
        await visual.set_emoji(1,"key","12345","🔑")
        text=self.bot.key_ready_text("vless://not-real?a=1&b=2")
        self.assertIn("tg-emoji",text)
        self.assertIn("&amp;",text)
        rejected=TelegramBadRequest(method=SendMessage(chat_id=1,text="x"),message="Bad Request: can't parse custom emoji")
        sender=AsyncMock(side_effect=[rejected,True])
        self.assertTrue(await visual.send_text(sender,text,1))
        self.assertEqual(sender.await_count,2)
        self.assertNotIn("tg-emoji",sender.call_args.args[1])
        self.assertIn("🔑",sender.call_args.args[1])
        sender=AsyncMock(side_effect=TimeoutError())
        with self.assertRaises(TimeoutError):
            await visual.send_text(sender,text,1)
        sender.assert_awaited_once()

    async def test_optional_banner_owner_and_failure(self):
        with patch.dict(os.environ,{"ADMIN_TELEGRAM_ID":"123"}):
            photo=[SimpleNamespace(file_id="file_ID_123")]
            await self.bot.admin_banner_handler(self.msg(456,None,photo=photo,caption="/admin_banner"))
            self.assertIsNone(visual.banner_file_id())
            await self.bot.admin_banner_handler(self.msg(123,None,photo=photo,caption="/admin_banner"))
            self.assertEqual(visual.banner_file_id(),"file_ID_123")
            await db.init_db()
            msg=self.msg(888)
            await self.bot.start_handler(msg)
            msg.answer_photo.assert_awaited_once_with("file_ID_123")
            await self.bot.start_handler(msg)
            self.assertEqual(msg.answer_photo.await_count,1)
            other=self.msg(889)
            other.answer_photo.side_effect=RuntimeError()
            await self.bot.start_handler(other)
            self.assertIn("Добро пожаловать",other.answer.call_args.args[0])
            await self.bot.admin_banner_handler(self.msg(123,"/admin_banner OFF"))
            self.assertIsNone(visual.banner_file_id())

    async def test_bilingual_text_and_notice_name_escape(self):
        await db.register_user(123,None,"<Tester>")
        await visual.set_emoji(1,"bell","12345","🔔")
        for code in ("ru","en"):
            token=language.set(code)
            try:
                welcome,_=await self.bot.welcome_screen(123)
                about,_=info.screen("about")
                self.assertIn("&lt;Tester&gt;",welcome)
                self.assertIn("2.9.2",about)
                self.assertIn("@NordKeySupport",about)
                if code=="en":
                    self.assertNotRegex(welcome+about,"[А-Яа-яЁё]")
                notice=notices.notice_text({"tariff_code":"START","expires_at":"2026-12-17T00:00:00+00:00",
                                            "stage":"1d","first_name":"<Tester>"},code)
                self.assertIn("&lt;Tester&gt;",notice)
                self.assertIn('emoji-id="12345"',notice)
            finally:
                language.reset(token)
