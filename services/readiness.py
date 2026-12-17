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
