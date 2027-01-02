"""Nexus v2 页面冒烟：首屏分页加载与搜索重置。"""

import pytest

from src.services.nexus.models import NexusModRecord
from src.ui.pages.nexus_store import NexusStorePage


def _record(mod_id, name, **overrides):
    base = {
        "mod_id": mod_id,
        "uid": 1000 + mod_id,
        "name": name,
        "author": "Author",
        "version": "1",
        "category_id": 0,
        "contains_adult_content": False,
        "mod_downloads": 10,
        "endorsement_count": 1,
        "picture_url": f"https://example.com/{mod_id}.png",
        "summary": "",
        "description": "",
        "domain_name": "skyrimspecialedition",
        "game_id": 1704,
        "created_timestamp": 1,
        "updated_timestamp": 2,
    }
    base.update(overrides)
    return NexusModRecord.from_api(base)


class _FakeGraphQLClient:
    """记录调用参数的假 v2 客户端。"""

    def __init__(self):
        self.calls = []

    async def list_mods(self, domain_name, *, query="", sort="createdAt", offset=0, count=40, category=""):
        self.calls.append(
            {
                "domain": domain_name,
                "query": query,
                "sort": sort,
                "offset": offset,
                "count": count,
                "category": category,
            }
        )
        if query:
            return [_record(1, "SkyUI")], 1
        if offset == 0:
            return [_record(1, "First"), _record(2, "Second")], 2
        return [], 2

    async def get_profile(self, domain_name, mod_id, game_id):
        raise AssertionError("get_profile not expected in this test")

    async def aclose(self):
        pass


class _FakeImageLoader:
    def load(self, url, target, *, size=None, placeholder=None, crop_to_size=False):
        pass

    def prefetch(self, url, *, size=None, crop_to_size=False):
        return True

    def cancel_prefetch(self, url, *, size=None, crop_to_size=False):
        pass

    def cancel_for(self, target):
        pass


class _FakeV1Client:
    """假 v1 客户端：get_game 返回带根分类与直属子分类的游戏详情。"""

    async def get_game(self, domain_name):
        from src.services.nexus.models import NexusCategory, NexusGame

        return NexusGame(
            id=1704,
            name="Skyrim Special Edition",
            domain_name=domain_name,
            mods=0,
            file_count=0,
            downloads=0,
            categories=[
                NexusCategory(category_id=20, name="Skyrim Special Edition", parent_category=False),
                NexusCategory(category_id=24, name="Gameplay", parent_category=20),
                NexusCategory(category_id=28, name="Miscellaneous", parent_category=20),
                # 子分类（父级不是根）不应出现在面包屑分类段里。
                NexusCategory(category_id=99, name="Combat", parent_category=24),
            ],
        )

    async def aclose(self):
        pass


@pytest.fixture
def page(qtbot, temp_data_dir):
    from src.core.config import Config

    Config().set("nexus.api_key", "test-key")
    fake = _FakeGraphQLClient()
    p = NexusStorePage(
        client_factory=_FakeV1Client,
        graphql_client_factory=lambda: fake,
        image_loader=_FakeImageLoader(),
    )
    qtbot.addWidget(p)
    p._fake_gql = fake
    yield p
    try:
        p.shutdown()
    except Exception:
        pass


def test_set_game_clears_stale_domain_and_label(qtbot, temp_data_dir):
    """切换游戏后匹配未完成时，页头不得残留上一个游戏的名称。"""
    from src.core.config import Config
    from src.ui.pages.nexus_store import NexusStorePage

    Config().set("nexus.api_key", "test-key")
    page = NexusStorePage(client_factory=lambda: None, image_loader=_FakeImageLoader())
    qtbot.addWidget(page)
    try:
        page._local_game_id = "game-a"
        page._domain_name = "nte"
        page._game_label.setText("Neverness To Everness")
        page.set_game("game-b")
        assert page._domain_name is None
        assert page._game_label.text() == "game-b"
    finally:
        page.shutdown()


def test_no_match_shows_unknown_view(qtbot, temp_data_dir, monkeypatch):
    """自动匹配失败时切到 Nexus 未收录视图（复用 GB 未收录页），页头不残留旧游戏名。"""
    from types import SimpleNamespace

    from src.core.config import Config
    from src.ui.pages.nexus_store import NexusStorePage

    Config().set("nexus.api_key", "test-key")

    class _FakeV1Client:
        async def list_games_raw(self):
            return [
                {"id": 1704, "name": "Skyrim Special Edition", "domain_name": "skyrimspecialedition"},
                {"id": 7804, "name": "Stellar Blade", "domain_name": "stellarblade"},
            ]

        async def get_game(self, domain_name):
            from src.services.nexus.models import NexusGame

            return NexusGame(
                id=1704, name="Skyrim Special Edition", domain_name=domain_name, mods=0, file_count=0, downloads=0
            )

        async def aclose(self):
            pass

    monkeypatch.setattr(
        "src.core.game_service.GameService.get_game",
        lambda self, gid: SimpleNamespace(id=gid, name="示例游戏", name_en="Example Online Game"),
    )
    page = NexusStorePage(client_factory=lambda: _FakeV1Client(), image_loader=_FakeImageLoader())
    qtbot.addWidget(page)
    page.show()
    try:
        page.set_game("game_online")
        qtbot.waitUntil(
            lambda: page._stack.currentIndex() == NexusStorePage.VIEW_UNKNOWN, timeout=3000
        )
        assert "Example Online Game" in page._unknown_view.message_label.text()
        assert "Nexus Mods" in page._unknown_view.message_label.text()
        assert page._game_label.text() == "Example Online Game"
        assert page._domain_name is None
    finally:
        page.shutdown()


def test_alias_retry_matches_when_name_en_misses(qtbot, temp_data_dir, monkeypatch):
    """英文名匹配不到时用别名再查一次，命中后正常加载列表。"""
    from types import SimpleNamespace

    from src.core.config import Config
    from src.ui.pages.nexus_store import NexusStorePage

    Config().set("nexus.api_key", "test-key")

    class _FakeV1Client:
        async def list_games_raw(self):
            return [
                {"id": 123, "name": "Slay the Spire 2", "domain_name": "slaythespire2"},
                {"id": 1704, "name": "Skyrim Special Edition", "domain_name": "skyrimspecialedition"},
            ]

        async def get_game(self, domain_name):
            from src.services.nexus.models import NexusGame

            return NexusGame(
                id=123, name="Slay the Spire 2", domain_name=domain_name, mods=0, file_count=0, downloads=0
            )

        async def aclose(self):
            pass

    monkeypatch.setattr(
        "src.core.game_service.GameService.get_game",
        lambda self, gid: SimpleNamespace(
            id=gid,
            name="杀戮尖塔2",
            name_en="Slay the Spire II",
            name_alias="Slay the Spire 2",
        ),
    )
    fake_gql = _FakeGraphQLClient()
    page = NexusStorePage(
        client_factory=lambda: _FakeV1Client(),
        graphql_client_factory=lambda: fake_gql,
        image_loader=_FakeImageLoader(),
    )
    qtbot.addWidget(page)
    page.show()
    try:
        page.set_game("game_x")
        qtbot.waitUntil(lambda: page._domain_name == "slaythespire2", timeout=3000)
        qtbot.waitUntil(lambda: page.grid.count() == 2, timeout=3000)
    finally:
        page.shutdown()


def test_first_page_loads_into_grid(page, qtbot):
    page._load_domain("skyrimspecialedition", "Skyrim Special Edition", page._request_gen)
    qtbot.waitUntil(lambda: page.grid.count() == 2, timeout=3000)
    assert page._fake_gql.calls[0] == {
        "domain": "skyrimspecialedition",
        "query": "",
        "sort": "createdAt",
        "offset": 0,
        "count": 40,
        "category": "",
    }
    assert page._stack.currentWidget() is page.grid


def test_search_resets_and_queries(page, qtbot):
    page._load_domain("skyrimspecialedition", "Skyrim Special Edition", page._request_gen)
    qtbot.waitUntil(lambda: page.grid.count() == 2, timeout=3000)
    page._on_search("SkyUI")
    qtbot.waitUntil(
        lambda: len(page._fake_gql.calls) >= 2 and page._fake_gql.calls[-1]["query"] == "SkyUI",
        timeout=3000,
    )
    assert page._fake_gql.calls[-1]["offset"] == 0
    qtbot.waitUntil(lambda: page.grid.count() == 1, timeout=3000)


def test_version_from_nexus_filename():
    from src.ui.pages.nexus_store import version_from_nexus_filename

    # Nexus 网页下载名：Mod 标识之后的第一个版本 token 是文件版本。
    assert (
        version_from_nexus_filename(
            r"C:\Downloads\Acheron v0.4.11 1030 v0.4.11 2026-08-17T05-22Z ZaJCHTZcp.zip"
        )
        == "v0.4.11"
    )
    assert version_from_nexus_filename("Acheron v0.4.11.zip") == "v0.4.11"
    assert version_from_nexus_filename("Acheron-1030-0-4-4-1779765671.zip") is None
    assert version_from_nexus_filename("some-mod.zip") is None


def test_refresh_refetches_first_page(page, qtbot):
    """refresh() 应按当前域重新拉取第一页（OnlineModsPage.refresh 的委托目标）。"""
    page._load_domain("skyrimspecialedition", "Skyrim Special Edition", page._request_gen)
    qtbot.waitUntil(lambda: page.grid.count() == 2, timeout=3000)
    assert len(page._fake_gql.calls) == 1
    page.refresh()
    qtbot.waitUntil(lambda: len(page._fake_gql.calls) >= 2, timeout=3000)
    assert page._fake_gql.calls[-1]["offset"] == 0
    assert page._fake_gql.calls[-1]["domain"] == "skyrimspecialedition"


def test_stale_detail_is_discarded(page, qtbot):
    """代次过期的详情回调不得渲染浮层。"""
    page._render_detail(object(), page._request_gen + 1)
    assert not page._detail_panel.isVisible()


def test_category_segment_loads_top_level_only_and_filters(page, qtbot):
    """面包屑后分类段只取根直属分类，选定后按 categoryName 重拉第一页。"""
    page.show()
    page._load_domain("skyrimspecialedition", "Skyrim Special Edition", page._request_gen)
    qtbot.waitUntil(lambda: page._category_btn.isVisible(), timeout=3000)
    assert [c.name for c in page._categories] == ["Gameplay", "Miscellaneous"]
    assert page._category_btn.text() == "全部"
    assert [a.text() for a in page._category_menu.actions()] == ["全部", "Gameplay", "Miscellaneous"]

    page._on_category_selected("Gameplay")
    qtbot.waitUntil(
        lambda: len(page._fake_gql.calls) >= 2 and page._fake_gql.calls[-1]["category"] == "Gameplay",
        timeout=3000,
    )
    assert page._fake_gql.calls[-1]["offset"] == 0
    assert page._category_btn.text() == "Gameplay"
