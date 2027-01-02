"""Nexus Mods 接入常量与游戏名称解析。"""

from __future__ import annotations

BASE = "https://api.nexusmods.com/v1"
# 申请个人 API Key 的地址（设置页提示用）。
API_KEY_URL = "https://www.nexusmods.com/settings/api-keys"

DEFAULT_USER_AGENT_TEMPLATE = "d3dxSkinManagePlus-Nexus/{ver}"


def nexus_override_key(name_en: str, local_game_id: str = "") -> str:
    """Nexus 游戏映射在 ``nexus_overrides`` 里的缓存键。

    有英文名时使用不区分大小写的英文名，否则使用本地游戏标识。
    """
    key = (name_en or "").strip().casefold()
    return key if key else (local_game_id or "")


def resolve_nexus_domain_by_name(
    name_en: str, local_game_id: str = "", overrides: dict | None = None
) -> str | None:
    """优先按英文名缓存解析 Nexus domain_name，未命中时返回 None。"""
    key = nexus_override_key(name_en, local_game_id)
    if key and overrides:
        value = overrides.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def pick_nexus_game_match(records: list[dict], name: str) -> str | None:
    """从 ``/v1/games.json`` 候选中选择明确匹配的 Nexus domain_name。

    优先名称完全匹配（不区分大小写）；其次接受唯一子串命中，多个候选返回 None。
    """
    if not records:
        return None
    target = (name or "").strip().casefold()
    if not target:
        return None
    for rec in records:
        if str(rec.get("name", "")).strip().casefold() == target and rec.get("domain_name"):
            return str(rec["domain_name"])
    hits = [
        str(rec["domain_name"])
        for rec in records
        if rec.get("domain_name")
        and target in str(rec.get("name", "")).strip().casefold()
    ]
    if len(hits) == 1:
        return hits[0]
    return None


def official_name_from_records(records: list[dict], domain_name: str) -> str:
    """从游戏列表中读取指定 domain_name 的官方名称，未找到时返回空字符串。"""
    for rec in records or []:
        if rec.get("domain_name") == domain_name:
            return str(rec.get("name", "")).strip()
    return ""
