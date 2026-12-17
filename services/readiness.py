"""Non-mutating pre-release checks; not a certification or VPN throughput test."""
import os
from datetime import datetime, timezone
from database import db
from services import security, servers


async def snapshot(vpn):
    async with db.db_connection() as conn:
        async with conn.execute("SELECT name FROM sqlite_master WHERE type='table'") as cur:
            tables={r[0] for r in await cur.fetchall()}
    expected=set(security.CORE_TABLES)|security.OPTIONAL_TABLES|{"service_maintenance","monitor_state"}
    copies=security.backup_files(db.DB_PATH.parent/"backups")
    last=await security.last_restore_check()
    now=datetime.now(timezone.utc)
    panels=[]
    pending=None
    if vpn:
        enabled=await servers.enabled_servers()
        pending=len(await vpn.pending_users())
        for sid, server in vpn.servers.items():
            status=vpn.health.get(sid)
            fresh=bool(status and 0 <= (now-status.checked_at).total_seconds() <= 600)
            panel_state=("unknown" if not fresh else
                         "ok" if status.ok and status.xray_state not in {"stop","error"} else "failed")
            panels.append({"id":sid,"enabled":sid in enabled,"state":panel_state,
                           "http":server.client.config.panel_url.startswith("http:")})
    return {"schema":expected<=tables,"owner":bool(security.configured_owner()),
            "test_money":os.getenv("ADMIN_TEST_CREDIT_ENABLED","false").strip().lower() in {"1","true","yes"},
            "maintenance":await db.maintenance_enabled(),
            "copies":len(copies),"backup_age_hours":max(0,(now.timestamp()-copies[0].stat().st_mtime)/3600) if copies else None,
            "restore":last,"panels":panels,"pending":pending,
            "private_db":security.private_file_status(db.DB_PATH,0o600),
            "private_dir":security.private_file_status(db.DATA_DIR,0o700)}


async def launch_checks():
    from services import encrypted_backup
    async with db.db_connection() as conn:
        async with conn.execute("PRAGMA quick_check") as cur:
            integrity = (await cur.fetchall()) == [("ok",)]
        async with conn.execute("PRAGMA foreign_key_check") as cur:
            foreign_keys = await cur.fetchone() is None
        async with conn.execute("SELECT COUNT(*) FROM users WHERE balance<0") as cur:
            negative = (await cur.fetchone())[0]
        async with conn.execute("""SELECT COUNT(*) FROM (
            SELECT telegram_id FROM subscriptions WHERE status='active' AND expires_at>?
            GROUP BY telegram_id HAVING COUNT(*)>1)""", (db.get_current_time(),)) as cur:
            duplicates = (await cur.fetchone())[0]
        attestations = {}
        for action in ("offsite_confirm", "vpn_confirm"):
            async with conn.execute("""SELECT target,created_at FROM admin_audit
                WHERE action=? AND owner_id=? ORDER BY id DESC LIMIT 1""",
                (action,security.configured_owner())) as cur:
                attestations[action] = await cur.fetchone()
    files = encrypted_backup.exports(db.DATA_DIR / "exports")
    latest = files[0].name if files else None
    return {"integrity":integrity and foreign_keys, "negative":negative, "duplicates":duplicates,
            "key":encrypted_backup.key_status(), "latest":latest, "attestations":attestations}
