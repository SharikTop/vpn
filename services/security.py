"""Private-chat authorization, structured audit views, isolated backup checks."""
from contextlib import closing
import os
import re
import sqlite3
import tempfile
from pathlib import Path
from database import db

AUDIT_PAGE_SIZE = 12

def configured_owner():
    raw = os.getenv("ADMIN_TELEGRAM_ID", "").strip()
    if not re.fullmatch(r"[0-9]{1,19}", raw):
        return 0
    value = int(raw)
    return value if 0 < value <= 2**63-1 else 0


def is_owner(uid):
    return type(uid) is int and uid > 0 and uid == configured_owner()


def private_actor(event):
    """Telegram private chat must belong to the sender; no inline/group context."""
    user = getattr(event,"from_user",None)
    message = getattr(event,"message",event)
    chat = getattr(message,"chat",None)
    return bool(user is not None and chat is not None and chat.type == "private"
                and chat.id == user.id)


async def audit_page(page=1):
    if type(page) is not int or not 1 <= page <= 1000000:
        raise ValueError("Недопустимая страница.")
    async with db.db_connection() as conn:
        await conn.execute("BEGIN")
        async with conn.execute("SELECT COUNT(*) FROM admin_audit") as cur:
            total = (await cur.fetchone())[0]
        pages = max(1,(total+AUDIT_PAGE_SIZE-1)//AUDIT_PAGE_SIZE)
        page = min(page,pages)
        async with conn.execute("""
            SELECT id,owner_id,action,target,value,created_at FROM admin_audit
            ORDER BY id DESC LIMIT ? OFFSET ?
        """,(AUDIT_PAGE_SIZE,(page-1)*AUDIT_PAGE_SIZE)) as cur:
            rows = await cur.fetchall()
        await conn.commit()
        return rows,total,page,pages


async def last_restore_check():
    async with db.db_connection() as conn:
        async with conn.execute("""
            SELECT action,created_at FROM admin_audit WHERE action IN
            ('restore_check_ok','restore_check_failed') ORDER BY id DESC LIMIT 1
        """) as cur:
            return await cur.fetchone()


def backup_files(folder):
    if not folder.is_dir():
        return []
    return sorted((p for p in folder.iterdir()
                   if re.fullmatch(r"nordkey-[0-9]{8}T[0-9]{12}Z\.sqlite3",p.name)
                   and not p.is_symlink() and p.is_file()),reverse=True)


# These tables existed before 2.6. Older optional schemas can be migrated
# on startup, but the basic identity/balance/subscription tables must exist.
CORE_TABLES = {
    "users": {"telegram_id","balance"},
    "subscriptions": {"id","telegram_id","tariff_code","status","expires_at"},
    "tariffs": {"code","price"},
    "transactions": {"telegram_id","transaction_type","amount"},
    "vpn_clients": {"telegram_id","client_id","enabled"},
    "deposits": {"deposit_id","status","amount"},
}
OPTIONAL_TABLES = {"purchase_intents","finance_entries","admin_audit","visual_emojis","visual_settings"}


def verify_backup(source: Path, folder: Path):
    """Restore a read-only local backup into a disposable private directory.

    Does not open/live-copy production DB or contact Telegram/3X-UI.
    The original backup is read only; test copy is deleted on exit.
    """
    if source not in backup_files(folder):
        raise ValueError("Нужна локальная резервная копия NordKey.")
    with tempfile.TemporaryDirectory(prefix=".restore-check-",dir=folder) as temp:
        target = Path(temp)/"restored.sqlite3"
        with closing(sqlite3.connect(source.resolve().as_uri()+"?mode=ro",uri=True)) as src:
            with closing(sqlite3.connect(target)) as dst:
                src.backup(dst)
                target.chmod(0o600)
                if dst.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                    raise RuntimeError("integrity_check")
                if dst.execute("PRAGMA foreign_key_check").fetchone() is not None:
                    raise RuntimeError("foreign_key_check")
                tables = {r[0] for r in dst.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                for name, required in CORE_TABLES.items():
                    if name not in tables or not required <= {r[1] for r in dst.execute(f"PRAGMA table_info({name})")}:
                        raise RuntimeError("incomplete schema")
                counts = {}
                for name in CORE_TABLES.keys() | ((OPTIONAL_TABLES | {"stars_orders","stars_payments","stars_live_check","stars_terms_versions","stars_referral_rewards","growth_settings"}) & tables):
                    before = src.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0]
                    copied = dst.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0]
                    if before != copied:
                        raise RuntimeError("row count mismatch")
                    counts[name] = copied
                # Demonstrate SQLite can also write to the restored file.
                dst.execute("BEGIN")
                dst.execute("CREATE TABLE __nordkey_restore_probe (ok INTEGER)")
                dst.execute("INSERT INTO __nordkey_restore_probe VALUES (1)")
                if dst.execute("SELECT ok FROM __nordkey_restore_probe").fetchone() != (1,):
                    raise RuntimeError("write check")
                dst.rollback()
        return {"name":source.name,"counts":counts,"missing":sorted(OPTIONAL_TABLES-tables)}


def private_file_status(path, allowed_mode):
    try:
        mode = path.stat().st_mode & 0o777
        return not bool(mode & ~allowed_mode)
    except OSError:
        return None
