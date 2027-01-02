"""Nexus Mods v1 客户端（只读）。

鉴权：请求头 ``apikey`` + ``Application-Name`` / ``Application-Version``。
API Key 由用户在设置页填写，客户端只接收传入的值，禁止内置任何 Key。
"""

from __future__ import annotations

import asyncio

import httpx

from src.services.nexus.constants import BASE, DEFAULT_USER_AGENT_TEMPLATE
from src.services.nexus.models import NexusGame
from src.utils.constants import APP_VERSION
from src.utils.i18n import t as tr


class NexusApiError(RuntimeError):
    """Nexus 接口返回错误或未配置 Key。"""


class _NexusHttpBase:
    """v1 与 GraphQL 共用的 HTTP 底座：鉴权头、并发信号量与状态码错误映射。"""

    def __init__(
        self,
        api_key: str,
        *,
        proxy: str | None = None,
        user_agent: str | None = None,
        version: str = APP_VERSION,
        max_concurrency: int = 4,
        content_type: str | None = None,
    ) -> None:
        if not (api_key or "").strip():
            raise NexusApiError(tr("尚未配置 Nexus Mods API Key，请先在设置中填写。"))
        self._api_key = api_key.strip()
        headers = {
            "User-Agent": user_agent or DEFAULT_USER_AGENT_TEMPLATE.format(ver=version),
            "Accept": "application/json",
            "apikey": self._api_key,
            "Application-Name": "d3dxSkinManagePlus",
            "Application-Version": str(version),
        }
        if content_type:
            headers["Content-Type"] = content_type
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(connect=6, read=30, write=30, pool=30),
            headers=headers,
            proxy=proxy,
            follow_redirects=True,
        )
        self._sem = asyncio.Semaphore(max(1, max_concurrency))

    async def aclose(self) -> None:
        await self._client.aclose()

    @staticmethod
    def _raise_for_status(resp: httpx.Response) -> None:
        """把非 2xx 状态码统一转为友好的 NexusApiError。"""
        if resp.status_code == 401:
            raise NexusApiError(tr("Nexus Mods API Key 无效，请在设置中重新填写。"))
        if resp.status_code == 403:
            raise NexusApiError(tr("Nexus Mods 拒绝了本次请求（403），请确认 API Key 与账号状态。"))
        if resp.status_code >= 400:
            raise NexusApiError(tr("Nexus Mods 接口返回 {code}，请稍后重试。", code=resp.status_code))


class NexusClient(_NexusHttpBase):
    """封装 Nexus Mods 只读查询：验证 Key、游戏匹配、列表、详情与文件。"""

    def __init__(
        self,
        api_key: str,
        *,
        proxy: str | None = None,
        user_agent: str | None = None,
        version: str = APP_VERSION,
        max_concurrency: int = 4,
    ) -> None:
        super().__init__(
            api_key,
            proxy=proxy,
            user_agent=user_agent,
            version=version,
            max_concurrency=max_concurrency,
        )
        self._games_cache: list[dict] | None = None

    async def _get(self, path: str) -> object:
        async with self._sem:
            try:
                resp = await self._client.get(f"{BASE}{path}")
            except httpx.HTTPError as exc:
                raise NexusApiError(tr("连接 Nexus Mods 失败，请检查网络与代理后重试。")) from exc
        self._raise_for_status(resp)
        try:
            return resp.json()
        except ValueError as exc:
            raise NexusApiError(tr("Nexus Mods 返回了无法解析的数据。")) from exc

    async def validate(self) -> dict:
        """验证 Key，返回 ``/v1/users/validate.json`` 的原始用户信息。"""
        data = await self._get("/users/validate.json")
        if not isinstance(data, dict):
            raise NexusApiError(tr("Nexus Mods 验证返回格式异常。"))
        return data

    async def list_games_raw(self) -> list[dict]:
        """返回全部游戏的原始记录（进程内缓存，避免重复拉取 6000+ 条）。"""
        if self._games_cache is not None:
            return self._games_cache
        data = await self._get("/games.json")
        if not isinstance(data, list):
            raise NexusApiError(tr("Nexus Mods 游戏列表格式异常。"))
        self._games_cache = data
        return data

    async def list_games(self) -> list[NexusGame]:
        return [NexusGame.from_api(g) for g in await self.list_games_raw()]

    async def get_game(self, domain_name: str) -> NexusGame:
        data = await self._get(f"/games/{domain_name}.json")
        if not isinstance(data, dict):
            raise NexusApiError(tr("Nexus Mods 游戏详情格式异常。"))
        return NexusGame.from_api(data)
