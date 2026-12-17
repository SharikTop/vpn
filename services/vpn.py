"""Синхронизация подписок SQLite с клиентами 3X-UI."""
from __future__ import annotations

import asyncio
import logging

from database import db
from services.xui import XUIClient, XUIError
from services.operations import save_snapshot

logger = logging.getLogger(__name__)


class VPNService:
    def __init__(self, client: XUIClient):
        self.client = client
        # Один экземпляр бота; ограниченный набор блокировок для повторных запросов.
        self._locks = [asyncio.Lock() for _ in range(64)]

    async def sync_user(self, telegram_id: int) -> str | None:
        async with self._locks[telegram_id % len(self._locks)]:
            subscription = await db.get_active_subscription(telegram_id)
            desired = self.client.config.inbounds.get(subscription["tariff_code"]) if subscription else None
            if subscription and desired is None:
                raise XUIError("Для тарифа не настроен inbound.")

            # При смене тарифа отключаем старый ключ до выдачи нового.
            for identity in await db.get_vpn_clients(telegram_id):
                if identity["enabled"] and identity["inbound_id"] != desired:
                    await self.client.disable(identity)
                    await db.save_vpn_client_sync(telegram_id, identity["inbound_id"], False)

            if subscription is None:
                return None

            identity = await db.get_or_create_vpn_client(telegram_id, desired)
            link = await self.client.upsert(desired, identity, subscription)
            # Срок в панели абсолютный; повтор не прибавляет дни.
            # Если покупка изменила состояние SQLite во время запроса, следующая
            # синхронизация обнаружит несовпадение и применит новые данные.
            traffic = None
            try:
                traffic = await self.client.traffic(identity["email"])
                await save_snapshot(identity["client_id"], traffic)
            except XUIError:
                logger.warning("3X-UI: счётчик трафика временно недоступен.")
            await db.save_vpn_client_sync(
                telegram_id, desired, True,
                subscription["expires_at"], subscription["tariff_code"], traffic
            )
            # Не выдаём уже устаревший ключ, если тариф изменился во время API-запроса.
            current = await db.get_active_subscription(telegram_id)
            if (
                current is None
                or current["subscription_id"] != subscription["subscription_id"]
                or current["expires_at"] != subscription["expires_at"]
            ):
                raise XUIError("Подписка изменилась во время синхронизации.")
            return link

    async def worker(self) -> None:
        """Автоматически повторяет неудачные операции и отключает истёкшие ключи."""
        while True:
            try:
                users = await db.get_vpn_pending_users(self.client.config.inbounds)
                for telegram_id in users:
                    try:
                        await self.sync_user(telegram_id)
                    except XUIError as error:
                        logger.warning("3X-UI: повтор синхронизации: %s", error)
            except Exception:
                # Не логируем содержимое запроса, UUID, ключи или токены.
                logger.error("3X-UI: ошибка фоновой синхронизации.")
            await asyncio.sleep(60)

    async def close(self) -> None:
        await self.client.close()
