"""A durable per-subject daily budget for rows returned by hosted MCP tools."""

from __future__ import annotations

import contextlib
import queue
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, Protocol
from uuid import uuid4

import psycopg

from euroleague.config import DatabaseSettings

DEFAULT_DAILY_ROW_LIMIT = 50_000
MAXIMUM_RESPONSE_ROWS = 200
DEFAULT_USAGE_POOL_SIZE = 3
USAGE_DATABASE_URL_ENV_VAR = "MCP_USAGE_DATABASE_URL"


class RowBudgetExceeded(RuntimeError):
    """Raised before a query when its maximum response would exceed the daily budget."""


@dataclass(frozen=True)
class BudgetState:
    """The daily limit and current remainder returned by the durable store."""

    daily_limit: int
    remaining_rows: int


class UsageStore(Protocol):
    """The durable reservation operations required by the response wrapper."""

    def reserve(self, subject: str, usage_date: date, rows: int, limit: int) -> BudgetState: ...

    def settle(
        self,
        subject: str,
        usage_date: date,
        reserved_rows: int,
        actual_rows: int,
        limit: int,
    ) -> BudgetState: ...


class InMemoryUsageStore:
    """A test double whose state can be shared across simulated process restarts."""

    def __init__(self) -> None:
        self._usage: dict[tuple[str, date], int] = {}

    def reserve(self, subject: str, usage_date: date, rows: int, limit: int) -> BudgetState:
        key = (subject, usage_date)
        used = self._usage.get(key, 0)
        if used + rows > limit:
            raise RowBudgetExceeded
        self._usage[key] = used + rows
        return BudgetState(daily_limit=limit, remaining_rows=limit - self._usage[key])

    def settle(
        self,
        subject: str,
        usage_date: date,
        reserved_rows: int,
        actual_rows: int,
        limit: int,
    ) -> BudgetState:
        key = (subject, usage_date)
        self._usage[key] = self._usage[key] - reserved_rows + actual_rows
        return BudgetState(daily_limit=limit, remaining_rows=limit - self._usage[key])


class PostgresUsageStore:
    """Write reservations through the separate insert-only database identity.

    Connections are pooled lazily (zero opened until the first reservation, at
    most `max_size` concurrent connections) following the same LifoQueue +
    threading.Lock convention as `pool.py`, avoiding per-call TCP/TLS
    handshakes while keeping zero extra third-party dependencies.
    """

    def __init__(
        self,
        connection_factory: Callable[[], Any],
        *,
        max_size: int = DEFAULT_USAGE_POOL_SIZE,
    ) -> None:
        if max_size < 1:
            raise ValueError(f"max_size must be 1 or more, got {max_size}.")
        self.connection_factory = connection_factory
        self._max_size = max_size
        self._idle: queue.LifoQueue[Any] = queue.LifoQueue()
        self._all: list[Any] = []
        self._created = 0
        self._lock = threading.Lock()
        self._closed = False

    def _acquire(self) -> Any:
        """Take an idle connection, lazily growing the pool up to `max_size`."""
        with self._lock:
            if self._closed:
                raise RuntimeError("Usage connection pool is closed.")

        with contextlib.suppress(queue.Empty):
            connection = self._idle.get_nowait()
            with self._lock:
                if self._closed:
                    with contextlib.suppress(Exception):
                        connection.close()
                    raise RuntimeError("Usage connection pool is closed.")
            return connection

        with self._lock:
            if self._closed:
                raise RuntimeError("Usage connection pool is closed.")
            may_grow = self._created < self._max_size
            if may_grow:
                self._created += 1

        if not may_grow:
            connection = self._idle.get()
            with self._lock:
                if self._closed:
                    with contextlib.suppress(Exception):
                        connection.close()
                    raise RuntimeError("Usage connection pool is closed.")
            return connection

        try:
            connection = self.connection_factory()
        except Exception:
            with self._lock:
                self._created -= 1
            raise

        with self._lock:
            if self._closed:
                self._created -= 1
                with contextlib.suppress(Exception):
                    connection.close()
                raise RuntimeError("Usage connection pool is closed.")
            self._all.append(connection)
        return connection

    def _release(self, connection: Any) -> None:
        """Return a healthy connection for reuse, or close it if shutting down."""
        with self._lock:
            closed = self._closed
        if closed:
            with contextlib.suppress(Exception):
                connection.close()
            return
        self._idle.put(connection)

    def _discard(self, connection: Any) -> None:
        """Close and drop a broken connection, freeing its slot for a replacement."""
        with contextlib.suppress(Exception):
            connection.close()
        with self._lock:
            self._all = [existing for existing in self._all if existing is not connection]
            self._created = max(0, self._created - 1)

    def close(self) -> None:
        """Close every pooled connection. Safe to call more than once."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            connections = list(self._all)
            self._all.clear()
            self._created = 0
        while True:
            try:
                self._idle.get_nowait()
            except queue.Empty:
                break
        for connection in connections:
            with contextlib.suppress(Exception):
                connection.close()

    def reserve(self, subject: str, usage_date: date, rows: int, limit: int) -> BudgetState:
        del limit
        return self._record(subject, usage_date, "reserve", rows)

    def settle(
        self,
        subject: str,
        usage_date: date,
        reserved_rows: int,
        actual_rows: int,
        limit: int,
    ) -> BudgetState:
        del limit
        return self._record(subject, usage_date, "settle", actual_rows - reserved_rows)

    def _record(
        self,
        subject: str,
        usage_date: date,
        operation: str,
        row_delta: int,
    ) -> BudgetState:
        for attempt in range(2):
            connection = self._acquire()
            try:
                with connection.cursor() as cursor:
                    # Migration 0018. The writer holds EXECUTE on this function
                    # and no privilege at all on mcp_row_usage, so it can neither
                    # read the ledger nor write it by any other route. Writing
                    # the table directly with `insert ... returning` needs SELECT
                    # on the returned columns, which is why that shape failed in
                    # production and why this one replaced it.
                    cursor.execute(
                        "select daily_limit, remaining from "
                        "public.record_mcp_row_usage(%s, %s, %s, %s, %s)",
                        (uuid4(), subject, usage_date, operation, row_delta),
                    )
                    daily_limit, remaining_rows = cursor.fetchone()
            except psycopg.OperationalError, psycopg.InterfaceError:
                self._discard(connection)
                if attempt == 1:
                    raise
                continue
            except psycopg.errors.RaiseException as failure:
                self._release(connection)
                if "daily row budget exhausted" in str(failure).lower():
                    raise RowBudgetExceeded from failure
                raise
            except Exception:
                self._release(connection)
                raise
            else:
                self._release(connection)
                return BudgetState(daily_limit=daily_limit, remaining_rows=remaining_rows)
        raise AssertionError("unreachable")


def postgres_usage_store_from_env(values: dict[str, str]) -> PostgresUsageStore:
    """Build the insert-only writer from its distinct hosted-server credential."""
    usage_url = values.get(USAGE_DATABASE_URL_ENV_VAR, "")
    if not usage_url:
        raise ValueError(
            f"Cannot start the HTTP server: missing {USAGE_DATABASE_URL_ENV_VAR}. "
            "Configure the el_usage_writer connection string in the environment."
        )
    reader_url = values.get("DATABASE_URL", "")
    if reader_url and usage_url == reader_url:
        raise ValueError(
            f"{USAGE_DATABASE_URL_ENV_VAR} must use a different configured identity from "
            "DATABASE_URL. Configure the el_usage_writer connection string."
        )
    settings = DatabaseSettings.from_url(usage_url)
    writer_role = settings.user.split(".", maxsplit=1)[0]
    if writer_role != "el_usage_writer":
        raise ValueError(
            f"{USAGE_DATABASE_URL_ENV_VAR} must authenticate as el_usage_writer, not "
            f"{settings.user!r}. Configure the dedicated insert-only identity."
        )
    return PostgresUsageStore(
        lambda: psycopg.connect(
            settings.url(),
            autocommit=True,
            prepare_threshold=None,
        )
    )


@dataclass(frozen=True)
class DailyRowBudget:
    """Reserve a maximum response before querying, then charge only returned rows."""

    store: UsageStore
    daily_limit: int = DEFAULT_DAILY_ROW_LIMIT
    maximum_response_rows: int = MAXIMUM_RESPONSE_ROWS
    now: Callable[[], datetime] = lambda: datetime.now(UTC)

    def run(self, subject: str, query: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        """Run one tool query with a durable reservation and disclose its final remainder."""
        observed_at = self.now().astimezone(UTC)
        usage_date = observed_at.date()
        resets_at = datetime.combine(usage_date + timedelta(days=1), time.min, tzinfo=UTC)
        try:
            self.store.reserve(
                subject,
                usage_date,
                self.maximum_response_rows,
                self.daily_limit,
            )
        except RowBudgetExceeded as failure:
            raise RowBudgetExceeded(
                f"Daily row budget reached. It resets at {resets_at.isoformat()}. "
                "Narrow the query or reduce its page size, then try again."
            ) from failure

        try:
            response = query()
            row_count = response.get("row_count")
            if not isinstance(row_count, int) or row_count < 0:
                raise ValueError(
                    "Every tool response must include a non-negative integer row_count."
                )
            if row_count > self.maximum_response_rows:
                raise ValueError(
                    f"A tool returned {row_count} rows, exceeding the configured maximum of "
                    f"{self.maximum_response_rows}."
                )
        except Exception:
            self.store.settle(
                subject,
                usage_date,
                self.maximum_response_rows,
                0,
                self.daily_limit,
            )
            raise

        state = self.store.settle(
            subject,
            usage_date,
            self.maximum_response_rows,
            row_count,
            self.daily_limit,
        )
        response["row_budget"] = {
            "daily_limit": state.daily_limit,
            "remaining_rows": state.remaining_rows,
            "resets_at": resets_at.isoformat(),
        }
        return response
