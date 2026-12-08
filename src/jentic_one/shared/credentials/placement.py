"""Where an API key goes on an outbound request.

One implementation shared by the broker's injection (``broker/core/injection``)
and the public credentials seam (``control/credentials_seam.apply_credential``),
so both place a key in the same header, query parameter or cookie. Pure: no
I/O and no decryption; the caller passes the plaintext key.
"""

from __future__ import annotations

from jentic_one.shared.models.credentials import CredentialLocation

#: The field a key is placed in when the credential names none.
_DEFAULT_FIELD_NAME = "Authorization"


def api_key_placement(
    key: str, field_name: str | None, location: CredentialLocation | str | None
) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    """Return ``(headers, query_params, cookies)`` carrying ``key``.

    ``location`` defaults to ``header`` and ``field_name`` to ``Authorization``.
    Exactly one of the three mappings holds the key.
    """
    loc = CredentialLocation(location) if location else CredentialLocation.HEADER
    field = field_name or _DEFAULT_FIELD_NAME
    if loc == CredentialLocation.QUERY:
        return {}, {field: key}, {}
    if loc == CredentialLocation.COOKIE:
        return {}, {}, {field: key}
    return {field: key}, {}, {}
