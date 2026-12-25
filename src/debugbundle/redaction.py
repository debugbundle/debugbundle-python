from __future__ import annotations

import json
import math
import re
from collections.abc import Collection, Mapping, Sequence
from typing import Any
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

DEFAULT_REDACT_FIELDS = {
    "authorization",
    "cookie",
    "credit_card",
    "password",
    "secret",
    "ssn",
    "token",
}

REDACTED_VALUE = "[REDACTED]"
MANDATORY_FIELDS = DEFAULT_REDACT_FIELDS | {
    "proxy_authorization",
    "set_cookie",
    "api_key",
    "apikey",
    "x_api_key",
    "access_token",
    "refresh_token",
    "private_key",
    "reference_key",
    "client_secret",
    "bearer",
    "session_id",
    "passwd",
    "passphrase",
    "pwd",
    "credential",
    "credentials",
    "basic_auth",
    "jwt",
    "csrf",
    "xsrf",
    "signing_key",
    "encryption_key",
    "master_key",
    "ssh_key",
    "pem",
    "keystore",
    "keychain",
    "recovery_code",
    "backup_code",
    "card_number",
    "cvv",
    "cvc",
    "pin",
    "expiry",
    "phone",
    "telephone",
    "otp",
    "verification_code",
    "iban",
    "routing_number",
    "account_number",
    "bank_account",
    "passport",
    "drivers_license",
    "connection_string",
    "database_url",
    "dsn",
    "redis_url",
    "mongo_uri",
}
MAX_CUSTOM_FIELDS = 128
MAX_CUSTOM_FIELD_LENGTH = 64
_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
_ISO_TIMESTAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?(?:Z|[+-]\d{2}:\d{2})$")
_BENIGN_METADATA_SUFFIXES = frozenset(
    {
        "count",
        "length",
        "limit",
        "budget",
        "required",
        "verified",
        "enabled",
        "configured",
        "consent",
        "present",
        "at",
        "ms",
        "seconds",
        "ttl",
    }
)
_BENIGN_METADATA_PREFIXES = frozenset({"has", "is"})
_NON_PAYMENT_EXPIRY_PREFIXES = frozenset(
    {"cache", "ttl", "cert", "certificate", "trial", "subscription", "session", "lease", "lock", "dns"}
)
_SAFE_ENUM_VALUES_BY_SUFFIX: dict[str, frozenset[str]] = {
    "samesite": frozenset({"lax", "strict", "none"}),
    "type": frozenset({"bearer", "basic", "jwt", "opaque", "oauth", "oauth2", "api_key", "session", "cookie"}),
    "status": frozenset(
        {
            "allowed",
            "denied",
            "forbidden",
            "unauthorized",
            "authenticated",
            "anonymous",
            "unknown",
            "expired",
            "revoked",
            "valid",
            "invalid",
            "missing",
            "present",
            "active",
            "inactive",
        }
    ),
}
_HEADER = re.compile(r"\b(Authorization|Proxy-Authorization|Cookie|Set-Cookie)\s*:\s*[^\r\n]*", re.I)
_BEARER = re.compile(r"\b(Bearer|Basic)\s+[A-Za-z0-9._~+/-]{4,}={0,2}(?![A-Za-z0-9._~+/=-])", re.I)
_TOKEN = re.compile(
    r"\bdbundle_(?:proj|mem|sec|probe|agent|invite|org_invite|org_transfer|whsec|asec)_[A-Za-z0-9_-]+\b"
)
_HIGH_CONFIDENCE_TOKENS: tuple[re.Pattern[str], ...] = (
    # JWTs (header.payload.signature)
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
    # AWS access key IDs
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    # Stripe secret/restricted/webhook keys
    re.compile(r"\b(?:(?:sk|rk)_(?:live|test)_[0-9A-Za-z]{16,}|whsec_[0-9A-Za-z]{16,})\b"),
    # GitHub PATs & OAuth/App tokens
    re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{22,})\b"),
    # OpenAI & Anthropic API keys
    re.compile(r"\bsk-(?:proj-|ant-)[A-Za-z0-9_-]{20,}\b"),
    # Google / Gemini API keys
    re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),
    # Slack tokens
    re.compile(r"\bxox[bpears]-[0-9A-Za-z-]{10,}\b"),
    # SendGrid API keys
    re.compile(r"\bSG\.[A-Za-z0-9_-]{22}\.[A-Za-z0-9_-]{43}\b"),
    # Supabase service/personal tokens
    re.compile(r"\bsbp_[a-f0-9]{40}\b"),
    # Resend API keys
    re.compile(r"\bre_[A-Za-z0-9_]{20,}\b"),
    # npm & PyPI tokens
    re.compile(r"\b(?:npm_[A-Za-z0-9]{36}|pypi-[A-Za-z0-9_-]{20,})\b"),
)
_SSN = re.compile(r"(?<![A-Za-z0-9_-])(?!000|666|9\d{2})\d{3}-(?!00)\d{2}-(?!0000)\d{4}(?![A-Za-z0-9_-])")
_PEM = re.compile(
    r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |ENCRYPTED |PGP )?PRIVATE KEY(?: BLOCK)?-----[\s\S]*?"
    r"-----END (?:RSA |EC |DSA |OPENSSH |ENCRYPTED |PGP )?PRIVATE KEY(?: BLOCK)?-----",
    re.I,
)
_PEM_START = re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |ENCRYPTED |PGP )?PRIVATE KEY(?: BLOCK)?-----", re.I)
_CARD = re.compile(r"(?<![A-Za-z0-9_-])(?:\d[ -]?){12,18}\d(?![A-Za-z0-9_-])")
_URL = re.compile(
    r"\b(?:https?|postgres(?:ql)?|mysql|mariadb|mongodb(?:\+srv)?|rediss?|amqps?|s?ftp|wss?)://[^\s<>\"']+",
    re.I,
)
_PERCENT_ENCODED_ASSIGNMENT = re.compile(
    r"(?<![A-Za-z0-9_.-])([A-Za-z0-9_.-]{1,128})%3([adAD])((?:%[0-9A-Fa-f]{2}|[^\s&,;])+)"
)
_GENERIC_ASSIGNMENT = re.compile(
    r"(?<![A-Za-z0-9_.-])([A-Za-z0-9_.-]{1,128})"
    r"([\"']?\s*(?:=|:(?!//))\s*)"
    r"(\"(?:\\.|[^\"])*\"|'(?:\\.|[^'])*'|[^\s&,;]+)"
)
_ALREADY_REDACTED_TOKENS = frozenset({REDACTED_VALUE, f'"{REDACTED_VALUE}"', f"'{REDACTED_VALUE}'", "%5BREDACTED%5D"})
_STANDARD_KEY_CHARS = re.compile(r"^[A-Za-z0-9_.-]+$")
_SIMPLE_NUMBER = re.compile(r"^-?\d+(?:\.\d+)?$")
_HTTP_DEFAULT_PATH_SCHEMES = frozenset({"http", "https", "ws", "wss", "ftp"})


class UnsafeTelemetry(ValueError):
    """A fixed safe failure marker; never includes caller content."""


def ascii_lower(value: str) -> str:
    return value.translate(_ASCII_LOWER)


def coerce_config_fields(raw: object) -> tuple[object, ...]:
    """Snapshot caller field lists without splitting strings or swallowing invalid entries."""
    if raw is None:
        return ()
    if isinstance(raw, (list, tuple, set, frozenset)):
        return tuple(raw)
    return ("",) if isinstance(raw, str) else (raw,)


def exact_sensitive_key(key: str, exact_keys: set[str]) -> bool:
    """ASCII case-insensitive whole-key match with punctuation significant."""
    if not exact_keys:
        return False
    return ascii_lower(key.strip()) in exact_keys


def _coerce_field_list(fields: object) -> list[object]:
    if fields is None:
        return []
    if isinstance(fields, (list, tuple, set, frozenset)):
        return list(fields)
    raise UnsafeTelemetry("unsafe_input")


def _validate_custom_fields(
    additional_fields: object,
    exact_fields: object,
) -> tuple[list[str], list[str], set[str]]:
    extra_raw = _coerce_field_list(additional_fields)
    exact_raw = _coerce_field_list(exact_fields)
    if len(extra_raw) + len(exact_raw) > MAX_CUSTOM_FIELDS:
        raise UnsafeTelemetry("unsafe_input")
    extra_list: list[str] = []
    for field in extra_raw:
        if not isinstance(field, str) or len(field) > MAX_CUSTOM_FIELD_LENGTH or not field.strip():
            raise UnsafeTelemetry("unsafe_input")
        extra_list.append(field)
    exact_list: list[str] = []
    exact_lookup: set[str] = set()
    for field in exact_raw:
        if not isinstance(field, str) or len(field) > MAX_CUSTOM_FIELD_LENGTH or not field.strip():
            raise UnsafeTelemetry("unsafe_input")
        trimmed = field.strip()
        exact_list.append(trimmed)
        exact_lookup.add(ascii_lower(trimmed))
    return extra_list, exact_list, exact_lookup


def _split_key_segments(key: str) -> list[str]:
    separated = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", key.strip())
    normalized = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", separated).lower()
    return [segment for segment in re.split(r"[^a-z0-9]+", normalized) if segment]


def _sensitive_key(key: str, canonical: set[str]) -> bool:
    if not canonical:
        return False
    segments = _split_key_segments(key)
    for start in range(len(segments)):
        combined = ""
        for segment in segments[start:]:
            combined += segment
            if combined in canonical:
                return True
    return False


def _is_benign_sensitive_metadata_key(key: str, value: Any) -> bool:
    segments = _split_key_segments(key)
    if len(segments) < 2:
        return False
    first, last = segments[0], segments[-1]
    is_scalar_metadata = (
        isinstance(value, bool)
        or (isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value))
        or (isinstance(value, str) and bool(_ISO_TIMESTAMP.match(value)))
    )
    if is_scalar_metadata:
        if last in _BENIGN_METADATA_SUFFIXES or first in _BENIGN_METADATA_PREFIXES:
            return True
        if last == "expiry" and any(seg in _NON_PAYMENT_EXPIRY_PREFIXES for seg in segments[:-1]):
            return True
    if isinstance(value, str):
        allowed_enum = _SAFE_ENUM_VALUES_BY_SUFFIX.get(last)
        if allowed_enum is not None and value.strip().lower() in allowed_enum:
            return True
    return False


def _parse_simple_scalar(raw: str) -> Any:
    quoted = len(raw) >= 2 and ((raw[0] == '"' and raw[-1] == '"') or (raw[0] == "'" and raw[-1] == "'"))
    unquoted = raw[1:-1] if quoted else raw
    if unquoted == "true":
        return True
    if unquoted == "false":
        return False
    if _SIMPLE_NUMBER.match(unquoted):
        try:
            num = float(unquoted)
            if math.isfinite(num):
                return num
        except ValueError:
            pass
    return unquoted


def _luhn(candidate: str) -> bool:
    digits = re.sub(r"[^0-9]", "", candidate)
    if not 13 <= len(digits) <= 19 or len(set(digits)) == 1:
        return False
    total = 0
    for index, char in enumerate(reversed(digits)):
        digit = int(char)
        if index % 2:
            digit *= 2
            if digit > 9:
                digit -= 9
        total += digit
    return total % 10 == 0


def _scrub_webhook_path(hostname: str, path: str) -> str:
    host = hostname.lower()
    if host == "hooks.slack.com" and re.match(r"^/services/[^/]+", path, re.I):
        return f"/services/{REDACTED_VALUE}"
    if (host in ("discord.com", "discordapp.com") or host.endswith(".discord.com")) and re.match(
        r"^/api(?:/v\d+)?/webhooks/\d+/[^/]+", path, re.I
    ):
        return re.sub(r"^(/api(?:/v\d+)?/webhooks/\d+/)[^/]+", rf"\1{REDACTED_VALUE}", path, count=1, flags=re.I)
    return path


def _scrub_url(
    raw: str,
    broad_canonical: set[str],
    custom_canonical: set[str],
    extra_patterns: tuple[re.Pattern[str], ...],
    exact_patterns: tuple[re.Pattern[str], ...],
    exact_lookup: set[str],
) -> str:
    try:
        parsed = urlsplit(raw)
        if not parsed.scheme or not parsed.hostname:
            raise ValueError("invalid_url")
        _ = parsed.port  # Invalid ports make the entire URL unscannable.
        scheme = parsed.scheme.lower()
        host = parsed.netloc.rsplit("@", 1)[-1]
        has_userinfo = parsed.username is not None or parsed.password is not None or "@" in parsed.netloc
        authority = f"REDACTED@{host}" if has_userinfo else host
        path = _scrub_webhook_path(parsed.hostname, parsed.path)
        if not path and scheme in _HTTP_DEFAULT_PATH_SCHEMES:
            path = "/"
        query_items: list[tuple[str, str]] = []
        for key, value in parse_qsl(parsed.query, keep_blank_values=True):
            if len(key) > 128:
                continue
            if (
                _scrub_text(key, broad_canonical, custom_canonical, extra_patterns, exact_patterns, exact_lookup, False)
                != key
            ):
                continue
            explicit_custom = _sensitive_key(key, custom_canonical) or exact_sensitive_key(key, exact_lookup)
            sensitive = (
                explicit_custom
                or (
                    _sensitive_key(key, broad_canonical)
                    and not _is_benign_sensitive_metadata_key(key, _parse_simple_scalar(value))
                )
                or _scrub_text(
                    value, broad_canonical, custom_canonical, extra_patterns, exact_patterns, exact_lookup, False
                )
                != value
            )
            query_items.append((key, REDACTED_VALUE if sensitive else value))
        query = urlencode(query_items)
        return urlunsplit((scheme, authority, path, query, ""))
    except ValueError:
        return REDACTED_VALUE


def _scrub_text(
    value: str,
    broad_canonical: set[str],
    custom_canonical: set[str],
    extra_patterns: tuple[re.Pattern[str], ...],
    exact_patterns: tuple[re.Pattern[str], ...],
    exact_lookup: set[str],
    scan_urls: bool = True,
) -> str:
    if _PEM_START.search(value) and not _PEM.search(value):
        return REDACTED_VALUE

    def replace_percent_assignment(match: re.Match[str]) -> str:
        lhs, sep_hex, raw_val = match.group(1), match.group(2), match.group(3)
        explicit_custom = _sensitive_key(lhs, custom_canonical) or exact_sensitive_key(lhs, exact_lookup)
        if not explicit_custom and not _sensitive_key(lhs, broad_canonical):
            return match.group(0)
        sep = ":" if sep_hex.lower() == "a" else "="
        try:
            decoded_val = unquote(raw_val, errors="strict")
            if not explicit_custom and _is_benign_sensitive_metadata_key(lhs, _parse_simple_scalar(decoded_val)):
                return match.group(0)
        except UnicodeError:
            pass
        return f"{lhs}{sep}{REDACTED_VALUE}"

    result = _PERCENT_ENCODED_ASSIGNMENT.sub(replace_percent_assignment, value)

    if scan_urls:

        def replace_url(match: re.Match[str]) -> str:
            raw = match.group(0)
            suffix = re.search(r"[).,;]+$", raw)
            trailing = suffix.group(0) if suffix else ""
            return (
                _scrub_url(
                    raw[: len(raw) - len(trailing)] if trailing else raw,
                    broad_canonical,
                    custom_canonical,
                    extra_patterns,
                    exact_patterns,
                    exact_lookup,
                )
                + trailing
            )

        result = _URL.sub(replace_url, result)

    result = _PEM.sub(REDACTED_VALUE, result)
    result = _HEADER.sub(lambda match: f"{match.group(1)}: {REDACTED_VALUE}", result)
    result = _BEARER.sub(lambda match: f"{match.group(1)} {REDACTED_VALUE}", result)
    result = _TOKEN.sub(REDACTED_VALUE, result)
    for token_pattern in _HIGH_CONFIDENCE_TOKENS:
        result = token_pattern.sub(REDACTED_VALUE, result)
    result = _SSN.sub(REDACTED_VALUE, result)

    def replace_generic_assignment(match: re.Match[str]) -> str:
        lhs, sep, raw_val = match.group(1), match.group(2), match.group(3)
        if raw_val in _ALREADY_REDACTED_TOKENS:
            return match.group(0)
        explicit_custom = _sensitive_key(lhs, custom_canonical) or exact_sensitive_key(lhs, exact_lookup)
        if explicit_custom:
            return f"{lhs}{sep}{REDACTED_VALUE}"
        if _sensitive_key(lhs, broad_canonical) and not _is_benign_sensitive_metadata_key(
            lhs, _parse_simple_scalar(raw_val)
        ):
            return f"{lhs}{sep}{REDACTED_VALUE}"
        return match.group(0)

    result = _GENERIC_ASSIGNMENT.sub(replace_generic_assignment, result)
    for pattern in extra_patterns:
        result = pattern.sub(
            lambda match: match.group(0)
            if match.group(3) in _ALREADY_REDACTED_TOKENS
            else f"{match.group(1)}{match.group(2)}{REDACTED_VALUE}",
            result,
        )
    for pattern in exact_patterns:
        result = pattern.sub(
            lambda match: match.group(0)
            if match.group(3) in _ALREADY_REDACTED_TOKENS
            else f"{match.group(1)}{match.group(2)}{REDACTED_VALUE}",
            result,
        )
    result = _CARD.sub(lambda match: REDACTED_VALUE if _luhn(match.group(0)) else match.group(0), result)
    return result


def sanitize_telemetry(
    value: Any,
    additional_fields: Collection[object] | None = None,
    exact_fields: Collection[object] | None = None,
) -> Any:
    """Mandatory bounded telemetry policy. Failure withholds the input, never returns its original."""
    extra_list, exact_list, exact_lookup = _validate_custom_fields(additional_fields, exact_fields)
    state = {"nodes": 0, "bytes": 0}
    seen: set[int] = set()
    custom_canonical = {re.sub(r"[^a-z0-9]", "", field.lower()) for field in extra_list}
    custom_canonical.discard("")
    broad_fields = MANDATORY_FIELDS | set(extra_list)
    broad_canonical = {re.sub(r"[^a-z0-9]", "", field.lower()) for field in broad_fields}
    broad_canonical.discard("")
    extra_patterns = tuple(
        re.compile(r"\b(" + re.escape(field) + r")\b([\"']?\s*[:=]\s*)(\"[^\"]*\"|'[^']*'|[^\s&,;]+)", re.I)
        for field in extra_list
        if not _STANDARD_KEY_CHARS.match(field)
    )
    # Non-identifier boundaries keep custom exact keys with special chars (e.g. `a+b=secret`) redacted literally.
    exact_patterns = tuple(
        re.compile(
            r"(?<![A-Za-z0-9_-])("
            + re.escape(field)
            + r")(?![A-Za-z0-9_-])([\"']?\s*[:=]\s*)(\"[^\"]*\"|'[^']*'|[^\s&,;]+)",
            re.I | re.ASCII,
        )
        for field in exact_list
        if not _STANDARD_KEY_CHARS.match(field)
    )

    def visit(candidate: Any, depth: int, structured: bool) -> Any:
        state["nodes"] += 1
        if state["nodes"] > 4096:
            raise UnsafeTelemetry("budget_exceeded")
        if depth > 16:
            return REDACTED_VALUE
        if isinstance(candidate, str):
            if len(candidate) > 16 * 1024:
                return REDACTED_VALUE
            try:
                length = len(candidate.encode("utf-8"))
            except UnicodeError as error:
                raise UnsafeTelemetry("unsafe_input") from error
            if length > 16 * 1024:
                return REDACTED_VALUE
            state["bytes"] += length
            if state["bytes"] > 256 * 1024:
                raise UnsafeTelemetry("budget_exceeded")
            if structured and candidate.startswith(("{", "[")):
                try:
                    nested = json.loads(candidate)
                except (ValueError, TypeError):
                    nested = None
                if isinstance(nested, (dict, list)):
                    return json.dumps(
                        visit(nested, 0, False), separators=(",", ":"), ensure_ascii=False, allow_nan=False
                    )
            result = _scrub_text(
                candidate, broad_canonical, custom_canonical, extra_patterns, exact_patterns, exact_lookup
            )
            if candidate.startswith(("{", "[")) and result == candidate and re.search(
                r"(?:password|token|secret|authorization|cookie|api_key|apikey)[\"']?\s*[:=]", candidate, re.I
            ):
                return REDACTED_VALUE
            return result
        if candidate is None or isinstance(candidate, (bool, int)):
            return candidate
        if isinstance(candidate, float):
            return candidate if math.isfinite(candidate) else None
        identity = id(candidate)
        if identity in seen:
            return "[Circular]"
        seen.add(identity)
        try:
            if isinstance(candidate, (list, tuple)):
                if len(candidate) > 256:
                    return REDACTED_VALUE
                return [visit(item, depth + 1, structured) for item in candidate]
            if isinstance(candidate, Mapping):
                if len(candidate) > 256:
                    return REDACTED_VALUE
                output: dict[str, Any] = {}
                for key, nested in candidate.items():
                    if not isinstance(key, str):
                        raise UnsafeTelemetry("unsafe_input")
                    if len(key) > 128:
                        continue
                    state["bytes"] += len(key.encode("utf-8"))
                    if state["bytes"] > 256 * 1024:
                        raise UnsafeTelemetry("budget_exceeded")
                    if (
                        _scrub_text(
                            key, broad_canonical, custom_canonical, extra_patterns, exact_patterns, exact_lookup
                        )
                        != key
                    ):
                        continue
                    explicit_custom = _sensitive_key(key, custom_canonical) or exact_sensitive_key(key, exact_lookup)
                    is_default_sensitive = (
                        not explicit_custom
                        and _sensitive_key(key, broad_canonical)
                        and not _is_benign_sensitive_metadata_key(key, nested)
                    )
                    output[key] = (
                        REDACTED_VALUE
                        if explicit_custom or is_default_sensitive
                        else visit(nested, depth + 1, structured)
                    )
                return output
            raise UnsafeTelemetry("unsafe_input")
        finally:
            seen.remove(identity)

    try:
        sanitized = visit(value, 0, True)
        encoded = json.dumps(sanitized, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")
        if len(encoded) > 256 * 1024:
            raise UnsafeTelemetry("budget_exceeded")
        return sanitized
    except UnsafeTelemetry:
        raise
    except (TypeError, ValueError, UnicodeError, RuntimeError, OverflowError) as error:
        raise UnsafeTelemetry("unsafe_input") from error


def has_safe_event_identity(
    event: Mapping[str, Any],
    extra: Collection[object] | None = None,
    exact: Collection[object] | None = None,
) -> bool:
    try:
        _validate_custom_fields(extra, exact)
    except UnsafeTelemetry:
        return False
    correlation = event.get("correlation") or {}
    if not isinstance(correlation, dict) or len(correlation) > 8:
        return False
    values = [event.get(key) for key in ("schema_version", "sdk_name", "sdk_version")]
    values.extend(correlation.values())
    try:
        return all(
            value is None or (isinstance(value, str) and sanitize_telemetry(value, extra, exact) == value)
            for value in values
        )
    except UnsafeTelemetry:
        return False


def redact_value(
    value: Any,
    redact_fields: set[str],
    exact_fields: Collection[object] | None = None,
) -> Any:
    exact_lookup = (
        {ascii_lower(field.strip()) for field in exact_fields if isinstance(field, str) and field.strip()}
        if exact_fields
        else set()
    )

    def walk(candidate: Any) -> Any:
        if isinstance(candidate, Mapping):
            return {
                key: REDACTED_VALUE
                if isinstance(key, str) and (key.lower() in redact_fields or exact_sensitive_key(key, exact_lookup))
                else walk(nested_value)
                for key, nested_value in candidate.items()
            }
        if isinstance(candidate, Sequence) and not isinstance(candidate, (str, bytes, bytearray)):
            return [walk(item) for item in candidate]
        return candidate

    return walk(value)
