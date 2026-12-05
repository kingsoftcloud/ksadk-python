import importlib.util
import json
from pathlib import Path
import unittest
from unittest.mock import patch
import tempfile
import hashlib
import urllib.error
import zipfile

spec = importlib.util.spec_from_file_location("release_control", Path(__file__).with_name("control.py"))
c = importlib.util.module_from_spec(spec)
spec.loader.exec_module(c)


class API:
    def __init__(self):
        self.pr = {"merged": True, "state": "closed", "base": {"ref": "main", "repo": {"full_name": c.REPO}},
                   "head": {"sha": c.HEAD, "repo": {"full_name": c.REPO}}, "merge_commit_sha": c.SOURCE,
                   "user": {"login": "author"}}
        self.main = c.SOURCE
        self.tree = {c.HEAD: "reviewed-tree", c.SOURCE: "reviewed-tree"}
        self.checks = [{"name": "test", "status": "completed", "conclusion": "success", "app": {"slug": "github-actions"}}]
        self.reviews = [{"id": 1, "user": {"login": "reviewer", "type": "User"}, "commit_id": c.HEAD, "state": "APPROVED", "html_url": "https://github.com/example/review/1"}]
        self.permission = "admin"
        self.comments = []

    def get(self, path):
        if path == "/pulls/127": return self.pr
        if path == "/branches/main": return {"commit": {"sha": self.main}}
        if path.startswith("/git/commits/"): return {"tree": {"sha": self.tree[path.rsplit("/", 1)[1]]}}
        if path.startswith("/collaborators/"): return {"permission": self.permission}
        raise AssertionError(path)

    def pages(self, path, key=None):
        if "/check-runs" in path: return self.checks
        if path == "/pulls/127/reviews": return self.reviews
        if path == "/issues/127/comments": return self.comments
        raise AssertionError(path)


class AuthorizationTests(unittest.TestCase):
    def setUp(self): self.api = API()

    def test_real_independent_approval_is_required_even_when_web_comment_is_deferred(self):
        approvals, _, _ = c.validate(self.api, ["test"])
        self.assertEqual(approvals[0]["actor"], "reviewer")
        self.api.reviews = []
        with self.assertRaisesRegex(ValueError, "independent"):
            c.validate(self.api, ["test"])

    def test_another_main_commit_or_different_tree_is_rejected(self):
        self.api.main = "another-main"
        with self.assertRaisesRegex(ValueError, "main advanced"): c.validate(self.api, ["test"])
        self.api.main = c.SOURCE
        self.api.tree[c.SOURCE] = "changed-tree"
        with self.assertRaisesRegex(ValueError, "trees differ"): c.validate(self.api, ["test"])

    def test_stale_self_read_only_and_dismissed_reviews_are_not_approvals(self):
        for key, value in (("commit_id", "old-head"), ("state", "DISMISSED"), ("user", {"login": "author"})):
            with self.subTest(key=key):
                api = API(); api.reviews[0][key] = value
                with self.assertRaisesRegex(ValueError, "independent"): c.validate(api, ["test"])
        self.api.permission = "read"
        with self.assertRaisesRegex(ValueError, "independent"): c.validate(self.api, ["test"])

    def test_failed_or_missing_ci_is_rejected(self):
        self.api.checks[0]["conclusion"] = "failure"
        with self.assertRaisesRegex(ValueError, "CI failed"): c.validate(self.api, ["test"])
        self.api = API()
        with self.assertRaisesRegex(ValueError, "checks are missing"): c.validate(self.api, ["missing"])

    def test_changes_requested_and_explicit_withdrawal_still_block(self):
        self.api.reviews[0]["state"] = "CHANGES_REQUESTED"
        with self.assertRaisesRegex(ValueError, "requested changes"): c.validate(self.api, ["test"])
        self.api = API()
        self.api.comments = [{"user": {"login": "reviewer"}, "body": '<!-- ksadk-release-signoff:v1 -->\n```json\n' + json.dumps({"version": c.VERSION, "head_sha": c.HEAD, "decision": "Withdrawn"}) + '\n```'}]
        with self.assertRaisesRegex(ValueError, "withdrawn"): c.validate(self.api, ["test"])


class FinalizationTests(unittest.TestCase):
    def run_finish(self, corrupt=False):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary); sdk = root / "sdk"; output = root / "evidence"
            published = {}; mutations = []
            for project, directory, prefix in (("ksadk", "dist", "ksadk"), ("agentengine-sdk-python", "dist-alias", "agentengine_sdk_python")):
                folder = sdk / directory; folder.mkdir(parents=True)
                wheel = folder / (prefix + "-0.8.9-py3-none-any.whl")
                with zipfile.ZipFile(wheel, "w") as archive:
                    archive.writestr("ksadk/_build_provenance.json", json.dumps({"schemaVersion": 1, "sourceCommit": c.SOURCE, "sourceTree": "clean", "version": c.VERSION}))
                sdist = folder / (prefix + "-0.8.9.tar.gz"); sdist.write_bytes(b"fixture-sdist")
                published[project] = {"urls": [{"filename": path.name, "digests": {"sha256": hashlib.sha256(path.read_bytes()).hexdigest()}, "url": "https://files.pythonhosted.org/fixture/" + path.name} for path in (wheel, sdist)]}
            if corrupt: published["ksadk"]["urls"][0]["digests"]["sha256"] = "0" * 64
            notes = root / "notes.md"; notes.write_text("Release <WORKFLOW_URL> from <WORKFLOW_COMMIT>")
            def authorize(sdk, output):
                output.mkdir(exist_ok=True)
                (output / "release-record.json").write_text(json.dumps({"workflow_run": "https://github.com/example/run/1", "workflow_commit": "fixture-control"}))
            def request(url, token=None, data=None, method=None, content_type=None):
                if url.startswith("https://pypi.org/"): return published[url.split("/")[-3]]
                if data is not None: mutations.append((url, data))
                if url.endswith("/git/ref/tags/v0.8.9") or url.endswith("/releases/tags/v0.8.9"):
                    raise urllib.error.HTTPError(url, 404, "not found", {}, None)
                if url.endswith("/git/tags"): self.assertEqual(data["object"], c.SOURCE); return {"sha": "tag-object"}
                if url.endswith("/git/refs"): return {"object": {"type": "tag", "sha": "tag-object"}}
                if url.endswith("/git/tags/tag-object"): return {"object": {"type": "commit", "sha": c.SOURCE}}
                if url.endswith("/releases"):
                    self.assertEqual(data["target_commitish"], c.SOURCE)
                    return {"upload_url": "https://uploads.github.com/fixture{?name}", "assets": [], "html_url": "https://github.com/example/release/0.8.9"}
                if url.startswith("https://uploads.github.com/"): return {"id": 1}
                raise AssertionError(url)
            with patch.object(c, "authorize", authorize), patch.object(c, "request", request), patch.dict(c.os.environ, {"GITHUB_TOKEN": "fixture"}):
                if corrupt:
                    with self.assertRaisesRegex(ValueError, "digest differ"): c.finish(sdk, output, notes)
                    self.assertEqual(mutations, [])
                else:
                    c.finish(sdk, output, notes)
                    self.assertEqual(len([u for u, _ in mutations if u.startswith("https://uploads.github.com/")]), 7)
                    self.assertTrue(json.loads((output / "assets/release-record.json").read_text())["published"])

    def test_official_hashes_main_tag_and_all_downloadable_assets(self): self.run_finish()
    def test_digest_mismatch_prevents_any_tag_or_release_write(self): self.run_finish(corrupt=True)


if __name__ == "__main__": unittest.main()
