"""One operator-facing key rotation run: re-encrypt, then verify.

:func:`run_key_rotation` drives :mod:`jentic_one.shared.crypto.rotation` the
way an operator moves stored data to a new key: re-encrypt every persisted
value to its current write target in resumable batches, then scan again and
certify the result. The scan is separate from the rewrite so it also catches
values a not-yet-restarted process wrote with the old key during the run.

It backs the ``jentic_one keys`` commands and the deprecated
``rotate-encryption-keys``.
"""

from __future__ import annotations

import time
from collections import Counter
from dataclasses import asdict, dataclass, replace
from typing import Any

from jentic_one.shared.crypto.rotation import (
    KeyRetirementError,
    RotationAbortedError,
    RotationReport,
    rotate_encrypted_storage,
)
from jentic_one.shared.crypto.service import EncryptionService
from jentic_one.shared.db import DatabaseSession
from jentic_one.shared.resilience.pacer import Pacer


@dataclass(frozen=True, slots=True)
class KeyRotationOutcome:
    """Result of one :func:`run_key_rotation` call.

    Attributes:
        verified: True when the final scan certifies the goal: every value is at
            its write target, or ``retire_key_id`` is no longer referenced.
        partial: True when ``max_batches`` stopped the rewrite before the end.
        rotation: The rewrite pass, or ``None`` for a dry run.
        inventory: The final read-only scan the verdict is based on, or ``None``
            when a partial run skipped it.
        detail: One sentence explaining the verdict.
        aborted: True when the backend failed and the run stopped early.
            Batches committed before the stop are kept.
        abort_cause: Which backend, key, purpose and operation failed, when
            ``aborted``. Never key material.
        max_rps: The pace the run was held to, if any.
        backend_calls: Paced backend calls made, when a pace was set.
        elapsed_s: Wall-clock seconds the run took.
    """

    verified: bool
    partial: bool
    rotation: RotationReport | None
    inventory: RotationReport | None
    detail: str
    aborted: bool = False
    abort_cause: dict[str, str | None] | None = None
    max_rps: float | None = None
    backend_calls: int | None = None
    elapsed_s: float = 0.0


async def run_key_rotation(
    encryption: EncryptionService,
    *,
    control_db: DatabaseSession,
    admin_db: DatabaseSession,
    dry_run: bool = False,
    retire_key_id: str | None = None,
    batch_size: int = 100,
    max_batches: int | None = None,
    max_rps: float | None = None,
) -> KeyRotationOutcome:
    """Re-encrypt stored values to their write targets, then verify.

    Args:
        encryption: The configured backend; its active key is the target.
        control_db: The control database.
        admin_db: The admin database.
        dry_run: Only inventory and verify; write nothing.
        retire_key_id: Verify that this key is no longer referenced, instead of
            verifying that every value is at its write target.
        batch_size: Rows per page and per write transaction.
        max_batches: Stop the rewrite after this many write batches. A later run
            resumes where this one stopped.
        max_rps: Hold backend calls (each authentication read and each prepared
            write) to this many per second.

    A backend failure stops the run: the outcome is ``aborted`` and names the
    failing backend, key, purpose and operation.
    """
    pacer = Pacer(max_rps) if max_rps is not None else None
    started = time.monotonic()
    try:
        outcome = await _rotate_then_verify(
            encryption,
            control_db=control_db,
            admin_db=admin_db,
            dry_run=dry_run,
            retire_key_id=retire_key_id,
            batch_size=batch_size,
            max_batches=max_batches,
            pacer=pacer,
        )
    except RotationAbortedError as exc:
        cause = exc.describe()
        outcome = KeyRotationOutcome(
            verified=False,
            partial=False,
            rotation=exc.report if not dry_run else None,
            inventory=exc.report if dry_run else None,
            detail=(
                f"Stopped: encryption backend '{cause['backend']}' failed "
                f"({cause['code']}) on key '{cause['key_label']}'. Batches already "
                "written are kept; fix the backend and run the command again."
            ),
            aborted=True,
            abort_cause=cause,
        )
    return _with_pace(outcome, pacer, started)


async def inventory_key_usage(
    encryption: EncryptionService,
    *,
    control_db: DatabaseSession,
    admin_db: DatabaseSession,
    batch_size: int = 100,
    max_rps: float | None = None,
) -> KeyRotationOutcome:
    """One read-only scan: what is stored under which key, with no verdict.

    ``verified`` is True when every value could be read. It says nothing about
    whether values still need rewriting; :func:`run_key_rotation` with
    ``dry_run`` gives that verdict.
    """
    pacer = Pacer(max_rps) if max_rps is not None else None
    started = time.monotonic()
    try:
        inventory = await rotate_encrypted_storage(
            encryption,
            control_db=control_db,
            admin_db=admin_db,
            dry_run=True,
            batch_size=batch_size,
            pacer=pacer,
        )
    except RotationAbortedError as exc:
        cause = exc.describe()
        outcome = KeyRotationOutcome(
            verified=False,
            partial=False,
            rotation=None,
            inventory=exc.report,
            detail=(
                f"Stopped: encryption backend '{cause['backend']}' failed "
                f"({cause['code']}) on key '{cause['key_label']}'."
            ),
            aborted=True,
            abort_cause=cause,
        )
        return _with_pace(outcome, pacer, started)
    detail = (
        f"Scanned {inventory.scanned_values} stored value(s); "
        f"{inventory.remaining_non_active_values} need rewriting to their write key."
        if not inventory.failures
        else f"{len(inventory.failures)} stored value(s) could not be read."
    )
    outcome = KeyRotationOutcome(
        verified=not inventory.failures,
        partial=False,
        rotation=None,
        inventory=inventory,
        detail=detail,
    )
    return _with_pace(outcome, pacer, started)


def _with_pace(
    outcome: KeyRotationOutcome, pacer: Pacer | None, started: float
) -> KeyRotationOutcome:
    return replace(
        outcome,
        max_rps=pacer.rate_per_s if pacer is not None else None,
        backend_calls=pacer.acquired if pacer is not None else None,
        elapsed_s=round(time.monotonic() - started, 3),
    )


async def _rotate_then_verify(
    encryption: EncryptionService,
    *,
    control_db: DatabaseSession,
    admin_db: DatabaseSession,
    dry_run: bool,
    retire_key_id: str | None,
    batch_size: int,
    max_batches: int | None,
    pacer: Pacer | None,
) -> KeyRotationOutcome:
    rotation: RotationReport | None = None
    if not dry_run:
        rotation = await rotate_encrypted_storage(
            encryption,
            control_db=control_db,
            admin_db=admin_db,
            batch_size=batch_size,
            max_batches=max_batches,
            pacer=pacer,
        )
        # Partial only when the batch cap held back rewrites it could have made.
        # A run whose only leftovers are failures (undecryptable values, rows
        # changed underneath it) is not partial: it goes on to verification,
        # which reports what is wrong.
        if rotation.stopped_by_batch_cap:
            return KeyRotationOutcome(
                verified=False,
                partial=True,
                rotation=rotation,
                inventory=None,
                detail=(
                    f"Stopped after {rotation.batches_executed} batch(es) with "
                    f"{rotation.remaining_non_active_values} value(s) still to rewrite; "
                    "run the command again to continue."
                ),
            )

    try:
        inventory = await rotate_encrypted_storage(
            encryption,
            control_db=control_db,
            admin_db=admin_db,
            dry_run=True,
            batch_size=batch_size,
            pacer=pacer,
        )
    except RotationAbortedError as exc:
        # The verifying scan stopped: report the rewrite pass that did finish.
        if rotation is not None:
            exc.report = rotation
        raise
    try:
        inventory.verify_key_retired(retire_key_id)
    except KeyRetirementError as exc:
        return KeyRotationOutcome(
            verified=False, partial=False, rotation=rotation, inventory=inventory, detail=str(exc)
        )
    detail = (
        f"No stored value references key '{retire_key_id}'; it can be removed from the keyset."
        if retire_key_id is not None
        else "Every stored value is encrypted with its current write key."
    )
    return KeyRotationOutcome(
        verified=True, partial=False, rotation=rotation, inventory=inventory, detail=detail
    )


def report_as_dict(report: RotationReport) -> dict[str, Any]:
    """A JSON-ready view of *report*: totals, key counts, per-family stats and failures.

    Failures carry row ids, key ids and error messages, never ciphertext or plaintext.
    """
    return {
        "active_key_id": report.active_key_id,
        "write_key_ids": list(report.write_key_ids),
        "dry_run": report.dry_run,
        "batches_executed": report.batches_executed,
        "stopped_by_batch_cap": report.stopped_by_batch_cap,
        "scanned_rows": report.scanned_rows,
        "scanned_values": report.scanned_values,
        "rotated_rows": report.rotated_rows,
        "rotated_values": report.rotated_values,
        "remaining_values": report.remaining_non_active_values,
        "counts_by_key_before": dict(report.counts_by_key_before),
        "counts_by_key_after": dict(report.counts_by_key_after),
        "families": {
            family: {
                "database": stats.database,
                "table": stats.table,
                "scanned_values": stats.scanned_values,
                "rotated_values": stats.rotated_values,
                "remaining_values": stats.remaining_non_active_values,
                "counts_by_key": dict(stats.counts_by_key_after),
                "failures": len(stats.failures),
            }
            for family, stats in sorted(report.by_family.items())
        },
        "failures_by_kind": dict(Counter(failure.kind for failure in report.failures)),
        "failures": [asdict(failure) for failure in report.failures],
    }


def outcome_as_dict(outcome: KeyRotationOutcome) -> dict[str, Any]:
    """A JSON-ready view of *outcome* for the command's ``--report`` file."""
    return {
        "verified": outcome.verified,
        "partial": outcome.partial,
        "aborted": outcome.aborted,
        "abort_cause": outcome.abort_cause,
        "detail": outcome.detail,
        "max_rps": outcome.max_rps,
        "backend_calls": outcome.backend_calls,
        "elapsed_s": outcome.elapsed_s,
        "effective_rps": (
            round(outcome.backend_calls / outcome.elapsed_s, 3)
            if outcome.backend_calls and outcome.elapsed_s > 0
            else None
        ),
        "rotation": report_as_dict(outcome.rotation) if outcome.rotation else None,
        "inventory": report_as_dict(outcome.inventory) if outcome.inventory else None,
    }
