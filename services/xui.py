"""Асинхронный адаптер 3X-UI: VLESS + REALITY, TCP/RAW, один клиент на тарифный inbound."""
from __future__ import annotations

import asyncio
import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime
from urllib.parse import quote, urlencode, urlsplit

import aiohttp


class XUIError(RuntimeError):
    """Безопасное сообщение об ошибке: без ответа панели, токенов или ключей."""


class XUIConfigError(XUIError):
    pass


@dataclass(frozen=True)
class XUIConfig:
    panel_url: str
    public_host: str
    inbounds: dict[str, int]
    api_mode: str
    token: str = field(default="", repr=False)
    username: str = field(default="", repr=False)
    password: str = field(default="", repr=False)
    public_ports: dict[str, int] = field(default_factory=dict)
    allow_http: bool = False

    @classmethod
    def from_env(cls, *, check_only: bool = False, prefix: str = "XUI") -> XUIConfig | None:
        if not check_only and os.getenv("XUI_ENABLED", "false").strip().lower() not in {"1", "true", "yes"}:
            return None
        try:
            inbounds = {
                code: int(os.environ[f"{prefix}_INBOUND_{code}"])
                for code in ("START", "STANDARD", "PREMIUM")
            }
            ports = {
                code: int(os.environ[f"{prefix}_PUBLIC_PORT_{code}"])
                for code in inbounds if os.getenv(f"{prefix}_PUBLIC_PORT_{code}")
            }
            config = cls(
                panel_url=os.environ[f"{prefix}_PANEL_URL"].strip().rstrip("/"),
                public_host=os.environ[f"{prefix}_PUBLIC_HOST"].strip(),
                inbounds=inbounds,
                api_mode=os.getenv(f"{prefix}_API_MODE", "modern").strip().lower(),
                token=os.getenv(f"{prefix}_API_TOKEN", "").strip(),
                username=os.getenv(f"{prefix}_USERNAME", ""),
                password=os.getenv(f"{prefix}_PASSWORD", ""),
                public_ports=ports,
                allow_http=os.getenv(f"{prefix}_ALLOW_HTTP", "false").strip().lower() in {"1", "true", "yes"},
            )
        except (KeyError, ValueError):
            raise XUIConfigError(f"Проверь переменные {prefix} в .env.") from None
        config.validate()
        return config

    def validate(self) -> None:
        url = urlsplit(self.panel_url)
        if url.scheme not in {"http", "https"} or not url.hostname or url.username or url.password or url.query or url.fragment:
            raise XUIConfigError("XUI_PANEL_URL должен быть URL панели с её webBasePath.")
        if url.scheme == "http" and url.hostname not in {"localhost", "127.0.0.1", "::1"} and not self.allow_http:
            raise XUIConfigError("Для удалённой панели требуется HTTPS.")
        if not self.public_host or any(c in self.public_host for c in "/?#@ \t\r\n"):
            raise XUIConfigError("XUI_PUBLIC_HOST должен быть доменом или IP VPN-сервера.")
        if ":" in self.public_host and not re.fullmatch(r"\[?[0-9a-fA-F:]+\]?", self.public_host):
            raise XUIConfigError("Укажи XUI_PUBLIC_HOST без порта.")
        if set(self.inbounds) != {"START", "STANDARD", "PREMIUM"} or any(i <= 0 for i in self.inbounds.values()) or len(set(self.inbounds.values())) != 3:
            raise XUIConfigError("Нужны три разных положительных inbound ID.")
        if any(not 1 <= p <= 65535 for p in self.public_ports.values()):
            raise XUIConfigError("Некорректный публичный порт VPN.")
        if self.api_mode not in {"modern", "legacy"}:
            raise XUIConfigError("XUI_API_MODE должен быть modern (3.x) или legacy (2.x).")
        if self.api_mode == "modern" and not self.token:
            raise XUIConfigError("Для 3.x нужен XUI_API_TOKEN.")
        if self.api_mode == "legacy" and not (self.username and self.password):
            raise XUIConfigError("Для 2.x нужны XUI_USERNAME и XUI_PASSWORD.")


def json_object(value) -> dict:
    try:
        if isinstance(value, str):
            value = json.loads(value)
        if isinstance(value, dict):
            return value
    except (ValueError, TypeError):
        pass
    raise XUIError("Неверный формат ответа 3X-UI.")


def expiry_ms(value: str) -> int:
    date = datetime.fromisoformat(value)
    if date.tzinfo is None:
        raise XUIError("Дата подписки без часового пояса.")
    return int(date.timestamp() * 1000)


def reality_link(inbound: dict, client_id: str, host: str, port: int | None = None) -> str:
    """Берём публичные параметры именно выбранного inbound; privateKey никогда не выдаём."""
    if inbound.get("protocol") != "vless" or inbound.get("enable") is False:
        raise XUIError("Нужен включённый VLESS inbound.")
    inbound_settings = json_object(inbound.get("settings") or {})
    if inbound_settings.get("decryption") not in (None, "", "none"):
        raise XUIError("VLESS encryption в этом inbound не поддерживается.")
    stream = json_object(inbound.get("streamSettings"))
    if stream.get("security") != "reality" or stream.get("network") not in {"tcp", "raw"}:
        raise XUIError("Поддерживается VLESS + REALITY TCP/RAW.")
    reality = json_object(stream.get("realitySettings"))
    client = json_object(reality.get("settings") or {})
    public_key = client.get("publicKey") or reality.get("publicKey")
    names = reality.get("serverNames")
    short_ids = reality.get("shortIds")
    if not isinstance(public_key, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}=?", public_key):
        raise XUIError("В inbound отсутствует корректный публичный ключ REALITY.")
    if not isinstance(names, list) or not names or not isinstance(names[0], str) or not names[0] or any(ch.isspace() for ch in names[0]):
        raise XUIError("В inbound не задан корректный SNI (без пробелов).")
    if not isinstance(short_ids, list) or not short_ids or not isinstance(short_ids[0], str) or not re.fullmatch(r"(?:[a-fA-F0-9]{2}){0,8}", short_ids[0]):
        raise XUIError("В inbound нет корректного Short ID.")
    try:
        port = int(port or inbound["port"])
    except (KeyError, ValueError, TypeError):
        raise XUIError("В inbound не указан порт.") from None
    if not 1 <= port <= 65535:
        raise XUIError("Некорректный порт inbound.")
    # Xray share links accept type=tcp for raw TCP as well.
    address = host if ":" not in host or host.startswith("[") else f"[{host}]"
    params = {
        "type": "tcp", "encryption": "none", "security": "reality",
        "flow": "xtls-rprx-vision", "pbk": public_key,
        "fp": client.get("fingerprint") or reality.get("fingerprint") or "chrome",
        "sni": names[0], "sid": short_ids[0], "spx": client.get("spiderX") or "/",
    }
    return f"vless://{client_id}@{address}:{port}?{urlencode(params)}#NordKey"


class XUIClient:
    def __init__(self, config: XUIConfig):
        config.validate()
        self.config = config
        self.session: aiohttp.ClientSession | None = None
        self._logged_in = False
        self._api_lock = asyncio.Lock()

    async def open(self) -> None:
        if self.session is None or self.session.closed:
            headers = {"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"}
            if self.config.api_mode == "modern":
                headers["Authorization"] = f"Bearer {self.config.token}"
            self.session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=12),
                headers=headers,
                cookie_jar=aiohttp.CookieJar(unsafe=True),
                trust_env=False,
            )
            self._logged_in = False

    async def close(self) -> None:
        if self.session is not None:
            await self.session.close()
        self._logged_in = False

    async def _raw(self, method: str, path: str, **kwargs) -> tuple[int, dict]:
        await self.open()
        assert self.session is not None
        try:
            async with self.session.request(
                method, self.config.panel_url + path, allow_redirects=False, **kwargs
            ) as response:
                if response.status in {301, 302, 303, 307, 308, 401, 403, 404}:
                    return response.status, {}
                if response.status >= 400:
                    raise XUIError(f"3X-UI вернул HTTP {response.status}.")
                return response.status, json_object(await response.json(content_type=None))
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            raise XUIError("Нет корректного ответа от 3X-UI.") from None

    async def _login(self) -> None:
        status, result = await self._raw("POST", "/login", data={
            "username": self.config.username, "password": self.config.password,
        })
        if status != 200 or result.get("success") is not True:
            raise XUIError("Не удалось авторизоваться в 3X-UI.")
        self._logged_in = True

    async def request(self, method: str, path: str, **kwargs):
        # Одна сессия; повторяем только явно отклонённую авторизацию,
        # но не мутации после сетевого таймаута.
        async with self._api_lock:
            if self.config.api_mode == "legacy" and not self._logged_in:
                await self._login()
            status, result = await self._raw(method, path, **kwargs)
            if self.config.api_mode == "legacy" and status in {302, 303, 401, 403}:
                await self._login()
                status, result = await self._raw(method, path, **kwargs)
            if status != 200 or result.get("success") is not True:
                raise XUIError("3X-UI отклонил API-запрос. Проверь режим, доступ и inbound.")
            return result.get("obj")

    async def inbound(self, inbound_id: int) -> dict:
        return json_object(await self.request("GET", f"/panel/api/inbounds/get/{inbound_id}"))

    async def find_client(self, inbound_id: int, email: str, inbound: dict | None = None) -> dict | None:
        if self.config.api_mode == "modern":
            # list позволяет однозначно различить отсутствие клиента и ошибку API.
            rows = await self.request("GET", "/panel/api/clients/list")
            if not isinstance(rows, list):
                raise XUIError("Неверный список клиентов 3X-UI.")
            for row in rows:
                if row.get("email") == email:
                    if row.get("inboundIds") != [inbound_id]:
                        raise XUIError("Клиент связан с неожиданным inbound.")
                    return row
            return None
        settings = json_object((inbound or await self.inbound(inbound_id)).get("settings"))
        clients = settings.get("clients")
        if not isinstance(clients, list):
            raise XUIError("В inbound отсутствует список клиентов.")
        return next((row for row in clients if row.get("email") == email), None)

    @staticmethod
    def verify_identity(existing: dict, client_id: str) -> None:
        remote_id = existing.get("uuid") or existing.get("id")
        if remote_id != client_id:
            raise XUIError("UUID клиента в панели не совпадает с NordKey.")

    async def upsert(self, inbound_id: int, identity: dict, subscription: dict) -> str:
        inbound = await self.inbound(inbound_id)
        code = subscription["tariff_code"]
        link = reality_link(inbound, identity["client_id"], self.config.public_host, self.config.public_ports.get(code))
        existing = await self.find_client(inbound_id, identity["email"], inbound)
        client = {
            "id": identity["client_id"], "email": identity["email"],
            "flow": "xtls-rprx-vision", "enable": True,
            "expiryTime": expiry_ms(subscription["expires_at"]),
            "totalGB": subscription.get("traffic_limit_bytes") or 0,
            "limitIp": subscription["device_limit"],
            "tgId": int(identity["telegram_id"]) if self.config.api_mode == "modern" else str(identity["telegram_id"]),
            "subId": identity["client_id"].replace("-", "")[:16],
            "reset": 0,
        }
        if existing is not None:
            self.verify_identity(existing, identity["client_id"])
            # Update only when desired fields actually changed.
            if all(existing.get(k) == client[k] for k in ("enable", "expiryTime", "totalGB", "limitIp", "flow")):
                return link
        if self.config.api_mode == "modern":
            if existing is None:
                await self.request("POST", "/panel/api/clients/add", json={"client": client, "inboundIds": [inbound_id]})
            else:
                await self.request("POST", f"/panel/api/clients/update/{quote(identity['email'], safe='')}", json=client)
        else:
            # 2.x принимает JSON-строку settings внутри JSON объекта.
            if existing:
                client = {**existing, **client}
            payload = {"id": inbound_id, "settings": json.dumps({"clients": [client]})}
            path = "/panel/api/inbounds/addClient" if existing is None else f"/panel/api/inbounds/updateClient/{identity['client_id']}"
            await self.request("POST", path, json=payload)
        confirmed = await self.find_client(inbound_id, identity["email"])
        if confirmed is None:
            raise XUIError("Панель не подтвердила создание клиента.")
        self.verify_identity(confirmed, identity["client_id"])
        if not all(confirmed.get(k) == client[k] for k in ("enable", "expiryTime", "totalGB", "limitIp")):
            raise XUIError("Панель не подтвердила срок или лимиты клиента.")
        return link

    async def disable(self, identity: dict) -> None:
        inbound_id = identity["inbound_id"]
        existing = await self.find_client(inbound_id, identity["email"])
        if existing is None:
            return
        self.verify_identity(existing, identity["client_id"])
        if existing.get("enable") is False:
            return
        if self.config.api_mode == "modern":
            await self.request("POST", f"/panel/api/clients/update/{quote(identity['email'], safe='')}", json={"enable": False})
        else:
            await self.request("POST", f"/panel/api/inbounds/updateClient/{identity['client_id']}", json={
                "id": inbound_id, "settings": json.dumps({"clients": [{**existing, "enable": False}]})
            })
        confirmed = await self.find_client(inbound_id, identity["email"])
        if confirmed is not None and confirmed.get("enable") is not False:
            raise XUIError("Панель не подтвердила отключение клиента.")

    async def traffic(self, email: str) -> int | None:
        base = "/panel/api/clients/traffic" if self.config.api_mode == "modern" else "/panel/api/inbounds/getClientTraffics"
        result = await self.request("GET", f"{base}/{quote(email, safe='')}")
        if not isinstance(result, dict):
            return None
        up, down = result.get("up"), result.get("down")
        if isinstance(up, int) and isinstance(down, int) and up >= 0 and down >= 0:
            return up + down
        return None
