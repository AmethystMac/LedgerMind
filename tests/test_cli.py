"""The command line: ``run``, ``status``, ``market``, ``map-tokens``, ``find-pools`` and ``fx``."""

import logging
import signal
import sqlite3
import subprocess
import sys
import time
from collections.abc import Iterator
from logging.handlers import RotatingFileHandler
from pathlib import Path

import pytest

from fake_binance import FakeBinance, load_fixture
from ledgermind import __version__, app
from ledgermind.cli import main
from ledgermind.db.migrate import open_database
from ledgermind.db.repo import finish_job_run, start_job_run, upsert_token
from ledgermind.jobs import utc_now

TIMEOUT = 10.0
POSIX_ONLY = pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")


@pytest.fixture(autouse=True)
def _restore_root_logger() -> Iterator[None]:
    """The CLI sets up logging; undo it and close its files after each test."""
    root = logging.getLogger()
    handlers_before = list(root.handlers)
    level_before = root.level
    yield
    for handler in list(root.handlers):
        if handler not in handlers_before:
            root.removeHandler(handler)
            handler.close()
    root.setLevel(level_before)


@pytest.fixture
def paths(tmp_path: Path) -> dict[str, Path]:
    config_path = tmp_path / "config.toml"
    config_path.write_text('mode = "paper"\n', encoding="utf-8")
    return {
        "config_path": config_path,
        "env_path": tmp_path / ".env",
        "db_path": tmp_path / "data" / "ledgermind.db",
        "log_dir": tmp_path / "logs",
    }


# --- choosing a command ----------------------------------------------------------------


def test_run_starts_the_app_with_the_given_paths(
    paths: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[Path, ...]] = []
    monkeypatch.setattr(app, "main", lambda *args: calls.append(args))

    code = main(["run"], **paths)

    assert code == 0
    assert calls == [(paths["config_path"], paths["env_path"], paths["db_path"], paths["log_dir"])]


def test_run_passes_on_the_apps_exit(
    paths: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    def failing(*_args: Path) -> None:
        raise SystemExit(1)

    monkeypatch.setattr(app, "main", failing)

    with pytest.raises(SystemExit) as excinfo:
        main(["run"], **paths)

    assert excinfo.value.code == 1


def test_no_command_prints_help_and_exits_2(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([]) == 2

    err = capsys.readouterr().err
    assert "run" in err
    assert "status" in err
    assert "market" in err


def test_unknown_command_exits_2(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["yolo"])

    assert excinfo.value.code == 2
    assert "yolo" in capsys.readouterr().err


def test_help_names_the_program(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["--help"])

    assert excinfo.value.code == 0
    out = capsys.readouterr().out
    assert out.startswith("usage: ledgermind")


def test_version(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["--version"])

    assert excinfo.value.code == 0
    assert __version__ in capsys.readouterr().out


# --- status ----------------------------------------------------------------------------


def test_status_prints_the_report_on_stdout(
    paths: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    conn = open_database(paths["db_path"])
    run_id = start_job_run(conn, "heartbeat", utc_now())
    finish_job_run(conn, run_id, utc_now(), ok=True, items_processed=0)
    conn.close()

    code = main(["status"], **paths)

    assert code == 0
    out = capsys.readouterr().out
    assert "paper" in out
    assert str(paths["db_path"]) in out
    assert "Last heartbeat:  never" not in out
    assert "heartbeat" in out


def test_status_does_not_open_the_log_file(paths: dict[str, Path]) -> None:
    open_database(paths["db_path"]).close()

    assert main(["status"], **paths) == 0

    assert not paths["log_dir"].exists()
    assert not any(
        isinstance(handler, RotatingFileHandler) for handler in logging.getLogger().handlers
    )


def test_status_without_database_exits_1_with_message(
    paths: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    code = main(["status"], **paths)

    assert code == 1
    captured = capsys.readouterr()
    assert str(paths["db_path"]) in captured.err
    assert captured.out == ""
    assert not paths["db_path"].exists()


@pytest.mark.parametrize("command", ["run", "status", "market", "find-pools", "fx"])
def test_bad_config_exits_with_message(paths: dict[str, Path], command: str) -> None:
    paths["config_path"].write_text('mode = "yolo"\n', encoding="utf-8")

    with pytest.raises(SystemExit) as excinfo:
        main([command], **paths)

    assert isinstance(excinfo.value.code, str)
    assert "mode" in excinfo.value.code
    assert not paths["log_dir"].exists()


# --- market (live smoke check of the Binance client) ------------------------------------

EXCHANGE_INFO = "/api/v3/exchangeInfo"
BOOK_TICKER = "/api/v3/ticker/bookTicker"


@pytest.fixture
def market_paths(paths: dict[str, Path], fake_binance: FakeBinance) -> dict[str, Path]:
    paths["config_path"].write_text(
        f'mode = "paper"\n[binance]\nbase_url = "{fake_binance.base_url}"\n', encoding="utf-8"
    )
    return paths


def five_pair_quotes() -> list[dict[str, str]]:
    prices = {
        "BTCUSDT": ("59278.02", "59278.03"),
        "ETHUSDT": ("1650.47", "1650.48"),
        "SOLUSDT": ("71.23", "71.24"),
        "JUPUSDT": ("0.1901", "0.1902"),
        "PEPEUSDT": ("0.00000331", "0.00000332"),
    }
    return [
        {"symbol": s, "bidPrice": b, "bidQty": "1", "askPrice": a, "askQty": "1"}
        for s, (b, a) in prices.items()
    ]


def test_market_prints_bid_ask_and_min_order_for_five_pairs(
    market_paths: dict[str, Path], fake_binance: FakeBinance, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_binance.reply(EXCHANGE_INFO, fixture="binance/exchange_info.json")
    fake_binance.reply(BOOK_TICKER, five_pair_quotes())

    code = main(["market"], **market_paths)

    assert code == 0
    lines = capsys.readouterr().out.splitlines()
    btc = next(line for line in lines if line.startswith("BTCUSDT"))
    assert "59278.02" in btc
    assert "59278.03" in btc
    assert "5 USDT" in btc
    assert "0.00001" in btc
    pepe = next(line for line in lines if line.startswith("PEPEUSDT"))
    assert "1 USDT" in pepe
    for symbol in ("ETHUSDT", "SOLUSDT", "JUPUSDT"):
        assert any(line.startswith(symbol) and "5 USDT" in line for line in lines)
    assert any("5 trading spot USDT pairs" in line for line in lines)
    [quotes] = fake_binance.requests_to(BOOK_TICKER)
    assert quotes.query == {"symbols": '["BTCUSDT","ETHUSDT","SOLUSDT","JUPUSDT","PEPEUSDT"]'}


def test_market_with_chosen_pairs(
    market_paths: dict[str, Path], fake_binance: FakeBinance, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_binance.reply(EXCHANGE_INFO, fixture="binance/exchange_info.json")
    fake_binance.reply(BOOK_TICKER, fixture="binance/book_ticker_btcusdt.json")

    code = main(["market", "btcusdt", "ETHBTC"], **market_paths)

    assert code == 0
    out = capsys.readouterr().out
    assert "59278.02" in out
    assert any(
        line.startswith("ETHBTC") and "not a trading spot USDT pair" in line
        for line in out.splitlines()
    )
    [quotes] = fake_binance.requests_to(BOOK_TICKER)
    assert quotes.query == {"symbol": "BTCUSDT"}


def test_market_with_no_tradable_pair_skips_the_quote_call(
    market_paths: dict[str, Path], fake_binance: FakeBinance, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_binance.reply(EXCHANGE_INFO, fixture="binance/exchange_info.json")

    code = main(["market", "NOPEUSDT"], **market_paths)

    assert code == 0
    assert "not a trading spot USDT pair" in capsys.readouterr().out
    assert fake_binance.requests_to(BOOK_TICKER) == []


def test_market_when_binance_fails_exits_1_with_message(
    market_paths: dict[str, Path], fake_binance: FakeBinance, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_binance.reply(
        EXCHANGE_INFO, {"code": -1000, "msg": "An unknown error occurred."}, status=503
    )

    code = main(["market"], **market_paths)

    assert code == 1
    captured = capsys.readouterr()
    assert "Binance error" in captured.err
    assert "503" in captured.err
    assert "Traceback" not in captured.err
    assert captured.out == ""


def test_market_logs_to_the_console_only(
    market_paths: dict[str, Path], fake_binance: FakeBinance
) -> None:
    fake_binance.reply(EXCHANGE_INFO, fixture="binance/exchange_info.json")
    fake_binance.reply(BOOK_TICKER, five_pair_quotes())

    assert main(["market"], **market_paths) == 0

    assert not market_paths["log_dir"].exists()
    assert not market_paths["db_path"].exists()


# --- map-tokens (coin -> contract mapping into the tokens table) -----------------------

COIN_LIST = "/sapi/v1/capital/config/getall"
SECRET_ENV_VARS = ("BINANCE_API_KEY", "BINANCE_API_SECRET")


@pytest.fixture
def map_paths(
    paths: dict[str, Path],
    fake_binance: FakeBinance,
    monkeypatch: pytest.MonkeyPatch,
) -> dict[str, Path]:
    for name in SECRET_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    paths["config_path"].write_text(
        f'mode = "paper"\n[binance]\nbase_url = "{fake_binance.base_url}"\n',
        encoding="utf-8",
    )
    paths["env_path"].write_text(
        "BINANCE_API_KEY=cli-key-1\nBINANCE_API_SECRET=cli-secret-2\n", encoding="utf-8"
    )
    return paths


def reply_binance_coins(fake: FakeBinance) -> None:
    fake.reply(EXCHANGE_INFO, fixture="binance/exchange_info.json")
    fake.reply(COIN_LIST, fixture="binance/capital_config_getall.json")


def token_rows(db_path: Path) -> list[tuple[str, str, str]]:
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(
            "SELECT binance_symbol, chain, contract_address FROM tokens "
            "ORDER BY binance_symbol, chain"
        ).fetchall()
    finally:
        conn.close()


def test_map_tokens_fills_the_tokens_table_and_prints_a_summary(
    map_paths: dict[str, Path], fake_binance: FakeBinance, capsys: pytest.CaptureFixture[str]
) -> None:
    reply_binance_coins(fake_binance)

    code = main(["map-tokens"], **map_paths)

    assert code == 0
    rows = token_rows(map_paths["db_path"])
    assert len(rows) == 6
    assert ("JUPUSDT", "solana", "JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN") in rows
    out = capsys.readouterr().out
    assert "bsc, eth, solana, base, arbitrum" in out
    assert "5 of 5 trading spot USDT pairs" in out
    lines = out.splitlines()
    assert any(line.split()[:2] == ["bsc", "3"] for line in lines)
    assert any(line.split()[:2] == ["eth", "2"] for line in lines)
    assert any(line.split()[:2] == ["solana", "1"] for line in lines)
    assert "6 contracts saved" in out


def test_map_tokens_twice_updates_instead_of_duplicating(
    map_paths: dict[str, Path], fake_binance: FakeBinance
) -> None:
    reply_binance_coins(fake_binance)
    reply_binance_coins(fake_binance)

    assert main(["map-tokens"], **map_paths) == 0
    assert main(["map-tokens"], **map_paths) == 0

    assert len(token_rows(map_paths["db_path"])) == 6


def test_map_tokens_switches_off_coins_binance_no_longer_lists(
    map_paths: dict[str, Path], fake_binance: FakeBinance, capsys: pytest.CaptureFixture[str]
) -> None:
    reply_binance_coins(fake_binance)
    assert main(["map-tokens"], **map_paths) == 0
    capsys.readouterr()
    exchange_info = load_fixture("binance/exchange_info.json")
    exchange_info["symbols"] = [s for s in exchange_info["symbols"] if s["symbol"] != "PEPEUSDT"]
    fake_binance.reply(EXCHANGE_INFO, exchange_info)
    fake_binance.reply(COIN_LIST, fixture="binance/capital_config_getall.json")

    assert main(["map-tokens"], **map_paths) == 0

    conn = sqlite3.connect(map_paths["db_path"])
    try:
        off = conn.execute("SELECT binance_symbol FROM tokens WHERE active = 0").fetchall()
    finally:
        conn.close()
    assert off == [("PEPEUSDT",)]
    out = capsys.readouterr().out
    assert "1 switched off" in out
    assert "PEPEUSDT (eth)" in out


def test_map_tokens_refuses_an_empty_mapping_and_changes_nothing(
    map_paths: dict[str, Path], fake_binance: FakeBinance, capsys: pytest.CaptureFixture[str]
) -> None:
    reply_binance_coins(fake_binance)
    assert main(["map-tokens"], **map_paths) == 0
    fake_binance.reply(EXCHANGE_INFO, fixture="binance/exchange_info.json")
    # A coin list Binance sends fine, but with no contract on the configured chains.
    no_contracts = [
        c for c in load_fixture("binance/capital_config_getall.json") if c["coin"] == "ICP"
    ]
    fake_binance.reply(COIN_LIST, no_contracts)
    capsys.readouterr()

    code = main(["map-tokens"], **map_paths)

    assert code == 1
    err = capsys.readouterr().err
    assert "no contracts" in err
    assert "Traceback" not in err
    conn = sqlite3.connect(map_paths["db_path"])
    try:
        assert conn.execute("SELECT count(*) FROM tokens WHERE active = 1").fetchone() == (6,)
    finally:
        conn.close()


def test_map_tokens_lists_the_pairs_without_a_contract(
    map_paths: dict[str, Path], fake_binance: FakeBinance, capsys: pytest.CaptureFixture[str]
) -> None:
    config = map_paths["config_path"]
    config.write_text(
        config.read_text(encoding="utf-8") + '[universe]\nchains = ["solana"]\n',
        encoding="utf-8",
    )
    reply_binance_coins(fake_binance)

    assert main(["map-tokens"], **map_paths) == 0

    out = capsys.readouterr().out
    assert "1 of 5 trading spot USDT pairs" in out
    assert "BTCUSDT, ETHUSDT, PEPEUSDT, SOLUSDT" in out


def test_map_tokens_without_a_binance_key_exits_1_with_message(
    map_paths: dict[str, Path], fake_binance: FakeBinance, capsys: pytest.CaptureFixture[str]
) -> None:
    map_paths["env_path"].write_text("", encoding="utf-8")

    code = main(["map-tokens"], **map_paths)

    assert code == 1
    captured = capsys.readouterr()
    assert "BINANCE_API_KEY" in captured.err
    assert "Traceback" not in captured.err
    assert fake_binance.requests == []
    assert not map_paths["db_path"].exists()


def test_map_tokens_when_binance_fails_exits_1_and_writes_nothing(
    map_paths: dict[str, Path], fake_binance: FakeBinance, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_binance.reply(EXCHANGE_INFO, fixture="binance/exchange_info.json")
    fake_binance.reply(
        COIN_LIST, {"code": -2015, "msg": "Invalid API-key, IP, or permissions."}, status=401
    )

    code = main(["map-tokens"], **map_paths)

    assert code == 1
    captured = capsys.readouterr()
    assert "Binance error" in captured.err
    assert "401" in captured.err
    assert "cli-key-1" not in captured.err
    assert "cli-secret-2" not in captured.err
    assert not map_paths["db_path"].exists()


def test_map_tokens_logs_to_the_console_only(
    map_paths: dict[str, Path], fake_binance: FakeBinance
) -> None:
    reply_binance_coins(fake_binance)

    assert main(["map-tokens"], **map_paths) == 0

    assert not map_paths["log_dir"].exists()


# --- find-pools (each token's top pools from GeckoTerminal into the pools table) -------

JUP = "JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN"
WIF = "EKpQGSJtjMFqKZ9KQanSqYXRcF8fBopzLHYxdM65zcjm"
SOL = "So11111111111111111111111111111111111111112"
SOLANA_MULTI = f"/api/v2/networks/solana/tokens/multi/{JUP},{WIF},{SOL}"


@pytest.fixture
def pool_paths(paths: dict[str, Path], fake_binance: FakeBinance) -> dict[str, Path]:
    """Config pointing GeckoTerminal at the fake server (it serves any path), Solana only."""
    paths["config_path"].write_text(
        'mode = "paper"\n[universe]\nchains = ["solana"]\n'
        f'[geckoterminal]\nbase_url = "{fake_binance.base_url}/api/v2"\n'
        "[do_not_edit.geckoterminal]\nretry_waits_seconds = []\n",
        encoding="utf-8",
    )
    return paths


def add_solana_tokens(db_path: Path) -> None:
    conn = open_database(db_path)
    try:
        for symbol, address in (("JUPUSDT", JUP), ("WIFUSDT", WIF), ("SOLUSDT", SOL)):
            upsert_token(
                conn,
                binance_symbol=symbol,
                base_asset=symbol.removesuffix("USDT"),
                chain="solana",
                contract_address=address,
                updated_at=utc_now(),
            )
    finally:
        conn.close()


def pool_rows(db_path: Path) -> list[tuple[str, str, int]]:
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(
            "SELECT t.binance_symbol, p.pool_address, p.active FROM pools p "
            "JOIN tokens t ON t.id = p.token_id ORDER BY t.binance_symbol"
        ).fetchall()
    finally:
        conn.close()


def test_find_pools_fills_the_pools_table_and_prints_a_summary(
    pool_paths: dict[str, Path], fake_binance: FakeBinance, capsys: pytest.CaptureFixture[str]
) -> None:
    add_solana_tokens(pool_paths["db_path"])
    fake_binance.reply(SOLANA_MULTI, fixture="geckoterminal/tokens_multi_solana.json")

    code = main(["find-pools"], **pool_paths)

    assert code == 0
    assert pool_rows(pool_paths["db_path"]) == [
        ("JUPUSDT", "C8Gr6AUuq9hEdSYJzoEpNcdjpojPZwqG5MtQbeouNNwg", 1),
        ("SOLUSDT", "4YmcGmwEdEfMhP6bGgt1V2tASykC2K6Sg5oBxRyNabK8", 1),
        ("WIFUSDT", "EP2ib6dYdEeqD8MfE2ezHCxX3kP3K2eLKkirfPm5eyMx", 1),
    ]
    out = capsys.readouterr().out
    assert "3 of 3 tokens" in out
    assert "3 pools saved" in out
    [request] = fake_binance.requests_to(SOLANA_MULTI)
    assert request.query == {"include": "top_pools"}


def test_find_pools_twice_updates_instead_of_duplicating(
    pool_paths: dict[str, Path], fake_binance: FakeBinance
) -> None:
    add_solana_tokens(pool_paths["db_path"])
    fake_binance.reply(SOLANA_MULTI, fixture="geckoterminal/tokens_multi_solana.json")
    fake_binance.reply(SOLANA_MULTI, fixture="geckoterminal/tokens_multi_solana.json")

    assert main(["find-pools"], **pool_paths) == 0
    assert main(["find-pools"], **pool_paths) == 0

    assert len(pool_rows(pool_paths["db_path"])) == 3


def test_find_pools_without_tokens_exits_1_and_says_to_map_tokens_first(
    pool_paths: dict[str, Path], fake_binance: FakeBinance, capsys: pytest.CaptureFixture[str]
) -> None:
    code = main(["find-pools"], **pool_paths)

    assert code == 1
    assert "map-tokens" in capsys.readouterr().err
    assert fake_binance.requests == []


def test_find_pools_when_geckoterminal_fails_exits_1_with_message(
    pool_paths: dict[str, Path], fake_binance: FakeBinance, capsys: pytest.CaptureFixture[str]
) -> None:
    add_solana_tokens(pool_paths["db_path"])
    fake_binance.reply(SOLANA_MULTI, raw="<html>bad gateway</html>", status=502)

    code = main(["find-pools"], **pool_paths)

    assert code == 1
    captured = capsys.readouterr()
    assert "GeckoTerminal error" in captured.err
    assert "502" in captured.err
    assert "Traceback" not in captured.err
    assert pool_rows(pool_paths["db_path"]) == []


def test_find_pools_logs_to_the_console_only(
    pool_paths: dict[str, Path], fake_binance: FakeBinance
) -> None:
    add_solana_tokens(pool_paths["db_path"])
    fake_binance.reply(SOLANA_MULTI, fixture="geckoterminal/tokens_multi_solana.json")

    assert main(["find-pools"], **pool_paths) == 0

    assert not pool_paths["log_dir"].exists()


# --- fx --------------------------------------------------------------------------------

FX_PATH = "/api/v3/simple/price"


@pytest.fixture
def fx_paths(paths: dict[str, Path], fake_binance: FakeBinance) -> dict[str, Path]:
    """Config pointing CoinGecko at the fake server (it serves any path), with no retries."""
    paths["config_path"].write_text(
        'mode = "paper"\n'
        f'[coingecko]\nbase_url = "{fake_binance.base_url}/api/v3"\n'
        "[do_not_edit.coingecko]\nretry_waits_seconds = []\n",
        encoding="utf-8",
    )
    return paths


def fx_rows(db_path: Path) -> list[tuple[str, str]]:
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute("SELECT fetched_at, usdt_inr_rate FROM fx_rates ORDER BY id").fetchall()
    finally:
        conn.close()


def test_fx_prints_the_live_rate_and_saves_it(
    fx_paths: dict[str, Path], fake_binance: FakeBinance, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_binance.reply(FX_PATH, fixture="coingecko/simple_price_tether_inr.json")

    code = main(["fx"], **fx_paths)

    assert code == 0
    out = capsys.readouterr().out
    assert "92.9" in out
    assert "live" in out
    assert [rate for _, rate in fx_rows(fx_paths["db_path"])] == ["92.9"]
    [request] = fake_binance.requests_to(FX_PATH)
    assert request.query == {
        "ids": "tether",
        "vs_currencies": "inr",
        "include_last_updated_at": "true",
    }


def test_fx_when_coingecko_fails_shows_the_last_known_rate(
    fx_paths: dict[str, Path], fake_binance: FakeBinance, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_binance.reply(FX_PATH, fixture="coingecko/simple_price_tether_inr.json")
    assert main(["fx"], **fx_paths) == 0
    capsys.readouterr()
    fake_binance.reply(FX_PATH, raw="<html>bad gateway</html>", status=502)

    code = main(["fx"], **fx_paths)

    assert code == 0
    captured = capsys.readouterr()
    assert "92.9" in captured.out
    assert "last-known" in captured.out
    assert "502" in captured.err  # the warning on the console
    assert len(fx_rows(fx_paths["db_path"])) == 1


def test_fx_with_no_rate_at_all_exits_1_with_message(
    fx_paths: dict[str, Path], fake_binance: FakeBinance, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_binance.reply(FX_PATH, raw="<html>bad gateway</html>", status=502)

    code = main(["fx"], **fx_paths)

    assert code == 1
    err = capsys.readouterr().err
    assert "FX error" in err
    assert "no rate has been saved yet" in err
    assert "Traceback" not in err


def test_fx_logs_to_the_console_only(fx_paths: dict[str, Path], fake_binance: FakeBinance) -> None:
    fake_binance.reply(FX_PATH, fixture="coingecko/simple_price_tether_inr.json")

    assert main(["fx"], **fx_paths) == 0

    assert not fx_paths["log_dir"].exists()


# --- the real processes, end to end ----------------------------------------------------


def last_heartbeat_finished(db_path: Path) -> bool:
    if not db_path.exists():
        return False
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute(
            "SELECT count(*) FROM job_runs WHERE job = 'heartbeat' AND ok = 1"
        ).fetchone()
    except sqlite3.OperationalError:  # table not created yet
        return False
    finally:
        conn.close()
    return row[0] > 0


def test_importing_the_cli_does_not_load_the_slow_api_libraries() -> None:
    # ccxt takes seconds to import; `status` must not pay for it (or for httpx).
    check = "import sys, ledgermind.cli; print(sorted({'ccxt', 'httpx'} & set(sys.modules)))"
    result = subprocess.run(
        [sys.executable, "-c", check], capture_output=True, text=True, timeout=TIMEOUT, check=True
    )

    assert result.stdout.strip() == "[]"


def ledgermind(*args: str) -> list[str]:
    return [sys.executable, "-m", "ledgermind", *args]


@POSIX_ONLY
def test_status_works_while_run_is_running(tmp_path: Path, closed_port_url: str) -> None:
    # The API addresses lead nowhere, so the jobs run at start stay offline.
    (tmp_path / "config.toml").write_text(
        'mode = "paper"\n'
        f'[binance]\nbase_url = "{closed_port_url}"\n'
        f'[geckoterminal]\nbase_url = "{closed_port_url}/api/v2"\n'
        f'[coingecko]\nbase_url = "{closed_port_url}/api/v3"\n'
        "[do_not_edit.geckoterminal]\nretry_waits_seconds = []\n"
        "[do_not_edit.coingecko]\nretry_waits_seconds = []\n",
        encoding="utf-8",
    )
    db_path = tmp_path / "data" / "ledgermind.db"
    log_file = tmp_path / "logs" / "ledgermind.log"
    bot = subprocess.Popen(
        ledgermind("run"),
        cwd=tmp_path,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + TIMEOUT
        while not last_heartbeat_finished(db_path):
            assert bot.poll() is None, bot.communicate()
            assert time.monotonic() < deadline, "no heartbeat recorded in time"
            time.sleep(0.05)

        status = subprocess.run(
            ledgermind("status"),
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=TIMEOUT,
            check=False,
        )
        assert bot.poll() is None, "run stopped while status was reading"

        bot.send_signal(signal.SIGTERM)
        _, bot_stderr = bot.communicate(timeout=TIMEOUT)
    finally:
        if bot.poll() is None:
            bot.kill()
            bot.communicate()

    assert status.returncode == 0, status.stderr
    assert "Traceback" not in status.stderr
    assert "paper" in status.stdout
    assert "data/ledgermind.db" in status.stdout.replace("\\", "/")
    assert "Last heartbeat:  never" not in status.stdout
    assert "s ago" in status.stdout
    assert "heartbeat" in status.stdout

    assert bot.returncode == 0, bot_stderr
    assert "Traceback" not in bot_stderr
    # `run` (and only `run`) writes the log file.
    log_text = log_file.read_text(encoding="utf-8")
    assert "heartbeat: ok" in log_text
    assert "stopped cleanly" in log_text
    assert sorted(path.name for path in log_file.parent.iterdir()) == ["ledgermind.log"]


def test_status_from_the_command_line_without_config(tmp_path: Path) -> None:
    result = subprocess.run(
        ledgermind("status"),
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=TIMEOUT,
        check=False,
    )

    assert result.returncode == 1
    assert "config.toml" in result.stderr
    assert "Traceback" not in result.stderr
    assert not (tmp_path / "data").exists()
    assert not (tmp_path / "logs").exists()
