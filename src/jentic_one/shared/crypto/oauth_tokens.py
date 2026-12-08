"""One prepared write for a credential's OAuth access and refresh tokens.

The access token and the refresh token have different purposes
(``credential.oauth_token`` and ``credential.oauth_refresh_token``), so a
backend gives them different data keys and reading an access token never
opens a refresh token. Every place that stores a token pair prepares both
writes here, before the vendor call, so all backend I/O happens before
anything irreversible and the vendor's response is sealed locally.

The result is itself a :class:`~jentic_one.shared.crypto.service.PreparedWrite`:
``seal(..., field=FIELD_ACCESS_TOKEN)`` and ``seal(..., field=FIELD_REFRESH_TOKEN)``
go to the matching write, and ``scope`` is the access-token scope.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager

from jentic_one.shared.crypto.contexts import (
    FIELD_ACCESS_TOKEN,
    FIELD_REFRESH_TOKEN,
    oauth_refresh_token_scope,
    oauth_token_scope,
)
from jentic_one.shared.crypto.service import EncryptionScope, EncryptionService, PreparedWrite

__all__ = ["prepare_oauth_token_write"]


class _OAuthTokenWrite:
    """Seals each token field with the write prepared for its own purpose."""

    __slots__ = ("_access", "_refresh")

    def __init__(self, access: PreparedWrite, refresh: PreparedWrite) -> None:
        self._access = access
        self._refresh = refresh

    @property
    def scope(self) -> EncryptionScope:
        """The access-token scope; it names the credential the pair belongs to."""
        return self._access.scope

    def seal(self, plaintext: str, *, field: str) -> str:
        if field == FIELD_ACCESS_TOKEN:
            return self._access.seal(plaintext, field=field)
        if field == FIELD_REFRESH_TOKEN:
            return self._refresh.seal(plaintext, field=field)
        raise ValueError(f"{field!r} is not an OAuth token field")


def prepare_oauth_token_write(
    encryption: EncryptionService, credential_id: str
) -> AbstractAsyncContextManager[PreparedWrite]:
    """Prepare the access-token and refresh-token writes of *credential_id*.

    Both are prepared on entry, even if the vendor may return no refresh
    token, so no backend call is left for after the vendor call. Both are
    released on every exit path, as any prepared write is.
    """
    return _prepare(encryption, credential_id)


@asynccontextmanager
async def _prepare(
    encryption: EncryptionService, credential_id: str
) -> AsyncIterator[PreparedWrite]:
    async with (
        encryption.prepare_write(oauth_token_scope(credential_id)) as access,
        encryption.prepare_write(oauth_refresh_token_scope(credential_id)) as refresh,
    ):
        yield _OAuthTokenWrite(access, refresh)
