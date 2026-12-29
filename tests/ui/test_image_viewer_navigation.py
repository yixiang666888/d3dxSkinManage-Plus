"""图片查看弹窗多图切换：左右箭头、计数、方向键，单图时隐藏导航。"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QPixmap

from src.ui.widgets.preview import ImageViewerDialog


def _make_images(tmp_path, count=3):
    paths = []
    for i in range(count):
        image = QPixmap(100 + i * 10, 50 + i * 10)
        image.fill(Qt.GlobalColor.blue if i % 2 == 0 else Qt.GlobalColor.red)
        path = tmp_path / f"preview-{i}.png"
        assert image.save(str(path))
        paths.append(str(path))
    return paths


def _make_dialog(qtbot, tmp_path, initial_index=1, count=3):
    paths = _make_images(tmp_path, count)
    dialog = ImageViewerDialog(paths[0], image_paths=paths, initial_index=initial_index)
    qtbot.addWidget(dialog)
    dialog.resize(400, 400)
    dialog.show()
    qtbot.wait(20)
    return dialog, paths


def test_multi_image_dialog_shows_nav_and_initial_index(qtbot, tmp_path, temp_data_dir):
    dialog, _ = _make_dialog(qtbot, tmp_path, initial_index=1)
    assert dialog._current_index == 1
    assert dialog._prev_btn.isVisible()
    assert dialog._next_btn.isVisible()
    assert dialog._prev_btn.isEnabled()
    assert dialog._next_btn.isEnabled()
    assert dialog._counter_label.text() == "2 / 3"
    assert dialog.windowTitle() == "preview-1.png"


def test_next_and_prev_buttons_switch_and_stop_at_ends(qtbot, tmp_path, temp_data_dir):
    dialog, _ = _make_dialog(qtbot, tmp_path, initial_index=1)
    qtbot.mouseClick(dialog._next_btn, Qt.MouseButton.LeftButton)
    assert dialog._current_index == 2
    assert not dialog._next_btn.isEnabled()
    assert dialog._counter_label.text() == "3 / 3"
    qtbot.mouseClick(dialog._next_btn, Qt.MouseButton.LeftButton)  # 已到末尾，不再切换
    assert dialog._current_index == 2
    qtbot.mouseClick(dialog._prev_btn, Qt.MouseButton.LeftButton)
    assert dialog._current_index == 1
    qtbot.mouseClick(dialog._prev_btn, Qt.MouseButton.LeftButton)
    assert dialog._current_index == 0
    assert not dialog._prev_btn.isEnabled()
    assert dialog._counter_label.text() == "1 / 3"


def test_arrow_keys_switch_images(qtbot, tmp_path, temp_data_dir):
    dialog, _ = _make_dialog(qtbot, tmp_path, initial_index=0)
    qtbot.keyClick(dialog, Qt.Key.Key_Right)
    assert dialog._current_index == 1
    qtbot.keyClick(dialog, Qt.Key.Key_Right)
    assert dialog._current_index == 2
    qtbot.keyClick(dialog, Qt.Key.Key_Left)
    assert dialog._current_index == 1


def test_single_image_dialog_hides_nav(qtbot, tmp_path, temp_data_dir):
    paths = _make_images(tmp_path, count=1)
    dialog = ImageViewerDialog(paths[0])
    qtbot.addWidget(dialog)
    dialog.show()
    qtbot.wait(20)
    assert not dialog._prev_btn.isVisible()
    assert not dialog._next_btn.isVisible()
    assert not dialog._counter_label.isVisible()
