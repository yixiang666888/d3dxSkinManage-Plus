"""帮助中心复用已生成文档，不在测试进程中启动浏览器。"""

from pathlib import Path
from unittest.mock import Mock

import pytest
from PySide6.QtCore import QCoreApplication, Qt, QUrl
from PySide6.QtGui import QWindow

from tests.ui.gamebanana.test_main_window_nav import main_window as main_window


@pytest.fixture
def guides(tmp_path, monkeypatch, temp_data_dir):
    from scripts.release.build import SHIPPED_DOCUMENT_FILES
    from src.ui.dialogs import help_center

    monkeypatch.setattr(help_center, "get_install_dir", lambda: tmp_path)
    monkeypatch.setattr(help_center, "is_frozen", lambda: True)
    folder = tmp_path / "docs"
    folder.mkdir()
    files = [folder / name for name in SHIPPED_DOCUMENT_FILES]
    for path in files:
        path.write_text("<html></html>", encoding="utf-8")
    return files


def test_installed_and_source_guides(guides, monkeypatch):
    from src.ui.dialogs import help_center

    assert help_center.guide_paths("zh-CN") == (guides[0], guides[2])
    assert help_center.guide_paths("en-US") == (guides[1], guides[3])
    assert help_center.guide_paths("fr-FR") == (guides[1], guides[3])
    monkeypatch.setattr(help_center, "is_frozen", lambda: False)
    assert help_center.guide_paths("zh-CN")[0] == guides[0].parents[1] / "build/tutorials" / guides[0].name


def test_missing_document_and_browser_fallback(qtbot, guides, monkeypatch):
    from src.ui.dialogs import help_center

    opened = []
    monkeypatch.setattr(help_center, "create_reader", lambda *_: None)
    monkeypatch.setattr(help_center.QDesktopServices, "openUrl", lambda url: opened.append(url) or True)
    guides[0].unlink()
    window = help_center.HelpCenter(None, (guides[0], guides[2]))
    qtbot.addWidget(window)
    window.show()
    assert not window.browser_button.isEnabled()
    assert guides[0].name in window.message.text()
    assert not opened
    window.tabs.setCurrentIndex(1)
    assert opened == [QUrl.fromLocalFile(str(guides[2]))]
    assert window.browser_button.isEnabled()
    window.browser_button.click()
    assert len(opened) == 2


@pytest.fixture
def reader_window(qtbot, guides, monkeypatch):
    from src.ui.dialogs import help_center

    class Reader(QWindow):
        def setUrl(self, url):
            self.url = url

        def runJavaScript(self, script, callback):
            self.paint_callback = callback

    monkeypatch.setattr(help_center, "create_reader", lambda owner: Reader())
    window = help_center.HelpCenter(None, (guides[0], guides[2]))
    qtbot.addWidget(window)
    window.show()
    return window


def test_reader_stays_clear_of_window_resize_handles(reader_window):
    from src.ui.dialog_chrome import decorate_dialog

    window = reader_window
    frame = decorate_dialog(window)
    window.show()
    QCoreApplication.processEvents()
    assert window._loading.geometry() == window._container.geometry()
    for size in ((900, 620), (720, 480)):
        window.resize(*size)
        QCoreApplication.processEvents()
        handles = [handle for handle in frame.handles if handle.isVisible()]
        assert {handle.edges for handle in handles} >= {
            Qt.Edge.LeftEdge | Qt.Edge.BottomEdge,
            Qt.Edge.RightEdge | Qt.Edge.BottomEdge,
        }
        reading_area = window._container.geometry()
        assert not [handle.edges for handle in handles if handle.geometry().intersects(reading_area)]
        window._show_reader()


def test_loading_covers_live_reader_until_current_document_paints(reader_window, qtbot):
    from PySide6.QtWebView import QWebViewLoadingInfo

    window = reader_window
    reader = window._reader
    assert reader.isVisible() and window._loading.isVisible()
    assert window._loading.geometry() == window._container.geometry()
    assert window._loading.testAttribute(Qt.WidgetAttribute.WA_NativeWindow)
    success = Mock(LoadStatus=QWebViewLoadingInfo.LoadStatus)
    success.status.return_value = QWebViewLoadingInfo.LoadStatus.Succeeded
    success.url.return_value = reader.url
    window.loading_changed(success)
    first = reader.paint_callback
    first(False)
    assert window._loading.isVisible()
    qtbot.waitUntil(lambda: reader.paint_callback is not first)
    stale = reader.paint_callback
    window.tabs.setCurrentIndex(1)
    success.url.return_value = reader.url
    window.loading_changed(success)
    stale(True)
    assert window._loading.isVisible()
    reader.paint_callback(True)
    assert not window._loading.isVisible()
    assert reader.isVisible() and not window.message.isVisible()
    window.tabs.setCurrentIndex(0)
    assert window._loading.isVisible()


def test_loaded_guide_remains_accessible_without_paint_signal(reader_window, qtbot):
    from PySide6.QtWebView import QWebViewLoadingInfo

    window = reader_window
    window._paint_deadline.setInterval(10)
    success = Mock(LoadStatus=QWebViewLoadingInfo.LoadStatus)
    success.status.return_value = QWebViewLoadingInfo.LoadStatus.Succeeded
    success.url.return_value = window._reader.url
    window.loading_changed(success)
    qtbot.waitUntil(lambda: not window._loading.isVisible())
    assert window._reader.isVisible() and not window.message.isVisible()
    window._reader.paint_callback(False)
    assert not window._paint_retry.isActive()


def test_failed_load_falls_back_once_and_ignores_stale_notifications(reader_window, guides, monkeypatch):
    from PySide6.QtWebView import QWebViewLoadingInfo

    from src.ui.dialogs import help_center

    opened = []
    monkeypatch.setattr(help_center.QDesktopServices, "openUrl", lambda url: opened.append(url) or True)
    window = reader_window
    original = window._reader.url
    window.tabs.setCurrentIndex(1)
    failure = Mock(LoadStatus=QWebViewLoadingInfo.LoadStatus)
    failure.status.return_value = QWebViewLoadingInfo.LoadStatus.Failed
    failure.url.return_value = original
    window.loading_changed(failure)
    assert not opened
    failure.url.return_value = window._reader.url
    window.loading_changed(failure)
    window.loading_changed(failure)
    assert opened == [QUrl.fromLocalFile(str(guides[2]))]
    assert window.message.isVisible() and not window._loading.isVisible()


def test_nav_reuses_help_center_and_keeps_current_page(main_window, guides, qtbot, monkeypatch):
    from src.ui.dialogs import help_center

    loaded = []

    class Reader(QWindow):
        def setUrl(self, url):
            loaded.append(Path(url.toLocalFile()))

    monkeypatch.setattr(help_center, "create_reader", lambda owner: Reader())
    main_window.show()
    previous = main_window._stack.currentWidget()
    main_window.activateWindow()
    main_window._help_btn.setFocus()
    QCoreApplication.processEvents()
    qtbot.waitUntil(main_window._help_btn.hasFocus)
    qtbot.keyClick(main_window._help_btn, Qt.Key.Key_F1)
    window = main_window._help_window
    assert window is not None
    assert window.isVisible() and not window.isModal()
    assert main_window._stack.currentWidget() is previous
    assert loaded == [guides[0]]
    window.tabs.setCurrentIndex(1)
    main_window._help_btn.click()
    assert main_window._help_window is window
    assert loaded == [guides[0], guides[2]]
    window.close()
    qtbot.waitUntil(lambda: main_window._help_window is None)
    main_window._help_btn.click()
    assert main_window._help_window is not None
    main_window._help_window.close()
