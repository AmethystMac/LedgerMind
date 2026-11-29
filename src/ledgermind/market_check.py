"""A live check of the Binance market client: bid/ask and order minimums for a few pairs.

Used by ``python -m ledgermind market``. Two calls: the trading rules of every spot USDT pair,
then best bid/ask for the requested pairs that are trading.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

from ledgermind.config import BinanceSettings
from ledgermind.sources.binance_market import BinanceMarket, Quote, SymbolRules

DEFAULT_PAIRS = ("BTCUSDT", "ETHUSDT", "SOLUSDT", "JUPUSDT", "PEPEUSDT")
NOT_TRADING = "not a trading spot USDT pair"


@dataclass(frozen=True)
class PairCheck:
    symbol: str
    rules: SymbolRules | None  # None: not a trading spot USDT pair
    quote: Quote | None


@dataclass(frozen=True)
class MarketCheck:
    base_url: str
    trading_pair_count: int
    pairs: list[PairCheck]


async def check_market(settings: BinanceSettings, symbols: Sequence[str]) -> MarketCheck:
    """Fetch the rules for all pairs and the quotes for ``symbols``. Raises ``BinanceError``."""
    wanted = list(dict.fromkeys(symbol.strip().upper() for symbol in symbols))
    async with BinanceMarket(settings) as market:
        rules = await market.exchange_info()
        tradable = [symbol for symbol in wanted if symbol in rules]
        quotes = await market.book_tickers(tradable) if tradable else {}
    pairs = [PairCheck(symbol, rules.get(symbol), quotes.get(symbol)) for symbol in wanted]
    return MarketCheck(settings.base_url, len(rules), pairs)


def format_market_check(check: MarketCheck) -> str:
    """The check as an aligned text table, one line per requested pair."""
    header = ("PAIR", "BID", "ASK", "MIN ORDER", "STEP")
    cells = {pair.symbol: _cells(pair) for pair in check.pairs}
    rows = [header, *(row for row in cells.values() if row is not None)]
    widths = [max(len(row[i]) for row in rows) for i in range(len(header))]
    widths[0] = max(widths[0], *(len(pair.symbol) for pair in check.pairs))

    def line(row: Sequence[str]) -> str:
        return "  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True))

    lines = [
        f"Binance spot market at {check.base_url}: "
        f"{check.trading_pair_count} trading spot USDT pairs",
        "",
        line(header).rstrip(),
    ]
    for pair in check.pairs:
        row = cells[pair.symbol]
        lines.append(
            line(row).rstrip() if row else f"{pair.symbol.ljust(widths[0])}  {NOT_TRADING}"
        )
    return "\n".join(lines)


def _cells(pair: PairCheck) -> tuple[str, str, str, str, str] | None:
    if pair.rules is None or pair.quote is None:
        return None
    return (
        pair.symbol,
        plain(pair.quote.bid_price_usdt),
        plain(pair.quote.ask_price_usdt),
        f"{plain(pair.rules.min_notional_usdt)} USDT",
        plain(pair.rules.step_size),
    )


def plain(number: Decimal) -> str:
    """A decimal without exponent or trailing zeros: ``5``, ``0.00001``, ``59278.02``."""
    text = f"{number:f}"
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text
