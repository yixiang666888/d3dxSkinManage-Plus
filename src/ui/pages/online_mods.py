"""在线 Mod 统一入口：默认 GameBanana，可切换 Nexus Mods 只读浏览。

包装层只负责来源切换与 GB 页面的兼容委托：主窗口仍通过 ``_gb_store_page``
访问 ``filter_bar`` / ``submit_coro`` / ``_download_manager`` 等 GB 接口，
这些属性与方法在本类中转发到 GameBanana 子页面。
"""

from __future__ import annotations

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QStackedWidget, QVBoxLayout, QWidget

from src.core.config import Config
from src.utils.i18n import t as tr
from src.utils.logger import logger

SOURCE_LABELS = {"gamebanana": "GameBanana", "nexus": "Nexus Mods"}


class OnlineModsPage(QWidget):
    """堆叠 GameBanana 与 Nexus Mods 两个子页面，按来源显示其一。"""

    open_settings_requested = Signal()
    open_mod_in_overview_requested = Signal(int)
    open_local_mod_in_overview_requested = Signal(str)
    mod_install_requested = Signal(object)
    nexus_install_requested = Signal(object)
    source_changed = Signal(str)
    api_key_missing_requested = Signal()

    def __init__(self, gb_page: QWidget, nexus_page: QWidget, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._gb_page = gb_page
        self._nexus_page = nexus_page
        self._config = Config()
        self._source = "gamebanana"
        self._current_game_id: str | None = None

        # 堆叠容器必须挂进布局，否则子页几何无法撑满父页面，浏览区会被裁切。
        _layout = QVBoxLayout(self)
        _layout.setContentsMargins(0, 0, 0, 0)
        self._stack = QStackedWidget(self)
        self._stack.addWidget(gb_page)
        self._stack.addWidget(nexus_page)
        self._stack.setCurrentWidget(gb_page)
        _layout.addWidget(self._stack, 1)

        # GB 子页信号转发
        gb_page.open_settings_requested.connect(self.open_settings_requested.emit)
        gb_page.open_mod_in_overview_requested.connect(self.open_mod_in_overview_requested.emit)
        gb_page.open_local_mod_in_overview_requested.connect(self.open_local_mod_in_overview_requested.emit)
        gb_page.mod_install_requested.connect(self.mod_install_requested.emit)

        # 来源选择器：GB 面包屑首段与 Nexus 页头部共用同一切换逻辑
        gb_page.breadcrumb.set_source_selector("gamebanana", SOURCE_LABELS["gamebanana"])
        gb_page.breadcrumb.source_changed.connect(self._on_source_changed)
        nexus_page.source_changed.connect(self._on_source_changed)
        nexus_page.api_key_missing_requested.connect(self.api_key_missing_requested.emit)
        nexus_page.nexus_install_requested.connect(self.nexus_install_requested.emit)
        nexus_page.set_source("gamebanana", SOURCE_LABELS["gamebanana"])

    # 来源切换

    def current_source(self) -> str:
        return self._source

    def _on_source_changed(self, source_id: str) -> None:
        if source_id == self._source or source_id not in SOURCE_LABELS:
            return
        if source_id == "nexus" and not str(self._config.get("nexus.api_key", "") or "").strip():
            # 未配置 API Key 时不切换，提示用户前往设置填写。
            # 菜单动作在触发前已自动勾选新项，须把勾选状态同步回当前来源，
            # 否则下拉菜单会显示已切换而页面仍停留在旧来源。
            logger.info("切换到 Nexus Mods 前未配置 API Key，已拦截")
            self._sync_source_display()
            self.api_key_missing_requested.emit()
            return
        self._set_source(source_id)

    def _sync_source_display(self) -> None:
        """把两个子页的来源选择器同步为当前来源（不切换页面、不发信号）。"""
        label = SOURCE_LABELS[self._source]
        try:
            self._gb_page.breadcrumb.set_source(self._source, label)
        except Exception:
            pass
        try:
            self._nexus_page.set_source(self._source, label)
        except Exception:
            pass

    def _set_source(self, source_id: str) -> None:
        self._source = source_id
        self._stack.setCurrentWidget(self._gb_page if source_id == "gamebanana" else self._nexus_page)
        self._sync_source_display()
        self.source_changed.emit(source_id)
        if self._current_game_id:
            if source_id == "nexus":
                self._nexus_page.set_game(self._current_game_id, force=True)
            else:
                self._gb_page.set_game(self._current_game_id)

    # 游戏切换：只驱动当前来源的子页面

    def set_game(self, local_game_id: str | None, force: bool = False) -> None:
        changed = local_game_id != self._current_game_id
        self._current_game_id = local_game_id
        if changed and self._source != "gamebanana":
            # 切换游戏环境后回到默认来源 GameBanana，避免停留在旧游戏的 Nexus 状态。
            self._set_source("gamebanana")
            if force or not local_game_id:
                self._gb_page.set_game(local_game_id, force=force)
            return
        if self._source == "nexus":
            self._nexus_page.set_game(local_game_id, force=force)
        else:
            self._gb_page.set_game(local_game_id, force=force)

    def prime_initial_game(self, local_game_id: str) -> None:
        self._current_game_id = local_game_id
        self._gb_page.prime_initial_game(local_game_id)
        self._nexus_page.prime_initial_game(local_game_id)

    # GB 兼容委托

    def submit_coro(self, coro_factory):
        return self._gb_page.submit_coro(coro_factory)

    def refresh(self) -> None:
        if self._source == "nexus":
            self._nexus_page.refresh()
        else:
            self._gb_page.refresh()

    def reset_to_empty(self) -> None:
        return self._gb_page.reset_to_empty()

    def shutdown(self) -> None:
        try:
            self._nexus_page.shutdown()
        except Exception:
            pass
        self._gb_page.shutdown()

    @property
    def _download_manager(self):  # noqa: N802 - 兼容主窗口对 GB 页的访问
        return self._gb_page._download_manager

    def __getattr__(self, name: str):
        """转发 GB 子页面未显式声明的属性/方法（如 filter_bar、_on_search）。"""
        try:
            gb_page = object.__getattribute__(self, "_gb_page")
        except AttributeError:
            raise AttributeError(name) from None
        return getattr(gb_page, name)
