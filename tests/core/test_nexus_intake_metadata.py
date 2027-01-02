"""验证 Nexus 安装元数据在导入时自动填入本地 Mod 信息。"""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

from src.core.mod_intake import ModIntakeService
from src.core.mod_manager import ModManager
from src.services.nexus.models import NexusInstallMetadata
from tests.helpers import register_games, reset_game_service


@pytest.fixture
def library(temp_data_dir):
    """创建独立游戏和导入目标，结束后关闭资源监视器并恢复游戏服务。"""
    register_games("game-a")
    manager = ModManager()
    manager.set_game("game-a")
    node = manager.add_character(name="Character", node_type="character")
    yield manager, node
    manager.stop_ini_sync()
    manager.variants.stop_watch()
    reset_game_service()


def _archive(path: Path) -> Path:
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("mod.ini", "[Constants]\nx = 1\n")
        archive.writestr("body.buf", path.stem.encode("utf-8"))
    return path


def test_nexus_metadata_fills_mod_info(library, tmp_path):
    manager, node = library
    source = _archive(tmp_path / "SkyUI_6_12.zip")
    meta = NexusInstallMetadata(
        mod_id=12604,
        file_id=35169,
        game_id=1704,
        domain_name="skyrimspecialedition",
        page_url="https://www.nexusmods.com/skyrimspecialedition/mods/12604",
        version="6.12",
        author="SkyUI Team",
        last_checked_iso="2027-01-02T00:00:00",
    )
    service = ModIntakeService(manager)
    request = service.plan_request(
        source_path=source,
        game_id="game-a",
        node_id=node.id,
        display_name="SkyUI",
        description="Elegant interface mod.",
        nexus_metadata=meta.to_dict(),
    )
    mod = service.commit(service.prepare(request))
    assert mod.name == "SkyUI"
    assert mod.info.custom_data["nexus"] == meta.to_dict()
    assert mod.info.author == "SkyUI Team"
    assert mod.info.url == meta.page_url
    assert mod.info.version == "6.12"
    assert mod.info.description == "Elegant interface mod."
