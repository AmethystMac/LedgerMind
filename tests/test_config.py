"""Config loading: defaults, validation, clear errors, and secrets from the environment."""

from decimal import Decimal
from pathlib import Path

import pytest

from ledgermind.config import (
    AppConfig,
    BinanceSettings,
    CoinGeckoRetrySettings,
    CoinGeckoSettings,
    ConfigError,
    DoNotEditSettings,
    FxLimitSettings,
    FxSettings,
    GeckoTerminalRetrySettings,
    GeckoTerminalSettings,
    LoggingSettings,
    Secrets,
    Settings,
    UniverseSettings,
    load_config,
    load_config_or_exit,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
SECRET_ENV_VARS = (
    "BINANCE_API_KEY",
    "BINANCE_API_SECRET",
    "NOTION_TOKEN",
    "NOTION_DATABASE_ID",
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the developer's real environment out of every test."""
    for name in (*SECRET_ENV_VARS, "MODE"):
        monkeypatch.delenv(name, raising=False)


def write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


def load(tmp_path: Path, toml: str, env: str | None = None) -> AppConfig:
    config_path = write(tmp_path / "config.toml", toml)
    env_path = tmp_path / ".env"
    if env is not None:
        write(env_path, env)
    return load_config(config_path, env_path)


# --- defaults and valid values ---------------------------------------------------------


def test_empty_config_defaults_to_paper(tmp_path: Path) -> None:
    config = load(tmp_path, "")

    assert config.settings.mode == "paper"


@pytest.mark.parametrize("mode", ["paper", "live"])
def test_valid_modes_load(tmp_path: Path, mode: str) -> None:
    config = load(tmp_path, f'mode = "{mode}"\n')

    assert config.settings.mode == mode


def test_config_path_is_recorded(tmp_path: Path) -> None:
    config = load(tmp_path, "")

    assert config.config_path == tmp_path / "config.toml"


def test_mode_env_var_does_not_override_config_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MODE", "live")

    config = load(tmp_path, "")

    assert config.settings.mode == "paper"


# --- validation and clear errors -------------------------------------------------------


def test_invalid_mode_raises_clear_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as excinfo:
        load(tmp_path, 'mode = "yolo"\n')

    message = str(excinfo.value)
    assert "config.toml" in message
    assert "mode" in message
    assert "yolo" in message
    assert "paper" in message
    assert "live" in message


@pytest.mark.parametrize("mode", ["Paper", "LIVE", " paper", ""])
def test_mode_is_case_and_whitespace_exact(tmp_path: Path, mode: str) -> None:
    with pytest.raises(ConfigError):
        load(tmp_path, f'mode = "{mode}"\n')


def test_wrong_type_raises_clear_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as excinfo:
        load(tmp_path, "mode = 1\n")

    assert "mode" in str(excinfo.value)


def test_unknown_key_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as excinfo:
        load(tmp_path, 'mod = "live"\n')

    message = str(excinfo.value)
    assert "mod" in message
    assert "unknown" in message.lower()


def test_broken_toml_raises_clear_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as excinfo:
        load(tmp_path, 'mode = "paper\n')

    message = str(excinfo.value)
    assert "config.toml" in message
    assert "TOML" in message


def test_missing_config_file_is_fatal(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as excinfo:
        load_config(tmp_path / "config.toml", tmp_path / ".env")

    message = str(excinfo.value)
    assert "config.toml" in message
    assert "config.example.toml" in message


def test_load_or_exit_exits_with_message(tmp_path: Path) -> None:
    config_path = write(tmp_path / "config.toml", 'mode = "yolo"\n')

    with pytest.raises(SystemExit) as excinfo:
        load_config_or_exit(config_path, tmp_path / ".env")

    # SystemExit with a string argument prints it to stderr and exits with code 1.
    assert isinstance(excinfo.value.code, str)
    assert "yolo" in excinfo.value.code


def test_load_or_exit_returns_config_when_valid(tmp_path: Path) -> None:
    config_path = write(tmp_path / "config.toml", 'mode = "live"\n')

    config = load_config_or_exit(config_path, tmp_path / ".env")

    assert config.settings.mode == "live"


# --- logging section -------------------------------------------------------------------


def test_logging_defaults(tmp_path: Path) -> None:
    config = load(tmp_path, "")

    assert config.settings.logging == LoggingSettings()
    assert config.settings.logging.level == "INFO"
    assert config.settings.logging.max_file_bytes == 5_000_000
    assert config.settings.logging.backup_count == 5


def test_logging_section_loads(tmp_path: Path) -> None:
    config = load(
        tmp_path,
        '[logging]\nlevel = "DEBUG"\nmax_file_bytes = 1_000_000\nbackup_count = 3\n',
    )

    assert config.settings.logging.level == "DEBUG"
    assert config.settings.logging.max_file_bytes == 1_000_000
    assert config.settings.logging.backup_count == 3


@pytest.mark.parametrize("level", ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"])
def test_valid_log_levels_load(tmp_path: Path, level: str) -> None:
    config = load(tmp_path, f'[logging]\nlevel = "{level}"\n')

    assert config.settings.logging.level == level


def test_invalid_log_level_raises_clear_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as excinfo:
        load(tmp_path, '[logging]\nlevel = "LOUD"\n')

    message = str(excinfo.value)
    assert "logging.level" in message
    assert "LOUD" in message
    assert "INFO" in message


@pytest.mark.parametrize("level", ["info", "Warning", "WARN", ""])
def test_log_level_is_exact(tmp_path: Path, level: str) -> None:
    with pytest.raises(ConfigError):
        load(tmp_path, f'[logging]\nlevel = "{level}"\n')


@pytest.mark.parametrize("size", [0, -1, 5, 1023])
def test_too_small_max_file_bytes_is_rejected(tmp_path: Path, size: int) -> None:
    with pytest.raises(ConfigError) as excinfo:
        load(tmp_path, f"[logging]\nmax_file_bytes = {size}\n")

    assert "logging.max_file_bytes" in str(excinfo.value)


def test_smallest_max_file_bytes_is_accepted(tmp_path: Path) -> None:
    config = load(tmp_path, "[logging]\nmax_file_bytes = 1024\n")

    assert config.settings.logging.max_file_bytes == 1024


@pytest.mark.parametrize("count", [0, -1])
def test_backup_count_below_one_is_rejected(tmp_path: Path, count: int) -> None:
    # A count of 0 would silently disable rotation and let the file grow forever.
    with pytest.raises(ConfigError) as excinfo:
        load(tmp_path, f"[logging]\nbackup_count = {count}\n")

    assert "logging.backup_count" in str(excinfo.value)


def test_unknown_logging_key_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as excinfo:
        load(tmp_path, '[logging]\nlevl = "DEBUG"\n')

    message = str(excinfo.value)
    assert "logging.levl" in message
    assert "unknown" in message.lower()


# --- binance section -------------------------------------------------------------------


def test_binance_defaults(tmp_path: Path) -> None:
    config = load(tmp_path, "")

    assert config.settings.binance == BinanceSettings()
    assert config.settings.binance.base_url == "https://api.binance.com"
    assert config.settings.binance.timeout_seconds == 10
    assert config.settings.binance.weight_budget_per_minute == 3000


def test_binance_section_loads(tmp_path: Path) -> None:
    config = load(
        tmp_path,
        '[binance]\nbase_url = "https://api1.binance.com"\ntimeout_seconds = 5\n'
        "weight_budget_per_minute = 1200\n",
    )

    assert config.settings.binance.base_url == "https://api1.binance.com"
    assert config.settings.binance.timeout_seconds == 5
    assert config.settings.binance.weight_budget_per_minute == 1200


def test_binance_base_url_trailing_slash_is_dropped(tmp_path: Path) -> None:
    config = load(tmp_path, '[binance]\nbase_url = "https://api.binance.com/"\n')

    assert config.settings.binance.base_url == "https://api.binance.com"


@pytest.mark.parametrize(
    "url",
    ["http://api.binance.com", "api.binance.com", "ftp://api.binance.com", "", "https://"],
)
def test_binance_base_url_must_be_https(tmp_path: Path, url: str) -> None:
    with pytest.raises(ConfigError) as excinfo:
        load(tmp_path, f'[binance]\nbase_url = "{url}"\n')

    assert "binance.base_url" in str(excinfo.value)


@pytest.mark.parametrize("url", ["http://127.0.0.1:8080", "http://localhost:9000"])
def test_binance_base_url_may_be_plain_http_on_this_machine(url: str) -> None:
    """Only for a local test server; nothing real is ever sent unencrypted."""
    assert BinanceSettings(base_url=url).base_url == url


@pytest.mark.parametrize("seconds", [0, -1, 61])
def test_binance_timeout_out_of_range_is_rejected(tmp_path: Path, seconds: int) -> None:
    with pytest.raises(ConfigError) as excinfo:
        load(tmp_path, f"[binance]\ntimeout_seconds = {seconds}\n")

    assert "binance.timeout_seconds" in str(excinfo.value)


@pytest.mark.parametrize("budget", [0, 99, 6001])
def test_binance_weight_budget_out_of_range_is_rejected(tmp_path: Path, budget: int) -> None:
    # Binance's own limit is 6000 a minute; going over it gets the IP banned.
    with pytest.raises(ConfigError) as excinfo:
        load(tmp_path, f"[binance]\nweight_budget_per_minute = {budget}\n")

    assert "binance.weight_budget_per_minute" in str(excinfo.value)


def test_unknown_binance_key_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as excinfo:
        load(tmp_path, '[binance]\nbase_ur = "https://api.binance.com"\n')

    assert "binance.base_ur" in str(excinfo.value)


# --- universe section ------------------------------------------------------------------


def test_universe_defaults_to_the_big_five_chains(tmp_path: Path) -> None:
    config = load(tmp_path, "")

    assert config.settings.universe == UniverseSettings()
    assert config.settings.universe.chains == ("bsc", "eth", "solana", "base", "arbitrum")


def test_universe_chains_load(tmp_path: Path) -> None:
    config = load(tmp_path, '[universe]\nchains = ["solana", "polygon_pos"]\n')

    assert config.settings.universe.chains == ("solana", "polygon_pos")


@pytest.mark.parametrize("chain", ["etherium", "ETH", "ethereum", "binance-smart-chain", " eth"])
def test_an_unknown_chain_is_rejected_with_the_choices(tmp_path: Path, chain: str) -> None:
    with pytest.raises(ConfigError) as excinfo:
        load(tmp_path, f'[universe]\nchains = ["{chain}"]\n')

    message = str(excinfo.value)
    assert "universe.chains" in message
    assert repr(chain) in message
    for known in ("arbitrum", "avax", "base", "bsc", "eth", "optimism", "polygon_pos", "solana"):
        assert known in message


def test_an_empty_chain_list_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as excinfo:
        load(tmp_path, "[universe]\nchains = []\n")

    assert "universe.chains" in str(excinfo.value)


def test_a_chain_listed_twice_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as excinfo:
        load(tmp_path, '[universe]\nchains = ["eth", "bsc", "eth"]\n')

    assert "universe.chains" in str(excinfo.value)
    assert "eth" in str(excinfo.value)


def test_chains_must_be_a_list(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as excinfo:
        load(tmp_path, '[universe]\nchains = "eth"\n')

    assert "universe.chains" in str(excinfo.value)


def test_unknown_universe_key_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as excinfo:
        load(tmp_path, '[universe]\nchain = ["eth"]\n')

    assert "universe.chain" in str(excinfo.value)


# --- universe: pools per token and minimum liquidity -----------------------------------


def test_pool_settings_default_to_one_pool_of_at_least_50000_usd(tmp_path: Path) -> None:
    config = load(tmp_path, "")

    assert config.settings.universe.pools_per_token == 1
    assert config.settings.universe.min_liquidity_usd == Decimal("50000")
    assert isinstance(config.settings.universe.min_liquidity_usd, Decimal)


def test_pool_settings_load(tmp_path: Path) -> None:
    config = load(tmp_path, "[universe]\npools_per_token = 3\nmin_liquidity_usd = 12345.67\n")

    assert config.settings.universe.pools_per_token == 3
    # Exactly the number written, not the nearest binary float.
    assert config.settings.universe.min_liquidity_usd == Decimal("12345.67")


@pytest.mark.parametrize("count", [1, 20])
def test_pools_per_token_limits_are_accepted(tmp_path: Path, count: int) -> None:
    config = load(tmp_path, f"[universe]\npools_per_token = {count}\n")

    assert config.settings.universe.pools_per_token == count


@pytest.mark.parametrize("count", ["0", "-1", "21", "1.5", '"2"'])
def test_pools_per_token_out_of_range_is_rejected(tmp_path: Path, count: str) -> None:
    # GeckoTerminal sends at most 20 pools per token in one page.
    with pytest.raises(ConfigError) as excinfo:
        load(tmp_path, f"[universe]\npools_per_token = {count}\n")

    assert "universe.pools_per_token" in str(excinfo.value)


def test_min_liquidity_of_zero_is_accepted(tmp_path: Path) -> None:
    config = load(tmp_path, "[universe]\nmin_liquidity_usd = 0\n")

    assert config.settings.universe.min_liquidity_usd == 0


@pytest.mark.parametrize("amount", ["-1", "nan", "inf", '"lots"'])
def test_bad_min_liquidity_is_rejected(tmp_path: Path, amount: str) -> None:
    with pytest.raises(ConfigError) as excinfo:
        load(tmp_path, f"[universe]\nmin_liquidity_usd = {amount}\n")

    assert "universe.min_liquidity_usd" in str(excinfo.value)


# --- geckoterminal section -------------------------------------------------------------


def test_geckoterminal_defaults(tmp_path: Path) -> None:
    config = load(tmp_path, "")

    assert config.settings.geckoterminal == GeckoTerminalSettings()
    assert config.settings.geckoterminal.base_url == "https://api.geckoterminal.com/api/v2"
    assert config.settings.geckoterminal.timeout_seconds == 10
    assert config.settings.geckoterminal.calls_per_minute == 5


def test_geckoterminal_section_loads(tmp_path: Path) -> None:
    config = load(
        tmp_path,
        '[geckoterminal]\nbase_url = "https://gt.example.com/api/v2/"\n'
        "timeout_seconds = 4.5\ncalls_per_minute = 2\n",
    )

    assert config.settings.geckoterminal.base_url == "https://gt.example.com/api/v2"
    assert config.settings.geckoterminal.timeout_seconds == 4.5
    assert config.settings.geckoterminal.calls_per_minute == 2


@pytest.mark.parametrize(
    "url",
    [
        "http://api.geckoterminal.com/api/v2",
        "api.geckoterminal.com",
        "",
        "https://",
        "https://api.geckoterminal.com/api/v2?x=1",
    ],
)
def test_geckoterminal_base_url_must_be_https(tmp_path: Path, url: str) -> None:
    with pytest.raises(ConfigError) as excinfo:
        load(tmp_path, f'[geckoterminal]\nbase_url = "{url}"\n')

    assert "geckoterminal.base_url" in str(excinfo.value)


@pytest.mark.parametrize("url", ["http://127.0.0.1:8080/api/v2", "http://localhost:9000"])
def test_geckoterminal_base_url_may_be_plain_http_on_this_machine(url: str) -> None:
    assert GeckoTerminalSettings(base_url=url).base_url == url


@pytest.mark.parametrize("seconds", [0, -1, 61])
def test_geckoterminal_timeout_out_of_range_is_rejected(tmp_path: Path, seconds: int) -> None:
    with pytest.raises(ConfigError) as excinfo:
        load(tmp_path, f"[geckoterminal]\ntimeout_seconds = {seconds}\n")

    assert "geckoterminal.timeout_seconds" in str(excinfo.value)


@pytest.mark.parametrize("rate", [1, 30])
def test_geckoterminal_call_rate_limits_are_accepted(tmp_path: Path, rate: int) -> None:
    config = load(tmp_path, f"[geckoterminal]\ncalls_per_minute = {rate}\n")

    assert config.settings.geckoterminal.calls_per_minute == rate


@pytest.mark.parametrize("rate", ["0", "-5", "31", "2.5"])
def test_geckoterminal_call_rate_out_of_range_is_rejected(tmp_path: Path, rate: str) -> None:
    # 30 a minute is the most GeckoTerminal has ever documented; today it's about 5.
    with pytest.raises(ConfigError) as excinfo:
        load(tmp_path, f"[geckoterminal]\ncalls_per_minute = {rate}\n")

    assert "geckoterminal.calls_per_minute" in str(excinfo.value)


def test_unknown_geckoterminal_key_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as excinfo:
        load(tmp_path, "[geckoterminal]\ncalls_per_min = 5\n")

    assert "geckoterminal.calls_per_min" in str(excinfo.value)


# --- do_not_edit section (internal tuning) ---------------------------------------------


def test_geckoterminal_retry_waits_default_to_30_60_120(tmp_path: Path) -> None:
    config = load(tmp_path, "")

    assert config.settings.do_not_edit == DoNotEditSettings()
    assert config.settings.do_not_edit.geckoterminal == GeckoTerminalRetrySettings()
    assert config.settings.do_not_edit.geckoterminal.retry_waits_seconds == (30, 60, 120)


def test_geckoterminal_retry_waits_load(tmp_path: Path) -> None:
    config = load(tmp_path, "[do_not_edit.geckoterminal]\nretry_waits_seconds = [5, 10.5]\n")

    assert config.settings.do_not_edit.geckoterminal.retry_waits_seconds == (5, 10.5)


def test_no_retry_waits_means_no_retries(tmp_path: Path) -> None:
    config = load(tmp_path, "[do_not_edit.geckoterminal]\nretry_waits_seconds = []\n")

    assert config.settings.do_not_edit.geckoterminal.retry_waits_seconds == ()


@pytest.mark.parametrize("waits", ["[0]", "[-1]", "[601]", "[1, 2, 3, 4, 5, 6]", "30"])
def test_bad_retry_waits_are_rejected(tmp_path: Path, waits: str) -> None:
    with pytest.raises(ConfigError) as excinfo:
        load(tmp_path, f"[do_not_edit.geckoterminal]\nretry_waits_seconds = {waits}\n")

    assert "do_not_edit.geckoterminal.retry_waits_seconds" in str(excinfo.value)


def test_unknown_do_not_edit_key_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as excinfo:
        load(tmp_path, "[do_not_edit.geckoterminal]\nretry_wait_seconds = [1]\n")

    assert "do_not_edit.geckoterminal.retry_wait_seconds" in str(excinfo.value)


# --- coingecko and fx sections (USDT→INR rate) ----------------------------------------


def test_coingecko_and_fx_defaults(tmp_path: Path) -> None:
    settings = load(tmp_path, "").settings

    assert settings.coingecko == CoinGeckoSettings()
    assert settings.coingecko.base_url == "https://api.coingecko.com/api/v3"
    assert settings.coingecko.timeout_seconds == 10
    assert settings.fx == FxSettings()
    assert settings.fx.refresh_minutes == 30
    assert settings.fx.max_fallback_age_hours == 24
    assert settings.do_not_edit.coingecko == CoinGeckoRetrySettings()
    assert settings.do_not_edit.coingecko.retry_waits_seconds == (30, 30)
    assert settings.do_not_edit.fx == FxLimitSettings()
    assert settings.do_not_edit.fx.min_usdt_inr == Decimal(50)
    assert settings.do_not_edit.fx.max_usdt_inr == Decimal(200)


def test_coingecko_and_fx_sections_load(tmp_path: Path) -> None:
    settings = load(
        tmp_path,
        '[coingecko]\nbase_url = "https://cg.example.com/api/v3/"\ntimeout_seconds = 3\n'
        "[fx]\nrefresh_minutes = 60\nmax_fallback_age_hours = 12\n"
        "[do_not_edit.coingecko]\nretry_waits_seconds = [15]\n"
        "[do_not_edit.fx]\nmin_usdt_inr = 70.5\nmax_usdt_inr = 120\n",
    ).settings

    assert settings.coingecko.base_url == "https://cg.example.com/api/v3"
    assert settings.coingecko.timeout_seconds == 3
    assert settings.fx.refresh_minutes == 60
    assert settings.fx.max_fallback_age_hours == 12
    assert settings.do_not_edit.coingecko.retry_waits_seconds == (15,)
    assert settings.do_not_edit.fx.min_usdt_inr == Decimal("70.5")
    assert settings.do_not_edit.fx.max_usdt_inr == Decimal(120)


@pytest.mark.parametrize(
    "url", ["http://api.coingecko.com/api/v3", "api.coingecko.com", "", "https://x.com/?a=1"]
)
def test_coingecko_base_url_must_be_https(tmp_path: Path, url: str) -> None:
    with pytest.raises(ConfigError) as excinfo:
        load(tmp_path, f'[coingecko]\nbase_url = "{url}"\n')

    assert "coingecko.base_url" in str(excinfo.value)


def test_coingecko_base_url_may_be_plain_http_on_this_machine() -> None:
    url = "http://127.0.0.1:8080/api/v3"

    assert CoinGeckoSettings(base_url=url).base_url == url


@pytest.mark.parametrize("seconds", [0, -1, 61])
def test_coingecko_timeout_out_of_range_is_rejected(tmp_path: Path, seconds: int) -> None:
    with pytest.raises(ConfigError) as excinfo:
        load(tmp_path, f"[coingecko]\ntimeout_seconds = {seconds}\n")

    assert "coingecko.timeout_seconds" in str(excinfo.value)


@pytest.mark.parametrize("minutes", [5, 1440])
def test_fx_refresh_limits_are_accepted(tmp_path: Path, minutes: int) -> None:
    assert load(tmp_path, f"[fx]\nrefresh_minutes = {minutes}\n").settings.fx.refresh_minutes == (
        minutes
    )


@pytest.mark.parametrize("minutes", ["4", "0", "1441", "30.5", '"30"'])
def test_fx_refresh_out_of_range_is_rejected(tmp_path: Path, minutes: str) -> None:
    with pytest.raises(ConfigError) as excinfo:
        load(tmp_path, f"[fx]\nrefresh_minutes = {minutes}\n")

    assert "fx.refresh_minutes" in str(excinfo.value)


@pytest.mark.parametrize("hours", [1, 168])
def test_fx_fallback_age_limits_are_accepted(tmp_path: Path, hours: int) -> None:
    config = load(tmp_path, f"[fx]\nmax_fallback_age_hours = {hours}\n")

    assert config.settings.fx.max_fallback_age_hours == hours


@pytest.mark.parametrize("hours", ["0", "-1", "169", "1.5"])
def test_fx_fallback_age_out_of_range_is_rejected(tmp_path: Path, hours: str) -> None:
    with pytest.raises(ConfigError) as excinfo:
        load(tmp_path, f"[fx]\nmax_fallback_age_hours = {hours}\n")

    assert "fx.max_fallback_age_hours" in str(excinfo.value)


@pytest.mark.parametrize("waits", ["[0]", "[601]", "[1, 2, 3, 4, 5, 6]"])
def test_bad_coingecko_retry_waits_are_rejected(tmp_path: Path, waits: str) -> None:
    with pytest.raises(ConfigError) as excinfo:
        load(tmp_path, f"[do_not_edit.coingecko]\nretry_waits_seconds = {waits}\n")

    assert "do_not_edit.coingecko.retry_waits_seconds" in str(excinfo.value)


@pytest.mark.parametrize(
    ("low", "high"), [("100", "100"), ("120", "80"), ("0", "200"), ("-5", "200"), ("nan", "200")]
)
def test_bad_sane_fx_range_is_rejected(tmp_path: Path, low: str, high: str) -> None:
    with pytest.raises(ConfigError) as excinfo:
        load(tmp_path, f"[do_not_edit.fx]\nmin_usdt_inr = {low}\nmax_usdt_inr = {high}\n")

    assert "do_not_edit.fx" in str(excinfo.value)


def test_unknown_fx_key_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as excinfo:
        load(tmp_path, "[fx]\nrefresh_mins = 30\n")

    assert "fx.refresh_mins" in str(excinfo.value)


# --- committed templates stay in sync with the code ------------------------------------


def test_example_config_loads_and_matches_defaults(tmp_path: Path) -> None:
    config = load_config(REPO_ROOT / "config.example.toml", tmp_path / ".env")

    assert config.settings == Settings()


def test_example_config_has_a_one_line_comment_above_every_setting() -> None:
    """Every setting in the template has its own comment line right above it."""
    lines = (REPO_ROOT / "config.example.toml").read_text(encoding="utf-8").splitlines()
    for number, line in enumerate(lines):
        if not line or line.startswith(("#", "[")):
            continue
        assert "=" in line, f"line {number + 1}: {line!r}"
        above = lines[number - 1]
        assert above.startswith("# "), f"line {number + 1} has no comment above: {line!r}"
        assert number < 2 or not lines[number - 2].startswith("#"), (
            f"line {number + 1}: the comment above {line!r} is more than one line"
        )


def test_example_config_warns_before_the_do_not_edit_section() -> None:
    text = (REPO_ROOT / "config.example.toml").read_text(encoding="utf-8")
    before, _, _ = text.partition("[do_not_edit")

    assert "[do_not_edit" in text
    assert "break" in before.splitlines()[-1].lower()


def test_example_env_lists_exactly_the_known_secrets() -> None:
    lines = (REPO_ROOT / ".env.example").read_text(encoding="utf-8").splitlines()
    names = {
        line.split("=", 1)[0].strip()
        for line in lines
        if line.strip() and not line.lstrip().startswith("#")
    }

    assert names == {name.upper() for name in Secrets.model_fields}
    assert names == set(SECRET_ENV_VARS)


def test_example_env_has_no_values() -> None:
    lines = (REPO_ROOT / ".env.example").read_text(encoding="utf-8").splitlines()
    for line in lines:
        if line.strip() and not line.lstrip().startswith("#"):
            assert line.split("=", 1)[1].strip() == "", line


# --- secrets ---------------------------------------------------------------------------


def test_secrets_are_optional(tmp_path: Path) -> None:
    config = load(tmp_path, "")

    assert config.secrets.binance_api_key is None
    assert config.secrets.binance_api_secret is None
    assert config.secrets.notion_token is None
    assert config.secrets.notion_database_id is None


def test_secrets_are_read_from_env_file(tmp_path: Path) -> None:
    config = load(tmp_path, "", env="BINANCE_API_KEY=key-from-file\nNOTION_TOKEN=tok\n")

    assert config.secrets.binance_api_key is not None
    assert config.secrets.binance_api_key.get_secret_value() == "key-from-file"
    assert config.secrets.notion_token is not None
    assert config.secrets.notion_token.get_secret_value() == "tok"


def test_real_env_var_overrides_env_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BINANCE_API_KEY", "key-from-env")

    config = load(tmp_path, "", env="BINANCE_API_KEY=key-from-file\n")

    assert config.secrets.binance_api_key is not None
    assert config.secrets.binance_api_key.get_secret_value() == "key-from-env"


def test_empty_secret_counts_as_unset(tmp_path: Path) -> None:
    config = load(tmp_path, "", env="BINANCE_API_KEY=\nNOTION_TOKEN=\n")

    assert config.secrets.binance_api_key is None
    assert config.secrets.notion_token is None


def test_unrelated_env_file_entries_are_ignored(tmp_path: Path) -> None:
    config = load(tmp_path, "", env="SOMETHING_ELSE=1\n")

    assert config.secrets.binance_api_key is None


def test_secret_values_never_appear_in_repr(tmp_path: Path) -> None:
    config = load(tmp_path, "", env="BINANCE_API_SECRET=supersecret123\n")

    assert "supersecret123" not in repr(config)
    assert "supersecret123" not in str(config)
