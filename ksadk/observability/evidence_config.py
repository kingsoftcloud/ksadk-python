"""Resolve collaboration evidence from deployment-owned static tracing settings."""

from __future__ import annotations

import csv
import hashlib
import json
import logging
import os
import stat
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)


class EvidenceConfigurationError(ValueError):
    """Contains deployment guidance safe to log without interpolating env values."""


def _env(key: str) -> str:
    return os.getenv(key, "").strip()


def _hosted_source() -> str:
    """The platform publishes a dedicated Langfuse OTLP route for this runtime."""
    if not _env("AGENT_RUNTIME_ID"):
        return ""
    traces_endpoint = _env("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT")
    endpoint = traces_endpoint or _env("OTEL_EXPORTER_OTLP_ENDPOINT")
    if not endpoint:
        return ""
    try:
        url = urlsplit(endpoint)
        if (
            url.scheme != "https"
            or not url.hostname
            or url.username is not None
            or url.password is not None
            or url.query
            or url.fragment
        ):
            return ""
    except ValueError:
        return ""
    path = url.path.rstrip("/")
    if not traces_endpoint and not path.endswith("/v1/traces"):
        path += "/v1/traces"
    suffix = "/api/public/otel/v1/traces"
    if not path.endswith(suffix):
        return ""
    return f"{url.scheme}://{url.netloc}{path.removesuffix(suffix)}"


def content_capture_setting() -> bool | None:
    """True or False applies to all evidence. None selects managed A2A payloads only."""
    explicit = os.getenv("KSADK_EVIDENCE_CAPTURE_CONTENT")
    if explicit is None or not explicit.strip():
        # Managed deployments can represent a deleted environment variable as an empty string.
        setting = "unset" if explicit is None else "blank"
        capture = None if _hosted_source() else False
    else:
        setting = "configured"
        capture = explicit.lower() in {"1", "true"}
    logger.info(
        "Evidence content capture: setting=%s mode=%s",
        setting,
        {None: "managed-a2a", True: "all", False: "off"}[capture],
    )
    return capture


def enabled() -> bool:
    if _env("OTEL_SDK_DISABLED").lower() in {"1", "true"}:
        return False
    explicit = os.getenv("KSADK_EVIDENCE_ENABLED")
    requested = (
        explicit.strip().lower() in {"1", "true"}
        if explicit is not None
        else bool(_hosted_source())
    )
    if not requested:
        return False
    # Per-request tracing routes own their tenant binding and must never emit
    # evidence through static deployment credentials.
    from ksadk.tracing.setup import uses_routed_tracing

    return not uses_routed_tracing()


def evidence_destination() -> tuple[str, str]:
    source = _env("KSADK_EVIDENCE_SOURCE_ID")
    project = _env("KSADK_EVIDENCE_PROJECT_ID")
    hosted_source = _hosted_source()
    if hosted_source:
        source = source or hosted_source
        # Runtime escapes literal commas, backslashes and equals signs in values.
        # Splitting the raw resource string on commas would let a label look
        # like another resource attribute.
        fields = next(
            csv.reader([_env("OTEL_RESOURCE_ATTRIBUTES")], quoting=csv.QUOTE_NONE, escapechar="\\"),
            [],
        )
        projects = {
            v.strip()
            for k, _, v in (part.partition("=") for part in fields)
            if k.strip() == "agentengine.langfuse_project_id" and v.strip()
        }
        projects.update(v for v in (_env("LANGFUSE_PROJECT_ID"), project) if v)
        if len(projects) > 1:
            raise EvidenceConfigurationError("conflicting deployment Langfuse project bindings")
        project = next(iter(projects), "")
    if not source or not project:
        raise EvidenceConfigurationError(
            "set KSADK_EVIDENCE_SOURCE_ID and the actual Langfuse project "
            "(agentengine.langfuse_project_id or KSADK_EVIDENCE_PROJECT_ID)"
        )
    return source, project


def journal_path(source: str, project: str) -> Path:
    explicit = _env("KSADK_EVIDENCE_DB")
    if explicit:
        return Path(explicit).expanduser()
    runtime = _env("AGENT_RUNTIME_ID")
    if not runtime or not _hosted_source():
        raise EvidenceConfigurationError(
            "set KSADK_EVIDENCE_DB to a persistent writable SQLite path"
        )
    scope = json.dumps([runtime, source, project], ensure_ascii=False).encode()
    filename = hashlib.sha256(scope).hexdigest() + ".sqlite"
    state_dir = _env("KSADK_RUNTIME_STATE_DIR")
    session_path = _env("KSADK_SESSION_PATH")
    if state_dir:
        return Path(state_dir).expanduser() / "evidence" / filename
    if session_path and session_path != ":memory:":
        return Path(session_path).expanduser().parent / "evidence" / filename
    # Without a mounted state directory, retries survive a process restart on
    # the same filesystem, but the queue cannot survive pod replacement.
    root = Path(tempfile.gettempdir()) / f"ksadk-evidence-{os.getuid()}"
    root.mkdir(mode=0o700, exist_ok=True)
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise EvidenceConfigurationError(
            "set KSADK_EVIDENCE_DB to a private writable journal location"
        )
    return root / filename
