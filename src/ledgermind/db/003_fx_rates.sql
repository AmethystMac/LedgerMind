-- LedgerMind schema, version 3: saved USDT→INR rates.
--
-- Never edit this file once a real database has been created from it.
--
-- One row per rate fetched from CoinGecko (about 48 a day). The newest row is the rate in use,
-- and the one the bot falls back to while CoinGecko can't be reached. A last-known rate that is
-- reused is not saved again.

CREATE TABLE fx_rates (
    id                INTEGER PRIMARY KEY,
    fetched_at        TEXT NOT NULL,          -- when the bot got the rate (UTC ISO-8601)
    usdt_inr_rate     TEXT NOT NULL,          -- rupees per 1 USDT, exact decimal
    source            TEXT NOT NULL,          -- where it came from, e.g. coingecko
    source_updated_at TEXT                    -- when the source last updated it, if it says
) STRICT;

CREATE INDEX fx_rates_fetched_at ON fx_rates (fetched_at);
