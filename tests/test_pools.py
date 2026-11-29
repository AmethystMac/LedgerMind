"""Pool discovery: choosing each token's top pools, shared pools, saving, and the call budget.

GeckoTerminal is faked (see fake_geckoterminal.py) with replies recorded from the live API, on
a fake clock, so a refresh that would take minutes runs instantly and its call times can be
checked.
"""

import asyncio
import itertools
import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from ledgermind.sources.geckoterminal import GeckoTerminal, GeckoTerminalRequestError, Pool
from ledgermind.universe.pools import (
    ChainPools,
    PoolRefresh,
    SharedPool,
    assign_shared_pools,
    choose_pools,
    format_refresh,
    refresh_pools,
)

from fake_binance import load_fixture
from fake_geckoterminal import FakeApi, FakeTime, multi_path, pools_path
from ledgermind.config import GeckoTerminalSettings, UniverseSettings
from ledgermind.db import repo
from ledgermind.db.migrate import open_database
from ledgermind.db.repo import TokenRow

T0 = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)

JUP = "JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN"
WIF = "EKpQGSJtjMFqKZ9KQanSqYXRcF8fBopzLHYxdM65zcjm"
SOL = "So11111111111111111111111111111111111111112"
UNKNOWN = "Unknown111111111111111111111111111111111111"
JUP_TOP_POOL = "C8Gr6AUuq9hEdSYJzoEpNcdjpojPZwqG5MtQbeouNNwg"
WIF_TOP_POOL = "EP2ib6dYdEeqD8MfE2ezHCxX3kP3K2eLKkirfPm5eyMx"
SOL_TOP_POOL = "4YmcGmwEdEfMhP6bGgt1V2tASykC2K6Sg5oBxRyNabK8"
UNI = "0x1f9840a85d5af5bf1d1762f925bdaddc4201f984"
PEPE = "0x6982508145454ce325ddbe47a25d4ec3d2311933"
ONE_INCH = "0x111111111117dc0aa78b770fa6a738034120c302"
BNB_ON_ETH = "0xb8c77482e45f1f44de1745f52c74426c631bdd52"
UNI_TOP_POOL = "0x1d42064fc4beb5f8aaf85f4617ae8b3b5b8bd801"

EMPTY_MULTI: dict[str, list[object]] = {"data": [], "included": []}


@pytest.fixture
def db(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    conn = open_database(tmp_path / "ledgermind.db")
    yield conn
    conn.close()


@pytest.fixture
def clock() -> FakeTime:
    return FakeTime()


@pytest.fixture
def api(clock: FakeTime) -> FakeApi:
    return FakeApi(clock)


def add_token(conn: sqlite3.Connection, symbol: str, chain: str, address: str) -> None:
    repo.upsert_token(
        conn,
        binance_symbol=symbol,
        base_asset=symbol.removesuffix("USDT"),
        chain=chain,
        contract_address=address,
        updated_at=T0,
    )


def add_solana_tokens(conn: sqlite3.Connection) -> None:
    add_token(conn, "JUPUSDT", "solana", JUP)
    add_token(conn, "WIFUSDT", "solana", WIF)
    add_token(conn, "SOLUSDT", "solana", SOL)


def add_eth_tokens(conn: sqlite3.Connection) -> None:
    add_token(conn, "UNIUSDT", "eth", UNI)
    add_token(conn, "PEPEUSDT", "eth", PEPE)
    add_token(conn, "1INCHUSDT", "eth", ONE_INCH)
    add_token(conn, "BNBUSDT", "eth", BNB_ON_ETH)


SOLANA_MULTI = multi_path("solana", JUP, WIF, SOL)
ETH_MULTI = multi_path("eth", UNI, PEPE, ONE_INCH, BNB_ON_ETH)


def settings(
    chains: tuple[str, ...] = ("solana",),
    pools_per_token: int = 1,
    min_liquidity_usd: str = "50000",
) -> UniverseSettings:
    return UniverseSettings(
        chains=chains,
        pools_per_token=pools_per_token,
        min_liquidity_usd=Decimal(min_liquidity_usd),
    )


class Clock:
    """Wall-clock time for ``updated_at``: one second later on each call."""

    def __init__(self) -> None:
        self.calls = 0

    def __call__(self) -> datetime:
        self.calls += 1
        return T0 + timedelta(seconds=self.calls)


def refresh(
    db: sqlite3.Connection,
    api: FakeApi,
    clock: FakeTime,
    universe: UniverseSettings,
) -> PoolRefresh:
    async def go() -> PoolRefresh:
        gt = GeckoTerminal(
            GeckoTerminalSettings(),
            transport=httpx.MockTransport(api.handle),
            monotonic=clock.monotonic,
            sleep=clock.sleep,
        )
        async with gt:
            return await refresh_pools(db, gt, universe, now=Clock())

    return asyncio.run(go())


def pool_rows(conn: sqlite3.Connection) -> list[tuple[str, str, str, int]]:
    """(token symbol, pool address, liquidity, active) for every pool, by pool address."""
    return conn.execute(
        "SELECT t.binance_symbol, p.pool_address, p.liquidity_usd, p.active "
        "FROM pools p JOIN tokens t ON t.id = p.token_id ORDER BY p.pool_address"
    ).fetchall()


def active_pool_rows(conn: sqlite3.Connection) -> list[tuple[str, str]]:
    return [(symbol, address) for symbol, address, _, active in pool_rows(conn) if active]


# --- choose_pools: top k at or above the minimum ---------------------------------------


def pool(address: str, liquidity: str, base: str = JUP, quote: str = SOL) -> Pool:
    return Pool(
        chain="solana",
        address=address,
        name="",
        dex="meteora",
        liquidity_usd=Decimal(liquidity),
        base_token_address=base,
        quote_token_address=quote,
    )


# As GeckoTerminal sends JUP's pools: not sorted by liquidity.
JUP_POOLS = (
    pool("A", "1631447.2413"),
    pool("B", "499039.9479"),
    pool("C", "504489.7366"),
    pool("D", "18496.4588"),
    pool("E", "53078.4696"),
)


def addresses(pools: tuple[Pool, ...]) -> list[str]:
    return [p.address for p in pools]


def test_choose_keeps_the_biggest_pools_first() -> None:
    chosen = choose_pools(JUP_POOLS, pools_per_token=3, min_liquidity_usd=Decimal(50000))

    assert addresses(chosen) == ["A", "C", "B"]


def test_choose_drops_pools_below_the_minimum() -> None:
    chosen = choose_pools(JUP_POOLS, pools_per_token=10, min_liquidity_usd=Decimal(50000))

    assert addresses(chosen) == ["A", "C", "B", "E"]


def test_choose_keeps_a_pool_exactly_at_the_minimum() -> None:
    chosen = choose_pools(JUP_POOLS, pools_per_token=10, min_liquidity_usd=Decimal("53078.4696"))

    assert addresses(chosen) == ["A", "C", "B", "E"]


def test_choose_with_every_pool_too_small_is_empty() -> None:
    assert choose_pools(JUP_POOLS, pools_per_token=1, min_liquidity_usd=Decimal(10**7)) == ()


def test_choose_breaks_ties_by_address() -> None:
    tied = (pool("Z", "100000"), pool("M", "100000"), pool("Q", "100000"))

    chosen = choose_pools(tied, pools_per_token=2, min_liquidity_usd=Decimal(0))

    assert addresses(chosen) == ["M", "Q"]


# --- assign_shared_pools: one pool, one token ------------------------------------------


def token(token_id: int, symbol: str, address: str) -> TokenRow:
    return TokenRow(token_id, symbol, symbol.removesuffix("USDT"), "solana", address)


X = token(1, "XUSDT", "XAddr1111111111111111111111111111111111111")
Y = token(2, "YUSDT", "YAddr1111111111111111111111111111111111111")
Z = token(3, "ZUSDT", "ZAddr1111111111111111111111111111111111111")


def test_a_pool_shared_by_two_tokens_goes_to_its_base_token() -> None:
    shared = pool("P", "900000", base=Y.contract_address, quote=X.contract_address)

    kept, dropped = assign_shared_pools({X: (shared,), Y: (shared,)})

    assert kept == {X: (), Y: (shared,)}
    assert dropped == (SharedPool("solana", "P", kept_for="YUSDT", dropped_for=("XUSDT",)),)


def test_a_shared_pool_whose_base_is_neither_token_goes_to_the_first_token() -> None:
    shared = pool("P", "900000", base="Other111111111111111111111111111111111111", quote=SOL)

    kept, dropped = assign_shared_pools({Z: (shared,), X: (shared,), Y: (shared,)})

    assert kept == {X: (shared,), Y: (), Z: ()}
    assert dropped == (SharedPool("solana", "P", kept_for="XUSDT", dropped_for=("YUSDT", "ZUSDT")),)


def test_losing_a_shared_pool_keeps_the_tokens_other_pools() -> None:
    shared = pool("P", "900000", base=Y.contract_address, quote=X.contract_address)
    own = pool("Q", "600000", base=X.contract_address)

    kept, _ = assign_shared_pools({X: (shared, own), Y: (shared,)})

    assert kept[X] == (own,)


def test_pools_that_are_not_shared_are_left_alone() -> None:
    found = {X: (pool("P", "1"),), Y: (pool("Q", "2"),)}

    kept, dropped = assign_shared_pools(found)

    assert kept == found
    assert dropped == ()


# --- refresh_pools with one pool per token: the batch endpoint --------------------------


def test_refresh_saves_each_tokens_top_pool(
    db: sqlite3.Connection, api: FakeApi, clock: FakeTime
) -> None:
    add_solana_tokens(db)
    api.reply(SOLANA_MULTI, fixture="tokens_multi_solana.json")

    result = refresh(db, api, clock, settings())

    assert pool_rows(db) == [
        ("SOLUSDT", SOL_TOP_POOL, "1472277482.7862", 1),
        ("JUPUSDT", JUP_TOP_POOL, "1631447.2413", 1),
        ("WIFUSDT", WIF_TOP_POOL, "3948633.7", 1),
    ]
    assert result.chains == (
        ChainPools(
            chain="solana",
            token_count=3,
            tokens_with_pools=3,
            pools_saved=3,
            pools_switched_off=0,
            not_found=(),
            too_small=(),
            shared=(),
            calls=1,
        ),
    )


def test_refresh_stores_dex_chain_and_update_time(
    db: sqlite3.Connection, api: FakeApi, clock: FakeTime
) -> None:
    add_solana_tokens(db)
    api.reply(SOLANA_MULTI, fixture="tokens_multi_solana.json")

    refresh(db, api, clock, settings())

    row = db.execute(
        "SELECT chain, dex, updated_at, last_polled_at FROM pools WHERE pool_address = ?",
        (JUP_TOP_POOL,),
    ).fetchone()
    assert row[0] == "solana"
    assert row[1] == "meteora"
    assert repo.from_db_time(row[2]) > T0
    assert row[3] is None


def test_tokens_geckoterminal_does_not_know_are_listed(
    db: sqlite3.Connection, api: FakeApi, clock: FakeTime
) -> None:
    add_solana_tokens(db)
    add_token(db, "UNKUSDT", "solana", UNKNOWN)
    api.reply(multi_path("solana", JUP, WIF, SOL, UNKNOWN), fixture="tokens_multi_solana.json")

    [chain] = refresh(db, api, clock, settings()).chains

    assert chain.not_found == ("UNKUSDT",)
    assert (chain.token_count, chain.tokens_with_pools) == (4, 3)


def test_tokens_whose_pools_are_all_too_small_are_listed(
    db: sqlite3.Connection, api: FakeApi, clock: FakeTime
) -> None:
    add_solana_tokens(db)
    api.reply(SOLANA_MULTI, fixture="tokens_multi_solana.json")

    [chain] = refresh(db, api, clock, settings(min_liquidity_usd="2000000")).chains

    assert chain.too_small == ("JUPUSDT",)
    assert [symbol for symbol, _ in active_pool_rows(db)] == ["SOLUSDT", "WIFUSDT"]


def test_only_active_tokens_on_the_configured_chains_are_looked_up(
    db: sqlite3.Connection, api: FakeApi, clock: FakeTime
) -> None:
    add_solana_tokens(db)
    add_token(db, "OLDUSDT", "solana", UNKNOWN)
    db.execute("UPDATE tokens SET active = 0 WHERE binance_symbol = 'OLDUSDT'")
    add_eth_tokens(db)
    api.reply(SOLANA_MULTI, fixture="tokens_multi_solana.json")

    result = refresh(db, api, clock, settings(chains=("solana",)))

    assert [request.url.path for _, request in api.requests] == [SOLANA_MULTI]
    assert [chain.chain for chain in result.chains] == ["solana"]


def test_tokens_are_sent_in_batches_of_at_most_30(
    db: sqlite3.Connection, api: FakeApi, clock: FakeTime
) -> None:
    contracts = [f"0x{n:040x}" for n in range(1, 66)]
    for n, address in enumerate(contracts):
        add_token(db, f"T{n}USDT", "eth", address)
    for batch in (contracts[:30], contracts[30:60], contracts[60:]):
        api.reply(multi_path("eth", *batch), EMPTY_MULTI)

    [chain] = refresh(db, api, clock, settings(chains=("eth",))).chains

    sent = [request.url.path.rsplit("/", 1)[1].split(",") for _, request in api.requests]
    assert [len(batch) for batch in sent] == [30, 30, 5]
    assert [address for batch in sent for address in batch] == contracts
    assert chain.calls == 3
    assert len(chain.not_found) == 65


def test_a_full_refresh_stays_within_the_call_budget(
    db: sqlite3.Connection, api: FakeApi, clock: FakeTime
) -> None:
    """As many tokens per chain as Binance maps today: 24 calls, 12 s apart, under 5 minutes."""
    per_chain = {"bsc": 321, "eth": 213, "solana": 39, "base": 33, "arbitrum": 23}
    n = 0
    for chain, count in per_chain.items():
        contracts = []
        for _ in range(count):
            n += 1
            contracts.append(f"0x{n:040x}")
            add_token(db, f"T{n}USDT", chain, contracts[-1])
        for start in range(0, count, 30):
            api.reply(multi_path(chain, *contracts[start : start + 30]), EMPTY_MULTI)

    result = refresh(db, api, clock, settings(chains=tuple(per_chain)))

    times = api.times()
    assert len(times) == 24
    assert result.calls == 24
    assert all(later - earlier >= 12 for earlier, later in itertools.pairwise(times))
    assert max(sum(1 for t in times if start <= t < start + 60) for start in times) <= 5
    assert times[-1] - times[0] < 5 * 60  # well inside an hour of the budget
    assert all(request.url.path.count(",") <= 29 for _, request in api.requests)


# --- refresh_pools with several pools per token: one call per token --------------------


def test_several_pools_per_token_use_one_call_per_token(
    db: sqlite3.Connection, api: FakeApi, clock: FakeTime
) -> None:
    add_token(db, "JUPUSDT", "solana", JUP)
    add_token(db, "UNKUSDT", "solana", UNKNOWN)
    api.reply(pools_path("solana", JUP), fixture="token_pools_jup.json")
    api.reply(pools_path("solana", UNKNOWN), fixture="error_not_found.json", status=404)

    [chain] = refresh(db, api, clock, settings(pools_per_token=2)).chains

    assert [request.url.path for _, request in api.requests] == [
        pools_path("solana", JUP),
        pools_path("solana", UNKNOWN),
    ]
    assert active_pool_rows(db) == [
        ("JUPUSDT", "6sT1fW2omQZxvUVnfrqSULdrauZ7tGDgdBcZcZF3Fu73"),
        ("JUPUSDT", JUP_TOP_POOL),
    ]
    assert chain.not_found == ("UNKUSDT",)
    assert (chain.pools_saved, chain.calls) == (2, 2)


# --- refreshing again ------------------------------------------------------------------


def multi_with_new_jup_pool() -> dict[str, object]:
    """The Solana reply, but JUP's top pool is now a different pool."""
    reply = load_fixture("geckoterminal/tokens_multi_solana.json")
    new_id = "solana_NewJupPoo1111111111111111111111111111"
    for item in reply["data"]:
        if item["attributes"]["address"] == JUP:
            item["relationships"]["top_pools"]["data"] = [{"id": new_id, "type": "pool"}]
    for item in reply["included"]:
        if item["id"] == f"solana_{JUP_TOP_POOL}":
            item["id"] = new_id
            item["attributes"]["address"] = new_id.removeprefix("solana_")
    return reply


def test_refreshing_twice_does_not_duplicate_pools(
    db: sqlite3.Connection, api: FakeApi, clock: FakeTime
) -> None:
    add_solana_tokens(db)
    api.reply(SOLANA_MULTI, fixture="tokens_multi_solana.json")
    api.reply(SOLANA_MULTI, fixture="tokens_multi_solana.json")

    refresh(db, api, clock, settings())
    db.execute("UPDATE pools SET last_polled_at = 'kept'")
    [chain] = refresh(db, api, clock, settings()).chains

    assert len(pool_rows(db)) == 3
    assert chain.pools_switched_off == 0
    assert {row[0] for row in db.execute("SELECT last_polled_at FROM pools")} == {"kept"}


def test_a_pool_that_drops_out_is_switched_off(
    db: sqlite3.Connection, api: FakeApi, clock: FakeTime
) -> None:
    add_solana_tokens(db)
    api.reply(SOLANA_MULTI, fixture="tokens_multi_solana.json")
    api.reply(SOLANA_MULTI, multi_with_new_jup_pool())

    refresh(db, api, clock, settings())
    [chain] = refresh(db, api, clock, settings()).chains

    rows = {address: (symbol, active) for symbol, address, _, active in pool_rows(db)}
    assert rows[JUP_TOP_POOL] == ("JUPUSDT", 0)
    assert rows["NewJupPoo1111111111111111111111111111"] == ("JUPUSDT", 1)
    assert len(rows) == 4
    assert chain.pools_switched_off == 1


def test_a_token_that_is_no_longer_found_has_its_pools_switched_off(
    db: sqlite3.Connection, api: FakeApi, clock: FakeTime
) -> None:
    add_solana_tokens(db)
    api.reply(SOLANA_MULTI, fixture="tokens_multi_solana.json")
    reply = load_fixture("geckoterminal/tokens_multi_solana.json")
    reply["data"] = [item for item in reply["data"] if item["attributes"]["address"] != JUP]
    api.reply(SOLANA_MULTI, reply)

    refresh(db, api, clock, settings())
    [chain] = refresh(db, api, clock, settings()).chains

    assert ("JUPUSDT", JUP_TOP_POOL) not in active_pool_rows(db)
    assert chain.not_found == ("JUPUSDT",)
    assert chain.pools_switched_off == 1


# --- shared pools, end to end ----------------------------------------------------------


def test_a_top_pool_shared_by_two_tokens_is_saved_once(
    db: sqlite3.Connection, api: FakeApi, clock: FakeTime
) -> None:
    add_eth_tokens(db)
    reply = load_fixture("geckoterminal/tokens_multi_eth.json")
    for item in reply["data"]:
        if item["attributes"]["address"] == PEPE:  # PEPE's top pool is now UNI's (UNI is base)
            item["relationships"]["top_pools"]["data"] = [
                {"id": f"eth_{UNI_TOP_POOL}", "type": "pool"}
            ]
    api.reply(ETH_MULTI, reply)

    [chain] = refresh(db, api, clock, settings(chains=("eth",))).chains

    assert ("UNIUSDT", UNI_TOP_POOL) in active_pool_rows(db)
    assert "PEPEUSDT" not in {symbol for symbol, _ in active_pool_rows(db)}
    assert chain.shared == (
        SharedPool("eth", UNI_TOP_POOL, kept_for="UNIUSDT", dropped_for=("PEPEUSDT",)),
    )
    assert chain.tokens_with_pools == 3


# --- failures and empty runs -----------------------------------------------------------


def test_a_failing_chain_keeps_the_chains_already_saved_and_its_own_old_pools(
    db: sqlite3.Connection, api: FakeApi, clock: FakeTime
) -> None:
    add_solana_tokens(db)
    add_eth_tokens(db)
    uni = next(t for t in repo.active_tokens(db, ["eth"]) if t.binance_symbol == "UNIUSDT")
    repo.upsert_pool(
        db,
        token_id=uni.id,
        chain="eth",
        pool_address=UNI_TOP_POOL,
        dex="uniswap_v3",
        liquidity_usd=Decimal(1),
        updated_at=T0,
    )
    api.reply(SOLANA_MULTI, fixture="tokens_multi_solana.json")
    api.reply(ETH_MULTI, {"errors": [{"title": "Bad Request"}]}, status=400)

    with pytest.raises(GeckoTerminalRequestError):
        refresh(db, api, clock, settings(chains=("solana", "eth")))

    assert len([1 for symbol, *_ in pool_rows(db) if symbol != "UNIUSDT"]) == 3
    assert ("UNIUSDT", UNI_TOP_POOL, "1", 1) in pool_rows(db)
    assert not db.in_transaction


def test_no_tokens_means_no_calls(db: sqlite3.Connection, api: FakeApi, clock: FakeTime) -> None:
    result = refresh(db, api, clock, settings(chains=("solana", "eth")))

    assert api.requests == []
    assert [(c.chain, c.token_count, c.calls) for c in result.chains] == [
        ("solana", 0, 0),
        ("eth", 0, 0),
    ]
    assert (result.token_count, result.calls) == (0, 0)


# --- the printed summary ---------------------------------------------------------------


def test_summary_shows_totals_per_chain_and_the_tokens_left_without_a_pool() -> None:
    result = PoolRefresh(
        chains=(
            ChainPools(
                chain="solana",
                token_count=4,
                tokens_with_pools=2,
                pools_saved=2,
                pools_switched_off=1,
                not_found=("UNKUSDT",),
                too_small=("TINYUSDT",),
                shared=(),
                calls=1,
            ),
            ChainPools(
                chain="eth",
                token_count=3,
                tokens_with_pools=2,
                pools_saved=2,
                pools_switched_off=0,
                not_found=(),
                too_small=(),
                shared=(
                    SharedPool("eth", UNI_TOP_POOL, kept_for="UNIUSDT", dropped_for=("PEPEUSDT",)),
                ),
                calls=1,
            ),
        )
    )

    text = format_refresh(result, Decimal(50000))

    assert "4 of 7 tokens" in text
    assert "4 pools saved" in text
    assert "1 switched off" in text
    assert "2 GeckoTerminal calls" in text
    assert "solana" in text
    assert "eth" in text
    assert "UNKUSDT" in text
    assert "TINYUSDT" in text
    assert "$50,000" in text
    assert UNI_TOP_POOL in text
    assert "UNIUSDT" in text
    assert "PEPEUSDT" in text


def test_summary_with_nothing_to_do_says_to_map_tokens_first() -> None:
    text = format_refresh(PoolRefresh(chains=()), Decimal(50000))

    assert "map-tokens" in text
