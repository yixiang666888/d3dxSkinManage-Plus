import os
from pathlib import Path

from scripts.release import build


def test_prepare_build_environment_redirects_appdata_cache_and_temp(tmp_path, monkeypatch):
    """未设或设在项目外时，缓存与 TEMP/TMP 均收进 build/，避免沙箱下写 AppData 失败。"""
    build_dir = tmp_path / "build"
    monkeypatch.setattr(build, "PROJECT_BUILD", build_dir)
    monkeypatch.delenv("NUITKA_CACHE_DIR", raising=False)
    monkeypatch.setenv("TEMP", r"C:\Users\Administrator\AppData\Local\Temp")
    monkeypatch.setenv("TMP", r"C:\Users\Administrator\AppData\Local\Temp")

    build._prepare_build_environment()

    assert os.environ["NUITKA_CACHE_DIR"] == str(build_dir / "nuitka-cache")
    assert os.environ["TEMP"] == str(build_dir / "temp")
    assert os.environ["TMP"] == str(build_dir / "temp")
    assert (build_dir / "nuitka-cache").is_dir()
    assert (build_dir / "temp").is_dir()


def test_prepare_build_environment_respects_project_inside_values(tmp_path, monkeypatch):
    """已显式设在项目内时不覆盖用户选择。"""
    build_dir = tmp_path / "build"
    monkeypatch.setattr(build, "PROJECT_BUILD", build_dir)
    custom_cache = Path(tmp_path) / "my-cache"
    monkeypatch.setenv("NUITKA_CACHE_DIR", str(custom_cache))
    monkeypatch.setenv("TEMP", str(build_dir / "custom-temp"))

    build._prepare_build_environment()

    assert os.environ["NUITKA_CACHE_DIR"] == str(custom_cache)
    assert os.environ["TEMP"] == str(build_dir / "custom-temp")
