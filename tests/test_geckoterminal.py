"""GeckoTerminal client: top pools per token, the shared rate limiter, retries, errors, logging.

HTTP goes through httpx's built-in mock transport, answering with replies recorded from the live
API (tests/fixtures/geckoterminal/), so no test touches the network. Time is a fake clock: a
"sleep" only moves it forward, so a 12-second spacing costs nothing.
"""

import asyncio
import logging
from collections.abc import Callable, Coroutine
from decimal import Decimal
from typing import Any, TypeVar

import httpx
import pytest

from fake_binance import load_fixture
from fake_geckoterminal import FakeApi, FakeTime, multi_path, pools_path
from ledgermind.config import GeckoTerminalRetrySettings, GeckoTerminalSettings
from ledgermind.sources.geckoterminal import (
    MAX_TOKENS_PER_CALL,
    GeckoTerminal,
    GeckoTerminalDataError,
    GeckoTerminalError,
    GeckoTerminalRateLimitError,
    GeckoTerminalRequestError,
    GeckoTerminalUnavailableError,
    Pool,
    RateLimiter,
)

LOGGER = "ledgermind.sources.geckoterminal"

JUP = "JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN"
WIF = "EKpQGSJtjMFqKZ9KQanSqYXRcF8fBopzLHYxdM65zcjm"
SOL = "So11111111111111111111111111111111111111112"
JUP_TOP_POOL = "C8Gr6AUuq9hEdSYJzoEpNcdjpojPZwqG5MtQbeouNNwg"
WIF_TOP_POOL = "EP2ib6dYdEeqD8MfE2ezHCxX3kP3K2eLKkirfPm5eyMx"
SOL_TOP_POOL = "4YmcGmwEdEfMhP6bGgt1V2tASykC2K6Sg5oBxRyNabK8"
UNI = "0x1f9840a85d5af5bf1d1762f925bdaddc4201f984"
PEPE = "0x6982508145454ce325ddbe47a25d4ec3d2311933"
ONE_INCH = "0x111111111117dc0aa78b770fa6a738034120c302"
BNB_ON_ETH = "0xb8c77482e45f1f44de1745f52c74426c631bdd52"
WETH = "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2"
UNI_TOP_POOL = "0x1d42064fc4beb5f8aaf85f4617ae8b3b5b8bd801"
# A Uniswap v4 pool: its ID is 32 bytes, not a 20-byte address.
ONE_INCH_V4_POOL = "0x1d6ebf506eacf0e98a8c4566687380ddf1601192acd9bce29feeaf0c0245ea6f"


SOLANA_MULTI = multi_path("solana", JUP, WIF, SOL)
JUP_POOLS = pools_path("solana", JUP)


@pytest.fixture
def clock() -> FakeTime:
    return FakeTime()


@pytest.fixture
def api(clock: FakeTime) -> FakeApi:
    return FakeApi(clock)


def client(
    api: FakeApi,
    clock: FakeTime,
    *,
    calls_per_minute: int = 5,
    retry_waits: tuple[float, ...] = (30, 60, 120),
    base_url: str = "https://api.geckoterminal.com/api/v2",
) -> GeckoTerminal:
    return GeckoTerminal(
        GeckoTerminalSettings(base_url=base_url, calls_per_minute=calls_per_minute),
        GeckoTerminalRetrySettings(retry_waits_seconds=retry_waits),
        transport=httpx.MockTransport(api.handle),
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )


T = TypeVar("T")


def run(make: Callable[[], Coroutine[Any, Any, T]]) -> T:
    return asyncio.run(make())


async def top_pools(gt: GeckoTerminal, chain: str, *addresses: str) -> dict[str, tuple[Pool, ...]]:
    async with gt:
        return await gt.top_pools(chain, list(addresses))


async def token_pools(gt: GeckoTerminal, chain: str, address: str) -> tuple[Pool, ...]:
    async with gt:
        return await gt.token_pools(chain, address)


# --- the rate limiter on its own -------------------------------------------------------


def test_limiter_lets_the_first_call_through_at_once(clock: FakeTime) -> None:
    limiter = RateLimiter(5, monotonic=clock.monotonic, sleep=clock.sleep)

    run(limiter.wait_turn)

    assert clock.sleeps == []


def test_limiter_spaces_calls_by_a_minute_divided_by_the_rate(clock: FakeTime) -> None:
    limiter = RateLimiter(5, monotonic=clock.monotonic, sleep=clock.sleep)

    async def three_calls() -> list[float]:
        starts = []
        for _ in range(3):
            await limiter.wait_turn()
            starts.append(clock.current)
        return starts

    assert run(three_calls) == [1000.0, 1012.0, 1024.0]
    assert clock.sleeps == [12.0, 12.0]


def test_limiter_does_not_wait_when_enough_time_has_passed(clock: FakeTime) -> None:
    limiter = RateLimiter(5, monotonic=clock.monotonic, sleep=clock.sleep)

    async def calls() -> None:
        await limiter.wait_turn()
        clock.current += 20
        await limiter.wait_turn()
        clock.current += 5
        await limiter.wait_turn()  # only 5 s since the last one: wait the other 7

    run(calls)

    assert clock.sleeps == [7.0]


def test_limiter_follows_the_configured_rate(clock: FakeTime) -> None:
    limiter = RateLimiter(30, monotonic=clock.monotonic, sleep=clock.sleep)

    async def calls() -> None:
        await limiter.wait_turn()
        await limiter.wait_turn()

    run(calls)

    assert clock.sleeps == [2.0]


def test_limiter_spaces_callers_that_arrive_together(clock: FakeTime) -> None:
    limiter = RateLimiter(5, monotonic=clock.monotonic, sleep=clock.sleep)
    starts: list[float] = []

    async def one_call() -> None:
        await limiter.wait_turn()
        starts.append(clock.current)

    async def together() -> None:
        await asyncio.gather(one_call(), one_call(), one_call())

    run(together)

    assert starts == [1000.0, 1012.0, 1024.0]


@pytest.mark.parametrize("rate", [0, -1])
def test_limiter_rejects_a_rate_below_one(clock: FakeTime, rate: int) -> None:
    with pytest.raises(ValueError):
        RateLimiter(rate, monotonic=clock.monotonic, sleep=clock.sleep)


# --- top_pools: several tokens' top pool in one call -----------------------------------


def test_top_pools_returns_each_tokens_top_pool(api: FakeApi, clock: FakeTime) -> None:
    api.reply(SOLANA_MULTI, fixture="tokens_multi_solana.json")

    found = run(lambda: top_pools(client(api, clock), "solana", JUP, WIF, SOL))

    assert set(found) == {JUP, WIF, SOL}
    assert found[JUP] == (
        Pool(
            chain="solana",
            address=JUP_TOP_POOL,
            name="JUP / SOL",
            dex="meteora",
            liquidity_usd=Decimal("1631447.2413"),
            base_token_address=JUP,
            quote_token_address=SOL,
        ),
    )
    [wif_pool] = found[WIF]
    assert (wif_pool.address, wif_pool.dex) == (WIF_TOP_POOL, "raydium")
    assert wif_pool.liquidity_usd == Decimal("3948633.7")


def test_top_pools_handles_a_token_that_is_the_pools_second_token(
    api: FakeApi, clock: FakeTime
) -> None:
    # SOL's top pool lists another token first and SOL second ("quote").
    api.reply(SOLANA_MULTI, fixture="tokens_multi_solana.json")

    found = run(lambda: top_pools(client(api, clock), "solana", JUP, WIF, SOL))

    [sol_pool] = found[SOL]
    assert sol_pool.address == SOL_TOP_POOL
    assert sol_pool.quote_token_address == SOL
    assert sol_pool.base_token_address != SOL


def test_top_pools_asks_for_the_tokens_and_their_top_pools(api: FakeApi, clock: FakeTime) -> None:
    api.reply(SOLANA_MULTI, fixture="tokens_multi_solana.json")

    run(lambda: top_pools(client(api, clock), "solana", JUP, WIF, SOL))

    [(_, request)] = api.requests
    assert request.method == "GET"
    assert request.url.host == "api.geckoterminal.com"
    assert request.url.path == SOLANA_MULTI
    assert dict(request.url.params) == {"include": "top_pools"}
    assert "application/json" in request.headers["accept"]


def test_top_pools_uses_the_configured_address(api: FakeApi, clock: FakeTime) -> None:
    api.reply(SOLANA_MULTI, fixture="tokens_multi_solana.json")
    gt = client(api, clock, base_url="https://gt.example.com/api/v2")

    run(lambda: top_pools(gt, "solana", JUP, WIF, SOL))

    [(_, request)] = api.requests
    assert request.url.host == "gt.example.com"
    assert request.url.path == SOLANA_MULTI


def test_a_token_geckoterminal_does_not_know_is_left_out(api: FakeApi, clock: FakeTime) -> None:
    unknown = "Unknown111111111111111111111111111111111111"
    api.reply(multi_path("solana", JUP, WIF, SOL, unknown), fixture="tokens_multi_solana.json")

    found = run(lambda: top_pools(client(api, clock), "solana", JUP, WIF, SOL, unknown))

    assert unknown not in found
    assert set(found) == {JUP, WIF, SOL}


def test_top_pools_on_an_evm_chain(api: FakeApi, clock: FakeTime) -> None:
    api.reply(multi_path("eth", UNI, PEPE, ONE_INCH, BNB_ON_ETH), fixture="tokens_multi_eth.json")

    found = run(lambda: top_pools(client(api, clock), "eth", UNI, PEPE, ONE_INCH, BNB_ON_ETH))

    assert set(found) == {UNI, PEPE, ONE_INCH, BNB_ON_ETH}
    [uni_pool] = found[UNI]
    assert uni_pool == Pool(
        chain="eth",
        address=UNI_TOP_POOL,
        name="UNI / WETH 0.3%",
        dex="uniswap_v3",
        liquidity_usd=Decimal("10431371.6389"),
        base_token_address=UNI,
        quote_token_address=WETH,
    )
    # A Uniswap v4 pool ID (32 bytes) is kept whole.
    assert found[ONE_INCH][0].address == ONE_INCH_V4_POOL


def test_evm_addresses_in_the_reply_are_matched_and_stored_lowercase(
    api: FakeApi, clock: FakeTime
) -> None:
    reply = load_fixture("geckoterminal/tokens_multi_eth.json")
    for item in [*reply["data"], *reply["included"]]:
        item["attributes"]["address"] = item["attributes"]["address"].upper().replace("0X", "0x")
    api.reply(multi_path("eth", UNI, PEPE, ONE_INCH, BNB_ON_ETH), reply)

    found = run(lambda: top_pools(client(api, clock), "eth", UNI, PEPE, ONE_INCH, BNB_ON_ETH))

    assert set(found) == {UNI, PEPE, ONE_INCH, BNB_ON_ETH}
    assert found[UNI][0].address == UNI_TOP_POOL


def test_top_pools_with_no_tokens_sends_nothing(api: FakeApi, clock: FakeTime) -> None:
    assert run(lambda: top_pools(client(api, clock), "solana")) == {}
    assert api.requests == []


def test_top_pools_refuses_more_tokens_than_one_call_takes(api: FakeApi, clock: FakeTime) -> None:
    too_many = [f"0x{n:040x}" for n in range(1, MAX_TOKENS_PER_CALL + 2)]

    with pytest.raises(ValueError, match=str(MAX_TOKENS_PER_CALL)):
        run(lambda: top_pools(client(api, clock), "eth", *too_many))

    assert api.requests == []
    assert MAX_TOKENS_PER_CALL == 30


def test_a_pool_with_unusable_liquidity_is_skipped_with_a_warning(
    api: FakeApi, clock: FakeTime, caplog: pytest.LogCaptureFixture
) -> None:
    reply = load_fixture("geckoterminal/tokens_multi_solana.json")
    pools_by_id = {pool["id"]: pool for pool in reply["included"]}
    pools_by_id[f"solana_{JUP_TOP_POOL}"]["attributes"]["reserve_in_usd"] = None
    pools_by_id[f"solana_{WIF_TOP_POOL}"]["attributes"]["reserve_in_usd"] = "-5"
    api.reply(SOLANA_MULTI, reply)
    caplog.set_level(logging.WARNING, LOGGER)

    found = run(lambda: top_pools(client(api, clock), "solana", JUP, WIF, SOL))

    assert found[JUP] == ()
    assert found[WIF] == ()
    assert [pool.address for pool in found[SOL]] == [SOL_TOP_POOL]
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 2
    assert all("skipped" in message for message in warnings)


@pytest.mark.parametrize("reserve", ["NaN", "Infinity", "lots", 12.5])
def test_liquidity_must_be_a_finite_decimal_string(
    api: FakeApi, clock: FakeTime, reserve: object
) -> None:
    reply = load_fixture("geckoterminal/tokens_multi_solana.json")
    for pool in reply["included"]:
        pool["attributes"]["reserve_in_usd"] = reserve
    api.reply(SOLANA_MULTI, reply)

    found = run(lambda: top_pools(client(api, clock), "solana", JUP, WIF, SOL))

    assert found == {JUP: (), WIF: (), SOL: ()}


def test_a_top_pool_missing_from_the_reply_is_skipped(api: FakeApi, clock: FakeTime) -> None:
    reply = load_fixture("geckoterminal/tokens_multi_solana.json")
    reply["included"] = [p for p in reply["included"] if p["id"] != f"solana_{JUP_TOP_POOL}"]
    api.reply(SOLANA_MULTI, reply)

    found = run(lambda: top_pools(client(api, clock), "solana", JUP, WIF, SOL))

    assert found[JUP] == ()
    assert len(found[WIF]) == 1


@pytest.mark.parametrize("body", ["<html>busy</html>", '{"data": "nope"}', "[]"])
def test_an_unreadable_reply_is_a_data_error(api: FakeApi, clock: FakeTime, body: str) -> None:
    api.reply(SOLANA_MULTI, raw=body)

    with pytest.raises(GeckoTerminalDataError) as excinfo:
        run(lambda: top_pools(client(api, clock), "solana", JUP, WIF, SOL))

    assert excinfo.value.status == 200


def test_an_unknown_chain_is_a_request_error(api: FakeApi, clock: FakeTime) -> None:
    # GeckoTerminal answers 404 for a network it doesn't know.
    with pytest.raises(GeckoTerminalRequestError) as excinfo:
        run(lambda: top_pools(client(api, clock), "solana", JUP))

    assert excinfo.value.status == 404
    assert "Not Found" in str(excinfo.value)
    assert len(api.requests) == 1


# --- token_pools: one token's pools (when more than one pool per token is wanted) ------


def test_token_pools_returns_the_pools_in_the_order_sent(api: FakeApi, clock: FakeTime) -> None:
    api.reply(JUP_POOLS, fixture="token_pools_jup.json")

    found = run(lambda: token_pools(client(api, clock), "solana", JUP))

    assert [(pool.address, pool.liquidity_usd) for pool in found] == [
        (JUP_TOP_POOL, Decimal("1631447.2413")),
        ("C1MgLojNLWBKADvu9BHdtgzz1oZX4dZ5zGdGcgvvW8Wz", Decimal("499039.9479")),
        ("6sT1fW2omQZxvUVnfrqSULdrauZ7tGDgdBcZcZF3Fu73", Decimal("504489.7366")),
        ("Eio6hAieGTAmKgfvbEfbnXke6o5kfEd74tqHm2Z9SFjf", Decimal("18496.4588")),
        ("7qt1qBnQ5CNNpMH1no6jYAzuyazP5QWXsUZB7dot5kga", Decimal("13945.7125")),
        ("4Ui9QdDNuUaAGqCPcDSp191QrixLzQiLxJ1Gnqvz3szP", Decimal("53078.4696")),
    ]
    assert {pool.chain for pool in found} == {"solana"}
    assert found[1].dex == "orca"
    [(_, request)] = api.requests
    assert request.url.path == JUP_POOLS


def test_token_pools_for_a_token_geckoterminal_does_not_know_is_empty(
    api: FakeApi, clock: FakeTime
) -> None:
    api.reply(JUP_POOLS, fixture="error_not_found.json", status=404)

    assert run(lambda: token_pools(client(api, clock), "solana", JUP)) == ()


# --- spacing, retries and errors -------------------------------------------------------


def test_calls_are_spaced_by_the_shared_limiter(api: FakeApi, clock: FakeTime) -> None:
    api.reply(SOLANA_MULTI, fixture="tokens_multi_solana.json")
    api.reply(JUP_POOLS, fixture="token_pools_jup.json")
    api.reply(SOLANA_MULTI, fixture="tokens_multi_solana.json")
    gt = client(api, clock)

    async def three_calls() -> None:
        async with gt:
            await gt.top_pools("solana", [JUP, WIF, SOL])
            await gt.token_pools("solana", JUP)
            await gt.top_pools("solana", [JUP, WIF, SOL])

    run(three_calls)

    assert api.times() == [1000.0, 1012.0, 1024.0]


def test_calls_from_tasks_running_together_are_spaced_too(api: FakeApi, clock: FakeTime) -> None:
    for _ in range(3):
        api.reply(JUP_POOLS, fixture="token_pools_jup.json")
    gt = client(api, clock)

    async def together() -> None:
        async with gt:
            await asyncio.gather(*(gt.token_pools("solana", JUP) for _ in range(3)))

    run(together)

    assert api.times() == [1000.0, 1012.0, 1024.0]


@pytest.mark.parametrize("status", [429, 500, 502, 503])
def test_rate_limit_or_server_error_is_retried_after_a_wait(
    api: FakeApi, clock: FakeTime, status: int
) -> None:
    api.reply(
        SOLANA_MULTI,
        {"status": {"error_code": status, "error_message": "slow down"}},
        status=status,
    )
    api.reply(SOLANA_MULTI, fixture="tokens_multi_solana.json")

    found = run(lambda: top_pools(client(api, clock), "solana", JUP, WIF, SOL))

    assert set(found) == {JUP, WIF, SOL}
    assert api.times() == [1000.0, 1030.0]
    assert clock.sleeps == [30]


def test_a_timeout_is_retried_after_a_wait(api: FakeApi, clock: FakeTime) -> None:
    api.fail(SOLANA_MULTI, httpx.ReadTimeout)
    api.reply(SOLANA_MULTI, fixture="tokens_multi_solana.json")

    found = run(lambda: top_pools(client(api, clock), "solana", JUP, WIF, SOL))

    assert set(found) == {JUP, WIF, SOL}
    assert clock.sleeps == [30]


def test_a_rate_limit_that_lasts_gives_up_after_the_configured_waits(
    api: FakeApi, clock: FakeTime
) -> None:
    for _ in range(4):
        api.reply(
            SOLANA_MULTI, {"status": {"error_code": 429, "error_message": "Throttled"}}, status=429
        )

    with pytest.raises(GeckoTerminalRateLimitError) as excinfo:
        run(lambda: top_pools(client(api, clock), "solana", JUP, WIF, SOL))

    assert excinfo.value.status == 429
    assert "429" in str(excinfo.value)
    assert clock.sleeps == [30, 60, 120]
    assert len(api.requests) == 4


def test_a_server_error_that_lasts_is_unavailable(api: FakeApi, clock: FakeTime) -> None:
    for _ in range(4):
        api.reply(SOLANA_MULTI, raw="<html>bad gateway</html>", status=502)

    with pytest.raises(GeckoTerminalUnavailableError) as excinfo:
        run(lambda: top_pools(client(api, clock), "solana", JUP, WIF, SOL))

    assert excinfo.value.status == 502
    assert len(api.requests) == 4
    assert clock.sleeps == [30, 60, 120]


def test_no_retry_waits_means_no_retries(api: FakeApi, clock: FakeTime) -> None:
    api.reply(SOLANA_MULTI, {}, status=429)

    with pytest.raises(GeckoTerminalRateLimitError):
        run(lambda: top_pools(client(api, clock, retry_waits=()), "solana", JUP, WIF, SOL))

    assert len(api.requests) == 1
    assert clock.sleeps == []


def test_a_network_error_fails_at_once(api: FakeApi, clock: FakeTime) -> None:
    api.fail(SOLANA_MULTI, httpx.ConnectError)

    with pytest.raises(GeckoTerminalUnavailableError) as excinfo:
        run(lambda: top_pools(client(api, clock), "solana", JUP, WIF, SOL))

    assert excinfo.value.status is None
    assert len(api.requests) == 1
    assert clock.sleeps == []


def test_a_bad_request_fails_at_once(api: FakeApi, clock: FakeTime) -> None:
    api.reply(SOLANA_MULTI, {"errors": [{"status": "400", "title": "Bad Request"}]}, status=400)

    with pytest.raises(GeckoTerminalRequestError) as excinfo:
        run(lambda: top_pools(client(api, clock), "solana", JUP, WIF, SOL))

    assert excinfo.value.status == 400
    assert "Bad Request" in str(excinfo.value)
    assert len(api.requests) == 1


def test_errors_do_not_chain_the_http_librarys_exception(api: FakeApi, clock: FakeTime) -> None:
    api.fail(SOLANA_MULTI, httpx.ConnectError)

    with pytest.raises(GeckoTerminalError) as excinfo:
        run(lambda: top_pools(client(api, clock), "solana", JUP, WIF, SOL))

    assert excinfo.value.__cause__ is None
    assert excinfo.value.__suppress_context__


def test_a_long_error_message_is_cut_short(api: FakeApi, clock: FakeTime) -> None:
    api.reply(SOLANA_MULTI, {"errors": [{"title": "x" * 5000}]}, status=400)

    with pytest.raises(GeckoTerminalRequestError) as excinfo:
        run(lambda: top_pools(client(api, clock), "solana", JUP, WIF, SOL))

    assert len(str(excinfo.value)) < 400


# --- logging ---------------------------------------------------------------------------


def test_one_info_line_per_call_without_the_body(
    api: FakeApi, clock: FakeTime, caplog: pytest.LogCaptureFixture
) -> None:
    api.reply(SOLANA_MULTI, fixture="tokens_multi_solana.json")
    caplog.set_level(logging.DEBUG, LOGGER)

    run(lambda: top_pools(client(api, clock), "solana", JUP, WIF, SOL))

    infos = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
    assert len(infos) == 1
    [line] = infos
    assert "GeckoTerminal GET" in line
    assert "solana" in line
    assert "HTTP 200" in line
    assert " ms" in line
    assert "3 pools" in line
    everything = "\n".join(r.getMessage() for r in caplog.records)
    assert JUP_TOP_POOL not in everything
    assert "reserve_in_usd" not in everything


def test_each_failed_attempt_logs_one_warning(
    api: FakeApi, clock: FakeTime, caplog: pytest.LogCaptureFixture
) -> None:
    api.reply(
        SOLANA_MULTI, {"status": {"error_code": 429, "error_message": "Throttled"}}, status=429
    )
    api.reply(SOLANA_MULTI, fixture="tokens_multi_solana.json")
    caplog.set_level(logging.INFO, LOGGER)

    run(lambda: top_pools(client(api, clock), "solana", JUP, WIF, SOL))

    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "429" in warnings[0]
    assert "Throttled" in warnings[0]
    assert "30" in warnings[0]  # says how long it waits


def test_the_http_librarys_own_request_lines_are_not_logged(
    api: FakeApi, clock: FakeTime, caplog: pytest.LogCaptureFixture
) -> None:
    """httpx logs every request URL at INFO; that would be a second line per call."""
    api.reply(SOLANA_MULTI, fixture="tokens_multi_solana.json")
    caplog.set_level(logging.INFO)

    run(lambda: top_pools(client(api, clock), "solana", JUP, WIF, SOL))

    assert [r for r in caplog.records if r.name.startswith(("httpx", "httpcore"))] == []
