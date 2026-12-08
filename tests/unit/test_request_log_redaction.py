from __future__ import annotations

import pytest

from jentic_one.shared.redaction import REDACTED
from jentic_one.shared.web.request_log import build_request_string


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/https://example-secret@host.test/items", "/https://host.test/items"),
        (
            "/https://user:pw@host.test/items",  # pragma: allowlist secret
            "/https://host.test/items",
        ),
        (
            "/https://api.telegram.org/bot123456:ABC-def/getMe",
            f"/https://api.telegram.org/{REDACTED}/getMe",
        ),
        ("/https://host.test/v1/users/42/items", "/https://host.test/v1/users/42/items"),
        ("/https://host.test", "/https://host.test"),
        ("/api/v1/health", "/api/v1/health"),
    ],
)
def test_build_request_string_masks_broker_credentials(path: str, expected: str) -> None:
    assert build_request_string({"path": path, "query_string": b""}) == expected
