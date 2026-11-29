"""Binance network names to GeckoTerminal chain IDs, and address clean-up."""

import pytest

from ledgermind.universe.networks import (
    DEFAULT_CHAINS,
    SUPPORTED_CHAINS,
    chain_for_binance_network,
    normalize_address,
)

PEPE_CHECKSUM = "0x6982508145454Ce325dDbE47a25d4ec3d2311933"
PEPE_LOWER = "0x6982508145454ce325ddbe47a25d4ec3d2311933"
JUP_SOLANA = "JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN"


# --- Binance network names -------------------------------------------------------------


@pytest.mark.parametrize(
    ("network", "chain"),
    [
        ("ETH", "eth"),
        ("BSC", "bsc"),
        ("SOL", "solana"),
        ("BASE", "base"),
        ("ARBITRUM", "arbitrum"),
        ("MATIC", "polygon_pos"),
        ("OPTIMISM", "optimism"),
        ("AVAXC", "avax"),
    ],
)
def test_binance_network_names_map_to_geckoterminal_chains(network: str, chain: str) -> None:
    assert chain_for_binance_network(network) == chain


@pytest.mark.parametrize(
    "network", ["BTC", "SEGWITBTC", "OPBNB", "ZKSYNCERA", "STARKNET", "TRX", "BNB", "", "ETH2"]
)
def test_unknown_binance_networks_map_to_nothing(network: str) -> None:
    assert chain_for_binance_network(network) is None


def test_binance_network_names_ignore_case_and_spaces() -> None:
    assert chain_for_binance_network(" bsc ") == "bsc"


# --- the chain list --------------------------------------------------------------------


def test_default_chains_are_the_big_five() -> None:
    assert DEFAULT_CHAINS == ("bsc", "eth", "solana", "base", "arbitrum")


def test_every_mapped_chain_is_supported() -> None:
    assert set(DEFAULT_CHAINS) <= SUPPORTED_CHAINS
    binance = {chain_for_binance_network(n) for n in ("ETH", "BSC", "SOL", "BASE", "ARBITRUM")}
    assert binance == set(DEFAULT_CHAINS)
    supported = SUPPORTED_CHAINS
    assert supported == {
        "eth",
        "bsc",
        "solana",
        "base",
        "arbitrum",
        "polygon_pos",
        "optimism",
        "avax",
    }


# --- addresses -------------------------------------------------------------------------


@pytest.mark.parametrize("chain", ["eth", "bsc", "base", "arbitrum", "polygon_pos"])
def test_evm_addresses_are_lowercased(chain: str) -> None:
    """GeckoTerminal uses lowercase; checksum case would never match its pool data."""
    assert normalize_address(chain, PEPE_CHECKSUM) == PEPE_LOWER


def test_surrounding_spaces_are_removed() -> None:
    assert normalize_address("eth", f"  {PEPE_LOWER}\n") == PEPE_LOWER


def test_solana_addresses_keep_their_case() -> None:
    """Solana addresses are case-sensitive: lowercasing one makes it a different address."""
    assert normalize_address("solana", JUP_SOLANA) == JUP_SOLANA


@pytest.mark.parametrize(
    "address",
    [
        "",
        "   ",
        "0x",
        "0x6982508145454ce325ddbe47a25d4ec3d231193",  # 39 hex digits
        "0x6982508145454ce325ddbe47a25d4ec3d23119333",  # 41 hex digits
        "0x6982508145454ce325ddbe47a25d4ec3d231193g",  # not hex
        "6982508145454ce325ddbe47a25d4ec3d2311933ab",  # no 0x
        "0x0000000000000000000000000000000000000000",  # the zero address
        JUP_SOLANA,
        "0x49d36570d4e46f48e99674bd3fcc84644ddd6b96f7c741b1562b82f9e004dc7",  # StarkNet length
    ],
)
def test_bad_evm_addresses_are_rejected(address: str) -> None:
    assert normalize_address("eth", address) is None


@pytest.mark.parametrize(
    "address",
    [
        "",
        PEPE_LOWER,  # has 0 and x, which base58 doesn't use
        "JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvC0",  # 0 is not base58
        "JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCI",  # I is not base58
        "JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCl",  # l is not base58
    ],
)
def test_bad_solana_addresses_are_rejected(address: str) -> None:
    assert normalize_address("solana", address) is None


@pytest.mark.parametrize("length", [31, 45])
def test_solana_addresses_of_the_wrong_length_are_rejected(length: int) -> None:
    assert normalize_address("solana", "1" + "J" * (length - 1)) is None


@pytest.mark.parametrize("length", [32, 44])
def test_solana_addresses_of_32_to_44_characters_are_accepted(length: int) -> None:
    address = "1" + "J" * (length - 1)
    assert normalize_address("solana", address) == address


def test_an_unsupported_chain_is_an_error() -> None:
    with pytest.raises(ValueError, match="tron"):
        normalize_address("tron", "TXYZ")
