from __future__ import annotations

from typing import Any

from ..request_capture_policy import should_capture_request_event
from .common import request_payload, resolve_sdk, response_payload

_TRACE_ID_HEADER = b"x-debugbundle-trace-id"
_REQUEST_ID_HEADER = b"x-request-id"
_CORRELATION_ID_HEADER = b"x-correlation-id"
_PROBE_TRIGGER_HEADER = b"x-debugbundle-probe-trigger"
_PROBE_TRIGGER_QUERY_MARKER = b"_debug_probe"


def _parse_query_bytes(raw_query: bytes) -> dict[str, str]:
    query: dict[str, str] = {}
    if not raw_query:
        return query
    for pair in raw_query.decode("latin-1").split("&"):
        if not pair:
            continue
        key, _, value = pair.partition("=")
        query[key] = value
    return query


class DebugBundleFastAPIMiddleware:
    def __init__(self, app: Any, sdk: Any) -> None:
        self.app = app
        self.sdk = resolve_sdk(sdk)

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        method = str(scope.get("method", "GET"))
        path = str(scope.get("path", "/"))
        raw_headers = scope.get("headers", ())
        raw_query = scope.get("query_string", b"")

        trace_id: str | None = None
        x_request_id: str | None = None
        x_correlation_id: str | None = None
        trigger_header: str | None = None
        for raw_key, raw_value in raw_headers:
            lowered = raw_key.lower()
            if lowered == _TRACE_ID_HEADER:
                trace_id = raw_value.decode("latin-1")
            elif lowered == _REQUEST_ID_HEADER:
                x_request_id = raw_value.decode("latin-1")
            elif lowered == _CORRELATION_ID_HEADER:
                x_correlation_id = raw_value.decode("latin-1")
            elif lowered == _PROBE_TRIGGER_HEADER:
                trigger_header = raw_value.decode("latin-1")

        corr: dict[str, str] = {}
        if trace_id:
            corr["trace_id"] = trace_id
        request_id = x_request_id or x_correlation_id
        if request_id:
            corr["request_id"] = request_id

        started_at = self.sdk._time_provider()
        status_holder: dict[str, int] = {}
        context_token = self.sdk._bind_scoped_context(corr) if corr else None

        trigger_token = None
        snapshot = self.sdk._remote_config_snapshot
        has_trigger_key = snapshot is not None and bool(snapshot.trigger_token_key)
        if has_trigger_key and (trigger_header is not None or _PROBE_TRIGGER_QUERY_MARKER in raw_query):
            trigger_request: dict[str, Any] = {}
            if trigger_header is not None:
                trigger_request["headers"] = {"x-debugbundle-probe-trigger": trigger_header}
            if _PROBE_TRIGGER_QUERY_MARKER in raw_query:
                trigger_request["query"] = _parse_query_bytes(raw_query)
            trigger_token = self.sdk.begin_request(trigger_request)
        elif self.sdk._request_trigger_directives.get() is not None:
            trigger_token = self.sdk.begin_request({})

        cached_request: dict[str, object] | None = None

        def build_request() -> dict[str, object]:
            nonlocal cached_request
            if cached_request is None:
                headers = {key.decode("latin-1"): value.decode("latin-1") for key, value in raw_headers}
                cached_request = request_payload(
                    method=method,
                    path=path,
                    headers=headers,
                    query=_parse_query_bytes(raw_query),
                )
            return cached_request

        async def wrapped_send(message: dict[str, Any]) -> None:
            if message.get("type") == "http.response.start":
                status_holder["status_code"] = int(message.get("status", 200))
            await send(message)

        try:
            await self.app(scope, receive, wrapped_send)
        except Exception as error:
            req = build_request()
            status_code = status_holder.get("status_code")
            error_status = status_code if status_code is not None and status_code >= 500 else 500
            self.sdk.capture_request(
                req,
                response_payload(status_code=error_status, started_at=started_at),
            )
            self.sdk.capture_exception(
                error,
                context={"request": req},
            )
            raise
        else:
            status_code = status_holder.get("status_code")
            if (
                status_code is not None
                and self.sdk._enabled
                and should_capture_request_event(
                    self.sdk._capture_policy,
                    {"method": method, "path": path},
                    {"status_code": status_code},
                )
            ):
                self.sdk.capture_request(
                    build_request(),
                    response_payload(status_code=status_code, started_at=started_at),
                )
        finally:
            if trigger_token is not None:
                self.sdk.end_request(trigger_token)
            if context_token is not None:
                self.sdk._reset_scoped_context(context_token)


def instrument_fastapi(app: Any, sdk: Any = None) -> Any:
    resolved_sdk = resolve_sdk(sdk)
    resolved_sdk.capture_logging()
    app.add_middleware(DebugBundleFastAPIMiddleware, sdk=resolved_sdk)
    return app
