"""Exercise the Click mode used by both installed CLI entry points."""

from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from ksadk.cli import cmd_eval
from ksadk.evaluation.contracts import EvalRunStatus, TargetRunStatus


@pytest.mark.parametrize(
    ("status", "target", "expected"),
    [
        (EvalRunStatus.PASSED, TargetRunStatus.PASSED, 0),
        (EvalRunStatus.FAILED, TargetRunStatus.PASSED, 1),
        (EvalRunStatus.ERROR, TargetRunStatus.ERROR, 2),
        (EvalRunStatus.FAILED, TargetRunStatus.UNAVAILABLE, 3),
    ],
)
def test_eval_propagates_report_exit_status(tmp_path, monkeypatch, status, target, expected):
    suite = tmp_path / "cases.json"
    suite.write_text(
        '{"schemaVersion":"ksadk.eval/v1","name":"test","cases":[{"id":"a","input":"test"}]}',
        encoding="utf-8",
    )
    case = SimpleNamespace(target_run=SimpleNamespace(status=target), metrics=[])
    report = SimpleNamespace(status=status, case_runs=[case])
    rendered = []
    monkeypatch.setattr(cmd_eval, "_execute_request", lambda request: report)
    monkeypatch.setattr(
        cmd_eval, "_render_report", lambda value, **kwargs: rendered.append(value)
    )

    result = CliRunner().invoke(
        cmd_eval.eval,
        ["--agent-dir", str(tmp_path), "--evalset-file", str(suite)],
        standalone_mode=False,
    )
    assert rendered == [report]
    assert result.exit_code == expected
