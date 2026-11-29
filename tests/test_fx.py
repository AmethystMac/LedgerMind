"""USDT→INR rate: the CoinGecko client, the saved rate, the last-known fallback and the fx job.

HTTP goes through httpx's built-in mock transport, answering with a reply recorded from the live
API (tests/fixtures/coingecko/), so no test touches the network. Waits between retries go to a
fake clock, so they cost nothing.
"""

import asyncio
import logging
import sqlite3
from collections.abc import Coroutine, Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, TypeVar

import httpx
import pytest

from fake_geckoterminal import FakeApi, FakeTime
from ledgermind.config import (
    CoinGeckoRetrySettings,
    CoinGeckoSettings,
    FxLimitSettings,
    FxSettings,
)
from ledgermind.db.migrate import open_database
from ledgermind.db.repo import insert_fx_rate, latest_fx_rate
from ledgermind.jobs import JobError
from ledgermind.sources.fx import (
    CoinGecko,
    CoinGeckoDataError,
    CoinGeckoError,
    CoinGeckoPrice,
    CoinGeckoRateLimitError,
    CoinGeckoRequestError,
    CoinGeckoUnavailableError,
    FxRate,
    FxUnavailableError,
    current_usdt_inr,
    refresh_fx,
)

LOGGER = "ledgermind.sources.fx"
PRICE_PATH = "/api/v3/simple/price"
# Recorded from the live API on 2026-11-29: {"tether": {"inr": 92.9, "last_updated_at": ...}}
FIXTURE = (
    Path(__file__).parent / "fixtures" / "coingecko" / "simple_price_tether_inr.json"
).read_text(encoding="utf-8")
FIXTURE_UPDATED_AT = datetime(2026, 11, 29, 18, 0, 45, tzinfo=UTC)

NOW = datetime(2026, 11, 29, 18, 1, 0, tzinfo=UTC)
FX = FxSettings()  # refresh every 30 minutes, fall back for at most 24 hours
LIMITS = FxLimitSettings()  # a sane rate is between 50 and 200

T = TypeVar("T")


def run(coroutine: Coroutine[Any, Any, T]) -> T:
    return asyncio.run(coroutine)


@pytest.fixture
def clock() -> FakeTime:
    return FakeTime()


@pytest.fixture
def api(clock: FakeTime) -> FakeApi:
    return FakeApi(clock)


@pytest.fixture
def db(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    conn = open_database(tmp_path / "ledgermind.db")
    yield conn
    conn.close()


def client(
    api: FakeApi, clock: FakeTime, *, retry_waits: tuple[float, ...] = (30, 30)
) -> CoinGecko:
    return CoinGecko(
        CoinGeckoSettings(base_url="https://api.coingecko.com/api/v3"),
        CoinGeckoRetrySettings(retry_waits_seconds=retry_waits),
        transport=httpx.MockTransport(api.handle),
        sleep=clock.sleep,
    )


def reply_rate(api: FakeApi, inr: str, *, updated_at: str = "1795975245") -> None:
    """Queue a reply with the rate written exactly as given (CoinGecko sends a JSON number)."""
    api.reply(PRICE_PATH, raw=f'{{"tether":{{"inr":{inr},"last_updated_at":{updated_at}}}}}')


def fetch(api: FakeApi, clock: FakeTime, **kwargs: Any) -> CoinGeckoPrice:
    async def go() -> CoinGeckoPrice:
        async with client(api, clock, **kwargs) as cg:
            return await cg.usdt_inr_price()

    return run(go())


def save(db: sqlite3.Connection, rate: str, fetched_at: datetime) -> None:
    insert_fx_rate(
        db,
        usdt_inr_rate=Decimal(rate),
        fetched_at=fetched_at,
        source="coingecko",
        source_updated_at=None,
    )


def current(
    db: sqlite3.Connection,
    api: FakeApi,
    clock: FakeTime,
    *,
    now: datetime = NOW,
    force_refresh: bool = False,
    fx: FxSettings = FX,
) -> FxRate:
    async def go() -> FxRate:
        async with client(api, clock, retry_waits=()) as cg:
            return await current_usdt_inr(
                db, cg, fx, LIMITS, now=lambda: now, force_refresh=force_refresh
            )

    return run(go())


def job(db: sqlite3.Connection, api: FakeApi, clock: FakeTime) -> int:
    async def go() -> int:
        async with client(api, clock, retry_waits=()) as cg:
            return await refresh_fx(db, cg, FX, LIMITS, now=lambda: NOW)

    return run(go())


def saved_rows(db: sqlite3.Connection) -> list[tuple[str, str, str, str | None]]:
    return db.execute(
        "SELECT fetched_at, usdt_inr_rate, source, source_updated_at FROM fx_rates ORDER BY id"
    ).fetchall()


def fx_messages(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == LOGGER]


# --- the CoinGecko client: one call ----------------------------------------------------


def test_reads_the_rate_exactly_and_when_coingecko_updated_it(
    api: FakeApi, clock: FakeTime
) -> None:
    api.reply(PRICE_PATH, raw=FIXTURE)

    price = fetch(api, clock)

    assert price == CoinGeckoPrice(usdt_inr=Decimal("92.9"), updated_at=FIXTURE_UPDATED_AT)
    assert isinstance(price.usdt_inr, Decimal)


def test_keeps_every_digit_coingecko_sends(api: FakeApi, clock: FakeTime) -> None:
    # Read as a float, 88.123456789012345 would lose its last digits.
    reply_rate(api, "88.123456789012345")

    assert fetch(api, clock).usdt_inr == Decimal("88.123456789012345")


def test_asks_for_tethers_price_in_rupees_without_a_key(api: FakeApi, clock: FakeTime) -> None:
    api.reply(PRICE_PATH, raw=FIXTURE)

    fetch(api, clock)

    [(_, request)] = api.requests
    assert request.url.host == "api.coingecko.com"
    assert request.url.path == PRICE_PATH
    assert dict(request.url.params) == {
        "ids": "tether",
        "vs_currencies": "inr",
        "include_last_updated_at": "true",
    }
    headers = {name.lower() for name in request.headers}
    assert not {"x-cg-demo-api-key", "x-cg-pro-api-key", "authorization"} & headers


def test_a_missing_update_time_is_not_an_error(api: FakeApi, clock: FakeTime) -> None:
    api.reply(PRICE_PATH, raw='{"tether":{"inr":92.9}}')

    assert fetch(api, clock) == CoinGeckoPrice(usdt_inr=Decimal("92.9"), updated_at=None)


@pytest.mark.parametrize(
    "body",
    [
        "{}",
        '{"tether":{}}',
        '{"tether":{"usd":1.0}}',
        '{"tether":{"inr":"92.9"}}',
        '{"tether":{"inr":null}}',
        '{"tether":{"inr":0}}',
        '{"tether":{"inr":-92.9}}',
        '{"tether":{"inr":NaN}}',
        '{"tether":{"inr":Infinity}}',
        "[]",
        "<html>not json</html>",
    ],
    ids=[
        "empty",
        "no-rate",
        "no-inr",
        "rate-as-text",
        "null",
        "zero",
        "negative",
        "nan",
        "infinity",
        "list",
        "html",
    ],
)
def test_an_unusable_reply_is_a_data_error(api: FakeApi, clock: FakeTime, body: str) -> None:
    api.reply(PRICE_PATH, raw=body)

    with pytest.raises(CoinGeckoDataError):
        fetch(api, clock)


# --- the CoinGecko client: retries and errors ------------------------------------------


@pytest.mark.parametrize("status", [429, 500, 502, 503])
def test_rate_limit_and_server_errors_are_retried_after_each_wait(
    api: FakeApi, clock: FakeTime, status: int
) -> None:
    api.reply(PRICE_PATH, raw="<html>busy</html>", status=status)
    api.reply(PRICE_PATH, raw="<html>busy</html>", status=status)
    api.reply(PRICE_PATH, raw=FIXTURE)

    price = fetch(api, clock)

    assert price.usdt_inr == Decimal("92.9")
    assert clock.sleeps == [30, 30]
    assert len(api.requests) == 3


def test_a_timeout_is_retried(api: FakeApi, clock: FakeTime) -> None:
    api.fail(PRICE_PATH, httpx.ReadTimeout)
    api.reply(PRICE_PATH, raw=FIXTURE)

    assert fetch(api, clock).usdt_inr == Decimal("92.9")
    assert clock.sleeps == [30]


def test_rate_limit_after_every_retry_fails(api: FakeApi, clock: FakeTime) -> None:
    body = '{"status":{"error_code":429,"error_message":"You\'ve exceeded the Rate Limit."}}'
    for _ in range(3):
        api.reply(PRICE_PATH, raw=body, status=429)

    with pytest.raises(CoinGeckoRateLimitError) as excinfo:
        fetch(api, clock)

    assert excinfo.value.status == 429
    assert "429" in str(excinfo.value)
    assert "exceeded the Rate Limit" in str(excinfo.value)
    assert len(api.requests) == 3


def test_server_error_after_every_retry_fails(api: FakeApi, clock: FakeTime) -> None:
    for _ in range(3):
        api.reply(PRICE_PATH, raw="<html>bad gateway</html>", status=502)

    with pytest.raises(CoinGeckoUnavailableError) as excinfo:
        fetch(api, clock)

    assert excinfo.value.status == 502


def test_no_retry_waits_means_one_try(api: FakeApi, clock: FakeTime) -> None:
    api.reply(PRICE_PATH, raw="<html>busy</html>", status=503)

    with pytest.raises(CoinGeckoUnavailableError):
        fetch(api, clock, retry_waits=())

    assert len(api.requests) == 1
    assert clock.sleeps == []


@pytest.mark.parametrize("status", [400, 401, 403, 404])
def test_other_client_errors_fail_at_once(api: FakeApi, clock: FakeTime, status: int) -> None:
    api.reply(PRICE_PATH, raw='{"error":"invalid vs_currency"}', status=status)

    with pytest.raises(CoinGeckoRequestError) as excinfo:
        fetch(api, clock)

    assert excinfo.value.status == status
    assert "invalid vs_currency" in str(excinfo.value)
    assert len(api.requests) == 1


def test_a_network_error_fails_at_once(api: FakeApi, clock: FakeTime) -> None:
    api.fail(PRICE_PATH, httpx.ConnectError)

    with pytest.raises(CoinGeckoUnavailableError) as excinfo:
        fetch(api, clock)

    assert excinfo.value.status is None
    assert "network error" in str(excinfo.value)
    assert len(api.requests) == 1


def test_errors_never_chain_the_http_library_exception(api: FakeApi, clock: FakeTime) -> None:
    api.fail(PRICE_PATH, httpx.ConnectError)

    with pytest.raises(CoinGeckoError) as excinfo:
        fetch(api, clock, retry_waits=())

    assert excinfo.value.__cause__ is None
    assert excinfo.value.__suppress_context__


# --- the CoinGecko client: logging -----------------------------------------------------


def test_logs_one_line_per_call(
    api: FakeApi, clock: FakeTime, caplog: pytest.LogCaptureFixture
) -> None:
    api.reply(PRICE_PATH, raw=FIXTURE)

    with caplog.at_level(logging.INFO, logger=LOGGER):
        fetch(api, clock)

    [line] = fx_messages(caplog)
    assert "simple/price" in line
    assert "HTTP 200" in line
    assert " ms" in line


def test_logs_one_warning_per_failed_attempt(
    api: FakeApi, clock: FakeTime, caplog: pytest.LogCaptureFixture
) -> None:
    api.reply(PRICE_PATH, raw="<html>busy</html>", status=503)
    api.reply(PRICE_PATH, raw=FIXTURE)

    with caplog.at_level(logging.INFO, logger=LOGGER):
        fetch(api, clock)

    warnings = [r for r in caplog.records if r.name == LOGGER and r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "503" in warnings[0].getMessage()
    assert "retrying" in warnings[0].getMessage()


def test_never_logs_the_reply_body(
    api: FakeApi, clock: FakeTime, caplog: pytest.LogCaptureFixture
) -> None:
    api.reply(PRICE_PATH, raw="<html>BODY-MARKER</html>", status=502)
    api.reply(PRICE_PATH, raw='{"tether":{"inr":92.9},"BODY-MARKER":1}')

    with caplog.at_level(logging.DEBUG):
        fetch(api, clock, retry_waits=(30,))

    assert "BODY-MARKER" not in caplog.text


# --- the current rate: saved, fetched, or last-known -----------------------------------


def test_with_nothing_saved_fetches_saves_and_returns_the_rate(
    db: sqlite3.Connection, api: FakeApi, clock: FakeTime
) -> None:
    api.reply(PRICE_PATH, raw=FIXTURE)

    rate = current(db, api, clock)

    assert rate == FxRate(
        usdt_inr_rate=Decimal("92.9"),
        fetched_at=NOW,
        source_updated_at=FIXTURE_UPDATED_AT,
        is_fallback=False,
    )
    assert saved_rows(db) == [
        ("2026-11-29T18:01:00.000+00:00", "92.9", "coingecko", "2026-11-29T18:00:45.000+00:00")
    ]


def test_a_rate_saved_less_than_the_refresh_time_ago_is_used_without_a_call(
    db: sqlite3.Connection, api: FakeApi, clock: FakeTime
) -> None:
    save(db, "91.5", NOW - timedelta(minutes=29, seconds=59))

    rate = current(db, api, clock)

    assert rate.usdt_inr_rate == Decimal("91.5")
    assert not rate.is_fallback
    assert api.requests == []


def test_a_rate_saved_the_refresh_time_ago_is_fetched_again(
    db: sqlite3.Connection, api: FakeApi, clock: FakeTime
) -> None:
    save(db, "91.5", NOW - timedelta(minutes=30))
    api.reply(PRICE_PATH, raw=FIXTURE)

    rate = current(db, api, clock)

    assert rate.usdt_inr_rate == Decimal("92.9")
    assert len(api.requests) == 1
    assert len(saved_rows(db)) == 2


def test_the_refresh_time_comes_from_the_settings(
    db: sqlite3.Connection, api: FakeApi, clock: FakeTime
) -> None:
    save(db, "91.5", NOW - timedelta(minutes=10))
    api.reply(PRICE_PATH, raw=FIXTURE)

    rate = current(db, api, clock, fx=FxSettings(refresh_minutes=5))

    assert rate.usdt_inr_rate == Decimal("92.9")


def test_force_refresh_fetches_even_when_the_saved_rate_is_fresh(
    db: sqlite3.Connection, api: FakeApi, clock: FakeTime
) -> None:
    save(db, "91.5", NOW - timedelta(minutes=1))
    api.reply(PRICE_PATH, raw=FIXTURE)

    rate = current(db, api, clock, force_refresh=True)

    assert rate.usdt_inr_rate == Decimal("92.9")
    assert len(api.requests) == 1


def test_when_coingecko_fails_the_last_known_rate_is_used_and_logged(
    db: sqlite3.Connection, api: FakeApi, clock: FakeTime, caplog: pytest.LogCaptureFixture
) -> None:
    saved_at = NOW - timedelta(hours=3, minutes=10)
    save(db, "91.5", saved_at)
    api.fail(PRICE_PATH, httpx.ConnectError)

    with caplog.at_level(logging.INFO, logger=LOGGER):
        rate = current(db, api, clock)

    assert rate == FxRate(
        usdt_inr_rate=Decimal("91.5"),
        fetched_at=saved_at,
        source_updated_at=None,
        is_fallback=True,
    )
    assert len(saved_rows(db)) == 1  # the fallback is not saved again
    fallback = [m for m in fx_messages(caplog) if "last-known" in m]
    assert len(fallback) == 1
    assert "91.5" in fallback[0]
    assert "3 h 10 min old" in fallback[0]
    assert "network error" in fallback[0]
    level = next(r.levelno for r in caplog.records if "last-known" in r.getMessage())
    assert level == logging.WARNING


def test_a_last_known_rate_exactly_24_hours_old_is_still_used(
    db: sqlite3.Connection, api: FakeApi, clock: FakeTime
) -> None:
    save(db, "91.5", NOW - timedelta(hours=24))
    api.reply(PRICE_PATH, raw="<html>down</html>", status=503)

    rate = current(db, api, clock)

    assert rate.usdt_inr_rate == Decimal("91.5")
    assert rate.is_fallback


def test_a_last_known_rate_over_24_hours_old_is_refused_with_details(
    db: sqlite3.Connection, api: FakeApi, clock: FakeTime
) -> None:
    save(db, "91.5", NOW - timedelta(hours=24, seconds=1))
    api.reply(PRICE_PATH, raw="<html>down</html>", status=503)

    with pytest.raises(FxUnavailableError) as excinfo:
        current(db, api, clock)

    message = str(excinfo.value)
    assert "503" in message  # why CoinGecko failed
    assert "91.5" in message  # the rate it refused
    assert "2026-11-28T18:00:59" in message  # when that rate was fetched
    assert "24 h" in message  # the limit
    assert excinfo.value.__cause__ is None


def test_the_fallback_limit_comes_from_the_settings(
    db: sqlite3.Connection, api: FakeApi, clock: FakeTime
) -> None:
    save(db, "91.5", NOW - timedelta(hours=2))
    api.reply(PRICE_PATH, raw="<html>down</html>", status=503)

    with pytest.raises(FxUnavailableError):
        current(db, api, clock, fx=FxSettings(max_fallback_age_hours=1))


def test_with_nothing_saved_and_coingecko_down_there_is_no_rate(
    db: sqlite3.Connection, api: FakeApi, clock: FakeTime
) -> None:
    api.fail(PRICE_PATH, httpx.ConnectError)

    with pytest.raises(FxUnavailableError) as excinfo:
        current(db, api, clock)

    assert "no rate has been saved yet" in str(excinfo.value)
    assert "network error" in str(excinfo.value)


@pytest.mark.parametrize("inr", ["49.99", "200.01", "0.0929", "9290"])
def test_a_rate_outside_the_sane_range_is_never_saved_or_used(
    db: sqlite3.Connection, api: FakeApi, clock: FakeTime, inr: str
) -> None:
    save(db, "91.5", NOW - timedelta(hours=1))
    reply_rate(api, inr)

    rate = current(db, api, clock)

    assert rate.usdt_inr_rate == Decimal("91.5")
    assert rate.is_fallback
    assert len(saved_rows(db)) == 1


def test_an_insane_rate_with_nothing_saved_says_why(
    db: sqlite3.Connection, api: FakeApi, clock: FakeTime
) -> None:
    reply_rate(api, "9290")

    with pytest.raises(FxUnavailableError) as excinfo:
        current(db, api, clock)

    assert "9290" in str(excinfo.value)
    assert "50" in str(excinfo.value)
    assert "200" in str(excinfo.value)
    assert saved_rows(db) == []


@pytest.mark.parametrize("inr", ["50", "200"])
def test_the_edges_of_the_sane_range_are_accepted(
    db: sqlite3.Connection, api: FakeApi, clock: FakeTime, inr: str
) -> None:
    reply_rate(api, inr)

    rate = current(db, api, clock)

    assert rate.usdt_inr_rate == Decimal(inr)
    assert not rate.is_fallback


# --- the fx job ------------------------------------------------------------------------


def test_job_fetches_and_saves_one_rate(
    db: sqlite3.Connection, api: FakeApi, clock: FakeTime
) -> None:
    api.reply(PRICE_PATH, raw=FIXTURE)

    assert job(db, api, clock) == 1
    assert [row[1] for row in saved_rows(db)] == ["92.9"]


def test_job_fetches_even_when_the_saved_rate_is_fresh(
    db: sqlite3.Connection, api: FakeApi, clock: FakeTime
) -> None:
    # The job runs every 30 minutes; skipping fresh rates would skip every other run.
    save(db, "91.5", NOW - timedelta(minutes=29))
    api.reply(PRICE_PATH, raw=FIXTURE)

    assert job(db, api, clock) == 1
    assert len(api.requests) == 1
    assert len(saved_rows(db)) == 2


def test_job_fails_when_it_had_to_fall_back(
    db: sqlite3.Connection, api: FakeApi, clock: FakeTime
) -> None:
    save(db, "91.5", NOW - timedelta(hours=1))
    api.fail(PRICE_PATH, httpx.ConnectError)

    with pytest.raises(JobError) as excinfo:
        job(db, api, clock)

    assert "last-known" in str(excinfo.value)
    assert "91.5" in str(excinfo.value)
    assert len(saved_rows(db)) == 1


def test_job_fails_when_there_is_no_rate_at_all(
    db: sqlite3.Connection, api: FakeApi, clock: FakeTime
) -> None:
    api.fail(PRICE_PATH, httpx.ConnectError)

    with pytest.raises(JobError) as excinfo:
        job(db, api, clock)

    assert "no rate has been saved yet" in str(excinfo.value)


def test_latest_saved_rate_is_what_the_job_wrote(
    db: sqlite3.Connection, api: FakeApi, clock: FakeTime
) -> None:
    api.reply(PRICE_PATH, raw=FIXTURE)

    job(db, api, clock)

    latest = latest_fx_rate(db)
    assert latest is not None
    assert latest.usdt_inr_rate == Decimal("92.9")
    assert latest.fetched_at == NOW
