"""Caller authority over other users and grants comes from one resolver (#2203).

Before #2203 a caller's authority was worked out in about a dozen places, three
different ways, and the user-management guards read ``user_permission_grants``
by ``identity.sub``, which is always empty for an agent. These gates keep it in
one place:

- **Only the resolver builds an** ``ActorAuthority``. ``ActorAuthority(...)``
  from ``admin.services.permission_resolver`` is called nowhere in ``src``
  except that module, so a guard cannot be handed a caller set worked out
  some other way. (``shared.jobs.protocols.ActorAuthority`` is an unrelated
  broker type and is not checked.)
- **The guards take an** ``ActorAuthority``. ``ensure_can_manage``,
  ``ensure_can_change_email``, ``PermissionService.validate_grants`` and
  ``check_agent_permission_grant`` take ``caller: ActorAuthority``, never an
  ``Identity`` or a permission set.
- **Only allowlisted modules read the grant tables.** Calls to the read
  methods of ``UserPermissionGrantRepository`` and
  ``ActorPermissionGrantRepository`` are confined to ``_GRANT_READERS``. Entries
  marked "Phase 2" are the remaining copies in auth, which #2203's Phase 2
  moves onto the resolver; the list then shrinks to the resolver and the
  reads of a *target's* grants. The list must not go stale.
"""

from __future__ import annotations

import ast
import inspect
import typing
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from jentic_one.admin.services._support.user_management import (
    ensure_can_change_email,
    ensure_can_manage,
)
from jentic_one.admin.services.permission_resolver import ActorAuthority
from jentic_one.admin.services.permission_service import PermissionService
from jentic_one.auth.services.agent_permission_ceiling import check_agent_permission_grant
from tests.arch.conftest import SRC_ROOT, python_files_in

_RESOLVER_MODULE = "jentic_one.admin.services.permission_resolver"
_RESOLVER_PATH = "admin/services/permission_resolver.py"

_GRANT_REPOS = frozenset({"UserPermissionGrantRepository", "ActorPermissionGrantRepository"})
_GRANT_READS = frozenset(
    {
        "get_grants_for_user",
        "get_permission_sets",
        "list_for_users",
        "get_users_with_permission",
        "list_for_actor",
        "list_for_actors",
    }
)

#: Module (relative to ``src/jentic_one``) -> why it may read the grant tables.
_GRANT_READERS: dict[str, str] = {
    _RESOLVER_PATH: "the resolver: the caller's own grants and its owner's",
    "admin/services/permission_service.py": (
        "the target user's grants (set_assigned, get_assigned_for_user, project_for_users)"
    ),
    "admin/services/user_service.py": "the target user's grants (update, _load_manageable)",
    "auth/services/agent_service.py": (
        "the target agent's grants; Phase 2: _owner_effective moves onto the resolver"
    ),
    "auth/services/token_service.py": (
        "Phase 2: resolve_effective_scopes / _resolve_agent_owner_effective move onto the resolver"
    ),
    "auth/services/authorize_service.py": (
        "Phase 2: user_can_create_active_agent and the consentable-agent batch read move onto "
        "the resolver"
    ),
    "auth/services/assertion_service.py": (
        "Phase 2: the JWT-bearer grant mints from the agent's stored grants, as token_service does"
    ),
}


def _rel(path: Path) -> str:
    return path.relative_to(SRC_ROOT).as_posix()


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _authority_constructions(tree: ast.Module) -> list[int]:
    """Lines that call the resolver's ``ActorAuthority``, however it was imported."""
    names: set[str] = set()
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == _RESOLVER_MODULE:
            names |= {a.asname or a.name for a in node.names if a.name == "ActorAuthority"}
        elif isinstance(node, ast.ImportFrom) and node.module == "jentic_one.admin.services":
            modules |= {a.asname or a.name for a in node.names if a.name == "permission_resolver"}
        elif isinstance(node, ast.Import):
            modules |= {a.asname or a.name for a in node.names if a.name == _RESOLVER_MODULE}
    lines: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if (isinstance(func, ast.Name) and func.id in names) or (
            isinstance(func, ast.Attribute)
            and func.attr == "ActorAuthority"
            and ast.unparse(func.value) in modules
        ):
            lines.append(node.lineno)
    return lines


def _grant_reads(tree: ast.Module) -> list[int]:
    """Lines that touch a grant-table read method (called or not)."""
    return [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute)
        and node.attr in _GRANT_READS
        and isinstance(node.value, ast.Name)
        and node.value.id in _GRANT_REPOS
    ]


@pytest.mark.arch
def test_only_the_resolver_builds_an_actor_authority() -> None:
    violations = [
        f"{_rel(path)}:{line}"
        for path in python_files_in(SRC_ROOT)
        if _rel(path) != _RESOLVER_PATH
        for line in _authority_constructions(_parse(path))
    ]
    assert not violations, (
        "ActorAuthority is built only by PermissionResolver; get one from "
        "PermissionResolver.for_caller / for_actor instead:\n" + "\n".join(violations)
    )


_GUARDS: list[Callable[..., Any]] = [
    ensure_can_manage,
    ensure_can_change_email,
    PermissionService.validate_grants,
    check_agent_permission_grant,
]


@pytest.mark.arch
@pytest.mark.parametrize("guard", _GUARDS, ids=lambda g: g.__qualname__)
def test_guards_take_an_actor_authority(guard: Callable[..., Any]) -> None:
    hints = typing.get_type_hints(guard)
    params = inspect.signature(guard).parameters
    assert "caller" in params, f"{guard.__qualname__} must take `caller: ActorAuthority`"
    assert hints.get("caller") is ActorAuthority, (
        f"{guard.__qualname__}'s `caller` must be an ActorAuthority, not {hints.get('caller')}"
    )
    assert "identity" not in params, (
        f"{guard.__qualname__} must not take an Identity: the caller's authority comes "
        "from PermissionResolver.for_caller"
    )


@pytest.mark.arch
def test_only_allowlisted_modules_read_the_grant_tables() -> None:
    violations = [
        f"{_rel(path)}:{line}"
        for path in python_files_in(SRC_ROOT)
        if not _rel(path).startswith("admin/repos/") and _rel(path) not in _GRANT_READERS
        for line in _grant_reads(_parse(path))
    ]
    assert not violations, (
        "Read the caller's grants through PermissionResolver; a module that reads a "
        "target's grants goes in _GRANT_READERS with a reason:\n" + "\n".join(violations)
    )


@pytest.mark.arch
def test_grant_reader_allowlist_is_not_stale() -> None:
    stale = [
        module
        for module in sorted(_GRANT_READERS)
        if not (SRC_ROOT / module).exists() or not _grant_reads(_parse(SRC_ROOT / module))
    ]
    assert not stale, "Remove stale _GRANT_READERS entries:\n" + "\n".join(stale)


@pytest.mark.arch
def test_construction_finder_sees_aliases() -> None:
    """Self-check: an aliased or module-qualified construction is still caught."""
    tree = ast.parse(
        "from jentic_one.admin.services.permission_resolver import ActorAuthority as AA\n"
        "from jentic_one.admin.services import permission_resolver as pr\n"
        "from jentic_one.shared.jobs.protocols import ActorAuthority as Unrelated\n"
        "AA(actor_type=None)\n"
        "pr.ActorAuthority(actor_type=None)\n"
        "Unrelated(active=False, holds_permission=False)\n"
    )
    assert _authority_constructions(tree) == [4, 5]
