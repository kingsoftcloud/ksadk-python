"""Verify installed applications and exchange short-lived local workspace requests."""

from __future__ import annotations

import json
import os
import platform
import plistlib
import re
import secrets
import stat
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import click

SITE = "https://kingsoftcloud.github.io/agentkit-studio/"
PRODUCT = "com.kingsoftcloud.agentkit-studio"
TEAM = "36PUU93BJ2"
WINDOWS_PUBLISHER = "Beijing Kingsoft Cloud Network Technology Corporation Limited"


@dataclass(frozen=True)
class App:
    path: Path
    version: str


def target_platform():
    if (
        sys.platform == "darwin"
        and platform.machine() == "arm64"
        and int(platform.mac_ver()[0].split(".")[0]) >= 13
    ):
        return "mac-arm64"
    if (
        sys.platform == "win32"
        and platform.machine().lower() in ("amd64", "x86_64")
        and sys.getwindowsversion().build >= 22000
    ):
        return "win-x64"
    return None


def clean_env():
    keep = (
        "HOME",
        "USER",
        "LANG",
        "SYSTEMROOT",
        "SystemRoot",
        "USERPROFILE",
        "LOCALAPPDATA",
        "APPDATA",
        "TEMP",
        "TMP",
        "TMPDIR",
        "WINDIR",
        "ProgramFiles",
        "ProgramData",
    )
    return {key: os.environ[key] for key in keep if key in os.environ}


def checked(args, timeout=30):
    return subprocess.run(
        args,
        check=True,
        cwd=Path.home(),
        env=clean_env(),
        capture_output=True,
        timeout=timeout,
        stdin=subprocess.DEVNULL,
    ).stdout


def verify_mac(path):
    info = plistlib.loads((path / "Contents/Info.plist").read_bytes())
    if info.get("CFBundleIdentifier") != PRODUCT:
        raise ValueError("Unexpected application")
    checked(
        [
            "/usr/bin/codesign",
            "--verify",
            "--strict",
            "-R",
            f'=identifier "{PRODUCT}" and anchor apple generic '
            f'and certificate leaf[subject.OU] = "{TEAM}"',
            str(path),
        ]
    )
    return App(path, info["CFBundleShortVersionString"])


def verify_windows(path):
    # The literal path goes through the environment, never through script interpolation.
    script = r"""
    $ErrorActionPreference = 'Stop'
    $s = Get-AuthenticodeSignature -LiteralPath $env:STUDIO_VERIFY_FILE
    if ($s.Status -ne 'Valid') { exit 1 }
    $publisher = $s.SignerCertificate.GetNameInfo('SimpleName',$false)
    if ($publisher -ne $env:STUDIO_PUBLISHER) { exit 1 }
    $info = (Get-Item -LiteralPath $env:STUDIO_VERIFY_FILE).VersionInfo
    if ($info.ProductName -ne 'AgentKit Studio') { exit 1 }
    Write-Output $info.ProductVersion
    """
    shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    version = (
        subprocess.run(
            [str(shell), "-NoProfile", "-NonInteractive", "-Command", script],
            env={
                **clean_env(),
                "STUDIO_VERIFY_FILE": str(path),
                "STUDIO_PUBLISHER": WINDOWS_PUBLISHER,
            },
            cwd=Path.home(),
            check=True,
            capture_output=True,
            timeout=30,
        )
        .stdout.decode()
        .strip()
    )
    return App(path, version)


def detect(target):
    if target == "mac-arm64":
        paths = [
            root / "AgentKit Studio.app"
            for root in (Path("/Applications"), Path.home() / "Applications")
        ]
    elif target == "win-x64":
        paths = [
            root / folder / "AgentKit Studio.exe"
            for root in (
                Path(os.environ["LOCALAPPDATA"]) / "Programs",
                Path(os.environ["ProgramFiles"]),
            )
            for folder in ("AgentKit Studio", "agentkit-studio")
        ]
    else:
        return None
    for path in paths:
        if not path.exists() or path.is_symlink():
            continue
        try:
            app = verify_mac(path) if target == "mac-arm64" else verify_windows(path)
            if re.fullmatch(r"[\w.+-]{1,96}", app.version):
                return app
        except (
            KeyError,
            OSError,
            ValueError,
            plistlib.InvalidFileException,
            subprocess.SubprocessError,
        ):
            continue
    return None


def inbox(create=False):
    root = Path.home() / ".ksadk-studio"
    if create:
        root.mkdir(mode=0o700, exist_ok=True)
    info = root.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or root.resolve() != root
        or (os.name == "posix" and (info.st_uid != os.getuid() or info.st_mode & 0o077))
    ):
        raise ValueError("Unsafe desktop request directory")
    return root


def protocol_status():
    try:
        ready = inbox() / "ready-v1"
        if not ready.is_symlink() and 0 <= time.time() - ready.stat().st_mtime < 12:
            return "v1 在线"
    except (OSError, ValueError):
        pass
    return "待应用启动后确认"


def activate(app):
    if sys.platform == "darwin":
        checked(["/usr/bin/open", str(app.path)])
    else:
        subprocess.Popen(
            [str(app.path)],
            cwd=Path.home(),
            env=clean_env(),
            close_fds=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )


def launch(app, workspace, timeout=60):
    if workspace is None:
        activate(app)
        return
    root = inbox(create=True)
    key = secrets.token_hex(16)
    request, reply, temp = (root / f"{key}.{suffix}" for suffix in ("request", "reply", "tmp"))
    try:
        with temp.open("x", encoding="utf-8") as stream:
            json.dump(
                dict(
                    protocolVersion=1,
                    requestId=key,
                    action="openWorkspace",
                    workspacePath=str(workspace),
                ),
                stream,
                ensure_ascii=False,
            )
        temp.replace(request)
        activate(app)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if reply.exists() and not reply.is_symlink() and reply.stat().st_size <= 1024:
                ack = json.loads(reply.read_bytes())
                if (
                    not isinstance(ack, dict)
                    or type(ack.get("protocolVersion")) is not int
                    or ack["protocolVersion"] != 1
                    or ack.get("requestId") != key
                ):
                    raise click.ClickException("工作区回执无效。")
                status = ack.get("status")
                if status == "opened":
                    return
                if status != "accepted":
                    raise click.ClickException("应用未打开目录，请检查确认提示、路径和桌面版本。")
            time.sleep(0.2)
        raise click.ClickException(
            "未收到打开回执，请在应用内检查工作区。旧版需手动选择目录或升级。"
        )
    finally:
        for path in (temp, request, reply):
            path.unlink(missing_ok=True)
