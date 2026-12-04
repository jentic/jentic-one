"""Cross-database reads against admin tables for the control module.

Existence checks and cross-DB lookups share one seam: raw SQL (text()) so the
control module never imports admin ORM models.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any, NamedTuple

from sqlalchemy import Boolean, String, bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import BindParameter

from jentic_one.shared.auth.expiry import as_utc
from jentic_one.shared.auth.grant_policy import GRANT_POLICY_COLUMNS, GrantPolicy, grant_ended
from jentic_one.shared.db.locks import lock_credential_bindings
from jentic_one.shared.db.types import UTCDateTime
from jentic_one.shared.pagination import Cursor


class RuleSetBoundAgentRow(NamedTuple):
    """Result row for agents bound through a rule set, with the credential each uses.

    ``agent_owner_id`` rides along because visibility of these rows is decided
    per credential, by the caller's relationship to each one, which no single
    SQL predicate can express.
    """

    agent_id: str
    agent_name: str
    agent_status: str
    agent_owner_id: str | None
    credential_id: str


class CredentialBoundAgentRow(NamedTuple):
    """Result row for agents directly bound to a credential."""

    binding_id: str
    agent_id: str
    agent_name: str
    agent_status: str
    bound_at: datetime
    suspended: bool
    rule_set_id: str | None
    # Why the binding is suspended (e.g. ``api_deleted``); None when active or
    # suspended by hand.
    suspended_reason: str | None = None
    agent_owner_id: str | None = None
    # When the binding stops authorizing calls (fixed expiry); None never expires.
    expires_at: datetime | None = None
    # Latest recorded execution by the agent through the credential; None when
    # never used or not looked up (see :meth:`last_used_by_agents`).
    last_used_at: datetime | None = None
    # The idle limit (seconds) and its clock: the binding's own last-use stamp
    # and when it was granted or last renewed.
    max_idle_period: int | None = None
    idle_used_at: datetime | None = None
    renewed_at: datetime | None = None
    idle_warning: bool = False
    # Use count (None = unlimited) and the uses left.
    max_quota: int | None = None
    quota_remaining: int | None = None
    # What a call through it gets once it has ended (``hold`` or ``refuse``).
    after_expiry: str = "hold"

    def policy(self) -> GrantPolicy:
        """The binding's policy, against the idle clock's own use stamp."""
        return GrantPolicy(
            expires_at=self.expires_at,
            max_idle_period=self.max_idle_period,
            last_attempted_use_at=self.idle_used_at,
            renewed_at=self.renewed_at,
            bound_at=self.bound_at,
            max_quota=self.max_quota,
            quota_remaining=self.quota_remaining,
        )


class AgentVisibility(NamedTuple):
    """Which bound agents a caller may see: itself, or agents owned by ``owner_ids``."""

    self_id: str
    owner_ids: tuple[str, ...]


class AgentCredentialBindingRow(NamedTuple):
    """Direct agent↔credential binding existence-check row (theme 5 phase 1).

    ``agent_name`` is the bound agent's display name (``None`` when its row is
    gone). ``credential_name`` lives in the control DB, so this repository
    never sets it; the credential service fills it from the row it loaded.
    """

    binding_id: str
    suspended: bool
    rule_set_id: str | None
    agent_name: str | None = None
    credential_name: str | None = None
    #: When the binding stops authorizing calls; ``None`` never expires.
    expires_at: datetime | None = None
    #: The binding's whole policy (end date, idle limit and its clock).
    policy: GrantPolicy = GrantPolicy()


class RuleSetBindingRow(NamedTuple):
    """A direct binding attached to a shared rule set, with its agent's owner."""

    binding_id: str
    agent_id: str
    agent_name: str
    owner_id: str | None
    credential_id: str
    rule_set_id: str


class PrerequisiteRepository:
    """Cross-DB reads (existence checks + lookups) without admin imports."""

    @staticmethod
    async def active_user_exists(session: AsyncSession, *, user_id: str) -> bool:
        """Return True if an active user with this id exists (admin DB).

        A cross-DB existence check that lets a control-side caller validate a
        user id without importing admin ORM models (e.g. before recording a
        reference to a user). Returns False for unknown or deactivated users.
        """
        result = await session.execute(
            text("SELECT 1 FROM users WHERE id = :user_id AND active = true LIMIT 1"),
            {"user_id": user_id},
        )
        return result.scalar_one_or_none() is not None

    @staticmethod
    async def filter_user_ids_with_permission(
        session: AsyncSession, *, user_ids: Sequence[str], permission: str
    ) -> set[str]:
        """Return the subset of ``user_ids`` holding ``permission`` as a direct grant (admin DB)."""
        if not user_ids:
            return set()
        result = await session.execute(
            text(
                "SELECT DISTINCT user_id FROM user_permission_grants "
                "WHERE permission = :permission AND user_id IN :user_ids"
            ).bindparams(bindparam("user_ids", expanding=True)),
            {"permission": permission, "user_ids": list(user_ids)},
        )
        return {str(row[0]) for row in result.fetchall()}

    @staticmethod
    async def list_credential_ids_for_agent(
        session: AsyncSession, *, agent_id: str, now: datetime | None = None
    ) -> list[str]:
        """Return the credential ids the agent is directly and actively bound to.

        Read-scoping seam (theme 5 phase 1): an agent must be able to read a
        credential it is bound to even when it owns nothing — same
        orphaned-agent rationale as issues #665/#682. Suspended and expired
        bindings grant no visibility: both are a cut-off, so the agent keeps
        seeing the binding (with its flags) in ``/me`` but loses the widened
        read of the credential itself until it is resumed or renewed. Expiry
        is compared in Python against ``now`` (default: the clock), with the
        broker's rule (:func:`grant_ended`). Runs against an admin
        session and returns plain ids for ``build_access_filters`` (the
        control scoping module must not import admin ORM models or query
        across databases).
        """
        result = await session.execute(
            text(
                f"SELECT credential_id, {GRANT_POLICY_COLUMNS} FROM agent_credential_bindings "
                "WHERE agent_id = :agent_id AND suspended = false"
            ),
            {"agent_id": agent_id},
        )
        return [
            str(row.credential_id)
            for row in result.fetchall()
            if not grant_ended(GrantPolicy.from_row(row), now=now)
        ]

    @staticmethod
    async def list_agent_ids_owned_by(session: AsyncSession, *, owner_id: str) -> list[str]:
        """Return the ids of every agent whose ``owner_id`` is ``owner_id``.

        Read-scoping seam for connect sessions: the owner of an agent may read
        the sessions the agent opened and their pending credentials. Runs
        against an admin session and returns plain ids for
        ``build_access_filters(owned_agent_ids=...)`` (the control scoping
        module must not import admin ORM models or query across databases).
        Archived agents are included — their sessions stay readable to the
        owner until they end.
        """
        result = await session.execute(
            text("SELECT id FROM agents WHERE owner_id = :owner_id"),
            {"owner_id": owner_id},
        )
        return [str(row[0]) for row in result.fetchall()]

    @staticmethod
    async def lock_bindings_for_credential(session: AsyncSession, *, credential_id: str) -> None:
        """Hold the credential's binding lock until the admin transaction ends.

        No binding to the credential can be created meanwhile, so a
        :meth:`list_agents_for_credential` read in the same transaction stays
        accurate until it commits or rolls back.
        """
        await lock_credential_bindings(session, credential_id)

    @staticmethod
    async def list_agents_for_credential(
        session: AsyncSession,
        *,
        credential_id: str,
        cursor: Cursor | None = None,
        limit: int = 50,
        visible_to: AgentVisibility | None = None,
    ) -> list[CredentialBoundAgentRow]:
        """Return agents directly bound to a credential, paginated by (bound_at DESC, id DESC).

        The reverse lookup behind ``GET /credentials/{id}/agents``, reading
        ``agent_credential_bindings``. Suspended bindings
        are included (with their flag and reason) so the
        credential-detail view can show a reversible cut-off, not hide it.

        ``visible_to`` narrows the rows to agents the caller may see (see
        :class:`AgentVisibility`); ``None`` returns every bound agent.
        """
        conditions = ["b.credential_id = :credential_id"]
        params: dict[str, object] = {"credential_id": credential_id, "limit": limit}
        bind_params: list[BindParameter[Any]] = []
        if cursor is not None:
            conditions.append(
                "(b.bound_at < :cursor_ts OR (b.bound_at = :cursor_ts AND b.id < :cursor_id))"
            )
            params.update(cursor_ts=cursor.timestamp, cursor_id=cursor.id)
            # Typed so SQLite compares against the stored timestamp format.
            bind_params.append(bindparam("cursor_ts", type_=UTCDateTime()))
        if visible_to is not None:
            conditions.append("(a.id = :self_id OR a.owner_id IN :owner_ids)")
            params.update(self_id=visible_to.self_id, owner_ids=list(visible_to.owner_ids))
            bind_params.append(bindparam("owner_ids", expanding=True))

        stmt = text(
            "SELECT b.id, a.id, a.name, a.status, b.bound_at, b.suspended, b.rule_set_id, "
            "b.suspended_reason, a.owner_id, b.expires_at, "
            "b.max_idle_period, b.last_attempted_use_at, b.renewed_at, b.idle_warning, "
            "b.max_quota, b.quota_remaining, b.after_expiry "
            "FROM agent_credential_bindings b "
            "JOIN agents a ON a.id = b.agent_id "
            f"WHERE {' AND '.join(conditions)} "
            "ORDER BY b.bound_at DESC, b.id DESC "
            "LIMIT :limit"
        )
        if bind_params:
            stmt = stmt.bindparams(*bind_params)
        # Typed result columns: SQLite returns raw strings and integers otherwise.
        typed = stmt.columns(
            bound_at=UTCDateTime(),
            suspended=Boolean(),
            expires_at=UTCDateTime(),
            last_attempted_use_at=UTCDateTime(),
            renewed_at=UTCDateTime(),
        )
        result = await session.execute(typed, params)
        return [
            CredentialBoundAgentRow(
                binding_id=row[0],
                agent_id=row[1],
                agent_name=row[2],
                agent_status=row[3],
                bound_at=row[4],
                suspended=row[5],
                rule_set_id=row[6],
                suspended_reason=row[7],
                agent_owner_id=row[8],
                expires_at=row[9],
                max_idle_period=row[10],
                idle_used_at=as_utc(row[11]) if row[11] is not None else None,
                renewed_at=as_utc(row[12]) if row[12] is not None else None,
                idle_warning=bool(row[13]),
                max_quota=row[14],
                quota_remaining=row[15],
                after_expiry=row[16] or "hold",
            )
            for row in result.fetchall()
        ]

    @staticmethod
    async def list_agents_for_rule_set(
        session: AsyncSession,
        *,
        rule_set_id: str,
        limit: int = 50,
        visible_to: AgentVisibility | None = None,
    ) -> list[RuleSetBoundAgentRow]:
        """Agents whose binding points at a shared rule set, on any credential.

        Changing the set is one write to rows every one of those bindings
        reads, so a review of such a change names them: the credential the
        edit was opened on is only part of its reach. ``visible_to`` narrows
        the rows exactly as :meth:`list_agents_for_credential` does; a caller
        whose visibility differs per credential passes ``None`` and decides
        row by row, from the credential and owner each row carries.
        """
        conditions = ["b.rule_set_id = :rule_set_id"]
        params: dict[str, object] = {"rule_set_id": rule_set_id, "limit": limit}
        bind_params: list[BindParameter[Any]] = []
        if visible_to is not None:
            conditions.append("(a.id = :self_id OR a.owner_id IN :owner_ids)")
            params.update(self_id=visible_to.self_id, owner_ids=list(visible_to.owner_ids))
            bind_params.append(bindparam("owner_ids", expanding=True))

        stmt = text(
            "SELECT a.id, a.name, a.status, a.owner_id, b.credential_id "
            "FROM agent_credential_bindings b "
            "JOIN agents a ON a.id = b.agent_id "
            f"WHERE {' AND '.join(conditions)} "
            "ORDER BY b.bound_at DESC, b.id DESC "
            "LIMIT :limit"
        )
        if bind_params:
            stmt = stmt.bindparams(*bind_params)
        result = await session.execute(stmt, params)
        return [RuleSetBoundAgentRow(*row) for row in result.fetchall()]

    @staticmethod
    async def last_used_by_agents(
        session: AsyncSession, *, credential_id: str, agent_ids: Sequence[str]
    ) -> dict[str, datetime]:
        """Latest ``execution_records.started_at`` per agent through one credential.

        "Last used" for the credential's bound agents: any recorded call counts,
        whatever its outcome. An agent with no recorded call is absent.
        """
        if not agent_ids:
            return {}
        stmt = (
            text(
                "SELECT actor_id, MAX(started_at) AS last_used_at FROM execution_records "
                "WHERE credential_id = :credential_id AND actor_id IN :agent_ids "
                "GROUP BY actor_id"
            )
            .bindparams(bindparam("agent_ids", expanding=True))
            # Typed: SQLite returns the raw stored string otherwise.
            .columns(actor_id=String(), last_used_at=UTCDateTime())
        )
        result = await session.execute(
            stmt, {"credential_id": credential_id, "agent_ids": list(agent_ids)}
        )
        return {str(row[0]): row[1] for row in result.fetchall() if row[1] is not None}

    @staticmethod
    async def get_agent_credential_binding(
        session: AsyncSession,
        *,
        agent_id: str,
        credential_id: str,
        visible_to: AgentVisibility | None = None,
    ) -> AgentCredentialBindingRow | None:
        """Return the direct binding's (id, suspended, rule set, agent name, expiry), or ``None``.

        Existence check for the per-binding permission endpoints (theme 5
        phase 1): the binding row lives in the admin DB while the rules live
        in the control DB, so the rules endpoints bridge the same seam the
        reverse lookup above does. ``rule_set_id`` rides along so the dry-run
        endpoint can evaluate an attached shared set instead of inline rules.

        ``visible_to`` applies the same agent narrowing as
        :meth:`list_agents_for_credential`: a binding whose agent the caller
        may not see returns ``None``, exactly like a missing binding.
        """
        params: dict[str, object] = {"agent_id": agent_id, "credential_id": credential_id}
        where = "b.agent_id = :agent_id AND b.credential_id = :credential_id"
        if visible_to is None:
            stmt = text(
                "SELECT b.id, b.suspended, b.rule_set_id, a.name, b.expires_at, "
                "b.max_idle_period, b.last_attempted_use_at, b.renewed_at, b.bound_at, "
                "b.max_quota, b.quota_remaining "
                "FROM agent_credential_bindings b "
                "LEFT JOIN agents a ON a.id = b.agent_id "
                f"WHERE {where}"
            )
        else:
            params.update(self_id=visible_to.self_id, owner_ids=list(visible_to.owner_ids))
            stmt = text(
                "SELECT b.id, b.suspended, b.rule_set_id, a.name, b.expires_at, "
                "b.max_idle_period, b.last_attempted_use_at, b.renewed_at, b.bound_at, "
                "b.max_quota, b.quota_remaining "
                "FROM agent_credential_bindings b "
                "JOIN agents a ON a.id = b.agent_id "
                f"WHERE {where} AND (a.id = :self_id OR a.owner_id IN :owner_ids)"
            ).bindparams(bindparam("owner_ids", expanding=True))
        result = await session.execute(stmt, params)
        row = result.fetchone()
        if row is None:
            return None
        return AgentCredentialBindingRow(
            binding_id=str(row[0]),
            suspended=bool(row[1]),
            rule_set_id=str(row[2]) if row[2] is not None else None,
            agent_name=str(row[3]) if row[3] is not None else None,
            expires_at=as_utc(row[4]) if row[4] is not None else None,
            policy=GrantPolicy(
                expires_at=row[4],
                max_idle_period=row[5],
                last_attempted_use_at=row[6],
                renewed_at=row[7],
                bound_at=row[8],
                max_quota=row[9],
                quota_remaining=row[10],
            ),
        )

    @staticmethod
    async def set_binding_rule_set(
        session: AsyncSession,
        *,
        agent_id: str,
        credential_id: str,
        rule_set_id: str | None,
    ) -> bool:
        """Point a direct binding at a shared rule set (or back to inline rules).

        Cross-DB write (control surface → admin table), same raw-SQL seam as
        the reads above. ``None`` detaches:
        the binding's inline ``agent_permission_rules`` rows apply again.
        Returns ``False`` when no such binding exists.
        """
        result = await session.execute(
            text(
                "UPDATE agent_credential_bindings SET rule_set_id = :rule_set_id "
                "WHERE agent_id = :agent_id AND credential_id = :credential_id"
            ),
            {"rule_set_id": rule_set_id, "agent_id": agent_id, "credential_id": credential_id},
        )
        return bool(result.rowcount)  # type: ignore[attr-defined]

    @staticmethod
    async def resume_binding(session: AsyncSession, *, agent_id: str, credential_id: str) -> bool:
        """Switch a suspended direct binding back on (admin DB, raw SQL).

        Clears ``suspended_reason`` like the admin repository's resume.
        Returns ``False`` when no such binding exists.
        """
        result = await session.execute(
            text(
                "UPDATE agent_credential_bindings SET suspended = :off, suspended_reason = NULL "
                "WHERE agent_id = :agent_id AND credential_id = :credential_id"
            ),
            {"off": False, "agent_id": agent_id, "credential_id": credential_id},
        )
        return bool(result.rowcount)  # type: ignore[attr-defined]

    @staticmethod
    async def count_bindings_for_rule_set(session: AsyncSession, rule_set_id: str) -> int:
        """Count direct bindings referencing a shared rule set (admin DB).

        Guards rule-set deletion: a set still pointed at by bindings must not
        vanish under them (the pointer is FK-less across the DB seam, so the
        application enforces the invariant).
        """
        result = await session.execute(
            text("SELECT COUNT(*) FROM agent_credential_bindings WHERE rule_set_id = :rule_set_id"),
            {"rule_set_id": rule_set_id},
        )
        return int(result.scalar_one())

    @staticmethod
    async def count_bindings_for_rule_set_by_credential(
        session: AsyncSession,
        rule_set_id: str,
        *,
        visible_to: AgentVisibility,
    ) -> dict[str, tuple[int, int]]:
        """Per-credential ``(total_count, agent_visible_count)`` for a rule set (admin DB).

        Pairs with a control-DB credential visibility lookup so a non-admin
        caller's ``binding_count`` on ``GET /permission-rule-sets/{id}``
        counts only bindings they can read (#1858): ``total_count`` applies to
        credentials the caller created (where every bound agent is visible),
        and ``agent_visible_count`` applies to credentials visible through any
        other read grant (where only agents matching ``visible_to`` are visible).
        """
        owner_match = (
            "a.id = :self_id OR a.owner_id IN :owner_ids"
            if visible_to.owner_ids
            else "a.id = :self_id"
        )
        stmt = text(
            "SELECT b.credential_id, COUNT(*), "
            f"COALESCE(SUM(CASE WHEN {owner_match} THEN 1 ELSE 0 END), 0) "
            "FROM agent_credential_bindings b "
            "JOIN agents a ON a.id = b.agent_id "
            "WHERE b.rule_set_id = :rule_set_id "
            "GROUP BY b.credential_id"
        )
        params: dict[str, object] = {
            "rule_set_id": rule_set_id,
            "self_id": visible_to.self_id,
        }
        if visible_to.owner_ids:
            stmt = stmt.bindparams(bindparam("owner_ids", expanding=True))
            params["owner_ids"] = list(visible_to.owner_ids)
        result = await session.execute(stmt, params)
        return {str(row[0]): (int(row[1]), int(row[2])) for row in result.fetchall()}

    @staticmethod
    async def list_rule_set_bindings_page(
        session: AsyncSession, *, after_id: str | None = None, limit: int = 1000
    ) -> list[RuleSetBindingRow]:
        """One page of the direct bindings attached to a shared rule set (admin DB).

        Keyset-paginated by binding id (pass the last row's ``binding_id`` as
        ``after_id``), so a caller can walk every attached binding with
        bounded memory and no parameter list sized by the data.
        """
        conditions = ["b.rule_set_id IS NOT NULL"]
        params: dict[str, object] = {"limit": limit}
        if after_id is not None:
            conditions.append("b.id > :after_id")
            params["after_id"] = after_id
        result = await session.execute(
            text(
                "SELECT b.id, a.id, a.name, a.owner_id, b.credential_id, b.rule_set_id "
                "FROM agent_credential_bindings b "
                "JOIN agents a ON a.id = b.agent_id "
                f"WHERE {' AND '.join(conditions)} "
                "ORDER BY b.id "
                "LIMIT :limit"
            ),
            params,
        )
        return [
            RuleSetBindingRow(
                binding_id=str(row[0]),
                agent_id=str(row[1]),
                agent_name=str(row[2]),
                owner_id=str(row[3]) if row[3] is not None else None,
                credential_id=str(row[4]),
                rule_set_id=str(row[5]),
            )
            for row in result.fetchall()
        ]
