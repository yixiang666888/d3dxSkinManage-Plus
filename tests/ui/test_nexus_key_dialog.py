import httpx
from PySide6.QtWidgets import QMessageBox

from src.ui.main_window import MainWindow
from src.ui.pages.settings import _NexusKeyTestWorker
from src.utils.constants import APP_VERSION


def test_key_test_worker_uses_validate_with_app_version(qtbot, respx_mock):
    """Key 测试应走 NexusClient.validate，带 apikey 与真实应用版本头。"""
    route = respx_mock.get("https://api.nexusmods.com/v1/users/validate.json").mock(
        return_value=httpx.Response(200, json={"name": "tester", "is_premium": False})
    )
    results = []
    worker = _NexusKeyTestWorker("test-key")
    worker.finished.connect(lambda ok, msg: results.append((ok, msg)))
    worker.run()
    assert results and results[0][0] is True
    headers = route.calls.last.request.headers
    assert headers["apikey"] == "test-key"
    assert headers["Application-Version"] == APP_VERSION


def test_nexus_menu_action_shows_key_dialog(qtbot, temp_data_dir, monkeypatch):
    from src.core.config import Config

    Config().set("nexus.api_key", "")
    calls = []

    def fake_exec(self):
        calls.append(self.text())
        return 0

    monkeypatch.setattr(QMessageBox, "exec", fake_exec)
    window = MainWindow()
    qtbot.addWidget(window)
    try:
        page = window._gb_store_page
        assert page.current_source() == "gamebanana"
        menu = page._gb_page.breadcrumb._source_button.menu()
        actions = menu.actions()
        assert [a.text() for a in actions] == ["GameBanana", "Nexus Mods"]
        actions[1].trigger()
        assert calls, "QMessageBox.exec was not called after clicking Nexus Mods"
        assert page.current_source() == "gamebanana", "switch must be blocked without a key"
        # 被拦截后菜单勾选状态须同步回当前来源，不能显示已切换。
        checked = [a.isChecked() for a in page._gb_page.breadcrumb._source_button.menu().actions()]
        assert checked == [True, False], f"menu checked state after block: {checked}"
    finally:
        window.close()
