"""Repository for the connect-session flow's cross-database operations.

Uses raw SQL for admin-DB reads/writes to avoid importing admin ORM models —
the control module must not import from the admin module. Uses ON CONFLICT DO
NOTHING for idempotent inserts without requiring rollback.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import NamedTuple

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from jentic_one.shared.auth.grant_policy import (
    GRANT_POLICY_COLUMNS,
    GrantPolicy,
    derived_renewal_period,
    grant_ended,
)
from jentic_one.shared.db.ids import generate_ksuid
from jentic_one.shared.db.locks import lock_agent_bindings, lock_credential_bindings


class AgentOwnerRow(NamedTuple):
    """Owner and lifecycle status of an agent, read from the admin DB."""

    owner_id: str | None
    status: str
    name: str | None = None


class DeletedBindingRow(NamedTuple):
    """One agent↔credential binding removed when its credential is deleted."""

    id: str
    agent_id: str
    credential_id: str
    agent_name: str | None = None


class EffectsRepository:
    """Cross-DB reads/writes for the connect-session flow, using raw SQL for admin-DB tables."""

    @staticmethod
    async def get_agent_owner(session: AsyncSession, agent_id: str) -> AgentOwnerRow | None:
        """Return the agent's owner, status and name via raw SQL (admin DB), ``None`` if missing.

        Cross-DB seam for the connect flow's agent checks: the control-side
        session routes verify the target agent is owned by the caller, and
        ``:confirm`` also refuses an agent that is no longer usable (archived,
        disabled, rejected) before writing a binding in its name; ``name``
        labels the ``connect_session.created`` event. The broker
        and control modules may not import admin ORM models. ``owner_id`` is
        nullable — an existing but ownerless agent has ``owner_id=None``, not
        "missing".
        """
        result = await session.execute(
            text("SELECT owner_id, status, name FROM agents WHERE id = :agent_id"),
            {"agent_id": agent_id},
        )
        row = result.first()
        if row is None:
            return None
        return AgentOwnerRow(
            owner_id=str(row[0]) if row[0] is not None else None,
            status=str(row[1]),
            name=str(row[2]) if row[2] is not None else None,
        )

    @staticmethod
    async def bind_agent_to_credential(
        session: AsyncSession,
        *,
        agent_id: str,
        credential_id: str,
        rule_set_id: str | None,
        created_by: str,
        expires_at: datetime | None = None,
        renewal_period: int | None = None,
        max_idle_period: int | None = None,
        idle_warning: bool = False,
        max_quota: int | None = None,
        after_expiry: str = "hold",
    ) -> tuple[str, bool]:
        """Create a direct agent↔credential binding idempotently via raw SQL (admin DB).

        Returns ``(binding_id, already_bound)``. An existing binding is left
        untouched (its ``rule_set_id``/``suspended`` state and its policy are
        authoritative) — the retry/reconcile path must converge without
        clobbering operator edits made between attempts. ``expires_at`` is the
        end date the approver chose, ``renewal_period`` how long a renewal grants
        (defaulting to the time from now to ``expires_at``, from the same clock
        reading as ``renewed_at``), ``max_idle_period`` the idle limit and
        ``max_quota`` the use count; they apply only to a new binding.
        """
        await lock_agent_bindings(session, agent_id)
        await lock_credential_bindings(session, credential_id)
        binding_id = generate_ksuid("acb")
        now = datetime.now(UTC)
        result = await session.execute(
            text(
                "INSERT INTO agent_credential_bindings "
                "(id, agent_id, credential_id, rule_set_id, created_by, expires_at, "
                "renewal_period, max_idle_period, renewed_at, idle_warning, max_quota, "
                "quota_remaining, after_expiry) "
                "VALUES (:id, :agent_id, :credential_id, :rule_set_id, :created_by, :expires_at, "
                ":renewal_period, :max_idle_period, :renewed_at, :idle_warning, :max_quota, "
                ":max_quota, :after_expiry) "
                "ON CONFLICT (agent_id, credential_id) DO NOTHING "
                "RETURNING id"
            ),
            {
                "id": binding_id,
                "agent_id": agent_id,
                "credential_id": credential_id,
                "rule_set_id": rule_set_id,
                "created_by": created_by,
                "expires_at": expires_at,
                "renewal_period": derived_renewal_period(expires_at, renewal_period, now=now),
                "max_idle_period": max_idle_period,
                "idle_warning": idle_warning,
                "max_quota": max_quota,
                "after_expiry": after_expiry,
                # Granting starts the idle clock.
                "renewed_at": now,
            },
        )
        inserted_id = result.scalar_one_or_none()
        if inserted_id is not None:
            await session.flush()
            return inserted_id, False

        existing = await session.execute(
            text(
                "SELECT id FROM agent_credential_bindings "
                "WHERE agent_id = :agent_id AND credential_id = :credential_id LIMIT 1"
            ),
            {"agent_id": agent_id, "credential_id": credential_id},
        )
        return existing.scalar_one(), True

    @staticmethod
    async def list_suspended_credential_ids(session: AsyncSession, agent_id: str) -> list[str]:
        """The credentials the agent holds a suspended binding to, via raw SQL (admin DB).

        A suspended binding is the operator's reversible cut-off for that
        agent and credential; the connect flow refuses a new connect that the
        suspended credential's API identity covers.
        """
        result = await session.execute(
            text(
                "SELECT credential_id FROM agent_credential_bindings "
                "WHERE agent_id = :agent_id AND suspended = true"
            ),
            {"agent_id": agent_id},
        )
        return [str(row[0]) for row in result.all()]

    @staticmethod
    async def list_expired_credential_ids(
        session: AsyncSession, agent_id: str, *, now: datetime | None = None
    ) -> list[str]:
        """The credentials the agent holds an expired, unsuspended binding to (admin DB).

        An expired binding no longer authorizes calls; only the operator can
        renew it, so the connect flow refuses a new connect that the expired
        credential's API identity covers (a second binding would route around
        the expiry). A suspended binding is left to
        :meth:`list_suspended_credential_ids`, which is reported first. Expiry
        is compared in Python against ``now`` (default: the clock), with the
        broker's rule.
        """
        result = await session.execute(
            text(
                f"SELECT credential_id, {GRANT_POLICY_COLUMNS} FROM agent_credential_bindings "
                "WHERE agent_id = :agent_id AND suspended = false "
                # Every limit that can end a binding, a used-up count included.
                "AND (expires_at IS NOT NULL OR max_idle_period IS NOT NULL "
                "OR max_quota IS NOT NULL)"
            ),
            {"agent_id": agent_id},
        )
        return [
            str(row.credential_id)
            for row in result.all()
            if grant_ended(GrantPolicy.from_row(row), now=now)
        ]

    @staticmethod
    async def unbind_agent_from_credential(
        session: AsyncSession,
        *,
        agent_id: str,
        credential_id: str,
    ) -> bool:
        """Delete a direct agent↔credential binding via raw SQL (admin DB).

        Mirror of ``bind_agent_to_credential`` for the connect flow's
        unhappy-terminal sweep: the pending credential is deleted
        control-side (its ``agent_permission_rules`` rows cascade with it),
        but the admin-DB binding row is cross-DB (no FK), so it must be
        removed explicitly or a ghost binding outlives the credential.
        Idempotent — returns True when a row was deleted.
        """
        result = await session.execute(
            text(
                "DELETE FROM agent_credential_bindings "
                "WHERE agent_id = :agent_id AND credential_id = :credential_id"
            ),
            {"agent_id": agent_id, "credential_id": credential_id},
        )
        await session.flush()
        return bool(getattr(result, "rowcount", 0))

    @staticmethod
    async def delete_bindings_for_credential(
        session: AsyncSession,
        *,
        credential_id: str,
    ) -> list[DeletedBindingRow]:
        """Delete every agent↔credential binding for a deleted credential (admin DB).

        The ``agent_credential_bindings`` table lives in the admin DB with no
        cross-DB foreign key to ``control.credentials``, so deleting a
        credential control-side must sweep its bindings explicitly (#1426) or
        orphan bindings stay active and keep any attached ``rule_set_id``
        undeletable. Returns the deleted rows (ordered by ``agent_id``) so the
        caller can record per-binding audit and telemetry entries.
        """
        rows = (
            await session.execute(
                text(
                    "DELETE FROM agent_credential_bindings "
                    "WHERE credential_id = :credential_id "
                    "RETURNING id, agent_id, credential_id, "
                    "(SELECT a.name FROM agents a "
                    "WHERE a.id = agent_credential_bindings.agent_id) AS agent_name"
                ),
                {"credential_id": credential_id},
            )
        ).all()
        await session.flush()
        deleted = [
            DeletedBindingRow(
                id=str(row[0]),
                agent_id=str(row[1]),
                credential_id=str(row[2]),
                agent_name=str(row[3]) if row[3] is not None else None,
            )
            for row in rows
        ]
        return sorted(deleted, key=lambda b: b.agent_id)
