"""PAI-backed Responses adapter: map OpenResponses requests onto an agent run.

This package is the request-side counterpart of ``OpenResponsesEventStream``.
It is not mounted yet; ``app.endpoints.responses_pai`` exposes the HTTP
surface while OGX ``/v1/responses`` remains the live route.
"""

from fastapi import BackgroundTasks, Request
from fastapi.responses import StreamingResponse
from opentelemetry import trace

from authentication.interface import AuthTuple
from models.api.requests.responses import ResponsesRequest
from responses.handler.execute import non_streaming_response, stream_response
from responses.handler.prepare import prepare_run
from responses.models.response import ResponseObject
from utils.mcp.mcp_headers import McpHeaders


async def handle_pai_responses(
    request: Request,
    responses_request: ResponsesRequest,
    auth: AuthTuple,
    mcp_headers: McpHeaders,
    background_tasks: BackgroundTasks,
    root_span: trace.Span,
) -> ResponseObject | StreamingResponse:
    """Prepare and run a PAI Responses request.

    Both streaming and non-streaming modes use ``run_stream_events``. The
    OpenResponses projector either encodes SSE or is consumed into the final
    response body.

    Args:
        request: Incoming HTTP request.
        responses_request: OpenResponses request body.
        auth: Authenticated user tuple.
        mcp_headers: Per-server MCP headers from the client.
        background_tasks: FastAPI background task registry for telemetry.
        root_span: OpenTelemetry root span for the request.

    Returns:
        A completed ``ResponseObject``, or an SSE ``StreamingResponse``.

    """
    prepared = await prepare_run(
        request,
        responses_request,
        auth,
        mcp_headers,
        background_tasks,
        root_span,
    )
    if responses_request.stream:
        return await stream_response(prepared)
    return await non_streaming_response(prepared)


__all__ = ["handle_pai_responses"]
