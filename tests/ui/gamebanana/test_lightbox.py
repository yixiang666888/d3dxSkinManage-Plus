from PySide6.QtCore import QPoint, Qt

from src.ui.widgets.gb_lightbox import GbLightBox


def test_open_displays_progress(qtbot, fake_image_loader):
    lb = GbLightBox(image_loader=fake_image_loader)
    qtbot.addWidget(lb)
    lb.show_for_url("https://x.com/a.png")
    assert lb.progress is not None


def test_esc_closes(qtbot, fake_image_loader):
    lb = GbLightBox(image_loader=fake_image_loader)
    qtbot.addWidget(lb)
    lb.show_for_url("https://x.com/a.png")
    qtbot.keyClick(lb, Qt.Key.Key_Escape)
    qtbot.wait(100)
    assert not lb.isVisible()


def test_click_outside_pixmap_keeps_open(qtbot, fake_image_loader):
    lb = GbLightBox(image_loader=fake_image_loader)
    qtbot.addWidget(lb)
    lb.show_for_url("https://x.com/a.png")
    qtbot.wait(20)
    assert lb.isVisible()
    # 假加载器写入 64x64 pixmap 并在标签内居中，标签左上角远在 pixmap 之外。
    # 窗口内点击只保留原有行为，不关闭；关闭只靠窗口外点击。
    qtbot.mouseClick(lb.image_label, Qt.MouseButton.LeftButton, pos=QPoint(5, 5))
    assert lb.isVisible()


def test_click_inside_pixmap_keeps_open(qtbot, fake_image_loader):
    lb = GbLightBox(image_loader=fake_image_loader)
    qtbot.addWidget(lb)
    lb.show_for_url("https://x.com/a.png")
    qtbot.wait(20)
    assert lb.isVisible()
    center = lb.image_label.rect().center()
    qtbot.mouseClick(lb.image_label, Qt.MouseButton.LeftButton, pos=center)
    assert lb.isVisible()
