"""Resolved request state for a PAI Responses run."""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

from fastapi import BackgroundTasks
from opentelemetry import trace

from agent.types.settings import AgentSettings
from authentication.interface import AuthTuple
from conversations.agent_history.models import ResolvedAgentRun
from models.api.requests.responses import ResponsesRequest
from responses.prompt.types import ResponsesAgentRunInput


@dataclass
class PreparedResponsesRun:
    """Resolved request state ready for an agent run."""

    original_request: ResponsesRequest
    settings: AgentSettings
    resolved: ResolvedAgentRun
    run_input: ResponsesAgentRunInput
    auth: AuthTuple
    filter_server_tools: bool
    generate_topic_summary: bool
    started_at: datetime
    endpoint_path: str
    background_tasks: BackgroundTasks
    rh_identity_context: tuple[str, str]
    user_agent: Optional[str]
    input_text: str
    root_span: trace.Span
    run_instructions: Optional[str] = None
    available_quotas: dict[str, int] = field(default_factory=dict)
