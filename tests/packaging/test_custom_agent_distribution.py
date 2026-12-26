"""Validate the custom Agent distribution and shared chat assets in release archives."""

from __future__ import annotations

import tarfile
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def archives():
    wheels = list((ROOT / "dist").glob("ksadk-*.whl"))
    sdists = list((ROOT / "dist").glob("ksadk-*.tar.gz"))
    if not wheels and not sdists:
        # 本测试验证发布产物内容，只在构建出 wheel/sdist 的上下文（release
        # 管线 / make public-build-check）里有意义；纯源码 pytest 运行跳过。
        pytest.skip("dist artifacts not built; run the release build first")
    assert len(wheels) == len(sdists) == 1, "Build exactly one wheel and sdist first"
    with zipfile.ZipFile(wheels[0]) as wheel, tarfile.open(sdists[0]) as sdist:
        prefix = sdists[0].name.removesuffix(".tar.gz") + "/"
        yield wheel, sdist, prefix


def _require_exact_file(archives, source: Path) -> None:
    wheel, sdist, prefix = archives
    relative = source.relative_to(ROOT).as_posix()
    expected = source.read_bytes()
    assert wheel.read(relative) == expected, relative
    member = sdist.extractfile(prefix + relative)
    assert member is not None, relative
    assert member.read() == expected, relative


def test_archives_exclude_retired_products(archives):
    wheel, sdist, prefix = archives
    for name in ("studio", "plugins", "codex", "harness", "project", "resource_runtime",
                 "model_gateway", "scheduler"):
        directory = f"ksadk/{name}/"
        assert not any(n.startswith(directory) for n in wheel.namelist())
        assert not any(n.startswith(prefix + directory) for n in sdist.getnames())
    for relative in ("ksadk/cli/cmd_studio.py", "ksadk/runtime/factory.py",
                     "ksadk/runtime/postgres_checkpointer.py", "ksadk/runners/langgraph_runner.py"):
        _require_exact_file(archives, ROOT / relative)


def test_archives_byte_match_the_reviewed_chat_static_tree(archives):
    wheel, sdist, prefix = archives
    root = ROOT / "ksadk/server/static"
    files = sorted(path for path in root.rglob("*") if path.is_file())
    assert root / "index.html" in files
    assert any(path.suffix == ".js" for path in files)
    expected = {path.relative_to(ROOT).as_posix() for path in files}
    actual = {
        name for name in wheel.namelist()
        if name.startswith("ksadk/server/static/") and not name.endswith("/")
    }
    assert actual == expected
    assert {
        member.name.removeprefix(prefix) for member in sdist.getmembers()
        if member.isfile() and member.name.startswith(prefix + "ksadk/server/static/")
    } == expected
    for path in files:
        _require_exact_file(archives, path)
