"""One active VPN location per user; SQLite is the source of truth."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

import aiosqlite

from database import db
from services.xui import XUIClient, XUIError
from services.operations import save_snapshot, snapshot
from services import servers as registry

logger = logging.getLogger(__name__)


class VPNService:
    def __init__(self, client: XUIClient, servers: dict[str, registry.Server] | None = None):
        self.client = client  # compatibility with one-panel deployment
        self.servers = servers or {"primary": registry.Server("primary", "🇳🇱 Нидерланды", "basic", client)}
        self.health: dict[str, registry.Health] = {}
        self._locks = [asyncio.Lock() for _ in range(64)]
        self._admin_lock = asyncio.Lock()

    async def initialize(self) -> None:
        await registry.register_servers(self.servers)

    def resolve(self, code: str, preferred: str, enabled: set[str]) -> registry.Server:
        server = self.servers.get(preferred)
        if server and server.id in enabled and server.permits(code):
            return server
        return self.servers["primary"]

    async def desired(self, uid: int, code: str) -> registry.Server:
        return self.resolve(code, await registry.preference(uid), await registry.enabled_servers())

    async def current_identity(self, uid: int, subscription: dict) -> dict | None:
        server = await self.desired(uid, subscription["tariff_code"])
        target = server.client.config.inbounds.get(subscription["tariff_code"])
        return next((row for row in await db.get_vpn_clients(uid)
                     if row["server_id"] == server.id and row["inbound_id"] == target
                     and row["enabled"] and row["synced_expires_at"] == subscription["expires_at"]
                     and row["synced_tariff_code"] == subscription["tariff_code"]), None)

    async def traffic(self, row: dict) -> int | None:
        server = self.servers.get(row["server_id"])
        if not server:
            raise XUIError("Панель ключа не настроена.")
        return await server.client.traffic(row["email"])

    async def refresh_traffic(self, uid: int) -> None:
        async with self._locks[uid % len(self._locks)]:
            subscription = await db.get_active_subscription(uid)
            if not subscription:
                return
            identity = await self.current_identity(uid, subscription)
            if not identity:
                await self._sync(uid)
                return
            measured = await snapshot(identity["client_id"])
            if not measured or (datetime.now(timezone.utc) -
                datetime.fromisoformat(measured["measured_at"])).total_seconds() >= 30:
                await save_snapshot(identity["client_id"], await self.traffic(identity))

    async def select_server(self, uid: int, server_id: str) -> str | None:
        async with self._locks[uid % len(self._locks)]:
            sub = await db.get_active_subscription(uid)
            if not sub:
                raise XUIError("Нет активной подписки.")
            server = self.servers.get(server_id)
            if not server or not server.permits(sub["tariff_code"]):
                raise XUIError("Этот сервер недоступен для твоего тарифа.")
            if server_id not in await registry.enabled_servers():
                raise XUIError("Сервер отключён.")
            if server_id != (await self.desired(uid, sub["tariff_code"])).id:
                # Read-only preflight BEFORE revoking a working key.
                health = self.health[server_id] = await registry.probe(server)
                if not health.ok or health.xray_state in {"stop", "error"}:
                    raise XUIError("Новый сервер не ответил на проверку. Старый ключ не изменён.")
            await registry.set_preference(uid, server_id)
            return await self._sync(uid)

    async def sync_user(self, telegram_id: int) -> str | None:
        async with self._locks[telegram_id % len(self._locks)]:
            return await self._sync(telegram_id)

    async def _sync(self, uid: int) -> str | None:
        subscription = await db.get_active_subscription(uid)
        server = await self.desired(uid, subscription["tariff_code"]) if subscription else None
        desired = server.client.config.inbounds.get(subscription["tariff_code"]) if server else None
        if subscription and desired is None:
            raise XUIError("Для тарифа не настроен inbound.")

        # Inbound IDs may coincide across panels. Revoke ALL other potentially
        # active identities before enabling any new one, even after timeout.
        for identity in await db.get_vpn_clients(uid):
            if identity["enabled"] and (not server or
                identity["server_id"] != server.id or identity["inbound_id"] != desired):
                old = self.servers.get(identity["server_id"])
                if old is None:
                    raise XUIError("Старая панель не настроена, отключение не подтверждено.")
                await old.client.disable(identity)
                await db.save_vpn_client_sync(uid, identity["inbound_id"], False, server_id=old.id)
        if not subscription:
            return None

        # Do not provision if a switch/revoke/admin operation changed our target.
        current = await db.get_active_subscription(uid)
        if (not current or current["subscription_id"] != subscription["subscription_id"] or
            current["expires_at"] != subscription["expires_at"] or
            (await self.desired(uid, current["tariff_code"])).id != server.id):
            raise XUIError("Подписка или сервер изменились; повтори синхронизацию.")
        identity = await db.get_or_create_vpn_client(uid, desired, server.id)
        link = await server.client.upsert(desired, identity, subscription)
        traffic = None
        try:
            traffic = await server.client.traffic(identity["email"])
            await save_snapshot(identity["client_id"], traffic)
        except XUIError:
            logger.warning("3X-UI: счётчик трафика временно недоступен.")
        await db.save_vpn_client_sync(uid, desired, True, subscription["expires_at"],
                                    subscription["tariff_code"], traffic, server_id=server.id)
        current = await db.get_active_subscription(uid)
        if (not current or current["subscription_id"] != subscription["subscription_id"] or
            current["expires_at"] != subscription["expires_at"] or
            (await self.desired(uid, current["tariff_code"])).id != server.id):
            # If revoked, changed to a different tariff or location, close the
            # just-provisioned client. For a renewal only, retry absolute expiry.
            if (not current or current["tariff_code"] != subscription["tariff_code"] or
                (await self.desired(uid, current["tariff_code"])).id != server.id):
                await server.client.disable(identity)
                await db.save_vpn_client_sync(uid, desired, False, server_id=server.id)
            raise XUIError("Подписка или сервер изменились во время синхронизации.")
        return link

    async def pending_users(self) -> list[int]:
        async with db.db_connection() as conn:
            conn.row_factory = aiosqlite.Row
            cur = await conn.execute("""
                SELECT telegram_id, tariff_code, expires_at FROM subscriptions
                WHERE status='active' AND expires_at>?
            """, (db.get_current_time(),))
            active = {r["telegram_id"]: dict(r) for r in await cur.fetchall()}
            cur = await conn.execute("SELECT * FROM vpn_clients WHERE enabled=1")
            rows = {}
            for r in await cur.fetchall():
                rows.setdefault(r["telegram_id"], []).append(dict(r))
        prefs, enabled = await registry.preferences(), await registry.enabled_servers()
        pending = []
        for uid in sorted(set(active) | set(rows)):
            sub, clients = active.get(uid), rows.get(uid, [])
            if not sub:
                if clients:
                    pending.append(uid)
                continue
            server = self.resolve(sub["tariff_code"], prefs.get(uid, "primary"), enabled)
            target = server.client.config.inbounds.get(sub["tariff_code"])
            if len(clients) != 1 or not any(
                r["server_id"] == server.id and r["inbound_id"] == target and
                r["synced_expires_at"] == sub["expires_at"] and r["synced_tariff_code"] == sub["tariff_code"]
                for r in clients):
                pending.append(uid)
        return pending

    async def set_server_enabled(self, id_: str, enabled: bool, owner: int) -> None:
        async with self._admin_lock:
            server = self.servers.get(id_)
            if not server or id_ == "primary":
                raise XUIError("Дополнительный сервер не найден; основной отключать нельзя.")
            if enabled:
                status = self.health[id_] = await registry.probe(server)
                if not status.ok or status.xray_state in {"stop", "error"}:
                    raise XUIError("Панель не прошла проверку. Проверь настройки.")
            await registry.set_enabled(id_, enabled, owner)

    async def health_worker(self) -> None:
        from services.monitoring import record_probe
        while True:
            for id_, server in self.servers.items():
                try:
                    self.health[id_] = await registry.probe(server)
                    await record_probe(id_, self.health[id_])
                except Exception:
                    logger.warning("Ошибка фоновой проверки панели; повторим.")
            await asyncio.sleep(120)

    async def worker(self) -> None:
        while True:
            try:
                for uid in await self.pending_users():
                    try:
                        await self.sync_user(uid)
                    except XUIError:
                        logger.warning("3X-UI: синхронизация ожидает повторной попытки.")
                    except Exception:
                        logger.error("3X-UI: ошибка синхронизации пользователя.")
            except Exception:
                logger.error("3X-UI: ошибка фоновой синхронизации.")
            await asyncio.sleep(60)

    async def close(self) -> None:
        for server in self.servers.values():
            await server.client.close()
