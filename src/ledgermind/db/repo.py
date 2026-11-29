"""Small query helpers: one function per query, no ORM.

Timestamps go in as timezone-aware ``datetime`` values and are stored as fixed-width UTC
ISO-8601 text with milliseconds (``2026-11-09T10:00:00.000+00:00``), so sorting the text sorts
by time.
"""

import sqlite3
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal

INTERRUPTED_ERROR_TEXT = "interrupted: process stopped before the job finished"

_JOB_RUN_COLUMNS = "id, job, started_at, finished_at, ok, items_processed, error_text"


@dataclass(frozen=True)
class JobRun:
    """One row of ``job_runs``. ``finished_at`` and ``ok`` are ``None`` while it's running."""

    id: int
    job: str
    started_at: datetime
    finished_at: datetime | None
    ok: bool | None
    items_processed: int | None
    error_text: str | None


def to_db_time(moment: datetime) -> str:
    """Format a timezone-aware ``moment`` as UTC ISO-8601 text; reject naive datetimes."""
    if moment.tzinfo is None or moment.utcoffset() is None:
        raise ValueError(f"timestamp must be timezone-aware, got naive {moment!r}")
    return moment.astimezone(UTC).isoformat(timespec="milliseconds")


def from_db_time(text: str) -> datetime:
    """Read a timestamp written by ``to_db_time`` back as a timezone-aware UTC ``datetime``."""
    moment = datetime.fromisoformat(text)
    if moment.tzinfo is None:
        raise ValueError(f"stored timestamp has no timezone: {text!r}")
    return moment.astimezone(UTC)


def _optional_time(text: str | None) -> datetime | None:
    return None if text is None else from_db_time(text)


# --- job_runs --------------------------------------------------------------------------


def start_job_run(conn: sqlite3.Connection, job: str, started_at: datetime) -> int:
    """Record that ``job`` started; return the new row's id. The row stays open until finished."""
    cursor = conn.execute(
        "INSERT INTO job_runs (job, started_at) VALUES (?, ?)", (job, to_db_time(started_at))
    )
    assert cursor.lastrowid is not None
    return cursor.lastrowid


def finish_job_run(
    conn: sqlite3.Connection,
    run_id: int,
    finished_at: datetime,
    *,
    ok: bool,
    items_processed: int | None = None,
    error_text: str | None = None,
) -> None:
    """Close the run ``run_id`` with its outcome; raise ``LookupError`` if there is no such run."""
    cursor = conn.execute(
        "UPDATE job_runs SET finished_at = ?, ok = ?, items_processed = ?, error_text = ? "
        "WHERE id = ?",
        (to_db_time(finished_at), int(ok), items_processed, error_text, run_id),
    )
    if cursor.rowcount != 1:
        raise LookupError(f"no job run with id {run_id}")


def close_interrupted_job_runs(conn: sqlite3.Connection, at: datetime) -> int:
    """Mark runs a previous process left open as failed (interrupted); return how many."""
    cursor = conn.execute(
        "UPDATE job_runs SET finished_at = ?, ok = 0, error_text = ? WHERE finished_at IS NULL",
        (to_db_time(at), INTERRUPTED_ERROR_TEXT),
    )
    return cursor.rowcount


def latest_job_runs(conn: sqlite3.Connection) -> list[JobRun]:
    """The most recent run of each job (finished or not), sorted by job name."""
    rows = conn.execute(
        f"SELECT {_JOB_RUN_COLUMNS} FROM job_runs "
        "WHERE id IN (SELECT max(id) FROM job_runs GROUP BY job) ORDER BY job"
    ).fetchall()
    return [_job_run(row) for row in rows]


def last_successful_job_run(conn: sqlite3.Connection, job: str) -> JobRun | None:
    """The most recent run of ``job`` that finished with ``ok = 1``, or ``None``."""
    row = conn.execute(
        f"SELECT {_JOB_RUN_COLUMNS} FROM job_runs WHERE job = ? AND ok = 1 "
        "ORDER BY id DESC LIMIT 1",
        (job,),
    ).fetchone()
    return None if row is None else _job_run(row)


def _job_run(row: tuple[object, ...]) -> JobRun:
    run_id, job, started_at, finished_at, ok, items_processed, error_text = row
    assert isinstance(run_id, int)
    assert isinstance(job, str)
    assert isinstance(started_at, str)
    assert finished_at is None or isinstance(finished_at, str)
    assert ok is None or isinstance(ok, int)
    assert items_processed is None or isinstance(items_processed, int)
    assert error_text is None or isinstance(error_text, str)
    return JobRun(
        id=run_id,
        job=job,
        started_at=from_db_time(started_at),
        finished_at=_optional_time(finished_at),
        ok=None if ok is None else bool(ok),
        items_processed=items_processed,
        error_text=error_text,
    )


# --- tokens ----------------------------------------------------------------------------


def upsert_token(
    conn: sqlite3.Connection,
    *,
    binance_symbol: str,
    base_asset: str,
    chain: str,
    contract_address: str,
    updated_at: datetime,
) -> None:
    """Add the token at (``chain``, ``contract_address``), or refresh it and mark it active.

    ``decimals`` is left as it is: it comes from another source.
    """
    conn.execute(
        "INSERT INTO tokens (binance_symbol, base_asset, chain, contract_address, active, "
        "updated_at) VALUES (?, ?, ?, ?, 1, ?) "
        "ON CONFLICT (chain, contract_address) DO UPDATE SET "
        "binance_symbol = excluded.binance_symbol, base_asset = excluded.base_asset, "
        "active = 1, updated_at = excluded.updated_at",
        (binance_symbol, base_asset, chain, contract_address, to_db_time(updated_at)),
    )


@dataclass(frozen=True)
class TokenRow:
    """One row of ``tokens``: a Binance pair's coin on one chain."""

    id: int
    binance_symbol: str
    base_asset: str
    chain: str
    contract_address: str


def active_tokens(conn: sqlite3.Connection, chains: Sequence[str]) -> list[TokenRow]:
    """Active tokens on ``chains``, in the order they were added."""
    if not chains:
        return []
    placeholders = ", ".join("?" for _ in chains)
    rows = conn.execute(
        "SELECT id, binance_symbol, base_asset, chain, contract_address FROM tokens "
        f"WHERE active = 1 AND chain IN ({placeholders}) ORDER BY id",
        tuple(chains),
    ).fetchall()
    return [TokenRow(*row) for row in rows]


def all_active_tokens(conn: sqlite3.Connection) -> list[TokenRow]:
    """Active tokens on every chain, in the order they were added."""
    rows = conn.execute(
        "SELECT id, binance_symbol, base_asset, chain, contract_address FROM tokens "
        "WHERE active = 1 ORDER BY id"
    ).fetchall()
    return [TokenRow(*row) for row in rows]


def deactivate_tokens(
    conn: sqlite3.Connection, token_ids: Collection[int], *, updated_at: datetime
) -> int:
    """Switch off the active tokens in ``token_ids``; return how many were switched off."""
    ids = tuple(token_ids)
    if not ids:
        return 0
    placeholders = ", ".join("?" for _ in ids)
    cursor = conn.execute(
        f"UPDATE tokens SET active = 0, updated_at = ? WHERE active = 1 AND id IN ({placeholders})",
        (to_db_time(updated_at), *ids),
    )
    return cursor.rowcount


# --- pools -----------------------------------------------------------------------------


def upsert_pool(
    conn: sqlite3.Connection,
    *,
    token_id: int,
    chain: str,
    pool_address: str,
    dex: str | None,
    liquidity_usd: Decimal,
    updated_at: datetime,
) -> None:
    """Add the pool at (``chain``, ``pool_address``) for ``token_id``, or refresh and switch it on.

    The trade collector's state (``last_polled_at``, ``last_trade_cursor``) is left as it is.
    """
    conn.execute(
        "INSERT INTO pools (token_id, chain, pool_address, dex, liquidity_usd, active, "
        "updated_at) VALUES (?, ?, ?, ?, ?, 1, ?) "
        "ON CONFLICT (chain, pool_address) DO UPDATE SET "
        "token_id = excluded.token_id, dex = excluded.dex, "
        "liquidity_usd = excluded.liquidity_usd, active = 1, updated_at = excluded.updated_at",
        (token_id, chain, pool_address, dex, str(liquidity_usd), to_db_time(updated_at)),
    )


def deactivate_pools(
    conn: sqlite3.Connection, *, token_id: int, keep: Collection[str], updated_at: datetime
) -> int:
    """Switch off ``token_id``'s active pools whose address isn't in ``keep``; return how many."""
    stamp = to_db_time(updated_at)
    kept = tuple(keep)
    not_kept = f" AND pool_address NOT IN ({', '.join('?' for _ in kept)})" if kept else ""
    cursor = conn.execute(
        f"UPDATE pools SET active = 0, updated_at = ? WHERE token_id = ? AND active = 1{not_kept}",
        (stamp, token_id, *kept),
    )
    return cursor.rowcount


def deactivate_pools_of_inactive_tokens(conn: sqlite3.Connection, *, updated_at: datetime) -> int:
    """Switch off every active pool whose token is switched off; return how many."""
    cursor = conn.execute(
        "UPDATE pools SET active = 0, updated_at = ? WHERE active = 1 "
        "AND token_id IN (SELECT id FROM tokens WHERE active = 0)",
        (to_db_time(updated_at),),
    )
    return cursor.rowcount


# --- fx_rates --------------------------------------------------------------------------


@dataclass(frozen=True)
class FxRateRow:
    """One saved USDT→INR rate."""

    usdt_inr_rate: Decimal  # rupees per 1 USDT
    fetched_at: datetime
    source_updated_at: datetime | None  # when the source last updated it, if it said


def insert_fx_rate(
    conn: sqlite3.Connection,
    *,
    usdt_inr_rate: Decimal,
    fetched_at: datetime,
    source: str,
    source_updated_at: datetime | None,
) -> None:
    """Save a rate fetched from ``source``."""
    conn.execute(
        "INSERT INTO fx_rates (fetched_at, usdt_inr_rate, source, source_updated_at) "
        "VALUES (?, ?, ?, ?)",
        (
            to_db_time(fetched_at),
            str(usdt_inr_rate),
            source,
            None if source_updated_at is None else to_db_time(source_updated_at),
        ),
    )


def latest_fx_rate(conn: sqlite3.Connection) -> FxRateRow | None:
    """The most recently fetched rate, or ``None`` if none has been saved."""
    row = conn.execute(
        "SELECT usdt_inr_rate, fetched_at, source_updated_at FROM fx_rates "
        "ORDER BY fetched_at DESC, id DESC LIMIT 1"
    ).fetchone()
    if row is None:
        return None
    rate, fetched_at, source_updated_at = row
    return FxRateRow(
        usdt_inr_rate=Decimal(rate),
        fetched_at=from_db_time(fetched_at),
        source_updated_at=_optional_time(source_updated_at),
    )
