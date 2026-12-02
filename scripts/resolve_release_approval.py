#!/usr/bin/env python3
"""Resolve real PR sign-offs into an ephemeral, validated release record.

Only GitHub API reads are performed. No source file, review, permission, tag or
release is changed. The publishing job archives the result instead of committing
an approval after the PR has already been merged.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from check_approval_record import REQUIRED_SIGNOFF_ROLES, _current_version, validate_approval_record

REPOSITORY = "kingsoftcloud/ksadk-python"
MARKER = "<!-- ksadk-release-signoff:v1 -->"
POLICY_SECTION = "GitHub Sign-Off Policy"
SHA = re.compile(r"[0-9a-f]{40}")


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def read_policy(text: str, version: str) -> dict | None:
    section = re.search(rf"^## {POLICY_SECTION}\n(.*?)(?=^## |\Z)", text, re.M | re.S)
    if section is None:
        return None  # Historical releases retain the original file-based gate.
    blocks = re.findall(r"```json\s*\n(.*?)\n```", section[1], re.S)
    require(len(blocks) == 1, "Sign-off policy requires exactly one JSON block")
    policy = json.loads(blocks[0])
    require(policy.get("schema_version") == 1, "Unsupported sign-off policy")
    require(policy.get("repository") == REPOSITORY, "Unexpected sign-off repository")
    require(policy.get("version") == version, "Sign-off policy version mismatch")
    require(type(policy.get("pull_request")) is int and policy["pull_request"] > 0, "Invalid PR")
    require(bool(SHA.fullmatch(policy.get("runtime_source", ""))), "Invalid runtime source")
    for key in ("required_checks", "required_limitations"):
        values = policy.get(key)
        require(isinstance(values, list) and bool(values), f"Missing {key}")
        require(all(isinstance(v, str) and v for v in values), f"Invalid {key}")
        require(len(set(values)) == len(values), f"Duplicate {key}")
    return policy


class GitHub:
    def __init__(self, token: str):
        require(bool(token), "GITHUB_TOKEN is required to verify release sign-offs")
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


def resolve(policy: dict, release_sha: str, api: GitHub) -> dict:
    require(bool(SHA.fullmatch(release_sha)), "Release source must be a full commit SHA")
    number = policy["pull_request"]
    pr = api.get(f"/pulls/{number}")
    require(pr["merged"] and pr["state"] == "closed", "Release PR has not been merged")
    require(pr["base"]["ref"] == "main", "Release PR must target main")
    require(pr["base"]["repo"]["full_name"] == REPOSITORY
            and pr["head"]["repo"]["full_name"] == REPOSITORY, "Unexpected PR repository")
    require(pr["merge_commit_sha"] == release_sha, "Tag/source is not the signed PR merge commit")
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

    # Comments are intentionally separate from GitHub's protected-branch review.
    # A write-capable non-author can explicitly assume all three release roles.
    comments = api.pages(f"/issues/{number}/comments")
    decisions = {}
    for comment in sorted(comments, key=lambda c: (c["updated_at"], c["id"])):
        body = comment.get("body") or ""
        if not body.lstrip().startswith(MARKER):
            continue
        user = comment["user"]
        login = user["login"]
        if user["type"] != "User" or login.lower() == pr["user"]["login"].lower():
            continue
        permission = api.get(f"/collaborators/{urllib.parse.quote(login, safe='')}/permission")
        if permission["permission"] not in {"write", "maintain", "admin"}:
            continue
        blocks = re.findall(r"```json\s*\n(.*?)\n```", body, re.S)
        require(len(blocks) == 1, f"Malformed sign-off comment #{comment['id']}")
        signed = json.loads(blocks[0])
        if signed.get("version") != policy["version"] or signed.get("head_sha") != head:
            continue  # Earlier candidates do not approve this head.
        roles = signed.get("roles")
        require(isinstance(roles, list) and bool(roles)
                and all(role in REQUIRED_SIGNOFF_ROLES for role in roles)
                and len(set(roles)) == len(roles), "Invalid sign-off roles")
        decision = signed.get("decision")
        require(decision in {"Approved", "Rejected", "Withdrawn"}, "Invalid sign-off decision")
        accepted = signed.get("accepted_limitations", [])
        require(isinstance(accepted, list) and all(isinstance(v, str) for v in accepted),
                "Invalid limitations decision")
        if decision == "Approved":
            require(set(policy["required_limitations"]) <= set(accepted),
                    "Known limitations/security disposition is missing")
        evidence = {"actor": login, "decision": decision, "permission": permission["permission"],
                    "comment_url": comment["html_url"], "comment_id": comment["id"],
                    "updated_at": comment["updated_at"], "accepted_limitations": accepted,
                    "body_sha256": hashlib.sha256(body.encode()).hexdigest()}
        for role in roles:
            decisions[(login.lower(), role)] = evidence

    signoffs = {}
    for role in REQUIRED_SIGNOFF_ROLES:
        current = [value for (actor, assigned), value in decisions.items() if assigned == role]
        require(bool(current), f"Missing real sign-off: {role}")
        require(all(value["decision"] == "Approved" for value in current),
                f"Sign-off rejected or withdrawn: {role}")
        signoffs[role] = current[-1]
    return {"schema_version": 1, "repository": REPOSITORY, "version": policy["version"],
            "pull_request": number, "release_sha": release_sha, "head_sha": head,
            "runtime_source": policy["runtime_source"], "tree_sha": merged["tree"]["sha"],
            "signoffs": signoffs,
            "checks": [{"name": c["name"], "conclusion": c["conclusion"],
                        "url": c["html_url"]} for c in trusted_checks]}


def effective_record(text: str, evidence: dict) -> str:
    text = re.sub(r"^Candidate only:.*$",
                  f"Resolved release approval: verified GitHub sign-offs for {evidence['version']}; "
                  f"release source `{evidence['release_sha']}`. The checked-in candidate remains unchanged.",
                  text, count=1, flags=re.M)
    rows = ["| Role | Name | Decision | Date |", "| --- | --- | --- | --- |"]
    for role, signed in evidence["signoffs"].items():
        rows.append(f"| {role} | @{signed['actor']} | Approved | {signed['updated_at'][:10]} |")
    text = re.sub(r"(^## Approval Sign-Off\n).*?(?=^## |\Z)",
                  lambda m: m[1] + "\n" + "\n".join(rows) + "\n\n", text, count=1, flags=re.M | re.S)
    for name in ("ksadk-python", "ksadk-web"):
        text = re.sub(rf"(^- `" + name + r"`: .*?)$",
                      lambda m: m[1] + f"; verified release source `{evidence['release_sha']}`",
                      text, count=1, flags=re.M)
    return text + "\n## Resolved GitHub Evidence\n\n" + "\n".join(
        f"- {role}: {signed['comment_url']}" for role, signed in evidence["signoffs"].items()
    ) + "\n"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--approval-record", type=Path, default=Path("docs/maintainer-approval-record.md"))
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--check-api-access", action="store_true",
                        help="Read-only candidate CI check; never creates approval evidence")
    args = parser.parse_args(argv)
    try:
        text = args.approval_record.read_text(encoding="utf-8")
        policy = read_policy(text, _current_version())
        if policy is None:
            print("Historical file-based approval gate retained")
            return 0
        require(os.environ.get("GITHUB_REPOSITORY") == REPOSITORY, "Unexpected workflow repository")
        api = GitHub(os.environ.get("GITHUB_TOKEN", ""))
        if args.check_api_access:
            pr = api.get(f"/pulls/{policy['pull_request']}")
            api.get(f"/git/commits/{pr['head']['sha']}")
            api.pages(f"/issues/{policy['pull_request']}/comments")
            api.pages(f"/commits/{pr['head']['sha']}/check-runs?filter=latest", "check_runs")
            permission = api.get(f"/collaborators/{pr['user']['login']}/permission")
            require("permission" in permission, "Invalid GitHub permissions response")
            print("Candidate API access verified; no sign-off or publication approved")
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
        record = (args.output_dir / "approval-record.md").resolve()
        record.write_text(effective_record(text, evidence), encoding="utf-8")
        checks = validate_approval_record(record, version=policy["version"],
                                         expected_current_commit=release_sha)
        require(all(c.ok for c in checks), "Resolved approval record failed the original gate")
        (args.output_dir / "github-evidence.json").write_text(
            json.dumps(evidence, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        # No shell evaluation of comment contents. Only verified SHA and runner-local path.
        with Path(os.environ["GITHUB_ENV"]).open("a", encoding="utf-8") as output:
            output.write(f"KSADK_APPROVED_SOURCE_COMMIT={release_sha}\n")
            output.write(f"KSADK_RELEASE_APPROVAL_RECORD={record}\n")
        print(f"Verified PR #{policy['pull_request']} sign-offs for {release_sha}")
        return 0
    except (ValueError, KeyError, TypeError, OSError, urllib.error.URLError,
            subprocess.CalledProcessError) as error:
        # Never dump a request/header/response body containing credentials.
        print(f"Release approval refused: {type(error).__name__}: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
