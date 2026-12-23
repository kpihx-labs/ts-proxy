"""Universal HITL contract: both backends, status mapping, HMAC tampering,
locked/identity fields, timeouts and fail-closed integration."""

from __future__ import annotations

import io
import json
import threading
import time
import urllib.request
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Self
from unittest.mock import MagicMock, patch

import pytest
from pydantic import ValidationError

from ts_proxy import config, hitl
from ts_proxy.api import TailscaleClient
from ts_proxy.exceptions import SecureProxyError
from ts_proxy.hitl_backend import (
    ALLOWED_STATUS,
    DEFAULT_TIMEOUT_SEC,
    IDENTITY_FIELDS,
    ApprovalError,
    ApprovalRequest,
    ApprovalResponse,
    ExternalBackend,
    HitlProvider,
    HITLStatus,
    LocalWebBackend,
    LockedFieldError,
    build_request,
    canonical_json,
    canonical_status,
    legacy_status,
    provider_from_env,
    rejection_response,
    sign_response,
    validate_edited_payload,
    verify_response,
)

SECRET = "test-signing-secret"
TOKEN = "test-bearer-token"

REQUEST_KEYS = {
    "request_id",
    "service",
    "action",
    "actor",
    "rationale",
    "payload",
    "original_payload",
    "display_context",
    "locked_fields",
    "review_mode",
    "risk_level",
    "expires_at",
    "created_at",
    "callback_url",
}
RESPONSE_KEYS = {
    "request_id",
    "status",
    "payload",
    "comment",
    "edited",
    "reviewer",
    "signature",
    "nonce",
    "timestamp",
}


@pytest.fixture(autouse=True)
def clean_hitl_env(monkeypatch):
    """Keep HITL_* env vars isolated from the host for every test."""
    for key in (
        "HITL_BACKEND",
        "HITL_URL",
        "HITL_TOKEN",
        "HITL_SIGNING_SECRET",
        "HITL_TIMEOUT",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(hitl.webbrowser, "open", lambda url: None)


# Captured at import time, before conftest's autouse fixture patches hitl.request_approval.
_REAL_REQUEST_APPROVAL = hitl.request_approval


@pytest.fixture
def unmock_hitl(monkeypatch, mock_hitl_approval):
    """Bypass the global autouse HITL mock for integration tests."""
    monkeypatch.setattr(hitl, "request_approval", _REAL_REQUEST_APPROVAL)


def _signed_response(request: ApprovalRequest, **overrides: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "request_id": request.request_id,
        "status": "approved",
        "payload": dict(request.original_payload),
        "comment": "looks good",
        "edited": False,
        "reviewer": "reviewer-1",
    }
    fields.update(overrides)
    response = ApprovalResponse(**fields)
    sign_response(response, SECRET)
    return response.to_dict()


class _FakeHitlCore:
    """Local HTTP stand-in for hitl-core serving POST /approvals and GET polls."""

    def __init__(
        self,
        script: list[Callable[[dict[str, Any]], dict[str, Any]]] | None = None,
        *,
        secret: str = SECRET,
        token: str = TOKEN,
    ) -> None:
        self.script = list(script or [])
        self.secret = secret
        self.token = token
        self.posted: list[dict[str, Any]] = []
        self.auth_headers: list[str | None] = []
        self.get_calls = 0
        core = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def _json(self, status: int, body: dict[str, Any]) -> None:
                raw = json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self) -> None:
                core.auth_headers.append(self.headers.get("Authorization"))
                if self.headers.get("Authorization") != f"Bearer {core.token}":
                    self._json(401, {"error": "unauthorized"})
                    return
                length = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                if self.path != "/approvals":
                    self._json(404, {"error": "not found"})
                    return
                core.posted.append(body)
                self._json(201, {"request_id": body["request_id"], "status": "pending"})

            def do_GET(self) -> None:
                core.auth_headers.append(self.headers.get("Authorization"))
                if self.headers.get("Authorization") != f"Bearer {core.token}":
                    self._json(401, {"error": "unauthorized"})
                    return
                core.get_calls += 1
                if not self.path.startswith("/approvals/"):
                    self._json(404, {"error": "not found"})
                    return
                if core.script:
                    step = core.script.pop(0)
                    self._json(200, step(core.posted[-1] if core.posted else {}))
                else:
                    self._json(200, {"status": "pending"})

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{int(self.server.server_address[1])}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


def _make_request(**overrides: Any) -> ApprovalRequest:
    payload = {
        "device_id": "node-123",
        "tags": ["tag:server"],
        "meta": {"owner": "ops"},
    }
    data: dict[str, Any] = {
        "service": "ts-proxy",
        "action": "update-device",
        "actor": "agent-1",
        "rationale": "Apply server tags",
        "payload": payload,
        "locked_fields": ["device_id", "meta.owner"],
        "review_mode": "diff",
        "risk_level": "high",
    }
    data.update(overrides)
    return ApprovalRequest(**data)


# ── Contract shape, status mapping, signing and locked fields ─────────────────


def test_status_enum_maps_legacy_to_canonical():
    assert [s.value for s in HITLStatus] == ["APPROVED", "REJECTED", "ADJUSTED"]
    assert [s.canonical for s in HITLStatus] == list(ALLOWED_STATUS)
    assert canonical_status("APPROVED") == "approved"
    assert canonical_status("Rejected") == "rejected"
    assert canonical_status("adjusted") == "adjusted"
    assert HITLStatus.from_canonical("APPROVED") is HITLStatus.APPROVED
    assert legacy_status("adjusted") is HITLStatus.ADJUSTED
    with pytest.raises(ApprovalError, match="invalid HITL status"):
        canonical_status("PENDING")
    assert ApprovalResponse(status="APPROVED").status == "approved"
    with pytest.raises(ApprovalError, match="invalid HITL status"):
        ApprovalResponse(status="PENDING")


def test_contract_request_and_response_fields():
    request = _make_request()
    data = request.to_dict()
    assert REQUEST_KEYS <= set(data)
    assert ApprovalRequest.from_dict(data).to_dict() == data
    assert data["original_payload"] == data["payload"]
    assert data["original_payload"] is not data["payload"]
    request.validate()

    response = ApprovalResponse(request_id=request.request_id, status="adjusted", payload={})
    assert RESPONSE_KEYS == set(response.to_dict())
    assert ApprovalResponse.from_dict(response.to_dict()).to_dict() == response.to_dict()
    assert response.status in ALLOWED_STATUS
    assert canonical_json({"b": 1, "a": 2}) == '{"a":2,"b":1}'

    rejected = rejection_response("req-12345678", "approval timed out")
    assert rejected.status == "rejected"
    assert "timed out" in rejected.comment


def test_hmac_sign_and_verify_tamper():
    response = ApprovalResponse(
        request_id="req-12345678", status="adjusted", payload={"tags": ["tag:prod"]}
    )
    sign_response(response, SECRET)
    assert verify_response(response, SECRET)
    assert not verify_response(response, "wrong-secret")

    for field in ("comment", "status", "payload", "reviewer", "nonce"):
        original = getattr(response, field)
        setattr(response, field, "tampered")
        assert not verify_response(response, SECRET), field
        setattr(response, field, original)
    assert verify_response(response, SECRET)

    with pytest.raises(ApprovalError, match="HITL_SIGNING_SECRET"):
        sign_response(response, "")


def test_locked_fields_top_level_and_dotted():
    original = {"device_id": "node-1", "meta": {"owner": "ops"}, "tags": []}
    validate_edited_payload(
        original, {**original, "tags": ["tag:prod"]}, ["device_id", "meta.owner"]
    )
    with pytest.raises(LockedFieldError, match="locked field modified: device_id"):
        validate_edited_payload(original, {**original, "device_id": "node-2"}, ["device_id"])
    with pytest.raises(LockedFieldError, match="meta.owner"):
        validate_edited_payload(
            original, {"device_id": "node-1", "meta": {"owner": "other"}}, ["meta.owner"]
        )


def test_build_request_locks_identity_fields_and_preserves_text():
    req = build_request(
        "update-device",
        {"device_id": "node-1", "tags": ["tag:prod"]},
        identity_fields=IDENTITY_FIELDS,
        rationale="Server tags",
        timeout=12,
    )
    assert req.service == "ts-proxy"
    assert req.action == "update-device"
    assert req.locked_fields == ["device_id"]
    assert req.rationale == "Server tags"
    assert req.expires_at > req.created_at
    assert req.expires_at - req.created_at <= 12.1

    text_req = build_request(
        "config-edit",
        "hitl:\n  port: 1143\n",
        is_text=True,
        original_payload="old",
    )
    assert text_req.payload == {"value": "hitl:\n  port: 1143\n"}
    assert text_req.original_payload == {"value": "old"}
    assert text_req.display_context["is_text"] is True
    assert text_req.display_context["raw_payload"] == "hitl:\n  port: 1143\n"


def test_hitl_config_defaults_and_env(monkeypatch):
    cfg = config.hitl_config()
    assert cfg.backend == "local-web"
    assert cfg.timeout == DEFAULT_TIMEOUT_SEC == 600.0
    assert isinstance(provider_from_env(), LocalWebBackend)

    monkeypatch.setenv("HITL_BACKEND", "external")
    monkeypatch.setenv("HITL_URL", "http://approval.example")
    monkeypatch.setenv("HITL_TOKEN", TOKEN)
    monkeypatch.setenv("HITL_SIGNING_SECRET", SECRET)
    monkeypatch.setenv("HITL_TIMEOUT", "12.5")
    assert config.hitl_config() == config.HitlConfig(
        backend="external",
        url="http://approval.example",
        token=TOKEN,
        signing_secret=SECRET,
        timeout=12.5,
    )
    assert isinstance(provider_from_env(), ExternalBackend)

    monkeypatch.setenv("HITL_BACKEND", "bogus")
    with pytest.raises(SecureProxyError, match="Unknown HITL_BACKEND"):
        config.hitl_config()
    with pytest.raises(SecureProxyError, match="Unknown HITL_BACKEND"):
        provider_from_env()


# ── ExternalBackend ───────────────────────────────────────────────────────────


def test_external_backend_requires_config():
    with pytest.raises(ApprovalError, match="HITL_URL"):
        ExternalBackend("", "", "")
    with pytest.raises(ApprovalError, match="HITL_TOKEN"):
        ExternalBackend("http://approval.example", "", SECRET)
    with pytest.raises(ApprovalError, match="HITL_SIGNING_SECRET"):
        ExternalBackend("http://approval.example", TOKEN, "")


def test_external_backend_round_trip():
    req = _make_request()
    edited = {**req.payload, "tags": ["tag:prod"]}
    with _FakeHitlCore(
        script=[
            lambda _: {"status": "pending"},
            lambda posted: {
                "status": "adjusted",
                "response": _signed_response(
                    ApprovalRequest.from_dict(posted),
                    status="adjusted",
                    payload=edited,
                    edited=True,
                    comment="tightened tags",
                ),
            },
        ]
    ) as core:
        backend = ExternalBackend(core.url, TOKEN, SECRET, timeout=2, poll_interval=0.01)
        assert isinstance(backend, HitlProvider)
        result = backend.request_approval(req)

    assert result.status == "adjusted"
    assert result.payload == edited
    assert result.edited is True
    assert result.comment == "tightened tags"
    assert verify_response(result, SECRET)
    assert len(core.posted) == 1
    assert REQUEST_KEYS <= set(core.posted[0])
    assert core.posted[0]["service"] == "ts-proxy"
    assert core.posted[0]["action"] == "update-device"
    assert core.posted[0]["locked_fields"] == ["device_id", "meta.owner"]
    assert core.auth_headers and all(h == f"Bearer {TOKEN}" for h in core.auth_headers)
    assert core.get_calls == 2


def test_external_backend_tampered_signature():
    req = _make_request()
    with _FakeHitlCore(
        script=[
            lambda posted: {
                "status": "approved",
                "response": {
                    **_signed_response(ApprovalRequest.from_dict(posted)),
                    "comment": "tampered after signing",
                },
            }
        ]
    ) as core:
        backend = ExternalBackend(core.url, TOKEN, SECRET, timeout=2, poll_interval=0.01)
        with pytest.raises(ApprovalError, match="invalid HITL signature"):
            backend.request_approval(req)


def test_external_backend_locked_field_enforced():
    req = _make_request()
    with _FakeHitlCore(
        script=[
            lambda posted: {
                "status": "adjusted",
                "response": _signed_response(
                    ApprovalRequest.from_dict(posted),
                    status="adjusted",
                    payload={**req.payload, "device_id": "node-999"},
                    edited=True,
                ),
            }
        ]
    ) as core:
        backend = ExternalBackend(core.url, TOKEN, SECRET, timeout=2, poll_interval=0.01)
        with pytest.raises(LockedFieldError, match="locked field modified: device_id"):
            backend.request_approval(req)


def test_external_backend_timeout():
    req = _make_request()
    with _FakeHitlCore() as core:  # always pending
        backend = ExternalBackend(core.url, TOKEN, SECRET, timeout=0.12, poll_interval=0.02)
        with pytest.raises(ApprovalError, match="approval timed out"):
            backend.request_approval(req)
    assert core.get_calls >= 2


def test_external_backend_http_and_request_id_errors():
    req = _make_request()
    with _FakeHitlCore() as core:
        backend = ExternalBackend(core.url, "wrong-token", SECRET, timeout=0.2, poll_interval=0.01)
        with pytest.raises(ApprovalError, match="hitl-core HTTP 401"):
            backend.request_approval(req)

    with _FakeHitlCore(
        script=[
            lambda posted: {
                "status": "approved",
                "response": _signed_response(
                    ApprovalRequest.from_dict(posted),
                    request_id="some-other-request",
                ),
            }
        ]
    ) as core:
        backend = ExternalBackend(core.url, TOKEN, SECRET, timeout=1, poll_interval=0.01)
        with pytest.raises(ApprovalError, match="invalid HITL response request_id"):
            backend.request_approval(req)


# ── LocalWebBackend (unchanged loopback HTTPServer + TUI fallback) ─────────────


def _local_review_url(monkeypatch, box: dict) -> None:
    def fake_print(*args, **kwargs):
        for arg in args:
            if isinstance(arg, str) and "http://127.0.0.1" in arg:
                box["url"] = arg.strip().split(" ")[-1]

    monkeypatch.setattr(hitl, "print", fake_print, raising=False)


def _submit_local(url: str, body: dict[str, Any]) -> None:
    port = url.split(":")[2].split("/")[0]
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/submit",
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    urllib.request.urlopen(req, timeout=2).read()


def _capture_error(backend: LocalWebBackend, request: ApprovalRequest) -> ApprovalError:
    try:
        backend.request_approval(request)
    except ApprovalError as exc:
        return exc
    raise AssertionError("expected an ApprovalError")


def test_local_web_backend_round_trip(monkeypatch):
    box: dict = {}
    _local_review_url(monkeypatch, box)
    req = build_request(
        "update-device",
        {"device_id": "node-1", "tags": []},
        identity_fields=("device_id",),
        rationale="Add tags",
        timeout=3,
    )
    backend = LocalWebBackend(timeout=3, signing_secret=SECRET)
    worker = threading.Thread(target=lambda: box.setdefault("done", backend.request_approval(req)))
    worker.start()
    deadline = time.monotonic() + 5
    while "url" not in box and time.monotonic() < deadline:
        time.sleep(0.01)
    assert "url" in box
    assert urllib.request.urlopen(box["url"], timeout=2).status == 200

    edited = {"device_id": "node-1", "tags": ["tag:prod"]}
    _submit_local(
        box["url"],
        {
            "id": req.request_id,
            "status": "ADJUSTED",
            "payload": edited,
            "comment": "ok",
            "edited": True,
        },
    )
    worker.join(timeout=5)
    result = box["done"]
    assert isinstance(result, ApprovalResponse)
    assert result.status == "adjusted"
    assert result.payload == edited
    assert result.edited is True
    assert result.reviewer == "local-web"
    assert verify_response(result, SECRET)


def test_local_web_backend_locked_field_enforced(monkeypatch):
    box: dict = {}
    _local_review_url(monkeypatch, box)
    req = build_request(
        "authorize-device",
        {"device_id": "node-1"},
        identity_fields=("device_id",),
        timeout=3,
    )
    backend = LocalWebBackend(timeout=3)
    worker = threading.Thread(target=lambda: box.update({"error": _capture_error(backend, req)}))
    worker.start()
    deadline = time.monotonic() + 5
    while "url" not in box and time.monotonic() < deadline:
        time.sleep(0.01)
    assert "url" in box
    _submit_local(
        box["url"],
        {
            "id": req.request_id,
            "status": "approved",
            "payload": {"device_id": "node-999"},
        },
    )
    worker.join(timeout=5)
    assert isinstance(box["error"], LockedFieldError)


def test_local_web_backend_timeout_fails_closed(monkeypatch):
    box: dict = {}
    _local_review_url(monkeypatch, box)
    req = build_request("authorize-device", {"device_id": "node-1"}, timeout=0.05)
    result = LocalWebBackend(timeout=0.05).request_approval(req)
    assert isinstance(result, ApprovalResponse)
    assert result.status == "rejected"
    assert "timeout" in result.comment.lower()


def test_local_web_invalid_status_rejected(monkeypatch):
    handler = MagicMock()
    handler.path = "/submit"
    post_data = json.dumps({"id": "123", "status": "BOGUS"})
    handler.headers = {"Content-Length": str(len(post_data))}
    handler.rfile = io.BytesIO(post_data.encode())
    hitl.HITLServer.active_requests = {"123": {}}
    handler.active_requests = hitl.HITLServer.active_requests
    hitl.HITLServer.do_POST(handler)
    handler.send_error.assert_called_with(400, "Invalid HITL status.")


# ── request_approval integration (env selection + fail closed) ────────────────


@pytest.mark.asyncio
async def test_request_approval_defaults_to_local_web_and_fails_closed(unmock_hitl, monkeypatch):
    assert isinstance(provider_from_env(), LocalWebBackend)
    monkeypatch.setenv("HITL_TIMEOUT", "0.05")
    response = await hitl.request_approval(
        "authorize-device", {"device_id": "node-1"}, rationale="Ops approval"
    )
    assert isinstance(response, hitl.HITLResponse)
    assert response.status == "REJECTED"
    assert "timeout" in response.comment.lower()


@pytest.mark.asyncio
async def test_request_approval_external_via_env(unmock_hitl, monkeypatch):
    payload = {"device_id": "node-1", "tags": []}
    with _FakeHitlCore(
        script=[
            lambda posted: {
                "status": "adjusted",
                "response": _signed_response(
                    ApprovalRequest.from_dict(posted),
                    status="ADJUSTED",
                    payload={**payload, "tags": ["tag:server"]},
                    edited=True,
                ),
            }
        ]
    ) as core:
        monkeypatch.setenv("HITL_BACKEND", "external")
        monkeypatch.setenv("HITL_URL", core.url)
        monkeypatch.setenv("HITL_TOKEN", TOKEN)
        monkeypatch.setenv("HITL_SIGNING_SECRET", SECRET)
        monkeypatch.setenv("HITL_TIMEOUT", "2")
        response = await hitl.request_approval(
            "update-device",
            payload,
            identity_fields=("device_id",),
            actor="agent-1",
            rationale="Update tags",
        )

    assert response.status == "ADJUSTED"  # legacy status enum
    assert response.payload == {"device_id": "node-1", "tags": ["tag:server"]}
    assert response.edited is True
    assert core.posted[0]["actor"] == "agent-1"
    assert core.posted[0]["rationale"] == "Update tags"
    assert core.posted[0]["locked_fields"] == ["device_id"]


@pytest.mark.parametrize(
    ("script", "expected"),
    [
        (
            lambda posted: {
                "status": "approved",
                "response": {
                    **_signed_response(ApprovalRequest.from_dict(posted)),
                    "comment": "tampered",
                },
            },
            "signature",
        ),
        (
            lambda posted: {
                "status": "adjusted",
                "response": _signed_response(
                    ApprovalRequest.from_dict(posted),
                    status="adjusted",
                    payload={**posted["payload"], "device_id": "node-999"},
                    edited=True,
                ),
            },
            "locked field",
        ),
    ],
)
@pytest.mark.asyncio
async def test_request_approval_external_fails_closed_on_tamper_or_lock(
    unmock_hitl, monkeypatch, script: Callable, expected: str
):
    payload = {"device_id": "node-1", "tags": []}
    with _FakeHitlCore(script=[script]) as core:
        monkeypatch.setenv("HITL_BACKEND", "external")
        monkeypatch.setenv("HITL_URL", core.url)
        monkeypatch.setenv("HITL_TOKEN", TOKEN)
        monkeypatch.setenv("HITL_SIGNING_SECRET", SECRET)
        monkeypatch.setenv("HITL_TIMEOUT", "2")
        response = await hitl.request_approval(
            "update-device",
            payload,
            identity_fields=("device_id",),
            rationale="Ops approval",
        )
    assert response.status == "REJECTED"
    assert expected in response.comment.lower()


@pytest.mark.asyncio
async def test_request_approval_external_timeout_fails_closed(unmock_hitl, monkeypatch):
    with _FakeHitlCore() as core:  # always pending
        monkeypatch.setenv("HITL_BACKEND", "external")
        monkeypatch.setenv("HITL_URL", core.url)
        monkeypatch.setenv("HITL_TOKEN", TOKEN)
        monkeypatch.setenv("HITL_SIGNING_SECRET", SECRET)
        monkeypatch.setenv("HITL_TIMEOUT", "0.12")
        response = await hitl.request_approval(
            "update-device", {"device_id": "node-1"}, rationale="Ops approval"
        )
    assert response.status == "REJECTED"
    assert "timed out" in response.comment.lower()


@pytest.mark.asyncio
async def test_request_approval_required_rationale(unmock_hitl):
    with pytest.raises(SecureProxyError, match="Rationale is required"):
        await hitl.request_approval("update-device", {"device_id": "node-1"}, rationale="")


@pytest.mark.asyncio
async def test_request_approval_accepts_explicit_provider(unmock_hitl):
    class _StubProvider:
        def request_approval(self, request: ApprovalRequest) -> ApprovalResponse:
            assert request.locked_fields == ["device_id"]
            return ApprovalResponse(
                request_id=request.request_id,
                status="approved",
                payload=request.payload,
            )

    response = await hitl.request_approval(
        "update-device",
        {"device_id": "node-1"},
        identity_fields=("device_id",),
        rationale="Ops approval",
        provider=_StubProvider(),
    )
    assert response.status == "APPROVED"


@pytest.mark.asyncio
async def test_require_approval_preserves_schema_revalidation():
    from ts_proxy.models import DeviceIDPayload

    class TestClient:
        @hitl.require_approval()
        async def my_action(self, payload: DeviceIDPayload, rationale=""):
            return payload

    with patch("ts_proxy.hitl.request_approval") as mock_req:
        mock_req.return_value = hitl.HITLResponse(
            status="APPROVED", payload={"device_id": "new_id"}
        )
        res = await TestClient().my_action(DeviceIDPayload(device_id="old_id"))
        assert res.device_id == "new_id"

        mock_req.return_value = hitl.HITLResponse(status="APPROVED", payload={"device_id": 123})
        with pytest.raises(ValidationError):
            await TestClient().my_action(DeviceIDPayload(device_id="old_id"))


def test_ungated_actions_unchanged():
    """Report-only: these actions currently have no @require_approval gate."""
    for name in ("create_authkey", "create_webhook", "set_device_key_expiry"):
        assert not hasattr(getattr(TailscaleClient, name), "__wrapped__"), name
    assert hasattr(TailscaleClient.delete_device, "__wrapped__")
