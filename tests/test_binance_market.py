"""Binance market data: pair rules, bid/ask, 24h tickers, the coin list, rate limits, errors.

Every test talks to a fake Binance on localhost (see conftest.py) through the real ccxt client,
using responses recorded from the live API and trimmed to a few pairs.
"""

import asyncio
import contextlib
import copy
import hashlib
import hmac
import logging
from collections.abc import Awaitable, Callable
from dataclasses import fields
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from pydantic import SecretStr

from fake_binance import FakeBinance, load_fixture
from ledgermind.config import BinanceSettings
from ledgermind.sources.binance_market import (
    BinanceBannedError,
    BinanceDataError,
    BinanceError,
    BinanceKeyMissingError,
    BinanceMarket,
    BinanceRateLimitError,
    BinanceRequestError,
    BinanceUnavailableError,
    CoinInfo,
    CoinNetwork,
    Quote,
    SymbolRules,
    Ticker24h,
)

EXCHANGE_INFO = "/api/v3/exchangeInfo"
BOOK_TICKER = "/api/v3/ticker/bookTicker"
TICKER_24H = "/api/v3/ticker/24hr"
WEIGHT_HEADER = "X-MBX-USED-WEIGHT-1M"
LOGGER = "ledgermind.sources.binance_market"

T0 = datetime(2026, 11, 28, 10, 0, 30, tzinfo=UTC)


class FakeTime:
    """A settable clock plus a sleep that only records and moves the clock forward."""

    def __init__(self, start: datetime = T0) -> None:
        self.current = start
        self.sleeps: list[float] = []

    def now(self) -> datetime:
        return self.current

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.current += timedelta(seconds=seconds)

    def advance(self, seconds: float) -> None:
        self.current += timedelta(seconds=seconds)


def settings_for(fake: FakeBinance, **overrides: Any) -> BinanceSettings:
    return BinanceSettings(base_url=fake.base_url, **overrides)


def run_with(
    settings: BinanceSettings,
    action: Callable[[BinanceMarket], Awaitable[Any]],
    clock: FakeTime | None = None,
) -> Any:
    clock = clock or FakeTime()

    async def main() -> Any:
        async with BinanceMarket(settings, now=clock.now, sleep=clock.sleep) as market:
            return await action(market)

    return asyncio.run(main())


def exchange_info(fake: FakeBinance) -> dict[str, SymbolRules]:
    fake.reply(EXCHANGE_INFO, fixture="binance/exchange_info.json")
    return run_with(settings_for(fake), lambda m: m.exchange_info())


def market_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == LOGGER]


# --- exchangeInfo: which pairs, min order, step size -----------------------------------


def test_exchange_info_keeps_only_trading_spot_usdt_pairs(fake_binance: FakeBinance) -> None:
    rules = exchange_info(fake_binance)

    # Left out: ETHBTC (not USDT), BCCUSDT (status BREAK), NOSPOTUSDT (spot not allowed),
    # NONOTIONALUSDT and NOLOTUSDT (a filter is missing).
    assert set(rules) == {"BTCUSDT", "ETHUSDT", "SOLUSDT", "JUPUSDT", "PEPEUSDT"}


def test_exchange_info_asks_binance_for_trading_spot_pairs_only(
    fake_binance: FakeBinance,
) -> None:
    exchange_info(fake_binance)

    [request] = fake_binance.requests_to(EXCHANGE_INFO)
    assert request.query == {
        "permissions": "SPOT",
        "symbolStatus": "TRADING",
        "showPermissionSets": "false",
    }


def test_rules_carry_symbol_and_assets(fake_binance: FakeBinance) -> None:
    btc = exchange_info(fake_binance)["BTCUSDT"]

    assert btc.symbol == "BTCUSDT"
    assert btc.base_asset == "BTC"
    assert btc.quote_asset == "USDT"


def test_min_notional_comes_from_the_notional_filter(fake_binance: FakeBinance) -> None:
    rules = exchange_info(fake_binance)

    assert rules["BTCUSDT"].min_notional_usdt == Decimal("5")
    assert rules["JUPUSDT"].min_notional_usdt == Decimal("5")
    assert rules["PEPEUSDT"].min_notional_usdt == Decimal("1")
    assert rules["BTCUSDT"].apply_min_to_market is True


def test_step_size_and_min_qty_come_from_the_lot_size_filter(fake_binance: FakeBinance) -> None:
    rules = exchange_info(fake_binance)

    assert rules["BTCUSDT"].step_size == Decimal("0.00001")
    assert rules["SOLUSDT"].step_size == Decimal("0.001")
    assert rules["JUPUSDT"].step_size == Decimal("0.1")
    assert rules["PEPEUSDT"].step_size == Decimal("1")
    assert rules["BTCUSDT"].min_qty == Decimal("0.00001")
    assert rules["BTCUSDT"].max_qty == Decimal("9000")


def test_rule_numbers_are_decimals_never_floats(fake_binance: FakeBinance) -> None:
    for rule in exchange_info(fake_binance).values():
        for f in fields(rule):
            value = getattr(rule, f.name)
            assert not isinstance(value, float), f"{rule.symbol}.{f.name} is a float"
        assert isinstance(rule.min_notional_usdt, Decimal)
        assert isinstance(rule.step_size, Decimal)


def test_pairs_missing_a_filter_are_skipped_with_a_warning(
    fake_binance: FakeBinance, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger=LOGGER)

    exchange_info(fake_binance)

    text = " | ".join(
        r.getMessage() for r in market_records(caplog) if r.levelno >= logging.WARNING
    )
    assert "NONOTIONALUSDT" in text
    assert "NOTIONAL" in text
    assert "NOLOTUSDT" in text
    assert "LOT_SIZE" in text


def test_a_pair_with_a_non_text_number_is_skipped(fake_binance: FakeBinance) -> None:
    """Binance sends numbers as text; a JSON float would have lost precision already."""
    info = load_fixture("binance/exchange_info.json")
    for symbol in info["symbols"]:
        if symbol["symbol"] == "SOLUSDT":
            for f in symbol["filters"]:
                if f["filterType"] == "NOTIONAL":
                    f["minNotional"] = 5.0
    fake_binance.reply(EXCHANGE_INFO, info)

    rules = run_with(settings_for(fake_binance), lambda m: m.exchange_info())

    assert "SOLUSDT" not in rules
    assert "BTCUSDT" in rules


def test_no_usable_pairs_at_all_is_an_error(fake_binance: FakeBinance) -> None:
    """An empty result means the format changed; never report "Binance lists nothing"."""
    info = load_fixture("binance/exchange_info.json")
    info["symbols"] = [s for s in info["symbols"] if s["quoteAsset"] != "USDT"]
    fake_binance.reply(EXCHANGE_INFO, info)

    with pytest.raises(BinanceDataError, match="no trading spot USDT pairs"):
        run_with(settings_for(fake_binance), lambda m: m.exchange_info())


# --- best bid / ask --------------------------------------------------------------------


def test_book_ticker_for_one_symbol(fake_binance: FakeBinance) -> None:
    fake_binance.reply(BOOK_TICKER, fixture="binance/book_ticker_btcusdt.json")

    quote = run_with(settings_for(fake_binance), lambda m: m.book_ticker("BTCUSDT"))

    assert quote == Quote(
        symbol="BTCUSDT",
        bid_price_usdt=Decimal("59278.02"),
        bid_qty=Decimal("1.24426"),
        ask_price_usdt=Decimal("59278.03"),
        ask_qty=Decimal("1.71163"),
    )
    [request] = fake_binance.requests_to(BOOK_TICKER)
    assert request.query == {"symbol": "BTCUSDT"}


def test_book_tickers_for_several_symbols_in_one_call(fake_binance: FakeBinance) -> None:
    fake_binance.reply(BOOK_TICKER, fixture="binance/book_ticker_multi.json")

    quotes = run_with(settings_for(fake_binance), lambda m: m.book_tickers(["BTCUSDT", "ETHUSDT"]))

    assert set(quotes) == {"BTCUSDT", "ETHUSDT"}
    assert quotes["ETHUSDT"].bid_price_usdt == Decimal("1650.47")
    assert quotes["ETHUSDT"].ask_price_usdt == Decimal("1650.48")
    [request] = fake_binance.requests_to(BOOK_TICKER)
    assert request.query == {"symbols": '["BTCUSDT","ETHUSDT"]'}


def test_quote_numbers_are_decimals(fake_binance: FakeBinance) -> None:
    fake_binance.reply(BOOK_TICKER, fixture="binance/book_ticker_btcusdt.json")

    quote = run_with(settings_for(fake_binance), lambda m: m.book_ticker("BTCUSDT"))

    for f in fields(quote):
        assert not isinstance(getattr(quote, f.name), float)


def test_empty_symbol_list_is_rejected_without_a_request(fake_binance: FakeBinance) -> None:
    with pytest.raises(ValueError):
        run_with(settings_for(fake_binance), lambda m: m.book_tickers([]))

    assert fake_binance.requests == []


def test_unknown_symbol_raises_with_binance_code_and_is_not_retried(
    fake_binance: FakeBinance,
) -> None:
    fake_binance.reply(BOOK_TICKER, fixture="binance/error_invalid_symbol.json", status=400)

    with pytest.raises(BinanceRequestError) as caught:
        run_with(settings_for(fake_binance), lambda m: m.book_ticker("NOPEUSDT"))

    assert caught.value.status == 400
    assert caught.value.code == -1121
    assert "Invalid symbol." in str(caught.value)
    assert len(fake_binance.requests) == 1


@pytest.mark.parametrize(
    ("bid", "ask"),
    [("0.00000000", "100.00000000"), ("100.00000000", "0.00000000"), ("-1", "100")],
)
def test_zero_or_negative_prices_are_rejected(
    fake_binance: FakeBinance, bid: str, ask: str
) -> None:
    """A paper fill at a price of 0 would be nonsense; refuse the quote instead."""
    body = {"symbol": "BTCUSDT", "bidPrice": bid, "bidQty": "1", "askPrice": ask, "askQty": "1"}
    fake_binance.reply(BOOK_TICKER, body)

    with pytest.raises(BinanceDataError, match="BTCUSDT"):
        run_with(settings_for(fake_binance), lambda m: m.book_ticker("BTCUSDT"))


def test_crossed_book_is_rejected(fake_binance: FakeBinance) -> None:
    body = {"symbol": "BTCUSDT", "bidPrice": "101", "bidQty": "1", "askPrice": "100", "askQty": "1"}
    fake_binance.reply(BOOK_TICKER, body)

    with pytest.raises(BinanceDataError, match="BTCUSDT"):
        run_with(settings_for(fake_binance), lambda m: m.book_ticker("BTCUSDT"))


def test_a_requested_symbol_missing_from_the_reply_is_an_error(fake_binance: FakeBinance) -> None:
    [btc, _eth] = load_fixture("binance/book_ticker_multi.json")
    fake_binance.reply(BOOK_TICKER, [btc])

    with pytest.raises(BinanceDataError, match="ETHUSDT"):
        run_with(settings_for(fake_binance), lambda m: m.book_tickers(["BTCUSDT", "ETHUSDT"]))


# --- 24h tickers -----------------------------------------------------------------------


def test_tickers_24h_for_chosen_symbols(fake_binance: FakeBinance) -> None:
    fake_binance.reply(TICKER_24H, fixture="binance/ticker_24h.json")

    tickers = run_with(settings_for(fake_binance), lambda m: m.tickers_24h(["BTCUSDT", "ETHUSDT"]))

    assert set(tickers) == {"BTCUSDT", "ETHUSDT"}
    btc = tickers["BTCUSDT"]
    assert btc == Ticker24h(
        symbol="BTCUSDT",
        last_price_usdt=Decimal("59278.03"),
        open_price_usdt=Decimal("61651.04"),
        high_price_usdt=Decimal("61700.07"),
        low_price_usdt=Decimal("58792.37"),
        price_change_pct=Decimal("-3.849"),
        base_volume=Decimal("16496.99899"),
        quote_volume_usdt=Decimal("988524251.8002692"),
        open_at=datetime(2026, 11, 27, 12, 11, 9, 7000, tzinfo=UTC),
        close_at=datetime(2026, 11, 28, 12, 11, 9, 7000, tzinfo=UTC),
    )
    [request] = fake_binance.requests_to(TICKER_24H)
    assert request.query == {"symbols": '["BTCUSDT","ETHUSDT"]'}


def test_tickers_24h_for_all_pairs_keeps_usdt_pairs_only(fake_binance: FakeBinance) -> None:
    rows = load_fixture("binance/ticker_24h.json")
    eth_btc = copy.deepcopy(rows[1])
    eth_btc["symbol"] = "ETHBTC"
    fake_binance.reply(TICKER_24H, [*rows, eth_btc])

    tickers = run_with(settings_for(fake_binance), lambda m: m.tickers_24h())

    assert set(tickers) == {"BTCUSDT", "ETHUSDT"}
    [request] = fake_binance.requests_to(TICKER_24H)
    assert request.query == {}


def test_ticker_numbers_are_decimals(fake_binance: FakeBinance) -> None:
    fake_binance.reply(TICKER_24H, fixture="binance/ticker_24h.json")

    tickers = run_with(settings_for(fake_binance), lambda m: m.tickers_24h(["BTCUSDT", "ETHUSDT"]))

    for ticker in tickers.values():
        for f in fields(ticker):
            assert not isinstance(getattr(ticker, f.name), float)


# --- where requests go -----------------------------------------------------------------


def test_requests_go_to_the_configured_base_url_without_an_api_key(
    fake_binance: FakeBinance,
) -> None:
    fake_binance.reply(BOOK_TICKER, fixture="binance/book_ticker_btcusdt.json")

    run_with(settings_for(fake_binance), lambda m: m.book_ticker("BTCUSDT"))

    [request] = fake_binance.requests
    assert request.path == BOOK_TICKER
    assert "x-mbx-apikey" not in request.headers


# --- rate limits: weight budget --------------------------------------------------------


def test_waits_for_the_next_minute_when_a_call_would_exceed_the_budget(
    fake_binance: FakeBinance,
) -> None:
    clock = FakeTime(T0)  # 10:00:30
    fake_binance.reply(
        BOOK_TICKER, fixture="binance/book_ticker_btcusdt.json", headers={WEIGHT_HEADER: "95"}
    )
    fake_binance.reply(EXCHANGE_INFO, fixture="binance/exchange_info.json")

    async def two_calls(market: BinanceMarket) -> None:
        await market.book_ticker("BTCUSDT")
        await market.exchange_info()  # weight 20: 95 + 20 > 100

    run_with(settings_for(fake_binance, weight_budget_per_minute=100), two_calls, clock)

    # Until 10:01:00, plus a second of margin for clock differences.
    assert clock.sleeps == [pytest.approx(31.0)]
    assert len(fake_binance.requests) == 2


def test_no_wait_while_within_the_budget(fake_binance: FakeBinance) -> None:
    clock = FakeTime(T0)
    fake_binance.reply(
        BOOK_TICKER, fixture="binance/book_ticker_btcusdt.json", headers={WEIGHT_HEADER: "50"}
    )
    fake_binance.reply(EXCHANGE_INFO, fixture="binance/exchange_info.json")

    async def two_calls(market: BinanceMarket) -> None:
        await market.book_ticker("BTCUSDT")
        await market.exchange_info()  # 50 + 20 <= 100

    run_with(settings_for(fake_binance, weight_budget_per_minute=100), two_calls, clock)

    assert clock.sleeps == []


def test_weight_used_in_an_earlier_minute_does_not_count(fake_binance: FakeBinance) -> None:
    clock = FakeTime(T0)
    fake_binance.reply(
        BOOK_TICKER, fixture="binance/book_ticker_btcusdt.json", headers={WEIGHT_HEADER: "95"}
    )
    fake_binance.reply(EXCHANGE_INFO, fixture="binance/exchange_info.json")

    async def two_calls(market: BinanceMarket) -> None:
        await market.book_ticker("BTCUSDT")
        clock.advance(40)  # now 10:01:10, a new weight window
        await market.exchange_info()

    run_with(settings_for(fake_binance, weight_budget_per_minute=100), two_calls, clock)

    assert clock.sleeps == []


def test_without_a_weight_header_the_call_weights_are_added_up(fake_binance: FakeBinance) -> None:
    clock = FakeTime(T0)
    for _ in range(6):
        fake_binance.reply(EXCHANGE_INFO, fixture="binance/exchange_info.json")

    async def six_calls(market: BinanceMarket) -> None:
        for _ in range(6):
            await market.exchange_info()  # 20 each: the sixth would make 120 > 100

    run_with(settings_for(fake_binance, weight_budget_per_minute=100), six_calls, clock)

    assert clock.sleeps == [pytest.approx(31.0)]


# --- rate limits: 429 and 418 ----------------------------------------------------------


def test_429_waits_retry_after_then_retries_once(
    fake_binance: FakeBinance, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger=LOGGER)
    clock = FakeTime()
    fake_binance.reply(
        BOOK_TICKER,
        {"code": -1003, "msg": "Too many requests."},
        status=429,
        headers={"Retry-After": "7"},
    )
    fake_binance.reply(BOOK_TICKER, fixture="binance/book_ticker_btcusdt.json")

    quote = run_with(settings_for(fake_binance), lambda m: m.book_ticker("BTCUSDT"), clock)

    assert quote.symbol == "BTCUSDT"
    assert clock.sleeps == [7.0]
    assert len(fake_binance.requests) == 2
    warnings = [r for r in market_records(caplog) if r.levelno == logging.WARNING]
    assert any("429" in r.getMessage() for r in warnings)


def test_a_second_429_raises_and_later_calls_fail_fast(fake_binance: FakeBinance) -> None:
    clock = FakeTime()
    for _ in range(2):
        fake_binance.reply(
            BOOK_TICKER,
            {"code": -1003, "msg": "Too many requests."},
            status=429,
            headers={"Retry-After": "7"},
        )

    async def calls(market: BinanceMarket) -> None:
        with pytest.raises(BinanceRateLimitError) as caught:
            await market.book_ticker("BTCUSDT")
        assert caught.value.status == 429
        with pytest.raises(BinanceRateLimitError):
            await market.book_ticker("BTCUSDT")  # still inside Retry-After: no request

    run_with(settings_for(fake_binance), calls, clock)

    assert len(fake_binance.requests) == 2


def test_429_with_a_long_retry_after_is_not_waited_out(fake_binance: FakeBinance) -> None:
    clock = FakeTime()
    fake_binance.reply(
        BOOK_TICKER,
        {"code": -1003, "msg": "Too many requests."},
        status=429,
        headers={"Retry-After": "600"},
    )

    with pytest.raises(BinanceRateLimitError):
        run_with(settings_for(fake_binance), lambda m: m.book_ticker("BTCUSDT"), clock)

    assert clock.sleeps == []
    assert len(fake_binance.requests) == 1


def test_418_ban_raises_and_blocks_calls_until_it_ends(fake_binance: FakeBinance) -> None:
    clock = FakeTime()
    fake_binance.reply(
        BOOK_TICKER,
        {"code": -1003, "msg": "Way too many requests; IP banned."},
        status=418,
        headers={"Retry-After": "120"},
    )
    fake_binance.reply(BOOK_TICKER, fixture="binance/book_ticker_btcusdt.json")

    async def calls(market: BinanceMarket) -> None:
        with pytest.raises(BinanceBannedError) as caught:
            await market.book_ticker("BTCUSDT")
        assert caught.value.status == 418
        assert caught.value.until == T0 + timedelta(seconds=120)
        clock.advance(60)
        with pytest.raises(BinanceBannedError):
            await market.book_ticker("BTCUSDT")  # still banned: no request
        assert len(fake_binance.requests) == 1
        clock.advance(61)
        await market.book_ticker("BTCUSDT")  # ban over

    run_with(settings_for(fake_binance), calls, clock)

    assert clock.sleeps == []
    assert len(fake_binance.requests) == 2


def test_a_ban_is_a_rate_limit_error() -> None:
    assert issubclass(BinanceBannedError, BinanceRateLimitError)
    assert issubclass(BinanceRateLimitError, BinanceError)


# --- server and network errors: fail at once, no retry ---------------------------------


@pytest.mark.parametrize("status", [500, 502, 503, 504])
def test_server_errors_fail_at_once_without_retry(fake_binance: FakeBinance, status: int) -> None:
    clock = FakeTime()
    fake_binance.reply(
        BOOK_TICKER, {"code": -1000, "msg": "An unknown error occurred."}, status=status
    )

    with pytest.raises(BinanceUnavailableError) as caught:
        run_with(settings_for(fake_binance), lambda m: m.book_ticker("BTCUSDT"), clock)

    assert caught.value.status == status
    assert len(fake_binance.requests) == 1
    assert clock.sleeps == []


def test_server_error_page_is_kept_out_of_the_error_and_the_log(
    fake_binance: FakeBinance, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    marker = "BODY-MARKER-7f3a"
    page = "<!DOCTYPE HTML><html><body>" + (marker + " ") * 500 + "</body></html>"
    fake_binance.reply(BOOK_TICKER, raw=page, status=502)

    with pytest.raises(BinanceUnavailableError) as caught:
        run_with(settings_for(fake_binance), lambda m: m.book_ticker("BTCUSDT"))

    assert marker not in str(caught.value)
    assert caught.value.__cause__ is None
    assert caught.value.__suppress_context__ is True
    assert marker not in caplog.text


def test_timeout_fails_at_once_without_retry(fake_binance: FakeBinance) -> None:
    fake_binance.reply(BOOK_TICKER, fixture="binance/book_ticker_btcusdt.json", delay_seconds=2)

    with pytest.raises(BinanceUnavailableError, match="timed out"):
        run_with(
            settings_for(fake_binance, timeout_seconds=0.3), lambda m: m.book_ticker("BTCUSDT")
        )

    assert len(fake_binance.requests) == 1


def test_connection_refused_fails_with_a_clear_error(closed_port_url: str) -> None:
    settings = BinanceSettings(base_url=closed_port_url)

    with pytest.raises(BinanceUnavailableError) as caught:
        run_with(settings, lambda m: m.book_ticker("BTCUSDT"))

    assert caught.value.status is None
    assert caught.value.__cause__ is None


# --- logging: one short line per call, never the body ----------------------------------


def test_each_call_logs_one_line_with_status_time_and_weight(
    fake_binance: FakeBinance, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger=LOGGER)
    fake_binance.reply(
        BOOK_TICKER, fixture="binance/book_ticker_multi.json", headers={WEIGHT_HEADER: "24"}
    )

    run_with(settings_for(fake_binance), lambda m: m.book_tickers(["BTCUSDT", "ETHUSDT"]))

    [record] = [r for r in market_records(caplog) if r.levelno == logging.INFO]
    message = record.getMessage()
    assert "ticker/bookTicker" in message
    assert "HTTP 200" in message
    assert " ms" in message
    assert "2 items" in message
    assert "weight 24" in message


def test_a_failed_call_logs_a_warning_with_status_and_binance_code(
    fake_binance: FakeBinance, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger=LOGGER)
    fake_binance.reply(BOOK_TICKER, fixture="binance/error_invalid_symbol.json", status=400)

    with pytest.raises(BinanceRequestError):
        run_with(settings_for(fake_binance), lambda m: m.book_ticker("NOPEUSDT"))

    [record] = [r for r in market_records(caplog) if r.levelno >= logging.WARNING]
    message = record.getMessage()
    assert "HTTP 400" in message
    assert "-1121" in message
    assert " ms" in message


def test_response_bodies_are_never_logged_even_at_debug(
    fake_binance: FakeBinance, caplog: pytest.LogCaptureFixture
) -> None:
    """ccxt's own debug log prints whole bodies (and, once a key is used, request headers)."""
    caplog.set_level(logging.DEBUG)
    info = load_fixture("binance/exchange_info.json")
    info["timezone"] = "BODY-MARKER-91c2"
    fake_binance.reply(EXCHANGE_INFO, info)

    run_with(settings_for(fake_binance), lambda m: m.exchange_info())

    assert "BODY-MARKER-91c2" not in caplog.text
    assert "minNotional" not in caplog.text


# --- coin list with networks and contracts (signed) ------------------------------------

COIN_LIST = "/sapi/v1/capital/config/getall"
API_KEY = "test-key-7f3a19"
API_SECRET = "test-secret-c0ffee42"
JUP_SOLANA = "JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN"


def coin_networks_from(
    fake: FakeBinance,
    body: Any = None,
    *,
    api_key: str | None = API_KEY,
    api_secret: str | None = API_SECRET,
    **reply: Any,
) -> dict[str, CoinInfo]:
    if body is None and not reply:
        reply = {"fixture": "binance/capital_config_getall.json"}
    fake.reply(COIN_LIST, body, **reply)
    clock = FakeTime()

    async def main() -> dict[str, CoinInfo]:
        async with BinanceMarket(
            settings_for(fake),
            api_key=SecretStr(api_key) if api_key is not None else None,
            api_secret=SecretStr(api_secret) if api_secret is not None else None,
            now=clock.now,
            sleep=clock.sleep,
        ) as market:
            return await market.coin_networks()

    return asyncio.run(main())


def test_coin_networks_lists_each_coin_with_its_name_and_networks(
    fake_binance: FakeBinance,
) -> None:
    coins = coin_networks_from(fake_binance)

    assert set(coins) == {"BTC", "ETH", "SOL", "JUP", "PEPE", "BNB", "ICP"}
    jup = coins["JUP"]
    assert jup == CoinInfo(coin="JUP", name="Jupiter", networks=(CoinNetwork("SOL", JUP_SOLANA),))
    assert [n.network for n in coins["BTC"].networks] == [
        "BSC",
        "BTC",
        "SEGWITBTC",
        "ETH",
        "LIGHTNING",
    ]


def test_a_native_network_has_an_empty_contract(fake_binance: FakeBinance) -> None:
    coins = coin_networks_from(fake_binance)

    assert CoinNetwork("ICP", "") in coins["ICP"].networks
    assert CoinNetwork("BSC", "") in coins["BNB"].networks


@pytest.mark.parametrize("value", [None, "MISSING"])
def test_a_missing_or_null_contract_counts_as_empty(fake_binance: FakeBinance, value: Any) -> None:
    network: dict[str, Any] = {"network": "SOL", "coin": "JUP"}
    if value is None:
        network["contractAddress"] = None
    body = [{"coin": "JUP", "name": "Jupiter", "networkList": [network]}]

    coins = coin_networks_from(fake_binance, body)

    assert coins["JUP"].networks == (CoinNetwork("SOL", ""),)


def test_the_request_is_signed_with_the_key_and_secret(fake_binance: FakeBinance) -> None:
    coin_networks_from(fake_binance)

    [request] = fake_binance.requests_to(COIN_LIST)
    assert request.headers["x-mbx-apikey"] == API_KEY
    assert "timestamp" in request.query
    message, _, signature = request.raw_query.rpartition("&signature=")
    expected = hmac.new(API_SECRET.encode(), message.encode(), hashlib.sha256).hexdigest()
    assert signature == expected


@pytest.mark.parametrize(
    ("api_key", "api_secret"), [(None, None), (API_KEY, None), (None, API_SECRET)]
)
def test_without_key_and_secret_nothing_is_sent(
    fake_binance: FakeBinance, api_key: str | None, api_secret: str | None
) -> None:
    with pytest.raises(BinanceKeyMissingError) as excinfo:
        coin_networks_from(fake_binance, api_key=api_key, api_secret=api_secret)

    assert "BINANCE_API_KEY" in str(excinfo.value)
    assert "BINANCE_API_SECRET" in str(excinfo.value)
    assert fake_binance.requests == []


def test_a_rejected_key_gives_a_clear_error(fake_binance: FakeBinance) -> None:
    with pytest.raises(BinanceRequestError) as excinfo:
        coin_networks_from(
            fake_binance,
            {"code": -2015, "msg": "Invalid API-key, IP, or permissions for action."},
            status=401,
        )

    assert excinfo.value.status == 401
    assert excinfo.value.code == -2015
    message = str(excinfo.value)
    assert "HTTP 401" in message
    assert "BINANCE_API_KEY" in message
    assert len(fake_binance.requests_to(COIN_LIST)) == 1


def test_a_clock_out_of_step_with_binance_gives_a_clear_error(fake_binance: FakeBinance) -> None:
    with pytest.raises(BinanceRequestError) as excinfo:
        coin_networks_from(
            fake_binance,
            {"code": -1021, "msg": "Timestamp for this request is outside of the recvWindow."},
            status=400,
        )

    assert excinfo.value.code == -1021
    assert "clock" in str(excinfo.value)


def test_server_errors_on_the_coin_list_fail_at_once(fake_binance: FakeBinance) -> None:
    with pytest.raises(BinanceUnavailableError):
        coin_networks_from(fake_binance, {"code": -1001, "msg": "Internal error."}, status=503)

    assert len(fake_binance.requests_to(COIN_LIST)) == 1


def test_the_coin_list_call_logs_one_line_with_its_weight(
    fake_binance: FakeBinance, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger=LOGGER)

    coin_networks_from(fake_binance)

    [record] = [r for r in caplog.records if r.name == LOGGER]
    message = record.getMessage()
    assert "capital/config/getall" in message
    assert "HTTP 200" in message
    assert "7 items" in message
    assert "weight ~10/min" in message


@pytest.mark.parametrize("status", [200, 401])
def test_key_secret_and_body_never_reach_the_logs_even_at_debug(
    fake_binance: FakeBinance, caplog: pytest.LogCaptureFixture, status: int
) -> None:
    """The reply also holds the account's balances, so it must stay out of the logs too."""
    caplog.set_level(logging.DEBUG)
    body = load_fixture("binance/capital_config_getall.json")
    body[0]["free"] = "BALANCE-MARKER-5d1e"
    if status != 200:
        body = {"code": -2015, "msg": "Invalid API-key, IP, or permissions for action."}

    with contextlib.suppress(BinanceError):
        coin_networks_from(fake_binance, body, status=status)

    assert API_KEY not in caplog.text
    assert API_SECRET not in caplog.text
    assert "BALANCE-MARKER-5d1e" not in caplog.text
    assert "networkList" not in caplog.text


def test_public_calls_never_send_the_key(fake_binance: FakeBinance) -> None:
    fake_binance.reply(BOOK_TICKER, fixture="binance/book_ticker_btcusdt.json")
    clock = FakeTime()

    async def main() -> None:
        async with BinanceMarket(
            settings_for(fake_binance),
            api_key=SecretStr(API_KEY),
            api_secret=SecretStr(API_SECRET),
            now=clock.now,
            sleep=clock.sleep,
        ) as market:
            await market.book_ticker("BTCUSDT")

    asyncio.run(main())

    [request] = fake_binance.requests
    assert "x-mbx-apikey" not in request.headers
    assert "signature" not in request.query


def test_unusable_coin_entries_are_skipped_with_a_warning(
    fake_binance: FakeBinance, caplog: pytest.LogCaptureFixture
) -> None:
    body = [
        {"coin": "JUP", "name": "Jupiter", "networkList": [{"network": "SOL"}]},
        {"name": "No coin field", "networkList": []},
        {"coin": "NOLIST", "name": "No network list"},
        "not an object",
        {
            "coin": "HALF",
            "name": "One good network",
            "networkList": [{"contractAddress": "0xabc"}, {"network": "ETH"}],
        },
    ]

    coins = coin_networks_from(fake_binance, body)

    assert set(coins) == {"JUP", "HALF"}
    assert coins["HALF"].networks == (CoinNetwork("ETH", ""),)
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("NOLIST" in w for w in warnings)
    assert len(warnings) >= 3


@pytest.mark.parametrize("body", [[], {"code": 0}])
def test_an_empty_or_odd_coin_list_is_an_error(fake_binance: FakeBinance, body: Any) -> None:
    """Never let a format change look like "no coin has a contract any more"."""
    with pytest.raises(BinanceDataError):
        coin_networks_from(fake_binance, body)
