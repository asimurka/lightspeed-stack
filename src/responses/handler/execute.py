"""Run a prepared Responses request through the agent and projector."""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from fastapi.responses import StreamingResponse
from opentelemetry import trace
from pydantic_ai import Agent, AgentRunResultEvent

from agent.factory import AgentFactory
from configuration import configuration
from models.common.agents import AgentRunDeps, AgentTurnArtifacts
from models.common.turn_summary import TurnSummary
from responses.handler.envelope import build_projector
from responses.handler.finalize import after_run, record_inference_metric
from responses.handler.types import PreparedResponsesRun
from responses.models import ResponseObject
from responses.projector import OpenResponsesEventStream
from responses.prompt.types import AgentUserPrompt
from utils.agents.query import extract_agent_token_usage
from utils.otel_tracing import (
    SpanAttributes,
    SpanEvents,
    add_span_event,
    record_exception,
    set_span_attributes,
)
from utils.query import consume_query_tokens
from utils.quota_utils import get_available_quotas

tracer = trace.get_tracer(__name__)

_DONE_CHUNK = "data: [DONE]\n\n"


@dataclass
class _AgentRun:
    """In-flight agent run shared by streaming and non-streaming."""

    agent: Agent[AgentRunDeps, Any]
    projector: OpenResponsesEventStream
    artifacts: AgentTurnArtifacts
    turn_summary: TurnSummary
    deps: AgentRunDeps
    inference_span: trace.Span
    inference_start_time: float


def _user_prompt(prompt: AgentUserPrompt) -> AgentUserPrompt | None:
    """Omit an empty prompt so deferred-tool resumes do not add a blank turn."""
    if prompt in ("", []):
        return None
    return prompt


def _run_kwargs(prepared: PreparedResponsesRun, deps: AgentRunDeps) -> dict[str, Any]:
    """Keyword arguments for ``Agent.run_stream_events``."""
    history = [
        *prepared.resolved.message_history,
        *prepared.run_input.message_history,
    ]
    return {
        "message_history": history,
        "deferred_tool_results": prepared.run_input.deferred_tool_results,
        "conversation_id": prepared.resolved.conversation_id,
        "run_id": prepared.resolved.run_id,
        "deps": deps,
        "usage_limits": prepared.settings.model_settings.to_usage_limits(),
        "instructions": prepared.run_instructions,
    }


async def _observe_native(
    native: AsyncIterator[Any],
    prepared: PreparedResponsesRun,
    run: _AgentRun,
) -> AsyncIterator[Any]:
    """Consume usage and fill quotas before the projector emits a terminal event."""
    async for event in native:
        if isinstance(event, AgentRunResultEvent):
            run.artifacts.record(event.result, run.deps)
            usage = extract_agent_token_usage(
                event.result.usage,
                prepared.settings.model_id,
                prepared.endpoint_path,
            )
            consume_query_tokens(
                user_id=prepared.auth[0],
                model_id=prepared.settings.model_id,
                token_usage=usage,
            )
            run.turn_summary.token_usage = usage
            prepared.available_quotas.clear()
            prepared.available_quotas.update(
                get_available_quotas(
                    quota_limiters=configuration.quota_limiters,
                    user_id=prepared.auth[0],
                )
            )
        yield event


def _start_inference_span(prepared: PreparedResponsesRun) -> tuple[trace.Span, float]:
    """Start the LLM inference span and record its start time."""
    inference_span = tracer.start_span(
        "llm.inference",
        context=trace.set_span_in_context(prepared.root_span),
    )
    set_span_attributes(
        inference_span,
        {
            SpanAttributes.LLM_MODEL_ID: prepared.settings.model,
            SpanAttributes.LLM_PROVIDER_ID: prepared.settings.provider,
        },
    )
    add_span_event(inference_span, SpanEvents.LLM_INFERENCE_STARTED)
    return inference_span, time.monotonic()


async def _start_agent_run(prepared: PreparedResponsesRun) -> _AgentRun:
    """Create the agent, projector, and inference span for a run."""
    agent = await AgentFactory.create_agent(prepared.settings)
    inference_span, inference_start_time = _start_inference_span(prepared)
    return _AgentRun(
        agent=agent,
        projector=build_projector(prepared),
        artifacts=AgentTurnArtifacts(),
        turn_summary=TurnSummary(),
        deps=AgentRunDeps(),
        inference_span=inference_span,
        inference_start_time=inference_start_time,
    )


@asynccontextmanager
async def _observed_agent_stream(
    prepared: PreparedResponsesRun, run: _AgentRun
) -> AsyncIterator[AsyncIterator[Any]]:
    """Yield native agent events with quota observation under the inference span."""
    with trace.use_span(  # pylint: disable=not-context-manager
        run.inference_span, end_on_exit=False
    ):
        async with run.agent.run_stream_events(
            _user_prompt(prepared.run_input.prompt),
            **_run_kwargs(prepared, run.deps),
        ) as native:
            yield _observe_native(native, prepared, run)


async def _complete_agent_run(
    prepared: PreparedResponsesRun, run: _AgentRun
) -> ResponseObject:
    """Persist history, telemetry, and tracing after the projected stream."""
    return await after_run(
        prepared,
        run.projector,
        run.artifacts,
        run.turn_summary,
        run.deps,
        run.inference_span,
        run.inference_start_time,
    )


def _fail_agent_run(
    prepared: PreparedResponsesRun, run: _AgentRun, exc: Exception
) -> None:
    """Record a failed inference span and metric when the span is still open."""
    if not run.inference_span.is_recording():
        return
    record_exception(run.inference_span, exc)
    run.inference_span.end()
    record_inference_metric(
        prepared.settings.model_id,
        prepared.endpoint_path,
        success=False,
        duration=time.monotonic() - run.inference_start_time,
    )


async def stream_response(prepared: PreparedResponsesRun) -> StreamingResponse:
    """Run the agent and encode OpenResponses SSE."""
    run = await _start_agent_run(prepared)

    async def _generate() -> AsyncIterator[str]:
        try:
            async with _observed_agent_stream(prepared, run) as native:
                async for event in run.projector.transform_stream(native):
                    yield run.projector.encode_event(event)
            await _complete_agent_run(prepared, run)
            yield _DONE_CHUNK
        except Exception as exc:
            _fail_agent_run(prepared, run, exc)
            raise
        finally:
            prepared.root_span.end()

    return StreamingResponse(_generate(), media_type="text/event-stream")


async def non_streaming_response(prepared: PreparedResponsesRun) -> ResponseObject:
    """Run the agent and drain the same projector stream into a JSON body."""
    run = await _start_agent_run(prepared)
    try:
        async with _observed_agent_stream(prepared, run) as native:
            await run.projector.consume(native)
        return await _complete_agent_run(prepared, run)
    except Exception as exc:
        _fail_agent_run(prepared, run, exc)
        raise
