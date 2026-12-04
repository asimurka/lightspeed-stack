# PAI Responses adapter

Map an OpenResponses request onto a per-request agent run and project
``run_stream_events`` into SSE or a buffered response body. Not mounted; see
``app.endpoints.responses_pai``.

## [__init__.py](__init__.py)

Public entry point ``handle_pai_responses``.

## [types.py](types.py)

Resolved request state carried through prepare, execute, and finalize.

## [prepare.py](prepare.py)

Product steps before the agent run: auth, quota, continuation, settings.

## [envelope.py](envelope.py)

OpenResponses envelope and projector policy for the live response object.

## [execute.py](execute.py)

Agent run for streaming and non-streaming; both use ``run_stream_events``.

## [finalize.py](finalize.py)

Display-history persistence, telemetry, and tracing after the agent run.
