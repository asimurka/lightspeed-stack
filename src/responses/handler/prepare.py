"""Pre-run product steps and agent settings for a Responses request."""

from datetime import UTC, datetime
from typing import Optional

from fastapi import BackgroundTasks, Request
from opentelemetry import trace

from agent.types.settings import AgentSettings
from authentication.interface import AuthTuple
from configuration import configuration
from constants import ENDPOINT_PATH_RESPONSES
from conversations.agent_history import AgentHistoryService
from conversations.agent_history.models import RunResolutionParams
from conversations.run_context import resolve_run_context
from models.api.requests.responses import ResponsesRequest
from models.config import Action
from prompts import render_prompt
from responses.handler.types import PreparedResponsesRun
from responses.models import (
    InputFilePart,
    InputImagePart,
    ResponseInput,
    ResponseMessage,
)
from responses.prompt import run_input_from_response_input
from responses.prompt.content import text_from_message_content
from utils.endpoints import check_configuration_loaded
from utils.mcp.mcp_headers import McpHeaders
from utils.mcp.mcp_oauth_probe import check_mcp_auth
from utils.otel_tracing import (
    SpanAttributes,
    SpanEvents,
    add_span_event,
    anonymize_value,
    set_span_attributes,
)
from utils.query import validate_model_provider_override
from utils.quota_utils import check_tokens_available
from utils.rh_identity import get_rh_identity_context
from utils.suid import normalize_conversation_id

_USER_AGENT_MAX_LENGTH = 128


def user_agent(request: Request) -> Optional[str]:
    """Return a sanitized User-Agent header, or None when absent."""
    raw = request.headers.get("User-Agent", "")
    if not raw:
        return None
    sanitized = "".join(
        char for char in raw if ord(char) >= 32 and char not in ("\r", "\n")
    )
    sanitized = sanitized[:_USER_AGENT_MAX_LENGTH]
    return sanitized or None


def input_text(response_input: ResponseInput) -> str:
    """Extract concatenated user-visible text from Responses input."""
    if isinstance(response_input, str):
        return response_input
    fragments: list[str] = []
    for item in response_input:
        if isinstance(item, ResponseMessage):
            text = text_from_message_content(item.content)
            if text:
                fragments.append(text)
    return " ".join(fragments)


def attachment_count(response_input: ResponseInput) -> int:
    """Count file and image parts in Responses input."""
    if isinstance(response_input, str):
        return 0
    count = 0
    for item in response_input:
        if not isinstance(item, ResponseMessage) or isinstance(item.content, str):
            continue
        for part in item.content:
            if isinstance(part, (InputFilePart, InputImagePart)):
                count += 1
    return count


def merge_header_enabled(request: Request) -> bool:
    """Return whether the client asked to merge configured server tools."""
    return request.headers.get("X-LCS-Merge-Server-Tools", "").lower() == "true"


async def prepare_run(
    request: Request,
    responses_request: ResponsesRequest,
    auth: AuthTuple,
    mcp_headers: McpHeaders,
    background_tasks: BackgroundTasks,
    root_span: trace.Span,
) -> PreparedResponsesRun:
    """Authenticate product steps and assemble agent settings and history."""
    check_configuration_loaded(configuration)
    started_at = datetime.now(UTC)
    user_id, _, _, token = auth
    query_text = input_text(responses_request.input)
    set_span_attributes(
        root_span,
        {
            SpanAttributes.USER_ID: anonymize_value(user_id),
            SpanAttributes.INPUT: query_text,
            SpanAttributes.REQUEST_ATTACHMENTS_COUNT: attachment_count(
                responses_request.input
            ),
            **(
                {SpanAttributes.SAFETY_IDENTIFIER: responses_request.safety_identifier}
                if responses_request.safety_identifier is not None
                else {}
            ),
        },
    )

    await check_mcp_auth(configuration, mcp_headers, token, request.headers)
    check_tokens_available(configuration.quota_limiters, user_id)
    validate_model_provider_override(
        responses_request.model,
        None,
        request.state.authorized_actions,
    )

    resolved = await resolve_run_context(
        AgentHistoryService().store,
        RunResolutionParams(
            user_id=user_id,
            others_allowed=(
                Action.READ_OTHERS_CONVERSATIONS in request.state.authorized_actions
            ),
            store=responses_request.store,
            conversation_id=responses_request.conversation,
            previous_response_id=responses_request.previous_response_id,
        ),
    )

    settings_request = responses_request.model_copy(deep=True)
    if resolved.conversation_id is not None:
        settings_request.conversation = normalize_conversation_id(
            resolved.conversation_id
        )

    settings = AgentSettings.from_responses_request(request, settings_request, token)

    generate_topic_summary = bool(
        responses_request.store
        and responses_request.generate_topic_summary
        and not responses_request.conversation
        and not responses_request.previous_response_id
    )

    add_span_event(root_span, SpanEvents.VALIDATION_COMPLETED)

    return PreparedResponsesRun(
        original_request=responses_request,
        settings=settings,
        resolved=resolved,
        run_input=run_input_from_response_input(responses_request.input),
        auth=auth,
        filter_server_tools=merge_header_enabled(request),
        generate_topic_summary=generate_topic_summary,
        started_at=started_at,
        endpoint_path=ENDPOINT_PATH_RESPONSES,
        background_tasks=background_tasks,
        rh_identity_context=get_rh_identity_context(request),
        user_agent=user_agent(request),
        input_text=query_text,
        root_span=root_span,
        run_instructions=render_prompt(responses_request.prompt),
    )
