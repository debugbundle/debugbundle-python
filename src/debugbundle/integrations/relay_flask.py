from __future__ import annotations

from typing import Any

from ..relay import BrowserRelayHandler


def create_flask_relay_handler(
    *,
    allowed_origins: list[str] | None = None,
    max_body_bytes: int = 262_144,
    rate_limit_per_minute: int = 60,
    on_accept: Any = None,
    project_mode: str | None = None,
    project_token: str | None = None,
    endpoint: str | None = None,
    local_events_dir: str | None = None,
    spool_dir: str | None = None,
    durable_write: bool = True,
    service: str | None = None,
    environment: str | None = None,
    forward_transport: Any = None,
    evidence_capabilities: object = None,
    route_path: str = "/debugbundle/browser",
    redact_fields: list[str] | None = None,
    redact_exact_fields: list[str] | None = None,
) -> Any:
    handler = BrowserRelayHandler(
        allowed_origins=allowed_origins or [],
        max_body_bytes=max_body_bytes,
        rate_limit_per_minute=rate_limit_per_minute,
        on_accept=on_accept,
        project_mode=project_mode,
        project_token=project_token,
        endpoint=endpoint,
        local_events_dir=local_events_dir,
        spool_dir=spool_dir,
        durable_write=durable_write,
        service=service,
        environment=environment,
        forward_transport=forward_transport,
        evidence_capabilities=evidence_capabilities,
        redact_fields=redact_fields,
        redact_exact_fields=redact_exact_fields,
    )

    def register(app: Any) -> None:
        from flask import Response, request

        @app.route(route_path, methods=["POST", "OPTIONS"])
        def debugbundle_browser_relay() -> Response:
            response = handler.handle(
                {
                    "method": request.method,
                    "url": request.full_path,
                    "headers": dict(request.headers.items()),
                    "body": request.stream.read(handler.max_body_bytes + 1),
                    "ipAddress": request.remote_addr,
                }
            )

            import json

            body = json.dumps(response.body, allow_nan=False) if response.body is not None else ""
            return Response(
                body,
                status=response.status,
                headers=response.headers,
                content_type="application/json",
            )

    return register
