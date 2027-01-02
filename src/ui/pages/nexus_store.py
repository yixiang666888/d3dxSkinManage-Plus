"""Nexus Mods 只读浏览页面。

通过 GraphQL v2 浏览：按本地游戏英文名匹配 Nexus 游戏（仍用 v1 游戏
列表做名称匹配），列表支持关键词搜索、排序与无限滚动分页，详情与文件
由 v2 ``mod`` / ``modFiles`` 查询提供。下载不在本阶段实现——Nexus API
下载链接仅对 Premium 账号开放，免费账号只能在网页下载。
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable

from PySide6.QtCore import QEvent, QPoint, QRect, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QActionGroup, QDesktopServices
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QStackedWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from src.core.config import Config
from src.core.game_config_store import GameConfigStore
from src.services.nexus.adapter import nexus_profile_to_gb, nexus_record_to_gb
from src.services.nexus.client import NexusApiError, NexusClient
from src.services.nexus.constants import (
    nexus_override_key,
    official_name_from_records,
    pick_nexus_game_match,
    resolve_nexus_domain_by_name,
)
from src.services.nexus.graphql_client import NexusGraphQLClient
from src.services.nexus.models import (
    NexusCategory,
    NexusInstallMetadata,
    NexusModProfile,
    NexusModRecord,
)
from src.ui import anim, icons, theme
from src.ui.async_worker import AsyncRunner, AsyncWorker
from src.ui.widgets.gb_adaptive_grid import GbAdaptiveGrid
from src.ui.widgets.gb_breadcrumb_bar import apply_chevron_style
from src.ui.widgets.gb_browse_view import _LoadingBar
from src.ui.widgets.gb_mod_card import GbModCard
from src.ui.widgets.gb_unknown_game_view import GbUnknownGameView
from src.ui.widgets.icon_combo import LeadingIconComboBox
from src.ui.widgets.spinner import LoadingIndicator
from src.utils.i18n import N_, t as tr
from src.utils.logger import logger


# Nexus 排序键与 v2 排序字段的映射（见 graphql_client._SORT_MAP）。
SORT_LABEL_TO_KEY = {
    N_("最新"): "createdAt",
    N_("最近更新"): "updatedAt",
    N_("下载最多"): "downloads",
    N_("推荐最多"): "endorsements",
    N_("名称"): "name",
    N_("随机"): "random",
}

NSFW_LABEL_TO_KEY = {
    N_("隐藏 NSFW"): "remove",
    N_("模糊 NSFW"): "blur",
    N_("显示 NSFW"): "show",
}

_VERSION_TOKEN_RE = re.compile(r"^v?\d+(?:\.\d+)+$", re.IGNORECASE)


def version_from_nexus_filename(path: str) -> str | None:
    """从 Nexus 网页下载文件名里取文件版本，取不到时返回 None。

    Nexus 下载名形如 ``Acheron v0.4.11 1030 v0.4.11 2026-08-17T05-22Z <hash>.zip``：
    Mod 标识（纯数字）之后的第一个版本形 token 就是文件版本；没有 Mod 标识
    时退回最后一个版本形 token（如 ``Acheron v0.4.11.zip``）。
    """
    name = str(path).replace("\\", "/").rsplit("/", 1)[-1]
    stem = name.rsplit(".", 1)[0] if "." in name else name
    tokens = stem.split()
    for index, token in enumerate(tokens):
        if token.isdigit() and index + 1 < len(tokens) and _VERSION_TOKEN_RE.match(tokens[index + 1]):
            return tokens[index + 1]
    for token in reversed(tokens):
        if _VERSION_TOKEN_RE.match(token):
            return token
    return None


class NexusFilterBar(QFrame):
    """Nexus 筛选栏：搜索、排序、成人内容策略与刷新（样式与 GB 筛选栏一致）。"""

    search_submitted = Signal(str)
    sort_changed = Signal(str)
    nsfw_policy_changed = Signal(str)
    refresh_requested = Signal()

    def __init__(self, parent=None) -> None:
        """创建搜索、排序、成人内容策略和刷新入口，并恢复已保存的筛选偏好。

        搜索输入采用三百毫秒防抖，回车可立即提交。
        """
        super().__init__(parent)
        self._config = Config()

        layout = QHBoxLayout(self)
        layout.setContentsMargins(8, 4, 8, 4)
        layout.setSpacing(8)

        self.search_box = QLineEdit()
        self.search_box.setPlaceholderText(tr("搜索 Mod…"))
        self.search_box.setClearButtonEnabled(True)
        self.search_box.textChanged.connect(self._on_search_changed)
        self.search_box.returnPressed.connect(self._on_search_return)
        layout.addWidget(self.search_box, 1)

        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(300)
        self._debounce.timeout.connect(self._emit_search)

        self.sort_combo = LeadingIconComboBox("actions/sort")
        self.sort_combo.setToolTip(tr("排序方式"))
        for label, key in SORT_LABEL_TO_KEY.items():
            self.sort_combo.addItem(tr(label), key)
        self.sort_combo.currentIndexChanged.connect(
            lambda index: self.sort_changed.emit(self.sort_combo.itemData(index) or "createdAt")
        )
        layout.addWidget(self.sort_combo)

        self.nsfw_combo = LeadingIconComboBox("status/visible")
        self.nsfw_combo.setToolTip(tr("显示：正常显示成人内容 Mod 预览\n隐藏：不显示成人内容 Mod\n模糊：模糊预览"))
        for label, policy in NSFW_LABEL_TO_KEY.items():
            self.nsfw_combo.addItem(tr(label), policy)
        self.nsfw_combo.currentIndexChanged.connect(
            lambda index: self.nsfw_policy_changed.emit(self.nsfw_combo.itemData(index) or "blur")
        )
        layout.addWidget(self.nsfw_combo)

        self.refresh_btn = QToolButton()
        icons.apply_icon(self.refresh_btn, "actions/refresh")
        self.refresh_btn.setIconSize(QSize(16, 16))
        self.refresh_btn.setToolTip(tr("刷新当前列表"))
        self.refresh_btn.clicked.connect(self.refresh_requested.emit)
        layout.addWidget(self.refresh_btn)

        self._restore_state()

    def _restore_state(self) -> None:
        """按配置恢复默认排序与成人内容策略，未知配置值退回首个选项。"""
        sort_key = self._config.get("nexus.default_sort", "createdAt")
        self.sort_combo.setCurrentIndex(max(0, self.sort_combo.findData(sort_key)))
        nsfw = self._config.get("nexus.nsfw_policy", "blur")
        self.nsfw_combo.setCurrentIndex(max(0, self.nsfw_combo.findData(nsfw)))

    def _on_search_changed(self, _text: str) -> None:
        """输入变化后重启防抖，停止输入三百毫秒后提交搜索。"""
        self._debounce.start()

    def _on_search_return(self) -> None:
        """回车立即提交当前搜索词并取消待触发的防抖。"""
        self._debounce.stop()
        self._emit_search()

    def _emit_search(self) -> None:
        self.search_submitted.emit(self.search_box.text().strip())


class NexusStorePage(QWidget):
    """Nexus Mods 只读浏览：游戏匹配、v2 搜索/排序/分页列表、详情与文件。"""

    source_changed = Signal(str)
    api_key_missing_requested = Signal()
    open_settings_requested = Signal()
    # 文件按钮选定本地文件后发出安装请求（payload dict），由主窗口送入导入流水线。
    nexus_install_requested = Signal(object)

    VIEW_GRID = 0
    VIEW_LOADING = 1
    VIEW_EMPTY = 2
    VIEW_UNKNOWN = 3
    # 详情与 GB 同款：右侧滑出浮层，不占堆叠页，网格始终保留在身后。
    DETAIL_WIDTH = 480
    DETAIL_MIN_WIDTH = 360
    PAGE_SIZE = 40

    def __init__(
        self,
        *,
        client: NexusClient | None = None,
        client_factory: Callable[[], NexusClient | None] | None = None,
        graphql_client: NexusGraphQLClient | None = None,
        graphql_client_factory: Callable[[], NexusGraphQLClient | None] | None = None,
        image_loader=None,
        local_game_id: str | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._config = Config()
        self._game_store = GameConfigStore()
        self._worker = AsyncWorker()
        self._runners: list[AsyncRunner] = []
        # 详情与网格复用 GB 的 GbModDetailView / GbAdaptiveGrid，图片走共享 ImageLoader；
        # 未传入时自建一个，避免与 GB 页重复占用同一缓存实例。
        if image_loader is None:
            from src.services.gamebanana.cache import ImageCache
            from src.services.gamebanana.image_loader import ImageLoader

            image_loader = ImageLoader(ImageCache(), parent=self)
        self._image_loader = image_loader
        # v1 客户端仅用于游戏列表名称匹配；浏览与详情走 v2 GraphQL。
        self._client = client
        self._client_key: str | None = None
        self._client_factory = client_factory or self._default_client_factory
        self._gql_client = graphql_client
        self._gql_client_key: str | None = None
        self._gql_client_factory = graphql_client_factory or self._default_gql_client_factory
        self._local_game_id: str | None = None
        self._domain_name: str | None = None
        self._game_name: str = ""
        self._search_query: str = ""
        self._category_name: str = ""
        self._categories: list[NexusCategory] = []
        self._sort: str = str(self._config.get("nexus.default_sort", "createdAt") or "createdAt")
        if self._sort not in SORT_LABEL_TO_KEY.values():
            self._sort = "createdAt"
        self._nsfw_policy: str = str(self._config.get("nexus.nsfw_policy", "blur") or "blur")
        self._offset: int = 0
        self._total_count: int = 0
        self._page_in_flight: bool = False
        self._all_records: list[NexusModRecord] = []  # 已加载的全部记录，供策略切换重渲染
        self._record_by_id: dict[int, NexusModRecord] = {}
        self._request_gen = 0
        self._pending_initial_game_id: str | None = local_game_id
        self._event_filter_installed = False
        self._built = False
        self._build_ui()
        self._built = True

    # 客户端管理

    def _default_client_factory(self) -> NexusClient | None:
        return self._make_default_client(NexusClient)

    def _default_gql_client_factory(self) -> NexusGraphQLClient | None:
        return self._make_default_client(NexusGraphQLClient)

    def _make_default_client(self, cls):
        """按当前配置 Key 与代理构造默认客户端；缺 Key 时返回 None。"""
        key = str(self._config.get("nexus.api_key", "") or "").strip()
        if not key:
            return None
        from src.utils.proxy import get_active_proxy_url

        return cls(key, proxy=get_active_proxy_url(self._config))

    def _current_key(self) -> str:
        return str(self._config.get("nexus.api_key", "") or "").strip()

    def _ensure_client(self) -> NexusClient | None:
        """按当前配置 Key 惰性创建 v1 客户端；Key 变化时重建，缺 Key 时返回 None。"""
        return self._ensure_client_impl("client")

    def _ensure_gql_client(self) -> NexusGraphQLClient | None:
        """按当前配置 Key 惰性创建 v2 客户端；Key 变化时重建，缺 Key 时返回 None。"""
        return self._ensure_client_impl("gql_client")

    def _ensure_client_impl(self, kind: str):
        """惰性创建指定客户端：Key 未变时复用，Key 变化时关闭旧客户端再重建。"""
        attr, key_attr, factory_attr = {
            "client": ("_client", "_client_key", "_client_factory"),
            "gql_client": ("_gql_client", "_gql_client_key", "_gql_client_factory"),
        }[kind]
        key = self._current_key()
        if not key:
            return None
        current = getattr(self, attr)
        if current is not None and getattr(self, key_attr) == key:
            return current
        setattr(self, attr, None)
        if current is not None:
            try:
                self._worker.submit(lambda c=current: c.aclose())
            except Exception:
                pass
        try:
            created = getattr(self, factory_attr)()
        except NexusApiError:
            created = None
        setattr(self, attr, created)
        if created is not None:
            setattr(self, key_attr, key)
        return created

    # 界面

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # 与 GB 浏览视图同序：筛选栏（搜索）在上，面包屑式页头在下。
        self.filter_bar = NexusFilterBar()
        self.filter_bar.search_submitted.connect(self._on_search)
        self.filter_bar.sort_changed.connect(self._on_sort_changed)
        self.filter_bar.nsfw_policy_changed.connect(self._on_nsfw_policy_changed)
        self.filter_bar.refresh_requested.connect(self._on_refresh)
        root.addWidget(self.filter_bar)

        header = QHBoxLayout()
        header.setContentsMargins(8, 4, 8, 4)
        header.setSpacing(4)
        self._source_btn = QToolButton()
        apply_chevron_style(self._source_btn)
        self._source_btn.setText("Nexus Mods")
        self._source_btn.setObjectName("crumbSource")
        src_menu = QMenu(self._source_btn)
        src_group = QActionGroup(src_menu)
        src_group.setExclusive(True)
        self._source_actions: dict[str, object] = {}
        for sid, label in (("gamebanana", "GameBanana"), ("nexus", "Nexus Mods")):
            act = src_menu.addAction(label)
            src_group.addAction(act)
            act.setCheckable(True)
            act.setChecked(sid == "nexus")
            self._source_actions[sid] = act
            act.triggered.connect(lambda _c=False, s=sid: self.source_changed.emit(s))
        self._source_btn.setMenu(src_menu)
        self._source_btn.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        header.addWidget(self._source_btn)
        sep = QLabel("/")
        sep.setStyleSheet(f"color:{theme.color('text.tertiary')}; padding:0 4px;")
        header.addWidget(sep)
        self._game_label = QLabel("—")
        header.addWidget(self._game_label)
        # 分类段：游戏名之后。分类来自 v1 游戏详情（Gameplay / Miscellaneous
        # 等根直属分类），取到后才显示；选定后按 categoryName 过滤列表。
        sep2 = QLabel("/")
        sep2.setStyleSheet(f"color:{theme.color('text.tertiary')}; padding:0 4px;")
        header.addWidget(sep2)
        self._category_btn = QToolButton()
        apply_chevron_style(self._category_btn)
        self._category_btn.setText(tr("全部"))
        self._category_btn.setObjectName("crumbCategory")
        self._category_btn.setVisible(False)
        self._category_menu = QMenu(self._category_btn)
        self._category_btn.setMenu(self._category_menu)
        self._category_btn.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        header.addWidget(self._category_btn)
        header.addStretch(1)
        root.addLayout(header)

        self._stack = QStackedWidget()
        # 浏览：与 GB 同款的虚拟卡片网格（无限滚动、卡片池、图片预取）。
        self.grid = GbAdaptiveGrid()
        self.grid.request_next_page.connect(self._fetch_next_page)
        self._loading_state = LoadingIndicator(tr("正在加载…"))
        self._empty = QWidget()
        empty_layout = QVBoxLayout(self._empty)
        self._empty_label = QLabel("")
        self._empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._empty_label.setWordWrap(True)
        empty_layout.addStretch(1)
        empty_layout.addWidget(self._empty_label)
        self._empty_action_btn = QPushButton(tr("前往设置配置 API Key"))
        self._empty_action_btn.clicked.connect(self.api_key_missing_requested.emit)
        empty_layout.addWidget(self._empty_action_btn, alignment=Qt.AlignmentFlag.AlignHCenter)
        empty_layout.addStretch(1)
        # 未收录提示复用 GB 的未收录视图（来源名改为 Nexus Mods），
        # 两个入口：打开游戏设置 / 到 Nexus Mods 手动搜索。
        self._unknown_view = GbUnknownGameView(source_name="Nexus Mods")
        self._unknown_view.open_settings_requested.connect(self.open_settings_requested.emit)
        self._unknown_view.manual_search_requested.connect(self._open_nexus_website)
        self._stack.addWidget(self.grid)
        self._stack.addWidget(self._loading_state)
        self._stack.addWidget(self._empty)
        self._stack.addWidget(self._unknown_view)
        self._stack.setCurrentIndex(self.VIEW_EMPTY)
        root.addWidget(self._stack, 1)

        # 分页加载条：与 GB 浏览视图同款，顶部滑入提示追加加载。
        self._loading_bar = _LoadingBar(self._stack)
        self.grid.loading_more_started.connect(self._on_loading_more_started)
        self.grid.loading_more_finished.connect(self._loading_bar.roll_up)

        # 详情直接复用 GB 的 GbModDetailView（图片/标签页/文件行/滑出动画
        # 均为 GB 原生实现），不进堆叠页：网格保持可见，详情从右侧滑出。
        from src.ui.widgets.gb_mod_detail_view import GbModDetailView

        self._detail_panel = GbModDetailView(
            image_loader=self._image_loader,
            open_button_text="在 Nexus Mods 中查看",
            connecting_text="正在连接 Nexus Mods…",
            parent=self,
        )
        self._detail_panel.hide()
        self._detail_panel.back_requested.connect(self._hide_detail_floating)
        # 文件按钮：弹出文件选择窗口，让用户挑选从 Nexus 网页下载的本地文件后导入。
        self._detail_panel.file_download_requested.connect(self._on_file_button_clicked)
        self._detail_panel.preview_clicked.connect(self._on_detail_preview_clicked)
        self._detail_width = self.DETAIL_WIDTH

    def set_source(self, source_id: str, label: str) -> None:
        """同步来源选择器显示（含菜单勾选状态），不发出 source_changed。"""
        self._source_btn.setText(label)
        for sid, act in getattr(self, "_source_actions", {}).items():
            act.setChecked(sid == source_id)

    def resizeEvent(self, event):
        """尺寸变化时把详情浮层贴回页面右缘，并同步分页加载条宽度。"""
        super().resizeEvent(event)
        self._reposition_detail_panel()
        try:
            self._loading_bar.set_width(self._stack.width())
        except RuntimeError:
            pass

    def _on_loading_more_started(self) -> None:
        """将分页加载条调整到内容区宽度并执行入场显示。"""
        self._loading_bar.set_width(self._stack.width())
        self._loading_bar.drop_in()

    def _reposition_detail_panel(self) -> None:
        """按页面尺寸将详情浮层定位在右侧，为网格至少保留 200 像素。"""
        page_w, page_h = self.width(), self.height()
        if page_w <= 0 or page_h <= 0:
            return
        max_w = max(self.DETAIL_MIN_WIDTH, page_w - 200)
        w = min(max(self.DETAIL_MIN_WIDTH, self._detail_width), max_w)
        self._detail_panel.setGeometry(max(0, page_w - w), 0, w, max(100, page_h))
        if self._detail_panel.isVisible():
            self._detail_panel.raise_()

    def _show_detail_floating(self) -> None:
        """从页面右缘滑入详情浮层（与 GB 详情同款的弹出过渡）。"""
        self._reposition_detail_panel()
        target = self._detail_panel.geometry()
        off_x = self.width()
        self._detail_panel.setGeometry(off_x, target.y(), target.width(), target.height())
        self._detail_panel.show()
        self._detail_panel.raise_()
        if anim.is_enabled():
            anim.animate_geometry(self._detail_panel, target)
            anim.fade_in(self._detail_panel)
        else:
            self._detail_panel.setGeometry(target)

    def _hide_detail_floating(self, *, immediate: bool = False) -> None:
        """收起详情浮层；页面可见且动画开启时滑出后再隐藏。"""
        if immediate or not self._detail_panel.isVisible() or not anim.is_enabled():
            self._detail_panel.hide()
            return
        off_x = self.width()
        geo = self._detail_panel.geometry()

        def _finish() -> None:
            try:
                self._detail_panel.hide()
            except RuntimeError:
                pass

        anim.animate_geometry(
            self._detail_panel,
            QRect(off_x, geo.y(), geo.width(), geo.height()),
            on_finished=_finish,
        )

    def prime_initial_game(self, local_game_id: str) -> None:
        if local_game_id and self._local_game_id is None:
            self._pending_initial_game_id = local_game_id

    def showEvent(self, event):
        super().showEvent(event)
        # 页面可见时监听外部点击，以便收起详情浮层（与 GB 商店页同款）；
        # 仅安装一次，避免重复 showEvent 时重复注册。
        if not self._event_filter_installed:
            try:
                QApplication.instance().installEventFilter(self)
                self._event_filter_installed = True
            except Exception:
                pass
        if self._pending_initial_game_id and self._local_game_id is None:
            pending = self._pending_initial_game_id
            self._pending_initial_game_id = None
            self.set_game(pending)

    def hideEvent(self, event):
        super().hideEvent(event)
        try:
            QApplication.instance().removeEventFilter(self)
            self._event_filter_installed = False
        except Exception:
            pass

    def eventFilter(self, obj, event):
        """处理点击详情浮层外部的鼠标事件。

        浮层不可见、点击浮层内部或 Mod 卡片时不处理；点击其他页面区域收起浮层。
        """
        try:
            if event.type() != QEvent.Type.MouseButtonPress or not self._detail_panel.isVisible():
                return super().eventFilter(obj, event)
            try:
                gpos = event.globalPosition().toPoint()
            except AttributeError:
                gpos = event.globalPos()
            # 独立窗口（灯箱、菜单、对话框）中的点击不属于页面外部点击。
            try:
                w_at = QApplication.widgetAt(gpos)
                if w_at is not None and w_at.window() is not self.window():
                    return super().eventFilter(obj, event)
            except Exception:
                pass
            # 浮层自身内部的点击。
            d_rect = QRect(self._detail_panel.mapToGlobal(QPoint(0, 0)), self._detail_panel.size())
            if d_rect.contains(gpos):
                return super().eventFilter(obj, event)
            # 卡片点击会切换详情内容，无需先隐藏浮层，以免闪烁。
            try:
                w = QApplication.widgetAt(gpos)
                while w is not None:
                    if w.objectName() == "gbModCard":
                        return super().eventFilter(obj, event)
                    w = w.parent() if hasattr(w, "parent") else None
            except Exception:
                pass
            self._hide_detail_floating()
        except Exception:
            pass
        return super().eventFilter(obj, event)

    def _make_runner(self) -> AsyncRunner:
        """创建共享运行器并登记，退场时从登记表移除。"""
        runner = AsyncRunner(self._worker, self)
        self._runners.append(runner)

        def _cleanup(*_args) -> None:
            try:
                self._runners.remove(runner)
            except ValueError:
                pass

        runner.retired.connect(_cleanup)
        runner.destroyed.connect(_cleanup)
        return runner

    def _cancel_inflight(self) -> None:
        """切换游戏/刷新时取消所有在途请求，释放客户端的并发名额。"""
        runners, self._runners = list(self._runners), []
        for runner in runners:
            try:
                runner.cancel()
            except Exception:
                pass

    def shutdown(self) -> None:
        """取消在途请求，等待客户端关闭后再停事件循环（与 GB 商店页同款）。"""
        self._cancel_inflight()
        for client in (self._client, self._gql_client):
            if client is not None:
                try:
                    fut = self._worker.submit(lambda c=client: c.aclose())
                    fut.result(timeout=2.0)
                except Exception:
                    pass
        self._worker.shutdown()

    # 数据加载

    def _game_name_en(self, local_game_id: str) -> str:
        """读取用于 Nexus 匹配的游戏英文名；不存在时返回空字符串。"""
        try:
            from src.core.game_service import GameService

            return GameService.instance().name_en_for(local_game_id)
        except Exception:
            return ""

    def _game_alias(self, local_game_id: str) -> str:
        """读取游戏别名：英文名匹配不到时用别名再搜一次；不存在时返回空字符串。"""
        try:
            from src.core.game_service import GameService

            return GameService.instance().alias_for(local_game_id)
        except Exception:
            return ""

    def set_game(self, local_game_id: str | None, force: bool = False) -> None:
        """切换本地游戏：优先用映射缓存，其次在线匹配 Nexus 游戏。"""
        if not local_game_id:
            self._local_game_id = None
            self._domain_name = None
            self._show_empty(tr("未选择游戏。"))
            return
        if local_game_id == self._local_game_id and self._domain_name and not force:
            return
        self._local_game_id = local_game_id
        self._request_gen += 1
        self._cancel_inflight()
        gen = self._request_gen
        # 匹配成功前先清空旧域与页头，避免残留上一个游戏的名称与列表状态。
        self._domain_name = None
        self._category_name = ""
        self._categories = []
        self._category_btn.setText(tr("全部"))
        self._category_btn.setVisible(False)
        name_en = self._game_name_en(local_game_id)
        self._game_label.setText(name_en or local_game_id)
        if not self._current_key():
            self._show_empty(
                tr("尚未配置 Nexus Mods API Key。\n请在设置 → 在线 Mod → Nexus Mods 中填写。")
            )
            return
        domain = resolve_nexus_domain_by_name(name_en, local_game_id, self._game_store.get_nexus_overrides())
        if domain:
            self._load_domain(domain, name_en or local_game_id, gen)
            return
        self._show_loading()
        client = self._ensure_client()
        if client is None:
            self._show_empty(tr("尚未配置 Nexus Mods API Key。"))
            return
        runner = self._make_runner()
        runner.finished.connect(lambda records, g=gen: self._on_games_loaded(records, g))
        runner.failed.connect(lambda msg, g=gen: self._on_load_failed(msg, g))
        runner.run(lambda: client.list_games_raw())

    def _on_games_loaded(self, records: list, gen: int) -> None:
        if gen != self._request_gen or not self._local_game_id:
            return
        name_en = self._game_name_en(self._local_game_id) or self._local_game_id
        domain = pick_nexus_game_match(records, name_en)
        if not domain:
            # 英文名未匹配到时用别名再查一次（本地列表已拉取，无需额外请求）。
            alias = self._game_alias(self._local_game_id)
            if alias and alias.casefold() != name_en.casefold():
                domain = pick_nexus_game_match(records, alias)
        if not domain:
            self._show_no_match(name_en)
            return
        key = nexus_override_key(name_en, self._local_game_id)
        overrides = self._game_store.get_nexus_overrides()
        if overrides.get(key) != domain:
            overrides[key] = domain
            self._game_store.set_nexus_overrides(overrides)
        self._load_domain(domain, official_name_from_records(records, domain) or name_en, gen)

    def _load_domain(self, domain: str, display_name: str, gen: int) -> None:
        if gen != self._request_gen:
            return  # 过期调用不赋值，避免短暂留下旧域。
        self._domain_name = domain
        self._game_name = display_name
        self._game_label.setText(display_name)
        # 切换游戏时分类回到“全部”，并重新拉取该游戏的分类列表。
        self._category_name = ""
        self._categories = []
        self._category_btn.setText(tr("全部"))
        self._category_btn.setVisible(False)
        # 先重置（会取消旧页面的在途请求），再拉分类，避免分类请求被误取消。
        self._reset_and_fetch()
        self._fetch_categories(domain)

    def _fetch_categories(self, domain: str) -> None:
        """用 v1 游戏详情拉取分类列表（GraphQL 的 categories 是另一套全局分类）。"""
        client = self._ensure_client()
        if client is None:
            return
        runner = self._make_runner()
        runner.finished.connect(
            lambda game, d=domain: self._on_categories_loaded(game, d)
        )
        # 分类取数失败不影响列表浏览：按钮保持隐藏即可。
        runner.failed.connect(lambda _msg: None)
        runner.run(lambda d=domain: client.get_game(d))

    @staticmethod
    def _top_level_categories(game) -> list[NexusCategory]:
        """只保留根分类（parent_category 为假）的直属子分类，如 Gameplay。"""
        categories = list(getattr(game, "categories", None) or [])
        root_ids = {c.category_id for c in categories if not c.parent_category}
        if not root_ids:
            return []
        return [c for c in categories if c.parent_category in root_ids]

    def _on_categories_loaded(self, game, domain: str) -> None:
        if self._domain_name != domain:
            return  # 已切换游戏，丢弃过期分类。
        top = self._top_level_categories(game)
        if not top:
            return
        self._categories = top
        self._rebuild_category_menu()
        self._category_btn.setVisible(True)

    def _rebuild_category_menu(self) -> None:
        """按已取到的分类重建下拉菜单：首项“全部”，其后为各分类。"""
        self._category_menu.clear()
        group = QActionGroup(self._category_menu)
        group.setExclusive(True)
        entries: list[tuple[str, str]] = [(tr("全部"), "")]
        entries.extend((c.name, c.name) for c in self._categories)
        for label, value in entries:
            act = self._category_menu.addAction(label)
            group.addAction(act)
            act.setCheckable(True)
            act.setChecked(value == self._category_name)
            act.triggered.connect(lambda _c=False, v=value: self._on_category_selected(v))

    def _on_category_selected(self, name: str) -> None:
        """选定分类后按 categoryName 重新拉取列表；与当前相同则不重复请求。"""
        if name == self._category_name:
            return
        self._category_name = name
        self._category_btn.setText(name or tr("全部"))
        if self._domain_name:
            self._reset_and_fetch()

    def _reset_and_fetch(self) -> None:
        """重置分页与缓存，按当前搜索/排序条件重新加载第一页。"""
        self._offset = 0
        self._total_count = 0
        self._all_records = []
        self._record_by_id = {}
        self._page_in_flight = False
        self._request_gen += 1
        self._cancel_inflight()
        self.grid.clear()
        self._show_loading()
        self._fetch_next_page()

    def _fetch_next_page(self) -> None:
        """固化当前搜索/排序条件后提交下一页请求，并登记网格加载状态。"""
        if not self._domain_name or self._page_in_flight:
            return
        client = self._ensure_gql_client()
        if client is None:
            self._show_empty(tr("尚未配置 Nexus Mods API Key。"))
            return
        self._page_in_flight = True
        domain = self._domain_name
        offset = self._offset
        query = self._search_query
        sort = self._sort
        category = self._category_name
        gen = self._request_gen
        runner = self._make_runner()
        runner.finished.connect(lambda result, g=gen: self._on_page_loaded(result, g))
        runner.failed.connect(lambda msg, g=gen: self._on_load_failed(msg, g))
        runner.run(
            lambda: client.list_mods(
                domain, query=query, sort=sort, offset=offset, count=self.PAGE_SIZE, category=category
            )
        )
        self.grid.mark_loading()

    def _on_page_loaded(self, result, gen: int) -> None:
        if gen != self._request_gen:
            return
        self._page_in_flight = False
        records, total_count = result
        first_page = self._offset == 0
        self._total_count = total_count
        self._all_records.extend(records)
        for record in records:
            self._record_by_id[int(record.mod_id)] = record
        self._offset += len(records)
        filtered = self._apply_nsfw([nexus_record_to_gb(r) for r in records])
        # 仅当服务端真的没有记录时显示空态；NSFW 过滤把首页全部隐藏时仍走网格，
        # 避免 total_count > 0 却误报「该列表暂无 Mod」。
        if first_page and not records:
            self._show_empty(
                tr("未找到匹配的 Mod，试试其他关键词。") if self._search_query else tr("该列表暂无 Mod。")
            )
            return
        self._show_grid()
        self.grid.set_items(
            filtered,
            has_more=self._offset < self._total_count,
            card_factory=self._make_card,
            card_binder=self._bind_card,
            image_prefetcher=self._prefetch_thumbnail,
            image_prefetch_canceller=self._cancel_thumbnail_prefetch,
            append=not first_page,
        )

    def _on_load_failed(self, message: str, gen: int) -> None:
        if gen != self._request_gen:
            return
        self._page_in_flight = False
        logger.warning("Nexus 加载失败: %s", message)
        if self.grid.count() == 0:
            self._show_empty(message)
        else:
            self.grid.stop_loading()

    def _on_search(self, query: str) -> None:
        """切换搜索关键词，重置分页与记录后加载第一页。"""
        if query == self._search_query and self._domain_name:
            return
        self._search_query = query
        if self._domain_name:
            self._reset_and_fetch()

    def _on_sort_changed(self, sort: str) -> None:
        """保存排序偏好，并在当前游戏上下文中重新加载列表。"""
        self._sort = sort
        self._config.set("nexus.default_sort", sort)
        if self._domain_name:
            self._reset_and_fetch()

    def _on_nsfw_policy_changed(self, policy: str) -> None:
        """保存成人内容显示策略，按已加载记录重新构建可见结果。"""
        if policy == self._nsfw_policy:
            return
        self._nsfw_policy = policy
        self._config.set("nexus.nsfw_policy", policy)
        self._rerender_from_cache()

    def _on_refresh(self) -> None:
        if self._domain_name:
            self._reset_and_fetch()

    def refresh(self) -> None:
        """重新加载当前域的第一页；尚未建立域时按强制方式重新匹配游戏。"""
        if self._domain_name:
            self._reset_and_fetch()
        elif self._local_game_id:
            self.set_game(self._local_game_id, force=True)

    def _rerender_from_cache(self) -> None:
        """按已加载记录和当前内容策略重建网格，保留分页状态。"""
        if not self._all_records:
            return
        filtered = self._apply_nsfw([nexus_record_to_gb(r) for r in self._all_records])
        if not filtered:
            self._show_empty(tr("该列表暂无 Mod。"))
            return
        self._show_grid()
        self.grid.set_items(
            filtered,
            has_more=self._offset < self._total_count,
            card_factory=self._make_card,
            card_binder=self._bind_card,
            image_prefetcher=self._prefetch_thumbnail,
            image_prefetch_canceller=self._cancel_thumbnail_prefetch,
            append=False,
        )

    def _apply_nsfw(self, records) -> list:
        """移除策略下过滤成人内容，其他策略保留条目并交给卡片控制预览。"""
        if self._nsfw_policy == "remove":
            return [r for r in records if not r.is_nsfw]
        return records

    # 渲染

    def _show_loading(self) -> None:
        self._hide_detail_floating(immediate=True)
        self._stack.setCurrentIndex(self.VIEW_LOADING)

    def _show_grid(self) -> None:
        """显示结果网格，仅在从其他状态页切入时执行淡入动画。"""
        already_grid = self._stack.currentWidget() is self.grid
        self._stack.setCurrentWidget(self.grid)
        if not already_grid:
            anim.fade_in(self.grid)

    def _show_empty(self, message: str) -> None:
        self._hide_detail_floating(immediate=True)
        self._stack.setCurrentIndex(self.VIEW_EMPTY)
        self._empty_label.setText(message)
        self._empty_action_btn.setVisible(not self._current_key())

    def _show_no_match(self, name: str) -> None:
        """切到「Nexus Mods 未收录」提示（复用 GB 的未收录视图）。"""
        self._hide_detail_floating(immediate=True)
        self._unknown_view.set_game_name(name)
        self._stack.setCurrentIndex(self.VIEW_UNKNOWN)

    def _open_nexus_website(self) -> None:
        """在默认浏览器打开 Nexus Mods 网站，供用户手动搜索该游戏。"""
        QDesktopServices.openUrl(QUrl("https://www.nexusmods.com"))

    def _make_card(self, rec) -> GbModCard:
        """按当前记录及页面状态创建卡片，供首屏、分页和虚拟滚动共用。"""
        card = GbModCard(
            rec,
            image_loader=self._image_loader,
            nsfw_policy=self._nsfw_policy,
            is_installed=False,
            download_count_pending=False,
            defer_image=True,  # 缓存命中立即显示，缺图由 grid 在滚动中分批加载。
        )
        card.clicked.connect(self._on_card_clicked)
        return card

    def _bind_card(self, card: GbModCard, rec) -> None:
        """复用控件时恢复当前记录和页面状态，不重复连接信号。"""
        card.set_record(
            rec,
            nsfw_policy=self._nsfw_policy,
            is_installed=False,
            download_count_pending=False,
            defer_image=True,
        )
        card.set_selected(False)

    def _prefetch_thumbnail(self, rec) -> bool:
        """按卡片尺寸预取裁剪缩略图，缺少地址或预取能力时跳过。"""
        prefetch = getattr(self._image_loader, "prefetch", None)
        if not rec.thumbnail_url or not callable(prefetch):
            return True
        return prefetch(
            rec.thumbnail_url, size=QSize(GbModCard.CARD_WIDTH, GbModCard.THUMBNAIL_HEIGHT), crop_to_size=True
        )

    def _cancel_thumbnail_prefetch(self, rec) -> None:
        """撤销对应卡片尺寸与裁剪方式的缩略图预取请求。"""
        cancel = getattr(self._image_loader, "cancel_prefetch", None)
        if rec.thumbnail_url and callable(cancel):
            cancel(rec.thumbnail_url, size=QSize(GbModCard.CARD_WIDTH, GbModCard.THUMBNAIL_HEIGHT), crop_to_size=True)

    def _on_card_clicked(self, gb_record) -> None:
        """按卡片记录找到对应的 Nexus 记录后打开详情浮层。"""
        record = self._record_by_id.get(int(gb_record.mod_id))
        if record is not None:
            self._show_detail(record)

    # 详情

    def _show_detail(self, record: NexusModRecord) -> None:
        if not self._domain_name:
            return
        # 保留网格在身后：先用 GB 详情视图的加载占位填充标题，取回详情后
        # 适配为 GB 模型并滑入浮层，与 GB 详情的体验保持一致。
        client = self._ensure_gql_client()
        if client is None:
            self._show_empty(tr("尚未配置 Nexus Mods API Key。"))
            return
        # 保留打开详情的 Nexus 记录，供文件按钮组装安装元数据时读取 game_id。
        self._detail_record = record
        self._detail_panel.show_loading_for(nexus_record_to_gb(record))
        domain, mod_id, game_id = self._domain_name, record.mod_id, record.game_id
        gen = self._request_gen
        runner = self._make_runner()
        runner.finished.connect(lambda profile, g=gen: self._render_detail(profile, g))
        runner.failed.connect(lambda msg, g=gen: self._on_load_failed(msg, g))
        runner.run(lambda: client.get_profile(domain, mod_id, game_id))

    def _render_detail(self, profile: NexusModProfile, gen: int) -> None:
        if gen != self._request_gen:
            return  # 切换游戏/刷新后丢弃过期详情，避免覆盖新页面。
        self._detail_panel.load_profile(nexus_profile_to_gb(profile))
        self._show_detail_floating()

    def _on_file_button_clicked(self, file) -> None:
        """文件按钮：弹出文件选择窗口，让用户挑选从 Nexus 网页下载的本地文件。

        选定后按 Mod 名称与文件名匹配安装目标目录（与 GB 安装同款），
        匹配不到时由对话框手动选择；再把导入请求交给宿主后台流水线，
        导入时自动填入 Mod 名称、作者、版本、来源链接与描述。
        """
        profile = getattr(self._detail_panel, "_profile", None)
        if profile is None:
            return
        path, _ = QFileDialog.getOpenFileName(
            self.window(),
            tr("选择从 Nexus Mods 网页下载的文件"),
            "",
            tr("压缩包 (*.zip *.7z *.rar *.tar *.gz *.bz2 *.xz *.zst);;所有文件 (*)"),
        )
        if not path:
            return
        from src.core.mod_manager import ModManager
        from src.services.gamebanana.install_resolver import InstallTargetResolver

        mm = ModManager()
        best, ranked = InstallTargetResolver().resolve(
            profile.name, file.file_name, mm.get_characters()
        )
        target_id = best.id if best is not None else None
        if target_id is None:
            from src.ui.widgets.gb_install_target_dialog import GbInstallTargetDialog

            dlg = GbInstallTargetDialog(profile.name, ranked, parent=self.window())
            try:
                accepted = dlg.exec() == dlg.DialogCode.Accepted
                target_id = dlg.selected_character_id() if accepted else None
            finally:
                dlg.deleteLater()
            if not accepted or not target_id:
                return
        from datetime import datetime

        from src.models.mod import AgeRating

        nexus_record = getattr(self, "_detail_record", None)
        # 本地文件来自 Nexus 网页下载：文件名里的版本比点选文件行在
        # modFiles 里的 version 更贴合实际下载内容（文件行可能滞后或点错）。
        meta = NexusInstallMetadata(
            mod_id=profile.mod_id,
            file_id=file.file_id,
            game_id=int(getattr(nexus_record, "game_id", 0) or 0),
            domain_name=self._domain_name or "",
            page_url=profile.page_url,
            version=version_from_nexus_filename(path) or file.version or getattr(profile, "version", None),
            author=profile.submitter.name,
            last_checked_iso=datetime.now().isoformat(),
        )
        payload = {
            "archive_path": str(path),
            "node_id": target_id,
            "display_name": profile.name or "",
            "display_label": profile.name or "",
            "profile": profile,
            "plan": {
                "source_name": file.file_name,
                # 详情有预览时不扫包（避免把贴图误当预览），导入后取首图补预览。
                "auto_preview": not bool(getattr(profile, "preview_images", None)),
                "nexus_metadata": meta.to_dict(),
                "force_age_rating": (AgeRating.X.value if getattr(profile, "is_nsfw", False) else ""),
                "description": str(getattr(profile, "description_text", "") or ""),
            },
        }
        self.nexus_install_requested.emit(payload)

    def apply_install_result(self, payload: dict, mod) -> None:
        """导入结束后用详情首图补预览，并刷新文件按钮状态。"""
        profile = (payload or {}).get("profile")
        if profile is None:
            return
        self._maybe_fetch_preview(mod, profile)
        try:
            self._detail_panel.refresh_file_buttons()
        except (AttributeError, RuntimeError):
            pass

    def _maybe_fetch_preview(self, mod, profile) -> None:
        """详情页有预览图时取第一张作为该 Mod 预览（异步取回，不阻塞）。"""
        try:
            if mod is None or getattr(mod, "preview_images", None):
                return
            urls = [u for u in (getattr(profile, "preview_images", None) or []) if u]
            if not urls:
                return
            runner = self._make_runner()
            runner.finished.connect(
                lambda path, mid=mod.mod_id: self._on_preview_ready(mid, path)
            )
            runner.failed.connect(lambda *_: None)
            runner.run(lambda u=urls[0]: self._fetch_image_file(u))
        except Exception as exc:
            logger.warning("触发 Nexus 预览图获取失败: %s", exc)

    async def _fetch_image_file(self, url: str):
        """在后台事件循环中获取预览缓存，返回本地路径。"""
        from src.services.gamebanana.cache import ImageCache

        return await ImageCache().fetch(url)

    def _on_preview_ready(self, mod_id: str, path) -> None:
        """主线程回调：把取回的预览图保存为该 Mod 的预览。"""
        try:
            local = str(path) if path else ""
            if not local:
                return
            from src.core.mod_manager import ModManager

            if ModManager().save_preview(mod_id, local):
                logger.info("已用 Nexus 详情页预览图作为预览: mod=%s", mod_id)
        except Exception as exc:
            logger.warning("保存 Nexus 预览图失败: %s", exc)

    def _on_detail_preview_clicked(self, url: str, _index: int) -> None:
        """预览图点击复用 GB 的全屏查看器。"""
        if not hasattr(self, "_lightbox"):
            from src.ui.widgets.gb_lightbox import GbLightBox

            self._lightbox = GbLightBox(image_loader=self._image_loader, parent=self.window())
        self._lightbox.show_for_url(url)
