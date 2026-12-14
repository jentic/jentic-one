"""Write transactions that give up when the request deadline runs out.

Everything a request does before it dispatches shares one deadline (see
:mod:`jentic_one.shared.deadline`). A database that is busy must not hold the
request past it, so a write transaction opened ahead of the dispatch uses
:func:`transaction_within_deadline` instead of ``db.transaction()``.

Post-dispatch writes must keep using ``db.transaction()``: the deadline stays
bound for the whole request, and a result that was already sent has to be saved.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager

from sqlalchemy.ext.asyncio import AsyncSession

from jentic_one.shared.db.errors import (
    DatabaseCommitOutcomeUnknownError,
    DatabaseUnavailableError,
)
from jentic_one.shared.db.protocols import TransactionalDatabase
from jentic_one.shared.deadline import (
    RequestDeadlineExpiredError,
    deadline_expired,
    remaining_budget,
)

_EXPIRED = "request deadline expired while waiting for the database"


@asynccontextmanager
async def transaction_within_deadline(
    db: TransactionalDatabase,
) -> AsyncGenerator[AsyncSession, None]:
    """Open ``db.transaction()`` and end the wait at the request deadline.

    The remaining budget caps the wait for the SQLite write lock (via
    ``max_wait_s``; cancelling alone cannot interrupt a blocked SQLite driver
    thread) and, as a timeout around opening the transaction and running its
    body, the wait for a connection or a row lock on PostgreSQL. Either way the
    expiry surfaces as :class:`RequestDeadlineExpiredError` and the transaction
    is rolled back, so nothing is committed.

    The COMMIT itself is never cut short: once the body has finished, the
    commit runs to completion. A timeout that fired mid-commit could not undo
    it (a SQLite driver thread finishes it anyway, and PostgreSQL may already
    have applied it), so reporting that as "nothing was sent" would be false.

    With no deadline bound this is plain ``db.transaction()``. A
    ``TimeoutError`` that the body raises itself, or a database failure while
    time remains, propagates unchanged.
    """
    budget = remaining_budget()
    try:
        async with AsyncExitStack() as stack:
            timeout = asyncio.timeout(budget)
            try:
                async with timeout:
                    session = await stack.enter_async_context(db.transaction(max_wait_s=budget))
                    yield session
            except TimeoutError:
                if timeout.expired():
                    # Raised inside the stack, so the transaction rolls back.
                    raise RequestDeadlineExpiredError(_EXPIRED) from None
                raise
            # Leaving the stack commits, outside the timeout.
    except DatabaseCommitOutcomeUnknownError:
        # The commit may have landed: never report it as "nothing was sent".
        raise
    except DatabaseUnavailableError as exc:
        if deadline_expired():
            raise RequestDeadlineExpiredError(_EXPIRED) from exc
        raise
