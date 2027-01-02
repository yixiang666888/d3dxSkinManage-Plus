"""Nexus Mods GraphQL v2 客户端（只读）。

v1 REST 列表接口固定返回前 10 条且不支持搜索/筛选；v2 ``mods`` 查询支持
``offset``/``count`` 分页、``nameStemmed`` 搜索与结构化过滤，详情与文件
分别由 ``mod`` / ``modFiles`` 查询提供。

鉴权：与 v1 一致使用请求头 ``apikey`` + ``Application-Name`` /
``Application-Version``；Key 只接收传入的值，禁止内置。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import httpx

from src.services.nexus.client import NexusApiError, _NexusHttpBase
from src.services.nexus.models import NexusModFile, NexusModProfile, NexusModRecord
from src.utils.constants import APP_VERSION
from src.utils.i18n import t as tr
from src.utils.logger import logger

GRAPHQL_URL = "https://api.nexusmods.com/v2/graphql"

_MODS_QUERY = """
query mods($filter: ModsFilter, $sort: [ModsSort!], $offset: Int, $count: Int) {
  mods(filter: $filter, sort: $sort, offset: $offset, count: $count) {
    nodes {
      id modId uid name author pictureUrl thumbnailUrl thumbnailLargeUrl
      downloads endorsements adult createdAt updatedAt gameId version
      summary description status category
    }
    nodesCount totalCount
  }
}
"""

_MOD_QUERY = """
query mod($modId: ID!, $gameId: ID!) {
  mod(modId: $modId, gameId: $gameId) {
    id modId uid name author pictureUrl thumbnailUrl thumbnailLargeUrl
    downloads endorsements adult createdAt updatedAt version
    summary description status gameId category
  }
}
"""

_MOD_FILES_QUERY = """
query modFiles($modId: ID!, $gameId: ID!) {
  modFiles(modId: $modId, gameId: $gameId) {
    fileId modId name version description sizeInBytes date
    count totalDownloads uniqueDownloads primary categoryId uid sqid uri
  }
}
"""

# 页面排序键 -> (GraphQL 排序字段, 方向)。名称升序更符合浏览习惯。
_SORT_MAP: dict[str, tuple[str, str]] = {
    "createdAt": ("createdAt", "DESC"),
    "updatedAt": ("updatedAt", "DESC"),
    "downloads": ("downloads", "DESC"),
    "endorsements": ("endorsements", "DESC"),
    "name": ("name", "ASC"),
    "random": ("random", "DESC"),
    "relevance": ("relevance", "DESC"),
}


def _to_int(value: Any, default: int = 0) -> int:
    try:
        return int(value) if value is not None else default
    except (TypeError, ValueError):
        return default


def _to_str(value: Any, default: str = "") -> str:
    return str(value) if value is not None else default


def _parse_iso_ts(value: Any) -> int:
    """把 GraphQL 的 ISO 8601 时间（``...Z``）转为 Unix 秒；解析失败返回 0。"""
    if not value:
        return 0
    text = str(value).strip()
    try:
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
    except ValueError:
        return 0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


def _node_to_record(node: dict, domain_name: str) -> NexusModRecord:
    """把 ``mods`` / ``mod`` 返回的节点转成列表记录模型。"""
    return NexusModRecord(
        mod_id=_to_int(node.get("modId")),
        uid=_to_int(node.get("uid")),
        name=_to_str(node.get("name")),
        author=_to_str(node.get("author")),
        version=_to_str(node.get("version")),
        category_id=0,
        contains_adult_content=bool(node.get("adult")),
        mod_downloads=_to_int(node.get("downloads")),
        endorsement_count=_to_int(node.get("endorsements")),
        picture_url=_to_str(node.get("pictureUrl")) or _to_str(node.get("thumbnailUrl")),
        summary=_to_str(node.get("summary")),
        description=_to_str(node.get("description")),
        domain_name=domain_name,
        game_id=_to_int(node.get("gameId")),
        created_timestamp=_parse_iso_ts(node.get("createdAt")),
        updated_timestamp=_parse_iso_ts(node.get("updatedAt")),
        category_name=_to_str(node.get("category")),
    )


def _file_to_model(payload: dict) -> NexusModFile:
    """把 ``modFiles`` 的文件节点转成文件模型。"""
    return NexusModFile(
        file_id=_to_int(payload.get("fileId")),
        name=_to_str(payload.get("name")),
        version=_to_str(payload.get("version")),
        category_name="",
        is_primary=bool(_to_int(payload.get("primary"))),
        size_in_bytes=_to_int(payload.get("sizeInBytes")),
        file_name=_to_str(payload.get("uri")),
        uploaded_timestamp=_to_int(payload.get("date")),
        uploaded_time="",
        mod_version=_to_str(payload.get("version")),
        description=_to_str(payload.get("description")),
    )


class NexusGraphQLClient(_NexusHttpBase):
    """封装 Nexus GraphQL v2 只读查询：分页列表、搜索、详情与文件。"""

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
            content_type="application/json",
        )

    async def _post(self, query: str, variables: dict) -> dict:
        """执行一次 GraphQL 请求，返回 ``data``；错误统一转为 NexusApiError。"""
        async with self._sem:
            try:
                resp = await self._client.post(GRAPHQL_URL, json={"query": query, "variables": variables})
            except httpx.HTTPError as exc:
                raise NexusApiError(tr("连接 Nexus Mods 失败，请检查网络与代理后重试。")) from exc
        self._raise_for_status(resp)
        try:
            payload = resp.json()
        except ValueError as exc:
            raise NexusApiError(tr("Nexus Mods 返回了无法解析的数据。")) from exc
        errors = payload.get("errors")
        if errors:
            first = errors[0] if isinstance(errors, list) and errors else {}
            message = str(first.get("message", "")) if isinstance(first, dict) else ""
            raise NexusApiError(tr("Nexus Mods 查询失败：{msg}", msg=message or "未知错误"))
        data = payload.get("data")
        if not isinstance(data, dict):
            raise NexusApiError(tr("Nexus Mods 返回了无法解析的数据。"))
        return data

    async def list_mods(
        self,
        domain_name: str,
        *,
        query: str = "",
        sort: str = "createdAt",
        offset: int = 0,
        count: int = 40,
        category: str = "",
    ) -> tuple[list[NexusModRecord], int]:
        """按游戏分页拉取 Mod 列表，返回 ``(记录, 总条数)``。

        有关键词时用 ``nameStemmed`` 分词搜索并按相关性排序；否则按
        ``sort`` 指定的字段排序（见 ``_SORT_MAP``）。``category`` 非空时
        用 ``categoryName`` 精确过滤（分类名来自 v1 游戏详情的分类列表）。
        """
        filter_value: dict[str, Any] = {
            "gameDomainName": [{"value": domain_name, "op": "EQUALS"}],
        }
        if category:
            filter_value["categoryName"] = [{"value": category, "op": "EQUALS"}]
        if query:
            filter_value["nameStemmed"] = [{"value": query, "op": "MATCHES"}]
            sort_key = "relevance"
        else:
            sort_key = sort if sort in _SORT_MAP else "createdAt"
        field, direction = _SORT_MAP[sort_key]
        data = await self._post(
            _MODS_QUERY,
            {
                "filter": filter_value,
                "sort": [{field: {"direction": direction}}],
                "offset": max(0, offset),
                "count": max(1, count),
            },
        )
        page = data.get("mods") or {}
        nodes = page.get("nodes") or []
        records = [
            _node_to_record(node, domain_name) for node in nodes if isinstance(node, dict)
        ]
        return records, _to_int(page.get("totalCount"), default=len(records))

    async def list_files(self, domain_name: str, mod_id: int, game_id: int) -> list[NexusModFile]:
        """拉取 Mod 的文件列表，按上传时间降序排列，最新文件排在最前面。"""
        data = await self._post(
            _MOD_FILES_QUERY, {"modId": str(mod_id), "gameId": str(game_id)}
        )
        files = data.get("modFiles") or []
        parsed = [_file_to_model(f) for f in files if isinstance(f, dict)]
        # GraphQL 不保证返回顺序；按 date（Unix 秒）降序，时间相同保持服务端原序。
        return sorted(parsed, key=lambda f: f.uploaded_timestamp, reverse=True)

    async def get_profile(self, domain_name: str, mod_id: int, game_id: int) -> NexusModProfile:
        """详情 + 文件列表合并，供只读详情页一次性使用。"""
        data = await self._post(_MOD_QUERY, {"modId": str(mod_id), "gameId": str(game_id)})
        node = data.get("mod")
        if not isinstance(node, dict):
            raise NexusApiError(tr("Nexus Mods Mod 详情格式异常。"))
        base = _node_to_record(node, domain_name)
        try:
            files = await self.list_files(domain_name, mod_id, game_id)
        except NexusApiError:
            logger.warning("Nexus 文件列表获取失败：domain=%s mod=%s", domain_name, mod_id)
            files = []
        return NexusModProfile(**base.__dict__, files=files)
