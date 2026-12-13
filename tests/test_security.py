import json

from debugbundle import security


def test_security_action_cannot_supply_a_custom_comparison():
    class CustomString(str):
        def __eq__(self, _other):
            return True

    client = security("2" * 64, 1, "acme")
    assert client.access_denied("actor", CustomString("private")) is None
    assert client.framework_decision(CustomString("private")) is None


def test_security_decisions():
    client = security("2" * 64, 1, "acme")
    assert client.framework_decision("unknown") is None
    assert "framework.decision" in client.framework_decision("access_denied")
    payload = client.sign_in_failed("opaque-7")
    assert (
        payload
        and "opaque-7" not in payload
        and "384daec88bf9ab16f35e05ca7b50954529d67e194db4d0cf6458c12c045a0da5" in payload
    )
    assert "account_ref" not in json.loads(client.sign_in_failed())["events"][0]
    assert client.access_denied("actor", "data_export")
    assert client.access_denied("actor", "unlisted") is None
    assert client.credential_revoked_use("opaque-7")
    assert client.sign_in_failed("person@example.org") is None
    assert security("invalid", 0, "").sign_in_failed("id") is None
    framework_only = security()
    assert framework_only.is_ready()
    assert "framework.decision" in (framework_only.framework_decision("account_locked") or "")
    assert "account_ref" not in json.loads(framework_only.sign_in_failed())["events"][0]
    assert framework_only.sign_in_failed("opaque-7") is None
    assert framework_only.access_denied("actor", "data_export") is None
    assert framework_only.credential_revoked_use("opaque-7") is None


def test_django_hooks_reject_invalid_client_without_locking():
    from debugbundle.integrations.django import monitor_login_failures

    assert monitor_login_failures(security("invalid", 0, ""), lambda _b: None) is None
    assert monitor_login_failures(object(), lambda _b: None) is None  # type: ignore[arg-type]
    stop = monitor_login_failures(security(), lambda _b: None)
    assert stop is not None
    stop()


def test_django_login_failures_are_explicit_private_and_disposable():
    from django.contrib.auth.signals import user_login_failed

    from debugbundle.integrations.django import monitor_login_failures

    bodies = []

    def queue(body):
        bodies.append(body)
        raise RuntimeError("queue full")

    client = security("2" * 64, 1, "acme")
    stop = monitor_login_failures(client, queue)
    assert stop is not None
    try:
        assert monitor_login_failures(client, queue) is None
        user_login_failed.send(sender=object, credentials={"username": "sensitive"}, request=object())
    finally:
        stop()
    user_login_failed.send(sender=object, credentials={}, request=None)
    assert len(bodies) == 1
    event = json.loads(bodies[0])["events"][0]
    assert event["name"] == "framework.decision"
    assert event["action"] == "sign_in_failed"
    assert set(event) == {"name", "action", "schema_version", "event_id", "occurred_at"}
    again = monitor_login_failures(client, bodies.append)
    assert again is not None
    stop()
    user_login_failed.send(sender=object, credentials={}, request=None)
    again()
    assert len(bodies) == 2


def test_django_authorization_and_csrf_hooks_preserve_host_behavior():
    from unittest.mock import Mock

    from django.core.exceptions import PermissionDenied

    from debugbundle.integrations.django import (
        DebugBundleDjangoMiddleware,
        monitor_security,
        observe_csrf_failure,
    )

    responses = []
    client = security("2" * 64, 1, "acme")
    middleware = DebugBundleDjangoMiddleware(Mock(), Mock())
    original = Mock(return_value=object())
    view = observe_csrf_failure(original)
    assert observe_csrf_failure(view) is view
    assert middleware.process_exception(object(), PermissionDenied()) is None
    stop = monitor_security(client, responses.append)
    assert stop is not None
    try:
        assert middleware.process_exception(object(), ValueError("sensitive")) is None
        assert middleware.process_exception(object(), PermissionDenied("sensitive")) is None
        request = object()
        assert view(request, reason="sensitive") is original.return_value
        original.assert_called_once_with(request, reason="sensitive")
        assert all("sensitive" not in body for body in responses)
        assert [json.loads(body)["events"][0]["action"] for body in responses] == [
            "access_denied",
            "csrf_rejected",
        ]
    finally:
        stop()
    assert middleware.process_exception(object(), PermissionDenied()) is None
    original.side_effect = ValueError("host error")
    import pytest

    with pytest.raises(ValueError, match="host error"):
        view(object())
    assert len(responses) == 2


def test_django_async_csrf_view_keeps_coroutine_and_queue_errors_private():
    import asyncio
    import inspect

    from debugbundle.integrations.django import monitor_security, observe_csrf_failure

    calls = []

    def queue(body):
        calls.append(body)
        raise ValueError("queue unavailable")

    @observe_csrf_failure
    async def deny(request, reason):
        return request

    stop = monitor_security(security("2" * 64, 1, "acme"), queue)
    assert stop is not None
    try:
        assert inspect.iscoroutinefunction(deny)
        assert asyncio.run(deny("result", "sensitive")) == "result"
        assert len(calls) == 1 and "sensitive" not in calls[0]
    finally:
        stop()
