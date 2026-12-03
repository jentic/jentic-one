"""A refused permission check writes an ``access_denied`` audit entry, best-effort."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from types import SimpleNamespace
from typing import Any

import pytest
from jentic.problem_details import Forbidden
from sqlalchemy import delete, select

from jentic_one.admin.core.schema.audit import AuditEntry
from jentic_one.shared.auth.identity import Identity
from jentic_one.shared.context import Context
from jentic_one.shared.models.audit import AuditAction, AuditTargetType
from jentic_one.shared.web.deps import get_current_identity

pytestmark = pytest.mark.integration

_DENIED = Identity(sub="usr_denyaudit", permissions=["agents:read"])
_REQUIRED = ["credentials:read", "owner:credentials:read"]


@pytest.fixture()
async def clean(integration_context: Context) -> AsyncGenerator[None, None]:
    async def _wipe() -> None:
        async with integration_context.admin_db.transaction() as session:
            await session.execute(delete(AuditEntry).where(AuditEntry.actor_id == _DENIED.sub))

    await _wipe()
    yield
    await _wipe()


def _request(ctx: Context) -> Any:
    return SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(ctx=ctx)),
        url=SimpleNamespace(path="/credentials"),
        method="GET",
    )


async def _entries(ctx: Context) -> list[AuditEntry]:
    async with ctx.admin_db.session() as session:
        result = await session.execute(select(AuditEntry).where(AuditEntry.actor_id == _DENIED.sub))
        return list(result.scalars())


async def test_a_refused_permission_check_is_audited(
    integration_context: Context, clean: None
) -> None:
    dependency = get_current_identity(required_permissions=_REQUIRED).dependency
    with pytest.raises(Forbidden):
        await dependency(_request(integration_context), _DENIED)

    [entry] = await _entries(integration_context)
    assert entry.target_type == AuditTargetType.PERMISSION.value
    assert entry.target_id == "/credentials"
    assert entry.action.endswith(AuditAction.ACCESS_DENIED.value)
    assert entry.after == {"method": "GET", "required": _REQUIRED}


async def test_an_allowed_request_writes_nothing(integration_context: Context, clean: None) -> None:
    allowed = Identity(sub=_DENIED.sub, permissions=["credentials:read"])
    dependency = get_current_identity(required_permissions=_REQUIRED).dependency
    assert await dependency(_request(integration_context), allowed) is allowed
    assert await _entries(integration_context) == []


async def test_a_failed_audit_write_still_returns_the_403(
    integration_context: Context, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def boom(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("audit store down")

    monkeypatch.setattr("jentic_one.shared.audit.record_audit", boom)
    dependency = get_current_identity(required_permissions=_REQUIRED).dependency
    with pytest.raises(Forbidden):
        await dependency(_request(integration_context), _DENIED)
