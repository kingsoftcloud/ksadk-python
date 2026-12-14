"""BUILD-INFO 来源清单测试:zip 里 vendored ksadk 的来源/commit/指纹可追溯。"""

import importlib.metadata as importlib_metadata
import json
import zipfile
from pathlib import Path

import pytest

from ksadk.builders.code_builder import (
    BUILD_INFO_ARCNAME,
    BUILD_INFO_SCHEMA,
    DEPLOYMENT_CONTRACT_ARCNAME,
    _bundled_kernel_contract_digest,
    read_code_deployment_contract,
    _bundled_content_fingerprint,
    _is_release_like_source,
    _package_provenance,
    build_bundled_source_manifest,
)


def _touch(path: Path, content: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def test_bundled_content_fingerprint_is_deterministic(tmp_path):
    pkg = tmp_path / "pkg"
    files = [
        ("b.py", _touch(pkg / "b.py", b"b1")),
        ("a.py", _touch(pkg / "a.py", b"a1")),
    ]
    first = _bundled_content_fingerprint(files)
    # 顺序变化不影响指纹
    assert _bundled_content_fingerprint(list(reversed(files))) == first
    # 内容变化指纹变化
    files[0][1].write_bytes(b"b2")
    assert _bundled_content_fingerprint(files) != first


def test_build_bundled_source_manifest_shape(tmp_path, monkeypatch):
    pkg = tmp_path / "ksadk"
    files = [
        ("__init__.py", _touch(pkg / "__init__.py", b"")),
        ("a2a/routes.py", _touch(pkg / "a2a" / "routes.py", b"x")),
    ]
    def no_distribution(name):
        raise importlib_metadata.PackageNotFoundError(name)

    # This is a synthetic package; the host SDK's installation provenance is
    # unrelated to its manifest shape.
    monkeypatch.setattr(importlib_metadata, "distribution", no_distribution)
    manifest = build_bundled_source_manifest({"ksadk": pkg}, [("ksadk", r, p) for r, p in files])

    assert manifest["schema"] == BUILD_INFO_SCHEMA
    assert "built_at" in manifest
    info = manifest["packages"]["ksadk"]
    assert info["file_count"] == 2
    assert info["source_dir"] == str(pkg)
    assert len(info["content_fingerprint_sha256"]) == 64
    assert info["source_type"] == "unknown"


def test_package_provenance_reads_dist_info(monkeypatch, tmp_path):
    class _FakeDist:
        version = "0.8.1"

        def read_text(self, name):
            if name == "INSTALLER":
                return "pip\n"
            if name == "direct_url.json":
                return None
            return None

    monkeypatch.setattr(importlib_metadata, "distribution", lambda name: _FakeDist())

    info = _package_provenance("ksadk", tmp_path)
    assert info["dist_version"] == "0.8.1"
    assert info["installer"] == "pip"
    # 无 direct_url 时视为 index 安装的正式 dist
    assert info["source_type"] == "installed-dist"
    assert _is_release_like_source(info)


@pytest.mark.parametrize("direct_url, expected, release_like", [
    (None, "installed-dist", True),
    (
        {"url": "file:///fixture/ksadk-python", "dir_info": {"editable": True}},
        "editable-install",
        False,
    ),
    (
        {"url": "file:///fixture/ksadk.whl", "archive_info": {"hash": "sha256=abc"}},
        "local-wheel",
        False,
    ),
    (
        {"url": "https://packages.example/ksadk.whl", "archive_info": {"hash": "sha256=abc"}},
        "remote-dist",
        True,
    ),
])
def test_package_provenance_uses_owning_distribution(
    monkeypatch, tmp_path, direct_url, expected, release_like
):
    """A top-level package uses the metadata of its owning distribution."""

    class _FakeDist:
        version = "0.8.9"

        def read_text(self, name):
            if name == "INSTALLER":
                return "pip\n"
            if name == "direct_url.json" and direct_url is not None:
                return json.dumps(direct_url)
            return None

    def distribution(name):
        if name == "ksadk_runtime_common":
            raise importlib_metadata.PackageNotFoundError(name)
        if name == "ksadk":
            return _FakeDist()
        raise AssertionError(f"unexpected distribution: {name}")

    monkeypatch.setattr(importlib_metadata, "distribution", distribution)
    monkeypatch.setattr(
        importlib_metadata,
        "packages_distributions",
        lambda: {"ksadk_runtime_common": ["ksadk", "ksadk"]},
    )

    info = _package_provenance("ksadk_runtime_common", tmp_path)
    assert info["dist_version"] == "0.8.9"
    assert info["installer"] == "pip"
    assert info["source_type"] == expected
    assert _is_release_like_source(info) is release_like


@pytest.mark.parametrize("owners", [[], ["ksadk", "unrelated-dist"]])
def test_package_provenance_requires_a_unique_owning_distribution(
    monkeypatch, tmp_path, owners
):
    def missing_distribution(name):
        raise importlib_metadata.PackageNotFoundError(name)

    monkeypatch.setattr(importlib_metadata, "distribution", missing_distribution)
    monkeypatch.setattr(
        importlib_metadata,
        "packages_distributions",
        lambda: {"ksadk_runtime_common": owners},
    )

    info = _package_provenance("ksadk_runtime_common", tmp_path)
    assert info["dist_version"] is None
    assert info["source_type"] == "unknown"
    assert not _is_release_like_source(info)


def test_package_provenance_owner_lookup_failure_is_nonfatal(monkeypatch, tmp_path):
    def missing_distribution(name):
        raise importlib_metadata.PackageNotFoundError(name)

    def broken_packages_distributions():
        raise RuntimeError("broken package metadata")

    monkeypatch.setattr(importlib_metadata, "distribution", missing_distribution)
    monkeypatch.setattr(
        importlib_metadata,
        "packages_distributions",
        broken_packages_distributions,
    )

    info = _package_provenance("ksadk_runtime_common", tmp_path)
    assert info["source_type"] == "unknown"


def test_package_provenance_detects_editable(monkeypatch, tmp_path):
    class _FakeDist:
        version = "0.8.1"

        def read_text(self, name):
            if name == "INSTALLER":
                return "pip\n"
            if name == "direct_url.json":
                return json.dumps(
                    {"url": "file:///Users/dev/ksadk-python", "dir_info": {"editable": True}}
                )
            return None

    monkeypatch.setattr(importlib_metadata, "distribution", lambda name: _FakeDist())

    info = _package_provenance("ksadk", tmp_path)
    assert info["source_type"] == "editable-install"
    assert not _is_release_like_source(info)


def test_package_provenance_without_dist(monkeypatch, tmp_path):
    def _raise(name):
        raise importlib_metadata.PackageNotFoundError(name)

    monkeypatch.setattr(importlib_metadata, "distribution", _raise)
    info = _package_provenance("ksadk", tmp_path)
    assert info["dist_version"] is None
    assert info["source_type"] == "unknown"
    assert not _is_release_like_source(info)


def test_package_provenance_uses_original_git_reader(monkeypatch, tmp_path):
    from ksadk.builders import code_builder

    def missing_distribution(name):
        raise importlib_metadata.PackageNotFoundError(name)

    monkeypatch.setattr(importlib_metadata, "distribution", missing_distribution)
    monkeypatch.setattr(code_builder, "_git_provenance", lambda root: {"commit": "fixture"})
    assert code_builder._package_provenance("ksadk", tmp_path)["git"] == {"commit": "fixture"}


def test_zip_contains_build_info(tmp_path, monkeypatch):
    """端到端:打包出的 zip 必须带 ksadk/BUILD-INFO.json 且指纹可复算。"""

    from ksadk.builders.code_builder import CodeBuilder

    builder = CodeBuilder.__new__(CodeBuilder)
    # 最小化构造:只需要 _bundled_source_package_roots / _iter_bundled_source_files /
    # _should_skip_ksadk_relative_path 可用
    pkg = tmp_path / "ksadk"
    common = tmp_path / "ksadk_runtime_common"
    _touch(pkg / "__init__.py", b"")
    routes = _touch(pkg / "a2a" / "routes.py", b"routes-content")
    provider_entry = _touch(
        pkg / "plugins/providers/bundles/ksadk-dsh-companion-host/index.mjs",
        b"import { client } from './client.mjs'; export { client };",
    )
    provider_client = _touch(
        pkg / "plugins/providers/bundles/ksadk-dsh-companion-host/client.mjs",
        b"export const client = {};",
    )
    _touch(common / "__init__.py", b"")

    monkeypatch.setattr(
        CodeBuilder,
        "_bundled_source_package_roots",
        lambda self: {"ksadk": pkg, "ksadk_runtime_common": common},
    )

    bundled = list(builder._iter_bundled_source_files())
    manifest = build_bundled_source_manifest(builder._bundled_source_package_roots(), bundled)

    zip_path = tmp_path / "code.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for package_name, relative, file_path in bundled:
            zf.write(file_path, f"{package_name}/{relative}")
        zf.writestr(
            BUILD_INFO_ARCNAME,
            json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        )

    with zipfile.ZipFile(zip_path) as zf:
        names = set(zf.namelist())
        assert BUILD_INFO_ARCNAME in names
        payload = json.loads(zf.read(BUILD_INFO_ARCNAME))

    assert payload["schema"] == BUILD_INFO_SCHEMA
    ksadk_info = payload["packages"]["ksadk"]
    assert ksadk_info["file_count"] == 4
    # 用同一函数对 zip 内文件复算,验证可追溯
    rel_files = [(r, p) for n, r, p in bundled if n == "ksadk"]
    assert ksadk_info["content_fingerprint_sha256"] == _bundled_content_fingerprint(rel_files)
    assert payload["packages"]["ksadk_runtime_common"]["file_count"] == 1
    assert "ksadk/a2a/routes.py" in names
    with zipfile.ZipFile(zip_path) as zf:
        for asset in (provider_entry, provider_client):
            assert zf.read("ksadk/" + asset.relative_to(pkg).as_posix()) == asset.read_bytes()


def test_deployment_contract_is_read_only_from_the_built_zip(tmp_path):
    path = tmp_path / "code.zip"
    declaration = {
        "schema": "ksadk-code-deployment/v1",
        "command": ["ksadk", "web", "/app/code"],
        "agentKernelContractDigest": "a" * 64,
    }
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(DEPLOYMENT_CONTRACT_ARCNAME, json.dumps(declaration))
    assert read_code_deployment_contract(path) == declaration
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("entrypoint.py", "pass")
    assert read_code_deployment_contract(path) is None


def test_deployment_digest_comes_from_bundled_source(tmp_path):
    source = _touch(
        tmp_path / "ksadk/kernel/contract_fingerprints.py",
        b"AGENT_KERNEL_V1_AGGREGATE_DIGEST = ('b' * 64)\n",
    )
    # Only a literal declaration is accepted; no packaged Python is executed.
    files = [("ksadk", "kernel/contract_fingerprints.py", source)]
    assert _bundled_kernel_contract_digest(files) is None
    source.write_text("AGENT_KERNEL_V1_AGGREGATE_DIGEST = ('b" + "b" * 63 + "')\n")
    assert _bundled_kernel_contract_digest(files) == "b" * 64


@pytest.mark.parametrize("url, archive, expected, release_like", [
    ("file:///fixture/ksadk.whl", {"hash": "sha256=" + "a" * 64}, "local-wheel", False),
    ("https://packages.example/ksadk.whl", {"hash": "sha256=" + "a" * 64}, "remote-dist", True),
    ("file:///fixture/source", {}, "local-path", False),
])
def test_package_provenance_direct_sources(monkeypatch, tmp_path, url, archive, expected, release_like):
    class Distribution:
        version = "0.8.7"

        def read_text(self, name):
            if name == "direct_url.json":
                return json.dumps({"url": url, "archive_info": archive})
            if name == "INSTALLER":
                return "pip"
            return None

    monkeypatch.setattr(importlib_metadata, "distribution", lambda name: Distribution())
    info = _package_provenance("ksadk", tmp_path)
    assert info["source_type"] == expected
    assert _is_release_like_source(info) is release_like
