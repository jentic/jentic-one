from __future__ import annotations

import pytest

from jentic_one.shared.redaction import REDACTED
from jentic_one.shared.web.request_log import build_request_string


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/https://example-secret@host.test/items", f"/https://host.test/{REDACTED}"),
        (
            "/https://user:pw@host.test/items",  # pragma: allowlist secret
            f"/https://host.test/{REDACTED}",
        ),
        (
            "/https://api.telegram.org/bot123456:ABC-def/getMe",
            f"/https://api.telegram.org/{REDACTED}/{REDACTED}",
        ),
        (
            "/https://host.test/v1/users/42/items",
            f"/https://host.test/v1/{REDACTED}/{REDACTED}/{REDACTED}",
        ),
        (
            "/https://host.test/hooks/abcdefghijklmnopqrstuvwx",
            f"/https://host.test/{REDACTED}/{REDACTED}",
        ),
        ("/https://host.test", "/https://host.test"),
        ("/api/v1/health", "/api/v1/health"),
    ],
)
def test_build_request_string_masks_broker_credentials(path: str, expected: str) -> None:
    assert build_request_string({"path": path, "query_string": b""}) == expected
