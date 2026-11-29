"""Blockchain names: Binance's network names mapped to GeckoTerminal chain IDs.

GeckoTerminal's IDs are the ones stored in the database (``tokens.chain``, ``pools.chain``), since
pools and trades come from GeckoTerminal. Also cleans up contract addresses so the same token is
always written the same way.
"""

import re

# Binance network name (``capital/config/getall``) -> GeckoTerminal chain ID.
_BINANCE_NETWORKS: dict[str, str] = {
    "ETH": "eth",
    "BSC": "bsc",
    "SOL": "solana",
    "BASE": "base",
    "ARBITRUM": "arbitrum",
    "MATIC": "polygon_pos",
    "OPTIMISM": "optimism",
    "AVAXC": "avax",
}

SUPPORTED_CHAINS: frozenset[str] = frozenset(_BINANCE_NETWORKS.values())
# BNB Chain, Ethereum, Solana, Base, Arbitrum.
DEFAULT_CHAINS: tuple[str, ...] = ("bsc", "eth", "solana", "base", "arbitrum")

_SOLANA = "solana"
_EVM_ADDRESS = re.compile(r"0x[0-9a-fA-F]{40}")
_EVM_ZERO_ADDRESS = "0x" + "0" * 40
_SOLANA_ADDRESS = re.compile(r"[1-9A-HJ-NP-Za-km-z]{32,44}")  # base58: no 0, O, I or l

assert set(DEFAULT_CHAINS) <= SUPPORTED_CHAINS


def chain_for_binance_network(network: str) -> str | None:
    """GeckoTerminal chain ID for a Binance network name (e.g. ``BSC`` -> ``bsc``), or ``None``."""
    return _BINANCE_NETWORKS.get(network.strip().upper())


def normalize_address(chain: str, address: str) -> str | None:
    """``address`` as stored for ``chain``, or ``None`` if it isn't a valid address there.

    EVM addresses (every supported chain except Solana) are lowercased: case is only a checksum
    there, and GeckoTerminal uses lowercase. Solana addresses are case-sensitive and kept as is.
    """
    if chain not in SUPPORTED_CHAINS:
        raise ValueError(f"unsupported chain {chain!r}")
    text = address.strip()
    if chain == _SOLANA:
        return text if _SOLANA_ADDRESS.fullmatch(text) else None
    if not _EVM_ADDRESS.fullmatch(text):
        return None
    text = text.lower()
    return None if text == _EVM_ZERO_ADDRESS else text
