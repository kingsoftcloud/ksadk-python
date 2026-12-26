"""Static, public release metadata is separate from live GitHub approval."""
import json
import re

import pytest

from scripts import check_approval_record as checker


def test_static_metadata_cli_does_not_require_manual_roles(capsys):
    assert checker.main(["--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["ok"]
    names = {check["name"] for check in data["checks"]}
    assert {"decision:License", "decision:Python package version",
            "publication-strategy:ksadk-python-source", "publication-strategy:ksadk-web-source"} <= names
    assert not any(name.startswith("signoff:") for name in names)


def test_missing_metadata_cannot_pass(tmp_path):
    assert checker.main(["--approval-record", str(tmp_path / "missing.md")]) == 1


def test_version_must_match_current_record():
    assert checker.main(["--version", "0.0.0"]) == 1


@pytest.mark.parametrize("old,new", [
    ("Apache-2.0", "unknown"),
    ("| Reviewed GitHub pull request | Yes", "| Reviewed GitHub pull request | No"),
    ("| Clean export from reviewed candidate | No", "| Clean export from reviewed candidate | Yes"),
    ("| Rewritten Git history after secret scan | No", "| Rewritten Git history after secret scan | Yes"),
    ("## Required Approval Decisions", "## Historical Metadata"),
])
def test_incomplete_or_ambiguous_decisions_are_rejected(tmp_path, old, new):
    path = tmp_path / "candidate.md"
    path.write_text(checker.DEFAULT_APPROVAL_RECORD.read_text().replace(old, new, 1))
    assert checker.main(["--approval-record", str(path)]) == 1


@pytest.mark.parametrize("repo", ["ksadk-python", "ksadk-web"])
@pytest.mark.parametrize("source", ["", "TBD", "pending", "awaiting review", "duplicate"])
def test_old_records_cannot_replace_missing_or_ambiguous_sources(tmp_path, repo, source):
    text = checker.DEFAULT_APPROVAL_RECORD.read_text()
    line = re.search(rf"^- `{repo}`: .*", text, re.M)[0]
    replacement = line + "\n" + line if source == "duplicate" else f"- `{repo}`: {source}"
    path = tmp_path / "candidate.md"
    path.write_text(text.replace(line, replacement, 1) + "\n## Historical source\n" + line)
    checks = checker.validate_approval_record(path, version=checker._current_version())
    assert f"publication-strategy:{repo}-source" in {c.name for c in checks if not c.ok}
