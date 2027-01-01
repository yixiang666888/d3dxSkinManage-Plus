"""窗口外点击关闭：矩形判定、窗口内不关、窗口外延迟关闭、显示隐藏时装卸。"""

from __future__ import annotations

import ctypes
from ctypes import wintypes

import pytest
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import QDialog

from src.ui import outside_click
from src.ui.outside_click import OutsideClickWatcher, _WM_LBUTTONDOWN, _point_outside_rect
from src.ui.widgets.preview import ImageViewerDialog


class _FakeUser32:
    """记录 CallNextHookEx 调用次数并返回固定值，用于区分放行与吞掉。"""

    def __init__(self) -> None:
        self.calls = 0

    def CallNextHookEx(self, *args):
        self.calls += 1
        return 42


def test_point_outside_rect_boundaries():
    rect = (100, 100, 300, 300)
    assert not _point_outside_rect((100, 100), rect)  # 左上角在内
    assert not _point_outside_rect((299, 299), rect)  # 右下角最后一像素在内
    assert _point_outside_rect((99, 150), rect)
    assert _point_outside_rect((300, 150), rect)  # right 是排他边界
    assert _point_outside_rect((150, 300), rect)


def test_handle_mouse_down_inside_keeps_dialog_open(qtbot):
    dialog = QDialog()
    qtbot.addWidget(dialog)
    dialog.show()
    watcher = OutsideClickWatcher(dialog)
    watcher._window_rect = lambda: (100, 100, 300, 300)
    assert watcher._handle_mouse_down((150, 150)) is False
    assert dialog.isVisible()


def test_handle_mouse_down_outside_closes_dialog(qtbot):
    dialog = QDialog()
    qtbot.addWidget(dialog)
    dialog.show()
    watcher = OutsideClickWatcher(dialog)
    watcher._window_rect = lambda: (100, 100, 300, 300)
    assert watcher._handle_mouse_down((10, 10)) is True
    qtbot.wait(20)  # 等待延迟一帧的 close 调度
    assert not dialog.isVisible()


def test_hook_proc_swallows_outside_mouse_down(qtbot, monkeypatch):
    """窗口外按下应吞掉（返回非零且不 CallNextHookEx），避免落到被禁用的父窗口触发提示音。"""
    dialog = QDialog()
    qtbot.addWidget(dialog)
    dialog.show()
    watcher = OutsideClickWatcher(dialog)
    watcher._window_rect = lambda: (100, 100, 300, 300)
    fake = _FakeUser32()
    monkeypatch.setattr(outside_click, "_user32", lambda: fake)

    point = wintypes.POINT(10, 10)
    result = watcher._hook_proc(0, _WM_LBUTTONDOWN, ctypes.addressof(point))

    assert result == 1
    assert fake.calls == 0
    qtbot.wait(20)
    assert not dialog.isVisible()


def test_hook_proc_passes_through_inside_and_non_down(qtbot, monkeypatch):
    """窗口内按下与抬起消息仍放行，不关闭弹窗。"""
    dialog = QDialog()
    qtbot.addWidget(dialog)
    dialog.show()
    watcher = OutsideClickWatcher(dialog)
    watcher._window_rect = lambda: (100, 100, 300, 300)
    fake = _FakeUser32()
    monkeypatch.setattr(outside_click, "_user32", lambda: fake)

    inside = wintypes.POINT(150, 150)
    assert watcher._hook_proc(0, _WM_LBUTTONDOWN, ctypes.addressof(inside)) == 42
    # WM_LBUTTONUP（0x0202）：即使落在窗口外也不属于按下，放行。
    outside = wintypes.POINT(10, 10)
    assert watcher._hook_proc(0, 0x0202, ctypes.addressof(outside)) == 42
    assert fake.calls == 2
    assert dialog.isVisible()


def test_start_is_noop_on_offscreen(qapp, qtbot):
    if qapp.platformName() == "windows":
        pytest.skip("真实 Windows 平台会装载全局钩子，由手动验证覆盖")
    dialog = QDialog()
    qtbot.addWidget(dialog)
    dialog.show()
    watcher = OutsideClickWatcher(dialog)
    assert watcher.start() is False
    assert not watcher.installed
    watcher.stop()  # 未装载时重复卸载不抛异常
    watcher.stop()


def test_dialog_show_creates_and_hide_removes_watcher(qtbot, tmp_path, temp_data_dir):
    image = QPixmap(100, 50)
    image.fill()
    path = tmp_path / "preview.png"
    assert image.save(str(path))
    dialog = ImageViewerDialog(str(path))
    qtbot.addWidget(dialog)
    dialog.show()
    qtbot.wait(20)
    assert dialog._outside_watcher is not None
    assert not dialog._outside_watcher.installed  # 离屏平台不装载钩子
    dialog.hide()
    assert dialog._outside_watcher is None
