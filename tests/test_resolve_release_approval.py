from __future__ import annotations

import copy
import importlib.util
import json
import sys
import tomllib
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
CURRENT_VERSION = tomllib.loads((ROOT / 'pyproject.toml').read_text())['project']['version']
CURRENT_PR_NUMBER = 140
HEAD, MERGE, RUNTIME, TREE = (letter * 40 for letter in 'abcd')
ROLES = ['Maintainer', 'Security reviewer', 'Release owner']
CHECKS = ['test', 'scan', 'artifacts']
LIMITATIONS = ['hosted-ui-cancel-notice', 'studio-npm-audit-20261202']


@pytest.fixture
def module(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / 'scripts'))
    spec = importlib.util.spec_from_file_location('resolve_release_approval', ROOT / 'scripts/resolve_release_approval.py')
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


def policy():
    return dict(schema_version=1, repository='kingsoftcloud/ksadk-python', version=CURRENT_VERSION,
                pull_request=127, runtime_source=RUNTIME,
                required_checks=CHECKS.copy(), required_limitations=LIMITATIONS.copy())


def comment(actor='reviewer', roles=None, decision='Approved', **changes):
    body = dict(version=CURRENT_VERSION, head_sha=HEAD, roles=roles or ROLES.copy(),
                decision=decision, accepted_limitations=LIMITATIONS.copy())
    body.update(changes)
    return dict(id=1, user=dict(login=actor, type='User'),
                updated_at='2026-12-02T01:00:00Z',
                html_url='https://github.com/kingsoftcloud/ksadk-python/pull/127#issuecomment-1',
                body='<!-- ksadk-release-signoff:v1 -->\n```json\n'+json.dumps(body)+'\n```')


class API:
    def __init__(self, number=127):
        self.number = number
        repo = dict(full_name='kingsoftcloud/ksadk-python')
        self.pr = dict(merged=True, state='closed', merge_commit_sha=MERGE,
                       base=dict(ref='main', repo=repo), head=dict(sha=HEAD, repo=repo),
                       user=dict(login='author'))
        self.comments = [comment()]
        self.checks = [dict(name=name, status='completed', conclusion='success',
                            app=dict(slug='github-actions'), html_url='https://example.test/check')
                       for name in CHECKS]
        self.permission = 'write'
        self.tree = TREE
        self.compare = 'ahead'
        self.paths = []

    def get(self, path):
        self.paths.append(path)
        if path == f'/pulls/{self.number}':
            return copy.deepcopy(self.pr)
        if path.startswith('/git/commits/'):
            return dict(tree=dict(sha=self.tree if path.endswith(MERGE) else TREE))
        if path.startswith('/compare/'):
            return dict(status=self.compare)
        if path.startswith('/collaborators/'):
            return dict(permission=self.permission)
        raise AssertionError(path)

    def pages(self, path, key=None):
        self.paths.append(path)
        return copy.deepcopy(self.checks if key else self.comments)


def test_merged_release_resolves_real_roles_and_preserves_original_validator(module, tmp_path):
    api = API()
    evidence = module.resolve(policy(), MERGE, api)
    assert evidence['head_sha'] == HEAD and evidence['release_sha'] == MERGE
    assert all(v['actor'] == 'reviewer' for v in evidence['signoffs'].values())
    text = (ROOT / 'docs/maintainer-approval-record.md').read_text()
    generated = tmp_path / 'approval.md'
    generated.write_text(module.effective_record(text, evidence))
    checks = module.validate_approval_record(generated, version=CURRENT_VERSION, expected_current_commit=MERGE)
    assert checks and all(c.ok for c in checks)
    assert '## Historical 0.8.8 Record' in generated.read_text()
    assert 'Pending | Pending | Pending' in text  # Never edit the checked-in record.
    assert 'comment_url' in json.dumps(evidence)
    assert 'body_sha256' in json.dumps(evidence)


def test_generated_source_references_belong_to_current_release(module, tmp_path):
    text = (ROOT / 'docs/maintainer-approval-record.md').read_text()
    selected = module.read_policy(text, CURRENT_VERSION)
    web = json.loads((ROOT / 'scripts/web-assets/ksadk-web-source.json').read_text())
    evidence = module.resolve(policy(), MERGE, API())
    resolved = module.effective_record(text, evidence)
    current, archived = resolved.split('## Historical ', 1)
    # Only the active section may be stamped with the new release SHA.
    assert MERGE not in archived
    record = tmp_path / 'current.md'
    record.write_text(current)
    checks = module.validate_approval_record(
        record, version=CURRENT_VERSION, expected_current_commit=MERGE,
    )
    assert all(check.ok for check in checks), checks
    sources = {c.name: json.loads(c.detail)['actual'] for c in checks
               if c.name.endswith('-current-commit')}
    assert selected['runtime_source'] in sources['publication-strategy:ksadk-python-current-commit']
    web_ref = sources['publication-strategy:ksadk-web-current-commit']
    assert web['source_commit'] in web_ref
    assert f"{web['package_name']}@{web['package_version']}" in web_ref


def test_separate_role_holders_are_supported(module):
    api = API()
    api.comments = [comment('maintainer', ROLES[:1]), comment('security', ROLES[1:])]
    result = module.resolve(policy(), MERGE, api)
    assert result['signoffs']['Maintainer']['actor'] == 'maintainer'
    assert result['signoffs']['Security reviewer']['actor'] == 'security'


@pytest.mark.parametrize('change,reason', [
    ({'merged': False}, 'not been merged'),
    ({'state': 'open'}, 'not been merged'),
    ({'merge_commit_sha': 'e'*40}, 'merge commit'),
    ({'base': dict(ref='feature', repo=dict(full_name='kingsoftcloud/ksadk-python'))}, 'target main'),
    ({'head': dict(sha=HEAD, repo=dict(full_name='outsider/fork'))}, 'repository'),
])
def test_unmerged_wrong_source_or_repository_is_rejected(module, change, reason):
    api = API()
    api.pr.update(change)
    with pytest.raises(ValueError, match=reason):
        module.resolve(policy(), MERGE, api)


@pytest.mark.parametrize('sha', ['main', 'a'*7, 'x'*40, 'A'*40, 'b'*40+'\n'])
def test_only_complete_immutable_release_sha_is_allowed(module, sha):
    with pytest.raises(ValueError, match='full commit SHA'):
        module.resolve(policy(), sha, API())


def test_unreviewed_merge_tree_is_rejected(module):
    api = API()
    api.tree = 'e'*40
    with pytest.raises(ValueError, match='tree differs'):
        module.resolve(policy(), MERGE, api)


@pytest.mark.parametrize('status', ['behind', 'diverged'])
def test_release_must_be_on_main_and_include_accepted_runtime(module, status):
    api = API()
    api.compare = status
    with pytest.raises(ValueError, match='Source is not on'):
        module.resolve(policy(), MERGE, api)


@pytest.mark.parametrize('conclusion', ['failure', 'cancelled', 'skipped', 'neutral', None])
def test_unsuccessful_pr_checks_block_release(module, conclusion):
    api = API()
    api.checks[0]['conclusion'] = conclusion
    with pytest.raises(ValueError, match='unsuccessful'):
        module.resolve(policy(), MERGE, api)


@pytest.mark.parametrize('kind', ['missing', 'empty', 'pending', 'spoofed-app'])
def test_checks_cannot_be_missing_running_or_spoofed(module, kind):
    api = API()
    if kind == 'missing':
        api.checks.pop()
    elif kind == 'empty':
        api.checks.clear()
    elif kind == 'pending':
        api.checks[0]['status'] = 'in_progress'
    else:
        api.checks[0]['app']['slug'] = 'external-app'
    with pytest.raises(ValueError, match='checks'):
        module.resolve(policy(), MERGE, api)


@pytest.mark.parametrize('kind', ['none', 'author', 'bot', 'read', 'triage', 'old-head', 'old-version'])
def test_only_current_real_non_author_write_signoffs_count(module, kind):
    api = API()
    if kind == 'none':
        api.comments.clear()
    elif kind == 'author':
        api.comments = [comment('Author')]
    elif kind == 'bot':
        api.comments[0]['user']['type'] = 'Bot'
    elif kind in {'read', 'triage'}:
        api.permission = kind
    elif kind == 'old-head':
        api.comments = [comment(head_sha='e'*40)]
    else:
        api.comments = [comment(version='0.8.8')]
    with pytest.raises(ValueError, match='Missing real sign-off'):
        module.resolve(policy(), MERGE, api)


@pytest.mark.parametrize('accepted', [[], LIMITATIONS[:1], None, 'accepted'])
def test_security_and_ui_dispositions_are_explicit(module, accepted):
    api = API()
    api.comments = [comment(accepted_limitations=accepted)]
    with pytest.raises(ValueError, match='limitations|disposition'):
        module.resolve(policy(), MERGE, api)


@pytest.mark.parametrize('decision', ['Rejected', 'Withdrawn'])
def test_later_withdrawal_or_rejection_overrides_previous_approval(module, decision):
    api = API()
    later = comment(decision=decision)
    later.update(id=2, updated_at='2026-12-02T02:00:00Z')
    api.comments.append(later)
    with pytest.raises(ValueError, match='rejected or withdrawn'):
        module.resolve(policy(), MERGE, api)


def test_edited_old_comment_cannot_hide_a_newer_withdrawal(module):
    api = API()
    api.comments = [comment(decision='Withdrawn'), comment()]
    api.comments[0]['updated_at'] = '2026-12-02T03:00:00Z'
    api.comments[1]['id'] = 2
    with pytest.raises(ValueError, match='withdrawn'):
        module.resolve(policy(), MERGE, api)


def test_reviewer_can_explicitly_reapprove_after_own_withdrawal(module):
    api = API()
    api.comments.insert(0, comment(decision='Withdrawn'))
    api.comments[1].update(id=2, updated_at='2026-12-02T04:00:00Z')
    assert module.resolve(policy(), MERGE, api)['signoffs']['Maintainer']['decision'] == 'Approved'


def test_one_reviewers_rejection_cannot_be_overruled_by_another_approval(module):
    api = API()
    api.comments.append(comment('security-reviewer', decision='Rejected'))
    with pytest.raises(ValueError, match='rejected'):
        module.resolve(policy(), MERGE, api)


@pytest.mark.parametrize('body', ['<!-- ksadk-release-signoff:v1 -->\nnot json',
                                 '<!-- ksadk-release-signoff:v1 -->\n```json\n{bad}\n```'])
def test_malformed_trusted_signoff_fails_closed(module, body):
    api = API()
    api.comments[0]['body'] = body
    with pytest.raises(ValueError):
        module.resolve(policy(), MERGE, api)


@pytest.mark.parametrize('roles', [['Unknown'], ['Maintainer', 'Maintainer'], 'Maintainer'])
def test_role_typo_cannot_pass(module, roles):
    api = API()
    api.comments = [comment(roles=roles)]
    with pytest.raises(ValueError, match='roles'):
        module.resolve(policy(), MERGE, api)


def test_deleted_approval_does_not_survive_a_new_resolution(module):
    api = API()
    assert module.resolve(policy(), MERGE, api)
    api.comments.clear()
    with pytest.raises(ValueError, match='Missing real sign-off'):
        module.resolve(policy(), MERGE, api)


def test_pagination_reads_all_comments_and_checks(module):
    api = module.GitHub('test-only-fake-token')
    calls = []
    def get(path):
        calls.append(path)
        return list(range(100)) if 'page=1' in path.split('per_page=100&')[-1] else [100]
    api.get = get
    assert len(api.pages('/issues/127/comments')) == 101
    assert len(calls) == 2


def test_incomplete_pagination_never_returns_partial_approval(module):
    api = module.GitHub('test-only-fake-token')
    api.get = lambda path: [0]*100
    with pytest.raises(ValueError, match='incomplete evidence'):
        api.pages('/issues/127/comments')


def test_checked_in_policy_has_all_final_ci_checks_and_known_limits(module):
    text = (ROOT / 'docs/maintainer-approval-record.md').read_text()
    selected = module.read_policy(text, CURRENT_VERSION)
    assert selected['pull_request'] == CURRENT_PR_NUMBER
    # Match the current workflow matrix including ACP. The retired desktop
    # jobs and an earlier Studio audit must not sign off this SDK release.
    assert len(selected['required_checks']) == 25
    assert {'scan', 'analyze', 'CodeQL', 'artifacts', 'test', 'test-acp-stdio'} <= set(
        selected['required_checks']
    )
    assert set(selected['required_limitations']) == {
        'inflight-downgrade-0.9.0', 'postgres-replay-capacity-0.9.0',
    }
    assert 'PostgreSQL 9.6.21 persistence gates' in selected['required_checks']
    assert 'PostgreSQL persistence gates' in selected['required_checks']
    with pytest.raises(ValueError, match='version mismatch'):
        module.read_policy(text, '0.8.8')
    assert module.read_policy('# Legacy file\n', '0.8.8') is None
    with pytest.raises(ValueError, match='JSON block'):
        module.read_policy('## GitHub Sign-Off Policy\nmalformed', '0.8.9')


def test_cli_never_falls_back_to_legacy_source_after_failed_comment_resolution(module, monkeypatch, tmp_path):
    api = API(number=CURRENT_PR_NUMBER)
    api.pr['merged'] = False
    monkeypatch.setattr(module, 'GitHub', lambda token: api)
    monkeypatch.setattr(module.subprocess, 'check_output', lambda *a, **kw: MERGE)
    monkeypatch.setenv('GITHUB_REPOSITORY', module.REPOSITORY)
    monkeypatch.setenv('GITHUB_EVENT_NAME', 'workflow_dispatch')
    monkeypatch.setenv('GITHUB_REF', 'refs/heads/main')
    monkeypatch.setenv('KSADK_APPROVED_SOURCE_COMMIT', 'e'*40)
    env = tmp_path / 'github-env'
    monkeypatch.setenv('GITHUB_ENV', str(env))
    assert module.main(['--output-dir', str(tmp_path/'output')]) == 1
    assert not env.exists() and not (tmp_path/'output').exists()


def test_cli_outputs_only_verified_record_and_source(module, monkeypatch, tmp_path):
    api = API()
    monkeypatch.setattr(module, 'GitHub', lambda token: api)
    monkeypatch.setattr(module, 'read_policy', lambda text, version: policy())
    monkeypatch.setattr(module.subprocess, 'check_output', lambda *a, **kw: MERGE)
    monkeypatch.setenv('GITHUB_REPOSITORY', module.REPOSITORY)
    monkeypatch.setenv('GITHUB_EVENT_NAME', 'workflow_dispatch')
    monkeypatch.setenv('GITHUB_REF', 'refs/heads/main')
    monkeypatch.setenv('KSADK_APPROVED_SOURCE_COMMIT', 'e'*40)
    env = tmp_path / 'github-env'
    monkeypatch.setenv('GITHUB_ENV', str(env))
    assert module.main(['--output-dir', str(tmp_path/'output')]) == 0
    assert f'KSADK_APPROVED_SOURCE_COMMIT={MERGE}' in env.read_text()
    assert 'KSADK_RELEASE_APPROVAL_RECORD=' in env.read_text()
    saved = json.loads((tmp_path/'output/github-evidence.json').read_text())
    assert saved['release_sha'] == MERGE
    assert saved['signoffs']['Security reviewer']['actor'] == 'reviewer'


@pytest.mark.parametrize('event,ref', [('pull_request', 'refs/heads/main'),
                                    ('release', 'refs/tags/v0.8.8'),
                                    ('workflow_dispatch', 'refs/heads/candidate'),
                                    ('release', 'refs/heads/main')])
def test_cli_rejects_wrong_tag_branch_and_event(module, monkeypatch, tmp_path, event, ref):
    monkeypatch.setattr(module, 'GitHub', lambda token: API())
    monkeypatch.setenv('GITHUB_REPOSITORY', module.REPOSITORY)
    monkeypatch.setenv('GITHUB_EVENT_NAME', event)
    monkeypatch.setenv('GITHUB_REF', ref)
    assert module.main(['--output-dir', str(tmp_path/'output')]) == 1
    assert not (tmp_path/'output').exists()


def test_candidate_api_check_does_not_generate_or_approve_anything(module, monkeypatch, tmp_path):
    api = API(number=CURRENT_PR_NUMBER)
    api.pr['merged'] = False
    api.comments.clear()
    monkeypatch.setattr(module, 'GitHub', lambda token: api)
    monkeypatch.setenv('GITHUB_REPOSITORY', module.REPOSITORY)
    assert module.main(['--check-api-access', '--output-dir', str(tmp_path/'output')]) == 0
    assert not (tmp_path/'output').exists()
    assert '/collaborators/author/permission' in api.paths


def test_trusted_workflow_revalidates_before_both_uploads_and_keeps_environment():
    workflow = yaml.safe_load((ROOT/'.github/workflows/publish-pypi.yml').read_text())
    job = workflow['jobs']['publish']
    assert job['environment']['name'] == 'pypi'
    assert job['permissions'] == dict(contents='read', **{'pull-requests':'read', 'checks':'read', 'id-token':'write'})
    steps = job['steps']
    names = [s.get('name', '') for s in steps]
    assert names.index('Build alias distribution') < names.index('Revalidate real PR release sign-offs')
    assert names.index('Revalidate real PR release sign-offs') < names.index('Verify release approval gate')
    assert names.index('Verify release approval gate') < names.index('Archive verified release approval evidence')
    assert names.index('Archive verified release approval evidence') < names.index('Publish to PyPI')
    assert names.index('Publish to PyPI') < names.index('Publish alias package to PyPI')
    assert sum('resolve_release_approval.py' in s.get('run','') for s in steps) == 2
    assert 'push' not in workflow.get('on', workflow.get(True))
    assert 'password:' not in (ROOT/'.github/workflows/publish-pypi.yml').read_text()
    release_check = yaml.safe_load((ROOT/'.github/workflows/release-check.yml').read_text())
    assert any('--check-api-access' in s.get('run','') for s in release_check['jobs']['artifacts']['steps'])
