import ast
from types import SimpleNamespace

import pytest

from ksadk.builders import container_builder
from ksadk.builders.code_builder import CodeBuilder
from ksadk.builders.container_builder import ContainerBuilder
from ksadk.builders.mcp_builder import MCPCodeBuilder
from ksadk.deployment.manager import K8sDeployer
from ksadk.detection import DetectionResult, FrameworkType


def _detection_result(framework: str):
    return SimpleNamespace(type=SimpleNamespace(value=framework))


def _full_detection_result(framework_type: FrameworkType):
    return DetectionResult(
        type=framework_type,
        name="demo_agent",
        entry_point="demo_agent/agent.py",
        package_path="/tmp/demo_agent",
        agent_variable="root_agent",
    )


def test_ensure_docker_running_prints_windows_docker_desktop_hint(monkeypatch, capsys):
    monkeypatch.setattr(container_builder.shutil, "which", lambda _name: "/usr/bin/docker")
    monkeypatch.setattr(container_builder.platform, "system", lambda: "Windows")
    monkeypatch.setattr(
        container_builder.subprocess,
        "run",
        lambda *_args, **_kwargs: SimpleNamespace(returncode=1),
    )

    assert container_builder.ensure_docker_running() is False
    output = capsys.readouterr().out
    assert "Docker Desktop" in output
    assert "systemctl" not in output


def test_code_builder_prefers_user_pins_over_base_requirements(tmp_path):
    (tmp_path / "requirements.txt").write_text(
        "fastapi==0.121.2\nuvicorn==0.38.0\npython-dotenv==1.2.1\n",
        encoding="utf-8",
    )
    builder = CodeBuilder(tmp_path)

    deps = builder._build_requirements_list(_detection_result("langgraph"))

    assert "fastapi==0.121.2" in deps
    assert "uvicorn==0.38.0" in deps
    assert "python-dotenv==1.2.1" in deps
    assert "fastapi>=0.100.0" not in deps
    assert "uvicorn>=0.23.0" not in deps
    assert "python-dotenv>=1.0.0" not in deps


def test_container_builder_prefers_user_pins_over_base_requirements(tmp_path):
    (tmp_path / "requirements.txt").write_text(
        "fastapi==0.121.2\nuvicorn==0.38.0\npython-dotenv==1.2.1\n",
        encoding="utf-8",
    )
    builder = ContainerBuilder(tmp_path)

    deps = builder._generate_requirements(
        _detection_result("langgraph"),
        tmp_path,
    ).splitlines()

    assert "fastapi==0.121.2" in deps
    assert "uvicorn==0.38.0" in deps
    assert "python-dotenv==1.2.1" in deps
    assert "fastapi>=0.100.0" not in deps
    assert "uvicorn>=0.23.0" not in deps
    assert "python-dotenv>=1.0.0" not in deps


def test_plain_langgraph_code_build_includes_a2ui_validator_without_generation_tools(tmp_path):
    (tmp_path / "requirements.txt").write_text("langgraph\n", encoding="utf-8")
    deps = CodeBuilder(tmp_path)._build_requirements_list(_detection_result("langgraph"))

    assert "a2ui-core==0.3.0" in deps
    assert not any(dep.startswith(("copilotkit", "ag-ui-a2ui-toolkit")) for dep in deps)


def test_plain_langgraph_image_build_includes_a2ui_validator_without_generation_tools(tmp_path):
    (tmp_path / "requirements.txt").write_text("langgraph\n", encoding="utf-8")
    deps = ContainerBuilder(tmp_path)._generate_requirements(
        _detection_result("langgraph"), tmp_path,
    ).splitlines()

    assert "a2ui-core==0.3.0" in deps
    assert not any(dep.startswith(("copilotkit", "ag-ui-a2ui-toolkit")) for dep in deps)


@pytest.mark.parametrize("builder_type", [CodeBuilder, ContainerBuilder])
@pytest.mark.parametrize("framework", ["langgraph", "adk"])
def test_builders_include_postgres_checkpoint_dependencies_for_langgraph(
    tmp_path, builder_type, framework,
):
    builder = builder_type(tmp_path)
    if builder_type is CodeBuilder:
        deps = builder._build_requirements_list(_detection_result(framework))
    else:
        deps = builder._generate_requirements(_detection_result(framework), tmp_path).splitlines()

    for requirement in CodeBuilder.BUNDLED_KSADK_LANGGRAPH_POSTGRES_REQUIREMENTS:
        assert (requirement in deps) is (framework == "langgraph")


def test_mcp_builder_prefers_user_pins_over_base_requirements(tmp_path):
    (tmp_path / "requirements.txt").write_text(
        "uvicorn==0.38.0\npython-dotenv==1.2.1\n",
        encoding="utf-8",
    )
    builder = MCPCodeBuilder(tmp_path)
    builder.build_dir.mkdir(parents=True, exist_ok=True)

    requirements_path = builder._prepare_mcp_requirements(SimpleNamespace())
    deps = requirements_path.read_text(encoding="utf-8").splitlines()

    assert "uvicorn==0.38.0" in deps
    assert "python-dotenv==1.2.1" in deps
    assert "uvicorn>=0.23.0" not in deps
    assert "python-dotenv>=1.0.0" not in deps


def test_code_builder_omits_bundled_ksadk_package_from_runtime_requirements(tmp_path):
    (tmp_path / "requirements.txt").write_text(
        "fastapi==0.121.2\nksadk==0.4.0\n",
        encoding="utf-8",
    )
    builder = CodeBuilder(tmp_path)

    deps = builder._build_requirements_list(_detection_result("langgraph"))

    assert "fastapi==0.121.2" in deps
    assert "ksadk==0.4.0" not in deps
    assert all(not dep.startswith("ksadk") for dep in deps)
    assert "a2a-sdk[fastapi]==1.1.0" in deps
    assert "requests-aws4auth>=1.2.0" in deps


def test_code_builder_preserves_agui_extra_dependencies_for_bundled_ksadk(tmp_path):
    (tmp_path / "requirements.txt").write_text(
        "ksadk[langgraph,skills,agui]==0.7.0\n",
        encoding="utf-8",
    )
    builder = CodeBuilder(tmp_path)

    deps = builder._build_requirements_list(_detection_result("langgraph"))

    assert all(not dep.startswith("ksadk") for dep in deps)
    assert "ag-ui-protocol==1.0.0" in deps
    assert "ag-ui-langgraph[fastapi]==0.0.47" in deps
    assert "ag-ui-a2ui-toolkit==0.0.4" in deps
    assert "copilotkit==0.1.96" in deps


def test_container_builder_omits_bundled_ksadk_package_from_runtime_requirements(tmp_path):
    (tmp_path / "requirements.txt").write_text(
        "fastapi==0.121.2\nksadk==0.4.0\n",
        encoding="utf-8",
    )
    builder = ContainerBuilder(tmp_path)

    deps = builder._generate_requirements(
        _detection_result("langgraph"),
        tmp_path,
    ).splitlines()

    assert "fastapi==0.121.2" in deps
    assert "ksadk==0.4.0" not in deps
    assert all(not dep.startswith("ksadk") for dep in deps)
    assert "a2a-sdk[fastapi]==1.1.0" in deps
    assert "requests-aws4auth>=1.2.0" in deps


def test_container_builder_preserves_agui_extra_dependencies_for_bundled_ksadk(tmp_path):
    (tmp_path / "requirements.txt").write_text(
        "ksadk[langgraph,skills,agui]==0.7.0\n",
        encoding="utf-8",
    )
    builder = ContainerBuilder(tmp_path)

    deps = builder._generate_requirements(
        _detection_result("langgraph"),
        tmp_path,
    ).splitlines()

    assert all(not dep.startswith("ksadk") for dep in deps)
    assert "ag-ui-protocol==1.0.0" in deps
    assert "ag-ui-langgraph[fastapi]==0.0.47" in deps
    assert "ag-ui-a2ui-toolkit==0.0.4" in deps
    assert "copilotkit==0.1.96" in deps


@pytest.mark.parametrize("builder_type", [CodeBuilder, ContainerBuilder])
@pytest.mark.parametrize("sdk_requirement", [
    "ksadk[agui]==0.8.5",
    "ksadk[all]==0.8.5",
    "ksadk[all] @ file:///tmp/vendor/ksadk-0.8.5-py3-none-any.whl",
    "./vendor/ksadk-0.8.5-py3-none-any.whl[agui]",
    "./vendor/ksadk-0.8.5-py3-none-any.whl[all]",
])
def test_builders_expand_agui_and_all_without_installing_bundled_sdk(
    tmp_path, builder_type, sdk_requirement,
):
    (tmp_path / "requirements.txt").write_text(
        f"{sdk_requirement}\nlanggraph\n./vendor/business-1.0-py3-none-any.whl\n",
        encoding="utf-8",
    )
    builder = builder_type(tmp_path)
    if builder_type is CodeBuilder:
        deps = builder._build_requirements_list(_detection_result("langgraph"))
    else:
        deps = builder._generate_requirements(_detection_result("langgraph"), tmp_path).splitlines()

    assert sdk_requirement not in deps
    assert set(CodeBuilder.BUNDLED_AGUI_RUNTIME_REQUIREMENTS) <= set(deps)
    assert "langgraph==1.2.15" in deps
    assert "./vendor/business-1.0-py3-none-any.whl" in deps
    assert not any(dep.startswith(("pytest", "deepeval", "openai-codex")) for dep in deps)


@pytest.mark.parametrize("builder_type", [CodeBuilder, ContainerBuilder])
def test_builders_keep_framework_and_agui_pins_with_user_constraints(tmp_path, builder_type):
    (tmp_path / "requirements.txt").write_text(
        "ksadk[agui]\nlanggraph==1.2.9\nag-ui-protocol==0.1.19\n",
        encoding="utf-8",
    )
    builder = builder_type(tmp_path)
    if builder_type is CodeBuilder:
        deps = builder._build_requirements_list(_detection_result("langgraph"))
    else:
        deps = builder._generate_requirements(_detection_result("langgraph"), tmp_path).splitlines()

    # Keep incompatible user pins visible so pip rejects them instead of
    # silently installing an SDK/framework combination we did not validate.
    assert "langgraph==1.2.9" in deps
    assert "langgraph==1.2.15" in deps
    assert "ag-ui-protocol==0.1.19" in deps
    assert "ag-ui-protocol==1.0.0" in deps


def test_code_builder_bundles_attachment_runtime_requirements_without_optional_backends(tmp_path):
    builder = CodeBuilder(tmp_path)

    deps = builder._build_requirements_list(_detection_result("langgraph"))

    assert "pypdf>=6.0.0" in deps
    assert "beautifulsoup4>=4.12.0" in deps
    assert not set(CodeBuilder.BUNDLED_KSADK_ATTACHMENT_OCR_RUNTIME_REQUIREMENTS) & set(deps)
    assert "pillow>=13.0.0,<14.0.0" not in deps
    assert set(CodeBuilder.BUNDLED_KSADK_MCP_RUNTIME_REQUIREMENTS) <= set(deps)
    assert set(CodeBuilder.BUNDLED_KSADK_POSTGRES_SESSION_REQUIREMENTS) <= set(deps)
    assert "boto3==1.40.61" not in deps
    assert "SQLAlchemy==2.0.44" not in deps
    assert "psycopg[binary]==3.3.0" not in deps
    assert "psycopg-pool==3.3.0" not in deps
    assert "pandas==2.2.2" not in deps
    assert "openpyxl==3.1.5" not in deps
    assert "xlrd==2.0.2" not in deps
    assert "python-pptx==1.0.2" not in deps
    assert "docx2python==3.5.0" not in deps


def test_code_builder_includes_mcp_runtime_when_project_uses_langchain_mcp_adapter(tmp_path):
    """项目 import langchain-mcp-adapters 时要带上 MCP runtime 依赖。

    2026-11-18 变更：`mcp>=1.1.0` → `mcp>=2.3.0`，并**移除**
    `langchain-mcp-adapters`——它 pin `mcp<2.0.0`，会把用户项目拉回 mcp 1.x。
    用户需要 LangChain 工具适配时自行安装。
    """
    (tmp_path / "agent.py").write_text(
        "from langchain_mcp_adapters.client import MultiServerMCPClient\n",
        encoding="utf-8",
    )
    builder = CodeBuilder(tmp_path)

    deps = builder._build_requirements_list(_detection_result("langgraph"))

    assert "mcp>=2.3.0" in deps
    # 不能再注入会反向锁死 mcp 1.x 的包
    assert not any(dep.startswith("langchain-mcp-adapters") for dep in deps), (
        "langchain-mcp-adapters 会 pin mcp<2，必须移除"
    )


def test_code_builder_includes_mcp_runtime_when_env_declares_mcp_servers(tmp_path):
    (tmp_path / ".env").write_text(
        'KSADK_MCP_SERVERS=[{"name":"demo","url":"http://mcp"}]\n', encoding="utf-8"
    )
    builder = CodeBuilder(tmp_path)

    deps = builder._build_requirements_list(_detection_result("langgraph"))

    assert "mcp>=2.3.0" in deps
    assert not any(dep.startswith("langchain-mcp-adapters") for dep in deps)


@pytest.mark.parametrize("builder_type", ["code", "container"])
@pytest.mark.parametrize("config_name", ["agentengine.yaml", "ksadk.yaml"])
def test_builders_include_mcp_for_oauth_declarations_without_direct_imports(
    tmp_path, builder_type, config_name
):
    (tmp_path / config_name).write_text(
        "framework: langgraph\n"
        "mcp_servers:\n"
        "  - name: cloud\n"
        "    url: https://mcp.example/mcp\n"
        "    auth_mode: oauth\n"
        "    oauth: {scopes: [read]}\n",
        encoding="utf-8",
    )
    (tmp_path / "agent.py").write_text(
        "from ksadk.mcp_runtime.oauth import call_mcp_tool\n", encoding="utf-8"
    )
    detection = _detection_result("langgraph")
    if builder_type == "code":
        deps = CodeBuilder(tmp_path)._build_requirements_list(detection)
    else:
        deps = ContainerBuilder(tmp_path)._generate_requirements(detection, tmp_path).splitlines()

    assert "mcp>=2.3.0" in deps


def test_code_builder_does_not_include_mcp_runtime_for_empty_mcp_servers(tmp_path):
    (tmp_path / ".env").write_text("KSADK_MCP_SERVERS=[]\n", encoding="utf-8")
    builder = CodeBuilder(tmp_path)

    deps = builder._build_requirements_list(_detection_result("adk"))

    assert "mcp>=2.3.0" not in deps
    assert not any(dep.startswith("langchain-mcp-adapters") for dep in deps)


def test_code_builder_ignores_cached_build_files_when_detecting_optional_imports(tmp_path):
    cached_dir = tmp_path / ".agentengine" / "code_build" / "old"
    cached_dir.mkdir(parents=True)
    (cached_dir / "agent.py").write_text(
        "from langchain_mcp_adapters.client import MultiServerMCPClient\n",
        encoding="utf-8",
    )
    (tmp_path / "agent.py").write_text("root_agent = object()\n", encoding="utf-8")
    builder = CodeBuilder(tmp_path)

    deps = builder._build_requirements_list(_detection_result("adk"))

    assert "mcp>=2.3.0" not in deps
    assert not any(dep.startswith("langchain-mcp-adapters") for dep in deps)


def test_code_builder_includes_mcp_runtime_when_build_flag_enabled(tmp_path, monkeypatch):
    monkeypatch.setenv("KSADK_BUILD_ENABLE_MCP", "true")
    builder = CodeBuilder(tmp_path)

    deps = builder._build_requirements_list(_detection_result("langgraph"))

    assert "mcp>=2.3.0" in deps
    # langchain-mcp-adapters 会 pin mcp<2，必须移除（见 BUNDLED_KSADK_MCP_RUNTIME_REQUIREMENTS）
    assert not any(dep.startswith("langchain-mcp-adapters") for dep in deps)


def test_code_builder_includes_asyncpg_when_postgres_session_declared(tmp_path):
    (tmp_path / ".env").write_text("KSADK_SESSION_BACKEND=postgres\n", encoding="utf-8")
    builder = CodeBuilder(tmp_path)

    deps = builder._build_requirements_list(_detection_result("langgraph"))

    assert "asyncpg>=0.30.0,<1.0.0" in deps


def test_code_builder_includes_asyncpg_when_postgres_dsn_declared(tmp_path):
    (tmp_path / ".env").write_text(
        "KSADK_SESSION_DSN=postgresql://user:pass@example.com/db\n",
        encoding="utf-8",
    )
    builder = CodeBuilder(tmp_path)

    deps = builder._build_requirements_list(_detection_result("langgraph"))

    assert "asyncpg>=0.30.0,<1.0.0" in deps


def test_code_builder_includes_asyncpg_when_build_flag_enabled(tmp_path, monkeypatch):
    monkeypatch.setenv("KSADK_BUILD_ENABLE_POSTGRES_SESSION", "true")
    builder = CodeBuilder(tmp_path)

    deps = builder._build_requirements_list(_detection_result("langgraph"))

    assert "asyncpg>=0.30.0,<1.0.0" in deps


def test_code_builder_includes_attachment_ocr_runtime_when_enabled(tmp_path, monkeypatch):
    monkeypatch.setenv("KSADK_BUILD_ENABLE_ATTACHMENT_OCR", "true")
    builder = CodeBuilder(tmp_path)

    deps = builder._build_requirements_list(_detection_result("langgraph"))

    assert "pypdf>=6.0.0" in deps
    assert "beautifulsoup4>=4.12.0" in deps
    assert set(CodeBuilder.BUNDLED_KSADK_ATTACHMENT_OCR_RUNTIME_REQUIREMENTS) <= set(deps)
    assert "pillow>=13.0.0,<14.0.0" in deps


def test_container_builder_uses_same_optional_runtime_detection(tmp_path):
    (tmp_path / ".env").write_text(
        'KSADK_MCP_SERVERS=[{"name":"demo","url":"http://mcp"}]\nKSADK_SESSION_BACKEND=postgres\n',
        encoding="utf-8",
    )
    builder = ContainerBuilder(tmp_path)

    deps = builder._generate_requirements(
        _detection_result("langgraph"),
        tmp_path,
    ).splitlines()

    assert "mcp>=2.3.0" in deps
    # langchain-mcp-adapters 会 pin mcp<2，必须移除（见 BUNDLED_KSADK_MCP_RUNTIME_REQUIREMENTS）
    assert not any(dep.startswith("langchain-mcp-adapters") for dep in deps)
    assert "asyncpg>=0.30.0,<1.0.0" in deps


def test_code_builder_uses_validated_langgraph_ecosystem_dependency_window(tmp_path):
    builder = CodeBuilder(tmp_path)

    deps = builder._build_requirements_list(_detection_result("deepagents"))

    assert "fastapi>=0.136.0,<0.137.0" in deps
    assert "langchain>=1.3.14,<2.0.0" in deps
    assert "langchain-core>=1.5.0,<2.0.0" in deps
    assert "langchain-openai>=1.4.0,<2.0.0" in deps
    assert "langgraph==1.2.15" in deps
    assert "deepagents>=0.6.8,<1.0.0" in deps
    assert "langgraph>=0.1.0" not in deps


def test_code_builder_uses_validated_adk_dependency_window(tmp_path):
    builder = CodeBuilder(tmp_path)

    deps = builder._build_requirements_list(_detection_result("adk"))

    assert "fastapi>=0.136.0,<0.137.0" in deps
    # goal-00: ADK 窗口放宽为 1.34.x 至 <3.0(支持 1.x 与 2.x)
    assert "google-adk>=1.34.0,<3.0.0" in deps
    assert "google-adk>=1.0.0" not in deps


def test_container_builder_bundles_attachment_runtime_requirements_without_optional_backends(
    tmp_path,
):
    builder = ContainerBuilder(tmp_path)

    deps = builder._generate_requirements(
        _detection_result("langgraph"),
        tmp_path,
    ).splitlines()

    assert "pypdf>=6.0.0" in deps
    assert "beautifulsoup4>=4.12.0" in deps
    assert not set(CodeBuilder.BUNDLED_KSADK_ATTACHMENT_OCR_RUNTIME_REQUIREMENTS) & set(deps)
    assert "pillow>=13.0.0,<14.0.0" not in deps


def test_container_builder_includes_attachment_ocr_runtime_when_enabled(tmp_path, monkeypatch):
    monkeypatch.setenv("KSADK_BUILD_ENABLE_ATTACHMENT_OCR", "true")
    builder = ContainerBuilder(tmp_path)

    deps = builder._generate_requirements(
        _detection_result("langgraph"),
        tmp_path,
    ).splitlines()

    assert "pypdf>=6.0.0" in deps
    assert "beautifulsoup4>=4.12.0" in deps
    assert set(CodeBuilder.BUNDLED_KSADK_ATTACHMENT_OCR_RUNTIME_REQUIREMENTS) <= set(deps)
    assert "pillow>=13.0.0,<14.0.0" in deps


def test_container_builder_uses_same_framework_dependency_windows(tmp_path):
    builder = ContainerBuilder(tmp_path)

    deps = builder._generate_requirements(
        _detection_result("deepagents"),
        tmp_path,
    ).splitlines()

    assert "fastapi>=0.136.0,<0.137.0" in deps
    assert "langchain>=1.3.14,<2.0.0" in deps
    assert "langchain-core>=1.5.0,<2.0.0" in deps
    assert "langchain-openai>=1.4.0,<2.0.0" in deps
    assert "langgraph==1.2.15" in deps
    assert "deepagents>=0.6.8,<1.0.0" in deps


def test_k8s_deployer_uses_same_framework_dependency_windows():
    deployer = K8sDeployer()

    deps = deployer._generate_requirements(_detection_result("deepagents")).splitlines()

    assert "fastapi>=0.136.0,<0.137.0" in deps
    assert "langchain>=1.3.14,<2.0.0" in deps
    assert "langchain-core>=1.5.0,<2.0.0" in deps
    assert "langchain-openai>=1.4.0,<2.0.0" in deps
    assert "langgraph==1.2.15" in deps
    assert "deepagents>=0.6.8,<1.0.0" in deps
    assert "boto3==1.40.61" not in deps
    assert "SQLAlchemy==2.0.44" not in deps
    assert "psycopg[binary]==3.3.0" not in deps
    assert "psycopg-pool==3.3.0" not in deps
    assert "pandas==2.2.2" not in deps
    assert "openpyxl==3.1.5" not in deps
    assert "xlrd==2.0.2" not in deps
    assert "python-pptx==1.0.2" not in deps
    assert "docx2python==3.5.0" not in deps


def test_code_builder_includes_bundled_attachment_runtime_requirements(tmp_path):
    builder = CodeBuilder(tmp_path)

    deps = builder._build_requirements_list(_detection_result("langgraph"))

    assert "pypdf>=6.0.0" in deps
    assert "beautifulsoup4>=4.12.0" in deps


def test_container_builder_includes_bundled_attachment_runtime_requirements(tmp_path):
    builder = ContainerBuilder(tmp_path)

    deps = builder._generate_requirements(
        _detection_result("langgraph"),
        tmp_path,
    ).splitlines()

    assert "pypdf>=6.0.0" in deps
    assert "beautifulsoup4>=4.12.0" in deps


def test_code_builder_entrypoint_uses_otlp_direct_by_default_for_code_frameworks(tmp_path):
    builder = CodeBuilder(tmp_path)

    for framework_type in (
        FrameworkType.ADK,
        FrameworkType.LANGCHAIN,
        FrameworkType.LANGGRAPH,
        FrameworkType.DEEPAGENTS,
    ):
        entrypoint = builder._generate_entrypoint(_full_detection_result(framework_type))

        assert "LANGFUSE_USE_CALLBACK" not in entrypoint
        assert "use_callback_only" not in entrypoint
        assert "CLOUD_MONITOR_LANGFUSE" not in entrypoint
        assert "CLOUD_MONITOR_OTLP_ENABLED" not in entrypoint
        assert 'in ("LANGCHAIN", "LANGGRAPH", "DEEPAGENTS")' not in entrypoint


def test_code_builder_entrypoint_delegates_langchain_loading_to_runtime_adapter(tmp_path):
    builder = CodeBuilder(tmp_path)

    entrypoint = builder._generate_entrypoint(_full_detection_result(FrameworkType.LANGGRAPH))

    assert "build_default_runtime_registry" in entrypoint
    assert "apply_langchain_patch()" not in entrypoint
    assert "runner.load_agent()" not in entrypoint


@pytest.mark.parametrize("builder_type", [CodeBuilder, ContainerBuilder])
@pytest.mark.parametrize("framework_type", [FrameworkType.LANGGRAPH, FrameworkType.ADK])
@pytest.mark.parametrize("dependencies_available", [True, False])
def test_generated_entrypoints_use_optional_agui_policy(
    tmp_path, monkeypatch, builder_type, framework_type, dependencies_available,
):
    from ksadk.agui import config as agui_config

    monkeypatch.setattr(
        agui_config, "agui_dependencies_available", lambda: dependencies_available,
    )
    detection = _full_detection_result(framework_type)
    builder = builder_type(tmp_path)
    entrypoint = (
        builder._generate_entrypoint(detection)
        if builder_type is CodeBuilder
        else builder._generate_entrypoint(detection, "demo_agent")
    )
    tree = ast.parse(entrypoint)
    assert any(
        isinstance(node, ast.ImportFrom)
        and node.module == "ksadk.agui.config"
        and any(alias.name == "agui_config_for_detection" for alias in node.names)
        for node in tree.body
    )
    app_config = next(
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "RuntimeAppConfig"
    )
    value = next(keyword.value for keyword in app_config.keywords if keyword.arg == "agui")
    selected = eval(compile(ast.Expression(value), "<generated-agui-config>", "eval"), {
        "agui_config_for_detection": agui_config.agui_config_for_detection,
        "detection_result": detection,
    })

    expected_enabled = dependencies_available and framework_type is FrameworkType.LANGGRAPH
    assert selected.enabled is expected_enabled
    assert selected.agent_name == detection.name
    assert selected.runtime_type == framework_type.value


def test_code_builder_entrypoint_adds_src_layout_to_pythonpath(tmp_path):
    builder = CodeBuilder(tmp_path)

    entrypoint = builder._generate_entrypoint(_full_detection_result(FrameworkType.DEEPAGENTS))

    assert 'CODE_SRC = os.path.join(CODE_ROOT, "src")' in entrypoint
    assert "sys.path.insert(0, CODE_SRC)" in entrypoint


def test_container_builder_entrypoint_uses_otlp_direct_by_default_for_code_frameworks(tmp_path):
    builder = ContainerBuilder(tmp_path)

    for framework_type in (
        FrameworkType.ADK,
        FrameworkType.LANGCHAIN,
        FrameworkType.LANGGRAPH,
        FrameworkType.DEEPAGENTS,
    ):
        entrypoint = builder._generate_entrypoint(
            _full_detection_result(framework_type),
            "demo_agent",
        )

        assert "LANGFUSE_USE_CALLBACK" not in entrypoint
        assert "use_callback_only" not in entrypoint
        assert "CLOUD_MONITOR_LANGFUSE" not in entrypoint
        assert "CLOUD_MONITOR_OTLP_ENABLED" not in entrypoint
        assert 'in ("LANGCHAIN", "LANGGRAPH", "DEEPAGENTS")' not in entrypoint


def test_container_builder_entrypoint_delegates_langchain_loading_to_runtime_adapter(tmp_path):
    builder = ContainerBuilder(tmp_path)

    entrypoint = builder._generate_entrypoint(
        _full_detection_result(FrameworkType.LANGGRAPH),
        "demo_agent",
    )

    assert "build_default_runtime_registry" in entrypoint
    assert "apply_langchain_patch()" not in entrypoint
    assert "runner.load_agent()" not in entrypoint


def test_code_builder_keeps_adk_window_with_user_requirements(tmp_path):
    from packaging.requirements import Requirement
    from packaging.specifiers import SpecifierSet

    for user in ('google-adk', 'google-adk==1.34.0', 'google-adk==1.10.0'):
        (tmp_path / 'requirements.txt').write_text(user + '\n')
        deps = CodeBuilder(tmp_path)._build_requirements_list(_detection_result('adk'))
        parsed = [Requirement(d) for d in deps]
        constraints = [str(d.specifier) for d in parsed if d.name == 'google-adk']
        combined = SpecifierSet(','.join(c for c in constraints if c))
        assert '1.10.0' not in combined
        assert '3.0.0' not in combined
        assert ('1.34.0' in combined) == (user != 'google-adk==1.10.0')
        assert user in deps
