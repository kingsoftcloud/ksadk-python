"""MCP 制品的上传与缓存。"""

import json
import os
import re
from dataclasses import asdict, is_dataclass
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from ksadk.cli.error_utils import remote_error, validation_error
from ksadk.cli.ui import capture_standard_output, print_info, print_rule, print_success


def _normalize_upload_region(region: str) -> str:
    return "cn-beijing-6" if str(region or "").strip().lower() == "pre-online" else region


def mcp_object_prefix(name: str) -> str:
    # A display name may contain URL delimiters or path separators.
    segment = re.sub(r"[^a-zA-Z0-9_-]+", "_", name).strip("_") or "mcp"
    return f"mcps/{segment}"


def cached_mcp_code(
    project_dir: Path, detection_result, *, region: str, bucket: str | None
) -> str | None:
    """Only reuse an uploaded MCP ZIP whose project inputs and upload target still match."""
    from ksadk.builders.mcp_builder import MCPCodeBuilder

    try:
        raw = (project_dir / ".agentengine" / "build-metadata.json").read_text(encoding="utf-8")
        metadata = json.loads(raw).get("metadata") or {}
        reference = metadata.get("ks3_path")
        fingerprint = metadata.get("mcp_code_fingerprint")
        if not fingerprint or not isinstance(reference, str):
            return None
        uri = urlsplit(reference)
        upload_region = _normalize_upload_region(region)
        target = bucket or os.getenv("KS3_BUCKET")
        if not target and (account := os.getenv("KSYUN_ACCOUNT_ID")):
            target = f"agentengine-{account}-{upload_region}"
        if (
            metadata.get("ks3_region") != upload_region
            or uri.scheme != "ks3"
            or not re.fullmatch(r"/mcps/[a-zA-Z0-9_-]+/code_[0-9a-f]{32}\.zip", uri.path)
            or uri.query
            or uri.fragment
            or uri.netloc != metadata.get("ks3_bucket")
            or not target
            or target != uri.netloc
        ):
            return None
    except (OSError, ValueError, AttributeError):
        return None
    current = MCPCodeBuilder(project_dir)._build_input_fingerprint(detection_result)
    return reference if fingerprint == current["fingerprint"] else None


def _persist_mcp_build_metadata(
    mcp_path: Path, build_result, *, artifact_type: str, artifact_reference: str
) -> None:
    metadata_file = mcp_path / ".agentengine" / "build-metadata.json"
    if is_dataclass(build_result) and not isinstance(build_result, type):
        payload = asdict(build_result)
    else:
        payload = {
            "success": bool(getattr(build_result, "success", False)),
            "artifact_path": getattr(build_result, "artifact_path", None),
            "artifact_size": int(getattr(build_result, "artifact_size", 0) or 0),
            "metadata": dict(getattr(build_result, "metadata", {}) or {}),
            "error_message": getattr(build_result, "error_message", None),
        }
    payload["metadata"] = dict(payload.get("metadata") or {})

    if artifact_type == "Code":
        payload["metadata"]["ks3_path"] = artifact_reference
    else:
        payload["metadata"]["image"] = artifact_reference
        payload["image"] = artifact_reference

    def _serialize(obj):
        if isinstance(obj, Path):
            return str(obj)
        raise TypeError(f"Object of type {type(obj)} is not JSON serializable")

    metadata_file.parent.mkdir(parents=True, exist_ok=True)

    with open(metadata_file, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, default=_serialize)


async def _build_code_artifact(
    *,
    mcp_path: Path,
    mcp_name: str,
    region: str,
    ks3_bucket: str | None,
    no_cache: bool,
    push: bool,
):
    from ksadk.builders.ks3_uploader import KS3Uploader
    from ksadk.builders.mcp_builder import MCPCodeBuilder

    print_rule(f"构建代码包: {mcp_name}")
    builder = MCPCodeBuilder(mcp_path, config={"no_cache": no_cache})
    with capture_standard_output():
        build_result = builder.build()

    if not build_result.success:
        raise validation_error(build_result.error_message or "构建失败")

    artifact_reference = str(build_result.artifact_path or "")
    if push:
        print_rule("上传到 KS3")
        upload_region = _normalize_upload_region(region)
        uploader = KS3Uploader(region=upload_region, bucket=ks3_bucket, public_read=False)
        object_key = f"{mcp_object_prefix(mcp_name)}/code_{uuid4().hex}.zip"
        artifact_path = build_result.artifact_path
        if artifact_path is None:
            raise validation_error("构建成功但未生成 artifact_path")
        with capture_standard_output():
            ks3_path = await uploader.upload(artifact_path, object_key)
        if not ks3_path:
            raise remote_error("KS3 上传失败")
        artifact_reference = ks3_path
        build_result.metadata["ks3_path"] = ks3_path
        build_result.metadata["ks3_bucket"] = uploader.bucket_name
        build_result.metadata["ks3_region"] = upload_region
        manifest = builder._load_input_fingerprint(artifact_path)
        if manifest:
            build_result.metadata["mcp_code_fingerprint"] = manifest["fingerprint"]
        print_success(f"上传成功: {ks3_path}")
    else:
        print_info("跳过上传 (使用 --push 上传到 KS3)")

    return build_result, artifact_reference
