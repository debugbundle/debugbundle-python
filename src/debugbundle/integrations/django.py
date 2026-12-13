from __future__ import annotations

from collections.abc import Callable
from functools import wraps
from inspect import iscoroutinefunction
from threading import Lock
from typing import Any

from ..security_events import Security
from .common import correlation_context, request_payload, resolve_sdk, response_payload

_monitor_lock = Lock()
_monitor: Callable[[str], None] | None = None


def monitor_login_failures(client: Security, enqueue: Callable[[str], None]) -> Callable[[], None] | None:
    """Subscribe only to the failed-login signal."""
    return _register(client, enqueue, login_only=True)


def monitor_security(client: Security, enqueue: Callable[[str], None]) -> Callable[[], None] | None:
    """Subscribe to failed logins, middleware denials and decorated CSRF failures."""
    return _register(client, enqueue, login_only=False)


def _register(client: Security, enqueue: Callable[[str], None], *, login_only: bool) -> Callable[[], None] | None:
    global _monitor
    try:
        from django.contrib.auth.signals import user_login_failed  # type: ignore[import-untyped]

        def record(action: str) -> None:
            try:
                if _monitor is not record or (login_only and action != "sign_in_failed"):
                    return
                body = client.framework_decision(action)
                if body:
                    enqueue(body)
            except Exception:
                pass

        def receive(**_ignored: Any) -> None:
            record("sign_in_failed")

        def stop() -> None:
            global _monitor
            with _monitor_lock:
                if _monitor is record:
                    _monitor = None
                    try:
                        user_login_failed.disconnect(receive)
                    except Exception:
                        pass

        with _monitor_lock:
            ready_check = getattr(client, "is_ready", None)
            if (
                _monitor is not None
                or not callable(enqueue)
                or not callable(getattr(client, "framework_decision", None))
                or not callable(ready_check)
                or ready_check() is not True
            ):
                return None
            user_login_failed.connect(receive, weak=False)
            _monitor = record
        return stop
    except Exception:
        return None


def observe_csrf_failure(view: Callable[..., Any]) -> Callable[..., Any]:
    """Wrap the project's CSRF_FAILURE_VIEW, preserving arguments, result and errors."""
    if getattr(view, "_debugbundle_csrf", False) is True:
        return view

    def record() -> None:
        monitor = _monitor
        if monitor is not None:
            monitor("csrf_rejected")

    @wraps(view)
    def sync_view(*args: Any, **kwargs: Any) -> Any:
        record()
        return view(*args, **kwargs)

    @wraps(view)
    async def async_view(*args: Any, **kwargs: Any) -> Any:
        record()
        return await view(*args, **kwargs)

    wrapped = async_view if iscoroutinefunction(view) else sync_view
    setattr(wrapped, "_debugbundle_csrf", True)
    return wrapped


class DebugBundleDjangoMiddleware:
    def __init__(self, get_response: Any, sdk: Any = None) -> None:
        self._get_response = get_response
        self._sdk = resolve_sdk(sdk)
        self._sdk.capture_logging()

    def process_exception(self, request: Any, exception: Exception) -> None:
        monitor = _monitor
        if monitor is not None:
            try:
                from django.core.exceptions import PermissionDenied  # type: ignore[import-untyped]

                if isinstance(exception, PermissionDenied):
                    monitor("access_denied")
            except Exception:
                pass
        # Always leave the original exception to Django.
        return None

    def __call__(self, request: Any) -> Any:
        started_at = self._sdk._time_provider()
        context_token = self._sdk._bind_scoped_context(correlation_context(request.headers))
        trigger_token = self._sdk.begin_request(
            request_payload(
                method=request.method,
                path=request.path,
                headers=request.headers,
                query=request.GET,
            )
        )
        try:
            response = self._get_response(request)
        except Exception as error:
            self._sdk.capture_exception(
                error,
                context={
                    "request": request_payload(
                        method=request.method,
                        path=request.path,
                        headers=request.headers,
                        query=request.GET,
                    )
                },
            )
            raise
        else:
            self._sdk.capture_request(
                request_payload(
                    method=request.method,
                    path=request.path,
                    headers=request.headers,
                    query=request.GET,
                ),
                response_payload(status_code=response.status_code, started_at=started_at),
            )
            return response
        finally:
            self._sdk.end_request(trigger_token)
            self._sdk._reset_scoped_context(context_token)
