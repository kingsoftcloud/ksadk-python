from types import SimpleNamespace

import pytest

from ksadk.cli import cmd_run


def _result():
    return SimpleNamespace(
        name="demo-agent",
        type=SimpleNamespace(value="langgraph"),
        raw_config={},
    )


def test_interactive_run_uses_canonical_runtime_tui(monkeypatch, tmp_path):
    composition = SimpleNamespace(launch_context=object(), executor=object())
    monkeypatch.setattr(cmd_run, "create_local_runtime_composition", lambda *_: composition)
    monkeypatch.setattr(
        cmd_run,
        "create_runtime_web_app",
        lambda *_args, **_kwargs: pytest.fail("interactive run must not create an HTTP app"),
    )

    from ksadk.tui import runtime_runner

    created = {}

    class FakeRunner:
        def __init__(self, actual_composition, *, agent_id):
            assert actual_composition is composition
            assert agent_id == "demo-agent"
            created["runner"] = self

    monkeypatch.setattr(runtime_runner, "CanonicalRuntimeRunner", FakeRunner)
    monkeypatch.setattr(
        runtime_runner,
        "run_runtime_tui",
        lambda runner, **kwargs: created.update(runner=runner, kwargs=kwargs),
    )

    cmd_run._run_custom(
        _result(), tmp_path, 8080, True, True, True, True, True,
    )

    assert created["runner"] is not None
    assert created["kwargs"] == {
        "show_thinking": True,
        "no_stream": True,
        "project_dir": str(tmp_path),
        "no_alt_screen": True,
    }


def test_interactive_run_reports_composition_failure(monkeypatch, tmp_path):
    def fail(*_args):
        raise ValueError("bad runtime config")

    monkeypatch.setattr(cmd_run, "create_local_runtime_composition", fail)
    with pytest.raises(SystemExit) as exc_info:
        cmd_run._run_custom(
            _result(), tmp_path, 8080, True, True, False, False, False,
        )
    assert exc_info.value.code == 1


def test_noninteractive_run_keeps_runtime_web_app(monkeypatch, tmp_path):
    app = object()
    monkeypatch.setattr(cmd_run, "create_runtime_web_app", lambda *_args, **_kwargs: app)
    called = {}
    monkeypatch.setattr(
        cmd_run.uvicorn,
        "run",
        lambda actual_app, **kwargs: called.update(app=actual_app, kwargs=kwargs),
    )

    cmd_run._run_custom(
        _result(), tmp_path, 8080, False, True, False, False, False,
    )

    assert called["app"] is app
    assert called["kwargs"] == {"host": "127.0.0.1", "port": 8080}
