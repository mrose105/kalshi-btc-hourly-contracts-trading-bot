-- Run once per session from the project folder:   .read kdb/queries/00_setup.sql
-- Then any other file:                             .read kdb/queries/11_where_we_lose.sql
-- Change the window for every query:               SET VARIABLE since = DATE '2026-11-01';
SET TimeZone = 'America/New_York';
SET VARIABLE since = DATE '2026-09-01';   -- default: after the RANGE_WIDTH fix settled in
CREATE OR REPLACE VIEW trips  AS SELECT * FROM 'recordings/parquet/trips.parquet';
CREATE OR REPLACE VIEW regime AS SELECT * FROM read_parquet('recordings/parquet/quotes/*/*.parquet', hive_partitioning=true);
-- NO trades in the window, closed only. All $ are NET of Kalshi fees.
CREATE OR REPLACE VIEW nos AS
  SELECT *, (net > 0) AS profit FROM trips
  WHERE strategy = 'BOUNDARY_NO' AND net IS NOT NULL AND date_et >= getvariable('since');
CREATE OR REPLACE VIEW wings AS
  SELECT *, (net > 0) AS profit FROM trips
  WHERE strategy = 'WING' AND net IS NOT NULL AND date_et >= getvariable('since');
SELECT getvariable('since') AS since, (SELECT count(*) FROM nos) AS no_trades, (SELECT count(*) FROM wings) AS wings,
       (SELECT max(date_et) FROM trips) AS trips_through, (SELECT max(ts) FROM regime) AS regime_through;
