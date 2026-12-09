"""OAuth access and refresh tokens: separate purposes, one prepared write for the pair."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager

import pytest

from jentic_one.shared.crypto import (
    LocalEncryptionService,
    Purpose,
    oauth_access_token_context,
    oauth_refresh_token_context,
    oauth_refresh_token_scope,
    oauth_token_scope,
)
from jentic_one.shared.crypto.contexts import FIELD_ACCESS_TOKEN, FIELD_REFRESH_TOKEN
from jentic_one.shared.crypto.errors import DecryptionError, EncryptionUnavailableError
from jentic_one.shared.crypto.oauth_tokens import prepare_oauth_token_write
from jentic_one.shared.crypto.service import EncryptionScope, PreparedWrite
from jentic_one.testing.encryption import (
    ContextBindingEncryptionBackend,
    FakeBackendBehaviour,
    FakeEncryptionBackend,
    keyset_config,
)

_CRED = "cred_oauth"


def _local() -> LocalEncryptionService:
    return LocalEncryptionService(keyset_config("v1"))


def test_the_refresh_token_has_its_own_purpose_and_context() -> None:
    access, refresh = oauth_access_token_context(_CRED), oauth_refresh_token_context(_CRED)
    assert access.purpose is Purpose.OAUTH_TOKEN
    assert refresh.purpose is Purpose.OAUTH_REFRESH_TOKEN
    assert refresh.scope == oauth_refresh_token_scope(_CRED) != oauth_token_scope(_CRED)
    # Different canonical AAD, so a binding backend refuses a swap either way.
    assert access.aad() != refresh.aad()


async def test_local_refresh_tokens_written_under_the_shared_purpose_still_decrypt() -> None:
    """Existing blobs: local binds no context for durable values, so no migration is needed."""
    local = _local()
    old_context = EncryptionScope(Purpose.OAUTH_TOKEN, "credential", _CRED).field(
        FIELD_REFRESH_TOKEN
    )
    blob = await local.encrypt("rt-old", context=old_context)
    assert await local.decrypt(blob, context=oauth_refresh_token_context(_CRED)) == "rt-old"
    # And local writes stay byte-compatible in format and key.
    new_blob = await local.encrypt("rt-new", context=oauth_refresh_token_context(_CRED))
    assert local.key_id_of(new_blob) == local.key_id_of(blob) == "v1"


async def test_one_prepared_write_seals_each_token_under_its_own_scope() -> None:
    behaviour = FakeBackendBehaviour()
    backend = FakeEncryptionBackend(_local(), behaviour)
    async with prepare_oauth_token_write(backend, _CRED) as write:
        assert behaviour.calls == ["prepare_write", "prepare_write"]  # both before any use
        assert write.scope == oauth_token_scope(_CRED)
        access = write.seal("at", field=FIELD_ACCESS_TOKEN)
        refresh = write.seal("rt", field=FIELD_REFRESH_TOKEN)
        with pytest.raises(ValueError, match="not an OAuth token field"):
            write.seal("x", field="encrypted_key")
    assert await backend.decrypt(access, context=oauth_access_token_context(_CRED)) == "at"
    assert await backend.decrypt(refresh, context=oauth_refresh_token_context(_CRED)) == "rt"
    with pytest.raises(RuntimeError):
        write.seal("late", field=FIELD_ACCESS_TOKEN)  # released on exit
    with pytest.raises(RuntimeError):
        write.seal("late", field=FIELD_REFRESH_TOKEN)


class _RefreshPrepareFails(LocalEncryptionService):
    """Prepares access-token writes normally; refuses the refresh-token one."""

    def __init__(self) -> None:
        super().__init__(keyset_config("v1"))
        self.access_write: PreparedWrite | None = None

    def prepare_write(self, scope: EncryptionScope) -> AbstractAsyncContextManager[PreparedWrite]:
        if scope.purpose is Purpose.OAUTH_REFRESH_TOKEN:
            return self._refuse()
        return self._record(super().prepare_write(scope))

    @asynccontextmanager
    async def _refuse(self) -> AsyncIterator[PreparedWrite]:
        raise EncryptionUnavailableError("throttled", backend="local")
        yield  # pragma: no cover

    @asynccontextmanager
    async def _record(
        self, inner: AbstractAsyncContextManager[PreparedWrite]
    ) -> AsyncIterator[PreparedWrite]:
        async with inner as write:
            self.access_write = write
            yield write


async def test_a_failed_refresh_token_prepare_fails_the_write_and_releases_the_other() -> None:
    backend = _RefreshPrepareFails()
    entered = False
    with pytest.raises(EncryptionUnavailableError):
        async with prepare_oauth_token_write(backend, _CRED):
            entered = True  # where the vendor call would go
    assert not entered
    assert backend.access_write is not None
    with pytest.raises(RuntimeError):
        backend.access_write.seal("late", field=FIELD_ACCESS_TOKEN)  # released


async def test_a_binding_backend_catches_a_swapped_token_context() -> None:
    """Write via one prepared write, read back: each token opens only under its own context."""
    backend = ContextBindingEncryptionBackend(_local())
    async with prepare_oauth_token_write(backend, _CRED) as write:
        access = write.seal("at", field=FIELD_ACCESS_TOKEN)
        refresh = write.seal("rt", field=FIELD_REFRESH_TOKEN)
    assert await backend.decrypt(access, context=oauth_access_token_context(_CRED)) == "at"
    assert await backend.decrypt(refresh, context=oauth_refresh_token_context(_CRED)) == "rt"
    with pytest.raises(DecryptionError):
        await backend.decrypt(refresh, context=oauth_access_token_context(_CRED))
    with pytest.raises(DecryptionError):
        await backend.decrypt(access, context=oauth_access_token_context("cred_other"))


async def test_a_binding_backend_keeps_the_context_through_rotation() -> None:
    cfg = keyset_config("v1", "v2")
    old = ContextBindingEncryptionBackend(LocalEncryptionService(cfg, active_key_id="v1"))
    new = ContextBindingEncryptionBackend(LocalEncryptionService(cfg, active_key_id="v2"))
    context = oauth_refresh_token_context(_CRED)
    blob = await old.encrypt("rt", context=context)

    rotated, changed = await new.reencrypt(blob, context=context)

    assert changed
    assert new.key_id_of(rotated) == "v2"
    assert await new.decrypt(rotated, context=context) == "rt"
    # Rotating under the wrong context fails instead of silently rebinding the value.
    with pytest.raises(DecryptionError):
        await new.reencrypt(blob, context=oauth_access_token_context(_CRED))
