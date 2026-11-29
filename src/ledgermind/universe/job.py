"""The universe job: which coins the bot follows and which DEX pools it watches for them.

Runs at start-up and then daily. Each run:

1. asks Binance for its trading spot USDT pairs and coin list and maps them to contracts;
2. saves them in one transaction: tokens no longer listed are switched off, with their pools;
3. asks GeckoTerminal for each active token's top pools and saves the ones to watch.

If Binance fails, nothing is changed. If GeckoTerminal fails, the tokens (and any chains
already done) stay saved. Either way the run fails with a ``JobError``: one log line, and the
next run is the retry.

Imports ccxt (slow), so only the app imports this module, at start-up.
"""

import logging
import sqlite3

from ledgermind.config import Secrets, Settings
from ledgermind.jobs import Clock, JobError, utc_now
from ledgermind.sources.binance_market import BinanceError
from ledgermind.sources.geckoterminal import GeckoTerminal, GeckoTerminalError
from ledgermind.universe.contracts import (
    EmptyMappingError,
    fetch_token_contracts,
    save_token_contracts,
)
from ledgermind.universe.pools import refresh_pools

logger = logging.getLogger(__name__)


async def refresh_universe(
    conn: sqlite3.Connection,
    settings: Settings,
    secrets: Secrets,
    gecko: GeckoTerminal,
    *,
    now: Clock = utc_now,
) -> int:
    """Refresh tokens and pools once; return tokens saved + pools saved."""
    try:
        mapping = await fetch_token_contracts(settings, secrets)
    except BinanceError as exc:
        raise JobError(_describe(exc)) from None
    try:
        tokens = save_token_contracts(conn, mapping, now())
    except EmptyMappingError as exc:
        raise JobError(str(exc)) from None
    try:
        pools = await refresh_pools(conn, gecko, settings.universe, now=now)
    except GeckoTerminalError as exc:
        raise JobError(_describe(exc)) from None

    logger.info(
        "Universe: %d tokens (%d switched off), %d pools (%d switched off), %d GeckoTerminal calls",
        tokens.saved,
        len(tokens.switched_off),
        pools.pools_saved,
        tokens.pools_switched_off + pools.pools_switched_off,
        pools.calls,
    )
    return tokens.saved + pools.pools_saved


def _describe(exc: Exception) -> str:
    return f"{type(exc).__name__}: {exc}"
