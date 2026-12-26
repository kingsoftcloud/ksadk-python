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
CHECKS = ['test', 'scan', 'artifacts']


@pytest.fixture
def module(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / 'scripts'))
    spec = importlib.util.spec_from_file_location('resolve_release_approval', ROOT / 'scripts/resolve_release_approval.py')
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


def policy():
    return dict(schema_version=2, repository='kingsoftcloud/ksadk-python', version=CURRENT_VERSION,
                pull_request=127, runtime_source=RUNTIME,
                required_checks=CHECKS.copy())


def review(actor='reviewer', state='APPROVED', commit_id=HEAD, kind='User'):
    return dict(id=1, user=dict(login=actor, type=kind), state=state, commit_id=commit_id,
                submitted_at='2026-12-02T01:00:00Z', html_url='https://example.test/review/1',
                body='private review text')


class API:
    def __init__(self, number=127):
        self.number = number
        repo = dict(full_name='kingsoftcloud/ksadk-python')
        self.pr = dict(merged=True, state='closed', merge_commit_sha=MERGE,
                       base=dict(ref='main', repo=repo), head=dict(sha=HEAD, repo=repo),
                       user=dict(login='author'))
        self.reviews = [review()]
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
        if path == f'/pulls/{self.number}/reviews' and key is None:
            return copy.deepcopy(self.reviews)
        if path == f'/commits/{HEAD}/check-runs?filter=latest' and key == 'check_runs':
            return copy.deepcopy(self.checks)
        raise AssertionError(path)


@pytest.mark.parametrize('permission', ['write', 'maintain', 'admin'])
def test_native_approval_alone_is_sufficient_and_bodies_are_not_archived(module, permission):
    api = API()
    api.permission = permission
    evidence = module.resolve(policy(), MERGE, api)
    assert evidence['approval']['reviewer'] == 'reviewer'
    assert evidence['approval']['commit_id'] == HEAD
    assert evidence['release_sha'] == MERGE
    assert evidence['tree_sha'] == TREE
    assert evidence['runtime_source'] == RUNTIME
    assert {run['name'] for run in evidence['checks']} == set(CHECKS)
    assert 'private review text' not in json.dumps(evidence)
    assert not any('/issues/' in path for path in api.paths)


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


@pytest.mark.parametrize('reviews', [
    [], [review('AUTHOR')], [review(kind='Bot')], [dict(review(), user=None)],
    [review(commit_id='e' * 40)], [review(state='COMMENTED')], [review(state='PENDING')],
    [review(state='DISMISSED')], [review(), review('Reviewer', 'CHANGES_REQUESTED')],
    [review(), review('reviewer', 'DISMISSED')], [review(), review(commit_id='e' * 40)],
])
def test_missing_or_stale_review_blocks_publication(module, reviews):
    api = API()
    api.reviews = reviews
    with pytest.raises(ValueError, match='independent GitHub approval'):
        module.resolve(policy(), MERGE, api)


@pytest.mark.parametrize('permission', ['none', 'read', 'triage'])
def test_only_reviewers_with_write_access_can_approve(module, permission):
    api = API()
    api.permission = permission
    with pytest.raises(ValueError, match='independent GitHub approval'):
        module.resolve(policy(), MERGE, api)


def test_latest_review_decision_ignores_plain_comments_and_is_reread(module):
    api = API()
    api.reviews = [review(state='CHANGES_REQUESTED'), review(), review(state='COMMENTED')]
    assert module.resolve(policy(), MERGE, api)['approval']['reviewer'] == 'reviewer'
    api.reviews.clear()
    with pytest.raises(ValueError, match='independent GitHub approval'):
        module.resolve(policy(), MERGE, api)


@pytest.mark.parametrize('path,key', [('/pulls/127/reviews', None),
                                      (f'/commits/{HEAD}/check-runs?filter=latest', 'check_runs')])
def test_pagination_reads_all_reviews_and_checks(module, path, key):
    api = module.GitHub('test-only-fake-token')
    calls = []

    def get(url):
        calls.append(url)
        rows = list(range(100)) if url.endswith('&page=1') else [100]
        return {key: rows} if key else rows

    api.get = get
    assert api.pages(path, key) == list(range(101))
    assert len(calls) == 2


def test_incomplete_pagination_never_returns_partial_approval(module):
    api = module.GitHub('test-only-fake-token')
    api.get = lambda path: [0]*100
    with pytest.raises(ValueError, match='incomplete evidence'):
        api.pages('/pulls/127/reviews')


def test_checked_in_policy_has_all_final_ci_checks(module):
    text = (ROOT / 'docs/maintainer-approval-record.md').read_text()
    selected = module.read_policy(text, CURRENT_VERSION)
    assert selected['pull_request'] == CURRENT_PR_NUMBER
    assert len(selected['required_checks']) == 25
    assert {'scan', 'analyze', 'CodeQL', 'artifacts', 'test', 'test-acp-stdio'} <= set(
        selected['required_checks']
    )
    assert 'required_limitations' not in selected
    assert 'PostgreSQL 9.6.21 persistence gates' in selected['required_checks']
    assert 'PostgreSQL persistence gates' in selected['required_checks']
    with pytest.raises(ValueError, match='version mismatch'):
        module.read_policy(text, '0.8.8')
    with pytest.raises(ValueError, match='exactly one GitHub release policy'):
        module.read_policy('# Legacy file', CURRENT_VERSION)
    with pytest.raises(ValueError, match='JSON block'):
        module.read_policy('## GitHub Release Policy\nmalformed', CURRENT_VERSION)


def test_cli_never_falls_back_to_legacy_source_for_open_pr(module, monkeypatch, tmp_path):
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


@pytest.mark.parametrize('event,ref', [
    ('release', f'refs/tags/v{CURRENT_VERSION}'),
    ('workflow_dispatch', f'refs/tags/v{CURRENT_VERSION}'),
    ('workflow_dispatch', 'refs/heads/main'),
])
def test_cli_archives_native_approval_without_manual_inputs(module, monkeypatch, tmp_path, event, ref):
    api = API(number=CURRENT_PR_NUMBER)
    text = (ROOT / 'docs/maintainer-approval-record.md').read_text()
    required = module.read_policy(text, CURRENT_VERSION)['required_checks']
    api.checks = [dict(api.checks[0], name=name) for name in required]
    monkeypatch.setattr(module, 'GitHub', lambda token: api)
    monkeypatch.setattr(module.subprocess, 'check_output', lambda *a, **kw: MERGE)
    monkeypatch.setenv('GITHUB_REPOSITORY', module.REPOSITORY)
    monkeypatch.setenv('GITHUB_EVENT_NAME', event)
    monkeypatch.setenv('GITHUB_REF', ref)
    monkeypatch.delenv('GITHUB_ENV', raising=False)
    assert module.main(['--output-dir', str(tmp_path)]) == 0
    evidence = tmp_path / 'github-evidence.json'
    assert list(tmp_path.iterdir()) == [evidence]
    saved = json.loads(evidence.read_text())
    assert saved['release_sha'] == MERGE
    assert saved['approval']['reviewer'] == 'reviewer'
    assert len(saved['checks']) == len(required)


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
    api.reviews.clear()
    monkeypatch.setattr(module, 'GitHub', lambda token: api)
    monkeypatch.setenv('GITHUB_REPOSITORY', module.REPOSITORY)
    assert module.main(['--check-api-access', '--output-dir', str(tmp_path/'output')]) == 0
    assert not (tmp_path/'output').exists()
    assert f'/pulls/{CURRENT_PR_NUMBER}/reviews' in api.paths
    assert '/collaborators/author/permission' in api.paths


def test_trusted_workflow_revalidates_before_both_uploads_and_keeps_environment():
    workflow = yaml.safe_load((ROOT/'.github/workflows/publish-pypi.yml').read_text())
    job = workflow['jobs']['publish']
    assert job['environment']['name'] == 'pypi'
    assert job['permissions'] == dict(contents='read', **{'pull-requests':'read', 'checks':'read', 'id-token':'write'})
    steps = job['steps']
    names = [s.get('name', '') for s in steps]
    gates = [i for i, step in enumerate(steps) if step.get('run') == 'make public-publish-gate']
    assert len(gates) == 2
    assert all(steps[i]['env']['GITHUB_TOKEN'] == '${{ github.token }}' and 'if' not in steps[i] for i in gates)
    assert gates[0] < names.index('Sync KsADK Web static assets')
    assert names.index('Build alias distribution') < gates[1] < names.index('Archive verified release evidence')
    assert names.index('Archive verified release evidence') < names.index('Publish to PyPI')
    assert names.index('Publish to PyPI') < names.index('Publish alias package to PyPI')
    assert 'push' not in workflow.get('on', workflow.get(True))
    assert 'password:' not in (ROOT/'.github/workflows/publish-pypi.yml').read_text()
    release_check = yaml.safe_load((ROOT/'.github/workflows/release-check.yml').read_text())
    assert any('--check-api-access' in s.get('run','') for s in release_check['jobs']['artifacts']['steps'])
