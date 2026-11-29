"""Coin -> contract mapping: the rules, fetching from Binance, and saving to ``tokens``.

The rules are plain functions tested with hand-made data; fetching is tested against a fake
Binance on localhost.
"""

import asyncio
import logging
import sqlite3
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr

from fake_binance import FakeBinance, load_fixture
from ledgermind.config import BinanceSettings, Secrets, Settings, UniverseSettings
from ledgermind.db import repo
from ledgermind.db.migrate import open_database
from ledgermind.sources.binance_market import (
    BinanceKeyMissingError,
    BinanceUnavailableError,
    CoinInfo,
    CoinNetwork,
    SymbolRules,
)
from ledgermind.universe.contracts import (
    ContractMapping,
    EmptyMappingError,
    TokenContract,
    TokenSave,
    fetch_token_contracts,
    map_contracts,
    save_token_contracts,
)

BIG_FIVE = ("bsc", "eth", "solana", "base", "arbitrum")
EXCHANGE_INFO = "/api/v3/exchangeInfo"
COIN_LIST = "/sapi/v1/capital/config/getall"
LOGGER = "ledgermind.universe.contracts"

PEPE_ETH = "0x6982508145454ce325ddbe47a25d4ec3d2311933"
PEPE_ETH_CHECKSUM = "0x6982508145454Ce325dDbE47a25d4ec3d2311933"
JUP_SOL = "JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN"
BTCB_BSC = "0x7130d2a12b9bcbfae4f2634d864a1ee1ce3ead9c"
BBTC_ETH = "0x9be89d2a4cd102d8fecc6bf9da793be995c22541"
ADDR_A = "0x" + "a1" * 20
ADDR_B = "0x" + "b2" * 20

T0 = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)


def rules(*symbols: str) -> dict[str, SymbolRules]:
    """Trading spot USDT pairs, as ``exchange_info()`` returns them."""
    return {
        symbol: SymbolRules(
            symbol=symbol,
            base_asset=symbol.removesuffix("USDT"),
            quote_asset="USDT",
            min_notional_usdt=Decimal(5),
            apply_min_to_market=True,
            step_size=Decimal("0.01"),
            min_qty=Decimal("0.01"),
            max_qty=Decimal(1000000),
        )
        for symbol in symbols
    }


def coin(name: str, *networks: tuple[str, str], coin_name: str | None = None) -> CoinInfo:
    return CoinInfo(
        coin=name,
        name=coin_name or name.title(),
        networks=tuple(CoinNetwork(network, address) for network, address in networks),
    )


def coins(*infos: CoinInfo) -> dict[str, CoinInfo]:
    return {info.coin: info for info in infos}


def contract(symbol: str, chain: str, address: str) -> TokenContract:
    return TokenContract(
        binance_symbol=symbol,
        base_asset=symbol.removesuffix("USDT"),
        chain=chain,
        contract_address=address,
    )


def mapped(
    pairs: dict[str, SymbolRules],
    binance: dict[str, CoinInfo],
    chains: Sequence[str] = BIG_FIVE,
) -> ContractMapping:
    return map_contracts(pairs, binance, chains)


# --- rule 1: every contract on an allowed chain is kept --------------------------------


def test_a_contract_on_an_allowed_chain_is_mapped() -> None:
    result = mapped(rules("JUPUSDT"), coins(coin("JUP", ("SOL", JUP_SOL))))

    assert result.contracts == (contract("JUPUSDT", "solana", JUP_SOL),)
    assert result.unmapped == ()


def test_evm_addresses_are_stored_in_lowercase() -> None:
    result = mapped(rules("PEPEUSDT"), coins(coin("PEPE", ("ETH", PEPE_ETH_CHECKSUM))))

    assert result.contracts == (contract("PEPEUSDT", "eth", PEPE_ETH),)


def test_a_coin_on_several_allowed_chains_gets_one_row_per_chain() -> None:
    """Keep them all: pool liquidity (a later step) picks which ones to watch."""
    btc = coin("BTC", ("BSC", BTCB_BSC), ("BTC", ""), ("ETH", BBTC_ETH), ("LIGHTNING", ""))

    result = mapped(rules("BTCUSDT"), coins(btc))

    assert result.contracts == (
        contract("BTCUSDT", "bsc", BTCB_BSC),
        contract("BTCUSDT", "eth", BBTC_ETH),
    )


def test_contracts_on_chains_not_in_the_config_are_dropped() -> None:
    btc = coin("BTC", ("BSC", BTCB_BSC), ("ETH", BBTC_ETH))

    result = mapped(rules("BTCUSDT"), coins(btc), chains=("eth",))

    assert result.contracts == (contract("BTCUSDT", "eth", BBTC_ETH),)


def test_a_wider_chain_list_picks_up_more_networks() -> None:
    usdc = coin("USDC", ("MATIC", ADDR_A), ("OPTIMISM", ADDR_B))

    assert mapped(rules("USDCUSDT"), coins(usdc)).contracts == ()
    wider = mapped(rules("USDCUSDT"), coins(usdc), chains=("polygon_pos", "optimism"))
    assert {c.chain for c in wider.contracts} == {"polygon_pos", "optimism"}


def test_native_and_unknown_networks_are_ignored() -> None:
    eth = coin(
        "ETH",
        ("ETH", ""),
        ("BASE", ""),
        ("STARKNET", "0x49d36570d4e46f48e99674bd3fcc84644ddd6b96f7c741b1562b82f9e004dc7"),
        ("BSC", ADDR_A),
    )

    result = mapped(rules("ETHUSDT"), coins(eth))

    assert result.contracts == (contract("ETHUSDT", "bsc", ADDR_A),)


def test_a_bad_address_is_dropped_with_a_warning(caplog: pytest.LogCaptureFixture) -> None:
    bad = coin("BAD", ("ETH", "0x1234"), ("BSC", ADDR_A))

    result = mapped(rules("BADUSDT"), coins(bad))

    assert result.contracts == (contract("BADUSDT", "bsc", ADDR_A),)
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("BAD" in w and "0x1234" in w for w in warnings)


def test_only_trading_usdt_pairs_are_mapped() -> None:
    """Coins on Binance's list without a trading USDT pair (here BNB) are left out."""
    binance = coins(coin("JUP", ("SOL", JUP_SOL)), coin("BNB", ("ETH", ADDR_A)))

    result = mapped(rules("JUPUSDT"), binance)

    assert {c.binance_symbol for c in result.contracts} == {"JUPUSDT"}


def test_the_same_contract_listed_twice_for_one_coin_is_kept_once() -> None:
    twice = coin("TWO", ("ETH", ADDR_A), ("ETH", ADDR_A.upper().replace("0X", "0x")))

    result = mapped(rules("TWOUSDT"), coins(twice))

    assert result.contracts == (contract("TWOUSDT", "eth", ADDR_A),)


def test_the_same_address_on_two_chains_is_two_rows() -> None:
    same = coin("ICP", ("ETH", ADDR_A), ("BASE", ADDR_A))

    result = mapped(rules("ICPUSDT"), coins(same))

    assert [c.chain for c in result.contracts] == ["base", "eth"]


def test_results_are_sorted_by_symbol_then_chain() -> None:
    binance = coins(
        coin("ZED", ("SOL", JUP_SOL)),
        coin("ABC", ("ETH", ADDR_A), ("BSC", ADDR_B)),
    )

    result = mapped(rules("ZEDUSDT", "ABCUSDT"), binance)

    assert [(c.binance_symbol, c.chain) for c in result.contracts] == [
        ("ABCUSDT", "bsc"),
        ("ABCUSDT", "eth"),
        ("ZEDUSDT", "solana"),
    ]


def test_the_mapping_counts_pairs_and_lists_the_unmapped_ones() -> None:
    binance = coins(coin("JUP", ("SOL", JUP_SOL)), coin("ICP", ("ICP", "")))

    result = mapped(rules("JUPUSDT", "ICPUSDT"), binance)

    assert result.pair_count == 2
    assert result.mapped_pairs == ("JUPUSDT",)
    assert result.unmapped == ("ICPUSDT",)


# --- Binance is the only source -------------------------------------------------------


def test_a_coin_binance_lists_without_a_contract_stays_unmapped() -> None:
    """Binance listing a coin with native networks only is the official 'no contract here'."""
    result = mapped(rules("ICPUSDT"), coins(coin("ICP", ("ICP", ""))))

    assert result.contracts == ()
    assert result.unmapped == ("ICPUSDT",)


def test_a_coin_missing_from_binances_list_stays_unmapped_with_a_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    binance = coins(coin("JUP", ("SOL", JUP_SOL)))

    result = mapped(rules("JUPUSDT", "NEWUSDT", "OLDUSDT"), binance)

    assert result.mapped_pairs == ("JUPUSDT",)
    assert result.unmapped == ("NEWUSDT", "OLDUSDT")
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "NEW, OLD" in warnings[0]


def test_no_warning_when_every_coin_is_on_binances_list(
    caplog: pytest.LogCaptureFixture,
) -> None:
    mapped(rules("JUPUSDT"), coins(coin("JUP", ("SOL", JUP_SOL))))

    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


# --- rule 5: two coins claiming one contract are both skipped --------------------------


def test_two_coins_claiming_the_same_contract_are_both_skipped(
    caplog: pytest.LogCaptureFixture,
) -> None:
    binance = coins(
        coin("AAA", ("ETH", ADDR_A), ("BSC", ADDR_B)),
        coin("BBB", ("ETH", ADDR_A.upper().replace("0X", "0x"))),
        coin("JUP", ("SOL", JUP_SOL)),
    )

    result = mapped(rules("AAAUSDT", "BBBUSDT", "JUPUSDT"), binance)

    assert result.contracts == (
        contract("AAAUSDT", "bsc", ADDR_B),
        contract("JUPUSDT", "solana", JUP_SOL),
    )
    assert result.shared == (("eth", ADDR_A, ("AAAUSDT", "BBBUSDT")),)
    assert result.unmapped == ("BBBUSDT",)
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("AAAUSDT" in w and "BBBUSDT" in w and ADDR_A in w for w in warnings)


# --- fetching from Binance ------------------------------------------------------------


def settings_for(binance: FakeBinance) -> Settings:
    return Settings(
        binance=BinanceSettings(base_url=binance.base_url),
        universe=UniverseSettings(chains=BIG_FIVE),
    )


def secrets() -> Secrets:
    return Secrets.model_construct(
        binance_api_key=SecretStr("k-123"), binance_api_secret=SecretStr("s-456")
    )


def fetch(settings: Settings, keys: Secrets) -> ContractMapping:
    return asyncio.run(fetch_token_contracts(settings, keys))


def test_fetch_maps_the_binance_pairs(fake_binance: FakeBinance) -> None:
    fake_binance.reply(EXCHANGE_INFO, fixture="binance/exchange_info.json")
    fake_binance.reply(COIN_LIST, fixture="binance/capital_config_getall.json")

    result = fetch(settings_for(fake_binance), secrets())

    assert result.pair_count == 5
    assert result.mapped_pairs == ("BTCUSDT", "ETHUSDT", "JUPUSDT", "PEPEUSDT", "SOLUSDT")
    assert len(result.contracts) == 6
    assert contract("JUPUSDT", "solana", JUP_SOL) in result.contracts
    assert contract("PEPEUSDT", "eth", PEPE_ETH) in result.contracts
    assert {c.chain for c in result.contracts if c.binance_symbol == "BTCUSDT"} == {"bsc", "eth"}


def test_fetch_leaves_a_coin_missing_from_binances_list_unmapped(
    fake_binance: FakeBinance,
) -> None:
    coin_list = [
        c for c in load_fixture("binance/capital_config_getall.json") if c["coin"] != "PEPE"
    ]
    fake_binance.reply(EXCHANGE_INFO, fixture="binance/exchange_info.json")
    fake_binance.reply(COIN_LIST, coin_list)

    result = fetch(settings_for(fake_binance), secrets())

    assert result.mapped_pairs == ("BTCUSDT", "ETHUSDT", "JUPUSDT", "SOLUSDT")
    assert result.unmapped == ("PEPEUSDT",)


def test_when_binance_fails_the_error_is_raised(fake_binance: FakeBinance) -> None:
    fake_binance.reply(EXCHANGE_INFO, fixture="binance/exchange_info.json")
    fake_binance.reply(COIN_LIST, {"code": -1001, "msg": "Internal error."}, status=503)

    with pytest.raises(BinanceUnavailableError):
        fetch(settings_for(fake_binance), secrets())


def test_without_a_binance_key_nothing_is_fetched(fake_binance: FakeBinance) -> None:
    with pytest.raises(BinanceKeyMissingError):
        fetch(settings_for(fake_binance), Secrets.model_construct())

    assert fake_binance.requests == []


def test_fetch_uses_the_configured_chains(fake_binance: FakeBinance) -> None:
    fake_binance.reply(EXCHANGE_INFO, fixture="binance/exchange_info.json")
    fake_binance.reply(COIN_LIST, fixture="binance/capital_config_getall.json")
    settings = settings_for(fake_binance).model_copy(
        update={"universe": UniverseSettings(chains=("solana",))}
    )

    result = fetch(settings, secrets())

    assert result.contracts == (contract("JUPUSDT", "solana", JUP_SOL),)


# --- saving to the tokens table --------------------------------------------------------


@pytest.fixture
def db(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    conn = open_database(tmp_path / "ledgermind.db")
    yield conn
    conn.close()


def token_rows(conn: sqlite3.Connection) -> list[tuple[Any, ...]]:
    return conn.execute(
        "SELECT binance_symbol, base_asset, chain, contract_address, decimals, active, updated_at "
        "FROM tokens ORDER BY binance_symbol, chain"
    ).fetchall()


def mapping_of(*contracts: TokenContract) -> ContractMapping:
    return ContractMapping(
        contracts=contracts,
        pair_count=len({c.binance_symbol for c in contracts}),
        unmapped=(),
        shared=(),
    )


def test_save_writes_one_tokens_row_per_contract(db: sqlite3.Connection) -> None:
    result = save_token_contracts(
        db,
        mapping_of(contract("BTCUSDT", "bsc", BTCB_BSC), contract("JUPUSDT", "solana", JUP_SOL)),
        T0,
    )

    assert result == TokenSave(saved=2, switched_off=(), pools_switched_off=0)
    assert token_rows(db) == [
        ("BTCUSDT", "BTC", "bsc", BTCB_BSC, None, 1, repo.to_db_time(T0)),
        ("JUPUSDT", "JUP", "solana", JUP_SOL, None, 1, repo.to_db_time(T0)),
    ]


def test_saving_again_updates_rows_instead_of_adding_duplicates(db: sqlite3.Connection) -> None:
    mapping = mapping_of(contract("JUPUSDT", "solana", JUP_SOL))
    save_token_contracts(db, mapping, T0)

    save_token_contracts(db, mapping, T0 + timedelta(days=1))

    assert token_rows(db) == [
        ("JUPUSDT", "JUP", "solana", JUP_SOL, None, 1, repo.to_db_time(T0 + timedelta(days=1)))
    ]


def test_a_failed_save_writes_nothing(
    db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = 0
    real_upsert = repo.upsert_token

    def failing_upsert(*args: Any, **kwargs: Any) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise sqlite3.OperationalError("disk I/O error")
        real_upsert(*args, **kwargs)

    monkeypatch.setattr(repo, "upsert_token", failing_upsert)

    with pytest.raises(sqlite3.OperationalError):
        save_token_contracts(
            db,
            mapping_of(
                contract("BTCUSDT", "bsc", BTCB_BSC), contract("JUPUSDT", "solana", JUP_SOL)
            ),
            T0,
        )

    assert token_rows(db) == []
    assert not db.in_transaction


# --- switching off tokens that are gone ------------------------------------------------

LATER = T0 + timedelta(days=1)
JUP_POOL = "C8Gr6AUuq9hEdSYJzoEpNcdjpojPZwqG5MtQbeouNNwg"
PEPE_POOL = "0x" + "c3" * 20


def add_pool(conn: sqlite3.Connection, chain: str, token_address: str, pool_address: str) -> None:
    [token_id] = conn.execute(
        "SELECT id FROM tokens WHERE chain = ? AND contract_address = ?", (chain, token_address)
    ).fetchone()
    repo.upsert_pool(
        conn,
        token_id=token_id,
        chain=chain,
        pool_address=pool_address,
        dex="some-dex",
        liquidity_usd=Decimal(1_000_000),
        updated_at=T0,
    )


def pool_rows(conn: sqlite3.Connection) -> list[tuple[Any, ...]]:
    return conn.execute(
        "SELECT pool_address, active, updated_at FROM pools ORDER BY pool_address"
    ).fetchall()


JUP_ROW = contract("JUPUSDT", "solana", JUP_SOL)
PEPE_ROW = contract("PEPEUSDT", "eth", PEPE_ETH)


def test_a_token_missing_from_the_new_mapping_is_switched_off(db: sqlite3.Connection) -> None:
    save_token_contracts(db, mapping_of(JUP_ROW, PEPE_ROW), T0)

    result = save_token_contracts(db, mapping_of(JUP_ROW), LATER)

    assert result == TokenSave(saved=1, switched_off=(PEPE_ROW,), pools_switched_off=0)
    assert token_rows(db) == [
        ("JUPUSDT", "JUP", "solana", JUP_SOL, None, 1, repo.to_db_time(LATER)),
        ("PEPEUSDT", "PEPE", "eth", PEPE_ETH, None, 0, repo.to_db_time(LATER)),
    ]


def test_the_pools_of_a_switched_off_token_are_switched_off(db: sqlite3.Connection) -> None:
    save_token_contracts(db, mapping_of(JUP_ROW, PEPE_ROW), T0)
    add_pool(db, "solana", JUP_SOL, JUP_POOL)
    add_pool(db, "eth", PEPE_ETH, PEPE_POOL)

    result = save_token_contracts(db, mapping_of(JUP_ROW), LATER)

    assert result.pools_switched_off == 1
    assert pool_rows(db) == [
        (PEPE_POOL, 0, repo.to_db_time(LATER)),
        (JUP_POOL, 1, repo.to_db_time(T0)),
    ]


def test_a_token_on_a_chain_no_longer_mapped_is_switched_off(db: sqlite3.Connection) -> None:
    # e.g. "eth" was taken out of [universe] chains: the new mapping has nothing on it.
    save_token_contracts(db, mapping_of(JUP_ROW, PEPE_ROW), T0)

    result = save_token_contracts(db, mapping_of(JUP_ROW), LATER)

    assert result.switched_off == (PEPE_ROW,)


def test_a_switched_off_token_that_comes_back_is_switched_on_again(
    db: sqlite3.Connection,
) -> None:
    save_token_contracts(db, mapping_of(JUP_ROW, PEPE_ROW), T0)
    save_token_contracts(db, mapping_of(JUP_ROW), T0 + timedelta(hours=1))

    result = save_token_contracts(db, mapping_of(JUP_ROW, PEPE_ROW), LATER)

    assert result.switched_off == ()
    assert [row[5] for row in token_rows(db)] == [1, 1]
    assert len(token_rows(db)) == 2


def test_tokens_already_switched_off_are_not_counted_again(db: sqlite3.Connection) -> None:
    save_token_contracts(db, mapping_of(JUP_ROW, PEPE_ROW), T0)
    save_token_contracts(db, mapping_of(JUP_ROW), T0 + timedelta(hours=1))

    result = save_token_contracts(db, mapping_of(JUP_ROW), LATER)

    assert result == TokenSave(saved=1, switched_off=(), pools_switched_off=0)
    assert token_rows(db)[1][6] == repo.to_db_time(T0 + timedelta(hours=1))


def test_an_empty_mapping_is_refused_and_changes_nothing(db: sqlite3.Connection) -> None:
    save_token_contracts(db, mapping_of(JUP_ROW, PEPE_ROW), T0)
    add_pool(db, "solana", JUP_SOL, JUP_POOL)
    before = (token_rows(db), pool_rows(db))

    with pytest.raises(EmptyMappingError, match="no contracts"):
        save_token_contracts(db, mapping_of(), LATER)

    assert (token_rows(db), pool_rows(db)) == before
    assert not db.in_transaction


def test_a_failed_switch_off_rolls_back_the_whole_save(
    db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    save_token_contracts(db, mapping_of(JUP_ROW, PEPE_ROW), T0)
    add_pool(db, "eth", PEPE_ETH, PEPE_POOL)
    before = (token_rows(db), pool_rows(db))

    def failing(*args: Any, **kwargs: Any) -> int:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(repo, "deactivate_pools_of_inactive_tokens", failing)

    with pytest.raises(sqlite3.OperationalError):
        save_token_contracts(db, mapping_of(JUP_ROW), LATER)

    assert (token_rows(db), pool_rows(db)) == before
    assert not db.in_transaction
