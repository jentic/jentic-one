"""One operator-facing key rotation run: re-encrypt, then verify.

:func:`run_key_rotation` drives :mod:`jentic_one.shared.crypto.rotation` the
way an operator moves stored data to a new key: re-encrypt every persisted
value to its current write target in resumable batches, then scan again and
certify the result. The scan is separate from the rewrite so it also catches
values a not-yet-restarted process wrote with the old key during the run.

It backs the ``jentic_one rotate-encryption-keys`` command.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

from jentic_one.shared.crypto.rotation import (
    KeyRetirementError,
    RotationReport,
    rotate_encrypted_storage,
)
from jentic_one.shared.crypto.service import EncryptionService
from jentic_one.shared.db import DatabaseSession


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
    """

    verified: bool
    partial: bool
    rotation: RotationReport | None
    inventory: RotationReport | None
    detail: str


async def run_key_rotation(
    encryption: EncryptionService,
    *,
    control_db: DatabaseSession,
    admin_db: DatabaseSession,
    dry_run: bool = False,
    retire_key_id: str | None = None,
    batch_size: int = 100,
    max_batches: int | None = None,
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
    """
    rotation: RotationReport | None = None
    if not dry_run:
        rotation = await rotate_encrypted_storage(
            encryption,
            control_db=control_db,
            admin_db=admin_db,
            batch_size=batch_size,
            max_batches=max_batches,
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

    inventory = await rotate_encrypted_storage(
        encryption,
        control_db=control_db,
        admin_db=admin_db,
        dry_run=True,
        batch_size=batch_size,
    )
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
        "failures": [asdict(failure) for failure in report.failures],
    }


def outcome_as_dict(outcome: KeyRotationOutcome) -> dict[str, Any]:
    """A JSON-ready view of *outcome* for the command's ``--report`` file."""
    return {
        "verified": outcome.verified,
        "partial": outcome.partial,
        "detail": outcome.detail,
        "rotation": report_as_dict(outcome.rotation) if outcome.rotation else None,
        "inventory": report_as_dict(outcome.inventory) if outcome.inventory else None,
    }
