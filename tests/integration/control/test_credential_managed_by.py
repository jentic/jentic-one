"""Integration tests for extension-managed credentials and the public credentials seam.

Real control and admin databases. Covers ``jentic_one.control.credentials_seam``
(header, ``apply_credential`` and its marker scope, managed create/update/delete), the HTTP 409
``credential_managed`` refusals on ``PATCH``/``DELETE /credentials/{id}``, the
refusal to bind a managed credential to an agent or to renew, edit or resume
such a binding, and the broker resolver
never selecting a managed credential.
"""

from __future__ import annotations

import hashlib
from collections.abc import AsyncGenerator, AsyncIterator, Iterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from jentic.problem_details import ProblemDetailException, problem_detail_exception_handler
from sqlalchemy import delete, select

from jentic_one.admin.core.schema.agent_credential_bindings import AgentCredentialBinding
from jentic_one.admin.core.schema.agents import Agent
from jentic_one.admin.core.schema.audit import AuditEntry
from jentic_one.auth.services.agent_service import AgentService
from jentic_one.auth.services.errors import CredentialNotBindableError
from jentic_one.auth.services.grant_renewer import AgentGrantRenewer
from jentic_one.auth.web.app import get_exception_handlers as get_auth_exception_handlers
from jentic_one.auth.web.deps import get_agent_service
from jentic_one.auth.web.routers import agents as agents_router
from jentic_one.broker.services.credentials.errors import (
    CredentialIdNotFoundError,
    CredentialNotProvisionedError,
)
from jentic_one.broker.services.credentials.resolver import CredentialResolver
from jentic_one.control import credentials_seam as seam
from jentic_one.control.core.schema.credentials import Credential
from jentic_one.control.repos import CredentialRepository
from jentic_one.control.services.credentials.service import CredentialService
from jentic_one.control.web.app import get_exception_handlers
from jentic_one.control.web.deps import get_credential_service
from jentic_one.control.web.routers import credentials as credentials_router
from jentic_one.shared.auth.grant_renewal import GrantRenewalPolicy, GrantRenewalRefusedError
from jentic_one.shared.auth.identity import Identity
from jentic_one.shared.aws.sigv4 import SigV4Material, sign_request
from jentic_one.shared.context import Context
from jentic_one.shared.crypto import EncryptionContext
from jentic_one.shared.models.audit import AuditAction, AuditTargetType
from jentic_one.shared.schemas import APIReference as BrokerAPIReference
from jentic_one.shared.web import deps as shared_deps
from jentic_one.shared.web import get_ctx

pytestmark = pytest.mark.integration

_VENDOR = "managed-seam.example.com"
_OWNER = Identity(
    sub="usr_managed_owner",
    email="owner@example.com",
    permissions=["credentials:read", "credentials:write", "agents:write"],
)
_ADMIN = Identity(
    sub="usr_managed_admin",
    email="admin@example.com",
    permissions=["org:admin", "credentials:read", "credentials:write", "agents:write"],
)
_MARKER = seam.ManagedBy(kind="example_connection", ref="conn_one")
_OTHER_MARKER = seam.ManagedBy(kind="example_connection", ref="conn_two")
_API_KEY = "sk-managed-seam-secret-0001"  # pragma: allowlist secret
_SECRET_ACCESS_KEY = "wJalrXUtnFEMI/K7MDENG/managedSEAMEXAMPLE"  # pragma: allowlist secret
_ROTATED_SECRET = "rotated/secret/value/EXAMPLE0000000000000"  # pragma: allowlist secret


def _api_key_payload(
    name: str = "Managed key", *, location: str = "header", field_name: str = "X-Api-Key"
) -> seam.CredentialCreate:
    return seam.CredentialCreate(
        type=seam.CredentialType.API_KEY,
        name=name,
        api=seam.APIReference(vendor=_VENDOR, name="", version=""),
        key=_API_KEY,
        location=location,
        field_name=field_name,
    )


def _sigv4_payload(
    name: str = "Managed sigv4", *, session_token: str | None = None
) -> seam.CredentialCreate:
    return seam.CredentialCreate(
        type=seam.CredentialType.SIGV4,
        name=name,
        api=seam.APIReference(vendor=_VENDOR, name="", version=""),
        access_key_id="AKIAMANAGEDSEAMEXAMPLE",  # pragma: allowlist secret
        secret_access_key=_SECRET_ACCESS_KEY,
        aws_region="eu-west-1",
        aws_service="execute-api",
        session_token=session_token,
    )


@pytest.fixture()
async def clean(integration_context: Context) -> AsyncGenerator[None, None]:
    ctx = integration_context

    async def _wipe() -> None:
        async with ctx.control_db.session() as session:
            rows = (
                (await session.execute(select(Credential).where(Credential.api_vendor == _VENDOR)))
                .scalars()
                .all()
            )
            ids = [row.id for row in rows]
            for row in rows:
                await session.delete(row)
            await session.commit()
        async with ctx.admin_db.session() as session:
            if ids:
                await session.execute(
                    delete(AgentCredentialBinding).where(
                        AgentCredentialBinding.credential_id.in_(ids)
                    )
                )
                await session.execute(delete(AuditEntry).where(AuditEntry.target_id.in_(ids)))
            await session.execute(delete(Agent).where(Agent.name.like("managed-seam-%")))
            await session.commit()

    await _wipe()
    yield
    await _wipe()


def _app(ctx: Context, identity: Identity) -> FastAPI:
    app = FastAPI()
    app.include_router(credentials_router.router)
    app.add_exception_handler(ProblemDetailException, problem_detail_exception_handler)  # type: ignore[arg-type]
    for exc_class, handler in get_exception_handlers():
        app.add_exception_handler(exc_class, handler)
    app.dependency_overrides[get_ctx] = lambda: ctx
    app.dependency_overrides[get_credential_service] = lambda: CredentialService(ctx)
    app.dependency_overrides[shared_deps.resolve_identity] = lambda: identity
    return app


@pytest.fixture()
def client_for(integration_context: Context) -> Iterator[object]:
    def _make(identity: Identity) -> httpx.AsyncClient:
        transport = httpx.ASGITransport(app=_app(integration_context, identity))
        return httpx.AsyncClient(transport=transport, base_url="http://test")

    yield _make


async def _audit(ctx: Context, credential_id: str) -> list[AuditEntry]:
    async with ctx.admin_db.session() as session:
        result = await session.execute(
            select(AuditEntry).where(
                AuditEntry.target_type == AuditTargetType.CREDENTIAL.value,
                AuditEntry.target_id == credential_id,
            )
        )
        return list(result.scalars().all())


# --- create, header, list/get exposure -------------------------------------------------


async def test_create_managed_credential_sets_marker_and_shows_it(
    integration_context: Context, clean: None, client_for: object
) -> None:
    ctx = integration_context
    header = await seam.create_managed_credential(
        ctx, _api_key_payload(), identity=_OWNER, managed_by=_MARKER
    )

    assert header.managed_by == _MARKER
    assert header.created_by == _OWNER.sub
    assert header.type == "api_key"
    assert header.active is True
    assert header.state == "connected"
    assert await seam.get_credential_header(ctx, header.id) == header

    async with client_for(_OWNER) as client:  # type: ignore[operator]
        got = await client.get(f"/credentials/{header.id}")
        listed = await client.get("/credentials")
    assert got.status_code == 200
    assert got.json()["managed_by"] == {"kind": "example_connection", "ref": "conn_one"}
    rows = {row["credential_id"]: row for row in listed.json()["data"]}
    assert rows[header.id]["managed_by"] == {"kind": "example_connection", "ref": "conn_one"}

    creates = [e for e in await _audit(ctx, header.id) if e.action == AuditAction.CREATE.value]
    assert len(creates) == 1
    assert creates[0].after is not None
    assert creates[0].after["managed_by"] == {"kind": "example_connection", "ref": "conn_one"}
    assert _API_KEY not in str(creates[0].after)


async def test_http_create_ignores_a_managed_by_field(
    integration_context: Context, clean: None, client_for: object
) -> None:
    async with client_for(_OWNER) as client:  # type: ignore[operator]
        resp = await client.post(
            "/credentials",
            json={
                "type": "api_key",
                "name": "Forged marker",
                "api": {"vendor": _VENDOR},
                "key": _API_KEY,
                "location": "header",
                "field_name": "X-Api-Key",
                "managed_by": {"kind": "example_connection", "ref": "conn_one"},
                "managed_by_kind": "example_connection",
                "managed_by_ref": "conn_one",
            },
        )
    assert resp.status_code == 201, resp.text
    credential_id = resp.json()["credential"]["credential_id"]
    assert resp.json()["credential"]["managed_by"] is None
    header = await seam.get_credential_header(integration_context, credential_id)
    assert header is not None
    assert header.managed_by is None


async def test_get_credential_header_missing_is_none(
    integration_context: Context, clean: None
) -> None:
    assert await seam.get_credential_header(integration_context, "cred_does_not_exist") is None


# --- HTTP edit/delete refusal ----------------------------------------------------------


async def test_http_patch_and_delete_of_managed_credential_are_409_for_owner(
    integration_context: Context, clean: None, client_for: object
) -> None:
    header = await seam.create_managed_credential(
        integration_context, _api_key_payload(), identity=_OWNER, managed_by=_MARKER
    )
    async with client_for(_OWNER) as client:  # type: ignore[operator]
        patched = await client.patch(
            f"/credentials/{header.id}", json={"type": "api_key", "name": "Renamed"}
        )
        deleted = await client.delete(f"/credentials/{header.id}")
    assert patched.status_code == 409
    assert patched.json()["type"].endswith("credential_managed")
    assert deleted.status_code == 409
    assert deleted.json()["type"].endswith("credential_managed")

    after = await seam.get_credential_header(integration_context, header.id)
    assert after is not None
    assert after.name == "Managed key"


async def test_http_patch_of_managed_credential_is_409_for_admin_but_delete_succeeds(
    integration_context: Context, clean: None, client_for: object
) -> None:
    header = await seam.create_managed_credential(
        integration_context, _api_key_payload(), identity=_OWNER, managed_by=_MARKER
    )
    async with client_for(_ADMIN) as client:  # type: ignore[operator]
        patched = await client.patch(
            f"/credentials/{header.id}", json={"type": "api_key", "name": "Renamed"}
        )
        deleted = await client.delete(f"/credentials/{header.id}")
    assert patched.status_code == 409
    assert patched.json()["type"].endswith("credential_managed")
    assert deleted.status_code == 204
    assert await seam.get_credential_header(integration_context, header.id) is None


async def test_http_edit_of_unmanaged_credential_is_unaffected(
    integration_context: Context, clean: None, client_for: object
) -> None:
    view = await CredentialService(integration_context).create(
        _api_key_payload("Plain key"), identity=_OWNER
    )
    async with client_for(_OWNER) as client:  # type: ignore[operator]
        patched = await client.patch(
            f"/credentials/{view.credential_id}", json={"type": "api_key", "name": "Renamed"}
        )
        deleted = await client.delete(f"/credentials/{view.credential_id}")
    assert patched.status_code == 200
    assert deleted.status_code == 204


# --- seam update/delete ----------------------------------------------------------------


async def test_seam_update_needs_the_matching_marker_and_audits_rotation(
    integration_context: Context, clean: None
) -> None:
    ctx = integration_context
    header = await seam.create_managed_credential(
        ctx, _sigv4_payload(), identity=_OWNER, managed_by=_MARKER
    )
    rotation = seam.CredentialUpdate(
        type=seam.CredentialType.SIGV4,
        access_key_id="AKIAROTATEDSEAMEXAMPL",  # pragma: allowlist secret
        secret_access_key=_ROTATED_SECRET,
    )

    with pytest.raises(seam.CredentialManagedError):
        await seam.update_managed_credential(
            ctx, header.id, rotation, identity=_OWNER, managed_by=_OTHER_MARKER
        )
    with pytest.raises(seam.CredentialManagedError):
        await CredentialService(ctx).update(header.id, rotation, identity=_OWNER)

    updated = await seam.update_managed_credential(
        ctx, header.id, rotation, identity=_OWNER, managed_by=_MARKER
    )
    assert updated.id == header.id
    assert updated.managed_by == _MARKER
    assert updated.revision > header.revision

    signed = await seam.apply_credential(
        ctx,
        header.id,
        httpx.Request("GET", _UPSTREAM),
        managed_by=_MARKER,
        expected_type=seam.CredentialType.SIGV4,
    )
    rotated = SigV4Material(
        access_key_id="AKIAROTATEDSEAMEXAMPL",  # pragma: allowlist secret
        secret_access_key=_ROTATED_SECRET,
        region="eu-west-1",
        service="execute-api",
    )
    assert signed.headers["authorization"] == _expected_signature(signed, rotated, b"")

    updates = [e for e in await _audit(ctx, header.id) if e.action == AuditAction.UPDATE.value]
    assert len(updates) == 1
    assert updates[0].after is not None
    assert updates[0].after["secret_access_key_rotated"] is True
    assert "rotated/secret" not in str(updates[0].after)


async def test_seam_update_refuses_an_unmanaged_credential(
    integration_context: Context, clean: None
) -> None:
    view = await CredentialService(integration_context).create(
        _api_key_payload("Plain key"), identity=_OWNER
    )
    with pytest.raises(seam.CredentialManagedError):
        await seam.update_managed_credential(
            integration_context,
            view.credential_id,
            seam.CredentialUpdate(type=seam.CredentialType.API_KEY, name="x"),
            identity=_OWNER,
            managed_by=_MARKER,
        )


async def test_seam_delete_needs_the_matching_marker(
    integration_context: Context, clean: None
) -> None:
    ctx = integration_context
    header = await seam.create_managed_credential(
        ctx, _api_key_payload(), identity=_OWNER, managed_by=_MARKER
    )
    with pytest.raises(seam.CredentialManagedError):
        await seam.delete_managed_credential(
            ctx, header.id, identity=_OWNER, managed_by=_OTHER_MARKER
        )
    assert await seam.get_credential_header(ctx, header.id) is not None

    assert await seam.delete_managed_credential(ctx, header.id, identity=_OWNER, managed_by=_MARKER)
    assert await seam.get_credential_header(ctx, header.id) is None
    # Already gone.
    assert not await seam.delete_managed_credential(
        ctx, header.id, identity=_OWNER, managed_by=_MARKER
    )


async def test_seam_mutations_keep_owner_scoping(integration_context: Context, clean: None) -> None:
    ctx = integration_context
    header = await seam.create_managed_credential(
        ctx, _api_key_payload(), identity=_OWNER, managed_by=_MARKER
    )
    stranger = Identity(sub="usr_stranger", permissions=["credentials:write"])
    with pytest.raises(seam.CredentialNotFoundError):
        await seam.update_managed_credential(
            ctx,
            header.id,
            seam.CredentialUpdate(type=seam.CredentialType.API_KEY, name="x"),
            identity=stranger,
            managed_by=_MARKER,
        )
    assert not await seam.delete_managed_credential(
        ctx, header.id, identity=stranger, managed_by=_MARKER
    )


# --- apply_credential ----------------------------------------------------------------

_UPSTREAM = "https://upstream.managed-seam.example.com/v1/items?x=%2F1&api_key=caller"


def _expected_signature(request: httpx.Request, material: SigV4Material, body: bytes) -> str:
    """Recompute the SigV4 ``authorization`` for ``request`` at its own ``x-amz-date``."""
    now = datetime.strptime(request.headers["x-amz-date"], "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
    return sign_request(
        method=request.method, url=str(request.url), body=body, material=material, now=now
    )["authorization"]


async def _send(request: httpx.Request) -> httpx.Request:
    """Send ``request`` through a mock upstream and return what it received."""
    received: list[httpx.Request] = []

    def handler(upstream: httpx.Request) -> httpx.Response:
        received.append(upstream)
        return httpx.Response(204)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await client.send(request, follow_redirects=False)
    return received[0]


@pytest.mark.parametrize(
    ("location", "field_name"),
    [("header", "X-Api-Key"), ("query", "api_key"), ("cookie", "session")],
)
async def test_apply_credential_places_an_api_key_like_the_broker(
    integration_context: Context, clean: None, location: str, field_name: str
) -> None:
    ctx = integration_context
    header = await seam.create_managed_credential(
        ctx,
        _api_key_payload(location=location, field_name=field_name),
        identity=_OWNER,
        managed_by=_MARKER,
    )
    original = httpx.Request("GET", _UPSTREAM, headers={"Cookie": "a=1; session=caller"})
    applied = await seam.apply_credential(
        ctx, header.id, original, managed_by=_MARKER, expected_type=seam.CredentialType.API_KEY
    )
    upstream = await _send(applied)

    if location == "header":
        assert upstream.headers["x-api-key"] == _API_KEY
    elif location == "query":
        assert upstream.url.query == f"x=%2F1&api_key={_API_KEY}".encode()
    else:
        assert upstream.headers["cookie"] == f"a=1; session={_API_KEY}"
    # The input request is untouched: no key anywhere on it.
    assert _API_KEY not in str(original.url)
    assert _API_KEY not in str(original.headers)


async def test_apply_credential_signs_sigv4_with_a_session_token(
    integration_context: Context, clean: None
) -> None:
    ctx = integration_context
    header = await seam.create_managed_credential(
        ctx,
        _sigv4_payload(session_token="managed-seam-session"),  # pragma: allowlist secret
        identity=_OWNER,
        managed_by=_MARKER,
    )
    body = b'{"name": "item"}'
    original = httpx.Request("POST", _UPSTREAM, content=body)
    upstream = await _send(
        await seam.apply_credential(
            ctx, header.id, original, managed_by=_MARKER, expected_type=seam.CredentialType.SIGV4
        )
    )
    material = SigV4Material(
        access_key_id="AKIAMANAGEDSEAMEXAMPLE",  # pragma: allowlist secret
        secret_access_key=_SECRET_ACCESS_KEY,
        region="eu-west-1",
        service="execute-api",
        session_token="managed-seam-session",  # pragma: allowlist secret
    )
    assert upstream.headers["authorization"] == _expected_signature(upstream, material, body)
    assert upstream.headers["x-amz-security-token"] == "managed-seam-session"
    assert upstream.content == body
    assert "authorization" not in original.headers


async def test_apply_credential_sends_only_the_sigv4_headers_it_signs(
    integration_context: Context, clean: None
) -> None:
    # A caller Host and session token would not match the signature: the
    # upstream receives the URL's host and no token (the credential has none).
    ctx = integration_context
    header = await seam.create_managed_credential(
        ctx, _sigv4_payload(), identity=_OWNER, managed_by=_MARKER
    )
    original = httpx.Request(
        "GET",
        _UPSTREAM,
        headers={"Host": "other.example.com", "X-Amz-Security-Token": "stale-token"},
    )
    upstream = await _send(
        await seam.apply_credential(
            ctx, header.id, original, managed_by=_MARKER, expected_type=seam.CredentialType.SIGV4
        )
    )
    material = SigV4Material(
        access_key_id="AKIAMANAGEDSEAMEXAMPLE",  # pragma: allowlist secret
        secret_access_key=_SECRET_ACCESS_KEY,
        region="eu-west-1",
        service="execute-api",
    )
    assert upstream.headers.get_list("host") == ["upstream.managed-seam.example.com"]
    assert "x-amz-security-token" not in upstream.headers
    assert upstream.headers["authorization"] == _expected_signature(upstream, material, b"")
    assert original.headers["host"] == "other.example.com"


async def test_apply_credential_reads_a_streamed_body_once_and_signs_its_hash(
    integration_context: Context, clean: None
) -> None:
    ctx = integration_context
    header = await seam.create_managed_credential(
        ctx, _sigv4_payload(), identity=_OWNER, managed_by=_MARKER
    )
    reads = 0

    async def chunks() -> AsyncIterator[bytes]:
        nonlocal reads
        reads += 1
        yield b"chunk-one/"
        yield b"chunk-two"

    applied = await seam.apply_credential(
        ctx,
        header.id,
        httpx.Request("PUT", _UPSTREAM, content=chunks()),
        managed_by=_MARKER,
        expected_type=seam.CredentialType.SIGV4,
    )
    upstream = await _send(applied)
    assert reads == 1
    assert upstream.content == b"chunk-one/chunk-two"
    assert upstream.headers["x-amz-content-sha256"] == (
        hashlib.sha256(b"chunk-one/chunk-two").hexdigest()
    )


async def test_apply_credential_refuses_what_the_marker_does_not_own(
    integration_context: Context, clean: None
) -> None:
    """Unmanaged (even inactive), foreign-managed and missing ids all read as "not found"."""
    ctx = integration_context
    svc = CredentialService(ctx)
    plain = await svc.create(_api_key_payload("Plain key"), identity=_OWNER)
    plain_inactive = await svc.create(_api_key_payload("Plain inactive"), identity=_OWNER)
    await svc.update(
        plain_inactive.credential_id,
        seam.CredentialUpdate(type=seam.CredentialType.API_KEY, active=False),
        identity=_OWNER,
    )
    other_ref = await seam.create_managed_credential(
        ctx, _api_key_payload("Other ref"), identity=_OWNER, managed_by=_OTHER_MARKER
    )
    other_kind = await seam.create_managed_credential(
        ctx,
        _api_key_payload("Other kind"),
        identity=_OWNER,
        managed_by=seam.ManagedBy(kind="other_extension", ref=_MARKER.ref),
    )
    for credential_id in (
        plain.credential_id,
        plain_inactive.credential_id,
        other_ref.id,
        other_kind.id,
        "cred_missing",
    ):
        with pytest.raises(seam.CredentialUnavailableError) as exc_info:
            await seam.apply_credential(
                ctx,
                credential_id,
                httpx.Request("GET", _UPSTREAM),
                managed_by=_MARKER,
                expected_type=seam.CredentialType.API_KEY,
            )
        assert exc_info.value.reason == "not found", credential_id
        assert str(exc_info.value) == f"Credential '{credential_id}' is unavailable: not found"


@pytest.mark.parametrize("kind", ["api_key", "sigv4"])
async def test_apply_credential_holds_no_control_connection_while_decrypting(
    integration_context: Context, clean: None, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """Each decrypt is a backend call: the read session is closed before any runs."""
    ctx = integration_context
    if kind == "api_key":
        payload = _api_key_payload()
        expected_type = seam.CredentialType.API_KEY
    else:
        payload = _sigv4_payload(session_token="managed-seam-session")  # pragma: allowlist secret
        expected_type = seam.CredentialType.SIGV4
    header = await seam.create_managed_credential(ctx, payload, identity=_OWNER, managed_by=_MARKER)
    pool: Any = ctx.control_db.engine.sync_engine.pool
    baseline = int(pool.checkedout())
    seen: list[int] = []
    decrypt = ctx.encryption.decrypt

    async def _spy(blob: str, *, context: EncryptionContext) -> str:
        seen.append(int(pool.checkedout()))
        return await decrypt(blob, context=context)

    monkeypatch.setattr(ctx.encryption, "decrypt", _spy)
    await seam.apply_credential(
        ctx,
        header.id,
        httpx.Request("POST", _UPSTREAM, content=b"{}"),
        managed_by=_MARKER,
        expected_type=expected_type,
    )
    assert seen == [baseline] * (1 if kind == "api_key" else 2)


async def test_apply_credential_refuses_a_none_marker_without_decrypting(
    integration_context: Context, clean: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = integration_context
    plain = await CredentialService(ctx).create(_api_key_payload("Plain key"), identity=_OWNER)

    def _no_decrypt(_ciphertext: str) -> str:
        raise AssertionError("decrypt must not run")

    monkeypatch.setattr(ctx.encryption, "decrypt", _no_decrypt)
    with pytest.raises(TypeError, match="ManagedBy"):
        await seam.apply_credential(
            ctx,
            plain.credential_id,
            httpx.Request("GET", _UPSTREAM),
            managed_by=None,  # type: ignore[arg-type]
            expected_type=seam.CredentialType.API_KEY,
        )


async def _managed_unusable(ctx: Context) -> dict[str, str]:
    """Managed credentials that are inactive, pending and of the wrong type, to their reasons."""
    inactive = await seam.create_managed_credential(
        ctx, _api_key_payload("Inactive"), identity=_OWNER, managed_by=_MARKER
    )
    await seam.update_managed_credential(
        ctx,
        inactive.id,
        seam.CredentialUpdate(type=seam.CredentialType.API_KEY, active=False),
        identity=_OWNER,
        managed_by=_MARKER,
    )
    pending = await seam.create_managed_credential(
        ctx, _api_key_payload("Pending"), identity=_OWNER, managed_by=_MARKER
    )
    async with ctx.control_db.transaction() as session:
        await CredentialRepository.set_state(session, pending.id, "pending")
    sigv4 = await seam.create_managed_credential(
        ctx, _sigv4_payload("Wrong type"), identity=_OWNER, managed_by=_MARKER
    )
    return {
        inactive.id: "inactive",
        pending.id: "not connected",
        sigv4.id: "not a api_key credential",
    }


async def test_apply_credential_refuses_unusable_own_credentials(
    integration_context: Context, clean: None
) -> None:
    ctx = integration_context
    cases = await _managed_unusable(ctx)
    for credential_id, reason in cases.items():
        with pytest.raises(seam.CredentialUnavailableError) as exc_info:
            await seam.apply_credential(
                ctx,
                credential_id,
                httpx.Request("GET", _UPSTREAM),
                managed_by=_MARKER,
                expected_type=seam.CredentialType.API_KEY,
            )
        assert exc_info.value.reason == reason

    with pytest.raises(ValueError, match="No material"):
        await seam.apply_credential(
            ctx,
            next(iter(cases)),
            httpx.Request("GET", _UPSTREAM),
            managed_by=_MARKER,
            expected_type=seam.CredentialType.BASIC,
        )


# --- binding ---------------------------------------------------------------------------


async def _seed_agent(ctx: Context) -> str:
    agent = Agent(name="managed-seam-agent", registered_by=_ADMIN.sub, status="active")
    async with ctx.admin_db.session() as session:
        session.add(agent)
        await session.commit()
        return agent.id


async def _binding_count(ctx: Context, credential_id: str) -> int:
    async with ctx.admin_db.session() as session:
        rows = await session.execute(
            select(AgentCredentialBinding).where(
                AgentCredentialBinding.credential_id == credential_id
            )
        )
        return len(rows.scalars().all())


async def test_binding_a_managed_credential_is_refused(
    integration_context: Context, clean: None
) -> None:
    ctx = integration_context
    agent_id = await _seed_agent(ctx)
    header = await seam.create_managed_credential(
        ctx, _api_key_payload(), identity=_OWNER, managed_by=_MARKER
    )
    # Even org:admin, who may bind any credential, cannot bind a managed one.
    with pytest.raises(CredentialNotBindableError):
        await AgentService(ctx).bind_credential(agent_id, credential_id=header.id, identity=_ADMIN)
    assert await _binding_count(ctx, header.id) == 0

    # An unmanaged credential still binds.
    plain = await CredentialService(ctx).create(_api_key_payload("Plain key"), identity=_OWNER)
    await AgentService(ctx).bind_credential(
        agent_id, credential_id=plain.credential_id, identity=_ADMIN
    )
    assert await _binding_count(ctx, plain.credential_id) == 1


async def _seed_managed_binding(ctx: Context) -> tuple[str, str]:
    """A binding to a managed credential, as one made before it became managed.

    Binding refuses a managed credential, so the row is written directly.
    """
    agent_id = await _seed_agent(ctx)
    header = await seam.create_managed_credential(
        ctx, _api_key_payload(), identity=_OWNER, managed_by=_MARKER
    )
    async with ctx.admin_db.session() as session:
        session.add(
            AgentCredentialBinding(
                agent_id=agent_id, credential_id=header.id, created_by=_ADMIN.sub, max_quota=3
            )
        )
        await session.commit()
    return agent_id, header.id


async def _binding_row(ctx: Context, credential_id: str) -> AgentCredentialBinding:
    async with ctx.admin_db.session() as session:
        rows = await session.execute(
            select(AgentCredentialBinding).where(
                AgentCredentialBinding.credential_id == credential_id
            )
        )
        return rows.scalars().one()


async def test_renewing_or_editing_a_managed_credential_binding_is_refused(
    integration_context: Context, clean: None
) -> None:
    ctx = integration_context
    agent_id, credential_id = await _seed_managed_binding(ctx)
    svc = AgentService(ctx)
    # Even org:admin, who may renew or edit any binding, is refused, as for bind and resume.
    with pytest.raises(CredentialNotBindableError):
        await svc.renew_credential(agent_id, credential_id=credential_id, identity=_ADMIN)
    with pytest.raises(CredentialNotBindableError):
        await svc.update_credential_binding(
            agent_id,
            credential_id=credential_id,
            identity=_ADMIN,
            change=GrantRenewalPolicy(max_quota=10),
        )
    with pytest.raises(CredentialNotBindableError):
        await svc.resume_credential(agent_id, credential_id=credential_id, identity=_ADMIN)
    # A grant_renewal decision reads it as not renewable (no 500).
    renewer = AgentGrantRenewer(ctx)
    assert not await renewer.may_renew(
        identity=_ADMIN, agent_id=agent_id, credential_id=credential_id
    )
    with pytest.raises(GrantRenewalRefusedError):
        await renewer.renew(
            identity=_ADMIN,
            agent_id=agent_id,
            credential_id=credential_id,
            policy=GrantRenewalPolicy(),
        )
    # Nothing was written.
    row = await _binding_row(ctx, credential_id)
    assert row.renewed_at is None
    assert row.max_quota == 3


def _agents_app(ctx: Context, identity: Identity) -> FastAPI:
    app = FastAPI()
    app.include_router(agents_router.router)
    for exc_class, handler in get_auth_exception_handlers():
        app.add_exception_handler(exc_class, handler)
    app.dependency_overrides[get_ctx] = lambda: ctx
    app.dependency_overrides[get_agent_service] = lambda: AgentService(ctx)
    app.dependency_overrides[shared_deps.resolve_identity] = lambda: identity
    app.state.ctx = ctx
    return app


async def test_http_renew_and_patch_of_a_managed_credential_binding_are_409(
    integration_context: Context, clean: None
) -> None:
    ctx = integration_context
    agent_id, credential_id = await _seed_managed_binding(ctx)
    transport = httpx.ASGITransport(app=_agents_app(ctx, _ADMIN))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        renewed = await client.post(f"/agents/{agent_id}/credentials/{credential_id}:renew")
        patched = await client.patch(
            f"/agents/{agent_id}/credentials/{credential_id}", json={"max_quota": 10}
        )
    assert renewed.status_code == 409
    assert renewed.json()["type"].endswith("credential_managed")
    assert patched.status_code == 409
    assert patched.json()["type"].endswith("credential_managed")
    row = await _binding_row(ctx, credential_id)
    assert row.renewed_at is None
    assert row.max_quota == 3


async def test_renewing_and_editing_an_unmanaged_credential_binding_still_work(
    integration_context: Context, clean: None
) -> None:
    ctx = integration_context
    agent_id = await _seed_agent(ctx)
    plain = await CredentialService(ctx).create(_api_key_payload("Plain key"), identity=_OWNER)
    svc = AgentService(ctx)
    await svc.bind_credential(agent_id, credential_id=plain.credential_id, identity=_ADMIN)
    renewed = await svc.renew_credential(
        agent_id, credential_id=plain.credential_id, identity=_ADMIN
    )
    assert renewed.renewed_at is not None
    edited = await svc.update_credential_binding(
        agent_id,
        credential_id=plain.credential_id,
        identity=_ADMIN,
        change=GrantRenewalPolicy(max_quota=10),
    )
    assert edited.max_quota == 10


async def test_managed_credential_is_not_an_existing_connect_candidate(
    integration_context: Context, clean: None
) -> None:
    ctx = integration_context
    managed = await seam.create_managed_credential(
        ctx, _api_key_payload(), identity=_OWNER, managed_by=_MARKER
    )
    plain = await CredentialService(ctx).create(_api_key_payload("Plain key"), identity=_OWNER)
    async with ctx.control_db.session() as session:
        rows = await CredentialRepository.list_connected_covering(
            session,
            vendor=plain.api.vendor,
            name=None,
            version=None,
            account_ref_providers=(),
        )
    ids = {row.id for row in rows}
    assert plain.credential_id in ids
    assert managed.id not in ids


# --- broker resolver -------------------------------------------------------------------


async def test_broker_resolver_never_selects_a_managed_credential(
    integration_context: Context, clean: None
) -> None:
    ctx = integration_context
    managed = await seam.create_managed_credential(
        ctx, _api_key_payload(), identity=_OWNER, managed_by=_MARKER
    )
    api = BrokerAPIReference(vendor=_VENDOR, name="any", version="v1")
    resolver = CredentialResolver(ctx)

    # The only covering credential is managed: nothing is provisioned, even
    # when the caller is "bound" to it and names it explicitly.
    with pytest.raises(CredentialNotProvisionedError):
        await resolver.resolve(api=api, caller="agent_x", allowed_credential_ids=[managed.id])
    with pytest.raises(CredentialNotProvisionedError):
        await resolver.resolve(
            api=api,
            caller="agent_x",
            credential_id=managed.id,
            allowed_credential_ids=[managed.id],
        )

    plain = await CredentialService(ctx).create(_api_key_payload("Plain key"), identity=_OWNER)
    resolved = await resolver.resolve(
        api=api, caller="agent_x", allowed_credential_ids=[managed.id, plain.credential_id]
    )
    assert resolved.credential_id == plain.credential_id
    with pytest.raises(CredentialIdNotFoundError):
        await resolver.resolve(
            api=api,
            caller="agent_x",
            credential_id=managed.id,
            allowed_credential_ids=[managed.id, plain.credential_id],
        )
    with pytest.raises(CredentialIdNotFoundError):
        await resolver.resolve(api=api, caller="agent_x", credential_id=managed.id)
