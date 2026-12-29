"""图片查看弹窗：左键拖拽平移与滚轮光标锚点缩放；窗口内点击不关闭。"""

from __future__ import annotations

import pytest
from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtGui import QPixmap, QWheelEvent

from src.ui.widgets.preview import ImageViewerDialog, _ZoomableImageWidget


def _make_widget(qtbot) -> _ZoomableImageWidget:
    pixmap = QPixmap(100, 50)
    pixmap.fill(Qt.GlobalColor.blue)
    widget = _ZoomableImageWidget(pixmap)
    qtbot.addWidget(widget)
    widget.resize(400, 400)
    widget.show()
    return widget


def _wheel(widget, pos, angle_delta):
    """以指定位置向控件发送滚轮事件。"""
    event = QWheelEvent(
        QPointF(*pos),
        QPointF(*pos),
        QPoint(0, 0),
        QPoint(0, angle_delta),
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
        Qt.ScrollPhase.NoScrollPhase,
        False,
    )
    widget.wheelEvent(event)


def test_dragging_moves_offset_by_delta(qtbot):
    widget = _make_widget(qtbot)
    assert not widget._dragging
    qtbot.mousePress(widget, Qt.MouseButton.LeftButton, pos=QPoint(200, 200))
    assert widget._dragging
    qtbot.mouseMove(widget, pos=QPoint(100, 100))
    # 从 (200, 200) 拖到 (100, 100)：偏移应为 (-100, -100)，缩放比例不变。
    assert widget._offset.x() == pytest.approx(-100.0)
    assert widget._offset.y() == pytest.approx(-100.0)
    qtbot.mouseRelease(widget, Qt.MouseButton.LeftButton, pos=QPoint(100, 100))
    assert not widget._dragging
    assert widget._scale == 1.0
    # 释放后偏移保留，图片停在拖动后的位置。
    assert widget._offset.x() == pytest.approx(-100.0)
    assert widget._offset.y() == pytest.approx(-100.0)


def test_click_on_padding_does_not_close_or_move(qtbot):
    widget = _make_widget(qtbot)
    qtbot.mouseClick(widget, Qt.MouseButton.LeftButton, pos=QPoint(10, 10))
    assert widget._scale == 1.0
    assert widget.isVisible()


def test_wheel_zoom_anchors_on_cursor(qtbot):
    widget = _make_widget(qtbot)
    # 初始居中：图片中心 (200, 200)。在右侧 (300, 200) 滚轮放大 1.15 倍，
    # 锚点偏移应为 -100 * (1.15 - 1) = -15，使光标下的图片点保持不动。
    _wheel(widget, (300, 200), 120)
    assert widget._scale == pytest.approx(1.15)
    assert widget._offset.x() == pytest.approx(-15.0)
    assert widget._offset.y() == pytest.approx(0.0)


def test_wheel_zoom_at_center_keeps_offset_zero(qtbot):
    widget = _make_widget(qtbot)
    _wheel(widget, (200, 200), 120)
    assert widget._scale == pytest.approx(1.15)
    assert widget._offset.x() == pytest.approx(0.0)
    assert widget._offset.y() == pytest.approx(0.0)


def test_fit_to_window_resets_anchor_offset(qtbot):
    widget = _make_widget(qtbot)
    _wheel(widget, (300, 200), 120)
    assert widget._offset.x() != 0.0
    widget.fit_to_window()
    assert widget._scale == 1.0
    assert widget._offset.x() == pytest.approx(0.0)
    assert widget._offset.y() == pytest.approx(0.0)


def test_dialog_stays_open_when_clicking_padding(qtbot, tmp_path, temp_data_dir):
    image = QPixmap(100, 50)
    image.fill(Qt.GlobalColor.blue)
    path = tmp_path / "preview.png"
    assert image.save(str(path))
    dialog = ImageViewerDialog(str(path))
    qtbot.addWidget(dialog)
    dialog.resize(400, 400)
    dialog.show()
    qtbot.wait(20)  # 等待延迟的 fit_to_window 调度
    assert dialog.isVisible()
    assert dialog._image_widget is not None
    # 顶部留白：窗口内点击不关闭、不拖动，图片保持居中。
    qtbot.mouseClick(dialog._image_widget, Qt.MouseButton.LeftButton, pos=QPoint(200, 10))
    assert dialog.isVisible()
    assert dialog._image_widget._scale == 1.0
