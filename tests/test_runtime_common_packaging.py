import importlib
import shutil
import subprocess
import sys
import tarfile
import zipfile
from email.parser import BytesParser
from pathlib import Path

import pytest
import yaml
from packaging.requirements import Requirement

if sys.version_info >= (3, 11):
    tomllib = importlib.import_module("tomllib")
else:
    tomllib = importlib.import_module("tomli")

from ksadk.builders.code_builder import CodeBuilder
from ksadk.builders.container_builder import ContainerBuilder
from ksadk.detection import DetectionResult, FrameworkType

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("streaming", [False, True])
def test_public_native_runtime_without_studio_or_framework_imports(streaming):
    command = [sys.executable, str(REPO_ROOT / "scripts/verify_native_studio_install.py")]
    if streaming:
        command.append("--streaming")
    result = subprocess.run(command, cwd=REPO_ROOT, check=False, text=True,
                            capture_output=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    assert '"storage_selection": "sqlite"' in result.stdout
    assert '"engine": "native"' in result.stdout


def test_legacy_source_only_reference_still_replays_file_tools():
    script = REPO_ROOT / "tests/studio_fixtures/verify_legacy_service.py"
    subprocess.run(
        [sys.executable, str(script), "--streaming"], cwd=REPO_ROOT, check=True, timeout=60
    )


def _build_wheel_in_isolated_source(tmp_path: Path, *, include_static: bool = False) -> Path:
    source_dir = tmp_path / "source"
    wheel_dir = tmp_path / "wheel"
    source_dir.mkdir()
    wheel_dir.mkdir()

    for filename in ("pyproject.toml", "README.md", "LICENSE", "MANIFEST.in"):
        shutil.copy2(REPO_ROOT / filename, source_dir / filename)

    def ignore_generated_files(directory: str, names: list[str]) -> set[str]:
        ignored = {
            name
            for name in names
            if name in {"__pycache__", "build", "dist"}
            or name.endswith(".egg-info")
            or name.endswith((".pyc", ".pyo"))
        }
        if not include_static and Path(directory) == REPO_ROOT / "ksadk" / "server":
            ignored.add("static")
        return ignored

    for package_dir in ("ksadk", "ksadk_runtime_common"):
        shutil.copytree(
            REPO_ROOT / package_dir,
            source_dir / package_dir,
            ignore=ignore_generated_files,
        )

    subprocess.run(
        [
            "uv",
            "build",
            "--wheel",
            "--no-build-logs",
            "--no-create-gitignore",
            "--out-dir",
            str(wheel_dir),
            str(source_dir),
        ],
        cwd=tmp_path,
        check=True,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )

    wheels = list(wheel_dir.glob("ksadk-*.whl"))
    assert len(wheels) == 1
    return wheels[0]


def test_pyproject_uses_in_repo_runtime_common_source_package():
    pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")

    assert "agentengine-runtime-common" not in pyproject
    assert "ksadk_runtime_common*" in pyproject


def test_runtime_common_workspace_router_is_python310_compatible(tmp_path: Path):
    router_source = (
        REPO_ROOT / "ksadk_runtime_common" / "workspace_files" / "router.py"
    ).read_text(encoding="utf-8")
    assert "from datetime import UTC" not in router_source
    assert "datetime.UTC" not in router_source

    from ksadk_runtime_common.workspace_files.router import _isoformat_timestamp

    target = tmp_path / "demo.txt"
    target.write_text("ok", encoding="utf-8")

    assert _isoformat_timestamp(target).endswith("Z")


def test_distributed_python_sources_do_not_use_python311_datetime_utc():
    package_roots = [
        REPO_ROOT / "ksadk",
        REPO_ROOT / "ksadk_runtime_common",
    ]
    offenders: list[str] = []

    for package_root in package_roots:
        for source_path in package_root.rglob("*.py"):
            source = source_path.read_text(encoding="utf-8")
            if "from datetime import UTC" in source or "datetime.UTC" in source:
                offenders.append(str(source_path.relative_to(REPO_ROOT)))

    assert offenders == []


def test_built_wheel_excludes_web_ui_node_modules():
    wheels = sorted((REPO_ROOT / "dist").glob("ksadk-*.whl"))
    if not wheels:
        pytest.skip("dist artifacts not built; run the release build first")
    assert wheels, "请先运行 uv build 生成 dist/ksadk-*.whl"

    with zipfile.ZipFile(wheels[-1]) as archive:
        leaked = [
            name
            for name in archive.namelist()
            if name.startswith("ksadk/server/web-ui/node_modules/")
        ]

    assert leaked == []


def test_built_wheel_excludes_studio_frontend_sources_and_node_modules():
    wheels = sorted((REPO_ROOT / "dist").glob("ksadk-*.whl"))
    if not wheels:
        pytest.skip("dist artifacts not built; run the release build first")
    assert wheels, "请先运行 uv build 生成 dist/ksadk-*.whl"

    with zipfile.ZipFile(wheels[-1]) as archive:
        leaked = [
            name
            for name in archive.namelist()
            if name.startswith(("ksadk/studio/web/", "ksadk/studio/react-ui/"))
        ]

    assert leaked == []


def test_built_wheel_includes_synced_web_static_entrypoint():
    wheels = sorted((REPO_ROOT / "dist").glob("ksadk-*.whl"))
    if not wheels:
        pytest.skip("dist artifacts not built; run the release build first")
    assert wheels, "请先运行 uv build 生成 dist/ksadk-*.whl"

    with zipfile.ZipFile(wheels[-1]) as archive:
        names = set(archive.namelist())

    assert "ksadk/server/static/index.html" in names
    assert any(name.startswith("ksadk/server/static/assets/") for name in names)


def test_built_wheel_includes_only_shared_chat():
    wheels = sorted((REPO_ROOT / "dist").glob("ksadk-*.whl"))
    if not wheels:
        pytest.skip("dist artifacts not built; run the release build first")
    assert wheels, "请先运行 uv build 生成 dist/ksadk-*.whl"

    with zipfile.ZipFile(wheels[-1]) as archive:
        names = set(archive.namelist())
    assert "ksadk/server/static/index.html" in names
    assert "ksadk/cli/cmd_studio.py" in names
    assert not {"ksadk/cli/studio_desktop.py", "ksadk/cli/studio_install.py"} & names
    assert not any(name.startswith("ksadk/studio/") for name in names)


def test_built_sdist_includes_only_shared_chat():
    sdists = sorted((REPO_ROOT / "dist").glob("ksadk-*.tar.gz"))
    if not sdists:
        pytest.skip("dist artifacts not built; run the release build first")
    assert sdists, "请先运行受控构建生成 dist/ksadk-*.tar.gz"

    with tarfile.open(sdists[-1]) as archive:
        names = set(archive.getnames())

    assert any(name.endswith("/ksadk/server/static/index.html") for name in names)
    assert any(name.endswith("/ksadk/cli/cmd_studio.py") for name in names)
    assert not any(name.endswith(("/cli/studio_desktop.py", "/cli/studio_install.py")) for name in names)
    assert not any("/ksadk/studio/" in name for name in names)


def test_release_build_keeps_reviewed_static_without_studio_build():
    makefile = (REPO_ROOT / "Makefile").read_text(encoding="utf-8")
    assert "build-studio-static" not in makefile
    assert "sync-ksadk-web-static" in makefile.split("build-frontend:", 1)[1].split("\n", 1)[0]
    assert "verify-ksadk-web-wheel-static" in makefile
    assert (REPO_ROOT / "scripts/web-assets/ksadk-web-source.json").is_file()


def test_ci_installs_node_before_building_generated_chat_static_assets():
    ci_workflow = (REPO_ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    release_workflow = (REPO_ROOT / ".github/workflows/release-check.yml").read_text(
        encoding="utf-8"
    )

    for workflow, job in [(ci_workflow, "test-adk-matrix"), (release_workflow, "artifacts")]:
        steps = yaml.safe_load(workflow)["jobs"][job]["steps"]
        setup = next(
            index for index, step in enumerate(steps)
            if step.get("uses", "").startswith("actions/setup-node@")
        )
        build = next(
            index for index, step in enumerate(steps)
            if "make build-frontend" in step.get("run", "")
        )
        assert setup < build, f"{job} must install Node before building Studio"


def test_built_wheel_excludes_legacy_web_ui_sources_and_build_outputs():
    wheels = sorted((REPO_ROOT / "dist").glob("ksadk-*.whl"))
    if not wheels:
        pytest.skip("dist artifacts not built; run the release build first")
    assert wheels, "请先运行 uv build 生成 dist/ksadk-*.whl"

    with zipfile.ZipFile(wheels[-1]) as archive:
        leaked = [name for name in archive.namelist() if name.startswith("ksadk/server/web-ui/")]

    assert leaked == []


def test_pyproject_keeps_generated_static_as_package_data():
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))

    package_data = pyproject["tool"]["setuptools"]["package-data"]["ksadk"]
    assert "server/static/**/*" in package_data
    assert "studio/static/**/*" not in package_data
    assert all("server/web-ui" not in entry for entry in package_data)


def test_pyproject_excludes_non_python_frontend_sources_from_package_discovery():
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))

    package_find = pyproject["tool"]["setuptools"]["packages"]["find"]
    assert "ksadk.server.web-ui*" in package_find["exclude"]
    assert "ksadk.studio*" in package_find["exclude"]
    assert "ksadk.studio.web*" not in package_find["exclude"]


def test_retired_react_tree_is_not_a_build_input():
    assert not (REPO_ROOT / "ksadk/studio/react-ui").exists()
    assert "studio/react-ui" not in (REPO_ROOT / ".github/workflows/ci.yml").read_text()


def test_pyproject_declares_python_multipart_for_local_web_ui_uploads():
    pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")

    assert "python-multipart>=0.0.9,<1.0.0" in pyproject


def test_pyproject_declares_python_socks_for_openclaw_gateway_proxy_support():
    pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")

    assert "python-socks>=2.7.1,<3.0.0" in pyproject


def test_pyproject_declares_tomli_for_python310_plugin_package_parsing():
    project = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))[
        "project"
    ]
    requirements = [Requirement(item) for item in project["dependencies"]]
    tomli = next(item for item in requirements if item.name == "tomli")

    assert str(tomli.specifier) == ">=2.0.0"
    assert tomli.marker is not None
    assert str(tomli.marker) == 'python_version < "3.11"'


def test_pyproject_declares_kingsoftcloud_sdk_as_default_dependency():
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))

    assert "kingsoftcloud-sdk-python>=1.5.8.94" in pyproject["project"]["dependencies"]


def test_pyproject_declares_asyncpg_for_postgres_session_backend():
    pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")

    assert "asyncpg>=0.30.0,<1.0.0" in pyproject


def test_pyproject_declares_greenlet_for_adk_database_session_backend():
    pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")

    assert "greenlet>=1.0.0" in pyproject


def test_pyproject_declares_validated_framework_dependency_windows():
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    dependencies = pyproject["project"]["dependencies"]
    optional_dependencies = pyproject["project"]["optional-dependencies"]

    assert "fastapi>=0.100.0,<1.0.0" in dependencies
    # Studio 是基础入口；ADK 本体必须随基础包安装，额外生成依赖仍保持在 [adk]。
    assert "google-adk>=1.34.0,<3.0.0" in dependencies
    assert any(item.startswith("litellm>=") for item in optional_dependencies["adk"])
    # Native Studio 不导入框架；兼容 Runtime 仍使用默认 LangGraph。
    assert "langchain>=1.3.14,<2.0.0" in optional_dependencies["langchain"]
    assert "langchain-core>=1.5.0,<2.0.0" in optional_dependencies["langchain"]
    assert "langgraph==1.2.15" in dependencies
    for extra in ("langgraph", "deepagents"):
        assert "langgraph==1.2.15" in optional_dependencies[extra]
    assert (
        "deepagents>=0.6.8,<1.0.0; python_version >= '3.11'" in optional_dependencies["deepagents"]
    )
    assert "fastapi>=0.100.0,<0.124.0" not in dependencies


def test_pyproject_makes_langchain_openai_framework_optional():
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    dependencies = pyproject["project"]["dependencies"]
    optional_dependencies = pyproject["project"]["optional-dependencies"]

    mandatory_names = {Requirement(dependency).name for dependency in dependencies}
    assert "langchain-openai" not in mandatory_names

    for extra in ("langchain", "langgraph", "deepagents"):
        assert "langchain-openai>=1.4.0,<2.0.0" in optional_dependencies[extra]


def test_built_wheel_makes_langchain_openai_framework_optional(tmp_path: Path):
    wheel_path = _build_wheel_in_isolated_source(tmp_path)

    with zipfile.ZipFile(wheel_path) as archive:
        metadata_path = next(
            name for name in archive.namelist() if name.endswith(".dist-info/METADATA")
        )
        metadata = BytesParser().parsebytes(archive.read(metadata_path))

    from ksadk.version import VERSION
    assert metadata["Version"] == VERSION
    requirements = [Requirement(raw) for raw in metadata.get_all("Requires-Dist", [])]
    assert all(
        requirement.name not in {
            "langchain", "langchain-core",
            "langchain-openai",
        } or requirement.marker is not None
        for requirement in requirements
    )
    assert any(
        requirement.name == "langgraph" and requirement.marker is None
        and str(requirement.specifier) == "==1.2.15"
        for requirement in requirements
    )

    for extra in ("langchain", "langgraph", "deepagents"):
        matching_requirements = [
            requirement
            for requirement in requirements
            if requirement.name == "langchain-openai"
            and str(requirement.specifier) == "<2.0.0,>=1.4.0"
            and str(requirement.marker) == f'extra == "{extra}"'
        ]
        assert matching_requirements


def test_repo_root_dockerignore_excludes_local_build_artifacts():
    dockerignore = (REPO_ROOT / ".dockerignore").read_text(encoding="utf-8")

    for entry in [".git", ".venv", "dist", "build", "__pycache__"]:
        assert entry in dockerignore


def test_makefile_delegates_runtime_image_builds_to_agentengine_images_repo():
    makefile = (REPO_ROOT / "Makefile").read_text(encoding="utf-8")

    assert "AGENTENGINE_IMAGES_DIR ?= ../agentengine-images" in makefile
    assert '$(MAKE) -C "$(AGENTENGINE_IMAGES_DIR)" $@' in makefile
    assert "-f deploy/openclaw/Dockerfile" not in makefile
    assert "-f deploy/hermes/Dockerfile" not in makefile


def test_runtime_templates_initialize_tracing_for_otlp_envs(tmp_path: Path):
    detection_result = DetectionResult(
        type=FrameworkType.LANGGRAPH,
        name="demo_agent",
        entry_point="demo_agent/agent.py",
        package_path=str(tmp_path / "demo_agent"),
        agent_variable="root_agent",
    )
    templates = [
        CodeBuilder(tmp_path)._generate_entrypoint(detection_result),
        ContainerBuilder(tmp_path)._generate_entrypoint(detection_result, "demo_agent"),
    ]

    for source in templates:
        compile(source, "entrypoint.py", "exec")
        normalized_source = " ".join(source.split())

        assert "OTEL_EXPORTER_OTLP_ENDPOINT" in source
        assert "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT" in source
        assert "OTEL_EXPORTER_OTLP_HEADERS" in source
        assert "OTEL_EXPORTER_OTLP_TRACES_HEADERS" in source
        assert "CLOUD_MONITOR_APP_KEY" in source
        assert "CLOUD_MONITOR_OTLP_ENDPOINT" in source
        assert "CLOUD_MONITOR_OTLP_TRACES_ENDPOINT" in source
        assert "CLOUD_MONITOR_OTLP_HEADERS" in source
        assert "CLOUD_MONITOR_OTLP_TRACES_HEADERS" in source
        assert "CLOUD_MONITOR_LANGFUSE_PUBLIC_KEY" not in source
        assert "CLOUD_MONITOR_LANGFUSE_SECRET_KEY" not in source
        assert "CLOUD_MONITOR_LANGFUSE_HOST" not in source
        assert "CLOUD_MONITOR_OTLP_ENABLED" not in source
        assert "use_callback_only" not in source
        assert "has_cloud_monitor_langfuse" not in source
        assert (
            'os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT") '
            'or os.environ.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT")'
        ) in normalized_source
        assert "setup_tracing()" in source


def test_image_dependency_matches_ocr_build_and_handles_png(monkeypatch):
    from io import BytesIO
    from types import SimpleNamespace

    from PIL import Image

    from ksadk.conversations.attachments import _perform_tesseract_ocr
    from ksadk.toolsets.sandbox import _image_variation_metrics

    project = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text())["project"]
    spec = next(req for req in project["dependencies"] if req.startswith("pillow"))
    assert spec in CodeBuilder.BUNDLED_KSADK_ATTACHMENT_OCR_RUNTIME_REQUIREMENTS
    assert "12.3.0" not in Requirement(spec).specifier
    assert "13.0.0" in Requirement(spec).specifier
    stream = BytesIO()
    Image.new("RGB", (8, 4), "white").save(stream, format="PNG")
    data = stream.getvalue()
    assert _image_variation_metrics(data)["visually_uniform"]

    def recognize(image, lang):
        image.load()
        assert image.size == (8, 4)
        return " sample "

    monkeypatch.setitem(sys.modules, "pytesseract", SimpleNamespace(image_to_string=recognize))
    assert _perform_tesseract_ocr(data) == "sample"
    assert _perform_tesseract_ocr(b"invalid image") == ""


@pytest.mark.parametrize("version", ["3.12", "3.13", "3.14"])
def test_ocr_dependencies_match_the_target_interpreter(version):
    project = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text())["project"]
    requirements = CodeBuilder.BUNDLED_KSADK_ATTACHMENT_OCR_RUNTIME_REQUIREMENTS
    assert set(requirements) <= set(project["dependencies"])
    names = {
        req.name
        for spec in requirements
        if (req := Requirement(spec)).marker is None
        or req.marker.evaluate({"python_version": version})
    }
    if version == "3.12":
        assert names == {"rapidocr-onnxruntime", "pillow"}
    else:
        assert names == {"rapidocr", "onnxruntime", "pillow"}


def test_ocr_preserves_output_with_either_onnx_adapter(monkeypatch):
    from types import SimpleNamespace

    from ksadk.conversations.attachments import perform_ocr

    legacy = SimpleNamespace(RapidOCR=lambda: lambda raw: ([[[], " lot "], [[], "73"]], []))
    modern = SimpleNamespace(
        RapidOCR=lambda **kwargs: lambda raw: SimpleNamespace(txts=(" lot ", "", "73"))
    )
    expected = {"text": "lot\n73", "engine": "rapidocr_onnxruntime"}
    for old, new in ((legacy, None), (None, modern)):
        monkeypatch.setitem(sys.modules, "rapidocr_onnxruntime", old)
        monkeypatch.setitem(sys.modules, "rapidocr", new)
        assert perform_ocr(b"sample", "image/png", "receipt.png") == expected


def test_rapidocr_empty_output_keeps_the_existing_fallback(monkeypatch):
    from types import SimpleNamespace

    from ksadk.conversations import attachments

    monkeypatch.setitem(sys.modules, "rapidocr_onnxruntime", None)
    module = SimpleNamespace(RapidOCR=lambda **kwargs: lambda raw: SimpleNamespace(txts=None))
    monkeypatch.setitem(sys.modules, "rapidocr", module)
    monkeypatch.setattr(attachments, "_perform_tesseract_ocr", lambda _: "fallback")
    assert attachments.perform_ocr(b"sample", "image/png", "receipt.png")["text"] == "fallback"
