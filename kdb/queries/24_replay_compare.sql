-- 24_replay_compare.sql — compare two no_exit_replay runs trade by trade.
-- Build first: python3 kdb/build_replay_trips.py
-- Pick the runs (names = the --dump-days file name without .json), e.g.:
--   SET VARIABLE base = 'eg_base';  SET VARIABLE treat = 'eg_bid94';
-- then .read kdb/queries/24_replay_compare.sql

CREATE OR REPLACE TEMP VIEW rt AS
SELECT *,
       CASE WHEN centre % 100 = 50 THEN centre - 50 ELSE centre - 125 END AS lo,
       CASE WHEN centre % 100 = 50 THEN centre + 49.99 ELSE centre + 124.99 END AS hi
FROM read_parquet('recordings/parquet/replay_trips.parquet')
-- common window only: runs launched on different dates end on different days
WHERE day <= (SELECT min(mx) FROM (SELECT max(day) AS mx FROM read_parquet('recordings/parquet/replay_trips.parquet')
                                   WHERE run IN (getvariable('base'), getvariable('treat')) GROUP BY run));

CREATE OR REPLACE TEMP VIEW rt2 AS
SELECT *, NOT (settled BETWEEN lo AND hi) AS no_won,
       count * (CASE WHEN NOT (settled BETWEEN lo AND hi) THEN 1 ELSE 0 END)
         - count * entry_px - entry_fee AS hold_net
FROM rt WHERE run IN (getvariable('base'), getvariable('treat'));

.print '== 0. runs available'
SELECT run, count(*) trades, round(sum(net),2) net, min(day) first_day, max(day) last_day
FROM read_parquet('recordings/parquet/replay_trips.parquet') GROUP BY 1 ORDER BY 1;

.print '== 1. the two runs'
SELECT run, count(*) trades, round(sum(net),2) net, round(sum(hold_net),2) if_all_held,
       round(avg(maker_exit::INT),2) maker_share, round(avg(no_won::INT),3) no_won
FROM rt2 GROUP BY 1 ORDER BY 1;

.print '== 2. exit mix per run'
SELECT exit_reason,
       count(*) FILTER (WHERE run = getvariable('base'))  AS base_n,
       round(sum(net) FILTER (WHERE run = getvariable('base')),2)  AS base_net,
       count(*) FILTER (WHERE run = getvariable('treat')) AS treat_n,
       round(sum(net) FILTER (WHERE run = getvariable('treat')),2) AS treat_net
FROM rt2 GROUP BY 1 ORDER BY 1;

.print '== 3. paired by day: treat - base (t_days = mean/SE over days)'
WITH d AS (
  SELECT day, sum(net) FILTER (WHERE run = getvariable('treat')) AS t,
              sum(net) FILTER (WHERE run = getvariable('base'))  AS b
  FROM rt2 GROUP BY 1),
x AS (SELECT day, coalesce(t,0) - coalesce(b,0) AS dlt FROM d)
SELECT count(*) n_days, round(sum(dlt),2) delta,
       round(avg(dlt)/nullif(stddev_samp(dlt)/sqrt(count(*)),0),2) t_days,
       count(*) FILTER (WHERE dlt > 0.005) days_better,
       count(*) FILTER (WHERE dlt < -0.005) days_worse,
       round(sum(dlt) FILTER (WHERE day <  (SELECT min(day) + ((max(day)-min(day))::INTEGER // 2) FROM x)),2) half1,
       round(sum(dlt) FILTER (WHERE day >= (SELECT min(day) + ((max(day)-min(day))::INTEGER // 2) FROM x)),2) half2
FROM x;

.print '== 4. trades that changed (same ticker+entry in both runs, different exit)'
SELECT b.day, b.ticker, b.count n, b.entry_px,
       b.exit_reason base_exit, round(b.exit_px,2) base_px, round(b.net,2) base_net,
       t.exit_reason treat_exit, round(t.exit_px,2) treat_px, round(t.net,2) treat_net,
       round(t.net - b.net,2) diff, b.no_won
FROM rt2 b JOIN rt2 t ON b.ticker = t.ticker AND b.entry_ts = t.entry_ts
WHERE b.run = getvariable('base') AND t.run = getvariable('treat')
  AND (b.exit_reason <> t.exit_reason OR abs(b.net - t.net) > 0.005)
ORDER BY diff;

.print '== 5. trades only in one run (entry filters add/remove trades)'
SELECT run, count(*) n, round(sum(net),2) net, round(avg(no_won::INT),3) no_won
FROM rt2 a
WHERE NOT EXISTS (SELECT 1 FROM rt2 o WHERE o.run <> a.run AND o.ticker = a.ticker
                  AND o.entry_ts = a.entry_ts)
GROUP BY 1 ORDER BY 1;
