"""Binance market data: each pair's trading rules, best bid/ask, 24h tickers and the coin list.

The coin list (each coin's networks and contract addresses) is a signed call and needs an API key;
read-only is enough. Everything else is public.

Built on ccxt's async Binance client so later work (signed account calls, live orders) shares the
same connection, throttling and request signing. Only Binance's raw endpoints are called here:
ccxt's unified methods turn prices into ``float``, while Binance sends every number as text,
which goes straight into ``Decimal``.

Rate limits (Binance counts "request weight" per IP per minute and bans IPs that keep going over):

- ccxt's own throttle spaces calls out.
- Binance reports the weight used this minute in a response header; before each call, if that
  plus the call's weight would pass ``weight_budget_per_minute``, we wait for the next minute.
- HTTP 429 (slow down): wait ``Retry-After`` and try once more if that's short, otherwise stop
  calling until it has passed.
- HTTP 418 (IP banned): stop calling until the ban ends. Calls in the meantime fail at once.
- HTTP 5xx, timeouts and network errors fail at once, without a retry: the job's next run is the
  retry. Other 4xx (e.g. an unknown symbol) are bugs or bad input and fail too.

Logging: one line per call (endpoint, HTTP status, time taken including ccxt's spacing between
calls, item count, weight used).
Response bodies are never logged (the coin list also holds the account's balances), and errors
raised here never chain ccxt's exception, whose message holds the whole body. The API key and
secret are never logged. ccxt's own debug log (bodies, plus request headers once an API key
is set) is capped at INFO.
"""

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from types import TracebackType
from typing import Any, Self

import ccxt
import ccxt.async_support as ccxt_async
from pydantic import SecretStr

from ledgermind.config import BinanceSettings

logger = logging.getLogger(__name__)

# ccxt logs whole response bodies at DEBUG, and request headers (with the API key) once one is set.
logging.getLogger("ccxt").setLevel(logging.INFO)

QUOTE_ASSET = "USDT"
API_PATH = "/api/v3"
SAPI_PATH = "/sapi/v1"
WEIGHT_HEADER = "x-mbx-used-weight-1m"
RETRY_AFTER_HEADER = "retry-after"

# Wait out a 429 only if Binance asks for at most this long; otherwise give up for now.
MAX_RETRY_AFTER_WAIT_SECONDS = 60.0
# When Binance leaves out Retry-After.
DEFAULT_RATE_LIMIT_SECONDS = 60.0
DEFAULT_BAN_SECONDS = 300.0
# Extra wait past the minute boundary, for clock differences with Binance.
WEIGHT_WINDOW_MARGIN_SECONDS = 1.0
MAX_ERROR_DETAIL_CHARS = 200

# Request weights from Binance's docs, checked 2026-11-28 against the used-weight header.
EXCHANGE_INFO_WEIGHT = 20
BOOK_TICKER_ONE_WEIGHT = 2
BOOK_TICKER_MANY_WEIGHT = 4
# A /sapi call, counted against the same budget to stay on the safe side.
COIN_LIST_WEIGHT = 10

# Binance codes for a key that's wrong, unknown or not allowed, and for a clock that's off.
_KEY_ERROR_CODES = frozenset({-2014, -2015, -1022})
_TIMESTAMP_ERROR_CODE = -1021
KEY_HINT = "check BINANCE_API_KEY and BINANCE_API_SECRET in .env"
CLOCK_HINT = "this machine's clock is out of step with Binance; check that it syncs (timedatectl)"

Clock = Callable[[], datetime]
Sleep = Callable[[float], Awaitable[None]]


def ticker_24h_weight(symbol_count: int | None) -> int:
    """Weight of ``ticker/24hr`` for that many symbols (``None``: all pairs)."""
    if symbol_count is None or symbol_count > 100:
        return 80
    if symbol_count > 20:
        return 40
    return 2


# --- results ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SymbolRules:
    """What an order on one spot pair must respect.

    Round a quantity down to a multiple of ``step_size`` with ``(qty // step_size) * step_size``.
    """

    symbol: str
    base_asset: str
    quote_asset: str
    # Smallest order value (qty x price), from the NOTIONAL filter.
    min_notional_usdt: Decimal
    # Whether that minimum also applies to market orders (Binance: yes for USDT pairs).
    apply_min_to_market: bool
    # From the LOT_SIZE filter.
    step_size: Decimal
    min_qty: Decimal
    max_qty: Decimal


@dataclass(frozen=True)
class Quote:
    """Best bid and ask on the order book right now."""

    symbol: str
    bid_price_usdt: Decimal
    bid_qty: Decimal
    ask_price_usdt: Decimal
    ask_qty: Decimal


@dataclass(frozen=True)
class Ticker24h:
    """A pair's rolling last-24-hours statistics."""

    symbol: str
    last_price_usdt: Decimal
    open_price_usdt: Decimal
    high_price_usdt: Decimal
    low_price_usdt: Decimal
    price_change_pct: Decimal
    base_volume: Decimal
    quote_volume_usdt: Decimal
    open_at: datetime
    close_at: datetime


@dataclass(frozen=True)
class CoinNetwork:
    """One network a coin can be deposited on, with the coin's contract there."""

    network: str  # Binance's name, e.g. BSC, ETH, SOL
    contract_address: str  # as Binance sends it; empty for a native coin on its own chain


@dataclass(frozen=True)
class CoinInfo:
    """A coin on Binance and the networks it lives on."""

    coin: str  # e.g. JUP (the base asset of JUPUSDT)
    name: str  # e.g. Jupiter
    networks: tuple[CoinNetwork, ...]


# --- errors ----------------------------------------------------------------------------


class BinanceError(Exception):
    """A Binance call failed. The message is short and meant for people (logs, ``job_runs``)."""

    def __init__(self, message: str, *, status: int | None = None, code: int | None = None):
        super().__init__(message)
        self.status = status  # HTTP status, or None when no response came back
        self.code = code  # Binance's own error code, e.g. -1121 for an unknown symbol


class BinanceRequestError(BinanceError):
    """Binance refused the request (4xx), e.g. an unknown symbol. Retrying won't help."""


class BinanceUnavailableError(BinanceError):
    """Binance had a server error (5xx), timed out or couldn't be reached. Not retried."""


class BinanceRateLimitError(BinanceError):
    """Binance asked us to slow down (429). No calls are sent before ``until``."""

    def __init__(self, message: str, *, status: int, until: datetime, code: int | None = None):
        super().__init__(message, status=status, code=code)
        self.until = until


class BinanceBannedError(BinanceRateLimitError):
    """Binance banned this IP for a while (418) after rate limits were ignored."""


class BinanceDataError(BinanceError):
    """Binance answered, but the data can't be used safely (e.g. a zero or crossed price)."""


class BinanceKeyMissingError(BinanceError):
    """A signed call was asked for, but no API key and secret were given. Nothing was sent."""


# --- the client ------------------------------------------------------------------------


@dataclass(frozen=True)
class _RawResponse:
    status: int
    headers: Mapping[str, str]  # names in lower case
    error_body: str | None  # only kept for errors (status >= 400), never logged


class _Binance(ccxt_async.binance):
    """ccxt's Binance client that also keeps the status and headers of the last response."""

    last_raw: _RawResponse | None = None

    def on_rest_response(
        self,
        code: int,
        reason: str,
        url: str,
        method: str,
        response_headers: Mapping[str, str],
        response_body: str,
        request_headers: Mapping[str, str],
        request_body: Any,
    ) -> Any:
        headers = {str(name).lower(): str(value) for name, value in response_headers.items()}
        error_body = response_body if code >= 400 else None
        self.last_raw = _RawResponse(code, headers, error_body)
        return super().on_rest_response(
            code,
            reason,
            url,
            method,
            response_headers,
            response_body,
            request_headers,
            request_body,
        )


def _utc_now() -> datetime:
    return datetime.now(UTC)


class BinanceMarket:
    """Async client for Binance's public spot market data. Use as ``async with``.

    Calls are made one at a time, so the weight count stays exact when jobs overlap.
    """

    def __init__(
        self,
        settings: BinanceSettings,
        *,
        api_key: SecretStr | None = None,
        api_secret: SecretStr | None = None,
        now: Clock = _utc_now,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        self._settings = settings
        self._now = now
        self._sleep = sleep
        options: dict[str, Any] = {
            "enableRateLimit": True,
            "timeout": round(settings.timeout_seconds * 1000),
        }
        self._has_key = api_key is not None and api_secret is not None
        if api_key is not None and api_secret is not None:
            # Only signed calls send them; public endpoints go out without the key.
            options["apiKey"] = api_key.get_secret_value()
            options["secret"] = api_secret.get_secret_value()
        self._exchange = _Binance(options)
        self._exchange.urls["api"]["public"] = settings.base_url + API_PATH
        self._exchange.urls["api"]["sapi"] = settings.base_url + SAPI_PATH
        self._lock = asyncio.Lock()
        self._used_weight = 0
        self._weight_window: datetime | None = None
        self._weight_is_estimate = False
        self._blocked_until: datetime | None = None
        self._blocked_by_ban = False

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.close()

    async def close(self) -> None:
        """Close the HTTP connection pool."""
        await self._exchange.close()

    # --- endpoints ---------------------------------------------------------------------

    async def exchange_info(self) -> dict[str, SymbolRules]:
        """Rules for every spot USDT pair that is trading now, by symbol.

        A pair without a usable ``NOTIONAL`` or ``LOT_SIZE`` filter is left out with a warning,
        since an order on it can't be sized safely. No usable pair at all is an error.
        """
        params = {"permissions": "SPOT", "symbolStatus": "TRADING", "showPermissionSets": "false"}
        data = await self._call(
            "exchangeInfo", self._exchange.public_get_exchangeinfo, params, EXCHANGE_INFO_WEIGHT
        )
        entries = data.get("symbols") if isinstance(data, dict) else None
        if not isinstance(entries, list):
            raise BinanceDataError("Binance exchangeInfo: no symbol list in the reply", status=200)
        rules: dict[str, SymbolRules] = {}
        for entry in entries:
            if not _is_trading_spot_usdt(entry):
                continue
            try:
                rule = _parse_rules(entry)
            except _UnusableError as exc:
                logger.warning("Binance exchangeInfo: skipped %s: %s", entry.get("symbol"), exc)
                continue
            rules[rule.symbol] = rule
        if not rules:
            raise BinanceDataError(
                "Binance exchangeInfo: no trading spot USDT pairs in the reply "
                "(has the format changed?)",
                status=200,
            )
        return rules

    async def book_tickers(self, symbols: Iterable[str]) -> dict[str, Quote]:
        """Best bid/ask for each symbol, in one call. Raises if any quote is unusable."""
        wanted = _symbol_list(symbols)
        if len(wanted) == 1:
            params = {"symbol": wanted[0]}
            weight = BOOK_TICKER_ONE_WEIGHT
        else:
            params = {"symbols": _json_list(wanted)}
            weight = BOOK_TICKER_MANY_WEIGHT
        data = await self._call(
            "ticker/bookTicker", self._exchange.public_get_ticker_bookticker, params, weight
        )
        rows = [data] if isinstance(data, dict) else data
        if not isinstance(rows, list):
            raise BinanceDataError("Binance ticker/bookTicker: unexpected reply", status=200)
        quotes = {}
        for row in rows:
            quote = _parse_quote(row)
            quotes[quote.symbol] = quote
        _require_all(wanted, quotes, "ticker/bookTicker")
        return {symbol: quotes[symbol] for symbol in wanted}

    async def book_ticker(self, symbol: str) -> Quote:
        """Best bid/ask for one symbol."""
        return (await self.book_tickers([symbol]))[symbol]

    async def tickers_24h(self, symbols: Iterable[str] | None = None) -> dict[str, Ticker24h]:
        """Last-24-hours statistics for the given symbols, or for every USDT pair if ``None``.

        Every USDT pair means all that Binance reports, halted and delisted ones included
        (weight 80); filter with ``exchange_info()`` for the trading ones.

        A row that can't be parsed is skipped with a warning; a requested symbol that's missing
        from the reply is an error.
        """
        if symbols is None:
            wanted = None
            params: dict[str, str] = {}
            weight = ticker_24h_weight(None)
        else:
            wanted = _symbol_list(symbols)
            params = {"symbols": _json_list(wanted)}
            weight = ticker_24h_weight(len(wanted))
        data = await self._call(
            "ticker/24hr", self._exchange.public_get_ticker_24hr, params, weight
        )
        rows = [data] if isinstance(data, dict) else data
        if not isinstance(rows, list):
            raise BinanceDataError("Binance ticker/24hr: unexpected reply", status=200)
        tickers = {}
        for row in rows:
            symbol = row.get("symbol") if isinstance(row, dict) else None
            if wanted is None and not (isinstance(symbol, str) and symbol.endswith(QUOTE_ASSET)):
                continue
            try:
                ticker = _parse_ticker(row)
            except _UnusableError as exc:
                logger.warning("Binance ticker/24hr: skipped %s: %s", symbol, exc)
                continue
            tickers[ticker.symbol] = ticker
        if wanted is None:
            return tickers
        _require_all(wanted, tickers, "ticker/24hr")
        return {symbol: tickers[symbol] for symbol in wanted}

    async def coin_networks(self) -> dict[str, CoinInfo]:
        """Every coin this account can deposit, with its networks and contracts, by coin.

        Signed call: needs the API key and secret (read-only is enough). A coin entry that can't
        be used is skipped with a warning; an empty list is an error, so a format change can't
        look like "no coin has a contract any more".
        """
        if not self._has_key:
            raise BinanceKeyMissingError(
                "Binance coin list needs an API key: set BINANCE_API_KEY and BINANCE_API_SECRET "
                "in .env (a read-only key is enough)"
            )
        data = await self._call(
            "capital/config/getall",
            self._exchange.sapi_get_capital_config_getall,
            {},
            COIN_LIST_WEIGHT,
        )
        if not isinstance(data, list):
            raise BinanceDataError("Binance capital/config/getall: unexpected reply", status=200)
        coins: dict[str, CoinInfo] = {}
        for entry in data:
            try:
                info = _parse_coin(entry)
            except _UnusableError as exc:
                name = entry.get("coin") if isinstance(entry, dict) else None
                logger.warning("Binance capital/config/getall: skipped %s: %s", name, exc)
                continue
            coins[info.coin] = info
        if not coins:
            raise BinanceDataError(
                "Binance capital/config/getall: no coins in the reply (has the format changed?)",
                status=200,
            )
        return coins

    # --- one call, with rate limits and errors -----------------------------------------

    async def _call(
        self,
        endpoint: str,
        method: Callable[[dict[str, str]], Awaitable[Any]],
        params: dict[str, str],
        weight: int,
    ) -> Any:
        async with self._lock:
            for attempt in (1, 2):
                self._check_not_blocked(endpoint)
                await self._wait_for_weight(weight)
                self._exchange.last_raw = None
                logger.debug("Binance GET %s: sending (weight %d)", endpoint, weight)
                began = time.perf_counter()
                try:
                    data = await method(params)
                except ccxt.BaseError as exc:
                    elapsed_ms = _elapsed_ms(began)
                    raw = self._exchange.last_raw
                    self._note_weight(raw, weight)
                    if raw is not None and raw.status == 429:
                        wait = _retry_after(raw, DEFAULT_RATE_LIMIT_SECONDS)
                        if attempt == 1 and wait <= MAX_RETRY_AFTER_WAIT_SECONDS:
                            logger.warning(
                                "Binance GET %s: HTTP 429 in %d ms, rate limited; "
                                "waiting %g s, then retrying once",
                                endpoint,
                                elapsed_ms,
                                wait,
                            )
                            await self._sleep(wait)
                            continue
                    raise self._failure(endpoint, exc, raw, elapsed_ms) from None
                elapsed_ms = _elapsed_ms(began)
                raw = self._exchange.last_raw
                self._note_weight(raw, weight)
                logger.info(
                    "Binance GET %s: HTTP %s in %d ms, %s, weight %s%d/min (budget %d)",
                    endpoint,
                    raw.status if raw else "?",
                    elapsed_ms,
                    _items_text(data),
                    "~" if self._weight_is_estimate else "",
                    self._used_weight,
                    self._settings.weight_budget_per_minute,
                )
                return data
        raise AssertionError("unreachable")  # pragma: no cover

    def _failure(
        self,
        endpoint: str,
        exc: ccxt.BaseError,
        raw: _RawResponse | None,
        elapsed_ms: int,
    ) -> BinanceError:
        """Turn a ccxt error into ours, log it as one line, and block calls if Binance said so."""
        prefix = f"Binance GET {endpoint} failed"
        error: BinanceError
        if raw is None:
            if isinstance(exc, ccxt.RequestTimeout):
                detail = f"timed out after {self._settings.timeout_seconds:g} s"
            else:
                detail = f"network error: {_cause_text(exc)}"
            error_cls = (
                BinanceUnavailableError if isinstance(exc, ccxt.NetworkError) else BinanceError
            )
            error = error_cls(f"{prefix}: {detail} ({elapsed_ms} ms)")
        else:
            code, detail = _error_detail(raw)
            message = f"{prefix}: HTTP {raw.status}{detail} ({elapsed_ms} ms)"
            if raw.status == 401 or code in _KEY_ERROR_CODES:
                message += f"; {KEY_HINT}"
            elif code == _TIMESTAMP_ERROR_CODE:
                message += f"; {CLOCK_HINT}"
            if raw.status in (418, 429):
                banned = raw.status == 418
                default = DEFAULT_BAN_SECONDS if banned else DEFAULT_RATE_LIMIT_SECONDS
                until = self._now() + timedelta(seconds=_retry_after(raw, default))
                self._blocked_until = until
                self._blocked_by_ban = banned
                message += f"; no Binance calls until {until:%Y-%m-%d %H:%M:%S} UTC"
                limit_cls = BinanceBannedError if banned else BinanceRateLimitError
                error = limit_cls(message, status=raw.status, until=until, code=code)
            elif raw.status >= 500:
                error = BinanceUnavailableError(message, status=raw.status, code=code)
            elif raw.status >= 400:
                error = BinanceRequestError(message, status=raw.status, code=code)
            else:
                error = BinanceError(
                    f"{prefix}: HTTP {raw.status}, {type(exc).__name__} ({elapsed_ms} ms)",
                    status=raw.status,
                )
        logger.warning("%s", error)
        return error

    def _check_not_blocked(self, endpoint: str) -> None:
        until = self._blocked_until
        if until is None:
            return
        if self._now() >= until:
            self._blocked_until = None
            return
        banned = self._blocked_by_ban
        why = "this IP is banned" if banned else "rate limited"
        message = (
            f"Binance GET {endpoint} not sent: {why} by Binance until {until:%Y-%m-%d %H:%M:%S} UTC"
        )
        logger.warning("%s", message)
        error_cls = BinanceBannedError if banned else BinanceRateLimitError
        raise error_cls(message, status=418 if banned else 429, until=until)

    async def _wait_for_weight(self, weight: int) -> None:
        now = self._now()
        window = _minute_of(now)
        if self._weight_window != window:
            return  # nothing used yet in this minute
        budget = self._settings.weight_budget_per_minute
        if self._used_weight + weight <= budget:
            return
        wait = (window + timedelta(minutes=1) - now).total_seconds()
        wait += WEIGHT_WINDOW_MARGIN_SECONDS
        logger.info(
            "Binance weight budget: %d of %d used this minute; waiting %.1f s",
            self._used_weight,
            budget,
            wait,
        )
        await self._sleep(wait)

    def _note_weight(self, raw: _RawResponse | None, weight: int) -> None:
        window = _minute_of(self._now())
        if self._weight_window != window:
            self._weight_window = window
            self._used_weight = 0
        header = raw.headers.get(WEIGHT_HEADER) if raw is not None else None
        if header is not None and header.strip().isdigit():
            self._used_weight = int(header)  # Binance's own count for this IP wins
            self._weight_is_estimate = False
        else:
            self._used_weight += weight
            self._weight_is_estimate = True


# --- parsing ---------------------------------------------------------------------------


class _UnusableError(ValueError):
    """A part of the reply that can't be used; the message says why."""


def _is_trading_spot_usdt(entry: Any) -> bool:
    return (
        isinstance(entry, dict)
        and entry.get("quoteAsset") == QUOTE_ASSET
        and entry.get("status") == "TRADING"
        and entry.get("isSpotTradingAllowed") is True
    )


def _parse_rules(entry: dict[str, Any]) -> SymbolRules:
    filters = {f.get("filterType"): f for f in entry.get("filters") or [] if isinstance(f, dict)}
    notional = filters.get("NOTIONAL")
    lot_size = filters.get("LOT_SIZE")
    if notional is None:
        raise _UnusableError("no NOTIONAL filter (minimum order value)")
    if lot_size is None:
        raise _UnusableError("no LOT_SIZE filter (quantity step)")
    apply_min = notional.get("applyMinToMarket")
    if not isinstance(apply_min, bool):
        raise _UnusableError("NOTIONAL.applyMinToMarket is not true/false")
    step_size = _decimal(lot_size.get("stepSize"), "LOT_SIZE.stepSize")
    if step_size <= 0:
        raise _UnusableError("LOT_SIZE.stepSize is not positive")
    return SymbolRules(
        symbol=_text(entry.get("symbol"), "symbol"),
        base_asset=_text(entry.get("baseAsset"), "baseAsset"),
        quote_asset=_text(entry.get("quoteAsset"), "quoteAsset"),
        min_notional_usdt=_decimal(notional.get("minNotional"), "NOTIONAL.minNotional"),
        apply_min_to_market=apply_min,
        step_size=step_size,
        min_qty=_decimal(lot_size.get("minQty"), "LOT_SIZE.minQty"),
        max_qty=_decimal(lot_size.get("maxQty"), "LOT_SIZE.maxQty"),
    )


def _parse_quote(row: Any) -> Quote:
    symbol = row.get("symbol") if isinstance(row, dict) else None
    try:
        quote = Quote(
            symbol=_text(symbol, "symbol"),
            bid_price_usdt=_decimal(row.get("bidPrice"), "bidPrice"),
            bid_qty=_decimal(row.get("bidQty"), "bidQty"),
            ask_price_usdt=_decimal(row.get("askPrice"), "askPrice"),
            ask_qty=_decimal(row.get("askQty"), "askQty"),
        )
    except _UnusableError as exc:
        raise BinanceDataError(f"Binance quote for {symbol}: {exc}", status=200) from None
    if quote.bid_price_usdt <= 0 or quote.ask_price_usdt <= 0:
        raise BinanceDataError(
            f"Binance quote for {symbol}: no usable price "
            f"(bid {quote.bid_price_usdt}, ask {quote.ask_price_usdt})",
            status=200,
        )
    if quote.bid_price_usdt > quote.ask_price_usdt:
        raise BinanceDataError(
            f"Binance quote for {symbol}: bid {quote.bid_price_usdt} is above "
            f"ask {quote.ask_price_usdt}",
            status=200,
        )
    return quote


def _parse_ticker(row: Any) -> Ticker24h:
    if not isinstance(row, dict):
        raise _UnusableError("not an object")
    return Ticker24h(
        symbol=_text(row.get("symbol"), "symbol"),
        last_price_usdt=_decimal(row.get("lastPrice"), "lastPrice"),
        open_price_usdt=_decimal(row.get("openPrice"), "openPrice"),
        high_price_usdt=_decimal(row.get("highPrice"), "highPrice"),
        low_price_usdt=_decimal(row.get("lowPrice"), "lowPrice"),
        price_change_pct=_decimal(row.get("priceChangePercent"), "priceChangePercent"),
        base_volume=_decimal(row.get("volume"), "volume"),
        quote_volume_usdt=_decimal(row.get("quoteVolume"), "quoteVolume"),
        open_at=_epoch_ms(row.get("openTime"), "openTime"),
        close_at=_epoch_ms(row.get("closeTime"), "closeTime"),
    )


def _parse_coin(entry: Any) -> CoinInfo:
    if not isinstance(entry, dict):
        raise _UnusableError("not an object")
    coin = _text(entry.get("coin"), "coin")
    name = entry.get("name")
    network_list = entry.get("networkList")
    if not isinstance(network_list, list):
        raise _UnusableError("no networkList")
    networks = []
    for item in network_list:
        network = item.get("network") if isinstance(item, dict) else None
        if not isinstance(network, str) or not network:
            logger.warning(
                "Binance capital/config/getall: %s: skipped a network without a name", coin
            )
            continue
        address = item.get("contractAddress")
        networks.append(CoinNetwork(network, address if isinstance(address, str) else ""))
    return CoinInfo(coin=coin, name=name if isinstance(name, str) else "", networks=tuple(networks))


def _decimal(value: Any, name: str) -> Decimal:
    """A Binance number (sent as text) as a ``Decimal`` without trailing zeros."""
    if not isinstance(value, str):
        raise _UnusableError(f"{name} is not a number in text form")
    try:
        number = Decimal(value)
    except InvalidOperation:
        raise _UnusableError(f"{name} is not a number") from None
    if not number.is_finite():
        raise _UnusableError(f"{name} is not a finite number")
    number = number.normalize()
    if number.as_tuple().exponent > 0:  # e.g. 1E+1 -> 10
        number = number.quantize(Decimal(1))
    return number


def _text(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value:
        raise _UnusableError(f"{name} is missing")
    return value


def _epoch_ms(value: Any, name: str) -> datetime:
    if not isinstance(value, int) or isinstance(value, bool):
        raise _UnusableError(f"{name} is not a timestamp")
    return datetime.fromtimestamp(value / 1000, UTC)


def _symbol_list(symbols: Iterable[str]) -> list[str]:
    if isinstance(symbols, str):
        raise TypeError("pass a list of symbols, not a single string")
    wanted = list(dict.fromkeys(symbols))
    if not wanted:
        raise ValueError("no symbols given")
    return wanted


def _json_list(symbols: list[str]) -> str:
    return json.dumps(symbols, separators=(",", ":"))


def _require_all(wanted: list[str], found: Mapping[str, object], endpoint: str) -> None:
    missing = [symbol for symbol in wanted if symbol not in found]
    if missing:
        raise BinanceDataError(f"Binance {endpoint}: no data for {', '.join(missing)}", status=200)


def _error_detail(raw: _RawResponse) -> tuple[int | None, str]:
    """Binance's error code and a short message from an error reply, never the whole body."""
    body = raw.error_body or ""
    try:
        parsed = json.loads(body)
    except ValueError:
        parsed = None
    if isinstance(parsed, dict):
        code = parsed.get("code")
        msg = parsed.get("msg")
        code = code if isinstance(code, int) and not isinstance(code, bool) else None
        parts = []
        if code is not None:
            parts.append(f"code {code}")
        if isinstance(msg, str) and msg:
            parts.append(f'"{_shorten(msg)}"')
        if parts:
            return code, ", " + " ".join(parts)
    if body.strip():
        return None, f", non-JSON reply of {len(body)} chars"
    return None, ""


def _cause_text(exc: BaseException) -> str:
    cause = exc.__cause__
    if cause is not None and str(cause):
        return _shorten(f"{type(cause).__name__}: {cause}")
    return type(exc).__name__


def _retry_after(raw: _RawResponse, default: float) -> float:
    value = raw.headers.get(RETRY_AFTER_HEADER, "")
    try:
        seconds = float(value)
    except ValueError:
        return default
    return seconds if seconds >= 0 else default


def _items_text(data: Any) -> str:
    if isinstance(data, dict) and isinstance(data.get("symbols"), list):
        count = len(data["symbols"])
    elif isinstance(data, list):
        count = len(data)
    else:
        count = 1
    return f"{count} item" if count == 1 else f"{count} items"


def _shorten(text: str) -> str:
    text = " ".join(text.split())
    if len(text) <= MAX_ERROR_DETAIL_CHARS:
        return text
    return text[: MAX_ERROR_DETAIL_CHARS - 3] + "..."


def _minute_of(moment: datetime) -> datetime:
    return moment.replace(second=0, microsecond=0)


def _elapsed_ms(began: float) -> int:
    return round((time.perf_counter() - began) * 1000)
