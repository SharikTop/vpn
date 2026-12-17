import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, AsyncMock
from types import SimpleNamespace
from cryptography.fernet import Fernet, InvalidToken
from database import db
from services import encrypted_backup as enc, operations, readiness


class LaunchTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        for k in ("DATA_DIR","DB_PATH"):
            self.addCleanup(setattr,db,k,getattr(db,k))
        db.DATA_DIR=Path(temp.name)
        db.DB_PATH=db.DATA_DIR/"test.db"
        await db.init_db()
        await db.register_user(123,None,"Synthetic")
        self.key=Fernet.generate_key().decode()
        env=patch.dict(os.environ,{enc.KEY_ENV:self.key,"ADMIN_TELEGRAM_ID":"123"})
        env.start()
        self.addCleanup(env.stop)

    async def test_export_verify_restore(self):
        path,digest=await operations.make_encrypted_export()
        self.assertEqual(path.parent,db.DATA_DIR/"exports")
        self.assertNotIn(b"SQLite format 3",path.read_bytes())
        self.assertEqual(path.stat().st_mode & 0o777,0o600)
        self.assertEqual(path.parent.stat().st_mode & 0o777,0o700)
        _,result,digest_check=await operations.check_encrypted_export()
        self.assertEqual(digest,digest_check)
        self.assertEqual(result["counts"]["users"],1)
        destination=db.DATA_DIR/"restored.db"
        enc.restore_copy(path,destination)
        self.assertTrue(destination.read_bytes().startswith(b"SQLite format 3"))
        before=db.DB_PATH.read_bytes()
        with self.assertRaises(FileExistsError):
            enc.restore_copy(path,db.DB_PATH)
        self.assertEqual(db.DB_PATH.read_bytes(),before)
        self.assertFalse(list(db.DATA_DIR.glob(".export-source-*")))

    async def test_authentication(self):
        path,_=await operations.make_encrypted_export()
        with self.assertRaises(InvalidToken):
            enc.verified_data(path,Fernet.generate_key().decode())
        value=bytearray(path.read_bytes())
        value[20]=ord("A") if value[20]!=ord("A") else ord("B")
        path.write_bytes(value)
        with self.assertRaises(InvalidToken):
            enc.verified_data(path)

    async def test_missing_and_invalid_keys(self):
        for key,status in [("","missing"),("bad","invalid")]:
            with patch.dict(os.environ,{enc.KEY_ENV:key}):
                self.assertEqual(enc.key_status(),status)
                with self.assertRaises(ValueError):
                    await operations.make_encrypted_export()
        self.assertEqual(enc.exports(db.DATA_DIR/"exports"),[])

    async def test_owner_checks(self):
        with patch.dict(os.environ,{"BOT_TOKEN":"123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"}):
            import bot
            def msg(uid,text,kind="private"):
                return SimpleNamespace(from_user=SimpleNamespace(id=uid),
                    chat=SimpleNamespace(id=uid,type=kind),text=text,answer=AsyncMock())
            for uid,kind in [(456,"private"),(123,"group")]:
                m=msg(uid,"/admin_export_backup CONFIRM",kind)
                await bot.admin_export_handler(m)
                if kind=="private":
                    self.assertIn("недоступна",m.answer.call_args.args[0])
                else:
                    m.answer.assert_not_awaited()
            self.assertFalse(enc.exports(db.DATA_DIR/"exports"))
            await bot.admin_launch_confirm_handler(msg(123,"/admin_launch_confirm BACKUP CONFIRM"))
            self.assertIsNone((await readiness.launch_checks())["attestations"]["offsite_confirm"])
            await bot.admin_export_handler(msg(123,"/admin_export_backup CONFIRM"))
            await bot.admin_launch_confirm_handler(msg(123,"/admin_launch_confirm BACKUP CONFIRM"))
            await bot.admin_launch_confirm_handler(msg(123,"/admin_launch_confirm VPN CONFIRM"))
            state=await readiness.launch_checks()
            self.assertTrue(state["integrity"])
            self.assertTrue(state["attestations"]["offsite_confirm"])
            self.assertTrue(state["attestations"]["vpn_confirm"])
            self.assertEqual(state["attestations"]["offsite_confirm"][0],state["latest"].split(".")[0])
