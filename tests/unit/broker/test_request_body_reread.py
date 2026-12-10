"""A body-bearing call's body can be read again after the stream is consumed.

A renewal hold filed after the call lost the race for its binding's last use
reads the body a second time (finding #36): it must get the same bytes, not
Starlette's "Stream consumed".
"""

from __future__ import annotations

from typing import Any

from starlette.requests import Request

from jentic_one.broker.web.routers.execute import _read_request_body
from jentic_one.shared.config import AppConfig
from jentic_one.shared.context import Context


def _post(body: bytes) -> Request:
    sent = False

    async def receive() -> dict[str, Any]:
        nonlocal sent
        if sent:
            return {"type": "http.disconnect"}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/v1/charges",
        "query_string": b"",
        "headers": [(b"content-type", b"application/json")],
    }
    return Request(scope, receive)


class _Ctx:
    config = AppConfig.model_validate(
        {
            "databases": {
                name: {"backend": "sqlite", "path": ":memory:"}
                for name in ("registry", "admin", "control")
            }
        }
    )


async def test_the_body_is_read_once_and_kept_for_a_later_read() -> None:
    request = _post(b'{"amount": 500}')
    ctx: Context = _Ctx()  # type: ignore[assignment]
    first = await _read_request_body(request, "POST", ctx)
    again = await _read_request_body(request, "POST", ctx)
    assert first == again == b'{"amount": 500}'


async def test_a_bodiless_method_reads_nothing() -> None:
    assert await _read_request_body(_post(b"x"), "GET", _Ctx()) is None  # type: ignore[arg-type]
