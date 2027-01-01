"""独立的离线帮助窗口，WebView2 不可用时保留系统浏览器入口。"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QDialog, QGridLayout, QHBoxLayout, QLabel, QPushButton, QTabBar, QVBoxLayout, QWidget
from shiboken6 import isValid

from src.core.config import Config
from src.ui import icons, theme
from src.ui.widgets.spinner import LoadingIndicator
from src.utils.i18n import get_i18n, t
from src.utils.logger import logger
from src.utils.paths import get_install_dir, is_frozen


def guide_paths(language: str) -> tuple[Path, Path]:
    """只选择发行 HTML；源码运行时读取教程生成器的输出目录。"""
    directory = get_install_dir() / ("docs" if is_frozen() else "build/tutorials")
    if language.lower().startswith("zh"):
        return directory / "d3dxSkinManage-Plus 使用教程.html", directory / "d3dxSkinManage-Plus 插件开发指南.html"
    return (
        directory / "d3dxSkinManage-Plus User Guide.html",
        directory / "d3dxSkinManage-Plus Plugin Development Guide.html",
    )


def initialize_webview() -> None:
    """在 QApplication 前选择原生后端，不启动浏览器进程。"""
    if sys.platform != "win32":
        return
    os.environ["QT_WEBVIEW_PLUGIN"] = "webview2"
    try:
        from PySide6.QtWebView import QtWebView

        QtWebView.initialize()
    except (ImportError, OSError, RuntimeError) as error:
        logger.warning("无法初始化 Qt WebView: %s", error)


def _has_runtime() -> bool:
    """检查微软 Evergreen 运行时的每用户和整机安装记录。"""
    if sys.platform != "win32":
        return False
    import winreg

    key = r"SOFTWARE\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
    for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            with winreg.OpenKey(root, key, 0, winreg.KEY_READ | winreg.KEY_WOW64_32KEY) as client:
                if winreg.QueryValueEx(client, "pv")[0] not in ("", "0.0.0.0"):
                    return True
        except OSError:
            continue
    return False


def create_reader(owner):
    """仅在用户打开帮助时创建 Windows 原生阅读器。"""
    if not _has_runtime():
        return None
    try:
        from PySide6.QtWebView import QWebView, QWebViewSettings

        view = QWebView()
        view.settings().setAttribute(QWebViewSettings.WebAttribute.AllowFileAccess, True)
        view.loadingChanged.connect(owner.loading_changed)
        return view
    except (ImportError, OSError, RuntimeError) as error:
        logger.warning("无法创建帮助阅读器: %s", error)
        return None


class HelpCenter(QDialog):
    """以同一个网页视图切换两本手册，关闭时释放原生窗口。"""

    def __init__(self, parent: QWidget | None, guides: tuple[Path, Path] | None = None):
        super().__init__(parent, Qt.WindowType.Window)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowTitle(t("帮助中心"))
        self.setWindowIcon(icons.get_icon("status/help"))
        self._guides = guides or guide_paths(get_i18n().current_language)
        self._reader = None
        self._container = None
        self._timeout = QTimer(self, singleShot=True, interval=15000)
        self._timeout.timeout.connect(self._fallback)
        self._paint_deadline = QTimer(self, singleShot=True, interval=750)
        self._paint_deadline.timeout.connect(self._show_reader)
        self._paint_retry = QTimer(self, singleShot=True, interval=32)
        self._paint_retry.timeout.connect(self._check_paint)
        size = Config().get("ui.help_size")
        if not isinstance(size, list) or len(size) != 2 or not all(type(value) is int and value > 0 for value in size):
            size = [1160, 800]
        screen = self.screen().availableGeometry()
        self.resize(min(size[0], screen.width()), min(size[1], screen.height() - 48))

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        toolbar = QHBoxLayout()
        toolbar.setContentsMargins(12, 6, 12, 6)
        self.tabs = QTabBar()
        self.tabs.setDrawBase(False)
        self.tabs.addTab(t("使用教程"))
        self.tabs.addTab(t("插件开发指南"))
        toolbar.addWidget(self.tabs)
        toolbar.addStretch()
        self.browser_button = QPushButton(t("在浏览器中打开"))
        self.browser_button.setAutoDefault(False)
        icons.apply_icon(self.browser_button, "mod-updates/external")
        self.browser_button.clicked.connect(self._open_browser)
        toolbar.addWidget(self.browser_button)
        layout.addLayout(toolbar)
        self._content = QGridLayout()
        self._content.setContentsMargins(12, 0, 12, 12)
        layout.addLayout(self._content, 1)
        self.message = QLabel()
        self.message.setTextFormat(Qt.TextFormat.PlainText)
        self.message.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.message.setWordWrap(True)
        self.message.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._content.addWidget(self.message, 0, 0)
        self._loading = LoadingIndicator()
        self._loading.setObjectName("helpLoading")
        self._loading.setAttribute(Qt.WidgetAttribute.WA_NativeWindow)
        self._loading.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self._loading.setStyleSheet(f"#helpLoading {{ background-color: {theme.color('bg.base')}; }}")
        self._content.addWidget(self._loading, 0, 0)
        self.tabs.currentChanged.connect(self._load)
        self.finished.connect(self._save_size)
        self._load()

    @property
    def _path(self) -> Path:
        return self._guides[self.tabs.currentIndex()]

    def _save_size(self) -> None:
        self._stop_loading()
        geometry = self.normalGeometry() if self.isMaximized() else self.geometry()
        Config().set("ui.help_size", [geometry.width(), geometry.height()])

    def _stop_loading(self) -> None:
        self._timeout.stop()
        self._paint_deadline.stop()
        self._paint_retry.stop()

    def _show_message(self, text: str) -> None:
        self._stop_loading()
        self._loading.hide()
        if self._container is not None:
            self._container.hide()
        self.message.setText(text)
        self.message.show()

    def _load(self) -> None:
        self._stop_loading()
        exists = self._path.is_file()
        self.browser_button.setEnabled(exists)
        if not exists:
            hint = (
                t("请重新解压完整发行包。")
                if is_frozen()
                else t("请先运行 python scripts/tutorials/build.py 生成教程。")
            )
            self._show_message(t("未找到离线文档：{path}", path=self._path) + "\n" + hint)
            return
        if self._reader is None:
            self._reader = create_reader(self)
            if self._reader is None:
                self._fallback()
                return
            self._container = QWidget.createWindowContainer(self._reader, self)
            self._content.addWidget(self._container, 0, 0)
        self.message.hide()
        self._container.show()
        self._loading.show()
        self._loading.raise_()
        self._timeout.start()
        self._reader.setUrl(QUrl.fromLocalFile(str(self._path)))

    def loading_changed(self, info) -> None:
        """忽略切换标签后旧导航的完成通知。"""
        if not self._timeout.isActive() or Path(info.url().toLocalFile()) != self._path:
            return
        if info.status() == info.LoadStatus.Succeeded:
            self._timeout.stop()
            self._paint_deadline.start()
            self._check_paint()
        elif info.status() == info.LoadStatus.Failed:
            logger.warning("离线文档加载失败: %s", info.errorString())
            self._fallback()

    def _check_paint(self) -> None:
        """WebView2 加载成功时可能还没有绘制正文，保持原生视图可见并在上层等待首帧。"""
        navigation = self._paint_deadline.timerId()

        def checked(painted):
            if not isValid(self) or navigation != self._paint_deadline.timerId():
                return
            if painted:
                self._show_reader()
            else:
                self._paint_retry.start()

        self._reader.runJavaScript(
            "performance.getEntriesByName('first-contentful-paint', 'paint').length > 0", checked
        )

    def _show_reader(self) -> None:
        self._stop_loading()
        self._loading.hide()

    def _fallback(self) -> None:
        self._show_message(t("内嵌阅读不可用，已在默认浏览器中打开文档。"))
        self._open_browser()

    def _open_browser(self) -> None:
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(self._path))):
            self._show_message(t("无法启动浏览器，请手动打开：{path}", path=self._path))
