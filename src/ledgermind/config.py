"""Load and validate the bot's configuration.

Two sources, kept apart on purpose:

- ``config.toml``: tunables (mode, thresholds, schedules). Read only from that file, so a stray
  environment variable can never change how the bot trades. Unknown keys are rejected so typos
  fail at startup instead of being silently ignored.
- ``.env`` plus real environment variables: secrets (API keys and tokens). A real environment
  variable wins over ``.env``. Empty values count as unset. Values are ``SecretStr`` so they
  never show up in reprs or logs.
"""

import re
import tomllib
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

from ledgermind.universe.networks import DEFAULT_CHAINS, SUPPORTED_CHAINS

DEFAULT_CONFIG_PATH = Path("config.toml")
DEFAULT_ENV_PATH = Path(".env")
EXAMPLE_CONFIG_NAME = "config.example.toml"

Mode = Literal["paper", "live"]
LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]


class ConfigError(Exception):
    """The configuration is missing or invalid. The message is meant for the user."""


class LoggingSettings(BaseModel):
    """The ``[logging]`` section: console + rotating file in ``logs/``."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    level: LogLevel = "INFO"
    # At least 1 KiB, so a value meant as megabytes (e.g. 5) fails instead of rotating constantly.
    max_file_bytes: int = Field(default=5_000_000, ge=1024, strict=True)
    # At least 1: the stdlib handler never rotates with 0, so the file would grow forever.
    backup_count: int = Field(default=5, ge=1, strict=True)


# https:// for anything real; plain http:// only to a test server on this machine.
_BASE_URL_PATTERN = re.compile(r"https://[^/\s:]+(:\d+)?|http://(127\.0\.0\.1|localhost)(:\d+)?")
# The same, with an optional path (e.g. /api/v2) but no query or fragment.
_BASE_URL_WITH_PATH_PATTERN = re.compile(
    r"(https://[^/\s:?#]+|http://(127\.0\.0\.1|localhost))(:\d+)?(/[^\s?#]*)?"
)


class BinanceSettings(BaseModel):
    """The ``[binance]`` section: Binance's REST API (market data and the coin list)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    base_url: str = "https://api.binance.com"
    timeout_seconds: float = Field(default=10, gt=0, le=60)
    # Binance allows 6000 request weight a minute per IP and bans IPs that keep going over.
    # Stay well below it; the bot needs far less.
    weight_budget_per_minute: int = Field(default=3000, ge=100, le=6000, strict=True)

    @field_validator("base_url")
    @classmethod
    def _check_base_url(cls, value: str) -> str:
        url = value.rstrip("/")
        if not _BASE_URL_PATTERN.fullmatch(url):
            raise ValueError(
                "must be an https:// address without a path, like https://api.binance.com"
            )
        return url


class UniverseSettings(BaseModel):
    """The ``[universe]`` section: which coins the bot can trade and watch on-chain."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    # GeckoTerminal chain IDs to watch. Each extra chain spreads the API budget thinner.
    chains: tuple[str, ...] = DEFAULT_CHAINS
    # How many of each token's biggest pools to watch. GeckoTerminal sends 20 per page, and
    # with 1 a single call covers 30 tokens; above 1 it's one call per token.
    pools_per_token: int = Field(default=1, ge=1, le=20, strict=True)
    # Pools holding less than this many US dollars are ignored.
    min_liquidity_usd: Decimal = Field(default=Decimal(50_000), ge=0, allow_inf_nan=False)

    @field_validator("chains")
    @classmethod
    def _check_chains(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        choices = ", ".join(sorted(SUPPORTED_CHAINS))
        if not value:
            raise ValueError(f"list at least one chain from: {choices}")
        for chain in value:
            if chain not in SUPPORTED_CHAINS:
                raise ValueError(f"unknown chain {chain!r}; choose from: {choices}")
        repeated = sorted({chain for chain in value if value.count(chain) > 1})
        if repeated:
            raise ValueError(f"chain listed more than once: {', '.join(repeated)}")
        return value


class GeckoTerminalSettings(BaseModel):
    """The ``[geckoterminal]`` section: GeckoTerminal's free API (DEX pools and trades)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    base_url: str = "https://api.geckoterminal.com/api/v2"
    timeout_seconds: float = Field(default=10, gt=0, le=60)
    # Shared by every GeckoTerminal call. Its keyless limit is about 5 a minute per IP (measured
    # 2026-11-28; the old documented limit was 30).
    calls_per_minute: int = Field(default=5, ge=1, le=30, strict=True)

    @field_validator("base_url")
    @classmethod
    def _check_base_url(cls, value: str) -> str:
        url = value.rstrip("/")
        if not _BASE_URL_WITH_PATH_PATTERN.fullmatch(url):
            raise ValueError(
                "must be an https:// address with no query, like "
                "https://api.geckoterminal.com/api/v2"
            )
        return url


class CoinGeckoSettings(BaseModel):
    """The ``[coingecko]`` section: CoinGecko's free API, keyless (the USDT→INR rate)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    base_url: str = "https://api.coingecko.com/api/v3"
    timeout_seconds: float = Field(default=10, gt=0, le=60)

    @field_validator("base_url")
    @classmethod
    def _check_base_url(cls, value: str) -> str:
        url = value.rstrip("/")
        if not _BASE_URL_WITH_PATH_PATTERN.fullmatch(url):
            raise ValueError(
                "must be an https:// address with no query, like https://api.coingecko.com/api/v3"
            )
        return url


class FxSettings(BaseModel):
    """The ``[fx]`` section: the USDT→INR rate used for the pot, the tax ledger and the report."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    # How often the rate is fetched; a saved rate younger than this is used without a call.
    refresh_minutes: int = Field(default=30, ge=5, le=1440, strict=True)
    # When CoinGecko can't be reached, the last saved rate is used for at most this long.
    max_fallback_age_hours: int = Field(default=24, ge=1, le=168, strict=True)


class _RetryWaits(BaseModel):
    """Seconds to wait before each retry; one retry per entry, empty means no retries."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    retry_waits_seconds: tuple[float, ...] = Field(default=(), max_length=5)

    @field_validator("retry_waits_seconds")
    @classmethod
    def _check_waits(cls, value: tuple[float, ...]) -> tuple[float, ...]:
        for wait in value:
            if not 0 < wait <= 600:
                raise ValueError(
                    f"each wait must be more than 0 and at most 600 seconds, got {wait}"
                )
        return value


class GeckoTerminalRetrySettings(_RetryWaits):
    """``[do_not_edit.geckoterminal]``: how GeckoTerminal calls are retried.

    After a 429 (GeckoTerminal sends no Retry-After), a 5xx or a timeout.
    """

    retry_waits_seconds: tuple[float, ...] = Field(default=(30, 60, 120), max_length=5)


class CoinGeckoRetrySettings(_RetryWaits):
    """``[do_not_edit.coingecko]``: how CoinGecko calls are retried (429, 5xx, timeout)."""

    retry_waits_seconds: tuple[float, ...] = Field(default=(30, 30), max_length=5)


class FxLimitSettings(BaseModel):
    """``[do_not_edit.fx]``: a rate outside this range is a broken reply, never saved or used."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    min_usdt_inr: Decimal = Field(default=Decimal(50), gt=0, allow_inf_nan=False)
    max_usdt_inr: Decimal = Field(default=Decimal(200), gt=0, allow_inf_nan=False)

    @model_validator(mode="after")
    def _check_range(self) -> Self:
        if self.min_usdt_inr >= self.max_usdt_inr:
            raise ValueError(
                f"min_usdt_inr ({self.min_usdt_inr}) must be below max_usdt_inr "
                f"({self.max_usdt_inr})"
            )
        return self


class DoNotEditSettings(BaseModel):
    """The ``[do_not_edit]`` section: internal tuning that is easy to get wrong."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    geckoterminal: GeckoTerminalRetrySettings = Field(default_factory=GeckoTerminalRetrySettings)
    coingecko: CoinGeckoRetrySettings = Field(default_factory=CoinGeckoRetrySettings)
    fx: FxLimitSettings = Field(default_factory=FxLimitSettings)


class Settings(BaseModel):
    """Tunables from ``config.toml``."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    mode: Mode = "paper"
    logging: LoggingSettings = Field(default_factory=LoggingSettings)
    binance: BinanceSettings = Field(default_factory=BinanceSettings)
    universe: UniverseSettings = Field(default_factory=UniverseSettings)
    geckoterminal: GeckoTerminalSettings = Field(default_factory=GeckoTerminalSettings)
    coingecko: CoinGeckoSettings = Field(default_factory=CoinGeckoSettings)
    fx: FxSettings = Field(default_factory=FxSettings)
    do_not_edit: DoNotEditSettings = Field(default_factory=DoNotEditSettings)


class Secrets(BaseSettings):
    """Secrets from the environment or ``.env``. All optional until a feature needs them."""

    model_config = SettingsConfigDict(
        env_file_encoding="utf-8",
        env_ignore_empty=True,
        extra="ignore",
        frozen=True,
    )

    binance_api_key: SecretStr | None = None
    binance_api_secret: SecretStr | None = None
    notion_token: SecretStr | None = None
    notion_database_id: SecretStr | None = None


@dataclass(frozen=True)
class AppConfig:
    """Everything the app needs to start: tunables, secrets, and where they came from."""

    settings: Settings
    secrets: Secrets
    config_path: Path


def load_config(
    config_path: Path = DEFAULT_CONFIG_PATH, env_path: Path = DEFAULT_ENV_PATH
) -> AppConfig:
    """Load ``config_path`` and secrets from ``env_path``; raise ``ConfigError`` if invalid."""
    raw = _read_toml(config_path)
    try:
        settings = Settings.model_validate(raw)
    except ValidationError as exc:
        raise ConfigError(_format_errors(config_path, exc)) from None
    try:
        secrets = Secrets(_env_file=env_path)
    except ValidationError as exc:
        raise ConfigError(_format_errors(env_path, exc)) from None
    return AppConfig(settings=settings, secrets=secrets, config_path=config_path)


def load_config_or_exit(
    config_path: Path = DEFAULT_CONFIG_PATH, env_path: Path = DEFAULT_ENV_PATH
) -> AppConfig:
    """Like ``load_config``, but exit with the error message (code 1, no traceback)."""
    try:
        return load_config(config_path, env_path)
    except ConfigError as exc:
        raise SystemExit(f"Config error: {exc}") from None


def _read_toml(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise ConfigError(
            f"{path} not found. Copy {EXAMPLE_CONFIG_NAME} to {path.name} and edit it, "
            "or run from the project folder."
        )
    try:
        with path.open("rb") as file:
            return tomllib.load(file)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path}: invalid TOML: {exc}") from None
    except OSError as exc:
        raise ConfigError(f"{path}: cannot read file: {exc.strerror}") from None


def _format_errors(path: Path, exc: ValidationError) -> str:
    lines = []
    for error in exc.errors():
        location = ".".join(str(part) for part in error["loc"]) or "(top level)"
        if error["type"] == "extra_forbidden":
            lines.append(f"{path}: {location}: unknown setting (check for a typo)")
        else:
            lines.append(f"{path}: {location}: {error['msg']} (got {error['input']!r})")
    return "\n".join(lines)
