"""Query helpers: job_runs (open, finish, close what a crash left open), tokens, pools, FX rates."""

import re
import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from ledgermind.db.migrate import open_database
from ledgermind.db.repo import (
    INTERRUPTED_ERROR_TEXT,
    FxRateRow,
    JobRun,
    TokenRow,
    active_tokens,
    all_active_tokens,
    close_interrupted_job_runs,
    deactivate_pools,
    deactivate_pools_of_inactive_tokens,
    deactivate_tokens,
    finish_job_run,
    from_db_time,
    insert_fx_rate,
    last_successful_job_run,
    latest_fx_rate,
    latest_job_runs,
    start_job_run,
    to_db_time,
    upsert_pool,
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


# --- active_tokens ---------------------------------------------------------------------


def token_id(conn: sqlite3.Connection, chain: str, address: str) -> int:
    row = conn.execute(
        "SELECT id FROM tokens WHERE chain = ? AND contract_address = ?", (chain, address)
    ).fetchone()
    assert row is not None
    return row[0]


def test_active_tokens_lists_active_tokens_on_the_given_chains(db: sqlite3.Connection) -> None:
    add_token(db, "JUPUSDT", "solana", JUP_SOL)
    add_token(db, "UNIUSDT", "eth", ADDR)
    add_token(db, "UNIUSDT", "bsc", ADDR)
    add_token(db, "OLDUSDT", "eth", "0x" + "cd" * 20)
    db.execute("UPDATE tokens SET active = 0 WHERE binance_symbol = 'OLDUSDT'")

    found = active_tokens(db, ["eth", "solana"])

    assert found == [
        TokenRow(token_id(db, "solana", JUP_SOL), "JUPUSDT", "JUP", "solana", JUP_SOL),
        TokenRow(token_id(db, "eth", ADDR), "UNIUSDT", "UNI", "eth", ADDR),
    ]


def test_active_tokens_with_no_chains_is_empty(db: sqlite3.Connection) -> None:
    add_token(db)

    assert active_tokens(db, []) == []


def test_all_active_tokens_lists_active_tokens_on_every_chain(db: sqlite3.Connection) -> None:
    add_token(db, "JUPUSDT", "solana", JUP_SOL)
    add_token(db, "UNIUSDT", "polygon_pos", ADDR)
    add_token(db, "OLDUSDT", "eth", "0x" + "cd" * 20)
    db.execute("UPDATE tokens SET active = 0 WHERE binance_symbol = 'OLDUSDT'")

    assert all_active_tokens(db) == [
        TokenRow(token_id(db, "solana", JUP_SOL), "JUPUSDT", "JUP", "solana", JUP_SOL),
        TokenRow(token_id(db, "polygon_pos", ADDR), "UNIUSDT", "UNI", "polygon_pos", ADDR),
    ]


def test_deactivate_tokens_switches_off_only_the_given_tokens(db: sqlite3.Connection) -> None:
    add_token(db, "JUPUSDT", "solana", JUP_SOL)
    add_token(db, "UNIUSDT", "eth", ADDR)
    uni = token_id(db, "eth", ADDR)

    assert deactivate_tokens(db, [uni], updated_at=T1) == 1
    assert [(row["binance_symbol"], row["active"], row["updated_at"]) for row in tokens(db)] == [
        ("JUPUSDT", 1, to_db_time(T0)),
        ("UNIUSDT", 0, to_db_time(T1)),
    ]


def test_deactivate_tokens_with_none_given_changes_nothing(db: sqlite3.Connection) -> None:
    add_token(db)

    assert deactivate_tokens(db, [], updated_at=T1) == 0
    assert tokens(db)[0]["active"] == 1


def test_deactivate_tokens_leaves_already_inactive_tokens_alone(db: sqlite3.Connection) -> None:
    add_token(db)
    jup = token_id(db, "solana", JUP_SOL)
    deactivate_tokens(db, [jup], updated_at=T0)

    assert deactivate_tokens(db, [jup], updated_at=T1) == 0
    assert tokens(db)[0]["updated_at"] == to_db_time(T0)


# --- pools: upsert_pool and deactivate_pools -------------------------------------------

POOL_A = "C8Gr6AUuq9hEdSYJzoEpNcdjpojPZwqG5MtQbeouNNwg"
POOL_B = "C1MgLojNLWBKADvu9BHdtgzz1oZX4dZ5zGdGcgvvW8Wz"


def pools(conn: sqlite3.Connection) -> list[dict[str, object]]:
    cursor = conn.execute("SELECT * FROM pools ORDER BY id")
    names = [column[0] for column in cursor.description]
    return [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]


def add_pool(
    conn: sqlite3.Connection,
    token: int,
    address: str = POOL_A,
    liquidity: str = "1631447.2413",
    at: datetime = T0,
    dex: str | None = "meteora",
) -> None:
    upsert_pool(
        conn,
        token_id=token,
        chain="solana",
        pool_address=address,
        dex=dex,
        liquidity_usd=Decimal(liquidity),
        updated_at=at,
    )


def test_upsert_pool_adds_an_active_row(db: sqlite3.Connection) -> None:
    add_token(db)
    jup = token_id(db, "solana", JUP_SOL)

    add_pool(db, jup)

    [row] = pools(db)
    assert row["token_id"] == jup
    assert row["chain"] == "solana"
    assert row["pool_address"] == POOL_A
    assert row["dex"] == "meteora"
    assert row["liquidity_usd"] == "1631447.2413"  # exact decimal text
    assert row["active"] == 1
    assert row["updated_at"] == to_db_time(T0)
    assert row["last_polled_at"] is None


def test_upsert_pool_refreshes_the_same_pool_and_keeps_its_polling_state(
    db: sqlite3.Connection,
) -> None:
    add_token(db)
    add_token(db, "SOLUSDT", "solana", "So11111111111111111111111111111111111111112")
    jup = token_id(db, "solana", JUP_SOL)
    sol = token_id(db, "solana", "So11111111111111111111111111111111111111112")
    add_pool(db, jup)
    db.execute("UPDATE pools SET active = 0, last_polled_at = 'x', last_trade_cursor = 'c'")

    add_pool(db, sol, liquidity="2000000", at=T1, dex="orca")

    [row] = pools(db)
    assert row["token_id"] == sol  # the pool now belongs to the other token
    assert row["liquidity_usd"] == "2000000"
    assert row["dex"] == "orca"
    assert row["active"] == 1
    assert row["updated_at"] == to_db_time(T1)
    assert (row["last_polled_at"], row["last_trade_cursor"]) == ("x", "c")


def test_upsert_pool_accepts_an_unknown_dex(db: sqlite3.Connection) -> None:
    add_token(db)

    add_pool(db, token_id(db, "solana", JUP_SOL), dex=None)

    assert pools(db)[0]["dex"] is None


def test_deactivate_pools_switches_off_the_tokens_other_pools(db: sqlite3.Connection) -> None:
    add_token(db)
    add_token(db, "SOLUSDT", "solana", "So11111111111111111111111111111111111111112")
    jup = token_id(db, "solana", JUP_SOL)
    sol = token_id(db, "solana", "So11111111111111111111111111111111111111112")
    add_pool(db, jup, POOL_A)
    add_pool(db, jup, POOL_B)
    add_pool(db, sol, "SolPool111111111111111111111111111111111111")

    switched_off = deactivate_pools(db, token_id=jup, keep=[POOL_A], updated_at=T1)

    assert switched_off == 1
    assert [(row["pool_address"], row["active"], row["updated_at"]) for row in pools(db)] == [
        (POOL_A, 1, to_db_time(T0)),
        (POOL_B, 0, to_db_time(T1)),
        ("SolPool111111111111111111111111111111111111", 1, to_db_time(T0)),
    ]


def test_deactivate_pools_with_nothing_to_keep_switches_off_all(db: sqlite3.Connection) -> None:
    add_token(db)
    jup = token_id(db, "solana", JUP_SOL)
    add_pool(db, jup, POOL_A)
    add_pool(db, jup, POOL_B)

    assert deactivate_pools(db, token_id=jup, keep=[], updated_at=T1) == 2
    assert [row["active"] for row in pools(db)] == [0, 0]


def test_deactivate_pools_leaves_already_inactive_pools_alone(db: sqlite3.Connection) -> None:
    add_token(db)
    jup = token_id(db, "solana", JUP_SOL)
    add_pool(db, jup, POOL_B)
    deactivate_pools(db, token_id=jup, keep=[], updated_at=T0)

    assert deactivate_pools(db, token_id=jup, keep=[], updated_at=T1) == 0
    assert pools(db)[0]["updated_at"] == to_db_time(T0)


def test_deactivate_pools_of_inactive_tokens_switches_off_only_their_pools(
    db: sqlite3.Connection,
) -> None:
    sol_address = "So11111111111111111111111111111111111111112"
    add_token(db)
    add_token(db, "SOLUSDT", "solana", sol_address)
    jup = token_id(db, "solana", JUP_SOL)
    sol = token_id(db, "solana", sol_address)
    add_pool(db, jup, POOL_A)
    add_pool(db, jup, POOL_B)
    add_pool(db, sol, "SolPool111111111111111111111111111111111111")
    deactivate_pools(db, token_id=jup, keep=[POOL_A], updated_at=T0)  # POOL_B already off
    deactivate_tokens(db, [jup], updated_at=T0)

    assert deactivate_pools_of_inactive_tokens(db, updated_at=T1) == 1
    assert [(row["pool_address"], row["active"], row["updated_at"]) for row in pools(db)] == [
        (POOL_A, 0, to_db_time(T1)),
        (POOL_B, 0, to_db_time(T0)),
        ("SolPool111111111111111111111111111111111111", 1, to_db_time(T0)),
    ]


def test_deactivate_pools_of_inactive_tokens_with_all_active_changes_nothing(
    db: sqlite3.Connection,
) -> None:
    add_token(db)
    add_pool(db, token_id(db, "solana", JUP_SOL), POOL_A)

    assert deactivate_pools_of_inactive_tokens(db, updated_at=T1) == 0
    assert pools(db)[0]["active"] == 1


# --- fx_rates: insert_fx_rate and latest_fx_rate ---------------------------------------


def add_rate(conn: sqlite3.Connection, rate: str, fetched_at: datetime) -> None:
    insert_fx_rate(
        conn,
        usdt_inr_rate=Decimal(rate),
        fetched_at=fetched_at,
        source="coingecko",
        source_updated_at=None,
    )


def test_latest_fx_rate_with_nothing_saved_is_none(db: sqlite3.Connection) -> None:
    assert latest_fx_rate(db) is None


def test_insert_fx_rate_stores_exact_text_and_reads_back(db: sqlite3.Connection) -> None:
    insert_fx_rate(
        db,
        usdt_inr_rate=Decimal("92.90"),
        fetched_at=T1,
        source="coingecko",
        source_updated_at=T0,
    )

    assert db.execute(
        "SELECT fetched_at, usdt_inr_rate, source, source_updated_at FROM fx_rates"
    ).fetchall() == [(to_db_time(T1), "92.90", "coingecko", to_db_time(T0))]
    assert latest_fx_rate(db) == FxRateRow(
        usdt_inr_rate=Decimal("92.90"), fetched_at=T1, source_updated_at=T0
    )


def test_latest_fx_rate_is_the_most_recently_fetched(db: sqlite3.Connection) -> None:
    add_rate(db, "91", T1)
    add_rate(db, "90", T0)  # saved later, but fetched earlier

    latest = latest_fx_rate(db)

    assert latest is not None
    assert latest.usdt_inr_rate == Decimal("91")
    assert latest.fetched_at == T1
    assert latest.source_updated_at is None


def test_insert_fx_rate_rejects_a_naive_time(db: sqlite3.Connection) -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        add_rate(db, "92.9", datetime(2026, 11, 9, 10, 0))  # noqa: DTZ001

    assert latest_fx_rate(db) is None
