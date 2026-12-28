"""Content fingerprints and Git identity for bundled Python sources."""

from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path
from typing import Any, List, Optional

BUILD_INFO_SCHEMA = "ksadk-build-info/v1"


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _bundled_content_fingerprint(files: List[Any]) -> str:
    """对 (relative, file_path) 列表计算确定性内容指纹。

    指纹只依赖相对路径与逐文件 sha256，同一来源目录重复打包结果一致，
    可用于在线上快速判断 zip 里的源码快照是否与某次构建/提交一致。
    """

    digest = hashlib.sha256()
    digest.update(f"fingerprint:{BUILD_INFO_SCHEMA}\n".encode("utf-8"))
    for relative, file_path in sorted(files, key=lambda item: item[0]):
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        digest.update(_sha256_file(file_path).encode("ascii"))
        digest.update(b"\n")
    return digest.hexdigest()


def _git_provenance(start: Path) -> Optional[dict]:
    """返回 start 所在 git 仓库的提交信息;非 git 目录返回 None。"""

    def _git(*args: str) -> Optional[str]:
        try:
            proc = subprocess.run(
                ["git", "-C", str(start), *args],
                capture_output=True,
                text=True,
                timeout=10,
            )
        except Exception:
            return None
        if proc.returncode != 0:
            return None
        return proc.stdout.strip()

    toplevel = _git("rev-parse", "--show-toplevel")
    if not toplevel:
        return None
    commit = _git("rev-parse", "HEAD")
    branch = _git("rev-parse", "--abbrev-ref", "HEAD")
    status = _git("status", "--porcelain")
    return {
        "repo_root": toplevel,
        "commit": commit,
        "branch": branch or None,
        "dirty": bool(status),
    }
