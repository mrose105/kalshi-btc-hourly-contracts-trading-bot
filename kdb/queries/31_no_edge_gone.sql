-- 31_no_edge_gone.sql — what if edge_gone never fired? DB counterfactual on a stored replay run.
-- For every edge_gone exit, follow the same contract's recorded NO bid forward and apply the
-- exits that would still be live, in the bot's order (positions.py:484-554):
--   no_catastrophe  pnl <= -65%, any time, at the bid
--   misprice_failed pnl <= -40% arms the stop; fires 90 s later at the bid; neither arms nor
--                   fires inside the last 5 min (NO_STOP_SKIP_MINS)
--   time_forced_no  first book snapshot with < 0.03 h left, at the bid (taker fee)
--   otherwise       official settlement ($1 / $0, no fee) — the same fallback the replay uses
--                   when no buzzer quote was recorded (its expired_settled exits)
-- Caveats: top-of-book price, no depth walk; re-entries the edge_gone exit made possible are
-- still counted (section 4 sizes them); after the sale the recorder usually stops ~5 min
-- before close, so most "held" trades end at settlement (section 3 shows the mix).
-- In duckdb (project root):
--   SET VARIABLE run = 'current';     -- or 'stopskip5' etc. (same names as 30_risk.sql)
--   .read kdb/queries/31_no_edge_gone.sql

SET threads = 1;
.output /dev/null
SELECT setseed(0.42);
.output

CREATE OR REPLACE TEMP VIEW tr AS
SELECT * FROM read_parquet('recordings/parquet/replay_trips.parquet')
WHERE CASE WHEN coalesce(getvariable('run'), 'current') = 'current'
           THEN (run = 'stopskip5' AND day < DATE '2026-11-30') OR (run = 'stopskip5_tail' AND day >= DATE '2026-11-30')
           ELSE run = getvariable('run') END;

CREATE OR REPLACE TEMP TABLE eg AS
SELECT row_number() OVER () AS id, * FROM tr WHERE exit_reason = 'edge_gone';

-- NO bid path of each edge_gone contract after the sale
CREATE OR REPLACE TEMP TABLE path AS
SELECT e.id, b.ts, b.hours_left, list_max(b.no_px) AS nb,
       (list_max(b.no_px) - e.entry_px) / e.entry_px AS pnl
FROM eg e
JOIN read_parquet('recordings/parquet/books/*/*.parquet', hive_partitioning = true) b
  ON b.ticker = e.ticker AND b.ts > e.exit_ts
WHERE len(b.no_px) > 0;

CREATE OR REPLACE TEMP TABLE cf AS
WITH cat AS (SELECT id, min(ts) AS ts FROM path WHERE pnl <= -0.65 GROUP BY id),
arm AS (SELECT id, min(ts) AS ts FROM path WHERE pnl <= -0.40 AND hours_left * 60 >= 5 GROUP BY id),
stp AS (SELECT p.id, min(p.ts) AS ts FROM path p JOIN arm a USING (id)
        WHERE p.ts >= a.ts + INTERVAL 90 SECOND AND p.hours_left * 60 >= 5 GROUP BY p.id),
buz AS (SELECT id, min(ts) AS ts FROM path WHERE hours_left < 0.03 GROUP BY id),
ev AS (SELECT id, ts, 'no_catastrophe' AS how FROM cat
       UNION ALL SELECT id, ts, 'misprice_failed' FROM stp
       UNION ALL SELECT id, ts, 'time_forced_no' FROM buz),
first_ev AS (SELECT id, arg_min(how, ts) AS how, min(ts) AS ts FROM ev GROUP BY id)
SELECT e.id, e.day, e.ticker, e.count, e.entry_px, e.exit_px AS eg_px, e.net AS eg_net,
       coalesce(f.how, 'settled') AS how,
       CASE WHEN f.how IS NULL THEN (abs(e.settled - e.centre) > 50)::INT::DOUBLE ELSE p.nb END AS cf_px
FROM eg e
LEFT JOIN first_ev f USING (id)
LEFT JOIN path p ON p.id = f.id AND p.ts = f.ts;

-- counterfactual net: same entry and entry fee, new exit, taker fee unless settled
CREATE OR REPLACE TEMP TABLE cfn AS
SELECT *, count * (cf_px - entry_px) - (SELECT entry_fee FROM eg WHERE eg.id = cf.id)
          - CASE WHEN how = 'settled' OR cf_px <= 0 OR cf_px >= 1 THEN 0
                 ELSE ceil(round(0.07 * count * cf_px * (1 - cf_px) * 100, 9)) / 100 END AS cf_net
FROM cf;

.print '== 1. edge_gone trades: as sold vs held under the remaining exits'
SELECT count(*) AS trades, round(sum(eg_net), 2) AS eg_net, round(sum(cf_net), 2) AS held_net,
       round(sum(cf_net - eg_net), 2) AS delta, round(avg(cf_net - eg_net), 3) AS delta_per_trade,
       round(avg((cf_net > eg_net)::INT), 3) AS share_better
FROM cfn;

.print '== 2. paired day bootstrap of the delta (10k draws, all run days; no-edge_gone days = 0)'
CREATE OR REPLACE TEMP TABLE dd AS
SELECT d.day, coalesce(sum(c.cf_net - c.eg_net), 0) AS delta
FROM (SELECT DISTINCT day FROM tr) d LEFT JOIN cfn c USING (day) GROUP BY d.day;
WITH d AS (SELECT row_number() OVER (ORDER BY day) - 1 AS i, delta FROM dd),
     n AS (SELECT count(*)::INT AS n FROM d),
     bs AS (SELECT b, sum(delta) AS s
            FROM (SELECT b, floor(random() * n.n)::INT AS i FROM range(10000) t(b), n, range(n.n) k(j))
            JOIN d USING (i) GROUP BY b)
SELECT (SELECT count(*) FROM dd) AS days, round((SELECT sum(delta) FROM dd), 2) AS delta,
       round(quantile_cont(s, 0.025), 2) AS ci_lo, round(quantile_cont(s, 0.975), 2) AS ci_hi,
       round(avg((s <= 0)::INT), 4) AS p_delta_le_0,
       (SELECT count(*) FROM dd WHERE delta > 0) AS days_better,
       (SELECT count(*) FROM dd WHERE delta < 0) AS days_worse
FROM bs;

.print '== 3. how the held trades end'
SELECT how, count(*) AS n, round(sum(eg_net), 2) AS eg_net, round(sum(cf_net), 2) AS held_net,
       round(sum(cf_net - eg_net), 2) AS delta, round(avg(cf_px), 3) AS avg_exit_px
FROM cfn GROUP BY how ORDER BY n DESC;

.print '== 4. re-entries on the same contract after an edge_gone sale (would not exist if held)'
SELECT count(*) AS reentries, round(sum(t.net), 2) AS their_net
FROM tr t JOIN eg e ON t.ticker = e.ticker AND t.entry_ts > e.exit_ts AND t.entry_ts < e.exit_ts + INTERVAL 1 HOUR
WHERE NOT EXISTS (SELECT 1 FROM eg e2 WHERE e2.ticker = t.ticker AND e2.exit_ts > e.exit_ts AND e2.exit_ts < t.entry_ts);

.print '== 5. ten trades where holding hurt most'
SELECT day, ticker, how, entry_px, eg_px, round(cf_px, 2) AS cf_px, round(eg_net, 2) AS eg_net, round(cf_net, 2) AS held_net
FROM cfn ORDER BY cf_net - eg_net LIMIT 10;

.print '== 6. realistic buzzer: settled trades re-priced at the time_forced_no dump (T-1.8 min)'
-- Most held trades have no recorded book in their last ~5 min, so sections 1-3 settle them at
-- $1/$0. time_forced_no would actually sell them at the bid at T-1.8 min. Estimate that bid from
-- spot's distance outside the band at that moment (quotes, as-of), using the median recorded
-- NO bid of EVERY contract seen at 0.025-0.035 h left in that same $25 distance bucket.
CREATE OR REPLACE TEMP TABLE u AS
SELECT DISTINCT ticker, lo, hi, close_ts FROM read_parquet('recordings/parquet/universe/*/*.parquet', hive_partitioning = true);
CREATE OR REPLACE TEMP TABLE buz_cal AS
SELECT least(greatest(floor(greatest(u.lo - b.spot, b.spot - u.hi) / 25) * 25, -75), 300) AS bkt,
       count(*) AS n, median(list_max(b.no_px)) AS nb
FROM read_parquet('recordings/parquet/books/*/*.parquet', hive_partitioning = true) b JOIN u USING (ticker)
WHERE b.hours_left BETWEEN 0.025 AND 0.035 AND len(b.no_px) > 0
GROUP BY 1;
CREATE OR REPLACE TEMP TABLE q AS
SELECT ts, spot FROM read_parquet('recordings/parquet/quotes/*/*.parquet', hive_partitioning = true);
CREATE OR REPLACE TEMP TABLE est AS
WITH s AS (SELECT c.id, u.lo, u.hi, u.close_ts - INTERVAL 108 SECOND AS buz_ts
           FROM cfn c JOIN u USING (ticker) WHERE c.how = 'settled'),
     sp AS (SELECT s.*, q.spot FROM s ASOF JOIN q ON q.ts <= s.buz_ts)
SELECT sp.id, sp.spot, greatest(sp.lo - sp.spot, sp.spot - sp.hi) AS outside, k.nb AS buz_px
FROM sp JOIN buz_cal k
  ON k.bkt = least(greatest(floor(greatest(sp.lo - sp.spot, sp.spot - sp.hi) / 25) * 25, -75), 300);
CREATE OR REPLACE TEMP TABLE cfn2 AS
SELECT c.*, CASE WHEN e.id IS NULL THEN c.cf_net
                 ELSE c.count * (e.buz_px - c.entry_px) - (c.count * (c.cf_px - c.entry_px) - c.cf_net)
                      - ceil(round(0.07 * c.count * e.buz_px * (1 - e.buz_px) * 100, 9)) / 100 END AS cf_net2,
       e.outside, e.buz_px
FROM cfn c LEFT JOIN est e USING (id);
SELECT count(*) AS trades, count(buz_px) AS repriced, round(sum(eg_net), 2) AS eg_net,
       round(sum(cf_net2), 2) AS held_net, round(sum(cf_net2 - eg_net), 2) AS delta,
       round(avg((cf_net2 > eg_net)::INT), 3) AS share_better
FROM cfn2;
CREATE OR REPLACE TEMP TABLE dd2 AS
SELECT d.day, coalesce(sum(c.cf_net2 - c.eg_net), 0) AS delta
FROM (SELECT DISTINCT day FROM tr) d LEFT JOIN cfn2 c USING (day) GROUP BY d.day;
WITH d AS (SELECT row_number() OVER (ORDER BY day) - 1 AS i, delta FROM dd2),
     n AS (SELECT count(*)::INT AS n FROM d),
     bs AS (SELECT b, sum(delta) AS s
            FROM (SELECT b, floor(random() * n.n)::INT AS i FROM range(10000) t(b), n, range(n.n) k(j))
            JOIN d USING (i) GROUP BY b)
SELECT round((SELECT sum(delta) FROM dd2), 2) AS delta,
       round(quantile_cont(s, 0.025), 2) AS ci_lo, round(quantile_cont(s, 0.975), 2) AS ci_hi,
       round(avg((s <= 0)::INT), 4) AS p_delta_le_0,
       (SELECT count(*) FROM dd2 WHERE delta > 0) AS days_better,
       (SELECT count(*) FROM dd2 WHERE delta < 0) AS days_worse
FROM bs;
.print '   by spot distance outside the band at T-1.8 min ($)'
SELECT CASE WHEN outside < 0 THEN 'a: inside band' WHEN outside < 50 THEN 'b: 0-50 out'
            WHEN outside < 100 THEN 'c: 50-100' ELSE 'd: 100+' END AS at_buzzer,
       count(*) AS n, round(avg(buz_px), 3) AS est_px, round(sum(eg_net), 2) AS eg_net,
       round(sum(cf_net2), 2) AS held_net, round(sum(cf_net2 - eg_net), 2) AS delta
FROM cfn2 WHERE buz_px IS NOT NULL GROUP BY 1 ORDER BY 1;

RESET threads;
