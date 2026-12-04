"""OpenResponses envelope and projector policy for a prepared run."""

from typing import Optional

from configuration import configuration
from constants import SUBSTITUTED_INSTRUCTIONS_PLACEHOLDER
from models.api.requests.responses import ResponsesRequest
from responses.handler.types import PreparedResponsesRun
from responses.models import (
    InputToolMCP,
    OutputTool,
    OutputToolMCP,
    ResponseObject,
)
from responses.projector import OpenResponsesEventStream, ProjectionPolicy


def _configured_mcp_labels() -> frozenset[str]:
    """Return configured MCP server labels used for envelope filtering."""
    return frozenset(server.name for server in configuration.mcp_servers)


def _resolved_tools(
    request: ResponsesRequest,
    *,
    filter_server_tools: bool,
    configured_mcp_labels: frozenset[str],
) -> Optional[list[OutputTool]]:
    """Build response tools: strip MCP secrets and omit merged server MCP labels."""
    if request.tools is None:
        return None
    resolved: list[OutputTool] = []
    for tool in request.tools:
        if isinstance(tool, InputToolMCP):
            if filter_server_tools and tool.server_label in configured_mcp_labels:
                continue
            resolved.append(
                OutputToolMCP(
                    server_label=tool.server_label,
                    allowed_tools=tool.allowed_tools,
                )
            )
            continue
        resolved.append(tool)
    return resolved


def _resolved_instructions(
    request: ResponsesRequest,
    applied_instructions: Optional[str],
) -> Optional[str]:
    """Return response instructions: applied prompt or substitution placeholder."""
    if request.instructions is None:
        return SUBSTITUTED_INSTRUCTIONS_PLACEHOLDER
    return applied_instructions


def _build_envelope(
    prepared: PreparedResponsesRun,
    *,
    configured_mcp_labels: frozenset[str],
) -> ResponseObject:
    """Build the live OpenResponses envelope projected during the run."""
    request = prepared.original_request
    return ResponseObject(
        id=prepared.resolved.run_id,
        created_at=int(prepared.started_at.timestamp()),
        model=prepared.settings.model,
        status="in_progress",
        output=[],
        parallel_tool_calls=(
            True if request.parallel_tool_calls is None else request.parallel_tool_calls
        ),
        previous_response_id=request.previous_response_id,
        prompt_cache_key=request.prompt_cache_key,
        prompt=request.prompt,
        temperature=request.temperature,
        text=request.text,
        tools=_resolved_tools(
            request,
            filter_server_tools=prepared.filter_server_tools,
            configured_mcp_labels=configured_mcp_labels,
        ),
        tool_choice=request.tool_choice,
        instructions=_resolved_instructions(request, prepared.settings.instructions),
        max_tool_calls=prepared.settings.model_settings.max_tool_calls,
        reasoning=request.reasoning,
        max_output_tokens=request.max_output_tokens,
        safety_identifier=request.safety_identifier,
        metadata=request.metadata,
        store=request.store,
        conversation=prepared.resolved.conversation_id,
        available_quotas={},
        output_text="",
    )


def _projection_policy(
    prepared: PreparedResponsesRun,
    *,
    configured_mcp_labels: frozenset[str],
) -> ProjectionPolicy:
    """Build projector policy from the request and merge header."""
    request = prepared.original_request
    include = request.include or []
    client_tool_types = frozenset(tool.type for tool in (request.tools or []))
    return ProjectionPolicy(
        filter_server_tools=prepared.filter_server_tools,
        configured_mcp_labels=configured_mcp_labels,
        client_tool_types=client_tool_types,
        include_file_search_results="file_search_call.results" in include,
        available_quotas=prepared.available_quotas,
    )


def build_projector(prepared: PreparedResponsesRun) -> OpenResponsesEventStream:
    """Build the OpenResponses envelope and event projector for a prepared run."""
    configured_mcp_labels = _configured_mcp_labels()
    return OpenResponsesEventStream(
        response=_build_envelope(prepared, configured_mcp_labels=configured_mcp_labels),
        policy=_projection_policy(
            prepared, configured_mcp_labels=configured_mcp_labels
        ),
    )
