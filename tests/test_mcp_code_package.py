"""MCP Code 制品的配置隔离、缓存升级和本地文件名。"""

import asyncio
import re
from pathlib import Path
from zipfile import ZipFile

import pytest
import yaml

from ksadk.builders.mcp_builder import MCPCodeBuilder
from ksadk.cli.mcp_artifacts import (
    _build_code_artifact,
    _persist_mcp_build_metadata,
    cached_mcp_code,
)
from ksadk.detection.mcp_detector import MCPDetector


@pytest.fixture
def builder(tmp_path: Path, monkeypatch) -> MCPCodeBuilder:
    (tmp_path / "server.py").write_text(
        'from fastmcp import FastMCP\nmcp = FastMCP("demo")\n', encoding="utf-8"
    )
    builder = MCPCodeBuilder(tmp_path)
    monkeypatch.setattr(builder, "_install_dependencies", lambda _req: True)
    monkeypatch.setattr(builder, "_probe_tools_runtime", lambda _result: None)
    monkeypatch.setattr(builder, "_iter_bundled_source_files", lambda: [])
    return builder


def test_mcp_zip_uses_project_config_without_shipping_it(builder: MCPCodeBuilder):
    project = builder.project_dir
    config = {
        "type": "mcp",
        "name": "demo",
        "entry_point": "custom.py",
        "mcp_variable": "tools",
        "env_vars": {"SETTING": "example-private-value"},
    }
    (project / "agentengine.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    (project / "ksadk.yaml").write_text("env_vars: {KEY: example-other-value}", encoding="utf-8")
    (project / "custom.py").write_text("tools = object()\n", encoding="utf-8")
    (project / "assets").mkdir()
    (project / "assets" / "ksadk.yaml").write_text("theme: blue", encoding="utf-8")

    result = builder.build()

    assert result.success
    with ZipFile(result.artifact_path) as archive:
        assert "agentengine.yaml" not in archive.namelist()
        assert "ksadk.yaml" not in archive.namelist()
        assert archive.read("assets/ksadk.yaml") == b"theme: blue"
        assert b"from custom import tools" in archive.read("entrypoint.py")
        assert "custom.py" in archive.namelist()
    assert builder._load_config() == config


@pytest.mark.parametrize("filename", ["agentengine.yaml", "ksadk.yaml"])
@pytest.mark.parametrize("keep_fingerprint", [True, False])
def test_mcp_zip_rebuilds_legacy_cache_with_deploy_config(
    builder: MCPCodeBuilder, monkeypatch, filename, keep_fingerprint
):
    (builder.project_dir / filename).write_text(
        "name: demo\nenv_vars: {KEY: example-private-value}\n", encoding="utf-8"
    )
    path = builder.build().artifact_path
    with ZipFile(path, "w") as archive:
        archive.write(builder.project_dir / filename, filename)
    if not keep_fingerprint:
        builder._fingerprint_manifest_path(path).unlink()

    rebuilt = builder.build()
    assert rebuilt.success
    with ZipFile(rebuilt.artifact_path) as archive:
        assert filename not in archive.namelist()
        assert "entrypoint.py" in archive.namelist()

    monkeypatch.setattr(builder, "_install_dependencies", lambda _req: pytest.fail("cache miss"))
    assert builder.build().success


@pytest.mark.parametrize("broken", [True, False], ids=["corrupt", "darwin"])
def test_mcp_zip_rebuilds_unusable_cache(builder: MCPCodeBuilder, broken):
    path = builder.build().artifact_path
    if broken:
        path.write_bytes(b"invalid zip")
    else:
        with ZipFile(path, "w") as archive:
            archive.writestr("example.darwin.so", b"")

    result = builder.build()

    assert result.success
    with ZipFile(result.artifact_path) as archive:
        assert "entrypoint.py" in archive.namelist()
        assert "example.darwin.so" not in archive.namelist()


@pytest.mark.parametrize("name", ["a/b", r"a\b", "C:/demo", "我的-工具.1", "q?a", None])
def test_mcp_zip_name_stays_in_build_dir(builder: MCPCodeBuilder, name):
    if name is None:
        name = str(builder.project_dir / "absolute")
    (builder.project_dir / "ksadk.yaml").write_text(
        yaml.safe_dump({"name": name}), encoding="utf-8"
    )

    result = builder.build()

    assert result.success
    assert result.artifact_path.parent == builder.build_dir
    assert not set("/\\:?") & set(result.artifact_path.stem)
    assert result.artifact_path.is_file()


def test_private_upload_and_cache_match_project_and_destination(builder, monkeypatch):
    project = builder.project_dir
    bucket = "example-bucket"
    monkeypatch.setattr(MCPCodeBuilder, "_install_dependencies", lambda *_: True)
    monkeypatch.setattr(MCPCodeBuilder, "_probe_tools_runtime", lambda *_: None)
    monkeypatch.setattr(MCPCodeBuilder, "_iter_bundled_source_files", lambda *_: [])

    async def upload(uploader, path, key):
        assert not uploader.public_read
        assert path.is_file()
        assert uploader.region == "cn-beijing-6"
        assert re.fullmatch(r"mcps/a_b_c/code_[0-9a-f]{32}\.zip", key)
        return f"ks3://{uploader.bucket_name}/{key}"

    monkeypatch.setattr("ksadk.builders.ks3_uploader.KS3Uploader.upload", upload)
    result, reference = asyncio.run(
        _build_code_artifact(
            mcp_path=project,
            mcp_name="a#b/?c",
            ks3_bucket=bucket,
            region="pre-online",
            no_cache=False,
            push=True,
        )
    )
    _persist_mcp_build_metadata(project, result, artifact_type="Code", artifact_reference=reference)
    detection = MCPDetector(str(project)).detect()

    def lookup(region="pre-online", target=bucket):
        return cached_mcp_code(project, detection, region=region, bucket=target)

    assert lookup() == reference
    assert lookup(target="different-bucket") is None
    assert lookup(region="cn-shanghai-2") is None
    monkeypatch.delenv("KS3_BUCKET", raising=False)
    monkeypatch.delenv("KSYUN_ACCOUNT_ID", raising=False)
    assert lookup(target=None) is None
    monkeypatch.setenv("KS3_BUCKET", bucket)
    assert lookup(target=None) == reference
    (project / "server.py").write_text("# changed code\n", encoding="utf-8")
    assert lookup() is None


@pytest.mark.parametrize("content", ["broken", "[]", '{"metadata":{"ks3_path":"ks3://a/b"}}'])
def test_invalid_or_legacy_metadata_is_a_cache_miss(tmp_path, content):
    file = tmp_path / ".agentengine" / "build-metadata.json"
    file.parent.mkdir()
    file.write_text(content, encoding="utf-8")
    assert cached_mcp_code(tmp_path, None, region="pre-online", bucket="a") is None
