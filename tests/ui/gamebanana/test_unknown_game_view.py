from src.ui.widgets.gb_unknown_game_view import GbUnknownGameView


def test_set_game_name_appears_in_text(qtbot):
    view = GbUnknownGameView()
    qtbot.addWidget(view)
    view.set_game_name("My Custom Game")
    assert "My Custom Game" in view.message_label.text()
    assert "GameBanana" in view.message_label.text()


def test_open_settings_button_emits_signal(qtbot):
    view = GbUnknownGameView()
    qtbot.addWidget(view)
    with qtbot.waitSignal(view.open_settings_requested, timeout=1000):
        view.settings_btn.click()


def test_manual_search_button_emits_signal(qtbot):
    view = GbUnknownGameView()
    qtbot.addWidget(view)
    with qtbot.waitSignal(view.manual_search_requested, timeout=1000):
        view.manual_search_btn.click()


def test_source_name_drives_copy(qtbot):
    """来源名参数化：Nexus 复用时文案与按钮都显示 Nexus Mods。"""
    view = GbUnknownGameView(source_name="Nexus Mods")
    qtbot.addWidget(view)
    view.set_game_name("Slay the Spire 2")
    assert "Nexus Mods" in view.message_label.text()
    assert "Slay the Spire 2" in view.message_label.text()
    assert "Nexus Mods" in view.manual_search_btn.text()
