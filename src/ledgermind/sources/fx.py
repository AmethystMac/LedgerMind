"""The USDT→INR rate: fetched from CoinGecko's free keyless API, saved, and reused.

- ``current_usdt_inr()`` is the rate everything uses. A saved rate younger than
  ``[fx] refresh_minutes`` is used as it is, with no call; otherwise a fresh one is fetched and
  saved in ``fx_rates``. If CoinGecko can't be reached, or sends a rate outside the believable
  range in ``[do_not_edit.fx]``, the last saved rate is used instead, with a warning saying how
  old it is, for at most ``[fx] max_fallback_age_hours``. After that, or with nothing saved, it
  raises ``FxUnavailableError`` rather than guess.
- ``refresh_fx()`` is the ``fx`` job: it always fetches, and is recorded as failed when it had
  to fall back, so ``status`` shows CoinGecko trouble.
- ``CoinGecko`` makes the one call (``simple/price`` for tether in rupees). HTTP 429 (too many
  requests), 5xx and timeouts are retried after each wait in ``retry_waits_seconds``; network
  errors and other 4xx fail at once. The rate is read as an exact decimal, never a float.

Logging: one line per call (endpoint, HTTP status, time taken, the rate) and one warning per
failed attempt (status and CoinGecko's error message). Response bodies are never logged, and
errors never chain httpx's exception.
"""

import asyncio
import json
import logging
import sqlite3
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import TracebackType
from typing import Any, Self

import httpx

from ledgermind.config import (
    CoinGeckoRetrySettings,
    CoinGeckoSettings,
    FxLimitSettings,
    FxSettings,
)
from ledgermind.db.repo import FxRateRow, insert_fx_rate, latest_fx_rate, to_db_time
from ledgermind.jobs import Clock, JobError, utc_now

logger = logging.getLogger(__name__)

# httpx logs every request's full URL at INFO; our own one line per call is enough.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

SOURCE = "coingecko"
PRICE_PATH = "simple/price"
PRICE_PARAMS = {"ids": "tether", "vs_currencies": "inr", "include_last_updated_at": "true"}
LABEL = "simple/price (tether in INR)"
MAX_ERROR_DETAIL_CHARS = 200

Sleep = Callable[[float], Awaitable[None]]


@dataclass(frozen=True)
class CoinGeckoPrice:
    """What CoinGecko says 1 USDT is worth in rupees, and when it last updated that."""

    usdt_inr: Decimal
    updated_at: datetime | None


@dataclass(frozen=True)
class FxRate:
    """The USDT→INR rate in use, and whether it is a last-known rate (CoinGecko failed)."""

    usdt_inr_rate: Decimal  # rupees per 1 USDT
    fetched_at: datetime  # when the bot got it from CoinGecko
    source_updated_at: datetime | None  # when CoinGecko last updated it, if it said
    is_fallback: bool


# --- errors ----------------------------------------------------------------------------


class CoinGeckoError(Exception):
    """A CoinGecko call failed. The message is short and meant for people."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status  # HTTP status, or None when no response came back


class CoinGeckoRequestError(CoinGeckoError):
    """CoinGecko refused the request (4xx other than 429). Retrying won't help."""


class CoinGeckoUnavailableError(CoinGeckoError):
    """CoinGecko had a server error (5xx), timed out or couldn't be reached."""


class CoinGeckoRateLimitError(CoinGeckoError):
    """CoinGecko kept answering 429 (too many requests) after every retry."""


class CoinGeckoDataError(CoinGeckoError):
    """CoinGecko answered, but the reply can't be read or the rate isn't believable."""


class FxUnavailableError(Exception):
    """No usable USDT→INR rate: CoinGecko failed and no recent enough rate is saved."""


# --- the current rate ------------------------------------------------------------------


async def current_usdt_inr(
    conn: sqlite3.Connection,
    coingecko: "CoinGecko",
    fx: FxSettings,
    limits: FxLimitSettings,
    *,
    now: Clock = utc_now,
    force_refresh: bool = False,
) -> FxRate:
    """The rate to use now: saved if fresh, else fetched and saved, else the last-known one.

    Raises ``FxUnavailableError`` when CoinGecko fails and the last saved rate is missing or
    older than ``fx.max_fallback_age_hours``.
    """
    checked_at = now()
    saved = latest_fx_rate(conn)
    if (
        saved is not None
        and not force_refresh
        and checked_at - saved.fetched_at < timedelta(minutes=fx.refresh_minutes)
    ):
        return _from_saved(saved, is_fallback=False)
    try:
        price = await coingecko.usdt_inr_price()
        _check_believable(price.usdt_inr, limits)
    except CoinGeckoError as exc:
        return _fall_back(saved, exc, checked_at, fx)
    fetched_at = now()
    insert_fx_rate(
        conn,
        usdt_inr_rate=price.usdt_inr,
        fetched_at=fetched_at,
        source=SOURCE,
        source_updated_at=price.updated_at,
    )
    return FxRate(
        usdt_inr_rate=price.usdt_inr,
        fetched_at=fetched_at,
        source_updated_at=price.updated_at,
        is_fallback=False,
    )


async def refresh_fx(
    conn: sqlite3.Connection,
    coingecko: "CoinGecko",
    fx: FxSettings,
    limits: FxLimitSettings,
    now: Clock = utc_now,
) -> int:
    """The ``fx`` job: fetch and save a fresh rate; return 1. Fails if it had to fall back."""
    try:
        rate = await current_usdt_inr(conn, coingecko, fx, limits, now=now, force_refresh=True)
    except FxUnavailableError as exc:
        raise JobError(str(exc)) from None
    if rate.is_fallback:
        raise JobError(
            "CoinGecko failed (see the warning before this line); the last-known rate "
            f"{rate.usdt_inr_rate} from {to_db_time(rate.fetched_at)} stays in use"
        )
    return 1


def format_rate(rate: FxRate, now: datetime) -> str:
    """The ``fx`` command's output: the rate and where it came from."""
    line = f"1 USDT = {rate.usdt_inr_rate} INR"
    if rate.is_fallback:
        age = _age_text(now - rate.fetched_at)
        return (
            f"{line} (last-known rate, fetched {to_db_time(rate.fetched_at)}, {age} ago: "
            "CoinGecko could not be reached)"
        )
    updated = (
        f", CoinGecko updated it {to_db_time(rate.source_updated_at)}"
        if rate.source_updated_at is not None
        else ""
    )
    return f"{line} (live from CoinGecko, fetched {to_db_time(rate.fetched_at)}{updated})"


def _check_believable(rate: Decimal, limits: FxLimitSettings) -> None:
    if not limits.min_usdt_inr <= rate <= limits.max_usdt_inr:
        raise CoinGeckoDataError(
            f"CoinGecko GET {LABEL}: rate {rate} is outside the believable range "
            f"{limits.min_usdt_inr} to {limits.max_usdt_inr} rupees per USDT",
            status=200,
        )


def _fall_back(
    saved: FxRateRow | None, failure: CoinGeckoError, checked_at: datetime, fx: FxSettings
) -> FxRate:
    if saved is None:
        raise FxUnavailableError(
            f"no USDT→INR rate: {failure}; no rate has been saved yet"
        ) from None
    age = checked_at - saved.fetched_at
    fetched = to_db_time(saved.fetched_at)
    if age > timedelta(hours=fx.max_fallback_age_hours):
        raise FxUnavailableError(
            f"no usable USDT→INR rate: {failure}; the last-known rate {saved.usdt_inr_rate} "
            f"was fetched at {fetched}, {_age_text(age)} ago, more than the "
            f"{fx.max_fallback_age_hours} h allowed ([fx] max_fallback_age_hours)"
        ) from None
    logger.warning(
        "%s; using the last-known USDT→INR rate %s from %s (%s old)",
        failure,
        saved.usdt_inr_rate,
        fetched,
        _age_text(age),
    )
    return _from_saved(saved, is_fallback=True)


def _from_saved(saved: FxRateRow, *, is_fallback: bool) -> FxRate:
    return FxRate(
        usdt_inr_rate=saved.usdt_inr_rate,
        fetched_at=saved.fetched_at,
        source_updated_at=saved.source_updated_at,
        is_fallback=is_fallback,
    )


def _age_text(age: timedelta) -> str:
    """An age like ``3 h 10 min`` or ``1 d 0 h 5 min``."""
    minutes = max(0, int(age.total_seconds() // 60))
    days, minutes = divmod(minutes, 24 * 60)
    hours, minutes = divmod(minutes, 60)
    parts = []
    if days:
        parts.append(f"{days} d")
    if days or hours:
        parts.append(f"{hours} h")
    parts.append(f"{minutes} min")
    return " ".join(parts)


# --- the client ------------------------------------------------------------------------


class CoinGecko:
    """Async client for CoinGecko's keyless public API. Use as ``async with``."""

    def __init__(
        self,
        settings: CoinGeckoSettings,
        retry: CoinGeckoRetrySettings | None = None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        self._retry_waits = (retry or CoinGeckoRetrySettings()).retry_waits_seconds
        self._sleep = sleep
        self._http = httpx.AsyncClient(
            base_url=settings.base_url,
            timeout=settings.timeout_seconds,
            headers={"Accept": "application/json"},
            transport=transport,
        )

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
        await self._http.aclose()

    async def usdt_inr_price(self) -> CoinGeckoPrice:
        """What 1 USDT (tether) is worth in rupees, as CoinGecko says right now."""
        retries_done = 0
        while True:
            began = time.perf_counter()
            try:
                response = await self._http.get(PRICE_PATH, params=PRICE_PARAMS)
            except httpx.TimeoutException:
                failure: CoinGeckoError = CoinGeckoUnavailableError(
                    f"CoinGecko GET {LABEL}: timed out after {_elapsed_ms(began)} ms"
                )
                retryable = True
            except httpx.HTTPError as exc:
                failure = CoinGeckoUnavailableError(
                    f"CoinGecko GET {LABEL}: network error ({type(exc).__name__}) "
                    f"after {_elapsed_ms(began)} ms"
                )
                logger.warning("%s", failure)
                raise failure from None
            else:
                elapsed_ms = _elapsed_ms(began)
                status = response.status_code
                if status < 400:
                    return _read_price(response, elapsed_ms)
                message = (
                    f"CoinGecko GET {LABEL}: HTTP {status} in {elapsed_ms} ms: "
                    f"{_error_detail(response)}"
                )
                retryable = status == 429 or status >= 500
                if status == 429:
                    failure = CoinGeckoRateLimitError(message, status=status)
                elif status >= 500:
                    failure = CoinGeckoUnavailableError(message, status=status)
                else:
                    failure = CoinGeckoRequestError(message, status=status)
            if retryable and retries_done < len(self._retry_waits):
                wait = self._retry_waits[retries_done]
                retries_done += 1
                logger.warning(
                    "%s; waiting %g s, then retrying (%d of %d)",
                    failure,
                    wait,
                    retries_done,
                    len(self._retry_waits),
                )
                await self._sleep(wait)
                continue
            logger.warning("%s", failure)
            raise failure


# --- parsing ---------------------------------------------------------------------------


def _read_price(response: httpx.Response, elapsed_ms: int) -> CoinGeckoPrice:
    status = response.status_code
    try:
        # Numbers become Decimal, so the rate keeps exactly the digits CoinGecko sent.
        data = json.loads(response.content, parse_float=Decimal, parse_int=Decimal)
    except ValueError:
        data = None
    tether = data.get("tether") if isinstance(data, dict) else None
    rate = tether.get("inr") if isinstance(tether, dict) else None
    if not isinstance(rate, Decimal) or not rate.is_finite() or rate <= 0:
        failure = CoinGeckoDataError(
            f"CoinGecko GET {LABEL}: HTTP {status} in {elapsed_ms} ms: unexpected reply "
            "(no positive tether price in INR)",
            status=status,
        )
        logger.warning("%s", failure)
        raise failure
    assert isinstance(tether, dict)
    logger.info("CoinGecko GET %s: HTTP %d in %d ms, rate %s", LABEL, status, elapsed_ms, rate)
    return CoinGeckoPrice(usdt_inr=rate, updated_at=_unix_time(tether.get("last_updated_at")))


def _unix_time(value: Any) -> datetime | None:
    if not isinstance(value, Decimal) or not value.is_finite() or value <= 0:
        return None
    try:
        return datetime.fromtimestamp(int(value), UTC)
    except (OverflowError, OSError, ValueError):
        return None


def _error_detail(response: httpx.Response) -> str:
    """CoinGecko's own error message (never the whole body), cut short."""
    detail = None
    try:
        data = json.loads(response.content)
    except ValueError:
        data = None
    if isinstance(data, dict):
        status = data.get("status")
        if isinstance(status, dict):
            detail = status.get("error_message")
        elif isinstance(data.get("error"), str):
            detail = data["error"]
    if not isinstance(detail, str) or not detail:
        detail = response.reason_phrase or "no error message"
    return detail[:MAX_ERROR_DETAIL_CHARS]


def _elapsed_ms(began: float) -> int:
    return round((time.perf_counter() - began) * 1000)
