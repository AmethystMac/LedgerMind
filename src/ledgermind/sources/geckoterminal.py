"""GeckoTerminal's free API: each token's DEX pools (and, later, each pool's recent trades).

Rate limits: the keyless API allows about 5 calls a minute per IP and sends no ``Retry-After``
or rate-limit headers. So:

- One ``RateLimiter`` spaces every call by ``60 / calls_per_minute`` seconds (12 s at 5 a
  minute), and calls are made one at a time, so jobs sharing the client can't burst.
- HTTP 429 (too many requests), 5xx and timeouts are retried after each wait in
  ``retry_waits_seconds`` (30, 60 and 120 s by default), then fail. Network errors (no
  connection) and other 4xx fail at once.

Logging: one line per call (endpoint, chain, HTTP status, time taken, item count) and one warning
per failed attempt (status and GeckoTerminal's error message). Response bodies are never logged,
and errors never chain httpx's exception.

Addresses: Solana's are case-sensitive and kept as sent; on EVM chains (every other chain)
token and pool addresses are lowercased, as stored in the database.
"""

import asyncio
import json
import logging
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from types import TracebackType
from typing import Any, Self

import httpx

from ledgermind.config import GeckoTerminalRetrySettings, GeckoTerminalSettings

logger = logging.getLogger(__name__)

# httpx logs every request's full URL at INFO (a second line per call) and httpcore logs
# connection details at DEBUG; our own one line per call is enough.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

# GeckoTerminal's tokens/multi endpoint takes at most this many addresses per call.
MAX_TOKENS_PER_CALL = 30
# Asks for a fixed version of the API, as GeckoTerminal's docs suggest.
ACCEPT = "application/json;version=20230203"
MAX_ERROR_DETAIL_CHARS = 200

_SOLANA = "solana"

Monotonic = Callable[[], float]
Sleep = Callable[[float], Awaitable[None]]


@dataclass(frozen=True)
class Pool:
    """A DEX pool, as GeckoTerminal describes it."""

    chain: str  # GeckoTerminal chain ID
    address: str  # pool address (a 32-byte ID for Uniswap v4 pools)
    name: str  # e.g. "JUP / SOL"
    dex: str | None  # GeckoTerminal's DEX ID, e.g. "meteora", "uniswap_v3"
    liquidity_usd: Decimal  # GeckoTerminal's reserve_in_usd
    base_token_address: str  # the pool's first token
    quote_token_address: str  # the pool's second token


# --- errors ----------------------------------------------------------------------------


class GeckoTerminalError(Exception):
    """A GeckoTerminal call failed. The message is short and meant for people."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status  # HTTP status, or None when no response came back


class GeckoTerminalRequestError(GeckoTerminalError):
    """GeckoTerminal refused the request (4xx other than 429). Retrying won't help."""


class GeckoTerminalUnavailableError(GeckoTerminalError):
    """GeckoTerminal had a server error (5xx), timed out or couldn't be reached."""


class GeckoTerminalRateLimitError(GeckoTerminalError):
    """GeckoTerminal kept answering 429 (too many requests) after every retry."""


class GeckoTerminalDataError(GeckoTerminalError):
    """GeckoTerminal answered, but the reply can't be read."""


class _UnusableError(Exception):
    """One entry in a reply can't be used; it is skipped."""


# --- the rate limiter ------------------------------------------------------------------


class RateLimiter:
    """Spaces calls at least ``60 / calls_per_minute`` seconds apart (start to start)."""

    def __init__(
        self,
        calls_per_minute: int,
        *,
        monotonic: Monotonic = time.monotonic,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        if calls_per_minute < 1:
            raise ValueError(f"calls_per_minute must be at least 1, got {calls_per_minute}")
        self._spacing = 60.0 / calls_per_minute
        self._monotonic = monotonic
        self._sleep = sleep
        self._lock = asyncio.Lock()
        self._last_call: float | None = None

    async def wait_turn(self) -> None:
        """Return when the next call may go out."""
        async with self._lock:
            if self._last_call is not None:
                wait = self._last_call + self._spacing - self._monotonic()
                if wait > 0:
                    await self._sleep(wait)
            self._last_call = self._monotonic()


# --- the client ------------------------------------------------------------------------


class GeckoTerminal:
    """Async client for GeckoTerminal's public API. Use as ``async with``.

    Share one client between all jobs: its rate limiter covers every call it makes.
    """

    def __init__(
        self,
        settings: GeckoTerminalSettings,
        retry: GeckoTerminalRetrySettings | None = None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        monotonic: Monotonic = time.monotonic,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        self._retry_waits = (retry or GeckoTerminalRetrySettings()).retry_waits_seconds
        self._sleep = sleep
        self._limiter = RateLimiter(settings.calls_per_minute, monotonic=monotonic, sleep=sleep)
        self._lock = asyncio.Lock()
        self._http = httpx.AsyncClient(
            base_url=settings.base_url,
            timeout=settings.timeout_seconds,
            headers={"Accept": ACCEPT},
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

    # --- endpoints ---------------------------------------------------------------------

    async def top_pools(
        self, chain: str, token_addresses: Sequence[str]
    ) -> dict[str, tuple[Pool, ...]]:
        """Each token's top pool, for up to 30 tokens on ``chain`` in one call, by address.

        A token GeckoTerminal doesn't know is left out of the result. A pool that can't be used
        is skipped with a warning.
        """
        if not token_addresses:
            return {}
        if len(token_addresses) > MAX_TOKENS_PER_CALL:
            raise ValueError(
                f"at most {MAX_TOKENS_PER_CALL} tokens per call, got {len(token_addresses)}"
            )
        label = f"tokens/multi ({chain}, {len(token_addresses)} tokens)"
        data = await self._get(
            label,
            f"networks/{chain}/tokens/multi/{','.join(token_addresses)}",
            {"include": "top_pools"},
        )
        assert data is not None
        tokens = data["data"]
        included = data.get("included", [])
        if not isinstance(included, list):
            raise GeckoTerminalDataError(f"GeckoTerminal GET {label}: unexpected reply", status=200)
        pools_by_id = {
            item["id"]: item
            for item in included
            if isinstance(item, dict) and item.get("type") == "pool" and "id" in item
        }
        found: dict[str, tuple[Pool, ...]] = {}
        for token in tokens:
            try:
                address = _clean_address(chain, _get_str(token, "attributes", "address"))
                refs = _get(token, "relationships", "top_pools", "data")
                if not isinstance(refs, list):
                    raise _UnusableError("no top pool list")
            except _UnusableError as exc:
                logger.warning("GeckoTerminal GET %s: skipped a token: %s", label, exc)
                continue
            pools = []
            for ref in refs:
                pool_id = ref.get("id") if isinstance(ref, dict) else None
                item = pools_by_id.get(pool_id)
                try:
                    if item is None:
                        raise _UnusableError("top pool missing from the reply")
                    pools.append(_parse_pool(chain, item))
                except _UnusableError as exc:
                    logger.warning(
                        "GeckoTerminal GET %s: skipped a pool of %s: %s", label, address, exc
                    )
            found[address] = tuple(pools)
        return found

    async def token_pools(self, chain: str, token_address: str) -> tuple[Pool, ...]:
        """The first page (up to 20) of one token's pools, in the order GeckoTerminal sends them.

        A token GeckoTerminal doesn't know (404) has no pools. A pool that can't be used is
        skipped with a warning.
        """
        label = f"token pools ({chain})"
        data = await self._get(
            label, f"networks/{chain}/tokens/{token_address}/pools", {}, not_found_ok=True
        )
        if data is None:
            return ()
        pools = []
        for item in data["data"]:
            try:
                pools.append(_parse_pool(chain, item))
            except _UnusableError as exc:
                logger.warning("GeckoTerminal GET %s: skipped a pool: %s", label, exc)
        return tuple(pools)

    # --- one call, with spacing, retries and errors ------------------------------------

    async def _get(
        self, label: str, path: str, params: dict[str, str], *, not_found_ok: bool = False
    ) -> dict[str, Any] | None:
        """GET ``path``; return the JSON reply (``None`` for an allowed 404) or raise."""
        async with self._lock:
            retries_done = 0
            while True:
                await self._limiter.wait_turn()
                began = time.perf_counter()
                try:
                    response = await self._http.get(path, params=params)
                except httpx.TimeoutException:
                    failure: GeckoTerminalError = GeckoTerminalUnavailableError(
                        f"GeckoTerminal GET {label}: timed out after {_elapsed_ms(began)} ms"
                    )
                    retryable = True
                except httpx.HTTPError as exc:
                    failure = GeckoTerminalUnavailableError(
                        f"GeckoTerminal GET {label}: network error ({type(exc).__name__}) "
                        f"after {_elapsed_ms(began)} ms"
                    )
                    logger.warning("%s", failure)
                    raise failure from None
                else:
                    elapsed_ms = _elapsed_ms(began)
                    status = response.status_code
                    if status < 400:
                        data = _read_json(response, label)
                        logger.info(
                            "GeckoTerminal GET %s: HTTP %d in %d ms, %s",
                            label,
                            status,
                            elapsed_ms,
                            _items_text(data),
                        )
                        return data
                    if status == 404 and not_found_ok:
                        logger.info(
                            "GeckoTerminal GET %s: HTTP 404 in %d ms, not on GeckoTerminal",
                            label,
                            elapsed_ms,
                        )
                        return None
                    message = (
                        f"GeckoTerminal GET {label}: HTTP {status} in {elapsed_ms} ms: "
                        f"{_error_detail(response)}"
                    )
                    retryable = status == 429 or status >= 500
                    if status == 429:
                        failure = GeckoTerminalRateLimitError(message, status=status)
                    elif status >= 500:
                        failure = GeckoTerminalUnavailableError(message, status=status)
                    else:
                        failure = GeckoTerminalRequestError(message, status=status)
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


def _read_json(response: httpx.Response, label: str) -> dict[str, Any]:
    try:
        data = json.loads(response.content)
    except ValueError:
        data = None
    if not isinstance(data, dict) or not isinstance(data.get("data"), list):
        raise GeckoTerminalDataError(
            f"GeckoTerminal GET {label}: unexpected reply (not a JSON list of items)",
            status=response.status_code,
        )
    return data


def _parse_pool(chain: str, item: Any) -> Pool:
    address = _clean_address(chain, _get_str(item, "attributes", "address"))
    name = _get(item, "attributes", "name")
    dex = _get(item, "relationships", "dex", "data", "id")
    return Pool(
        chain=chain,
        address=address,
        name=name if isinstance(name, str) else "",
        dex=dex if isinstance(dex, str) and dex else None,
        liquidity_usd=_liquidity(_get(item, "attributes", "reserve_in_usd")),
        base_token_address=_token_address(chain, item, "base_token"),
        quote_token_address=_token_address(chain, item, "quote_token"),
    )


def _token_address(chain: str, item: Any, side: str) -> str:
    """A pool's token address from its ID, which GeckoTerminal writes as ``<chain>_<address>``."""
    token_id = _get_str(item, "relationships", side, "data", "id")
    prefix = f"{chain}_"
    if not token_id.startswith(prefix) or len(token_id) == len(prefix):
        raise _UnusableError(f"{side} is not on {chain}")
    return _clean_address(chain, token_id.removeprefix(prefix))


def _liquidity(value: Any) -> Decimal:
    if not isinstance(value, str):
        raise _UnusableError("no liquidity (reserve_in_usd) given as text")
    try:
        amount = Decimal(value)
    except InvalidOperation:
        raise _UnusableError(f"liquidity {value[:40]!r} is not a number") from None
    if not amount.is_finite() or amount < 0:
        raise _UnusableError(f"liquidity {value[:40]!r} is not a usable amount")
    return amount


def _clean_address(chain: str, address: str) -> str:
    return address if chain == _SOLANA else address.lower()


def _get(item: Any, *keys: str) -> Any:
    for key in keys:
        if not isinstance(item, dict):
            return None
        item = item.get(key)
    return item


def _get_str(item: Any, *keys: str) -> str:
    value = _get(item, *keys)
    if not isinstance(value, str) or not value:
        raise _UnusableError(f"no {'.'.join(keys)}")
    return value


def _error_detail(response: httpx.Response) -> str:
    """GeckoTerminal's own error message (never the whole body), cut short."""
    detail = None
    try:
        data = json.loads(response.content)
    except ValueError:
        data = None
    if isinstance(data, dict):
        errors = data.get("errors")
        status = data.get("status")
        if isinstance(errors, list) and errors and isinstance(errors[0], dict):
            detail = errors[0].get("title") or errors[0].get("detail")
        elif isinstance(status, dict):
            detail = status.get("error_message")
    if not isinstance(detail, str) or not detail:
        detail = response.reason_phrase or "no error message"
    return detail[:MAX_ERROR_DETAIL_CHARS]


def _items_text(data: dict[str, Any]) -> str:
    items = [*data["data"], *data.get("included", [])]
    counts = Counter(item.get("type", "item") for item in items if isinstance(item, dict))
    if not counts:
        return "0 items"
    return ", ".join(f"{count} {kind}s" for kind, count in counts.items())


def _elapsed_ms(began: float) -> int:
    return round((time.perf_counter() - began) * 1000)
