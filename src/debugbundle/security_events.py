"""Encode private decisions for a trusted, non-blocking server queue."""

import hashlib
import hmac
import json
import re
import uuid
from datetime import datetime, timezone


def _valid(value: object) -> bool:
    return type(value) is str and re.fullmatch(r"[a-zA-Z0-9_.:-]{1,128}", value) is not None


class Security:
    def __init__(self, key: str | None = None, version: int | None = None, tenant: str | None = None) -> None:
        self._key = b""
        self._version = 0
        self._tenant = ""
        self._ready = False
        if key is None and version is None and tenant is None:
            self._ready = True
            return
        if (
            type(version) is int
            and 1 <= version <= 65535
            and type(tenant) is str
            and _valid(tenant)
            and type(key) is str
            and re.fullmatch("[0-9a-f]{64}", key)
        ):
            self._key = bytes.fromhex(key)
            self._version = version
            self._tenant = tenant
            self._ready = True

    def is_ready(self) -> bool:
        return self._ready

    def sign_in_failed(self, account_ref: str | None = None) -> str | None:
        return self._body("auth.sign_in_failed", "account", account_ref)

    def access_denied(self, actor_ref: str, action: str) -> str | None:
        return self._body("admin.action_denied", "actor", actor_ref, action)

    def framework_decision(self, action: str) -> str | None:
        if type(action) is not str or action not in (
            "sign_in_failed",
            "access_denied",
            "account_locked",
            "csrf_rejected",
        ):
            return None
        return self._body("framework.decision", "framework", None, action)

    def credential_revoked_use(self, credential_ref: str) -> str | None:
        return self._body("auth.revoked_credential_presented", "credential", credential_ref)

    def _body(self, name: str, purpose: str, ref: str | None, action: str | None = None) -> str | None:
        try:
            if not self._ready or (ref is None and purpose not in ("account", "framework")):
                return None
            if ref is not None and not self._key:
                return None
            event: dict[str, object] = {
                "schema_version": 1,
                "event_id": str(uuid.uuid4()),
                "name": name,
                "occurred_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            }
            if purpose == "framework":
                event["action"] = action
            if purpose == "actor":
                if type(action) is not str or action not in ("data_export", "role_change", "api_key_create"):
                    return None
                event["action"] = action
            if ref is not None:
                if not _valid(ref):
                    return None
                value = "\0".join(("debugbundle.security.v1", str(self._version), purpose, self._tenant, ref))
                event[purpose + "_ref"] = {
                    "key_version": self._version,
                    "digest": hmac.new(self._key, value.encode(), hashlib.sha256).hexdigest(),
                }
            return json.dumps({"events": [event]}, allow_nan=False)
        except Exception:
            return None
