"""Post-run persistence, telemetry, and tracing for a Responses request."""

import time
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Optional

from opentelemetry import trace
from pydantic_ai.direct import model_request
from pydantic_ai.exceptions import AgentRunError
from pydantic_ai.messages import ModelRequest

from constants import DEFAULT_RAG_TOOL
from log import get_logger
from metrics import recording
from models.common.agents import AgentRunDeps, AgentTurnArtifacts, public_context_status
from models.common.turn_summary import ToolCallSummary, ToolResultSummary, TurnSummary
from observability.responses_telemetry import queue_responses_splunk_event
from providers.inference.registry import ProviderRegistry
from responses.handler.types import PreparedResponsesRun
from responses.models import (
    FileSearchToolCall,
    FunctionToolCall,
    McpCall,
    ResponseObject,
    ResponseOutput,
)
from responses.projector import OpenResponsesEventStream
from utils.otel_tracing import (
    SpanEvents,
    add_span_event,
    llm_inference_span_attributes,
    root_span_turn_attributes,
    set_span_attributes,
)
from utils.prompts import get_topic_summary_system_prompt
from utils.query import extract_provider_and_model_from_model_id, store_query_results
from utils.responses import parse_arguments_string
from utils.suid import normalize_conversation_id
from utils.token_counter import TokenCounter

logger = get_logger(__name__)


def tool_summaries(
    output: Sequence[ResponseOutput],
) -> tuple[list[ToolCallSummary], list[ToolResultSummary]]:
    """Collect cache-facing tool summaries from projected output items."""
    calls: list[ToolCallSummary] = []
    results: list[ToolResultSummary] = []
    for item in output:
        if isinstance(item, FunctionToolCall):
            calls.append(
                ToolCallSummary(
                    id=item.call_id,
                    name=item.name,
                    args=parse_arguments_string(item.arguments),
                    type="function_call",
                )
            )
        elif isinstance(item, McpCall):
            mcp_args = parse_arguments_string(item.arguments)
            if item.server_label:
                mcp_args["server_label"] = item.server_label
            calls.append(
                ToolCallSummary(
                    id=item.id,
                    name=item.name,
                    args=mcp_args,
                    type="mcp_call",
                )
            )
            if item.output is not None or item.error is not None:
                results.append(
                    ToolResultSummary(
                        id=item.id,
                        status="success" if item.error is None else "failure",
                        content=item.error or item.output or "",
                        type="mcp_call",
                        round=len(results) + 1,
                    )
                )
        elif isinstance(item, FileSearchToolCall):
            calls.append(
                ToolCallSummary(
                    id=item.id,
                    name=DEFAULT_RAG_TOOL,
                    args={"queries": item.queries},
                    type="file_search_call",
                )
            )
    return calls, results


def turn_summary_from_response(
    response: ResponseObject,
    token_usage: TokenCounter,
    deps: AgentRunDeps,
) -> TurnSummary:
    """Build the cache/transcript turn summary from the projected response."""
    tool_calls, tool_results = tool_summaries(response.output)
    return TurnSummary(
        id=response.id,
        llm_response=response.output_text,
        token_usage=token_usage,
        referenced_documents=list(deps.referenced_documents),
        tool_calls=tool_calls,
        tool_results=tool_results,
    )


def record_inference_metric(
    model_id: str,
    endpoint_path: str,
    *,
    success: bool,
    duration: float,
) -> None:
    """Record inference duration and optional failure counter."""
    provider, model = extract_provider_and_model_from_model_id(model_id)
    result = (
        recording.LLM_INFERENCE_RESULT_SUCCESS
        if success
        else recording.LLM_INFERENCE_RESULT_FAILURE
    )
    if not success:
        recording.record_llm_failure(provider, model, endpoint_path)
    recording.record_llm_inference_duration(
        provider, model, endpoint_path, result, duration
    )


def queue_completed_event(
    prepared: PreparedResponsesRun,
    turn_summary: TurnSummary,
    completed_at: datetime,
    response_text: str,
) -> None:
    """Queue Splunk telemetry for a finished Responses request."""
    conversation_id = (
        normalize_conversation_id(prepared.resolved.conversation_id)
        if prepared.resolved.conversation_id
        else ""
    )
    queue_responses_splunk_event(
        background_tasks=prepared.background_tasks,
        input_text=prepared.input_text,
        response_text=response_text,
        conversation_id=conversation_id,
        model=prepared.settings.model_id,
        rh_identity_context=prepared.rh_identity_context,
        inference_time=(completed_at - prepared.started_at).total_seconds(),
        sourcetype="responses_completed",
        input_tokens=turn_summary.token_usage.input_tokens,
        output_tokens=turn_summary.token_usage.output_tokens,
        user_agent=prepared.user_agent,
    )


def queue_error_event(prepared: PreparedResponsesRun, error: Exception) -> None:
    """Queue fire-and-forget Splunk telemetry for a pre-run failure."""
    conversation_id = (
        normalize_conversation_id(prepared.resolved.conversation_id)
        if prepared.resolved.conversation_id
        else ""
    )
    queue_responses_splunk_event(
        background_tasks=prepared.background_tasks,
        input_text=prepared.input_text,
        response_text=type(error).__name__,
        conversation_id=conversation_id,
        model=prepared.settings.model_id,
        rh_identity_context=prepared.rh_identity_context,
        inference_time=(datetime.now(UTC) - prepared.started_at).total_seconds(),
        sourcetype="responses_error",
        fire_and_forget=True,
        user_agent=prepared.user_agent,
    )


async def maybe_topic_summary(
    prepared: PreparedResponsesRun,
) -> Optional[str]:
    """Generate a topic summary with a single model request when requested."""
    if not prepared.generate_topic_summary:
        return None
    try:
        model = (
            ProviderRegistry()
            .get_provider(prepared.settings.provider)
            .get_model_instance(prepared.settings.model, "llm")
        )
        result = await model_request(
            model=model,
            messages=[
                ModelRequest.user_text_prompt(
                    prepared.input_text,
                    instructions=get_topic_summary_system_prompt(),
                )
            ],
        )
    except (AgentRunError, RuntimeError) as exc:
        logger.warning("Topic summary generation failed: %s", exc)
        return None
    if result.text is None:
        return None
    text = result.text.strip()
    return text or None


def persist_display_history(
    prepared: PreparedResponsesRun,
    turn_summary: TurnSummary,
    artifacts: AgentTurnArtifacts,
    topic_summary: Optional[str],
    completed_at: datetime,
) -> bool:
    """Write display history when the request stores the conversation."""
    if not prepared.original_request.store or not prepared.resolved.conversation_id:
        return False
    user_id, _, skip_userid_check, _ = prepared.auth
    store_query_results(
        user_id=user_id,
        conversation_id=normalize_conversation_id(prepared.resolved.conversation_id),
        model=prepared.settings.model_id,
        started_at=prepared.started_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        completed_at=completed_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        summary=turn_summary,
        query=prepared.input_text,
        attachments=[],
        skip_userid_check=skip_userid_check,
        topic_summary=topic_summary,
        artifacts=artifacts,
    )
    return True


def finalize_root_span(
    prepared: PreparedResponsesRun,
    turn_summary: TurnSummary,
    artifacts: AgentTurnArtifacts,
) -> None:
    """Set completion attributes on the request root span."""
    conversation_id = (
        normalize_conversation_id(prepared.resolved.conversation_id)
        if prepared.resolved.conversation_id
        else ""
    )
    compacted = (
        public_context_status("full", artifacts.run_context_status()) == "summarized"
    )
    set_span_attributes(
        prepared.root_span,
        root_span_turn_attributes(turn_summary, conversation_id, compacted),
    )
    add_span_event(prepared.root_span, SpanEvents.LLM_RESPONSE_COMPLETED)


async def after_run(
    prepared: PreparedResponsesRun,
    projector: OpenResponsesEventStream,
    artifacts: AgentTurnArtifacts,
    turn_summary: TurnSummary,
    deps: AgentRunDeps,
    inference_span: trace.Span,
    inference_start_time: float,
) -> ResponseObject:
    """Persist display history, telemetry, and tracing after the agent run."""
    response = projector.final_response
    inference_time = time.monotonic() - inference_start_time
    turn_summary = turn_summary_from_response(
        response,
        turn_summary.token_usage,
        deps,
    )

    success = response.status != "failed"
    record_inference_metric(
        prepared.settings.model_id,
        prepared.endpoint_path,
        success=success,
        duration=inference_time,
    )
    set_span_attributes(
        inference_span,
        llm_inference_span_attributes(
            turn_summary,
            prepared.settings.model,
            prepared.settings.provider,
            inference_time,
        ),
    )
    if turn_summary.tool_calls:
        add_span_event(
            inference_span,
            SpanEvents.TOOL_EXECUTION_COMPLETED,
            {"tool.calls": ", ".join(call.name for call in turn_summary.tool_calls)},
        )
    add_span_event(inference_span, SpanEvents.LLM_INFERENCE_COMPLETED)
    inference_span.end()

    topic_summary = await maybe_topic_summary(prepared)
    completed_at = datetime.now(UTC)
    if persist_display_history(
        prepared, turn_summary, artifacts, topic_summary, completed_at
    ):
        add_span_event(prepared.root_span, SpanEvents.TURN_PERSISTED)
    queue_completed_event(
        prepared, turn_summary, completed_at, turn_summary.llm_response
    )
    finalize_root_span(prepared, turn_summary, artifacts)
    return response
