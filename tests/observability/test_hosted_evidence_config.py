import json

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider

from ksadk.observability import evidence_transport as transport
from ksadk.observability.multi_agent_evidence import evidence_run


@pytest.fixture
def hosted(monkeypatch, tmp_path):
    for key in (
        "KSADK_EVIDENCE_ENABLED",
        "KSADK_EVIDENCE_DB",
        "KSADK_EVIDENCE_SOURCE_ID",
        "KSADK_EVIDENCE_PROJECT_ID",
        "KSADK_EVIDENCE_CAPTURE_CONTENT",
        "OTEL_SDK_DISABLED",
        "LANGFUSE_PROJECT_ID",
        "OTEL_EXPORTER_OTLP_ENDPOINT",
        "OTEL_EXPORTER_OTLP_PROTOCOL",
        "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("AGENT_RUNTIME_ID", "runtime-first")
    monkeypatch.setenv(
        "OTEL_RESOURCE_ATTRIBUTES",
        r"other=a\,ignored=b,agentengine.langfuse_project_id=actual-project",
    )
    monkeypatch.setenv(
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "https://example.test/api/public/otel/v1/traces"
    )
    monkeypatch.setenv("KSADK_RUNTIME_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(transport.EvidenceDelivery, "_work", lambda _self: None)
    transport.stop_evidence_delivery()
    yield tmp_path
    transport.stop_evidence_delivery()


def test_hosted_evidence_uses_real_binding_and_reopens_isolated_journal(hosted, monkeypatch):
    first = transport.start_evidence_delivery()
    assert (
        first and first.project_id == "actual-project" and first.source_id == "https://example.test"
    )
    assert not first.capture and first.store.path.is_relative_to(hosted)
    transport.stop_evidence_delivery()
    monkeypatch.setenv("KSADK_EVIDENCE_CAPTURE_CONTENT", "true")
    resumed = transport.start_evidence_delivery()
    assert resumed.capture and resumed.store.path == first.store.path
    transport.stop_evidence_delivery()
    monkeypatch.setenv("AGENT_RUNTIME_ID", "runtime-second")
    assert transport.start_evidence_delivery().store.path != first.store.path


@pytest.mark.parametrize(
    ("managed", "setting", "capture_a2a", "capture_final"),
    [
        (True, None, True, False),
        (True, "", True, False),
        (True, "  ", True, False),
        (True, "unrecognized", False, False),
        (True, "false", False, False),
        (True, "true", True, True),
        (False, None, False, False),
        (False, "", False, False),
        (False, "true", True, True),
    ],
)
def test_content_capture_by_event(
    hosted, monkeypatch, managed, setting, capture_a2a, capture_final
):
    if not managed:
        monkeypatch.delenv("AGENT_RUNTIME_ID")
        monkeypatch.setenv("KSADK_EVIDENCE_ENABLED", "1")
        monkeypatch.setenv("KSADK_EVIDENCE_SOURCE_ID", "standalone")
        monkeypatch.setenv("KSADK_EVIDENCE_PROJECT_ID", "actual-project")
        monkeypatch.setenv("KSADK_EVIDENCE_DB", str(hosted / "standalone.sqlite"))
    if setting is not None:
        monkeypatch.setenv("KSADK_EVIDENCE_CAPTURE_CONTENT", setting)

    tracer = TracerProvider().get_tracer("capture-test")
    monkeypatch.setattr(trace, "get_tracer", lambda *_: tracer)
    model_input = {"name": "delegate", "response": {"reply": "43"}}
    with (
        tracer.start_as_current_span("main") as span,
        evidence_run(span=span, run_id="run", agent_id="main", session_id="session") as run,
    ):
        with run.delegation(
            call_id="call", attempt_id="try", agent_id="child", input="19+24"
        ) as call:
            received = call.received(output_id="reply", output="43")
            call.finish("completed")
        with tracer.start_as_current_span("adk.model_input") as consumer:
            run.consumed(
                delegation_ref=call.ref,
                output_id="reply",
                received_event=received,
                consumer_span=consumer,
                consumer_input=model_input,
            )
        run.finish("completed", "final reply")

    events = {event["event_type"]: event for event in run.store.events(run.stream_id)}
    consumed = events["a2a.result.consumed"]
    assert consumed["delegation_ref"] == events["a2a.delegation.started"]["delegation_ref"]
    assert consumed["data"]["received_event"] == received
    assert consumed["data"]["consumer_span"]["span_id"] == format(
        consumer.get_span_context().span_id, "016x"
    )
    for kind, field, ref, value, captured in [
        ("a2a.delegation.started", "input", "input_ref", "19+24", capture_a2a),
        ("a2a.result.received", "output", "output_ref", "43", capture_a2a),
        ("a2a.result.consumed", "input", "consumer_input_ref", model_input, capture_a2a),
        ("run.finished", "output", "output_ref", "final reply", capture_final),
    ]:
        event = events[kind]
        row = run.store.claim(event["event_id"], 30)
        assert json.loads(row["content"]) == {field: value if captured else None}
        assert event["data"][ref]["state"] == ("complete" if captured else "redacted")


def test_hosted_does_not_guess_project_or_allow_a_conflicting_project(hosted, monkeypatch, caplog):
    monkeypatch.setenv("KSADK_EVIDENCE_PROJECT_ID", "other")
    assert transport.start_evidence_delivery() is None
    assert "project" in caplog.text.lower()
    monkeypatch.delenv("KSADK_EVIDENCE_PROJECT_ID")
    monkeypatch.setenv(
        "OTEL_RESOURCE_ATTRIBUTES", r"label=text\,agentengine.langfuse_project_id=spoof"
    )
    assert transport.start_evidence_delivery() is None
    assert list(hosted.iterdir()) == []


def test_peer_destination_does_not_depend_on_worker_or_private_endpoint_values(hosted, monkeypatch):
    assert transport.evidence_destination() == ("https://example.test", "actual-project")
    monkeypatch.setenv(
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
        "https://user:password@example.test/api/public/otel/v1/traces",
    )
    assert not transport.enabled()


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("KSADK_EVIDENCE_ENABLED", "false"),
        ("OTEL_SDK_DISABLED", "true"),
        ("AGENT_RUNTIME_ID", ""),
        ("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", ""),
        ("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "https://collector.example/v1/traces"),
    ],
)
def test_only_managed_langfuse_tracing_enables_evidence_automatically(
    hosted, monkeypatch, key, value
):
    monkeypatch.setenv(key, value)
    assert not transport.enabled() and transport.start_evidence_delivery() is None


def test_explicit_standalone_binding_stays_supported(hosted, monkeypatch):
    monkeypatch.delenv("AGENT_RUNTIME_ID")
    monkeypatch.setenv("KSADK_EVIDENCE_ENABLED", "1")
    monkeypatch.setenv("KSADK_EVIDENCE_SOURCE_ID", "my-connection")
    monkeypatch.setenv("KSADK_EVIDENCE_PROJECT_ID", "explicit")
    journal = hosted / "private.sqlite"
    monkeypatch.setenv("KSADK_EVIDENCE_DB", str(journal))
    delivery = transport.start_evidence_delivery()
    assert delivery.project_id == "explicit" and delivery.store.path == journal


def test_traces_ca_takes_precedence_over_the_generic_exporter_ca(hosted, monkeypatch):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_CERTIFICATE", "/generic.pem")
    assert transport.start_evidence_delivery().exporter.certificate_file == "/generic.pem"
    transport.stop_evidence_delivery()
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_TRACES_CERTIFICATE", "/traces.pem")
    assert transport.start_evidence_delivery().exporter.certificate_file == "/traces.pem"


def test_routed_mode_does_not_export_with_static_credentials(hosted, monkeypatch):
    from ksadk.tracing import setup

    monkeypatch.setattr(setup, "_routed_processor", object())
    assert not transport.enabled()
    assert transport.start_evidence_delivery() is None


def test_fallback_journal_uses_private_directory_and_preserves_scope(hosted, monkeypatch):
    from ksadk.observability import evidence_config as config

    monkeypatch.delenv("KSADK_RUNTIME_STATE_DIR")
    monkeypatch.delenv("KSADK_SESSION_PATH", raising=False)
    monkeypatch.setattr(config.tempfile, "gettempdir", lambda: str(hosted))
    first = config.journal_path("source", "one")
    second = config.journal_path("source", "two")
    assert first != second and first.is_relative_to(hosted)
    assert first.parent.stat().st_mode & 0o077 == 0
    first.parent.chmod(0o755)
    with pytest.raises(config.EvidenceConfigurationError, match="private writable"):
        config.journal_path("source", "one")


def test_generic_endpoint_and_session_state_directory(hosted, monkeypatch):
    monkeypatch.delenv("KSADK_RUNTIME_STATE_DIR")
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT")
    monkeypatch.setenv(
        "OTEL_EXPORTER_OTLP_ENDPOINT", "https://example.test/langfuse/api/public/otel/"
    )
    monkeypatch.setenv("KSADK_SESSION_PATH", str(hosted / "session.sqlite"))
    delivery = transport.start_evidence_delivery()
    assert delivery.source_id == "https://example.test/langfuse"
    assert delivery.store.path.parent == hosted / "evidence"
