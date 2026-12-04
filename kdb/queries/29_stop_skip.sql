-- 29_stop_skip.sql — what happened to the stops the late-stop blackout removed?
-- Needs both runs in replay_trips:  python3 kdb/build_replay_trips.py
-- Then in duckdb (project root):
--   SET VARIABLE base = 'eg_base';  SET VARIABLE treat = 'stopskip5';
--   .read kdb/queries/24_replay_compare.sql     (overall paired result)
--   .read kdb/queries/29_stop_skip.sql          (this file: the stops themselves)
-- A trade is matched across runs by ticker + entry time.

CREATE OR REPLACE TEMP VIEW rts AS
SELECT *,
       timezone('America/New_York',
                strptime(substr(event, 7), '%y%b%d%H')::TIMESTAMP) AS close_ts,
       CASE WHEN centre % 100 = 50 THEN centre - 50 ELSE centre - 125 END AS lo,
       CASE WHEN centre % 100 = 50 THEN centre + 49.99 ELSE centre + 124.99 END AS hi
FROM read_parquet('recordings/parquet/replay_trips.parquet')
WHERE run IN (getvariable('base'), getvariable('treat'))
  AND day <= (SELECT min(mx) FROM (SELECT max(day) AS mx FROM read_parquet('recordings/parquet/replay_trips.parquet')
                                   WHERE run IN (getvariable('base'), getvariable('treat')) GROUP BY run));

CREATE OR REPLACE TEMP VIEW pairs AS
SELECT b.day, b.ticker, b.entry_ts, b.count,
       date_diff('second', b.exit_ts, b.close_ts) / 60.0 AS base_mins_left,
       b.exit_reason AS base_exit, b.exit_px AS base_px, b.net AS base_net,
       t.exit_reason AS treat_exit, t.exit_px AS treat_px, t.net AS treat_net,
       t.net - b.net AS delta,
       NOT (b.settled BETWEEN b.lo AND b.hi) AS no_won
FROM rts b JOIN rts t
  ON t.run = getvariable('treat') AND b.run = getvariable('base')
 AND t.ticker = b.ticker AND t.entry_ts = b.entry_ts;

.print '== 1. base stops by minutes left at the stop: what the blackout did to them'
SELECT CASE WHEN base_mins_left < 5 THEN '1: <5m (blocked)' ELSE '2: >=5m (unchanged)' END AS window,
       count(*) AS n, sum(no_won::INT) AS no_would_win,
       round(sum(base_net), 2) AS base_net, round(sum(treat_net), 2) AS treat_net,
       round(sum(delta), 2) AS delta
FROM pairs WHERE base_exit LIKE 'misprice_failed%'
GROUP BY 1 ORDER BY 1;

.print ''
.print '== 2. blocked stops: what exit they became instead'
SELECT treat_exit, count(*) AS n, sum(no_won::INT) AS no_would_win,
       round(avg(base_px), 3) AS stop_px, round(avg(treat_px), 3) AS new_px,
       round(sum(delta), 2) AS delta
FROM pairs WHERE base_exit LIKE 'misprice_failed%' AND base_mins_left < 5
GROUP BY 1 ORDER BY delta;

.print ''
.print '== 3. every blocked stop'
SELECT entry_ts::TIMESTAMP AS entry, ticker, count, round(base_mins_left, 1) AS mins_left,
       round(base_px, 2) AS stop_px, treat_exit, round(treat_px, 2) AS new_px,
       no_won, round(base_net, 2) AS base_net, round(treat_net, 2) AS treat_net, round(delta, 2) AS delta
FROM pairs WHERE base_exit LIKE 'misprice_failed%' AND base_mins_left < 5
ORDER BY entry_ts;

.print ''
.print '== 4. any OTHER trade that changed (knock-on effects: cash, open positions)'
SELECT base_exit, treat_exit, count(*) AS n, round(sum(delta), 2) AS delta
FROM pairs WHERE abs(delta) > 0.005
  AND NOT (base_exit LIKE 'misprice_failed%' AND base_mins_left < 5)
GROUP BY ALL ORDER BY abs(sum(delta)) DESC;
