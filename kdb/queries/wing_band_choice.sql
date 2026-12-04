-- Wing band choice: for every hour, take the band BTC sat in 20-25 min before
-- close (roughly when the wing buys) and ask where BTC actually settled
-- (official expiration_value): IN that band, one band UP, or one band DOWN.
-- Grouped by the bot's own z-score and regime at that moment.
-- Run from the project folder:  duckdb recordings/kalshi.duckdb < kdb/queries/wing_band_choice.sql
SET TimeZone = 'UTC';
CREATE OR REPLACE VIEW regime AS
  SELECT * FROM read_parquet('recordings/parquet/quotes/*/*.parquet', hive_partitioning=true);

WITH snap AS (
  SELECT event, min(ts) AS ts FROM bands
  WHERE mins_left BETWEEN 20 AND 25 GROUP BY event),
occ AS (
  SELECT b.event, b.ts, b.spot, b.lo, b.hi, (b.hi - b.lo) AS w, b.expiration_value AS v,
         (b.bid + b.ask) / 2 AS mid
  FROM bands b JOIN snap USING (event, ts)
  WHERE b.spot BETWEEN b.lo AND b.hi AND b.bid > 0 AND b.ask > 0 AND (b.hi - b.lo) < 150),
j AS (
  SELECT o.*, r.regime, r.z, r.mom
  FROM occ o ASOF JOIN regime r ON o.ts >= r.ts)
SELECT
  regime IN ('RANGING', 'REVERTING') AS tradeable,
  CASE WHEN z <= -1 THEN '1: z<=-1' WHEN z >= 1 THEN '3: z>=+1' ELSE '2: |z|<1' END AS z_bucket,
  count(*) AS n_hours,
  round(avg(mid), 3)                                   AS wing_price,
  round(avg((v BETWEEN lo AND hi)::INT), 3)            AS p_in,
  round(avg((v > hi AND v <= hi + w)::INT), 3)         AS p_next_up,
  round(avg((v < lo AND v >= lo - w)::INT), 3)         AS p_next_down,
  round(avg((v > hi + w OR v < lo - w)::INT), 3)       AS p_further
FROM j
GROUP BY ALL
ORDER BY tradeable DESC, z_bucket;
