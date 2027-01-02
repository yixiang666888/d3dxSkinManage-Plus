"""把 Nexus Mods 详情适配为 GameBanana 详情模型。

Nexus 只读浏览复用 ``GbModDetailView``（图片、标签页、文件行、滑出动画
均为 GB 原生实现），因此在边界处把 Nexus 模型转成 GB 模型，而不是复刻
一套详情 UI。Nexus 文件没有可下载 URL，``download_url`` 留空，调用方
收到 ``file_download_requested`` 时应跳转网页（只读）。
"""

from __future__ import annotations

import html
import re

from src.services.gamebanana.models import GbAuthor, GbModFile, GbModel, GbModProfile, GbModRecord
from src.services.nexus.models import NexusModFile, NexusModProfile, NexusModRecord, bbcode_to_text


_IMG_TAG_RE = re.compile(r"(?i)\[img\]\s*(https?://[^\]\s]+)\s*\[/img\]")


def extract_description_images(text: str) -> list[str]:
    """按出现顺序提取描述里 ``[img]URL[/img]`` 的图片地址并去重。"""
    seen: set[str] = set()
    urls: list[str] = []
    for url in _IMG_TAG_RE.findall(text or ""):
        if url not in seen:
            seen.add(url)
            urls.append(url)
    return urls


def bbcode_to_html(text: str) -> str:
    """把 Nexus 的 BBCode/HTML 混排正文转为可直接渲染的 HTML。"""
    if not text:
        return ""
    s = text
    # Nexus 描述常混排 HTML：必须先处理结构性标签，再转义。先转义会把
    # <br/> 变成字面量 &lt;br/&gt;，后面的正则再也匹配不到，详情页就会
    # 直接显示 “<br/>” 字样。
    s = re.sub(r"(?i)<br\s*/?>", "\n", s)
    # 块级收尾标签 → 换行；块级开启标签直接去掉，段落分隔靠收尾换行。
    s = re.sub(r"(?i)</(?:p|div|ul|ol|li|tr|h[1-6]|blockquote)[^>]*>", "\n", s)
    s = re.sub(r"(?i)<(?:p|div|ul|ol|li|h[1-6]|blockquote)[^>]*>", "", s)
    # 行内 HTML 转成 BBCode，复用下面的 BBCode 转换；其余标签（含 <script>）
    # 留给转义处理，避免注入。
    s = re.sub(r"(?i)<b[^>]*>", "[b]", s)
    s = re.sub(r"(?i)</b>", "[/b]", s)
    s = re.sub(r"(?i)<i[^>]*>", "[i]", s)
    s = re.sub(r"(?i)</i>", "[/i]", s)
    s = re.sub(r'(?i)<a\s+href="([^"]+)"[^>]*>', r"[url=\1]", s)
    s = re.sub(r"(?i)</a>", "[/url]", s)
    s = html.escape(s)
    # 描述里的 [img] 转为 <img>，由详情视图的 HTML 渲染器按需加载（与 GB 同款）。
    s = _IMG_TAG_RE.sub(lambda m: f'<img src="{m.group(1)}">', s)
    s = re.sub(r"(?i)\[b\]", "<b>", s)
    s = re.sub(r"(?i)\[/b\]", "</b>", s)
    s = re.sub(r"(?i)\[i\]", "<i>", s)
    s = re.sub(r"(?i)\[/i\]", "</i>", s)
    s = re.sub(r"(?i)\[size=[^\]]+\]", "", s)
    s = re.sub(r"(?i)\[/size\]", "", s)
    s = re.sub(r"(?i)\[url=([^\]]+)\](.*?)\[/url\]", r'<a href="\1">\2</a>', s)
    s = re.sub(r"(?i)\[url\](.*?)\[/url\]", r'<a href="\1">\1</a>', s)
    s = re.sub(r"(?i)\[br/?\]", "<br>", s)
    # 其余未被转换的 BBCode 开标签（[center]、[left]、[quote]、[table] 等
    # 对齐/容器标记）一律剥掉，只保留正文；收尾标签同样剥掉。
    s = re.sub(r"(?i)\[[a-z]+(?:=[^\]]*)?\]", "", s)
    s = re.sub(r"(?i)\[/[a-z]+]", "", s)
    s = s.replace("\n\n", "</p><p>").replace("\n", "<br>")
    return f"<p>{s}</p>"


def _author(record: NexusModRecord) -> GbAuthor:
    return GbAuthor(id=0, name=record.author or "", avatar_url="", profile_url="")


def nexus_record_to_gb(record: NexusModRecord) -> GbModRecord:
    """把 Nexus 列表记录转成详情视图加载占位用的 GB 记录。"""
    return GbModRecord(
        mod_id=record.mod_id,
        model=GbModel.MOD,
        name=record.name,
        submitter=_author(record),
        thumbnail_url=record.picture_url,
        page_url=record.page_url,
        view_count=0,
        like_count=0,
        download_count=record.mod_downloads,
        comment_count=0,
        is_nsfw=record.contains_adult_content,
        date_updated_ts=record.updated_timestamp,
    )


def _file_to_gb(f: NexusModFile) -> GbModFile:
    return GbModFile(
        file_id=f.file_id,
        file_name=f.file_name or f.name,
        description=f.description,
        download_url="",
        size_bytes=f.size_in_bytes,
        date_added_ts=f.uploaded_timestamp,
        md5_checksum="",
        av_result="",
        version=f.version,
        download_count=0,
    )


def nexus_profile_to_gb(profile: NexusModProfile) -> GbModProfile:
    """把 Nexus 详情转成 GB 详情模型，供 ``GbModDetailView`` 直接渲染。

    预览以主图打头，其后追加描述里 ``[img]`` 嵌的图片（官网图库大多就
    嵌在描述里），按出现顺序去重；无主图时只用描述图。
    """
    previews: list[str] = []
    if profile.picture_url:
        previews.append(profile.picture_url)
    for url in extract_description_images(profile.description):
        if url not in previews:
            previews.append(url)
    return GbModProfile(
        mod_id=profile.mod_id,
        model=GbModel.MOD,
        name=profile.name,
        submitter=_author(profile),
        thumbnail_url=profile.picture_url,
        page_url=profile.page_url,
        view_count=0,
        like_count=0,
        download_count=profile.mod_downloads,
        comment_count=0,
        is_nsfw=profile.contains_adult_content,
        date_updated_ts=profile.updated_timestamp,
        description_html=bbcode_to_html(profile.description) or bbcode_to_text(profile.summary),
        preview_images=previews,
        files=[_file_to_gb(f) for f in profile.files],
        category_id=profile.category_id,
        category_name=profile.category_name,
        super_category_id=0,
        super_category_name="",
        updates=[],
        has_updates=False,
        updates_count=0,
    )
