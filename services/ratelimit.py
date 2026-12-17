"""Bounded in-process rate limiting before user locale/database lookups."""
from collections import OrderedDict
from dataclasses import dataclass
import time
from aiogram import BaseMiddleware
from database import db


@dataclass
class Bucket:
    tokens: float
    updated: float
    notified: float = float("-inf")


class RateLimitMiddleware(BaseMiddleware):
    def __init__(self, owner_check, clock=time.monotonic, capacity=10, max_users=8192,
                 heavy_limit=16):
        self.owner_check = owner_check
        self.clock = clock
        self.capacity = capacity
        self.max_users = max_users
        self.heavy_limit = heavy_limit
        self.buckets = OrderedDict()
        self.busy = set()
        self.blocked = 0

    async def __call__(self, handler, event, data):
        # Financial service updates must never be dropped by user throttling.
        if getattr(event,"successful_payment",None) or getattr(event,"refunded_payment",None):
            return await handler(event,data)
        user = getattr(event, "from_user", None)
        if user is None:
            return await handler(event, data)
        uid = user.id
        callback = getattr(event, "data", None) or ""
        command = (getattr(event, "text", None) or "").split(maxsplit=1)
        if self.owner_check(uid) and (callback.startswith("owner:") or
                                     (command and command[0].startswith("/admin"))):
            return await handler(event, data)
        heavy = callback in {"vpn:key", "subscription:refresh"} or callback.startswith(
            ("tariff:buy:", "server:confirm:", "stars:accept:"))
        now = self.clock()
        bucket = self.buckets.pop(uid, None)
        if bucket is None:
            bucket = Bucket(self.capacity, now)
        bucket.tokens = min(self.capacity, bucket.tokens + max(0, now-bucket.updated))
        bucket.updated = now
        self.buckets[uid] = bucket
        while len(self.buckets) > self.max_users:
            self.buckets.popitem(last=False)
        if bucket.tokens < 1 or (heavy and (uid in self.busy or len(self.busy) >= self.heavy_limit)):
            self.blocked += 1
            if now - bucket.notified >= 5:
                bucket.notified = now
                try:
                    code = await db.get_user_language(uid)
                    notice = ("Please wait a few seconds and try again." if code == "en"
                              else "Подожди несколько секунд и попробуй снова.")
                    await event.answer(notice)
                except Exception:
                    pass
            return None
        bucket.tokens -= 1
        if heavy:
            self.busy.add(uid)
        try:
            return await handler(event, data)
        finally:
            if heavy:
                self.busy.discard(uid)
