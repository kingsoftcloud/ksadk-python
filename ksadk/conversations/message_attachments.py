"""Compact message attachments. Inline references are locators, never credentials."""

from __future__ import annotations

import base64
import binascii
import hashlib
import re
from collections.abc import Mapping
from urllib.parse import quote

HISTORY_PREFIX = "ae-history://v1/"
_HISTORY = re.compile(r"ae-history://v1/([1-9][0-9]{0,17})/([0-9]{1,6})/[a-f0-9]{32}")
_MIME = re.compile(r"[\w.+-]+/[\w.+-]+", re.ASCII)
_RESERVED_REFERENCE = re.compile(r"\s*(?:data|ae-history):", re.IGNORECASE)
_PREVIEW = {"image/png", "image/jpeg", "image/gif", "image/webp"}


def _obj(value):
    return value if isinstance(value, Mapping) else {}


def _parts(event):
    parts = _obj(event.get("Content")).get("parts")
    return parts if isinstance(parts, list) else []


def _image_url(part):
    value = part.get("image_url")
    return value if isinstance(value, str) else _obj(value).get("url")


def _inline(part):
    inline = _obj(part.get("inlineData") or part.get("inline_data"))
    data = inline.get("data") or part.get("file_data")
    mime = inline.get("mimeType") or inline.get("mime_type")
    image = _image_url(part)
    if isinstance(image, str) and image.startswith("data:image/"):
        data = image
    if not isinstance(data, str) or not data:
        return None
    if data.startswith("data:"):
        header, _, data = data.partition(",")
        if not header.endswith(";base64") or not data:
            return None
        mime = header[5:-7]
    if not data.isascii() or len(data) > 28_000_000:
        return None
    return data, mime


def _uri(info):
    value = info.get("file_uri") or info.get("fileUri")
    return value if isinstance(value, str) else ""


def _reference(uri):
    # Preserve legacy file references as metadata only. Never echo an embedded
    # data URL or accept a pre-built history locator as an original file.
    return isinstance(uri, str) and bool(uri.strip()) and not _RESERVED_REFERENCE.match(uri)


def _reference_info(file, part, metadata):
    def first(*fields):
        return next(
            (src[key] for src in (file, part, metadata) for key in fields if src.get(key)), ""
        )

    return {
        "display_name": first("display_name", "displayName", "filename"),
        "mime_type": first("mime_type", "mimeType"),
        "size_bytes": metadata.get("size_bytes")
        or metadata.get("sizeBytes")
        or first("size_bytes", "sizeBytes"),
    }


def _descriptor(uri, info, mime=None, size=0):
    mime = str(mime or info.get("mime_type") or info.get("mimeType") or "")
    if not _MIME.fullmatch(mime):
        mime = ""
    name = str(info.get("display_name") or info.get("displayName") or info.get("filename") or "")
    try:
        size = max(0, int(info.get("size_bytes") or info.get("sizeBytes") or size))
    except (ValueError, TypeError, OverflowError):
        size = 0
    return {
        "file_uri": uri,
        "name": name,
        "mime": mime,
        "size": size,
        "is_image": mime.lower().startswith("image/"),
        "url": "/agentengine/api/v1/AttachmentContent?FileUri=" + quote(uri, safe=""),
    }


def _inline_descriptor(event, index, data, mime, info):
    seq = event.get("SeqId")
    if type(seq) is not int or seq <= 0 or not event.get("SessionId") or not event.get("EventId"):
        return None
    # A stale locator must not resolve a different event or a replaced part.
    digest = hashlib.sha256()
    for key in ("SessionId", "EventId"):
        digest.update(str(event[key]).encode() + b"\0")
    digest.update(data.encode("ascii"))
    uri = f"{HISTORY_PREFIX}{seq}/{index}/{digest.hexdigest()[:32]}"
    size = len(data) * 3 // 4 - (2 if data.endswith("==") else int(data.endswith("=")))
    result = _descriptor(uri, info, mime, size)
    result["name"] = result["name"] or ("uploaded_image" if result["is_image"] else "uploaded_file")
    return result


def event_attachments(event):
    """Read only user input, preserving part order and separate same-named files."""
    if event.get("EventType") != "user_message":
        return []
    items = _obj(event.get("Metadata")).get("attachments")
    metadata = [m for m in items if isinstance(m, Mapping)] if isinstance(items, list) else []
    refs = {_uri(m): m for m in metadata if _uri(m)}
    inline_meta = iter(m for m in metadata if not _uri(m))
    result = {}
    for index, value in enumerate(_parts(event)):
        part = _obj(value)
        file = _obj(part.get("fileData") or part.get("file_data"))
        uri = _uri(file) or part.get("file_url")
        if not uri:
            image = _image_url(part)
            if isinstance(image, str) and image.startswith(("ae-upload://", "ksadk-upload://")):
                uri = image
        if _reference(uri):
            info = _reference_info(file, part, refs.get(uri, {}))
            att = _descriptor(uri, info)
            if not att["mime"] and part.get("type") == "input_image":
                att.update(mime="image/png", is_image=True)
            result.setdefault(uri, att)
            continue
        inline = _inline(part)
        if not inline:
            continue
        data, mime = inline
        info = {**part, **_obj(part.get("inlineData")), **next(inline_meta, {})}
        att = _inline_descriptor(event, index, data, mime, info)
        if att:
            result.setdefault(att["file_uri"], att)
    for uri, info in refs.items():
        if _reference(uri) and uri not in result:
            result[uri] = _descriptor(uri, info)
    return list(result.values())


def history_seq(uri):
    match = _HISTORY.fullmatch(uri)
    return int(match[1]) if match else None


def read_inline(event, uri):
    """Call only on an authorized, exact user event. Never follow external URLs."""
    match = _HISTORY.fullmatch(uri)
    if not match or event.get("SeqId") != int(match[1]):
        return None
    index = int(match[2])
    parts = _parts(event)
    if index >= len(parts):
        return None
    att = next((a for a in event_attachments(event) if a["file_uri"] == uri), None)
    inline = _inline(_obj(parts[index]))
    if not att or not inline:
        return None
    try:
        raw = base64.b64decode(inline[0], validate=True)
    except (ValueError, binascii.Error):
        return None
    mime = att["mime"] or "application/octet-stream"
    return raw, att["name"], mime, "inline" if mime in _PREVIEW else "attachment"
