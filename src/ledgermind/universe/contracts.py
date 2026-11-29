"""Coin -> contract mapping: which on-chain token each Binance spot USDT pair is.

Rules:

1. Every contract on an allowed chain is kept, so a coin on several chains gets one row per chain;
   pool liquidity (a later step) decides which ones are worth watching. Only trading spot USDT
   pairs count.
2. Binance's coin list is the only source. A coin with no contract on the allowed chains, or
   missing from the list (logged as a warning), is left unmapped.
3. If Binance fails, the error is raised and nothing is returned.
4. A contract claimed by two different pairs is dropped for both, since that's bad data.
5. Saving makes the ``tokens`` table match the mapping: tokens in it are added or refreshed and
   switched on; active tokens missing from it (delisted, contract removed, or on a chain no
   longer configured) are switched off, and so are their pools. Nothing is deleted. A mapping
   with no contracts at all is refused, so a broken reply can't switch everything off.
"""

import logging
import sqlite3
import textwrap
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

from ledgermind.config import Secrets, Settings
from ledgermind.db import repo
from ledgermind.sources.binance_market import BinanceMarket, CoinInfo, SymbolRules
from ledgermind.universe.networks import chain_for_binance_network, normalize_address

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class TokenContract:
    """One pair's token on one chain: a future ``tokens`` row."""

    binance_symbol: str  # e.g. JUPUSDT
    base_asset: str  # e.g. JUP
    chain: str  # GeckoTerminal chain ID
    contract_address: str  # cleaned up (EVM lowercase)


class EmptyMappingError(Exception):
    """The mapping has no contracts at all, so it wasn't saved. The message is for people."""


@dataclass(frozen=True)
class TokenSave:
    """What saving a mapping did."""

    saved: int  # tokens added or refreshed
    switched_off: tuple[TokenContract, ...]  # tokens no longer in the mapping, sorted
    pools_switched_off: int  # pools of switched-off tokens


@dataclass(frozen=True)
class ContractMapping:
    """The result of one mapping run."""

    contracts: tuple[TokenContract, ...]  # sorted by symbol, then chain
    pair_count: int  # trading spot USDT pairs considered
    unmapped: tuple[str, ...]  # pairs with no contract on the allowed chains, sorted
    # Contracts dropped because several pairs claimed them: (chain, address, symbols).
    shared: tuple[tuple[str, str, tuple[str, ...]], ...]

    @property
    def mapped_pairs(self) -> tuple[str, ...]:
        """Pairs with at least one contract, sorted."""
        return tuple(sorted({c.binance_symbol for c in self.contracts}))


def map_contracts(
    pairs: Mapping[str, SymbolRules],
    coins: Mapping[str, CoinInfo],
    chains: Sequence[str],
) -> ContractMapping:
    """Map each pair to its contracts on ``chains`` (see the module docstring for the rules)."""
    allowed = frozenset(chains)
    found: list[TokenContract] = []
    missing = []
    for symbol in sorted(pairs):
        base = pairs[symbol].base_asset
        info = coins.get(base)
        if info is None:
            missing.append(base)
        else:
            found.extend(_from_binance(symbol, base, info, allowed))
    if missing:
        logger.warning(
            "Binance's coin list has no entry for %d traded coin(s), left unmapped: %s",
            len(missing),
            ", ".join(sorted(missing)),
        )

    contracts, shared = _drop_shared(dict.fromkeys(found))
    mapped = {c.binance_symbol for c in contracts}
    return ContractMapping(
        contracts=tuple(sorted(contracts, key=lambda c: (c.binance_symbol, c.chain))),
        pair_count=len(pairs),
        unmapped=tuple(sorted(set(pairs) - mapped)),
        shared=shared,
    )


def _from_binance(
    symbol: str, base: str, info: CoinInfo, allowed: frozenset[str]
) -> list[TokenContract]:
    contracts = []
    for network in info.networks:
        chain = chain_for_binance_network(network.network)
        if chain is None or chain not in allowed or not network.contract_address.strip():
            continue  # another chain, or the coin is native there
        address = normalize_address(chain, network.contract_address)
        if address is None:
            logger.warning(
                "Binance lists %s on %s with an unusable contract address %r; skipped",
                base,
                network.network,
                network.contract_address,
            )
            continue
        contracts.append(TokenContract(symbol, base, chain, address))
    return contracts


def _drop_shared(
    contracts: Iterable[TokenContract],
) -> tuple[list[TokenContract], tuple[tuple[str, str, tuple[str, ...]], ...]]:
    claims: dict[tuple[str, str], list[TokenContract]] = defaultdict(list)
    for contract in contracts:
        claims[(contract.chain, contract.contract_address)].append(contract)
    kept: list[TokenContract] = []
    shared = []
    for (chain, address), claimed in sorted(claims.items()):
        symbols = tuple(sorted({c.binance_symbol for c in claimed}))
        if len(symbols) == 1:
            kept.append(claimed[0])
            continue
        logger.warning(
            "Contract %s on %s is claimed by %s; skipped for all of them",
            address,
            chain,
            ", ".join(symbols),
        )
        shared.append((chain, address, symbols))
    return kept, tuple(shared)


async def fetch_token_contracts(settings: Settings, secrets: Secrets) -> ContractMapping:
    """Fetch Binance's coin list and trading pairs and map them.

    Raises ``BinanceError`` if Binance fails (``BinanceKeyMissingError`` before anything is sent).
    """
    async with BinanceMarket(
        settings.binance,
        api_key=secrets.binance_api_key,
        api_secret=secrets.binance_api_secret,
    ) as market:
        coins = await market.coin_networks()  # first: fails before any call without a key
        pairs = await market.exchange_info()

    mapping = map_contracts(pairs, coins, settings.universe.chains)
    logger.info(
        "Mapped %d of %d trading spot USDT pairs to %d contracts on %s",
        len(mapping.mapped_pairs),
        mapping.pair_count,
        len(mapping.contracts),
        ", ".join(settings.universe.chains),
    )
    return mapping


def save_token_contracts(
    conn: sqlite3.Connection, mapping: ContractMapping, updated_at: datetime
) -> TokenSave:
    """Make ``tokens`` match the mapping (rule 5) in one transaction; return what changed.

    Existing rows for the same (chain, contract) are updated, never duplicated. Raises
    ``EmptyMappingError`` (changing nothing) if the mapping has no contracts.
    """
    if not mapping.contracts:
        raise EmptyMappingError(
            "Binance's coin list mapped no contracts on the configured chains; "
            "tokens were left as they were"
        )
    wanted = {(c.chain, c.contract_address) for c in mapping.contracts}
    conn.execute("BEGIN")
    try:
        gone = [
            token
            for token in repo.all_active_tokens(conn)
            if (token.chain, token.contract_address) not in wanted
        ]
        for contract in mapping.contracts:
            repo.upsert_token(
                conn,
                binance_symbol=contract.binance_symbol,
                base_asset=contract.base_asset,
                chain=contract.chain,
                contract_address=contract.contract_address,
                updated_at=updated_at,
            )
        repo.deactivate_tokens(conn, [token.id for token in gone], updated_at=updated_at)
        pools_switched_off = repo.deactivate_pools_of_inactive_tokens(conn, updated_at=updated_at)
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")
    switched_off = sorted(
        (TokenContract(t.binance_symbol, t.base_asset, t.chain, t.contract_address) for t in gone),
        key=lambda c: (c.binance_symbol, c.chain, c.contract_address),
    )
    if switched_off:
        logger.info(
            "Switched off %d token(s) no longer in Binance's list: %s",
            len(switched_off),
            ", ".join(f"{c.binance_symbol} ({c.chain})" for c in switched_off),
        )
    return TokenSave(
        saved=len(mapping.contracts),
        switched_off=tuple(switched_off),
        pools_switched_off=pools_switched_off,
    )


def format_mapping(mapping: ContractMapping, chains: Sequence[str], save: TokenSave) -> str:
    """A short report of a mapping run, for the ``map-tokens`` command."""
    lines = [
        f"Coin -> contract mapping on {', '.join(chains)}",
        f"{len(mapping.mapped_pairs)} of {mapping.pair_count} trading spot USDT pairs mapped; "
        f"{save.saved} contracts saved to the tokens table, {len(save.switched_off)} switched off "
        f"({save.pools_switched_off} of their pools too).",
        "",
        "CHAIN        CONTRACTS",
    ]
    for chain in chains:
        count = sum(1 for c in mapping.contracts if c.chain == chain)
        lines.append(f"{chain:<12} {count}")
    if mapping.unmapped:
        lines.append("")
        lines.extend(
            _wrapped(
                f"Without a contract on these chains ({len(mapping.unmapped)}): "
                + ", ".join(mapping.unmapped)
            )
        )
    if mapping.shared:
        lines.append("")
        lines.append(f"Skipped, one contract claimed by several pairs ({len(mapping.shared)}):")
        lines.extend(
            f"  {chain} {address}: {', '.join(symbols)}"
            for chain, address, symbols in mapping.shared
        )
    if save.switched_off:
        lines.append("")
        lines.extend(
            _wrapped(
                f"Switched off, no longer in Binance's list ({len(save.switched_off)}): "
                + ", ".join(f"{c.binance_symbol} ({c.chain})" for c in save.switched_off)
            )
        )
    return "\n".join(lines)


def _wrapped(text: str) -> list[str]:
    return textwrap.wrap(text, width=100, subsequent_indent="  ", break_on_hyphens=False)
