-- 35_wing_depth.sql — how much size the wing (YES) book holds at our entry moments, vs the NO leg.
-- For every paper trip with a recorded book (books start 2026-11-17), takes the last book snapshot
-- at or before entry (max 30 s old) and walks the book we would buy from:
--   WING (buy YES) walks resting NO bids at cost 1 - no_px;  NO (buy NO) walks YES bids at 1 - yes_px.
-- Reports depth at the touch and +1/2/3c, and the average-fill slippage for sizes 10..500 contracts.
-- Optimistic: no queue, no impact, the whole displayed size is ours.
--   .read kdb/queries/35_wing_depth.sql
SET threads = 4;
.maxrows 200

CREATE OR REPLACE TEMP TABLE tr AS
SELECT row_number() OVER () AS id, CASE WHEN strategy = 'WING' THEN 'WING' ELSE 'NO' END AS leg,
       ticker, entry_ts, count, entry_px, net, timezone('America/New_York', entry_ts) >= TIMESTAMP '2026-12-03 22:15' AS session
FROM read_parquet('recordings/parquet/trips.parquet')
WHERE entry_ts >= TIMESTAMP '2026-11-17';

CREATE OR REPLACE TEMP TABLE bk AS
SELECT tr.id, tr.leg, tr.session, tr.count, tr.entry_px, tr.net, b.ts,
       CASE WHEN tr.leg = 'WING' THEN b.no_px ELSE b.yes_px END AS px,
       CASE WHEN tr.leg = 'WING' THEN b.no_sz ELSE b.yes_sz END AS sz
FROM tr ASOF JOIN read_parquet('recordings/parquet/books/*/*.parquet', hive_partitioning = true) b
  ON b.ticker = tr.ticker AND b.ts <= tr.entry_ts
WHERE b.date >= DATE '2026-11-17';

-- one row per book level, as a buy cost, cheapest first, with cumulative size
CREATE OR REPLACE TEMP TABLE lv AS
WITH u AS (SELECT id, leg, unnest(px) AS p, unnest(sz) AS s FROM bk
           WHERE len(px) > 0 AND entry_px IS NOT NULL),
     c AS (SELECT id, leg, round(1 - p, 2) AS cost, s FROM u)
SELECT *, min(cost) OVER (PARTITION BY id) AS touch,
       sum(s) OVER (PARTITION BY id ORDER BY cost ROWS UNBOUNDED PRECEDING) AS cum,
       sum(s * cost) OVER (PARTITION BY id ORDER BY cost ROWS UNBOUNDED PRECEDING) AS cum_usd
FROM c;

.print '== 0. coverage (book found within 30 s of entry)'
SELECT tr.leg, count(*) AS trips, count(bk.id) FILTER (WHERE epoch(tr.entry_ts) - epoch(bk.ts) <= 30) AS with_book
FROM tr LEFT JOIN bk USING (id) GROUP BY ALL ORDER BY 1;

CREATE OR REPLACE TEMP TABLE ok AS
SELECT bk.id FROM bk JOIN tr USING (id) WHERE epoch(tr.entry_ts) - epoch(bk.ts) <= 30 AND len(bk.px) > 0;

.print '== 1. price and depth at the touch, +1c, +2c, +3c (contracts; median / p25)'
WITH d AS (
  SELECT id, leg, any_value(touch) AS touch,
         sum(s) FILTER (WHERE cost <= touch + 0.001) AS d0, sum(s) FILTER (WHERE cost <= touch + 0.011) AS d1,
         sum(s) FILTER (WHERE cost <= touch + 0.021) AS d2, sum(s) FILTER (WHERE cost <= touch + 0.031) AS d3
  FROM lv WHERE id IN (SELECT id FROM ok) GROUP BY id, leg)
SELECT d.leg, count(*) AS n, round(median(touch), 2) AS med_px,
       round(median(d0)) AS touch_ct, round(quantile_cont(d0, 0.25)) AS touch_p25,
       round(median(d1)) AS plus1c, round(median(d2)) AS plus2c, round(median(d3)) AS plus3c,
       round(median(d0 * touch), 2) AS touch_usd, round(median(tr.count)) AS our_ct,
       round(median(tr.entry_px - touch) * 100, 2) AS we_paid_vs_touch_c
FROM d JOIN tr USING (id) GROUP BY d.leg ORDER BY 1;

.print '== 2. average fill vs touch, by order size (slippage in cents and as % of price; fill = share of trips fully filled)'
WITH sizes AS (SELECT unnest([10, 25, 50, 100, 250, 500]) AS q),
     f AS (
  SELECT l.id, l.leg, q, any_value(touch) AS touch, max(cum) AS avail,
         -- cost of the first q contracts: full levels below q, plus the partial level that crosses q
         sum(CASE WHEN cum <= q THEN s * cost WHEN cum - s < q THEN (q - (cum - s)) * cost ELSE 0 END) AS usd
  FROM lv l, sizes WHERE l.id IN (SELECT id FROM ok) GROUP BY l.id, l.leg, q)
SELECT leg, q AS contracts, round(avg((avail >= q)::INT), 3) AS fill,
       round(median(usd / q), 3) AS med_avg_px,
       round(median((usd / q - touch) * 100) FILTER (WHERE avail >= q), 2) AS slip_c,
       round(quantile_cont((usd / q - touch) * 100, 0.75) FILTER (WHERE avail >= q), 2) AS slip_c_p75,
       round(median((usd / q - touch) / touch * 100) FILTER (WHERE avail >= q), 2) AS slip_pct,
       round(median(usd) FILTER (WHERE avail >= q), 2) AS med_usd
FROM f GROUP BY leg, q ORDER BY leg, q;

.print '== 3. what one cent of slippage costs vs what each leg makes (session and all books-era trips)'
SELECT leg, session, count(*) AS n, round(avg(entry_px), 3) AS avg_px,
       round(sum(net) / sum(count * entry_px) * 100, 2) AS net_pct_of_notional,
       round(avg(0.01 / entry_px) * 100, 2) AS one_cent_pct
FROM tr GROUP BY ALL ORDER BY 1, 2;
