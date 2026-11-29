-- LedgerMind schema, version 2: pools get an on/off switch.
--
-- Never edit this file once a real database has been created from it.
--
-- A pool that drops out of a token's top pools can't be deleted once trades point to it, so it
-- is switched off instead (active = 0); only active pools are watched.

ALTER TABLE pools ADD COLUMN active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1));

-- When pool discovery last wrote this row (UTC ISO-8601); NULL for rows from before version 2.
ALTER TABLE pools ADD COLUMN updated_at TEXT;
