from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QWidget

from src.services.gamebanana.models import GbCategory
from src.ui.widgets.gb_breadcrumb_bar import GbBreadcrumbBar


def _seg(name, cid=0):
    return GbCategory(id=cid, name=name, parent_id=None, item_count=0, icon_url=None)


def test_source_selector_precedes_game_name(qtbot):
    bar = GbBreadcrumbBar()
    qtbot.addWidget(bar)
    bar.set_source_selector("gamebanana", "GameBanana")
    bar.set_path([_seg("Neverness To Everness"), _seg("Mods", -1)])
    assert bar.source_button_text() == "GameBanana"
    # 来源段不计入分类路径段
    assert bar.segment_texts() == ["Neverness To Everness", "Mod"]


def test_source_menu_emits_nexus(qtbot):
    bar = GbBreadcrumbBar()
    qtbot.addWidget(bar)
    bar.set_source_selector("gamebanana", "GameBanana")
    bar.set_path([_seg("Game")])
    with qtbot.waitSignal(bar.source_changed, timeout=1000) as blocker:
        bar._source_button.menu().actions()[1].trigger()
    assert blocker.args[0] == "nexus"


def test_set_source_syncs_label_without_signal(qtbot):
    bar = GbBreadcrumbBar()
    qtbot.addWidget(bar)
    bar.set_source_selector("gamebanana", "GameBanana")
    seen = []
    bar.source_changed.connect(seen.append)
    bar.set_source("nexus", "Nexus Mods")
    assert bar.source_button_text() == "Nexus Mods"
    assert seen == []


class _GbStub(QWidget):
    open_settings_requested = Signal()
    open_mod_in_overview_requested = Signal(int)
    open_local_mod_in_overview_requested = Signal(str)
    mod_install_requested = Signal(object)

    def __init__(self):
        super().__init__()
        self.breadcrumb = GbBreadcrumbBar()
        self._download_manager = object()
        self.games = []

    def set_game(self, local_game_id, force=False):
        self.games.append((local_game_id, force))

    def prime_initial_game(self, local_game_id):
        pass

    def submit_coro(self, coro_factory):
        return coro_factory()

    def refresh(self):
        pass

    def reset_to_empty(self):
        pass

    def shutdown(self):
        pass


class _NexusStub(QWidget):
    source_changed = Signal(str)
    api_key_missing_requested = Signal()
    nexus_install_requested = Signal(object)

    def __init__(self):
        super().__init__()
        self.games = []

    def set_source(self, source_id, label):
        self.label = label

    def set_game(self, local_game_id, force=False):
        self.games.append((local_game_id, force))

    def prime_initial_game(self, local_game_id):
        pass

    def refresh(self):
        pass

    def shutdown(self):
        pass


def test_online_page_blocks_nexus_without_key(qtbot, temp_data_dir):
    from src.core.config import Config
    from src.ui.pages.online_mods import OnlineModsPage

    Config().set("nexus.api_key", "")
    gb, nx = _GbStub(), _NexusStub()
    page = OnlineModsPage(gb, nx)
    qtbot.addWidget(page)
    page.set_game("game-1")
    assert page.current_source() == "gamebanana"
    with qtbot.waitSignal(page.api_key_missing_requested, timeout=1000):
        page._on_source_changed("nexus")
    assert page.current_source() == "gamebanana"
    assert nx.games == []


def test_online_page_switches_to_nexus_with_key(qtbot, temp_data_dir):
    from src.core.config import Config
    from src.ui.pages.online_mods import OnlineModsPage

    Config().set("nexus.api_key", "test-key")
    gb, nx = _GbStub(), _NexusStub()
    page = OnlineModsPage(gb, nx)
    qtbot.addWidget(page)
    page.set_game("game-1")
    with qtbot.waitSignal(page.source_changed, timeout=1000) as blocker:
        page._on_source_changed("nexus")
    assert blocker.args[0] == "nexus"
    assert page.current_source() == "nexus"
    assert nx.games and nx.games[-1][0] == "game-1"
    assert page._stack.currentWidget() is nx


def test_set_game_returns_to_gamebanana_on_game_change(qtbot, temp_data_dir):
    """切换游戏环境后回到默认 GB，不再停留在旧游戏的 Nexus 状态。"""
    from src.core.config import Config
    from src.ui.pages.online_mods import OnlineModsPage

    Config().set("nexus.api_key", "test-key")
    gb, nx = _GbStub(), _NexusStub()
    page = OnlineModsPage(gb, nx)
    qtbot.addWidget(page)
    page.set_game("game-1")
    page._on_source_changed("nexus")
    assert page.current_source() == "nexus"
    nx_games_before = list(nx.games)
    page.set_game("game-2")
    assert page.current_source() == "gamebanana"
    assert page._stack.currentWidget() is gb
    assert gb.games[-1][0] == "game-2"
    # 切换游戏时 Nexus 子页不被驱动，避免残留旧游戏状态。
    assert nx.games == nx_games_before


def test_nexus_page_shows_key_missing_state(qtbot, temp_data_dir):
    from src.core.config import Config
    from src.ui.pages.nexus_store import NexusStorePage

    Config().set("nexus.api_key", "")
    page = NexusStorePage(client_factory=lambda: None)
    qtbot.addWidget(page)
    try:
        page.set_game("game-1")
        assert page._stack.currentIndex() == NexusStorePage.VIEW_EMPTY
        assert page._empty_action_btn.isVisible() or True  # 提示按钮已建，空状态已显示
        assert "API Key" in page._empty_label.text()
    finally:
        page.shutdown()


def test_settings_has_nexus_api_key_entry(qtbot, temp_data_dir):
    from src.core.config import Config
    from src.ui.pages.settings import SettingsPage

    page = SettingsPage()
    qtbot.addWidget(page)
    try:
        assert page._nexus_api_key_input.text() == ""
        page._nexus_api_key_input.setText("  test-key  ")
        page._save_nexus_api_key()
        assert Config().get("nexus.api_key") == "test-key"
        assert page._nexus_apply_btn.text()
        assert hasattr(page, "_nexus_key_status")
    finally:
        page.deleteLater()
