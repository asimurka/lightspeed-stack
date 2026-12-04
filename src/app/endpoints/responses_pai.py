"""PAI-backed Responses endpoint (disconnected; not mounted on the app).

The live ``POST /v1/responses`` route remains ``app.endpoints.responses``.
This module keeps the same public contract while running the request through
the PAI agent loop and OpenResponses projector.
"""

from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, Request
from fastapi.responses import StreamingResponse
from opentelemetry import trace

from authentication import get_auth_dependency
from authentication.interface import AuthTuple
from authorization.middleware import authorize
from models.api.requests.responses import ResponsesRequest
from models.api.responses.constants import UNAUTHORIZED_OPENAPI_EXAMPLES_WITH_MCP_OAUTH
from models.api.responses.error import (
    ConflictResponse,
    ForbiddenResponse,
    InternalServerErrorResponse,
    NotFoundResponse,
    PromptTooLongResponse,
    QuotaExceededResponse,
    ServiceUnavailableResponse,
    UnauthorizedResponse,
    UnprocessableEntityResponse,
)
from models.config import Action
from responses.handler import handle_pai_responses
from responses.models.response import ResponseObject
from utils.mcp.mcp_headers import mcp_headers_dependency
from utils.types import Responses

logger_tracer = trace.get_tracer(__name__)
router = APIRouter(tags=["responses"])

pai_responses_response: Responses = {
    200: {
        "model": ResponseObject,
        "description": "Successful response",
    },
    401: UnauthorizedResponse.openapi_response(
        examples=UNAUTHORIZED_OPENAPI_EXAMPLES_WITH_MCP_OAUTH
    ),
    403: ForbiddenResponse.openapi_response(
        examples=["endpoint", "conversation read", "model override"]
    ),
    404: NotFoundResponse.openapi_response(
        examples=["model", "conversation", "provider", "prompt", "response"]
    ),
    409: ConflictResponse.openapi_response(
        examples=["mcp tool conflict", "file search conflict"]
    ),
    413: PromptTooLongResponse.openapi_response(examples=["context window exceeded"]),
    422: UnprocessableEntityResponse.openapi_response(),
    429: QuotaExceededResponse.openapi_response(),
    500: InternalServerErrorResponse.openapi_response(examples=["configuration"]),
    503: ServiceUnavailableResponse.openapi_response(
        examples=["OGX", "kubernetes api"]
    ),
}


@router.post(
    "/responses",
    responses=pai_responses_response,
    response_model=None,
    summary="PAI Responses Endpoint Handler",
)
@authorize(Action.RESPONSES)
async def pai_responses_endpoint_handler(
    request: Request,
    responses_request: ResponsesRequest,
    auth: Annotated[AuthTuple, Depends(get_auth_dependency())],
    mcp_headers: dict[str, dict[str, str]] = Depends(mcp_headers_dependency),
    background_tasks: BackgroundTasks = BackgroundTasks(),
) -> ResponseObject | StreamingResponse:
    """Handle ``POST /responses`` with a per-request PAI agent.

    Streaming and non-streaming both use ``run_stream_events``. This router is
    not included in ``include_routers`` yet.

    Returns:
        Completed OpenResponses body, or an SSE stream of OpenResponses events.

    Raises:
        HTTPException: Auth, quota, validation, and cannot-start failures.

    """
    streaming = responses_request.stream
    with logger_tracer.start_as_current_span(
        "responses.pai.handle_request",
        end_on_exit=not streaming,
    ) as root_span:
        try:
            return await handle_pai_responses(
                request,
                responses_request,
                auth,
                mcp_headers,
                background_tasks,
                root_span,
            )
        except Exception:
            if streaming:
                root_span.end()
            raise
