from __future__ import annotations

import asyncio
import atexit
import json
import logging
import os
import sys
import threading
import time
import uuid
import weakref
from collections import deque
from collections.abc import Callable, Mapping
from contextvars import ContextVar, Token
from random import random
from typing import Any, Protocol, cast

from .before_send import BeforeSendHook, apply_before_send
from .canonical_event import ValidationBudgetExceeded, valid_owned_event
from .capture_hooks import DebugBundleLogHandler, try_capture_lock
from .config import (
    BALANCED_CAPTURE_POLICY,
    DEFAULT_PROBES_POLL_INTERVAL_MS,
    MINIMAL_CAPTURE_POLICY,
    CapturePolicy,
    RemoteConfigSnapshot,
    RemoteProbeDirective,
    find_matching_remote_probe_directives,
)
from .diagnostic_budget import DiagnosticCaptureBudget
from .event_privacy import protect_event_fields
from .event_support import (
    DEFAULT_LOG_LEVEL,
    LEVEL_RANKS,
    correlation_payload,
    event_context,
    iso_now,
    level_enabled,
    normalize_level,
    redact_mapping,
    request_event_payload,
    sdk_version,
    time_now,
)
from .evidence_delivery import EvidenceDelivery, add_reference, filter_evidence
from .evidence_wire import validate_evidence, without_optional
from .exception_capture import capture_exception as capture_native_exception
from .flush_delivery import flush_sdk
from .internal_diagnostics import InternalDiagnostics, in_diagnostic
from .logger_integrations import attach_optional_integrations
from .operation_context import OperationContexts
from .probe_capture import ProbeEntry, capture_probe
from .process_support import ensure_current_process
from .queue_admission import may_prepare_event, offer_protected_event
from .recovery_capture import capture_recovery
from .redaction import (
    DEFAULT_REDACT_FIELDS,
    UnsafeTelemetry,
    coerce_config_fields,
    redact_value,
    sanitize_telemetry,
)
from .remote_config_client import refresh_remote_config
from .request_capture_policy import should_capture_request_event
from .scope_ownership import alive, bind_context, bind_directives, context_value, release
from .suppression import EventSuppressionTracker
from .transport import HttpTransport, Transport
from .trigger_token import resolve_request_trigger_directives

DEFAULT_BATCH_SIZE = 25
DEFAULT_FLUSH_INTERVAL = 5.0
DEFAULT_ATEXIT_FLUSH_TIMEOUT = 2.0
DEFAULT_ENDPOINT = "https://api.debugbundle.com/v1/events"
SCHEMA_VERSION = "2026-03-01"
MAX_PENDING_EVENTS = 1_000
MAX_PENDING_BYTES = 8 * 1024 * 1024


class ConfigFetchResponse(Protocol):
    status_code: int
    headers: Mapping[str, str]

    def json(self) -> object: ...


class DebugBundleSdk:
    def __init__(
        self,
        transport: Transport | None = None,
        time_provider: Callable[[], float] | None = None,
    ) -> None:
        self._transport_override = transport
        self._pid = os.getpid()
        self._time_provider = time_provider or time_now
        self._lock = threading.RLock()
        self._timer: threading.Timer | None = None
        self._remote_config_timer: threading.Timer | None = None
        self._initial_config_ready = threading.Event()
        self._transport: Transport | None = None
        self._http_transport: HttpTransport | None = None
        self._enabled = False
        self._project_token = ""
        self._service = "python-service"
        self._environment = "development"
        self._endpoint = DEFAULT_ENDPOINT
        self._batch_size = DEFAULT_BATCH_SIZE
        self._flush_interval = DEFAULT_FLUSH_INTERVAL
        self._log_level = DEFAULT_LOG_LEVEL
        self._sample_rate = 1.0
        self._redact_fields = set(DEFAULT_REDACT_FIELDS)
        self._custom_redact_fields: tuple[object, ...] = ()
        self._redact_exact_fields: tuple[object, ...] = ()
        self._buffer: list[dict[str, object]] = []
        self._buffer_sizes: dict[int, int] = {}
        self._buffer_bytes = 0
        self._pending_low_priority = 0
        self._sending = False
        self._inflight_count = 0
        self._timer_due_at = 0.0
        self._generation = 0
        self._pressure_drops = 0
        self._last_pressure_report_at = 0.0
        self._context: dict[str, object] = {}
        self._scoped_context: ContextVar[dict[str, object] | None] = ContextVar(
            "debugbundle_scoped_context",
            default=None,
        )
        self._suppression = EventSuppressionTracker()
        self._retry_after = 0.0
        self._last_event_at: float | None = None
        self._consecutive_failures = 0
        self._max_probe_labels = 50
        self._max_probe_entries_per_label = 10
        self._probe_buffers: dict[str, deque[ProbeEntry]] = {}
        self._logging_bindings: dict[int, tuple[logging.Logger, DebugBundleLogHandler]] = {}
        self._optional_logging_restorers: list[Callable[[], None]] = []
        self._original_excepthook: Any = None
        self._async_handlers: dict[asyncio.AbstractEventLoop, Any] = {}
        self._atexit_handler: Callable[[], None] | None = None
        self._disposed = False
        self._fetch_impl: Callable[[str, dict[str, object]], ConfigFetchResponse] | None = None
        self._on_diagnostic: Callable[[dict[str, object]], None] | None = None
        self._internal_diagnostics = InternalDiagnostics()
        self._before_send: BeforeSendHook | None = None
        self._configured_probes_poll_interval_ms = DEFAULT_PROBES_POLL_INTERVAL_MS
        self._remote_config_etag: str | None = None
        self._remote_config_snapshot: RemoteConfigSnapshot | None = None
        self._capture_policy: CapturePolicy = BALANCED_CAPTURE_POLICY
        self._operations = OperationContexts()
        self._evidence = EvidenceDelivery()
        self._capture_exception_evidence = True
        self._capture_recovery_observations = False
        self._diagnostics = DiagnosticCaptureBudget()
        self._hook_bypass: set[int] = set()
        self._request_trigger_directives: ContextVar[list[RemoteProbeDirective] | None] = ContextVar(
            "debugbundle_request_trigger_directives",
            default=None,
        )

    @property
    def status(self) -> str:
        ensure_current_process(self)
        with self._lock:
            if not self._enabled:
                return "disconnected"
            if self._consecutive_failures >= 3:
                return "disconnected"
            if self._retry_after > 0.0 and self._time_provider() < self._retry_after:
                return "degraded"
            return "healthy"

    @property
    def last_event_at(self) -> float | None:
        ensure_current_process(self)
        with self._lock:
            return self._last_event_at

    def init(
        self,
        project_token: str,
        environment: str | None = None,
        service: str | None = None,
        enabled: bool = True,
        redact_fields: list[str] | None = None,
        sample_rate: float = 1.0,
        batch_size: int = DEFAULT_BATCH_SIZE,
        flush_interval: float = DEFAULT_FLUSH_INTERVAL,
        endpoint: str = DEFAULT_ENDPOINT,
        log_level: str = DEFAULT_LOG_LEVEL,
        max_probe_labels: int = 50,
        max_probe_entries_per_label: int = 10,
        probe_flush_on_error: bool = True,
        fetch_impl: Callable[[str, dict[str, object]], ConfigFetchResponse] | None = None,
        on_diagnostic: Callable[[dict[str, object]], None] | None = None,
        before_send: BeforeSendHook | None = None,
        probes_poll_interval: int = DEFAULT_PROBES_POLL_INTERVAL_MS,
        capture_exception_evidence: bool = True,
        evidence_capabilities: object = None,
        capture_recovery_observations: bool = False,
        redact_exact_fields: list[str] | None = None,
    ) -> None:
        ensure_current_process(self)
        with self._lock:
            self.dispose()
            self._disposed = False
            self._project_token = project_token.strip()
            self._service = service or "python-service"
            self._environment = environment or "development"
            self._enabled = enabled and len(self._project_token) > 0
            self._endpoint = endpoint
            self._batch_size = max(1, batch_size)
            self._flush_interval = max(0.1, flush_interval)
            self._log_level = normalize_level(log_level)
            self._sample_rate = min(max(sample_rate, 0.0), 1.0)
            self._custom_redact_fields = coerce_config_fields(redact_fields)
            self._redact_exact_fields = coerce_config_fields(redact_exact_fields)
            self._redact_fields = set(DEFAULT_REDACT_FIELDS)
            self._redact_fields.update(
                field.lower()
                for field in self._custom_redact_fields
                if isinstance(field, str) and field.strip()
            )
            self._max_probe_labels = max(1, max_probe_labels)
            self._max_probe_entries_per_label = max(1, max_probe_entries_per_label)
            self._probe_flush_on_error = probe_flush_on_error
            self._buffer = []
            self._buffer_sizes = {}
            self._buffer_bytes = 0
            self._pending_low_priority = 0
            self._generation += 1
            self._operations.clear()
            self._evidence = EvidenceDelivery(evidence_capabilities)
            self._capture_exception_evidence = capture_exception_evidence is True
            self._capture_recovery_observations = capture_recovery_observations is True
            self._diagnostics.clear()
            self._hook_bypass.clear()
            self._context = {}
            self._probe_buffers = {}
            self._suppression = EventSuppressionTracker()
            self._retry_after = 0.0
            self._last_event_at = None
            self._consecutive_failures = 0
            self._fetch_impl = fetch_impl
            self._on_diagnostic = on_diagnostic
            self._internal_diagnostics.configure(on_diagnostic)
            self._before_send = before_send
            self._configured_probes_poll_interval_ms = max(1, int(probes_poll_interval))
            self._remote_config_etag = None
            self._remote_config_snapshot = None
            self._capture_policy = MINIMAL_CAPTURE_POLICY if fetch_impl is not None else BALANCED_CAPTURE_POLICY
            self._transport = self._transport_override
            if self._transport is None and self._enabled:
                self._http_transport = HttpTransport(self._endpoint)
                self._transport = self._http_transport
            self.capture_exceptions()
            if self._enabled:
                self._register_atexit_flush_locked()
            if self._enabled and self._fetch_impl is not None:
                self._initial_config_ready.clear()
                self._remote_config_timer = threading.Timer(0.0, self._refresh_initial_remote_config)
                self._remote_config_timer.daemon = True
                self._remote_config_timer.start()
            else:
                self._initial_config_ready.set()

    def _refresh_initial_remote_config(self) -> None:
        try:
            self._refresh_remote_config(initial=True)
        finally:
            self._initial_config_ready.set()

    def capture_exception(self, error: BaseException, context: Mapping[str, object] | None = None) -> None:
        self._capture_exception(error, context=context, handled=True)

    def _capture_exception(
        self,
        error: BaseException,
        context: Mapping[str, object] | None = None,
        handled: bool = True,
        fatal: bool = False,
    ) -> None:
        capture_native_exception(self, error, context, handled, MAX_PENDING_EVENTS, MAX_PENDING_BYTES, fatal)

    def capture_error(self, error: BaseException, context: Mapping[str, object] | None = None) -> None:
        self.capture_exception(error, context=context)

    def capture_recovery(self, observation: object) -> None:
        ensure_current_process(self)
        capture_recovery(self, observation)

    def capture_log(
        self,
        message: str,
        level: str = DEFAULT_LOG_LEVEL,
        context: Mapping[str, object] | None = None,
    ) -> None:
        try:
            normalized_level = normalize_level(level)
            if (
                not self._enabled
                or self._capture_policy.capture_logs == "off"
                or not level_enabled(normalized_level, self._effective_log_threshold())
            ):
                return
            ensure_current_process(self)
            if not may_prepare_event(
                self, normalized_level in ("error", "critical"), MAX_PENDING_EVENTS, MAX_PENDING_BYTES
            ):
                return
            payload: dict[str, object] = {
                "message": message,
                "level": normalized_level,
                "attributes": {},
            }
            if context:
                payload["attributes"] = redact_mapping(dict(context), self._redact_fields, self._redact_exact_fields)
            event = self._protect_event(self._base_event("log_event", payload, context=context))
            if event is None or not self._passes_sample_rate():
                return
            event_bytes = self._event_bytes(event)
            if not try_capture_lock(self):
                self._pressure_drops += 1
                return
            try:
                if self._log_level_eligible(normalized_level):
                    self._offer_protected_event(event, event_bytes)
            finally:
                self._lock.release()
        except BaseException:
            return

    def capture_request(
        self,
        request: Mapping[str, object],
        response: Mapping[str, object] | None = None,
        context: Mapping[str, object] | None = None,
    ) -> None:
        try:
            if not self._enabled or not should_capture_request_event(self._capture_policy, request, response):
                return
            ensure_current_process(self)
            status = None if response is None else response.get("status_code") or response.get("response_status")
            if not may_prepare_event(
                self, type(status) is int and status >= 500, MAX_PENDING_EVENTS, MAX_PENDING_BYTES
            ):
                return
            payload = request_event_payload(
                redact_mapping(dict(request), self._redact_fields, self._redact_exact_fields),
                redact_mapping(dict(response or {}), self._redact_fields, self._redact_exact_fields),
                redact_mapping(dict(context or {}), self._redact_fields, self._redact_exact_fields),
            )
            event = self._protect_event(self._base_event("request_event", payload, context=context))
            if event is None or not self._passes_sample_rate():
                return
            event_bytes = self._event_bytes(event)
            if not try_capture_lock(self):
                self._pressure_drops += 1
                return
            try:
                if self._enabled:
                    self._offer_protected_event(event, event_bytes)
            finally:
                self._lock.release()
        except BaseException:
            return

    def capture_message(
        self,
        message: str,
        level: str | None = None,
        context: Mapping[str, object] | None = None,
    ) -> None:
        self.capture_log(message, level=level or DEFAULT_LOG_LEVEL, context=context)

    def _sanitize_telemetry(self, value: Any) -> Any:
        if self._redact_exact_fields:
            return sanitize_telemetry(value, self._custom_redact_fields, self._redact_exact_fields)
        return sanitize_telemetry(value, self._custom_redact_fields)

    def set_context(self, key: str, value: object) -> None:
        try:
            ensure_current_process(self)
            protected = self._sanitize_telemetry({key: value})
            if not isinstance(protected, dict) or not try_capture_lock(self, allow_diagnostic=True):
                return
            try:
                next_context = dict(self._context)
                next_context[key] = protected.get(key)
                self._context = next_context
            finally:
                self._lock.release()
        except BaseException:
            return

    def _bind_scoped_context(self, context: Mapping[str, object]) -> Token[dict[str, object] | None]:
        ensure_current_process(self)
        scoped_context = dict(context_value(self))
        for key, value in context.items():
            if value is None:
                continue
            scoped_context[str(key)] = value
        try:
            protected = self._sanitize_telemetry(scoped_context)
            return bind_context(self, cast(dict[str, object], protected))
        except UnsafeTelemetry:
            return bind_context(self, {})

    def _reset_scoped_context(self, token: Token[dict[str, object] | None]) -> None:
        release(self, token)

    def operation_context(self, options: object) -> Any:
        ensure_current_process(self)
        return self._operations.context(options)

    def flush(self) -> None:
        if in_diagnostic():
            return
        flush_sdk(self, MAX_PENDING_EVENTS, MAX_PENDING_BYTES)

    def probe(self, label: str, data: object | Callable[[], object], opts: Mapping[str, object] | None = None) -> None:
        capture_probe(self, label, data, opts)

    def capture_exceptions(self) -> None:
        ensure_current_process(self)
        with self._lock:
            if self._original_excepthook is None:
                self._original_excepthook = sys.excepthook
            previous = self._original_excepthook

            def handler(exc_type: type[BaseException], error: BaseException, tb: Any) -> None:
                try:
                    native_traceback = BaseException.__dict__["__traceback__"]
                    if native_traceback.__get__(error) is None:
                        native_traceback.__set__(error, tb)
                    self._capture_exception(error, handled=False, fatal=True)
                except BaseException:
                    pass
                finally:
                    if callable(previous) and previous is not handler:
                        previous(exc_type, error, tb)

            sys.excepthook = handler

    def capture_logging(self, logger: logging.Logger | None = None) -> None:
        ensure_current_process(self)
        with self._lock:
            target_logger = logger or logging.getLogger()
            logger_id = id(target_logger)
            if logger_id in self._logging_bindings:
                if not self._optional_logging_restorers:
                    self._optional_logging_restorers = attach_optional_integrations(self, self._receive_diagnostic)
                return
            handler = DebugBundleLogHandler(self)
            target_logger.addHandler(handler)
            self._logging_bindings[logger_id] = (target_logger, handler)
            if not self._optional_logging_restorers:
                self._optional_logging_restorers = attach_optional_integrations(self, self._receive_diagnostic)

    def capture_async(self, loop: asyncio.AbstractEventLoop | None = None) -> None:
        ensure_current_process(self)
        with self._lock:
            target_loop = loop or asyncio.get_event_loop()
            if target_loop in self._async_handlers:
                return
            previous = target_loop.get_exception_handler()
            self._async_handlers[target_loop] = previous

            def handler(async_loop: asyncio.AbstractEventLoop, context: dict[str, object]) -> None:
                try:
                    error = context.get("exception")
                    if isinstance(error, BaseException):
                        self._capture_exception(error, handled=False)
                    else:
                        message = str(context.get("message") or "asyncio exception")
                        self.capture_message(message, level="error")
                except BaseException:
                    pass
                finally:
                    if previous is not None:
                        previous(async_loop, context)
                    else:
                        async_loop.default_exception_handler(context)

            target_loop.set_exception_handler(handler)

    def _register_atexit_flush_locked(self) -> None:
        if self._atexit_handler is not None:
            atexit.unregister(self._atexit_handler)
            self._atexit_handler = None
        sdk_ref = weakref.ref(self)

        def on_exit() -> None:
            instance = sdk_ref()
            if instance is not None:
                instance._atexit_flush()

        atexit.register(on_exit)
        self._atexit_handler = on_exit

    def _has_pending_flush_work(self) -> bool:
        return bool(
            self._buffer
            or self._sending
            or self._pressure_drops > 0
            or self._suppression.has_pending_aggregates()
        )

    def _flush_until_deadline(self, deadline: float) -> None:
        while self._sending and time.monotonic() < deadline:
            time.sleep(min(0.005, max(0.0, deadline - time.monotonic())))
        while time.monotonic() < deadline:
            if self._disposed or not self._enabled or self._transport is None:
                return
            if not self._has_pending_flush_work():
                return
            if self._retry_after > self._time_provider():
                return
            flush_sdk(self, MAX_PENDING_EVENTS, MAX_PENDING_BYTES, deadline=deadline)
            if (
                self._consecutive_failures > 0
                or not self._buffer
                or self._retry_after > self._time_provider()
            ):
                return

    def _atexit_flush(self, timeout: float = DEFAULT_ATEXIT_FLUSH_TIMEOUT) -> None:
        try:
            if self._disposed or not self._enabled or self._transport is None:
                return
            ensure_current_process(self)
            if not self._has_pending_flush_work():
                return
            bounded_timeout = max(0.0, timeout)
            deadline = time.monotonic() + bounded_timeout

            def run_flush() -> None:
                try:
                    self._flush_until_deadline(deadline)
                except BaseException:
                    return

            worker = threading.Thread(target=run_flush, name="debugbundle-atexit-flush", daemon=True)
            worker.start()
            worker.join(timeout=bounded_timeout)
        except BaseException:
            return

    def dispose(self) -> None:
        ensure_current_process(self)
        self._internal_diagnostics.configure(None)
        self._on_diagnostic = None
        with self._lock:
            self._disposed = True
            self._enabled = False
            if self._atexit_handler is not None:
                atexit.unregister(self._atexit_handler)
                self._atexit_handler = None
            self._operations.clear()
            self._evidence = EvidenceDelivery()
            self._diagnostics.clear()
            self._hook_bypass.clear()
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
            if self._remote_config_timer is not None:
                self._remote_config_timer.cancel()
                self._remote_config_timer = None
            for logger, handler in self._logging_bindings.values():
                logger.removeHandler(handler)
            self._logging_bindings.clear()
            for restore in self._optional_logging_restorers:
                restore()
            self._optional_logging_restorers.clear()
            if self._original_excepthook is not None:
                sys.excepthook = self._original_excepthook
                self._original_excepthook = None
            for loop, handler in list(self._async_handlers.items()):
                loop.set_exception_handler(handler)
            self._async_handlers.clear()
            if self._http_transport is not None:
                self._http_transport.close()
                self._http_transport = None

    def _refresh_remote_config(self, initial: bool = False) -> None:
        refresh_remote_config(self, initial)

    def _base_event(
        self,
        event_type: str,
        payload: dict[str, object],
        context: Mapping[str, object] | None = None,
    ) -> dict[str, object]:
        merged_context = add_reference(self, self._merged_context(context))
        event: dict[str, object] = {
            "schema_version": SCHEMA_VERSION,
            "event_id": str(uuid.uuid4()),
            "event_type": event_type,
            "occurred_at": iso_now(self._time_provider),
            "sdk_name": "debugbundle-python",
            "sdk_version": sdk_version(),
            "service": {
                "name": self._service,
                "runtime": "python",
                "framework": None,
                "environment": self._environment,
            },
            "correlation": correlation_payload(merged_context),
            "payload": payload,
        }
        envelope_context = event_context(merged_context)
        if envelope_context:
            event["context"] = envelope_context
        return event

    def _merged_context(self, context: Mapping[str, object] | None = None) -> dict[str, object]:
        merged = dict(self._context)
        merged.update(context_value(self))
        if context is not None:
            merged.update({str(key): value for key, value in context.items()})
        return cast(dict[str, object], redact_value(merged, self._redact_fields, self._redact_exact_fields))

    def _protect_event(self, event: dict[str, object]) -> dict[str, object] | None:
        try:
            selected = filter_evidence(self, event)
            if selected is None:
                return None
            event = selected
            candidate = protect_event_fields(event, self._custom_redact_fields, self._redact_exact_fields)
            if candidate is None:
                return None
            if not valid_owned_event(candidate) or not validate_evidence(candidate):
                fallback = without_optional(candidate)
                return self._protect_event(fallback) if fallback is not None else None
            return candidate
        except (UnsafeTelemetry, ValidationBudgetExceeded):
            fallback = without_optional(event)
            return self._protect_event(fallback) if fallback is not None else None

    def _enqueue_event(self, event: dict[str, object]) -> bool:
        protected = self._protect_event(event)
        if protected is None:
            return False
        return self._offer_protected_event(protected, self._event_bytes(protected))

    def _offer_protected_event(self, protected: dict[str, object], event_bytes: int) -> bool:
        return offer_protected_event(self, protected, event_bytes, MAX_PENDING_EVENTS, MAX_PENDING_BYTES)

    @staticmethod
    def _event_bytes(event: dict[str, object]) -> int:
        return len(json.dumps(event, separators=(",", ":"), allow_nan=False).encode("utf-8"))

    def _schedule_flush_locked(self, delay: float | None = None) -> None:
        if self._sending:
            return
        next_delay = self._flush_interval if delay is None else max(delay, 0.0)
        due_at = time.monotonic() + next_delay
        if self._timer is not None and self._timer.is_alive():
            if self._timer_due_at <= due_at:
                return
            self._timer.cancel()
        self._timer = threading.Timer(next_delay, self.flush)
        self._timer.daemon = True
        self._timer_due_at = due_at
        self._timer.start()

    def _schedule_pressure_report_locked(self) -> None:
        if self._pressure_drops == 0:
            return
        delay = max(self._flush_interval, self._last_pressure_report_at + 60.0 - self._time_provider())
        self._schedule_flush_locked(delay=delay)

    def _apply_before_send_event(self, event: dict[str, object]) -> dict[str, object] | None:
        protected = self._protect_event(event)
        if protected is None:
            return None
        if id(event) in self._hook_bypass:
            return protected
        result = apply_before_send(
            protected,
            self._before_send,
            lambda code, message: self._emit_diagnostic(code, message),
        )
        return self._protect_event(result) if result is not None else None

    def _build_probe_data(self) -> dict[str, object] | None:
        items: list[dict[str, object]] = []
        for label, bucket in self._probe_buffers.items():
            for entry in bucket:
                items.append(
                    {
                        "label": label,
                        "activation_id": None,
                        "timestamp": entry.timestamp,
                        "data": dict(entry.data),
                    }
                )
        if not items:
            return None
        return {"version": 1, "items": items}

    def _passes_sample_rate(self) -> bool:
        return self._sample_rate >= 1.0 or random() <= self._sample_rate

    def _effective_log_threshold(self) -> str:
        policy_threshold = self._capture_policy.capture_logs
        return self._log_level if LEVEL_RANKS[self._log_level] >= LEVEL_RANKS[policy_threshold] else policy_threshold

    def _log_level_eligible(self, level: str) -> bool:
        return (
            self._enabled
            and self._capture_policy.capture_logs != "off"
            and level_enabled(normalize_level(level), self._effective_log_threshold())
        )

    def begin_request(self, request: dict[str, Any]) -> Token[list[RemoteProbeDirective] | None]:
        ensure_current_process(self)
        trigger_token_key = (
            self._remote_config_snapshot.trigger_token_key if self._remote_config_snapshot is not None else None
        )
        directives = resolve_request_trigger_directives(
            request,
            trigger_token_key,
            int(self._time_provider() * 1000),
        )
        return bind_directives(self, directives)

    def end_request(self, token: Token[list[RemoteProbeDirective] | None]) -> None:
        release(self, token, directives=True)

    def _find_matching_probe_directives(self, label: str, now_ms: int) -> list[RemoteProbeDirective]:
        directives: list[RemoteProbeDirective] = []
        trigger_directives = self._request_trigger_directives.get()
        if trigger_directives is not None and alive(trigger_directives, self._generation):
            directives.extend(trigger_directives)
        if self._remote_config_snapshot is not None and self._remote_config_snapshot.remote_probes_enabled:
            directives.extend(self._remote_config_snapshot.directives)
        if not directives:
            return []
        return find_matching_remote_probe_directives(
            directives,
            label,
            self._service,
            self._environment,
            now_ms,
        )

    def _schedule_next_remote_config_refresh(self, use_fallback: bool = False) -> None:
        if self._remote_config_timer is not None:
            self._remote_config_timer.cancel()
            self._remote_config_timer = None
        if self._fetch_impl is None:
            return
        if (
            not use_fallback
            and self._remote_config_snapshot is not None
            and not self._remote_config_snapshot.remote_probes_enabled
        ):
            return
        delay_ms = (
            self._configured_probes_poll_interval_ms
            if use_fallback or self._remote_config_snapshot is None
            else self._remote_config_snapshot.poll_interval_ms
        )
        self._remote_config_timer = threading.Timer(delay_ms / 1000, self._refresh_remote_config)
        self._remote_config_timer.daemon = True
        self._remote_config_timer.start()

    def _receive_diagnostic(self, diagnostic: dict[str, object]) -> None:
        self._internal_diagnostics.emit(diagnostic, self._custom_redact_fields, self._redact_exact_fields)

    def _emit_diagnostic(self, code: str, message: str, metadata: dict[str, object] | None = None) -> None:
        self._receive_diagnostic({"code": code, "message": message, **({"metadata": metadata} if metadata else {})})
