"""One-release authorization exception; SDK source is a separate pinned checkout.

No synthetic role approvals are created. The Web dependency sign-off requirement
is deferred by the dispatching release owner; PR review, CI and PyPI environment
protection remain mandatory. This controller cannot publish another version.
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile

REPO = "kingsoftcloud/ksadk-python"
SOURCE = "36eab1449e509cf3012e874f4107243bd976e66a"
HEAD = "efa153794c7e9ca7328fb47edc32a264852d2430"
BRANCH = "refs/heads/codex/release-0.8.9-publisher"
VERSION = "0.8.9"
WAIVER = "defer-web-audit-for-sdk089"


def require(value, reason):
    if not value:
        raise ValueError(reason)


def request(url, token=None, data=None, method=None, content_type="application/json"):
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "ksadk-sdk089-release"}
    if token:
        require(urllib.parse.urlsplit(url).hostname in {"api.github.com", "uploads.github.com"},
                "Refusing to send GitHub credentials to another host")
        headers["Authorization"] = "Bearer " + token
    if data is not None:
        headers["Content-Type"] = content_type
        if not isinstance(data, bytes):
            data = json.dumps(data).encode()
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers, data=data, method=method), timeout=60) as response:
        body = response.read()
        return json.loads(body) if body else None


def validate(api, required_checks):
    pr = api.get("/pulls/127")
    require(pr["merged"] and pr["state"] == "closed", "PR #127 is not merged")
    require(pr["base"]["ref"] == "main" and pr["base"]["repo"]["full_name"] == REPO
            and pr["head"]["repo"]["full_name"] == REPO, "Unexpected PR repository")
    require(pr["head"]["sha"] == HEAD and pr["merge_commit_sha"] == SOURCE, "Unexpected reviewed source")
    require(api.get("/branches/main")["commit"]["sha"] == SOURCE, "main advanced; refusing another source")
    merged = api.get("/git/commits/" + SOURCE)
    reviewed = api.get("/git/commits/" + HEAD)
    require(merged["tree"]["sha"] == reviewed["tree"]["sha"], "Reviewed and merged trees differ")
    checks = api.pages("/commits/" + HEAD + "/check-runs?filter=latest", "check_runs")
    trusted = [c for c in checks if c["app"]["slug"] in {"github-actions", "github-advanced-security"}]
    require(set(required_checks) <= {c["name"] for c in trusted}, "Required CI checks are missing")
    require(all(c["status"] == "completed" and c["conclusion"] == "success" for c in trusted), "PR CI failed or incomplete")
    main_checks = api.pages("/commits/" + SOURCE + "/check-runs?filter=latest", "check_runs")
    require(bool(main_checks) and all(c["status"] == "completed" and c["conclusion"] == "success" for c in main_checks),
            "main CI failed or incomplete")
    latest = {}
    for review in sorted(api.pages("/pulls/127/reviews"), key=lambda r: r["id"]):
        if review["state"] != "COMMENTED":
            latest[review["user"]["login"].lower()] = review
    approvals = []
    for review in latest.values():
        login = review["user"]["login"]
        if (review["user"].get("type") != "User"
                or login.lower() == pr["user"]["login"].lower() or review["commit_id"] != HEAD):
            continue
        permission = api.get("/collaborators/" + urllib.parse.quote(login, safe="") + "/permission")["permission"]
        if permission not in {"write", "maintain", "admin"}:
            continue
        require(review["state"] != "CHANGES_REQUESTED", "A qualified reviewer requested changes")
        if review["state"] == "APPROVED":
            approvals.append({"actor": login, "permission": permission, "review_url": review["html_url"], "head_sha": HEAD})
    require(bool(approvals), "No current independent write-capable PR approval")
    for comment in api.pages("/issues/127/comments"):
        body = comment.get("body", "")
        if not body.lstrip().startswith("<!-- ksadk-release-signoff:v1 -->"):
            continue
        blocks = re.findall(r"```json\s*\n(.*?)\n```", body, re.S)
        require(len(blocks) == 1, "Malformed explicit release decision")
        signed = json.loads(blocks[0])
        if signed.get("head_sha") == HEAD and signed.get("version") == VERSION:
            login = comment["user"]["login"]
            permission = api.get("/collaborators/" + urllib.parse.quote(login, safe="") + "/permission")["permission"]
            if permission in {"write", "maintain", "admin"}:
                require(signed.get("decision") not in {"Rejected", "Withdrawn"}, "Release decision rejected or withdrawn")
    return approvals, trusted, main_checks


def authorize(sdk, output):
    require(os.environ.get("GITHUB_REPOSITORY") == REPO, "Wrong workflow repository")
    require(os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch" and os.environ.get("GITHUB_REF") == BRANCH,
            "This exception is limited to the explicit SDK 0.8.9 dispatch")
    require(os.environ.get("WEB_AUDIT_POLICY") == WAIVER, "Explicit nonblocking Web-audit disposition is required")
    require(os.environ.get("PUBLISH_TARGET", "full") in {"full", "alias-only", "finalize-only"}, "Unsupported publication target")
    require(os.environ.get("KSADK_WEB_VERSION", "0.3.22") == "0.3.22", "Web version must remain 0.3.22")
    require(subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=sdk, text=True).strip() == SOURCE, "Wrong SDK checkout")
    require(not subprocess.check_output(["git", "status", "--porcelain", "--untracked-files=all"], cwd=sdk, text=True).strip(), "SDK checkout is dirty")
    import tomllib
    project = tomllib.loads((sdk / "pyproject.toml").read_text())["project"]
    require(project["version"] == VERSION and project["requires-python"] == ">=3.12", "Unexpected package metadata")
    web = json.loads((sdk / "ksadk/studio/react-ui/package.json").read_text())
    require(web["dependencies"]["@kingsoftcloud/ksadk-web"] == "0.3.22", "Unexpected Web dependency")
    sys.path.insert(0, str(sdk / "scripts"))
    from resolve_release_approval import GitHub, read_policy
    api = GitHub(os.environ["GITHUB_TOKEN"])
    policy = read_policy((sdk / "docs/maintainer-approval-record.md").read_text(), VERSION)
    actor = os.environ["GITHUB_ACTOR"]
    permission = api.get("/collaborators/" + urllib.parse.quote(actor, safe="") + "/permission")["permission"]
    require(permission in {"write", "maintain", "admin"}, "Dispatch actor cannot authorize this release")
    approvals, checks, main_checks = validate(api, policy["required_checks"])
    record = {"version": VERSION, "sdk_source_commit": SOURCE, "reviewed_head": HEAD,
              "workflow_commit": os.environ["GITHUB_SHA"], "workflow_ref": os.environ["GITHUB_WORKFLOW_REF"],
              "workflow_run": f"https://github.com/{REPO}/actions/runs/{os.environ['GITHUB_RUN_ID']}",
              "release_authorization": {"actor": actor, "permission": permission, "event": "workflow_dispatch",
                                        "publish_target": os.environ.get("PUBLISH_TARGET", "full")},
              "web_dependency_disposition": {"identifier": "studio-npm-audit-20261204", "status": "deferred_nonblocking_for_sdk_0.8.9",
                  "security_reviewer_approval": "not_asserted", "vulnerabilities_fixed": False},
              "independent_pr_approvals": approvals,
              "pr_checks": [{"name": c["name"], "conclusion": c["conclusion"]} for c in checks],
              "main_checks": [{"name": c["name"], "conclusion": c["conclusion"]} for c in main_checks]}
    output.mkdir(parents=True, exist_ok=True)
    (output / "release-record.json").write_text(json.dumps(record, indent=2) + "\n")
    print("Verified reviewed main, independent approval and CI; Web audit sign-off deferred by", actor)


def finish(sdk, output, notes):
    authorize(sdk, output)  # Re-read main/reviews/CI after publication too.
    assets = output / "assets"
    assets.mkdir(exist_ok=True)
    files = []
    for project, directory in (("ksadk", "dist"), ("agentengine-sdk-python", "dist-alias")):
        for attempt in range(30):
            try:
                info = request(f"https://pypi.org/pypi/{project}/{VERSION}/json")
                break
            except urllib.error.HTTPError as error:
                if error.code != 404 or attempt == 29:
                    raise
                error.close()
                time.sleep(4)
        require(len(info["urls"]) == 2, "Expected one official wheel and one sdist")
        for item in info["urls"]:
            name, expected = item["filename"], item["digests"]["sha256"]
            require(Path(name).name == name and VERSION in name, "Unexpected distribution filename")
            local = sdk / directory / name
            if local.exists():
                data = local.read_bytes()
            else:
                mode = os.environ.get("PUBLISH_TARGET")
                require(mode == "finalize-only" or (project == "ksadk" and mode == "alias-only"), "Missing freshly built package")
                require(urllib.parse.urlsplit(item["url"]).hostname == "files.pythonhosted.org", "Unexpected PyPI file host")
                with urllib.request.urlopen(item["url"], timeout=60) as response:
                    data = response.read()
            require(hashlib.sha256(data).hexdigest() == expected, "PyPI and built package digest differ")
            (assets / name).write_bytes(data)
            if name.endswith(".whl"):
                with zipfile.ZipFile(assets / name) as wheel:
                    provenance = json.loads(wheel.read("ksadk/_build_provenance.json"))
                    require(provenance == {"schemaVersion": 1, "sourceCommit": SOURCE, "sourceTree": "clean", "version": VERSION},
                            "Official wheel provenance differs from reviewed main")
            files.append({"name": name, "sha256": expected, "pypi_url": item["url"]})
    record = json.loads((output / "release-record.json").read_text())
    record.update({"published": True, "packages": files, "verified_at": datetime.datetime.now(datetime.timezone.utc).isoformat()})
    (assets / "release-record.json").write_text(json.dumps(record, indent=2) + "\n")
    (assets / "SHA256SUMS").write_text("".join(f["sha256"] + "  " + f["name"] + "\n" for f in files))
    markdown = notes.read_text().replace("<WORKFLOW_URL>", record["workflow_run"]).replace("<WORKFLOW_COMMIT>", record["workflow_commit"])
    (assets / "release-record.md").write_text(markdown)
    token = os.environ["GITHUB_TOKEN"]
    base = f"https://api.github.com/repos/{REPO}"
    def get_optional(path):
        try:
            return request(base + path, token)
        except urllib.error.HTTPError as error:
            if error.code == 404:
                error.close()
                return None
            raise
    ref = get_optional("/git/ref/tags/v" + VERSION)
    if ref is None:
        tag = request(base + "/git/tags", token, {"tag": "v" + VERSION, "message": "KsADK " + VERSION + " from reviewed main " + SOURCE,
                                                 "object": SOURCE, "type": "commit"})
        ref = request(base + "/git/refs", token, {"ref": "refs/tags/v" + VERSION, "sha": tag["sha"]})
    target = ref["object"]
    while target["type"] == "tag":
        target = request(base + "/git/tags/" + target["sha"], token)["object"]
    require(target["type"] == "commit" and target["sha"] == SOURCE, "Existing release tag targets another source")
    release = get_optional("/releases/tags/v" + VERSION)
    if release is None:
        release = request(base + "/releases", token, {"tag_name": "v" + VERSION, "target_commitish": SOURCE,
                  "name": "KsADK " + VERSION, "body": markdown, "draft": False, "prerelease": False, "make_latest": "true"})
    upload = release["upload_url"].split("{", 1)[0]
    existing = {item["name"]: item for item in release["assets"]}
    for path in sorted(assets.iterdir()):
        digest = "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
        upload_name = path.name
        if path.name in existing:
            if existing[path.name].get("digest") == digest:
                continue
            require(path.name in {"release-record.json", "release-record.md"}, "Existing official asset differs; refusing overwrite")
            upload_name = path.stem + "-" + os.environ["GITHUB_RUN_ID"] + "-" + os.environ["GITHUB_RUN_ATTEMPT"] + path.suffix
        request(upload + "?name=" + urllib.parse.quote(upload_name), token, path.read_bytes(), "POST", "application/octet-stream")
    print("Official PyPI files verified; tag and Release created from main:", release["html_url"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("authorize", "finish"))
    parser.add_argument("--sdk", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--notes", type=Path)
    args = parser.parse_args()
    if args.command == "authorize":
        authorize(args.sdk.resolve(), args.output.resolve())
    else:
        require(args.notes is not None, "Release notes are required")
        finish(args.sdk.resolve(), args.output.resolve(), args.notes.resolve())
