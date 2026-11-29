"""The command line: ``python -m ledgermind run | status | market | map-tokens | find-pools | fx``.

- ``run`` starts the bot (scheduler and all jobs) until Ctrl+C or SIGTERM.
- ``status`` prints the mode, the database path, the last heartbeat and the last run of each
  job. It only reads the database and logs to the console only, so it's safe to run while the
  bot is running in another terminal.
- ``market`` is a live check of the Binance client: best bid/ask and the minimum order for a
  few pairs. It logs to the console only and doesn't touch the database.
- ``map-tokens`` asks Binance (with the read-only API key from ``.env``) which contract each
  trading spot USDT pair's coin has on the configured chains, saves them in the ``tokens`` table
  (switching off coins no longer listed, and their pools) and prints a summary. The bot's daily
  universe job does the same. It logs to the console only, so it's safe while the bot is running.
- ``find-pools`` asks GeckoTerminal for each saved token's biggest DEX pools, saves the ones to
  watch in the ``pools`` table and prints a summary. It runs at GeckoTerminal's slow free rate
  (about 5 minutes for every token with one pool each) and logs to the console only.
- ``fx`` fetches the USDT→INR rate from CoinGecko (no key needed), saves it like the bot's ``fx``
  job does and prints it. If CoinGecko can't be reached it prints the last saved rate instead
  (up to ``[fx] max_fallback_age_hours`` old) and says so. It logs to the console only.

Run them from the project folder: ``config.toml``, ``.env``, ``data/`` and ``logs/`` are found
relative to it.
"""

import argparse
import asyncio
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from ledgermind import __version__, app
from ledgermind.config import DEFAULT_CONFIG_PATH, DEFAULT_ENV_PATH, load_config_or_exit
from ledgermind.db.migrate import DEFAULT_DB_PATH, MigrationError, open_database
from ledgermind.jobs import utc_now
from ledgermind.logging_setup import DEFAULT_LOG_DIR, setup_logging
from ledgermind.status import StatusError, format_status, read_status

if TYPE_CHECKING:
    from ledgermind.universe.pools import PoolRefresh

PROG = "ledgermind"


def main(
    argv: Sequence[str] | None = None,
    *,
    config_path: Path = DEFAULT_CONFIG_PATH,
    env_path: Path = DEFAULT_ENV_PATH,
    db_path: Path = DEFAULT_DB_PATH,
    log_dir: Path = DEFAULT_LOG_DIR,
) -> int:
    """Run the command in ``argv`` (default: ``sys.argv[1:]``) and return the exit code."""
    parser = _parser()
    args = parser.parse_args(argv)
    if args.command == "run":
        app.main(config_path, env_path, db_path, log_dir)
        return 0
    if args.command == "status":
        return _status(config_path, env_path, db_path)
    if args.command == "market":
        return _market(config_path, env_path, args.symbols)
    if args.command == "map-tokens":
        return _map_tokens(config_path, env_path, db_path)
    if args.command == "find-pools":
        return _find_pools(config_path, env_path, db_path)
    if args.command == "fx":
        return _fx(config_path, env_path, db_path)
    parser.print_help(sys.stderr)
    return 2


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=PROG,
        description="Hands-off crypto trading bot. Run from the project folder.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = parser.add_subparsers(dest="command", metavar="command")
    commands.add_parser("run", help="run the bot until Ctrl+C or SIGTERM")
    commands.add_parser("status", help="show mode, database, last heartbeat and last run per job")
    market = commands.add_parser(
        "market", help="live Binance check: bid/ask and minimum order for a few pairs"
    )
    market.add_argument(
        "symbols",
        nargs="*",
        metavar="PAIR",
        help="pairs to show, e.g. BTCUSDT (default: BTC, ETH, SOL, JUP and PEPE against USDT)",
    )
    commands.add_parser(
        "map-tokens",
        help="find each coin's contract on the configured chains and save them (needs the "
        "Binance key)",
    )
    commands.add_parser(
        "find-pools",
        help="find each saved token's biggest DEX pools on GeckoTerminal and save them (slow)",
    )
    commands.add_parser("fx", help="fetch, save and show the USDT to rupee rate from CoinGecko")
    return parser


def _status(config_path: Path, env_path: Path, db_path: Path) -> int:
    config = load_config_or_exit(config_path, env_path)
    setup_logging(config.settings.logging, None)  # console only: never touch the log file
    try:
        report = read_status(config, db_path, utc_now())
    except StatusError as exc:
        print(f"Status error: {exc}", file=sys.stderr)
        return 1
    print(format_status(report))
    return 0


def _market(config_path: Path, env_path: Path, symbols: list[str]) -> int:
    config = load_config_or_exit(config_path, env_path)
    setup_logging(config.settings.logging, None)  # console only: never touch the log file
    # Imported here: ccxt takes a few seconds to import, which `status` shouldn't pay for.
    from ledgermind.market_check import DEFAULT_PAIRS, check_market, format_market_check
    from ledgermind.sources.binance_market import BinanceError

    try:
        check = asyncio.run(check_market(config.settings.binance, symbols or DEFAULT_PAIRS))
    except BinanceError as exc:
        print(f"Binance error: {exc}", file=sys.stderr)
        return 1
    print(format_market_check(check))
    return 0


def _map_tokens(config_path: Path, env_path: Path, db_path: Path) -> int:
    config = load_config_or_exit(config_path, env_path)
    setup_logging(config.settings.logging, None)  # console only: never touch the log file
    # Imported here: ccxt takes a few seconds to import, which `status` shouldn't pay for.
    from ledgermind.sources.binance_market import BinanceError
    from ledgermind.universe.contracts import (
        EmptyMappingError,
        fetch_token_contracts,
        format_mapping,
        save_token_contracts,
    )

    try:
        mapping = asyncio.run(fetch_token_contracts(config.settings, config.secrets))
    except BinanceError as exc:
        print(f"Binance error: {exc}", file=sys.stderr)
        return 1
    try:
        conn = open_database(db_path)
    except MigrationError as exc:
        print(f"Database error: {exc}", file=sys.stderr)
        return 1
    try:
        save = save_token_contracts(conn, mapping, utc_now())
    except EmptyMappingError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()
    print(format_mapping(mapping, config.settings.universe.chains, save))
    return 0


def _find_pools(config_path: Path, env_path: Path, db_path: Path) -> int:
    config = load_config_or_exit(config_path, env_path)
    settings = config.settings
    setup_logging(settings.logging, None)  # console only: never touch the log file
    from ledgermind.sources.geckoterminal import GeckoTerminal, GeckoTerminalError
    from ledgermind.universe.pools import format_refresh, refresh_pools

    async def refresh() -> PoolRefresh:
        async with GeckoTerminal(settings.geckoterminal, settings.do_not_edit.geckoterminal) as gt:
            return await refresh_pools(conn, gt, settings.universe)

    try:
        conn = open_database(db_path)
    except MigrationError as exc:
        print(f"Database error: {exc}", file=sys.stderr)
        return 1
    try:
        result = asyncio.run(refresh())
    except GeckoTerminalError as exc:
        print(f"GeckoTerminal error: {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()
    summary = format_refresh(result, settings.universe.min_liquidity_usd)
    if result.token_count == 0:
        print(summary, file=sys.stderr)
        return 1
    print(summary)
    return 0


def _fx(config_path: Path, env_path: Path, db_path: Path) -> int:
    config = load_config_or_exit(config_path, env_path)
    settings = config.settings
    setup_logging(settings.logging, None)  # console only: never touch the log file
    from ledgermind.sources.fx import (
        CoinGecko,
        FxRate,
        FxUnavailableError,
        current_usdt_inr,
        format_rate,
    )

    async def fetch() -> FxRate:
        async with CoinGecko(settings.coingecko, settings.do_not_edit.coingecko) as coingecko:
            return await current_usdt_inr(
                conn, coingecko, settings.fx, settings.do_not_edit.fx, force_refresh=True
            )

    try:
        conn = open_database(db_path)
    except MigrationError as exc:
        print(f"Database error: {exc}", file=sys.stderr)
        return 1
    try:
        rate = asyncio.run(fetch())
    except FxUnavailableError as exc:
        print(f"FX error: {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()
    print(format_rate(rate, utc_now()))
    return 0
