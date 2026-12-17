"""Registry of physical panels; credentials live in .env, never Telegram/SQLite."""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone

from database import db
from services.xui import XUIClient, XUIConfig, XUIConfigError, XUIError, reality_link


@dataclass(frozen=True)
class Server:
    id: str
    label: str
    tier: str
    client: XUIClient

    def permits(self, tariff: str) -> bool:
        # START is tied to one panel: switching cannot reset its 10 GiB.
        if self.id == "primary":
            return tariff in {"START", "STANDARD", "PREMIUM"}
        return tariff == "PREMIUM" or (tariff == "STANDARD" and self.tier == "standard")

    @property
    def fingerprint(self) -> str:
        # Disallow reusing a stable server ID for another panel/inbound set.
        cfg = self.client.config
        payload = json.dumps([cfg.panel_url, cfg.inbounds], sort_keys=True)
        return hashlib.sha256(payload.encode()).hexdigest()


def read_servers(primary: XUIConfig) -> dict[str, Server]:
    label = os.getenv("XUI_PRIMARY_LABEL", "🇳🇱 Нидерланды").strip()
    if not label or len(label) > 40:
        raise XUIConfigError("XUI_PRIMARY_LABEL: 1–40 символов.")
    result = {"primary": Server("primary", label, "basic", XUIClient(primary))}
    raw = os.getenv("XUI_EXTRA_SERVERS", "").strip()
    ids = [part.strip().lower() for part in raw.split(",")] if raw else []
    if len(ids) > 10 or len(ids) != len(set(ids)) or any(
        not re.fullmatch(r"[a-z][a-z0-9_]{0,15}", id_) or id_ == "primary" for id_ in ids
    ):
        raise XUIConfigError("XUI_EXTRA_SERVERS: до 10 уникальных ID (латиница, цифры, _).")
    for id_ in ids:
        prefix = "XUI_" + id_.upper()
        label = os.getenv(prefix + "_LABEL", "").strip()
        tier = os.getenv(prefix + "_TIER", "").strip().lower()
        if not label or len(label) > 40 or tier not in {"standard", "premium"}:
            raise XUIConfigError(f"{prefix}: нужны LABEL (1–40 символов) и TIER=standard/premium.")
        cfg = XUIConfig.from_env(check_only=True, prefix=prefix)
        if any(s.client.config.panel_url == cfg.panel_url for s in result.values()):
            raise XUIConfigError("Одна и та же панель не может иметь несколько server ID.")
        result[id_] = Server(id_, label, tier, XUIClient(cfg))
    return result


async def register_servers(servers: dict[str, Server]) -> None:
    async with db.db_connection() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        cur = await conn.execute("SELECT DISTINCT server_id FROM vpn_clients WHERE enabled=1")
        if any(row[0] not in servers for row in await cur.fetchall()):
            raise XUIConfigError("В конфигурации отсутствует панель с потенциально активными ключами. Верни её для отключения.")
        for id_, server in servers.items():
            cur = await conn.execute("SELECT fingerprint FROM vpn_server_settings WHERE server_id=?", (id_,))
            old = await cur.fetchone()
            if old and old[0] != server.fingerprint:
                raise XUIConfigError(f"Изменилась привязка панели {id_}. Нужна отдельная миграция ключей.")
            await conn.execute("INSERT OR IGNORE INTO vpn_server_settings VALUES(?,?,?)",
                               (id_, server.fingerprint, int(id_ == "primary")))
        # Removed panels must have no possibly enabled clients. Forget their preferences,
        # but retain fingerprint and history to prevent accidental ID reuse.
        cur = await conn.execute("SELECT server_id FROM vpn_server_settings")
        for (id_,) in await cur.fetchall():
            if id_ not in servers:
                await conn.execute("UPDATE vpn_server_settings SET enabled=0 WHERE server_id=?", (id_,))
                await conn.execute("DELETE FROM vpn_server_preferences WHERE server_id=?", (id_,))
        await conn.commit()


async def enabled_servers() -> set[str]:
    async with db.db_connection() as conn:
        cur = await conn.execute("SELECT server_id FROM vpn_server_settings WHERE enabled=1")
        return {"primary"} | {row[0] for row in await cur.fetchall()}


async def preferences() -> dict[int, str]:
    async with db.db_connection() as conn:
        cur = await conn.execute("SELECT telegram_id,server_id FROM vpn_server_preferences")
        return dict(await cur.fetchall())


async def preference(uid: int) -> str:
    async with db.db_connection() as conn:
        cur = await conn.execute("SELECT server_id FROM vpn_server_preferences WHERE telegram_id=?", (uid,))
        row = await cur.fetchone()
        return row[0] if row else "primary"


async def set_preference(uid: int, id_: str) -> None:
    async with db.db_connection() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        if id_ != "primary":
            cur = await conn.execute("SELECT enabled FROM vpn_server_settings WHERE server_id=?", (id_,))
            row = await cur.fetchone()
            if not row or not row[0]:
                raise XUIError("Сервер отключён.")
        await conn.execute("""INSERT INTO vpn_server_preferences VALUES(?,?)
            ON CONFLICT(telegram_id) DO UPDATE SET server_id=excluded.server_id""", (uid, id_))
        await conn.commit()


async def set_enabled(id_: str, enabled: bool, owner: int) -> None:
    if id_ == "primary":
        raise XUIError("Основной сервер отключать нельзя.")
    async with db.db_connection() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        cur = await conn.execute("UPDATE vpn_server_settings SET enabled=? WHERE server_id=?", (int(enabled), id_))
        if cur.rowcount != 1:
            raise XUIError("Сервер не зарегистрирован.")
        if not enabled:
            await conn.execute("DELETE FROM vpn_server_preferences WHERE server_id=?", (id_,))
        await conn.execute("INSERT INTO vpn_server_audit(owner_id,server_id,enabled,created_at) VALUES(?,?,?,?)",
                           (owner, id_, int(enabled), db.get_current_time()))
        await db.write_admin_audit(conn,owner,"server_on" if enabled else "server_off",id_)
        await conn.commit()


async def counts() -> dict[str, int]:
    async with db.db_connection() as conn:
        cur = await conn.execute("SELECT server_id,COUNT(*) FROM vpn_clients WHERE enabled=1 GROUP BY server_id")
        return dict(await cur.fetchall())


@dataclass(frozen=True)
class Health:
    ok: bool
    elapsed_ms: int
    checked_at: datetime
    cpu_percent: float | None = None
    ram_percent: float | None = None
    xray_state: str | None = None


def parse_metrics(obj):
    if not isinstance(obj, dict):
        return None, None, None
    unavailable = obj.get("unavailableMetrics")
    unavailable = unavailable if isinstance(unavailable, list) else []
    age = obj.get("sampleAgeMillis")
    if type(age) in (int, float) and age > 120000:
        return None, None, None
    cpu = obj.get("cpu")
    if type(cpu) not in (int, float) or not math.isfinite(cpu) or not 0 <= cpu <= 100 or "cpu" in unavailable:
        cpu = None
    mem = obj.get("mem")
    ram = None
    if isinstance(mem, dict) and "mem" not in unavailable and "memory" not in unavailable:
        used, total = mem.get("current"), mem.get("total")
        if type(used) is int and type(total) is int and 0 <= used <= total and total > 0:
            ram = used / total * 100
    xray = obj.get("xray")
    state = xray.get("state") if isinstance(xray, dict) else None
    return cpu, ram, state if state in ("running", "stop", "error") else None


async def probe(server: Server) -> Health:
    started = time.monotonic()
    ok = False
    try:
        # Validate relevant inbounds and permissions. No mutations or secret output.
        codes = [code for code in server.client.config.inbounds if server.permits(code)]
        for code in codes:
            cfg = server.client.config
            inbound = await server.client.inbound(cfg.inbounds[code])
            if inbound.get("id") != cfg.inbounds[code]:
                raise XUIError("Неверный ID inbound.")
            reality_link(inbound, "00000000-0000-4000-8000-000000000000", cfg.public_host, cfg.public_ports.get(code))
        if server.client.config.api_mode == "modern":
            rows = await server.client.request("GET", "/panel/api/clients/list")
            if not isinstance(rows, list):
                raise XUIError("Неверный список клиентов.")
        ok = True
    except Exception:
        pass
    cpu = ram = state = None
    if ok:
        # Official 3.x status API, optional permission/version support.
        # Older panels may not expose it; no invented numeric readings.
        try:
            obj = await server.client.request("GET", "/panel/api/server/status")
            cpu, ram, state = parse_metrics(obj)
        except Exception:
            pass
    return Health(ok, round((time.monotonic()-started)*1000), datetime.now(timezone.utc), cpu, ram, state)
