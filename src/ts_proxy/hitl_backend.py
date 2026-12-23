"""Universal HITL approval contract and pluggable backends.

The request/response shapes, canonical JSON signing, and locked-field policy
mirror the shared universal HITL contract so ts-proxy can switch between the
legacy loopback review UI (plus TUI fallback) and an external approval service
without changing its call site.

Environment:
    HITL_BACKEND=local-web|external  (default: local-web)
    HITL_URL                         (external service base URL)
    HITL_TOKEN                       (external service bearer token)
    HITL_SIGNING_SECRET              (HMAC-SHA256 response verification)
    HITL_TIMEOUT                     (approval wait in seconds, default: 600)
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any, Protocol, runtime_checkable

DEFAULT_TIMEOUT_SEC = 600.0
ALLOWED_STATUS = ("approved", "rejected", "adjusted")
ALLOWED_REVIEW_MODES = ("card", "diff", "text")
ALLOWED_RISK_LEVELS = ("low", "medium", "high", "critical")
SERVICE_NAME = "ts-proxy"
# Payload fields that identify the target resource: locked across the HITL
# boundary so a reviewer cannot redirect a pre-validated action.
IDENTITY_FIELDS: tuple[str, ...] = ("device_id", "user_id", "id")


class HITLStatus(str, Enum):
    """Legacy UI/TUI status enum mapped onto canonical contract statuses."""

    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    ADJUSTED = "ADJUSTED"

    @property
    def canonical(self) -> str:
        return self.value.lower()

    @classmethod
    def from_canonical(cls, value: str) -> HITLStatus:
        return cls(canonical_status(value).upper())


class ApprovalError(RuntimeError):
    """Raised when an approval cannot be completed or is invalid."""


class LockedFieldError(ApprovalError):
    """Raised when an edited payload modifies a locked field."""


def canonical_status(value: Any) -> str:
    """Normalise APPROVED|REJECTED|ADJUSTED (or canonical lowercase) to canonical."""
    if isinstance(value, HITLStatus):
        return value.canonical
    if not isinstance(value, str):
        raise ApprovalError(f"invalid HITL status: {value!r}")
    normalised = value.strip().lower()
    if normalised not in ALLOWED_STATUS:
        raise ApprovalError(f"invalid HITL status: {value!r}")
    return normalised


def legacy_status(value: Any) -> HITLStatus:
    """Map a canonical (or legacy) status onto the legacy status enum."""
    return HITLStatus(canonical_status(value).upper())


def canonical_json(value: Any) -> str:
    """Serialize a value deterministically for signing and equality checks."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _get_path(data: Any, path: str) -> Any:
    """Resolve a dot-separated field path inside nested dicts."""
    cur: Any = data
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


@dataclass
class ApprovalRequest:
    """Canonical HITL approval request."""

    service: str = SERVICE_NAME
    action: str = ""
    payload: dict[str, Any] = field(default_factory=dict)
    original_payload: dict[str, Any] = field(default_factory=dict)
    actor: str = ""
    rationale: str = ""
    display_context: dict[str, Any] = field(default_factory=dict)
    locked_fields: list[str] = field(default_factory=list)
    review_mode: str = "card"
    risk_level: str = "medium"
    expires_at: float = 0.0
    created_at: float = 0.0
    callback_url: str | None = None
    request_id: str = ""

    def __post_init__(self) -> None:
        now = time.time()
        if not self.created_at:
            self.created_at = now
        if not self.expires_at:
            self.expires_at = now + DEFAULT_TIMEOUT_SEC
        if not self.request_id:
            self.request_id = uuid.uuid4().hex
        if not self.original_payload:
            self.original_payload = json.loads(canonical_json(self.payload))
        if self.review_mode not in ALLOWED_REVIEW_MODES:
            raise ApprovalError(f"invalid review_mode: {self.review_mode}")
        if self.risk_level not in ALLOWED_RISK_LEVELS:
            raise ApprovalError(f"invalid risk_level: {self.risk_level}")

    def to_dict(self) -> dict[str, Any]:
        """Serialize to the canonical request envelope."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ApprovalRequest:
        """Build a request from the canonical envelope."""
        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})

    def validate(self) -> None:
        """Reject malformed or expired requests before submitting them."""
        if not self.request_id or len(self.request_id) < 8:
            raise ApprovalError("invalid request_id")
        if not self.service or not self.action:
            raise ApprovalError("service and action are required")
        if self.expires_at <= time.time():
            raise ApprovalError("request expired")


@dataclass
class ApprovalResponse:
    """Canonical HITL approval response."""

    request_id: str = ""
    status: str = "rejected"
    payload: Any = field(default_factory=dict)
    comment: str = ""
    edited: bool = False
    reviewer: str = ""
    signature: str = ""
    nonce: str = ""
    timestamp: float = 0.0

    def __post_init__(self) -> None:
        self.status = canonical_status(self.status)
        if not self.timestamp:
            self.timestamp = time.time()
        if not self.nonce:
            self.nonce = uuid.uuid4().hex

    def to_dict(self) -> dict[str, Any]:
        """Serialize to the canonical response envelope."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ApprovalResponse:
        """Build a response from the canonical envelope."""
        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})


def signing_payload(response: ApprovalResponse) -> dict[str, Any]:
    """Return the exact subset of response fields covered by the HMAC."""
    return {
        "request_id": response.request_id,
        "status": response.status,
        "payload": response.payload,
        "comment": response.comment,
        "edited": response.edited,
        "reviewer": response.reviewer,
        "nonce": response.nonce,
        "timestamp": response.timestamp,
    }


def sign_response(response: ApprovalResponse, secret: str) -> str:
    """Compute and attach the HMAC-SHA256 signature of a response."""
    if not secret:
        raise ApprovalError("HITL_SIGNING_SECRET is required")
    digest = hmac.new(
        secret.encode("utf-8"),
        canonical_json(signing_payload(response)).encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    response.signature = digest
    return digest


def verify_response(response: ApprovalResponse, secret: str) -> bool:
    """Constant-time verification of a signed response."""
    if not secret or not response.signature:
        return False
    expected = hmac.new(
        secret.encode("utf-8"),
        canonical_json(signing_payload(response)).encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(expected, response.signature)


def validate_edited_payload(
    original: dict[str, Any], edited: Any, locked_fields: list[str] | tuple[str, ...]
) -> None:
    """Reject any reviewer edit that changes a locked field (dot paths allowed)."""
    for path in locked_fields:
        if canonical_json(_get_path(original, path)) != canonical_json(_get_path(edited, path)):
            raise LockedFieldError(f"locked field modified: {path}")


@runtime_checkable
class HitlProvider(Protocol):
    """Backend interface for blocking human approval."""

    def request_approval(self, request: ApprovalRequest) -> ApprovalResponse: ...


class ExternalBackend:
    """Talks to an external approval service: POST /approvals, poll GET /approvals/{id}."""

    def __init__(
        self,
        url: str,
        token: str,
        secret: str,
        timeout: float = DEFAULT_TIMEOUT_SEC,
        poll_interval: float = 0.5,
    ) -> None:
        if not url or not token or not secret:
            raise ApprovalError(
                "HITL_URL, HITL_TOKEN and HITL_SIGNING_SECRET are required for external backend"
            )
        self.url = url.rstrip("/")
        self.token = token
        self.secret = secret
        self.timeout = timeout
        self.poll_interval = poll_interval

    def _request(
        self, method: str, path: str, body: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        data = canonical_json(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            self.url + path,
            data=data,
            method=method,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=min(5.0, max(0.05, self.timeout))) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raise ApprovalError(f"hitl-core HTTP {exc.code}: {path}") from exc
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            raise ApprovalError(f"hitl-core unreachable: {path}: {exc}") from exc

    def request_approval(self, request: ApprovalRequest) -> ApprovalResponse:
        """Create the approval request and poll until a signed decision arrives."""
        request.validate()
        self._request("POST", "/approvals", request.to_dict())
        deadline = min(time.time() + self.timeout, request.expires_at)
        while time.time() < deadline:
            data = self._request("GET", f"/approvals/{request.request_id}")
            nested = data.get("response")
            raw: dict[str, Any] = nested if isinstance(nested, dict) else data
            status = raw.get("status", data.get("status"))
            if isinstance(status, str) and status.strip().lower() in ALLOWED_STATUS:
                if raw.get("request_id") not in (None, request.request_id):
                    raise ApprovalError("invalid HITL response request_id")
                fields = dict(raw)
                fields["request_id"] = request.request_id
                response = ApprovalResponse.from_dict(fields)
                if not verify_response(response, self.secret):
                    raise ApprovalError("invalid HITL signature")
                validate_edited_payload(
                    request.original_payload, response.payload, request.locked_fields
                )
                return response
            time.sleep(self.poll_interval)
        raise ApprovalError("approval timed out")


class LocalWebBackend:
    """Wrap the unchanged loopback HTTPServer review UI and TUI fallback."""

    def __init__(
        self,
        timeout: float = DEFAULT_TIMEOUT_SEC,
        signing_secret: str = "",
    ) -> None:
        self.timeout = timeout
        self.signing_secret = signing_secret

    def request_approval(self, request: ApprovalRequest) -> ApprovalResponse:
        """Serve the local review page and convert its decision to the contract."""
        from .hitl import _serve_local_review

        request.validate()
        legacy = _serve_local_review(request, self.timeout)
        payload = legacy.payload
        if payload is None:
            payload = request.original_payload
        elif not isinstance(payload, dict):
            payload = {"value": payload}
        response = ApprovalResponse(
            request_id=request.request_id,
            status=canonical_status(legacy.status),
            payload=payload,
            comment=legacy.comment,
            edited=legacy.edited,
            reviewer=legacy.reviewer or "local-web",
        )
        if self.signing_secret:
            sign_response(response, self.signing_secret)
        validate_edited_payload(request.original_payload, response.payload, request.locked_fields)
        return response


def build_request(
    action: str,
    payload: Any,
    *,
    locked_fields: tuple[str, ...] | list[str] = (),
    identity_fields: tuple[str, ...] | list[str] = (),
    actor: str = "",
    rationale: str = "",
    original_payload: Any = None,
    is_text: bool = False,
    review_mode: str = "card",
    risk_level: str = "medium",
    display_context: dict[str, Any] | None = None,
    timeout: float = DEFAULT_TIMEOUT_SEC,
) -> ApprovalRequest:
    """Build a canonical ApprovalRequest for one proxy action."""
    now = time.time()
    canonical_payload = (
        json.loads(canonical_json(payload)) if isinstance(payload, dict) else {"value": payload}
    )
    if original_payload is None:
        canonical_original = json.loads(canonical_json(canonical_payload))
    elif isinstance(original_payload, dict):
        canonical_original = json.loads(canonical_json(original_payload))
    else:
        canonical_original = {"value": original_payload}

    context: dict[str, Any] = {
        "func_name": action,
        "is_text": is_text,
        "raw_payload": payload,
        "raw_original_payload": original_payload,
    }
    if display_context:
        context.update(display_context)

    # Preflighted identity fields present in the payload are locked alongside
    # explicit locked_fields (which may also contain dot paths).
    locked = list(
        dict.fromkeys(
            [*locked_fields, *(name for name in identity_fields if name in canonical_payload)]
        )
    )
    return ApprovalRequest(
        service=SERVICE_NAME,
        action=action,
        payload=canonical_payload,
        original_payload=canonical_original,
        actor=actor,
        rationale=rationale,
        display_context=context,
        locked_fields=locked,
        review_mode=review_mode,
        risk_level=risk_level,
        expires_at=now + max(0.0, float(timeout)),
        created_at=now,
        callback_url=None,
    )


def provider_from_env(timeout: float | None = None) -> HitlProvider:
    """Select the HITL backend from configuration (`HITL_BACKEND`)."""
    from .config import hitl_config

    cfg = hitl_config()
    effective_timeout = cfg.timeout if timeout is None else timeout
    if cfg.backend == "external":
        return ExternalBackend(
            url=cfg.url,
            token=cfg.token,
            secret=cfg.signing_secret,
            timeout=effective_timeout,
        )
    if cfg.backend == "local-web":
        return LocalWebBackend(timeout=effective_timeout, signing_secret=cfg.signing_secret)
    raise ApprovalError(f"unknown HITL_BACKEND: {cfg.backend}")


def rejection_response(request_id: str, reason: str) -> ApprovalResponse:
    """Build a fail-closed rejected response when a provider fails or times out."""
    return ApprovalResponse(
        request_id=request_id,
        status="rejected",
        payload=None,
        comment=reason,
        edited=False,
        reviewer="system",
    )
