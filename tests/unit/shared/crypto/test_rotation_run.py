"""``run_key_rotation``: rewrite to the active key, then verify, on real SQLite."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from sqlalchemy import select

from jentic_one.control.core.schema.credentials import Credential
from jentic_one.control.core.schema.customer_api_keys import CustomerAPIKey
from jentic_one.control.core.schema.oauth_tokens import OAuthToken
from jentic_one.shared.config import EncryptionConfig, EncryptionKey
from jentic_one.shared.crypto import (
    LocalEncryptionService,
    oauth_access_token_context,
    oauth_refresh_token_context,
    oauth_refresh_token_scope,
    oauth_token_scope,
)
from jentic_one.shared.crypto.errors import EncryptionAccessDeniedError
from jentic_one.shared.crypto.rotation_run import outcome_as_dict, run_key_rotation
from jentic_one.testing.encryption import FakeBackendBehaviour, FakeEncryptionBackend
from tests.unit.shared.crypto.test_encryption import (
    _make_key,
    _make_sqlite_dbs,
    _seed_all_encrypted_families,
)

_SEEDED_VALUES = 14


async def test_rotation_moves_every_value_to_the_new_key_and_certifies_retirement(
    tmp_path: Path,
) -> None:
    old_key, new_key = _make_key("v1"), _make_key("v2")
    v1 = LocalEncryptionService(EncryptionConfig(active_id="v1", entries=[old_key]))
    v2 = LocalEncryptionService(EncryptionConfig(active_id="v2", entries=[old_key, new_key]))
    control_db, admin_db = await _make_sqlite_dbs(tmp_path)
    try:
        await _seed_all_encrypted_families(control_db, admin_db, v1)

        # A dry run inventories and fails verification, writing nothing.
        dry = await run_key_rotation(v2, dry_run=True, control_db=control_db, admin_db=admin_db)
        assert not dry.verified
        assert dry.rotation is None
        assert dry.inventory is not None
        assert dry.inventory.counts_by_key_after == {"v1": _SEEDED_VALUES}

        # A bounded run stops early, reports partial, and skips verification.
        partial = await run_key_rotation(
            v2, batch_size=1, max_batches=2, control_db=control_db, admin_db=admin_db
        )
        assert partial.partial and not partial.verified
        assert partial.inventory is None
        assert partial.rotation is not None
        assert "run the command again" in partial.detail

        # A full run resumes, rewrites the rest and certifies retirement of v1.
        full = await run_key_rotation(
            v2, retire_key_id="v1", control_db=control_db, admin_db=admin_db
        )
        assert full.verified and not full.partial
        assert full.inventory is not None
        assert full.inventory.counts_by_key_after == {"v2": _SEEDED_VALUES}
        assert full.rotation is not None
        assert full.rotation.rotated_values + partial.rotation.rotated_values == _SEEDED_VALUES

        # The data now decrypts without the old key at all.
        v2_only = LocalEncryptionService(EncryptionConfig(active_id="v2", entries=[new_key]))
        check = await run_key_rotation(
            v2_only, dry_run=True, control_db=control_db, admin_db=admin_db
        )
        assert check.verified
        assert check.inventory is not None and not check.inventory.failures

        # The report is JSON-serialisable and carries no secret material.
        document = json.dumps(outcome_as_dict(full))
        assert "apikey-secret-1" not in document
        assert json.loads(document)["inventory"]["families"]["oauth_tokens"]["scanned_values"] == 2
    finally:
        await control_db.close()
        await admin_db.close()


async def test_retiring_the_active_key_is_refused(tmp_path: Path) -> None:
    key = _make_key("v1")
    v1 = LocalEncryptionService(EncryptionConfig(active_id="v1", entries=[key]))
    control_db, admin_db = await _make_sqlite_dbs(tmp_path)
    try:
        await _seed_all_encrypted_families(control_db, admin_db, v1)
        outcome = await run_key_rotation(
            v1, control_db=control_db, admin_db=admin_db, retire_key_id="v1"
        )
        assert not outcome.verified
        assert "still the active encryption key" in outcome.detail
        # Nothing needed rewriting: every value was already on v1.
        assert outcome.rotation is not None and outcome.rotation.rotated_values == 0
    finally:
        await control_db.close()
        await admin_db.close()


async def test_a_failure_under_a_batch_cap_is_reported_not_called_partial(
    tmp_path: Path,
) -> None:
    """A run that finished within its cap but hit an unreadable value is verified, not 'partial'."""
    old_key, new_key = _make_key("v1"), _make_key("v2")
    v1 = LocalEncryptionService(EncryptionConfig(active_id="v1", entries=[old_key]))
    v2 = LocalEncryptionService(EncryptionConfig(active_id="v2", entries=[old_key, new_key]))
    control_db, admin_db = await _make_sqlite_dbs(tmp_path)
    try:
        await _seed_all_encrypted_families(control_db, admin_db, v1)
        async with control_db.transaction() as session:
            session.add(Credential(id="cred_bad", type="api_key", name="bad", api_vendor="acme"))
            session.add(
                CustomerAPIKey(
                    id="cak_bad", credential_id="cred_bad", encrypted_key="v1:not-valid-ciphertext"
                )
            )

        outcome = await run_key_rotation(
            v2, control_db=control_db, admin_db=admin_db, max_batches=1000
        )

        assert not outcome.partial
        assert not outcome.verified
        assert outcome.inventory is not None
        assert [f.row_id for f in outcome.inventory.failures] == ["cak_bad"]
        assert "run the command again" not in outcome.detail
    finally:
        await control_db.close()
        await admin_db.close()


async def test_a_backend_error_stops_the_run_and_a_rerun_resumes(tmp_path: Path) -> None:
    """A denied or throttled backend stops the run instead of failing every value.

    The outcome names the backend and key, writes nothing more, and a re-run once
    the backend is back finishes the job.
    """
    old_key, new_key = _make_key("v1"), _make_key("v2")
    v1 = LocalEncryptionService(EncryptionConfig(active_id="v1", entries=[old_key]))
    behaviour = FakeBackendBehaviour(
        fail_with=lambda: EncryptionAccessDeniedError(
            "denied",
            backend="test-fake",
            key_id="kms-1",
            purpose="credential.secret",
            operation="decrypt",
        ),
    )
    backend = FakeEncryptionBackend(
        LocalEncryptionService(EncryptionConfig(active_id="v2", entries=[old_key, new_key])),
        behaviour,
    )
    control_db, admin_db = await _make_sqlite_dbs(tmp_path)
    try:
        await _seed_all_encrypted_families(control_db, admin_db, v1)

        outcome = await run_key_rotation(backend, control_db=control_db, admin_db=admin_db)

        assert outcome.aborted and not outcome.verified and not outcome.partial
        assert outcome.abort_cause == {
            "backend": "test-fake",
            "code": "encryption_access_denied",
            "key_label": "kms-1",
            "purpose": "credential.secret",
            "operation": "decrypt",
            "message": "denied",
        }
        assert behaviour.calls == ["decrypt"]  # stopped at the first backend error
        assert outcome.rotation is not None and outcome.rotation.rotated_values == 0

        behaviour.fail_with = None
        rerun = await run_key_rotation(backend, control_db=control_db, admin_db=admin_db)
        assert rerun.verified and not rerun.aborted
        assert rerun.rotation is not None
        assert rerun.rotation.rotated_values == _SEEDED_VALUES
    finally:
        await control_db.close()
        await admin_db.close()


async def _seed_with_a_corrupt_row(root: Path, key: EncryptionKey) -> tuple[Any, Any]:
    root.mkdir()
    control_db, admin_db = await _make_sqlite_dbs(root)
    v1 = LocalEncryptionService(EncryptionConfig(active_id="v1", entries=[key]))
    await _seed_all_encrypted_families(control_db, admin_db, v1)
    async with control_db.transaction() as session:
        session.add(Credential(id="cred_bad", type="api_key", name="bad", api_vendor="acme"))
        session.add(
            CustomerAPIKey(
                id="cak_bad", credential_id="cred_bad", encrypted_key="v1:not-valid-ciphertext"
            )
        )
    return control_db, admin_db


async def test_a_cap_that_exactly_fits_the_work_is_not_partial(tmp_path: Path) -> None:
    """When the last allowed batch is the last needed, a leftover failure is a FAILED run."""
    old_key, new_key = _make_key("v1"), _make_key("v2")
    v2 = LocalEncryptionService(EncryptionConfig(active_id="v2", entries=[old_key, new_key]))

    # Learn how many batches the whole job takes on identical data.
    probe_dbs = await _seed_with_a_corrupt_row(tmp_path / "probe", old_key)
    try:
        needed = (
            await run_key_rotation(v2, control_db=probe_dbs[0], admin_db=probe_dbs[1], batch_size=2)
        ).rotation
        assert needed is not None
    finally:
        await probe_dbs[0].close()
        await probe_dbs[1].close()

    control_db, admin_db = await _seed_with_a_corrupt_row(tmp_path / "capped", old_key)
    try:
        outcome = await run_key_rotation(
            v2,
            control_db=control_db,
            admin_db=admin_db,
            batch_size=2,
            max_batches=needed.batches_executed,
        )
        assert not outcome.partial
        assert outcome.inventory is not None
        assert [f.row_id for f in outcome.inventory.failures] == ["cak_bad"]

        # One batch fewer leaves real work behind: that run is partial.
        control_db2, admin_db2 = await _seed_with_a_corrupt_row(tmp_path / "short", old_key)
        try:
            short = await run_key_rotation(
                v2,
                control_db=control_db2,
                admin_db=admin_db2,
                batch_size=2,
                max_batches=needed.batches_executed - 1,
            )
            assert short.partial
        finally:
            await control_db2.close()
            await admin_db2.close()
    finally:
        await control_db.close()
        await admin_db.close()


async def test_an_unreadable_value_is_a_classified_failure_and_the_run_goes_on(
    tmp_path: Path,
) -> None:
    """A corrupt ciphertext is a data problem, not an outage: counted, not a stop."""
    old_key, new_key = _make_key("v1"), _make_key("v2")
    control_db, admin_db = await _seed_with_a_corrupt_row(tmp_path / "kinds", old_key)
    try:
        v2 = LocalEncryptionService(EncryptionConfig(active_id="v2", entries=[old_key, new_key]))
        outcome = await run_key_rotation(v2, control_db=control_db, admin_db=admin_db)
        assert not outcome.aborted and not outcome.verified
        assert outcome.rotation is not None
        assert outcome.rotation.rotated_values == _SEEDED_VALUES
        document = outcome_as_dict(outcome)
        assert document["rotation"]["failures_by_kind"] == {"undecryptable": 1}
        assert document["rotation"]["failures"][0]["kind"] == "undecryptable"
    finally:
        await control_db.close()
        await admin_db.close()


class _ScopeRecorder(LocalEncryptionService):
    """A local service that records the scope of every prepared write."""

    def __init__(self, config: EncryptionConfig) -> None:
        super().__init__(config)
        self.scopes: list[Any] = []

    def prepare_write(self, scope: Any) -> Any:
        self.scopes.append(scope)
        return super().prepare_write(scope)


async def test_oauth_tokens_rotate_under_their_own_scopes(tmp_path: Path) -> None:
    old_key, new_key = _make_key("v1"), _make_key("v2")
    control_db, admin_db = await _make_sqlite_dbs(tmp_path)
    try:
        v1 = LocalEncryptionService(EncryptionConfig(active_id="v1", entries=[old_key]))
        await _seed_all_encrypted_families(control_db, admin_db, v1)
        v2 = _ScopeRecorder(EncryptionConfig(active_id="v2", entries=[old_key, new_key]))

        outcome = await run_key_rotation(v2, control_db=control_db, admin_db=admin_db)

        assert outcome.verified
        assert oauth_token_scope("cred_oauth_tok") in v2.scopes
        assert oauth_refresh_token_scope("cred_oauth_tok") in v2.scopes
        async with control_db.session() as session:
            row = (await session.execute(select(OAuthToken))).scalar_one()
        assert (
            await v2.decrypt(
                row.encrypted_access_token, context=oauth_access_token_context("cred_oauth_tok")
            )
            == "oauth-access-token"
        )
        assert row.encrypted_refresh_token is not None
        assert (
            await v2.decrypt(
                row.encrypted_refresh_token, context=oauth_refresh_token_context("cred_oauth_tok")
            )
            == "oauth-refresh-token"
        )
    finally:
        await control_db.close()
        await admin_db.close()
