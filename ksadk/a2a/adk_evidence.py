"""Join an actual ADK model input to the tool result delivered to that invocation."""

from __future__ import annotations

from contextlib import nullcontext
from copy import deepcopy

from google.adk.plugins.base_plugin import BasePlugin
from opentelemetry import trace

from ksadk.observability.multi_agent_evidence import current_evidence_run


class A2AModelInputPlugin(BasePlugin):
    def __init__(self):
        super().__init__(name="ksadk_a2a_model_input")
        self._outputs = {}
        self._requests = {}

    def remember(self, tool_context, tool_name, response, receipt):
        key = (tool_context.invocation_id, tool_context.function_call_id, tool_name)
        if key in self._outputs:
            previous = self._outputs[key]
            if previous is None or previous[2].received_event != receipt.received_event:
                # The framework reused one native ID. Its later history is ambiguous.
                self._outputs[key] = None
                return
        self._outputs[key] = (current_evidence_run(), deepcopy(response), receipt)

    async def before_model_callback(self, *, callback_context, llm_request):
        run = current_evidence_run()
        span = trace.get_current_span()
        if run is None or not span.is_recording() or not self._outputs:
            return
        if getattr(callback_context._invocation_context.run_config, "support_cfc", False):
            # Live requests use a different request queue.
            return
        # ADK gives all callbacks of a single model response event the same actions
        # object, including when concurrent model calls share the agent span.
        actions = callback_context._event_actions
        self._requests[(callback_context.invocation_id, id(actions))] = (actions, llm_request)

    async def after_model_callback(self, *, callback_context, llm_response):
        # ADK skips this hook when a before-model callback short-circuits generation.
        # Read the final mutable request after all application callbacks have run.
        run = current_evidence_run()
        span = trace.get_current_span()
        if llm_response.partial:
            return
        key = (callback_context.invocation_id, id(callback_context._event_actions))
        saved = self._requests.pop(key, None)
        if run is None or saved is None or llm_response.error_code or not span.is_recording():
            return
        _, request = saved
        matches = []
        for content in request.contents:
            for part in content.parts or ():
                response = part.function_response
                if response is None or not response.id:
                    continue
                output_key = (callback_context.invocation_id, response.id, response.name)
                pending = self._outputs.get(output_key)
                if pending is None:
                    continue
                owner, expected, receipt = pending
                if owner is not run or expected != response.response:
                    continue
                matches.append((response, receipt))
        if not matches:
            return
        # Schema v2 runs this callback on the enclosing agent span. Give each
        # successful, matching model input its own queryable node in that trace.
        scope = (
            nullcontext(span)
            if getattr(span, "name", None) == "call_llm"
            else trace.get_tracer(__name__).start_as_current_span("adk.model_input")
        )
        with scope as consumer_span:
            for response, receipt in matches:
                run.consumed(
                    delegation_ref=receipt.delegation_ref,
                    output_id=receipt.output_id,
                    received_event=receipt.received_event,
                    consumer_span=consumer_span,
                    consumer_input=response.model_dump(mode="json", exclude_none=True),
                )

    async def on_model_error_callback(self, *, callback_context, llm_request, error):
        key = (callback_context.invocation_id, id(callback_context._event_actions))
        self._requests.pop(key, None)

    async def after_run_callback(self, *, invocation_context):
        for mapping in (self._outputs, self._requests):
            for key in tuple(mapping):
                if key[0] == invocation_context.invocation_id:
                    del mapping[key]


def remember_tool_output(tool_context, tool_name, response, receipt):
    if (
        not receipt
        or not receipt.matches_text(response.get("reply"))
        or not tool_context.function_call_id
        or current_evidence_run() is None
    ):
        return
    manager = tool_context._invocation_context.plugin_manager
    plugin = manager.get_plugin("ksadk_a2a_model_input")
    if plugin is None:
        plugin = A2AModelInputPlugin()
        manager.register_plugin(plugin)
    if isinstance(plugin, A2AModelInputPlugin):
        current_evidence_run().observe_model_inputs()
        plugin.remember(tool_context, tool_name, response, receipt)
