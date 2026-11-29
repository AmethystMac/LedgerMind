"""Query helpers: job_runs (open, finish, close what a crash left open, read back) and tokens."""

import re
import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from ledgermind.db.migrate import open_database
from ledgermind.db.repo import (
    INTERRUPTED_ERROR_TEXT,
    JobRun,
    close_interrupted_job_runs,
    finish_job_run,
    from_db_time,
    last_successful_job_run,
    latest_job_runs,
    start_job_run,
    to_db_time,
    upsert_token,
)

T0 = datetime(2026, 11, 9, 10, 0, 0, tzinfo=UTC)
T1 = T0 + timedelta(seconds=2, milliseconds=345)
UTC_MS = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}\+00:00$")


@pytest.fixture
def db(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    conn = open_database(tmp_path / "ledgermind.db")
    yield conn
    conn.close()


def job_run(conn: sqlite3.Connection, run_id: int) -> dict[str, object]:
    cursor = conn.execute("SELECT * FROM job_runs WHERE id = ?", (run_id,))
    names = [column[0] for column in cursor.description]
    row = cursor.fetchone()
    assert row is not None
    return dict(zip(names, row, strict=True))


# --- start_job_run ---------------------------------------------------------------------


def test_start_adds_an_open_row(db: sqlite3.Connection) -> None:
    run_id = start_job_run(db, "heartbeat", T0)

    assert job_run(db, run_id) == {
        "id": run_id,
        "job": "heartbeat",
        "started_at": "2026-11-09T10:00:00.000+00:00",
        "finished_at": None,
        "ok": None,
        "error_text": None,
        "items_processed": None,
    }


def test_each_start_gets_its_own_row(db: sqlite3.Connection) -> None:
    first = start_job_run(db, "heartbeat", T0)
    second = start_job_run(db, "heartbeat", T1)

    assert first != second
    assert db.execute("SELECT count(*) FROM job_runs").fetchone()[0] == 2


# --- finish_job_run --------------------------------------------------------------------


def test_finish_records_success(db: sqlite3.Connection) -> None:
    run_id = start_job_run(db, "collector", T0)

    finish_job_run(db, run_id, T1, ok=True, items_processed=42)

    row = job_run(db, run_id)
    assert row["finished_at"] == "2026-11-09T10:00:02.345+00:00"
    assert row["ok"] == 1
    assert row["items_processed"] == 42
    assert row["error_text"] is None


def test_finish_records_failure(db: sqlite3.Connection) -> None:
    run_id = start_job_run(db, "collector", T0)

    finish_job_run(db, run_id, T1, ok=False, error_text="TimeoutError: no reply")

    row = job_run(db, run_id)
    assert row["ok"] == 0
    assert row["error_text"] == "TimeoutError: no reply"
    assert row["items_processed"] is None


def test_finish_unknown_run_raises(db: sqlite3.Connection) -> None:
    with pytest.raises(LookupError):
        finish_job_run(db, 999, T1, ok=True, items_processed=0)


# --- timestamps ------------------------------------------------------------------------


def test_timestamps_are_fixed_width_utc_with_milliseconds(db: sqlite3.Connection) -> None:
    # Fixed width means sorting the text sorts by time.
    run_id = start_job_run(db, "heartbeat", T0.replace(microsecond=123_456))
    finish_job_run(db, run_id, T1, ok=True, items_processed=0)

    row = job_run(db, run_id)
    assert row["started_at"] == "2026-11-09T10:00:00.123+00:00"
    assert UTC_MS.match(str(row["finished_at"]))


def test_other_timezones_are_stored_as_utc(db: sqlite3.Connection) -> None:
    ist = timezone(timedelta(hours=5, minutes=30))

    run_id = start_job_run(db, "heartbeat", datetime(2026, 11, 9, 15, 30, tzinfo=ist))

    assert job_run(db, run_id)["started_at"] == "2026-11-09T10:00:00.000+00:00"


def test_naive_datetime_is_rejected(db: sqlite3.Connection) -> None:
    with pytest.raises(ValueError, match="timezone"):
        start_job_run(db, "heartbeat", datetime(2026, 11, 9, 10, 0))  # noqa: DTZ001


# --- close_interrupted_job_runs --------------------------------------------------------


def test_close_interrupted_closes_only_open_rows(db: sqlite3.Connection) -> None:
    open_one = start_job_run(db, "heartbeat", T0)
    open_two = start_job_run(db, "collector", T0)
    finished = start_job_run(db, "heartbeat", T0)
    finish_job_run(db, finished, T0, ok=True, items_processed=0)
    finished_before = job_run(db, finished)

    closed = close_interrupted_job_runs(db, T1)

    assert closed == 2
    for run_id in (open_one, open_two):
        row = job_run(db, run_id)
        assert row["ok"] == 0
        assert row["finished_at"] == "2026-11-09T10:00:02.345+00:00"
        assert row["error_text"] == INTERRUPTED_ERROR_TEXT
        assert row["items_processed"] is None
    assert job_run(db, finished) == finished_before


def test_interrupted_text_says_what_happened() -> None:
    assert "interrupted" in INTERRUPTED_ERROR_TEXT.lower()


def test_close_interrupted_with_nothing_open_returns_zero(db: sqlite3.Connection) -> None:
    assert close_interrupted_job_runs(db, T1) == 0


# --- from_db_time ----------------------------------------------------------------------


def test_from_db_time_reads_back_what_to_db_time_wrote() -> None:
    moment = T0.replace(microsecond=123_000)

    assert from_db_time(to_db_time(moment)) == moment
    assert from_db_time(to_db_time(moment)).tzinfo is not None


def test_from_db_time_returns_utc() -> None:
    assert from_db_time("2026-11-09T10:00:00.000+00:00").utcoffset() == timedelta(0)


def test_from_db_time_rejects_text_without_offset() -> None:
    with pytest.raises(ValueError, match="timezone"):
        from_db_time("2026-11-09T10:00:00.000")


# --- latest_job_runs -------------------------------------------------------------------


def test_latest_job_runs_empty_table(db: sqlite3.Connection) -> None:
    assert latest_job_runs(db) == []


def test_latest_job_runs_gives_the_newest_run_of_each_job_by_name(
    db: sqlite3.Connection,
) -> None:
    old = start_job_run(db, "heartbeat", T0)
    finish_job_run(db, old, T0, ok=True, items_processed=0)
    collector = start_job_run(db, "collector", T0)
    finish_job_run(db, collector, T1, ok=False, error_text="TimeoutError: no reply")
    new = start_job_run(db, "heartbeat", T1)
    finish_job_run(db, new, T1, ok=True, items_processed=0)

    assert latest_job_runs(db) == [
        JobRun(
            id=collector,
            job="collector",
            started_at=T0,
            finished_at=T1,
            ok=False,
            items_processed=None,
            error_text="TimeoutError: no reply",
        ),
        JobRun(
            id=new,
            job="heartbeat",
            started_at=T1,
            finished_at=T1,
            ok=True,
            items_processed=0,
            error_text=None,
        ),
    ]


def test_latest_job_runs_includes_a_run_still_going(db: sqlite3.Connection) -> None:
    done = start_job_run(db, "collector", T0)
    finish_job_run(db, done, T0, ok=True, items_processed=5)
    running = start_job_run(db, "collector", T1)

    (latest,) = latest_job_runs(db)

    assert latest.id == running
    assert latest.finished_at is None
    assert latest.ok is None
    assert latest.items_processed is None


# --- last_successful_job_run -----------------------------------------------------------


def test_last_successful_job_run_none_when_never_run(db: sqlite3.Connection) -> None:
    assert last_successful_job_run(db, "heartbeat") is None


def test_last_successful_job_run_skips_failed_and_running_runs(db: sqlite3.Connection) -> None:
    good = start_job_run(db, "heartbeat", T0)
    finish_job_run(db, good, T0, ok=True, items_processed=0)
    failed = start_job_run(db, "heartbeat", T1)
    finish_job_run(db, failed, T1, ok=False, error_text="boom")
    start_job_run(db, "heartbeat", T1 + timedelta(seconds=60))

    run = last_successful_job_run(db, "heartbeat")

    assert run is not None
    assert run.id == good
    assert run.ok is True


def test_last_successful_job_run_only_looks_at_that_job(db: sqlite3.Connection) -> None:
    other = start_job_run(db, "collector", T1)
    finish_job_run(db, other, T1, ok=True, items_processed=3)

    assert last_successful_job_run(db, "heartbeat") is None


def test_last_successful_job_run_newest_wins(db: sqlite3.Connection) -> None:
    for moment in (T0, T1):
        run_id = start_job_run(db, "heartbeat", moment)
        finish_job_run(db, run_id, moment, ok=True, items_processed=0)

    run = last_successful_job_run(db, "heartbeat")

    assert run is not None
    assert run.started_at == T1


# --- tokens ----------------------------------------------------------------------------

JUP_SOL = "JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN"
ADDR = "0x" + "ab" * 20


def tokens(conn: sqlite3.Connection) -> list[dict[str, object]]:
    cursor = conn.execute("SELECT * FROM tokens ORDER BY id")
    names = [column[0] for column in cursor.description]
    return [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]


def add_token(
    conn: sqlite3.Connection,
    symbol: str = "JUPUSDT",
    chain: str = "solana",
    address: str = JUP_SOL,
    at: datetime = T0,
) -> None:
    upsert_token(
        conn,
        binance_symbol=symbol,
        base_asset=symbol.removesuffix("USDT"),
        chain=chain,
        contract_address=address,
        updated_at=at,
    )


def test_upsert_token_adds_an_active_row(db: sqlite3.Connection) -> None:
    add_token(db)

    [row] = tokens(db)
    assert row["binance_symbol"] == "JUPUSDT"
    assert row["base_asset"] == "JUP"
    assert row["chain"] == "solana"
    assert row["contract_address"] == JUP_SOL
    assert row["decimals"] is None
    assert row["active"] == 1
    assert row["updated_at"] == to_db_time(T0)


def test_upsert_token_updates_the_row_for_the_same_chain_and_contract(
    db: sqlite3.Connection,
) -> None:
    add_token(db, "OLDUSDT", "eth", ADDR)
    db.execute("UPDATE tokens SET active = 0, decimals = 18")

    add_token(db, "NEWUSDT", "eth", ADDR, T1)

    [row] = tokens(db)
    assert row["binance_symbol"] == "NEWUSDT"
    assert row["base_asset"] == "NEW"
    assert row["active"] == 1
    assert row["decimals"] == 18  # filled in by another step; a refresh keeps it
    assert row["updated_at"] == to_db_time(T1)


def test_upsert_token_keeps_the_same_address_on_two_chains_apart(db: sqlite3.Connection) -> None:
    add_token(db, "ICPUSDT", "eth", ADDR)
    add_token(db, "ICPUSDT", "base", ADDR)

    assert [(row["chain"], row["contract_address"]) for row in tokens(db)] == [
        ("eth", ADDR),
        ("base", ADDR),
    ]


def test_upsert_token_keeps_one_coin_on_several_chains(db: sqlite3.Connection) -> None:
    add_token(db, "BTCUSDT", "bsc", ADDR)
    add_token(db, "BTCUSDT", "eth", "0x" + "cd" * 20)

    assert len(tokens(db)) == 2


def test_upsert_token_rejects_a_naive_timestamp(db: sqlite3.Connection) -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        add_token(db, at=datetime(2026, 11, 28, 12, 0))  # noqa: DTZ001

    assert tokens(db) == []
