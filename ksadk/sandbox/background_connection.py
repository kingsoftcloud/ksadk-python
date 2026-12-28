"""Validate sandbox background task connections without persisting credentials."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated, Literal, Protocol
from urllib.parse import urlsplit, urlunsplit

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator

from pydantic.alias_generators import to_camel
from ksadk.sandbox.e2b_connection import ExplicitE2BConnection

Identifier = Annotated[str, Field(strict=True, min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")]


class ConnectionTarget(BaseModel):
    model_config = ConfigDict(
        alias_generator=to_camel, populate_by_name=True, extra="forbid", frozen=True
    )

    connection_ref: Identifier
    tenant_ref: Identifier
    principal_ref: Identifier
    endpoint: str
    auth_mode: Literal["signed", "sts", "token"]

    @field_validator("endpoint")
    @classmethod
    def canonical_endpoint(cls, value: str) -> str:
        if any(char.isspace() for char in value) or "\\" in value:
            raise ValueError("Invalid resource endpoint")
        url = urlsplit(value)
        if (
            url.scheme not in {"http", "https"}
            or not url.hostname
            or url.username is not None
            or url.password is not None
            or url.query
            or url.fragment
            or "%" in url.hostname
        ):
            raise ValueError("Resource endpoint must be an explicit HTTP service URL")
        port = url.port  # validates port range and syntax
        host = url.hostname.encode("idna").decode("ascii").lower()
        if ":" in host:
            host = f"[{host}]"
        if port is not None and (url.scheme, port) not in {("http", 80), ("https", 443)}:
            host += f":{port}"
        return urlunsplit((url.scheme, host, url.path.rstrip("/"), "", ""))


# The five identity fields serialized into the frozen sandbox.json connection.
# The API key is never part of this projection.
_IDENTITY_FIELDS = ("connection_ref", "tenant_ref", "principal_ref", "endpoint", "auth_mode")


class BackgroundConnectionTarget(BaseModel):
    """Non-sensitive frozen connection identity for an E2B background sandbox.

    ``connection`` is the canonical SDK ``ConnectionTarget`` (the five identity
    fields). ``domain`` and ``traffic_source`` are the E2B transport parameters
    needed to build an ``ExplicitE2BConnection``. No credential is carried here;
    authority is the full typed identity, never just the endpoint.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    connection: ConnectionTarget
    domain: str
    traffic_source: str

    @field_validator("domain")
    @classmethod
    def _domain_is_hostname(cls, value: str) -> str:
        import re

        if not re.fullmatch(r"[a-zA-Z0-9]+(?:[.-][a-zA-Z0-9-]+)*", value):
            raise ValueError("E2B domain must be an explicit hostname")
        return value

    @model_validator(mode="after")
    def _e2b_https_token(self) -> "BackgroundConnectionTarget":
        # The SDK ExplicitE2BConnection requires an HTTPS origin and a single
        # bearer token. The declared identity must match that contract: an
        # HTTPS endpoint with no path and token auth_mode. A signed/STS
        # connection is a different credential shape and is not background-E2B.
        url = urlsplit(self.connection.endpoint)
        if url.scheme != "https" or url.path not in {"", "/"}:
            raise ValueError(
                "Background E2B connection requires an explicit HTTPS origin endpoint"
            )
        if self.connection.auth_mode != "token":
            raise ValueError("Background E2B connection requires token auth_mode")
        return self

    def to_dict(self) -> dict:
        """Serialize the non-sensitive typed identity for sandbox.json freezing.

        Round-trips through :meth:`from_dict`. The API key is never included.
        """
        identity = self.connection.model_dump()
        return {
            **{name: identity[name] for name in _IDENTITY_FIELDS},
            "domain": self.domain,
            "traffic_source": self.traffic_source,
        }

    @classmethod
    def from_dict(cls, data: object) -> "BackgroundConnectionTarget | None":
        """Reconstruct a target frozen in sandbox.json, or None if damaged.

        None means the frozen connection is not a provable typed identity
        (legacy api_url/domain/traffic_source record, or corrupt). Callers
        treat None as ``unknown`` — never as an absent/absent authority.
        """
        if not isinstance(data, dict):
            return None
        try:
            return cls(
                connection=ConnectionTarget(
                    connection_ref=data.get("connection_ref", ""),
                    tenant_ref=data.get("tenant_ref", ""),
                    principal_ref=data.get("principal_ref", ""),
                    endpoint=data.get("endpoint", ""),
                    auth_mode=data.get("auth_mode", "token"),
                ),
                domain=data.get("domain", ""),
                traffic_source=data.get("traffic_source", ""),
            )
        except Exception:
            return None

    def authority_matches(self, other: "BackgroundConnectionTarget") -> bool:
        """Full typed identity equality — the authority test.

        Key rotation under the same identity is permitted (the key is not part
        of the target); a different ``tenant_ref`` / ``principal_ref`` is a
        different authority even when the endpoint is identical.
        """
        return self == other


class BackgroundCredentialResolver(Protocol):
    """Host credential provider: resolve the E2B api_key for a declared target.

    Same authority as launch. The resolver must refuse a target whose identity
    differs from the connection it is bound to — it never hands another
    authority's key to a different declaration. Key rotation under the same
    identity is permitted.
    """

    def resolve_api_key(self, target: BackgroundConnectionTarget) -> SecretStr: ...


@dataclass(frozen=True)
class BackgroundHostDeclaration:
    """Host-declared background connection: a typed target + credential resolver.

    Constructed by the Studio host from a declared resource connection (see
    :func:`build_background_host_declaration`). ``None`` means the E2B
    background capability is not declared — launch/query/stop/cold/delete all
    report ``unknown`` with zero backend calls rather than falling back to env.
    """

    target: BackgroundConnectionTarget
    resolver: BackgroundCredentialResolver


def make_explicit_connection(
    declaration: BackgroundHostDeclaration,
) -> ExplicitE2BConnection:
    """Construct an ``ExplicitE2BConnection`` from a host declaration.

    The endpoint comes from the typed target (``connection.endpoint``); the key
    is resolved by the host credential resolver under the same authority as
    launch. The key is never persisted — only the non-sensitive
    :meth:`BackgroundConnectionTarget.to_dict` projection is frozen.
    """
    target = declaration.target
    return ExplicitE2BConnection(
        api_url=target.connection.endpoint,
        domain=target.domain,
        api_key=declaration.resolver.resolve_api_key(target),
        traffic_source=target.traffic_source,
    )
