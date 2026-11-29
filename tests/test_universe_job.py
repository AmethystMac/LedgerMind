"""The universe job: Binance coin list -> tokens, GeckoTerminal -> pools, once at start + daily.

Binance is the fake server on localhost (real ccxt client); GeckoTerminal is httpx's mock
transport on a fake clock, answering whichever tokens it's asked about from a small table.
"""

import asyncio
import json
import logging
import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from fake_binance import FakeBinance, load_fixture
from fake_geckoterminal import FakeTime
from ledgermind.config import (
    BinanceSettings,
    GeckoTerminalRetrySettings,
    GeckoTerminalSettings,
    Secrets,
    Settings,
    UniverseSettings,
)
from ledgermind.db.migrate import open_database
from ledgermind.jobs import JobError, run_recorded
from ledgermind.sources.geckoterminal import GeckoTerminal
from ledgermind.universe.job import refresh_universe

T0 = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
EXCHANGE_INFO = "/api/v3/exchangeInfo"
COIN_LIST = "/sapi/v1/capital/config/getall"
LOGGER = "ledgermind.universe.job"

# What the Binance fixtures map to on Solana + Ethereum.
JUP = "JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN"
PEPE = "0x6982508145454ce325ddbe47a25d4ec3d2311933"
BBTC = "0x9be89d2a4cd102d8fecc6bf9da793be995c22541"
WSOL = "So11111111111111111111111111111111111111112"
WETH = "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2"

JUP_POOL = "C8Gr6AUuq9hEdSYJzoEpNcdjpojPZwqG5MtQbeouNNwg"
PEPE_POOL = "0x" + "a1" * 20
BBTC_POOL = "0x" + "b2" * 20

# (chain, token address) -> (pool address, liquidity in USD, quote token address)
POOLS = {
    ("solana", JUP): (JUP_POOL, "1631447.2413", WSOL),
    ("eth", PEPE): (PEPE_POOL, "2000000", WETH),
    ("eth", BBTC): (BBTC_POOL, "1000000", WETH),
}


class FakeGecko:
    """Answers ``tokens/multi`` for any tokens from ``POOLS``; records the tokens asked about."""

    def __init__(self) -> None:
        self.asked: list[tuple[str, tuple[str, ...]]] = []
        self.status = 200

    def handle(self, request: httpx.Request) -> httpx.Response:
        parts = request.url.path.split("/")
        # /api/v2/networks/{chain}/tokens/multi/{a,b,...}
        chain, addresses = parts[4], tuple(parts[7].split(","))
        self.asked.append((chain, addresses))
        if self.status != 200:
            body = {"errors": [{"status": str(self.status), "title": "Internal error"}]}
            return httpx.Response(self.status, content=json.dumps(body).encode(), request=request)
        data, included = [], []
        for address in addresses:
            found = POOLS.get((chain, address))
            refs = []
            if found is not None:
                pool, liquidity, quote = found
                refs.append({"id": f"{chain}_{pool}", "type": "pool"})
                included.append(
                    {
                        "id": f"{chain}_{pool}",
                        "type": "pool",
                        "attributes": {
                            "address": pool,
                            "name": "TOKEN / QUOTE",
                            "reserve_in_usd": liquidity,
                        },
                        "relationships": {
                            "base_token": {"data": {"id": f"{chain}_{address}"}},
                            "quote_token": {"data": {"id": f"{chain}_{quote}"}},
                            "dex": {"data": {"id": "some-dex"}},
                        },
                    }
                )
            data.append(
                {
                    "id": f"{chain}_{address}",
                    "type": "token",
                    "attributes": {"address": address},
                    "relationships": {"top_pools": {"data": refs}},
                }
            )
        body = {"data": data, "included": included}
        return httpx.Response(200, content=json.dumps(body).encode(), request=request)


@pytest.fixture
def db(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    conn = open_database(tmp_path / "ledgermind.db")
    yield conn
    conn.close()


@pytest.fixture
def gecko() -> FakeGecko:
    return FakeGecko()


def settings_for(binance: FakeBinance, chains: tuple[str, ...] = ("solana", "eth")) -> Settings:
    return Settings(
        binance=BinanceSettings(base_url=binance.base_url),
        universe=UniverseSettings(chains=chains),
    )


def key() -> Secrets:
    return Secrets.model_construct(
        binance_api_key=SecretStr("k-123"), binance_api_secret=SecretStr("s-456")
    )


def reply_binance(fake: FakeBinance, *, drop_pair: str | None = None) -> None:
    exchange_info = load_fixture("binance/exchange_info.json")
    if drop_pair is not None:
        exchange_info["symbols"] = [s for s in exchange_info["symbols"] if s["symbol"] != drop_pair]
    fake.reply(EXCHANGE_INFO, exchange_info)
    fake.reply(COIN_LIST, fixture="binance/capital_config_getall.json")


class Clock:
    """``updated_at`` times: T0, then one second later on each call."""

    def __init__(self, start: datetime = T0) -> None:
        self.start = start
        self.calls = 0

    def __call__(self) -> datetime:
        self.calls += 1
        return self.start + timedelta(seconds=self.calls)


def run_job(
    db: sqlite3.Connection,
    gecko: FakeGecko,
    settings: Settings,
    secrets: Secrets,
    *,
    recorded: bool = False,
) -> int | None:
    """Run the universe job once; with ``recorded``, through the job boundary (``job_runs``)."""
    clock = FakeTime()

    async def go() -> int | None:
        client = GeckoTerminal(
            GeckoTerminalSettings(),
            GeckoTerminalRetrySettings(retry_waits_seconds=()),
            transport=httpx.MockTransport(gecko.handle),
            monotonic=clock.monotonic,
            sleep=clock.sleep,
        )
        async with client:

            async def job() -> int:
                return await refresh_universe(db, settings, secrets, client, now=Clock())

            if recorded:
                await run_recorded(db, "universe", job)
                return None
            return await job()

    return asyncio.run(go())


def tokens(db: sqlite3.Connection) -> list[tuple[Any, ...]]:
    return db.execute(
        "SELECT id, binance_symbol, chain, active FROM tokens ORDER BY binance_symbol, chain"
    ).fetchall()


def pools(db: sqlite3.Connection) -> list[tuple[Any, ...]]:
    return db.execute(
        "SELECT p.id, t.binance_symbol, p.pool_address, p.active FROM pools p "
        "JOIN tokens t ON t.id = p.token_id ORDER BY t.binance_symbol"
    ).fetchall()


def job_runs(db: sqlite3.Connection) -> list[tuple[Any, ...]]:
    return db.execute(
        "SELECT job, ok, items_processed, error_text FROM job_runs ORDER BY id"
    ).fetchall()


def active(rows: list[tuple[Any, ...]]) -> list[str]:
    return [row[1] for row in rows if row[-1] == 1]


# --- a normal run ----------------------------------------------------------------------


def test_a_run_saves_tokens_and_pools_and_counts_both(
    db: sqlite3.Connection, fake_binance: FakeBinance, gecko: FakeGecko
) -> None:
    reply_binance(fake_binance)

    items = run_job(db, gecko, settings_for(fake_binance), key())

    assert items == 6  # 3 tokens + 3 pools
    assert [row[1:] for row in tokens(db)] == [
        ("BTCUSDT", "eth", 1),
        ("JUPUSDT", "solana", 1),
        ("PEPEUSDT", "eth", 1),
    ]
    assert [row[1:] for row in pools(db)] == [
        ("BTCUSDT", BBTC_POOL, 1),
        ("JUPUSDT", JUP_POOL, 1),
        ("PEPEUSDT", PEPE_POOL, 1),
    ]


def test_a_run_is_recorded_in_job_runs(
    db: sqlite3.Connection, fake_binance: FakeBinance, gecko: FakeGecko
) -> None:
    reply_binance(fake_binance)

    run_job(db, gecko, settings_for(fake_binance), key(), recorded=True)

    assert job_runs(db) == [("universe", 1, 6, None)]


def test_running_twice_does_not_duplicate_rows(
    db: sqlite3.Connection, fake_binance: FakeBinance, gecko: FakeGecko
) -> None:
    reply_binance(fake_binance)
    reply_binance(fake_binance)
    run_job(db, gecko, settings_for(fake_binance), key())
    first = (tokens(db), pools(db))

    run_job(db, gecko, settings_for(fake_binance), key())

    assert (tokens(db), pools(db)) == first


def test_a_run_logs_one_summary_line(
    db: sqlite3.Connection,
    fake_binance: FakeBinance,
    gecko: FakeGecko,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger=LOGGER)
    reply_binance(fake_binance)

    run_job(db, gecko, settings_for(fake_binance), key())

    [line] = [r.getMessage() for r in caplog.records if r.name == LOGGER]
    assert "3 tokens" in line
    assert "3 pools" in line
    assert "0 switched off" in line


# --- tokens that are gone --------------------------------------------------------------


def test_a_token_removed_from_binance_is_switched_off_with_its_pool(
    db: sqlite3.Connection, fake_binance: FakeBinance, gecko: FakeGecko
) -> None:
    reply_binance(fake_binance)
    reply_binance(fake_binance, drop_pair="PEPEUSDT")
    run_job(db, gecko, settings_for(fake_binance), key())
    gecko.asked.clear()

    items = run_job(db, gecko, settings_for(fake_binance), key())

    assert items == 4  # 2 tokens + 2 pools
    assert active(tokens(db)) == ["BTCUSDT", "JUPUSDT"]
    assert [row[1:] for row in tokens(db)][2] == ("PEPEUSDT", "eth", 0)
    assert active(pools(db)) == ["BTCUSDT", "JUPUSDT"]
    assert len(pools(db)) == 3  # PEPE's pool is switched off, not deleted
    assert gecko.asked == [("solana", (JUP,)), ("eth", (BBTC,))]


def test_a_chain_taken_out_of_the_config_is_switched_off(
    db: sqlite3.Connection, fake_binance: FakeBinance, gecko: FakeGecko
) -> None:
    reply_binance(fake_binance)
    reply_binance(fake_binance)
    run_job(db, gecko, settings_for(fake_binance), key())

    run_job(db, gecko, settings_for(fake_binance, chains=("solana",)), key())

    assert active(tokens(db)) == ["JUPUSDT"]
    assert active(pools(db)) == ["JUPUSDT"]


def test_a_token_back_on_binance_is_switched_on_again_with_its_pool(
    db: sqlite3.Connection, fake_binance: FakeBinance, gecko: FakeGecko
) -> None:
    reply_binance(fake_binance)
    reply_binance(fake_binance, drop_pair="PEPEUSDT")
    reply_binance(fake_binance)
    run_job(db, gecko, settings_for(fake_binance), key())
    first = (tokens(db), pools(db))
    run_job(db, gecko, settings_for(fake_binance), key())

    run_job(db, gecko, settings_for(fake_binance), key())

    assert (tokens(db), pools(db)) == first  # same rows, same ids, all active again


# --- failures --------------------------------------------------------------------------


def test_when_binance_fails_nothing_changes_and_the_run_fails_in_one_line(
    db: sqlite3.Connection,
    fake_binance: FakeBinance,
    gecko: FakeGecko,
    caplog: pytest.LogCaptureFixture,
) -> None:
    reply_binance(fake_binance)
    run_job(db, gecko, settings_for(fake_binance), key())
    before = (tokens(db), pools(db))
    gecko.asked.clear()
    fake_binance.reply(COIN_LIST, {"code": -1001, "msg": "Internal error."}, status=503)
    caplog.set_level(logging.INFO, logger="ledgermind.jobs")

    run_job(db, gecko, settings_for(fake_binance), key(), recorded=True)

    [(job, ok, items, error_text)] = job_runs(db)
    assert (job, ok, items) == ("universe", 0, None)
    assert "503" in error_text
    assert (tokens(db), pools(db)) == before
    assert gecko.asked == []
    [record] = [r for r in caplog.records if r.name == "ledgermind.jobs"]
    assert record.exc_info is None


def test_without_a_binance_key_the_run_fails_with_a_clear_message(
    db: sqlite3.Connection, fake_binance: FakeBinance, gecko: FakeGecko
) -> None:
    with pytest.raises(JobError, match="BINANCE_API_KEY"):
        run_job(db, gecko, settings_for(fake_binance), Secrets.model_construct())

    assert fake_binance.requests == []
    assert gecko.asked == []


def test_an_empty_coin_list_switches_nothing_off(
    db: sqlite3.Connection, fake_binance: FakeBinance, gecko: FakeGecko
) -> None:
    reply_binance(fake_binance)
    run_job(db, gecko, settings_for(fake_binance), key())
    before = (tokens(db), pools(db))
    fake_binance.reply(EXCHANGE_INFO, fixture="binance/exchange_info.json")
    # A coin list Binance sends fine, but with no contract on the configured chains.
    no_contracts = [
        c for c in load_fixture("binance/capital_config_getall.json") if c["coin"] == "ICP"
    ]
    fake_binance.reply(COIN_LIST, no_contracts)
    gecko.asked.clear()

    with pytest.raises(JobError, match="no contracts"):
        run_job(db, gecko, settings_for(fake_binance), key())

    assert (tokens(db), pools(db)) == before
    assert gecko.asked == []


def test_when_geckoterminal_fails_the_tokens_stay_saved(
    db: sqlite3.Connection, fake_binance: FakeBinance, gecko: FakeGecko
) -> None:
    reply_binance(fake_binance)
    gecko.status = 500

    run_job(db, gecko, settings_for(fake_binance), key(), recorded=True)

    [(job, ok, _, error_text)] = job_runs(db)
    assert (job, ok) == ("universe", 0)
    assert "GeckoTerminal" in error_text
    assert active(tokens(db)) == ["BTCUSDT", "JUPUSDT", "PEPEUSDT"]
    assert pools(db) == []
