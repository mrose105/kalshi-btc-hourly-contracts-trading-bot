-- 25_thesis.sql  — does YES overshoot / linger after BTC moves?  (band_snaps)
-- Build data:  python3 kdb/band_snaps.py      (incremental; new days only)
-- Run:         .read kdb/queries/25_thesis.sql   (no 00_setup needed)
--
-- Units: every edge is $ per 1 contract, settled on Kalshi's official result.
--   no_edge  = what a NO bought at (1 - YES bid) makes at settlement, before fees
--            = yes_bid - won          (+ means YES was overpriced = NO cheap)
--   yes_edge = won - yes_ask          (+ means YES was underpriced)
-- t_days = mean of daily means / sd * sqrt(days). Minute rows within a day are
-- heavily correlated, so ONLY t_days is a fair measure of signal; ignore n.
-- mv300 = $ spot moved in the last 5 min, signed: + = TOWARD this band.

CREATE OR REPLACE VIEW snaps AS
SELECT s.*,
       CASE WHEN st.expiration_value IS NULL THEN NULL
            WHEN st.expiration_value >= s.lo AND st.expiration_value <= s.hi THEN 1.0 ELSE 0.0 END AS won,
       (s.book_bid + s.book_ask) / 2 AS mid
FROM read_parquet('recordings/parquet/band_snaps/*/*.parquet', hive_partitioning=true) s
LEFT JOIN read_parquet('recordings/parquet/settlements.parquet') st ON st.event = s.event
WHERE s.book_bid > 0 AND s.book_ask < 1 AND s.book_ask > s.book_bid;

-- day-clustered t for a per-row value v, grouped by whatever the caller groups by
CREATE OR REPLACE MACRO mv_bucket(x) AS
  CASE WHEN x IS NULL THEN '?'
       WHEN x <= -100 THEN 'a: away >100'
       WHEN x <= -30  THEN 'b: away 30-100'
       WHEN x <   30  THEN 'c: flat'
       WHEN x <  100  THEN 'd: toward 30-100'
       ELSE                'e: toward >100' END;

.print '== 0. coverage =='
SELECT count(DISTINCT day) AS n_day, count(DISTINCT snap) AS n_snap,
       count(DISTINCT snap) FILTER (WHERE is_fire) AS fire_snaps,
       round(avg((won IS NOT NULL)::INT), 3) AS settled_share,
       min(day) AS first_day, max(day) AS last_day
FROM snaps;

.print ''
.print '== 1. THE THESIS MAP: off-spot bands (k != 0), every minute, 5-55 min left =='
.print '   rows = how far the band is (|k| bands) x how spot moved relative to it in 5 min'
.print '   no_edge > 0 with |t_days| > 2 in both halves = YES overpriced there'
WITH r AS (
  SELECT day, abs(k) AS band_k, mv_bucket(mv300) AS move5, book_bid - won AS v,
         mid, won
  FROM snaps WHERE is_minute AND k <> 0 AND abs(k) <= 3
    AND mins_left BETWEEN 5 AND 55 AND won IS NOT NULL),
d AS (SELECT band_k, move5, day, avg(v) AS dv, count(*) AS c, avg(mid) AS m, avg(won) AS w
      FROM r GROUP BY ALL)
SELECT band_k, move5, sum(c) AS n_rows, count(*) AS n_day,
       round(sum(m*c)/sum(c), 3) AS implied, round(sum(w*c)/sum(c), 3) AS realized,
       round(avg(dv), 4) AS no_edge,
       round(avg(dv) / nullif(stddev_samp(dv), 0) * sqrt(count(*)), 2) AS t_days
FROM d GROUP BY ALL ORDER BY band_k, move5;

.print ''
.print '== 2. Same map split by time left (|k| = 1 and 2 only) =='
WITH r AS (
  SELECT day, abs(k) AS band_k,
         CASE WHEN mins_left > 30 THEN '1: 30-55m' WHEN mins_left > 15 THEN '2: 15-30m'
              ELSE '3: 5-15m' END AS time_left,
         mv_bucket(mv300) AS move5, book_bid - won AS v
  FROM snaps WHERE is_minute AND abs(k) IN (1, 2) AND mins_left BETWEEN 5 AND 55 AND won IS NOT NULL),
d AS (SELECT band_k, time_left, move5, day, avg(v) AS dv, count(*) AS c FROM r GROUP BY ALL)
SELECT band_k, time_left, move5, sum(c) AS n_rows, count(*) AS n_day,
       round(avg(dv), 4) AS no_edge,
       round(avg(dv) / nullif(stddev_samp(dv), 0) * sqrt(count(*)), 2) AS t_days
FROM d GROUP BY ALL ORDER BY band_k, time_left, move5;

.print ''
.print '== 3. LINGER: off-spot bands spot WAS IN during the last 15 min vs never =='
WITH r AS (
  SELECT day, abs(k) AS band_k, in_band_15m AS spot_was_here, book_bid - won AS v, mid, won
  FROM snaps WHERE is_minute AND abs(k) IN (1, 2) AND mins_left BETWEEN 5 AND 55 AND won IS NOT NULL),
d AS (SELECT band_k, spot_was_here, day, avg(v) AS dv, count(*) AS c, avg(mid) AS m, avg(won) AS w
      FROM r GROUP BY ALL)
SELECT band_k, spot_was_here, sum(c) AS n_rows, count(*) AS n_day,
       round(sum(m*c)/sum(c), 3) AS implied, round(sum(w*c)/sum(c), 3) AS realized,
       round(avg(dv), 4) AS no_edge,
       round(avg(dv) / nullif(stddev_samp(dv), 0) * sqrt(count(*)), 2) AS t_days
FROM d GROUP BY ALL ORDER BY ALL;

.print ''
.print '== 4. The BOT''s conditioning: |z| >= 1, RANGING/REVERTING, by side of z =='
.print '   k_z > 0 = continuation side (where BOUNDARY_NO sells), k_z < 0 = reversion side'
WITH r AS (
  SELECT day, k_z, book_bid - won AS v, won - book_ask AS vy, mid, won
  FROM snaps WHERE is_minute AND abs(z) >= 1 AND regime IN ('RANGING', 'REVERTING')
    AND k_z BETWEEN -3 AND 3 AND mins_left BETWEEN 5 AND 55 AND won IS NOT NULL),
d AS (SELECT k_z, day, avg(v) AS dv, avg(vy) AS dy, count(*) AS c, avg(mid) AS m, avg(won) AS w
      FROM r GROUP BY ALL)
SELECT k_z, sum(c) AS n_rows, count(*) AS n_day,
       round(sum(m*c)/sum(c), 3) AS implied, round(sum(w*c)/sum(c), 3) AS realized,
       round(avg(dv), 4) AS no_edge,
       round(avg(dv) / nullif(stddev_samp(dv), 0) * sqrt(count(*)), 2) AS t_no,
       round(avg(dy), 4) AS yes_edge,
       round(avg(dy) / nullif(stddev_samp(dy), 0) * sqrt(count(*)), 2) AS t_yes
FROM d GROUP BY ALL ORDER BY k_z;

.print ''
.print '== 5. The bands the bot actually SELLS (first fire per NO ticker) =='
.print '   no_net = NO held to settlement after taker fee (the bot exits earlier; see 24)'
WITH r AS (
  SELECT day, mv_bucket(mv300) AS move5, book_bid - won AS v,
         (book_bid - won) - ceil(7 * (1 - book_bid) * book_bid - 1e-9) / 100 AS vn, mid, won
  FROM snaps WHERE is_fire AND is_no_pick AND won IS NOT NULL),
d AS (SELECT move5, day, avg(v) AS dv, avg(vn) AS dn, count(*) AS c, avg(mid) AS m, avg(won) AS w
      FROM r GROUP BY ALL)
SELECT move5, sum(c) AS n_trades, count(*) AS n_day,
       round(sum(m*c)/sum(c), 3) AS implied, round(sum(w*c)/sum(c), 3) AS realized,
       round(avg(dv), 4) AS no_edge, round(avg(dn), 4) AS no_net,
       round(avg(dn) / nullif(stddev_samp(dn), 0) * sqrt(count(*)), 2) AS t_days
FROM d GROUP BY ALL ORDER BY move5;

.print '   all sold bands together (day-clustered):'
WITH r AS (
  SELECT day, book_bid - won AS v,
         (book_bid - won) - ceil(7 * (1 - book_bid) * book_bid - 1e-9) / 100 AS vn
  FROM snaps WHERE is_fire AND is_no_pick AND won IS NOT NULL),
d AS (SELECT day, avg(v) AS dv, avg(vn) AS dn, count(*) AS c FROM r GROUP BY day)
SELECT sum(c) AS n_trades, count(*) AS n_day, round(avg(dv), 4) AS no_edge, round(avg(dn), 4) AS no_net,
       round(avg(dn) / nullif(stddev_samp(dn), 0) * sqrt(count(*)), 2) AS t_days
FROM d;

.print ''
.print '== 6. WING CANDIDATES at fire moments: YES held to settlement, book ask + fee =='
.print '   toward_no: band index relative to the NO band (+1 = one band toward it from spot)'
.print '   current rule = toward_no 0 (spot band). Only asks 0.03-0.45 (the wing price rule)'
WITH f AS (
  SELECT *, k * sign(no_pick_k) AS toward_no FROM snaps
  WHERE is_fire AND no_pick_k IS NOT NULL AND won IS NOT NULL
    AND book_ask BETWEEN 0.03 AND 0.45
  QUALIFY row_number() OVER (PARTITION BY ticker ORDER BY ts) = 1),   -- one wing per band, first fire
r AS (SELECT day, toward_no, won - book_ask - ceil(7 * book_ask * (1 - book_ask) - 1e-9) / 100 AS v,
             book_ask, won FROM f WHERE toward_no BETWEEN -2 AND 2),
d AS (SELECT toward_no, day, sum(v) AS dv, count(*) AS c, avg(book_ask) AS a, avg(won) AS w
      FROM r GROUP BY ALL)
SELECT toward_no, sum(c) AS n_wings, count(*) AS n_day,
       round(sum(a*c)/sum(c), 3) AS ask, round(sum(w*c)/sum(c), 3) AS won_rate,
       round(sum(dv)/sum(c), 4) AS net_per_contract, round(sum(dv), 2) AS total,
       round(avg(dv) / nullif(stddev_samp(dv), 0) * sqrt(count(*)), 2) AS t_days
FROM d GROUP BY ALL ORDER BY toward_no;

.print ''
.print '== 7. Wing candidates by momentum side (k_mom: + = band in the direction spot is moving) =='
WITH r AS (
  SELECT day, k_mom, won - book_ask - ceil(7 * book_ask * (1 - book_ask) - 1e-9) / 100 AS v
  FROM snaps WHERE is_fire AND won IS NOT NULL AND book_ask BETWEEN 0.03 AND 0.45
    AND k_mom BETWEEN -2 AND 2
  QUALIFY row_number() OVER (PARTITION BY ticker ORDER BY ts) = 1),
d AS (SELECT k_mom, day, sum(v) AS dv, count(*) AS c FROM r GROUP BY ALL)
SELECT k_mom, sum(c) AS n_wings, count(*) AS n_day, round(sum(dv)/sum(c), 4) AS net_per_contract,
       round(sum(dv), 2) AS total,
       round(avg(dv) / nullif(stddev_samp(dv), 0) * sqrt(count(*)), 2) AS t_days
FROM d GROUP BY ALL ORDER BY k_mom;
