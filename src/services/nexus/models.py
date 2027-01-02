"""Nexus Mods 接口数据模型（只读浏览）。"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from html import unescape as _html_unescape
from typing import Self


def _i(payload: dict, key: str, default: int = 0) -> int:
    v = payload.get(key)
    try:
        return int(v) if v is not None else default
    except (TypeError, ValueError):
        return default


def _s(payload: dict, key: str, default: str = "") -> str:
    v = payload.get(key)
    return str(v) if v is not None else default


def bbcode_to_text(text: str) -> str:
    """将 Nexus 的 BBCode/HTML 混排正文转为纯文本，供详情页显示。"""
    if not text:
        return ""
    s = re.sub(r"(?i)<br\s*/?>", "\n", text)
    s = re.sub(r"(?i)</(p|div|li|ul|ol|tr|h[1-6]|blockquote)>", "\n", s)
    # 全部 BBCode 开标签（[b]、[center]、[left]、[url=...] 等）只保留正文。
    s = re.sub(r"(?i)\[[a-z]+(?:=[^\]]*)?\]", "", s)
    s = re.sub(r"(?i)\[/[a-z]+]", "", s)
    s = re.sub(r"<[^>]+>", "", s)
    s = _html_unescape(s).replace("\xa0", " ")
    s = re.sub(r"[ \t\r\f\v]+", " ", s)
    return re.sub(r"\n{3,}", "\n\n", s).strip()


@dataclass(frozen=True)
class NexusCategory:
    category_id: int
    name: str
    parent_category: bool | int

    @classmethod
    def from_api(cls, payload: dict) -> Self:
        return cls(
            category_id=_i(payload, "category_id"),
            name=_s(payload, "name"),
            parent_category=payload.get("parent_category", False),
        )


@dataclass(frozen=True)
class NexusGame:
    id: int
    name: str
    domain_name: str
    mods: int
    file_count: int
    downloads: int
    categories: list[NexusCategory] = field(default_factory=list)

    @classmethod
    def from_api(cls, payload: dict) -> Self:
        return cls(
            id=_i(payload, "id"),
            name=_s(payload, "name"),
            domain_name=_s(payload, "domain_name"),
            mods=_i(payload, "mods"),
            file_count=_i(payload, "file_count"),
            downloads=_i(payload, "downloads"),
            categories=[NexusCategory.from_api(c) for c in (payload.get("categories") or []) if isinstance(c, dict)],
        )

    @property
    def page_url(self) -> str:
        return f"https://www.nexusmods.com/{self.domain_name}"


@dataclass(frozen=True)
class NexusModRecord:
    """列表卡片需要的 Mod 身份、作者、统计与成人标记。"""

    mod_id: int
    uid: int
    name: str
    author: str
    version: str
    category_id: int
    contains_adult_content: bool
    mod_downloads: int
    endorsement_count: int
    picture_url: str
    summary: str
    description: str
    domain_name: str
    game_id: int
    created_timestamp: int
    updated_timestamp: int
    # v2 ``Mod.category`` 返回的分类名（如 Gameplay）；v1 只有 category_id。
    category_name: str = ""

    @classmethod
    def from_api(cls, payload: dict) -> Self:
        return cls(
            mod_id=_i(payload, "mod_id"),
            uid=_i(payload, "uid"),
            name=_s(payload, "name"),
            author=_s(payload, "author"),
            version=_s(payload, "version"),
            category_id=_i(payload, "category_id"),
            contains_adult_content=bool(payload.get("contains_adult_content")),
            mod_downloads=_i(payload, "mod_downloads"),
            endorsement_count=_i(payload, "endorsement_count"),
            picture_url=_s(payload, "picture_url"),
            summary=_s(payload, "summary"),
            description=_s(payload, "description"),
            domain_name=_s(payload, "domain_name"),
            game_id=_i(payload, "game_id"),
            created_timestamp=_i(payload, "created_timestamp"),
            updated_timestamp=_i(payload, "updated_timestamp"),
            category_name=_s(payload, "category_name") or _s(payload, "category"),
        )

    @property
    def page_url(self) -> str:
        return f"https://www.nexusmods.com/{self.domain_name}/mods/{self.mod_id}"

    @property
    def description_text(self) -> str:
        return bbcode_to_text(self.description)


@dataclass(frozen=True)
class NexusModFile:
    file_id: int
    name: str
    version: str
    category_name: str
    is_primary: bool
    size_in_bytes: int
    file_name: str
    uploaded_timestamp: int
    uploaded_time: str
    mod_version: str
    description: str

    @classmethod
    def from_api(cls, payload: dict) -> Self:
        return cls(
            file_id=_i(payload, "file_id"),
            name=_s(payload, "name"),
            version=_s(payload, "version"),
            category_name=_s(payload, "category_name"),
            is_primary=bool(payload.get("is_primary")),
            size_in_bytes=_i(payload, "size_in_bytes") or _i(payload, "size"),
            file_name=_s(payload, "file_name"),
            uploaded_timestamp=_i(payload, "uploaded_timestamp"),
            uploaded_time=_s(payload, "uploaded_time"),
            mod_version=_s(payload, "mod_version"),
            description=_s(payload, "description"),
        )


@dataclass(frozen=True)
class NexusModProfile(NexusModRecord):
    """详情页在列表记录基础上保存文件列表（文件由 GraphQL ``modFiles`` 单独获取）。"""

    files: list[NexusModFile] = field(default_factory=list)


@dataclass(frozen=True)
class NexusInstallMetadata:
    """记录本地安装文件对应的 Nexus 来源、版本、作者和最近检查时间。"""

    mod_id: int
    file_id: int
    game_id: int
    domain_name: str
    page_url: str
    version: str | None
    author: str
    last_checked_iso: str

    def to_dict(self) -> dict:
        """将安装来源和版本证据转换为可持久化的字段字典。"""
        return {
            "mod_id": self.mod_id,
            "file_id": self.file_id,
            "game_id": self.game_id,
            "domain_name": self.domain_name,
            "page_url": self.page_url,
            "version": self.version,
            "author": self.author,
            "last_checked_iso": self.last_checked_iso,
        }
