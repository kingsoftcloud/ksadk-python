#!/usr/bin/env python3
"""Verify the merged PR, native GitHub approval and CI before PyPI uploads.

All GitHub requests are read-only. The publishing job archives the verified
source, review and check identifiers without storing any review bodies.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from check_approval_record import _current_version, validate_approval_record

REPOSITORY = "kingsoftcloud/ksadk-python"
POLICY_SECTION = "GitHub Release Policy"
SHA = re.compile(r"[0-9a-f]{40}")


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def read_policy(text: str, version: str) -> dict:
    sections = re.findall(rf"^## {POLICY_SECTION}\n(.*?)(?=^## |\Z)", text, re.M | re.S)
    require(len(sections) == 1, "Expected exactly one GitHub release policy")
    blocks = re.findall(r"```json\s*\n(.*?)\n```", sections[0], re.S)
    require(len(blocks) == 1, "Release policy requires exactly one JSON block")
    policy = json.loads(blocks[0])
    require(isinstance(policy, dict) and policy.get("schema_version") == 2,
            "Unsupported release policy")
    require(policy.get("repository") == REPOSITORY, "Unexpected release repository")
    require(policy.get("version") == version, "Release policy version mismatch")
    require(type(policy.get("pull_request")) is int and policy["pull_request"] > 0, "Invalid PR")
    require(bool(SHA.fullmatch(policy.get("runtime_source", ""))), "Invalid runtime source")
    checks = policy.get("required_checks")
    require(isinstance(checks, list) and bool(checks), "Missing required checks")
    require(all(isinstance(v, str) and v.strip() for v in checks), "Invalid required checks")
    require(len(set(checks)) == len(checks), "Duplicate required checks")
    return policy


class GitHub:
    def __init__(self, token: str):
        require(bool(token), "GITHUB_TOKEN is required to verify the release source")
        self.token = token

    def get(self, path: str):
        request = urllib.request.Request(
            f"https://api.github.com/repos/{REPOSITORY}{path}",
            headers={"Authorization": f"Bearer {self.token}",
                     "Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2022-11-28"},
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)

    def pages(self, path: str, key: str | None = None) -> list:
        result = []
        for page in range(1, 101):
            data = self.get(f"{path}{'&' if '?' in path else '?'}per_page=100&page={page}")
            rows = data[key] if key else data
            require(isinstance(rows, list), "Invalid GitHub list response")
            result.extend(rows)
            if len(rows) < 100:
                return result
        raise ValueError("GitHub pagination limit reached; refusing incomplete evidence")


def approved_review(pr: dict, number: int, api: GitHub) -> dict:
    """Return a current native approval. An ordinary review comment changes no decision."""
    reviews = api.pages(f"/pulls/{number}/reviews")
    author = pr["user"]["login"].casefold()
    latest = {}
    # The reviews endpoint returns chronological results across pages.
    for review in reviews:
        user = review.get("user") or {}
        login = user.get("login")
        if not login or user.get("type") != "User" or login.casefold() == author:
            continue
        if review["state"] in {"APPROVED", "CHANGES_REQUESTED", "DISMISSED"}:
            latest[login.casefold()] = review

    for review in latest.values():
        if review["state"] != "APPROVED" or review.get("commit_id") != pr["head"]["sha"]:
            continue
        login = review["user"]["login"]
        permission = api.get(f"/collaborators/{urllib.parse.quote(login, safe='')}/permission")
        if permission["permission"] in {"write", "maintain", "admin"}:
            return {"reviewer": login, "review_id": review["id"], "url": review["html_url"],
                    "commit_id": review["commit_id"], "submitted_at": review["submitted_at"]}
    raise ValueError("No independent GitHub approval for the final PR head")


def resolve(policy: dict, release_sha: str, api: GitHub) -> dict:
    require(bool(SHA.fullmatch(release_sha)), "Release source must be a full commit SHA")
    number = policy["pull_request"]
    pr = api.get(f"/pulls/{number}")
    require(pr["merged"] and pr["state"] == "closed", "Release PR has not been merged")
    require(pr["base"]["ref"] == "main", "Release PR must target main")
    require(pr["base"]["repo"]["full_name"] == REPOSITORY
            and pr["head"]["repo"]["full_name"] == REPOSITORY, "Unexpected PR repository")
    require(pr["merge_commit_sha"] == release_sha, "Tag/source is not the reviewed PR merge commit")
    head = pr["head"]["sha"]
    require(bool(SHA.fullmatch(head)), "Invalid PR head")
    merged = api.get(f"/git/commits/{release_sha}")
    reviewed = api.get(f"/git/commits/{head}")
    require(merged["tree"]["sha"] == reviewed["tree"]["sha"],
            "Merged tree differs from the reviewed PR head; review the changed candidate")
    for base, tip, label in ((release_sha, "main", "main"),
                             (policy["runtime_source"], head, "runtime source")):
        comparison = api.get(f"/compare/{base}...{tip}")
        require(comparison["status"] in {"ahead", "identical"}, f"Source is not on {label}")

    checks = api.pages(f"/commits/{head}/check-runs?filter=latest", "check_runs")
    trusted_checks = [c for c in checks if c["app"]["slug"] in
                      {"github-actions", "github-advanced-security"}]
    names = {c["name"] for c in trusted_checks}
    require(set(policy["required_checks"]) <= names, "Required PR checks are missing")
    require(all(c["status"] == "completed" and c["conclusion"] == "success"
                for c in trusted_checks), "PR checks are incomplete or unsuccessful")

    return {"schema_version": 2, "repository": REPOSITORY, "version": policy["version"],
            "pull_request": number, "release_sha": release_sha, "head_sha": head,
            "runtime_source": policy["runtime_source"], "tree_sha": merged["tree"]["sha"],
            "approval": approved_review(pr, number, api),
            "checks": [{"name": c["name"], "conclusion": c["conclusion"],
                        "url": c["html_url"]} for c in trusted_checks]}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--approval-record", type=Path, default=Path("docs/maintainer-approval-record.md"))
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--check-api-access", action="store_true",
                        help="Read-only candidate CI check; never creates approval evidence")
    args = parser.parse_args(argv)
    try:
        text = args.approval_record.read_text(encoding="utf-8")
        version = _current_version()
        policy = read_policy(text, version)
        checks = validate_approval_record(args.approval_record, version=version)
        require(all(check.ok for check in checks), "Release metadata check failed")
        require(os.environ.get("GITHUB_REPOSITORY") == REPOSITORY, "Unexpected workflow repository")
        api = GitHub(os.environ.get("GITHUB_TOKEN", ""))
        if args.check_api_access:
            pr = api.get(f"/pulls/{policy['pull_request']}")
            api.get(f"/git/commits/{pr['head']['sha']}")
            api.pages(f"/pulls/{policy['pull_request']}/reviews")
            api.pages(f"/commits/{pr['head']['sha']}/check-runs?filter=latest", "check_runs")
            permission = api.get(f"/collaborators/{pr['user']['login']}/permission")
            require("permission" in permission, "Invalid GitHub permissions response")
            print("Candidate API access verified; no release authorized")
            return 0
        event, ref = os.environ.get("GITHUB_EVENT_NAME"), os.environ.get("GITHUB_REF")
        require(event in {"release", "workflow_dispatch"}, "Untrusted publication event")
        allowed_refs = {f"refs/tags/v{policy['version']}"}
        if event == "workflow_dispatch":
            allowed_refs.add("refs/heads/main")
        require(ref in allowed_refs, "Publication ref does not match main or the version tag")
        release_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
        evidence = resolve(policy, release_sha, api)
        args.output_dir.mkdir(parents=True, exist_ok=True)
        (args.output_dir / "github-evidence.json").write_text(
            json.dumps(evidence, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"Verified GitHub review and CI for PR #{policy['pull_request']} at {release_sha}")
        return 0
    except (ValueError, KeyError, TypeError, AttributeError, OSError, urllib.error.URLError,
            subprocess.CalledProcessError) as error:
        # Never dump a request/header/response body containing credentials.
        print(f"Release approval refused: {type(error).__name__}: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
