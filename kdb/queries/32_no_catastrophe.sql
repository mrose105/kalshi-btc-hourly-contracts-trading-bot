-- 32_no_catastrophe.sql — would a TIGHTER no_catastrophe floor (MIN_HOLD_CATASTROPHE, now 0.65) help?
-- DB counterfactual on a stored replay run. For each NO trip, walk its own recorded NO bid from
-- entry to its actual exit; the first snapshot with pnl <= -x replaces the exit (sold at that bid,
-- taker fee). Nothing before that moment changes, so this is exact up to: top-of-book price (no
-- depth walk) and trips whose book wasn't recorded (section 1 counts them; they stay unchanged).
-- The catastrophe ignores the stop's 5-min blackout and 90 s confirm, so a tighter floor mostly
-- bites in the last 5 min and inside the confirm window.
-- In duckdb (project root):
--   SET VARIABLE run = 'current';
--   .read kdb/queries/32_no_catastrophe.sql

SET threads = 1;
.output /dev/null
SELECT setseed(0.42);
.output

CREATE OR REPLACE TEMP VIEW tr AS
SELECT * FROM read_parquet('recordings/parquet/replay_trips.parquet')
WHERE CASE WHEN coalesce(getvariable('run'), 'current') = 'current'
           THEN (run = 'stopskip5' AND day < DATE '2026-11-30') OR (run = 'stopskip5_tail' AND day >= DATE '2026-11-30')
           ELSE run = getvariable('run') END;

CREATE OR REPLACE TEMP TABLE t AS SELECT row_number() OVER () AS id, * FROM tr;

CREATE OR REPLACE TEMP TABLE path AS
SELECT t.id, b.ts, b.hours_left, list_max(b.no_px) AS nb, (list_max(b.no_px) - t.entry_px) / t.entry_px AS pnl
FROM t JOIN read_parquet('recordings/parquet/books/*/*.parquet', hive_partitioning = true) b
  ON b.ticker = t.ticker AND b.ts > t.entry_ts AND b.ts < t.exit_ts
WHERE len(b.no_px) > 0;

CREATE OR REPLACE TEMP TABLE cf AS
WITH x AS (SELECT unnest([0.40, 0.45, 0.50, 0.55, 0.60, 0.65]) AS thr),
hit AS (SELECT x.thr, p.id, arg_min(p.nb, p.ts) AS px, min(p.ts) AS ts, arg_min(p.hours_left, p.ts) AS h
        FROM path p, x WHERE p.pnl <= -x.thr GROUP BY ALL)
SELECT x.thr, t.id, t.day, t.ticker, t.exit_reason, t.net, h.px, h.h,
       CASE WHEN h.id IS NULL THEN t.net
            ELSE t.count * (h.px - t.entry_px) - t.entry_fee
                 - ceil(round(0.07 * t.count * h.px * (1 - h.px) * 100, 9)) / 100 END AS cf_net
FROM t CROSS JOIN x LEFT JOIN hit h ON h.id = t.id AND h.thr = x.thr;

.print '== 1. coverage: trips with a recorded book path'
SELECT (SELECT count(*) FROM t) AS trips, (SELECT count(DISTINCT id) FROM path) AS with_path;

.print '== 2. each floor vs the actual run (0.65 should show ~0: same rule, replay vs DB pricing)'
SELECT thr, count(*) FILTER (WHERE px IS NOT NULL) AS fired, round(sum(net), 2) AS actual,
       round(sum(cf_net), 2) AS with_floor, round(sum(cf_net - net), 2) AS delta,
       count(*) FILTER (WHERE cf_net > net + 0.005) AS helped, count(*) FILTER (WHERE cf_net < net - 0.005) AS hurt
FROM cf GROUP BY thr ORDER BY thr;

.print '== 3. paired day bootstrap of each delta (10k draws)'
CREATE OR REPLACE TEMP TABLE dd AS
SELECT thr, day, sum(cf_net - net) AS delta FROM cf GROUP BY ALL;
WITH d AS (SELECT thr, row_number() OVER (PARTITION BY thr ORDER BY day) - 1 AS i, delta FROM dd),
     n AS (SELECT count(DISTINCT day)::INT AS n FROM dd),
     draws AS (SELECT b, floor(random() * n.n)::INT AS i FROM range(10000) t(b), n, range(n.n) k(j)),
     bs AS (SELECT d.thr, b, sum(delta) AS s FROM draws JOIN d USING (i) GROUP BY ALL)
SELECT thr, round(quantile_cont(s, 0.025), 2) AS ci_lo, round(quantile_cont(s, 0.975), 2) AS ci_hi,
       round(avg((s <= 0)::INT), 4) AS p_delta_le_0
FROM bs GROUP BY thr ORDER BY thr;

.print '== 4. where the floor fires (thr 0.50): by the trip actual exit, and minutes left when it fires'
SELECT exit_reason, count(*) AS fired, round(avg(h * 60), 1) AS avg_min_left, round(avg(px), 3) AS avg_px,
       round(sum(net), 2) AS actual, round(sum(cf_net), 2) AS with_floor, round(sum(cf_net - net), 2) AS delta
FROM cf WHERE thr = 0.50 AND px IS NOT NULL GROUP BY 1 ORDER BY delta;

RESET threads;
