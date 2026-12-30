"""Initialize runtime tracing before the server starts delivering evidence."""

import logging
import os

logger = logging.getLogger(__name__)


def _setup_runtime_tracing() -> None:
    """Initialize configured OTLP tracing before composing a Runtime app.

    Unconfigured processes and application-owned providers stay untouched.
    The existing setup function serializes initialization and owns exporters.
    """
    if os.getenv("OTEL_SDK_DISABLED", "").strip().lower() == "true":
        return
    if not any(os.getenv(name, "").strip() for name in (
        "OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
        "CLOUD_MONITOR_OTLP_ENDPOINT", "CLOUD_MONITOR_OTLP_TRACES_ENDPOINT",
        "CLOUD_MONITOR_OTLP_HEADERS", "CLOUD_MONITOR_OTLP_TRACES_HEADERS",
        "CLOUD_MONITOR_APP_KEY",
    )):
        return
    try:
        from opentelemetry import trace

        # Includes explicit SDK setup, routed tracing and OTel auto-instrumentation.
        # Do not replace a user's provider or attach a second static exporter.
        if not isinstance(trace.get_tracer_provider(), trace.ProxyTracerProvider):
            return
        from ksadk.tracing import setup_tracing

        setup_tracing()
    except Exception:
        logger.warning("Runtime tracing initialization failed; continuing without automatic tracing", exc_info=True)
