"""Unit tests for the shared API-key placement helper."""

from __future__ import annotations

import pytest

from jentic_one.shared.credentials import api_key_placement
from jentic_one.shared.models.credentials import CredentialLocation

_KEY = "sk-placement-unit-0001"  # pragma: allowlist secret


def test_default_is_the_authorization_header() -> None:
    assert api_key_placement(_KEY, None, None) == ({"Authorization": _KEY}, {}, {})


def test_explicit_header_name() -> None:
    assert api_key_placement(_KEY, "X-Api-Key", "header") == ({"X-Api-Key": _KEY}, {}, {})


@pytest.mark.parametrize("location", [CredentialLocation.QUERY, "query"])
def test_query_location(location: CredentialLocation | str) -> None:
    assert api_key_placement(_KEY, "api_key", location) == ({}, {"api_key": _KEY}, {})


def test_cookie_location() -> None:
    assert api_key_placement(_KEY, "session", CredentialLocation.COOKIE) == (
        {},
        {},
        {"session": _KEY},
    )


def test_query_location_without_field_uses_the_default_name() -> None:
    assert api_key_placement(_KEY, "", "query") == ({}, {"Authorization": _KEY}, {})


def test_unknown_location_is_refused() -> None:
    with pytest.raises(ValueError):
        api_key_placement(_KEY, "X", "body")
