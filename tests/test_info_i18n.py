"""Info menu, real support link and persistent per-user language."""
import asyncio
import os
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from database import db
from services import info, notices
from services.i18n import language, english, tr, UserLanguageMiddleware
from keyboards.inline import main_inline_keyboard


def buttons(kb):
    return [b for row in kb.inline_keyboard for b in row]


def callback(data, uid=123):
    return SimpleNamespace(
        data=data, from_user=SimpleNamespace(id=uid),
        message=SimpleNamespace(chat=SimpleNamespace(type="private"),edit_text=AsyncMock()),
        answer=AsyncMock(),
    )


class InfoTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        for key in ("DATA_DIR","DB_PATH"):
            self.addCleanup(setattr,db,key,getattr(db,key))
        db.DATA_DIR=Path(temp.name)
        db.DB_PATH=db.DATA_DIR/"test.db"
        await db.init_db()
        await db.register_user(123,"test","Test")
        await db.register_user(456,"other","Other")
        with patch.dict(os.environ, {"BOT_TOKEN":"123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"}):
            import bot
        self.bot=bot
        token=language.set("ru")
        self.addCleanup(language.reset,token)

    async def test_language_persist_and_switch_back(self):
        self.assertEqual(await db.get_user_language(123),"ru")
        action=callback("lang:set:en")
        await self.bot.language_set_handler(action)
        self.assertEqual(await db.get_user_language(123),"en")
        self.assertEqual(language.get(),"ru")
        self.assertEqual(action.answer.await_args.args[0],"Language saved!")
        kb=action.message.edit_text.await_args.kwargs["reply_markup"]
        self.assertIn("Support",[b.text for b in buttons(kb)])
        await db.init_db()
        await db.register_user(123,"updated","Updated")
        self.assertEqual(await db.get_user_language(123),"en")
        self.assertEqual(await db.get_user_language(456),"ru")
        action=callback("lang:set:ru")
        await self.bot.language_set_handler(action)
        self.assertEqual(await db.get_user_language(123),"ru")
        self.assertIn("Поддержка",[b.text for b in buttons(action.message.edit_text.await_args.kwargs["reply_markup"])])

    async def test_invalid_language_and_unknown_user(self):
        bad=callback("lang:set:de")
        await self.bot.language_set_handler(bad)
        self.assertEqual(await db.get_user_language(123),"ru")
        bad.message.edit_text.assert_not_awaited()
        unknown=callback("lang:set:en",uid=999)
        await self.bot.language_set_handler(unknown)
        self.assertEqual(await db.get_user_language(999),"ru")
        self.assertIsNone(await db.get_user(999))
        self.assertFalse(await db.set_user_language(999,"en"))
        with self.assertRaises(ValueError):
            await db.set_user_language(123,"xx")

    async def test_context_isolated_and_admin_remains_russian(self):
        await db.set_user_language(123,"en")
        mid=UserLanguageMiddleware()
        async def handler(event,data):
            await asyncio.sleep(.001)
            return language.get(),tr("Помощь")
        e,r,admin=await asyncio.gather(
            mid(handler,callback("menu:help",123),{}),
            mid(handler,callback("menu:help",456),{}),
            mid(handler,callback("owner:servers",123),{}),
        )
        self.assertEqual(e,("en","Help"))
        self.assertEqual(r,("ru","Помощь"))
        self.assertEqual(admin,("ru","Помощь"))
        self.assertEqual(language.get(),"ru")

    async def test_info_menu_routes_both_languages(self):
        for lang in ("ru","en"):
            token=language.set(lang)
            try:
                for section in ("help","support","language","about","documents","rules","privacy"):
                    action=callback("menu:"+section)
                    await self.bot.info_handler(action)
                    text=action.message.edit_text.await_args.args[0]
                    kb=action.message.edit_text.await_args.kwargs["reply_markup"]
                    self.assertIn("NORDKEY",text)
                    self.assertTrue(any(b.callback_data=="menu:home" for b in buttons(kb)))
                    if lang=="en":self.assertIsNone(re.search("[А-Яа-яЁё]",text), text)
                    if section=="support":
                        self.assertIn("@NordKeySupport",text)
                        self.assertIn(info.SUPPORT_URL,[b.url for b in buttons(kb)])
                    if section=="help":
                        self.assertEqual({b.callback_data for b in buttons(kb) if b.callback_data and b.callback_data.startswith("help:")},
                                         {"help:android","help:ios","help:windows","help:macos","help:faq"})
                    if section=="about":
                        self.assertIn("3.6",text)
                    if section=="language":
                        self.assertEqual({b.callback_data for b in buttons(kb) if b.text.startswith("✓")},{"lang:set:"+lang})
            finally:language.reset(token)

    async def test_platform_guides_and_faq(self):
        for lang in ("ru","en"):
            token=language.set(lang)
            try:
                for platform in (*info.PLATFORMS,"faq"):
                    action=callback("help:"+platform)
                    await self.bot.help_detail_handler(action)
                    text=action.message.edit_text.await_args.args[0]
                    kb=action.message.edit_text.await_args.kwargs["reply_markup"]
                    if lang=="en":self.assertIsNone(re.search("[А-Яа-яЁё]",text),text)
                    if platform!="faq":
                        self.assertIn("Happ",text)
                        self.assertIn(info.HAPP_URL,[b.url for b in buttons(kb)])
                        self.assertIn("vpn:key",[b.callback_data for b in buttons(kb)])
                    else:
                        self.assertIn(info.SUPPORT_URL,[b.url for b in buttons(kb)])
            finally:language.reset(token)
        unknown=callback("help:unsupported")
        await self.bot.help_detail_handler(unknown)
        unknown.message.edit_text.assert_not_awaited()

    async def test_english_customer_flow_and_no_balance_change(self):
        await db.admin_credit_test_balance(1,123,30000,"test")
        await db.purchase_tariff(123,"STANDARD")
        old=await db.get_active_subscription(123)
        before=await db.get_balance(123)
        await db.set_user_language(123,"en")
        mid=UserLanguageMiddleware()
        for data,handler in [
            ("menu:home",self.bot.home_handler),
            ("tariff:list",self.bot.tariff_list_handler),
            ("tariff:select:STANDARD",self.bot.tariff_select_handler),
            ("subscription:refresh",self.bot.subscription_refresh_handler),
            ("subscription:devices",self.bot.devices_handler),
            ("balance:back",self.bot.balance_refresh_handler),
            ("balance:history",self.bot.balance_history_handler),
            ("balance:top_up",self.bot.balance_top_up_handler),
            ("deposit:300",self.bot.deposit_amount_handler),
            ("vpn:key",self.bot.vpn_key_handler),
        ]:
            action=callback(data)
            async def wrapped(event,kwargs):
                await handler(event)
            await mid(wrapped,action,{})
            text=action.message.edit_text.await_args.args[0]
            self.assertIsNone(re.search("[А-Яа-яЁё]",text),f"{data}: {text}")
            kb=action.message.edit_text.await_args.kwargs["reply_markup"]
            for b in buttons(kb):
                self.assertIsNone(re.search("[А-Яа-яЁё]",b.text),f"{data}: {b.text}")
        self.assertEqual(await db.get_balance(123),before)
        self.assertEqual((await db.get_active_subscription(123))["expires_at"],old["expires_at"])

    async def test_notifications_english(self):
        await db.set_user_language(123,"en")
        notice={"telegram_id":123,"tariff_code":"START","expires_at":"2026-12-17T00:00:00+00:00","stage":"expired"}
        telegram=SimpleNamespace(send_message=AsyncMock())
        with patch.object(db,"get_due_subscription_notices",AsyncMock(return_value=[notice])),patch.object(db,"notice_is_current",AsyncMock(return_value=True)),patch.object(db,"save_subscription_notice",AsyncMock()):
            self.assertEqual(await notices.send_due_notices(telegram,pause=0),1)
        self.assertIn("expired",telegram.send_message.await_args.args[1])
        self.assertNotRegex(telegram.send_message.await_args.args[1],"[А-Яа-яЁё]")
        self.assertEqual([b.text for b in buttons(telegram.send_message.await_args.kwargs["reply_markup"])],["Renew subscription","My subscription"])
        invite={"inviter_id":123,"kind":"registered"}
        with patch.object(db,"get_pending_referral_notices",AsyncMock(return_value=[invite])),patch.object(db,"finish_referral_notice",AsyncMock()):
            self.assertEqual(await notices.send_referral_notices(telegram,pause=0),1)
        self.assertIn("new referral",telegram.send_message.await_args.args[1])

    async def test_real_dispatcher_callback_uses_saved_language(self):
        from aiogram.types import Update
        from aiogram.methods import EditMessageText, AnswerCallbackQuery
        await db.set_user_language(123,"en")
        payload={"update_id":123,"callback_query":{
            "id":"query","from":{"id":123,"is_bot":False,"first_name":"Test"},
            "chat_instance":"test","data":"menu:support",
            "message":{"message_id":1,"date":1760000000,"chat":{"id":123,"type":"private"},"text":"menu"}}}
        mock=AsyncMock(return_value=True)
        with patch.object(self.bot.bot,"session",mock):
            await self.bot.dp.feed_update(self.bot.bot,Update.model_validate(payload))
        methods=[record.args[1] for record in mock.await_args_list]
        edits=[item for item in methods if isinstance(item,EditMessageText)]
        self.assertEqual(len(edits),1)
        self.assertIn("Contact our official account",edits[0].text)
        self.assertIn(info.SUPPORT_URL,[b.url for b in buttons(edits[0].reply_markup)])
        self.assertTrue(any(isinstance(item,AnswerCallbackQuery) for item in methods))

    async def test_english_trial_repeat_and_invalid_promo(self):
        await db.purchase_tariff(123,"START")
        token=language.set("en")
        try:
            action=callback("tariff:select:START")
            await self.bot.tariff_select_handler(action)
            self.assertIn("once",action.answer.await_args.args[0])
            self.assertNotRegex(action.answer.await_args.args[0],"[А-Яа-яЁё]")
            message=SimpleNamespace(from_user=SimpleNamespace(id=123),
                chat=SimpleNamespace(type="private"),text="/promo NOEXIST",answer=AsyncMock())
            await self.bot.redeem_promo_handler(message)
            self.assertNotRegex(message.answer.await_args.args[0],"[А-Яа-яЁё]")
        finally:language.reset(token)
