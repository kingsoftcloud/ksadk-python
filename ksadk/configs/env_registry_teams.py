"""Teams authority and runtime configuration."""

from ksadk.configs.env_var_spec import EnvVarSpec

TEAMS_ENV_VAR_REGISTRY_ITEMS: tuple[EnvVarSpec, ...] = (
    EnvVarSpec(
        "KSADK_TEAMS_SERVER_URL", "teams",
        "Explicit Teams authority URL; unset keeps the local workspace authority.",
    ),
    EnvVarSpec(
        "KSADK_TEAMS_ACCESS_TOKEN", "teams",
        "Bearer credential for the configured Teams authority; "
        "unset uses configured request signing.",
        sensitive=True,
    ),
    EnvVarSpec(
        "KSADK_TEAMS_PERMIT_ISSUER", "teams",
        "Trusted Teams permit issuer required by cloud hosts.",
    ),
    EnvVarSpec(
        "KSADK_TEAMS_RUNTIME_SERVER_URL", "teams",
        "Trusted Teams API base URL supplied to the cloud runtime host.",
    ),
    EnvVarSpec(
        "KSADK_TEAMS_RUNTIME_TARGET", "teams",
        "Frozen CloudTarget JSON supplied by the deployment control plane.",
    ),
    EnvVarSpec(
        "KSADK_TEAMS_RUNTIME_PROVIDER_REF", "teams",
        "Provider identity bound to the cloud runtime host's frozen target.",
    ),
    EnvVarSpec(
        "KSADK_TEAMS_RUNTIME_STATE_DIR", "teams",
        "Per-attempt workspace directory; authoritative execution state remains in PostgreSQL.",
        "/tmp/ksadk-teams",
    ),
)
