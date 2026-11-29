"""Pool discovery: which DEX pools to watch for each token.

Rules:

1. Every active token on the configured chains is looked up on GeckoTerminal. With one pool per
   token, one call covers 30 tokens (each token's top pool); with more, it's one call per token
   (its first 20 pools).
2. A token's pools are sorted by liquidity, biggest first, and the top ``pools_per_token`` at or
   above ``min_liquidity_usd`` are kept.
3. A pool belongs to one token only. If several tokens keep the same pool, it goes to the one
   that is the pool's base (first) token, otherwise to the token added first; the others lose it.
4. Each chain is saved in one transaction once all its tokens are fetched: the kept pools are
   added or refreshed and switched on, and each token's other pools are switched off (they can't
   be deleted once trades point to them). If a chain fails, the error is raised: chains saved
   before it stay saved, and the failed chain's pools stay as they were.
"""

import logging
import sqlite3
import textwrap
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from ledgermind.config import UniverseSettings
from ledgermind.db import repo
from ledgermind.db.repo import TokenRow
from ledgermind.jobs import utc_now
from ledgermind.sources.geckoterminal import MAX_TOKENS_PER_CALL, GeckoTerminal, Pool

logger = logging.getLogger(__name__)

Clock = Callable[[], datetime]


@dataclass(frozen=True)
class SharedPool:
    """A pool several tokens wanted: kept for one, dropped for the others."""

    chain: str
    pool_address: str
    kept_for: str  # Binance symbol
    dropped_for: tuple[str, ...]  # Binance symbols, sorted


@dataclass(frozen=True)
class ChainPools:
    """What one refresh did on one chain."""

    chain: str
    token_count: int  # active tokens looked up
    tokens_with_pools: int  # tokens left with at least one pool
    pools_saved: int  # pools added or refreshed
    pools_switched_off: int  # pools that dropped out
    not_found: tuple[str, ...]  # symbols GeckoTerminal has no pool for, sorted
    too_small: tuple[str, ...]  # symbols whose pools are all under the minimum, sorted
    shared: tuple[SharedPool, ...]
    calls: int  # GeckoTerminal calls made


@dataclass(frozen=True)
class PoolRefresh:
    """What one refresh did, chain by chain (in the configured order)."""

    chains: tuple[ChainPools, ...]

    @property
    def token_count(self) -> int:
        return sum(c.token_count for c in self.chains)

    @property
    def tokens_with_pools(self) -> int:
        return sum(c.tokens_with_pools for c in self.chains)

    @property
    def pools_saved(self) -> int:
        return sum(c.pools_saved for c in self.chains)

    @property
    def pools_switched_off(self) -> int:
        return sum(c.pools_switched_off for c in self.chains)

    @property
    def calls(self) -> int:
        return sum(c.calls for c in self.chains)


def choose_pools(
    pools: Iterable[Pool], *, pools_per_token: int, min_liquidity_usd: Decimal
) -> tuple[Pool, ...]:
    """The ``pools_per_token`` biggest pools at or above the minimum (ties: by address)."""
    unique = {pool.address: pool for pool in pools}.values()
    big_enough = [pool for pool in unique if pool.liquidity_usd >= min_liquidity_usd]
    big_enough.sort(key=lambda pool: (-pool.liquidity_usd, pool.address))
    return tuple(big_enough[:pools_per_token])


def assign_shared_pools(
    found: Mapping[TokenRow, Sequence[Pool]],
) -> tuple[dict[TokenRow, tuple[Pool, ...]], tuple[SharedPool, ...]]:
    """Give each pool to one token (rule 3); return each token's pools and the shared ones."""
    claims: dict[tuple[str, str], list[TokenRow]] = defaultdict(list)
    pools: dict[tuple[str, str], Pool] = {}
    for token, token_pools in found.items():
        for pool in token_pools:
            claims[(pool.chain, pool.address)].append(token)
            pools[(pool.chain, pool.address)] = pool

    owner: dict[tuple[str, str], TokenRow] = {}
    shared = []
    for key, tokens in claims.items():
        base = pools[key].base_token_address
        bases = [token for token in tokens if token.contract_address == base]
        winner = bases[0] if bases else min(tokens, key=lambda token: token.id)
        owner[key] = winner
        if len(tokens) > 1:
            losers = sorted(token.binance_symbol for token in tokens if token != winner)
            shared.append(SharedPool(key[0], key[1], winner.binance_symbol, tuple(losers)))

    kept = {
        token: tuple(pool for pool in token_pools if owner[(pool.chain, pool.address)] == token)
        for token, token_pools in found.items()
    }
    shared.sort(key=lambda item: (item.chain, item.pool_address))
    return kept, tuple(shared)


async def refresh_pools(
    conn: sqlite3.Connection,
    client: GeckoTerminal,
    settings: UniverseSettings,
    *,
    now: Clock = utc_now,
) -> PoolRefresh:
    """Look up every active token's pools and save the ones to watch (see the module rules)."""
    tokens = repo.active_tokens(conn, settings.chains)
    results = []
    for chain in settings.chains:
        chain_tokens = [token for token in tokens if token.chain == chain]
        fetched, calls = await _fetch_chain(client, chain, chain_tokens, settings.pools_per_token)
        chosen = {
            token: choose_pools(
                pools,
                pools_per_token=settings.pools_per_token,
                min_liquidity_usd=settings.min_liquidity_usd,
            )
            for token, pools in fetched.items()
        }
        kept, shared = assign_shared_pools(chosen)
        switched_off = _save_chain(conn, chain_tokens, kept, now())
        result = ChainPools(
            chain=chain,
            token_count=len(chain_tokens),
            tokens_with_pools=sum(1 for pools in kept.values() if pools),
            pools_saved=sum(len(pools) for pools in kept.values()),
            pools_switched_off=switched_off,
            not_found=tuple(sorted(t.binance_symbol for t, p in fetched.items() if not p)),
            too_small=tuple(
                sorted(t.binance_symbol for t, p in fetched.items() if p and not chosen[t])
            ),
            shared=shared,
            calls=calls,
        )
        if chain_tokens:
            logger.info(
                "Pools on %s: %d of %d tokens have a pool, %d pools saved, %d switched off "
                "(GeckoTerminal calls: %d)",
                chain,
                result.tokens_with_pools,
                result.token_count,
                result.pools_saved,
                result.pools_switched_off,
                result.calls,
            )
        results.append(result)
    return PoolRefresh(chains=tuple(results))


async def _fetch_chain(
    client: GeckoTerminal, chain: str, tokens: Sequence[TokenRow], pools_per_token: int
) -> tuple[dict[TokenRow, tuple[Pool, ...]], int]:
    """Every token's pools as GeckoTerminal sends them (empty if it has none), and the calls."""
    fetched: dict[TokenRow, tuple[Pool, ...]] = {}
    calls = 0
    if pools_per_token == 1:
        for start in range(0, len(tokens), MAX_TOKENS_PER_CALL):
            batch = tokens[start : start + MAX_TOKENS_PER_CALL]
            reply = await client.top_pools(chain, [token.contract_address for token in batch])
            calls += 1
            for token in batch:
                fetched[token] = reply.get(token.contract_address, ())
    else:
        for token in tokens:
            fetched[token] = await client.token_pools(chain, token.contract_address)
            calls += 1
    return fetched, calls


def _save_chain(
    conn: sqlite3.Connection,
    tokens: Sequence[TokenRow],
    kept: Mapping[TokenRow, Sequence[Pool]],
    at: datetime,
) -> int:
    """Save one chain's pools in one transaction; return how many were switched off."""
    if not tokens:
        return 0
    switched_off = 0
    conn.execute("BEGIN")
    try:
        # Every upsert first: a pool moving to another token then isn't switched off on the way.
        for token in tokens:
            for pool in kept.get(token, ()):
                repo.upsert_pool(
                    conn,
                    token_id=token.id,
                    chain=pool.chain,
                    pool_address=pool.address,
                    dex=pool.dex,
                    liquidity_usd=pool.liquidity_usd,
                    updated_at=at,
                )
        for token in tokens:
            keep = [pool.address for pool in kept.get(token, ())]
            switched_off += repo.deactivate_pools(conn, token_id=token.id, keep=keep, updated_at=at)
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return switched_off


# --- the find-pools summary ------------------------------------------------------------


def format_refresh(refresh: PoolRefresh, min_liquidity_usd: Decimal) -> str:
    """The summary ``find-pools`` prints."""
    if refresh.token_count == 0:
        return "No active tokens on the configured chains: run map-tokens first."
    calls = refresh.calls
    lines = [
        f"Pools found for {refresh.tokens_with_pools} of {refresh.token_count} tokens: "
        f"{refresh.pools_saved} pools saved, {refresh.pools_switched_off} switched off, "
        f"{calls} GeckoTerminal call{'' if calls == 1 else 's'}.",
        "",
        "Chain      Tokens with a pool   Pools saved   Switched off",
    ]
    for chain in refresh.chains:
        lines.append(
            f"{chain.chain:<10} {chain.tokens_with_pools:>6} of {chain.token_count:<6}"
            f"   {chain.pools_saved:>11}   {chain.pools_switched_off:>12}"
        )
    _add_symbol_list(
        lines, "Not on GeckoTerminal", [(c.chain, c.not_found) for c in refresh.chains]
    )
    _add_symbol_list(
        lines,
        f"Every pool under ${min_liquidity_usd:,}",
        [(c.chain, c.too_small) for c in refresh.chains],
    )
    shared = [item for chain in refresh.chains for item in chain.shared]
    if shared:
        lines += ["", f"Pools wanted by several tokens, kept for one ({len(shared)}):"]
        lines += [
            f"  {item.chain} {item.pool_address}: kept for {item.kept_for}, "
            f"dropped for {', '.join(item.dropped_for)}"
            for item in shared
        ]
    return "\n".join(lines)


def _add_symbol_list(
    lines: list[str], title: str, per_chain: Sequence[tuple[str, Sequence[str]]]
) -> None:
    total = sum(len(symbols) for _, symbols in per_chain)
    if not total:
        return
    lines += ["", f"{title} ({total}):"]
    for chain, symbols in per_chain:
        if symbols:
            lines += textwrap.wrap(
                f"{chain}: {', '.join(symbols)}",
                width=100,
                initial_indent="  ",
                subsequent_indent="    ",
            )
