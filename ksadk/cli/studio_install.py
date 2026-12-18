"""Explicit interactive installation from the stable AgentKit Studio channel."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import tempfile
import urllib.request
from http.client import HTTPException
from pathlib import Path

import click

from ksadk.cli import studio_desktop as desktop

BASE = "https://agentkit.ks3-cn-beijing.ksyuncs.com/studio/latest/"
MAX_SIZE = 2 * 1024**3


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def _asset(manifest, target):
    win = target == "win-x64"
    platform = manifest["win" if win else "mac"]
    asset = platform if win else platform["dmgAsset"]
    suffix = "exe" if win else "dmg"
    if (
        manifest.get("schemaVersion") != 1
        or manifest.get("channel") != "stable"
        or asset.get("platform") != target
        or asset.get("signature") != ("authenticode" if win else "apple-developer-id")
        or not re.fullmatch(
            re.escape(BASE) + r"AgentKit-Studio-[a-zA-Z0-9._-]+\." + suffix, asset["url"]
        )
        or type(asset["bytes"]) is not int
        or not 0 < asset["bytes"] <= MAX_SIZE
        or len(base64.b64decode(asset["sha512"], validate=True)) != 64
        or not re.fullmatch(r"[0-9][\w.+-]{0,95}", platform["version"])
    ):
        raise ValueError("Invalid installer metadata")
    return asset, platform["version"]


def _download(opener, asset, path):
    digest = hashlib.sha512()
    size = 0
    with opener.open(asset["url"], timeout=30) as response, path.open("xb") as output:
        while chunk := response.read(1024 * 1024):
            size += len(chunk)
            if size > asset["bytes"]:
                raise ValueError("Oversized installer")
            digest.update(chunk)
            output.write(chunk)
    if size != asset["bytes"] or digest.digest() != base64.b64decode(
        asset["sha512"], validate=True
    ):
        raise ValueError("Invalid installer digest")


def _install_mac(path, temp, version):
    mount = temp / "volume"
    desktop.checked(
        [
            "/usr/bin/hdiutil",
            "attach",
            "-readonly",
            "-nobrowse",
            "-mountpoint",
            str(mount),
            str(path),
        ],
        timeout=120,
    )
    try:
        source = mount / "AgentKit Studio.app"
        if source.is_symlink() or desktop.verify_mac(source).version != version:
            raise ValueError("Wrong application version")
        desktop.checked(
            ["/usr/sbin/spctl", "--assess", "--type", "execute", str(source)], timeout=90
        )
        apps = Path.home() / "Applications"
        apps.mkdir(exist_ok=True)
        if apps.is_symlink() or (apps / source.name).exists():
            raise ValueError("Refusing to overwrite an existing app")
        with tempfile.TemporaryDirectory(dir=apps) as staging:
            copy = Path(staging) / source.name
            desktop.checked(["/usr/bin/ditto", str(source), str(copy)], timeout=180)
            desktop.verify_mac(copy)
            copy.rename(apps / source.name)
    finally:
        desktop.checked(["/usr/bin/hdiutil", "detach", str(mount)], timeout=60)


def install_stable(target):
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(BASE + "latest.json", timeout=10) as response:
            asset, version = _asset(json.loads(response.read(65537)), target)
        if not click.confirm(
            f"从 {BASE} 下载并安装 {target} 稳定版 {version} "
            f"（{asset['bytes'] / 1024**2:.1f} MiB）？",
            default=False,
        ):
            return False
        lock = desktop.inbox(create=True) / "install.lock"
        lock.touch(exist_ok=False)
        try:
            if desktop.detect(target):
                return True
            with tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / asset["url"].rsplit("/", 1)[-1]
                _download(opener, asset, path)
                if target == "mac-arm64":
                    _install_mac(path, Path(folder), version)
                else:
                    desktop.verify_windows(path)
                    desktop.checked([str(path)], timeout=900)
        finally:
            lock.unlink(missing_ok=True)
        return True
    except (OSError, HTTPException, KeyError, AttributeError, TypeError, ValueError) as exc:
        raise click.ClickException(
            f"无法完成校验或安装。请检查网络和其他安装进程，或从官网手动安装 {desktop.SITE}"
        ) from exc
