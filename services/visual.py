"""Cosmetic emoji choices and optional Telegram-hosted first-visit banner.

Only the verified Bot API document ID and its associated fallback emoji are
persisted; no secrets, external links or uploaded files are stored here.
"""
import asyncio
import re
from html import escape
from aiogram.exceptions import TelegramBadRequest
from database import db

ROLES = {"welcome":"✦", "shield":"🛡️", "globe":"🌐", "key":"🔑", "success":"✓",
         "start":"◇", "standard":"◆", "premium":"✦", "bell":"🔔", "support":"💬"}
_emoji = {}
_banner = None
_lock = asyncio.Lock()
_tag = re.compile(r'<tg-emoji emoji-id="[0-9]{1,20}">(.*?)</tg-emoji>', re.DOTALL)


def valid_id(value):
    return isinstance(value,str) and re.fullmatch(r"[0-9]{1,20}",value) is not None and int(value)>0


def valid_fallback(value):
    # Telegram returns the sticker's associated emoji. Reject plain ASCII,
    # whitespace, controls and markup rather than accepting arbitrary text.
    return (isinstance(value,str) and 0<len(value)<=32
            and any(ord(c)>127 for c in value) and all(c.isprintable() or c=="\u200d" for c in value)
            and not any(c.isspace() or c in "<>&" for c in value))


def icon(role):
    if role not in ROLES:
        raise ValueError("Unknown visual role")
    saved=_emoji.get(role)
    if saved:
        emoji_id, fallback=saved
        return f'<tg-emoji emoji-id="{emoji_id}">{escape(fallback)}</tg-emoji>'
    return ROLES[role]


def banner_file_id():
    return _banner


def remove_custom(text):
    return _tag.sub(r"\1",text)


async def send_text(sender,text,*prefix,**kwargs):
    """Retry cosmetic markup only on a definite Telegram BadRequest.

    A failed request isn't repeated for timeouts or unknown delivery states.
    Works with message.answer/edit_text or bot.send_message (chat ID prefix).
    """
    try:
        return await sender(*prefix,text,**kwargs)
    except TelegramBadRequest as error:
        plain=remove_custom(text)
        if plain==text or "message is not modified" in str(error).lower():
            raise
        return await sender(*prefix,plain,**kwargs)


async def init_visual():
    global _banner
    async with db.db_connection() as conn:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS visual_emojis (
                role TEXT PRIMARY KEY, emoji_id TEXT NOT NULL, fallback TEXT NOT NULL
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS visual_settings (
                key TEXT PRIMARY KEY, value TEXT NOT NULL
            )
        """)
        async with conn.execute("SELECT role,emoji_id,fallback FROM visual_emojis") as cur:
            rows=await cur.fetchall()
        async with conn.execute("SELECT value FROM visual_settings WHERE key='welcome_banner'") as cur:
            banner=await cur.fetchone()
        await conn.commit()
    _emoji.clear()
    _emoji.update({role:(eid,fallback) for role,eid,fallback in rows
                   if role in ROLES and valid_id(eid) and valid_fallback(fallback)})
    _banner=banner[0] if banner else None


async def set_emoji(owner,role,emoji_id,fallback):
    if role not in ROLES or not valid_id(emoji_id) or not valid_fallback(fallback):
        raise ValueError("Недопустимый значок.")
    async with _lock:
        async with db.db_connection() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            await conn.execute("""
                INSERT INTO visual_emojis VALUES(?,?,?)
                ON CONFLICT(role) DO UPDATE SET emoji_id=excluded.emoji_id,fallback=excluded.fallback
            """,(role,emoji_id,fallback))
            await db.write_admin_audit(conn,owner,"emoji_set",role)
            await conn.commit()
        _emoji[role]=(emoji_id,fallback)


async def reset_emoji(owner,role):
    if role not in ROLES:
        raise ValueError("Неизвестный раздел.")
    async with _lock:
        async with db.db_connection() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            cur=await conn.execute("DELETE FROM visual_emojis WHERE role=?",(role,))
            if cur.rowcount:
                await db.write_admin_audit(conn,owner,"emoji_reset",role)
            await conn.commit()
        _emoji.pop(role,None)


async def set_banner(owner,file_id):
    global _banner
    if file_id is not None and (not isinstance(file_id,str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,512}={0,2}",file_id)):
        raise ValueError("Неверное фото.")
    async with _lock:
        async with db.db_connection() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            if file_id is None:
                await conn.execute("DELETE FROM visual_settings WHERE key='welcome_banner'")
            else:
                await conn.execute("""
                    INSERT INTO visual_settings VALUES('welcome_banner',?)
                    ON CONFLICT(key) DO UPDATE SET value=excluded.value
                """,(file_id,))
            await db.write_admin_audit(conn,owner,"banner_reset" if file_id is None else "banner_set")
            await conn.commit()
        _banner=file_id
