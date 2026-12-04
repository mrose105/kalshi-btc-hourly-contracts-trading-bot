-- 28_stop_vs_hold.sql — is the NO stop (misprice_failed / no_catastrophe) helping or hurting?
-- Each stopped NO vs holding it to Kalshi's official settlement (hold_net), live paper trips.
-- Run: .read kdb/queries/00_setup.sql  then  .read kdb/queries/28_stop_vs_hold.sql
-- delta = net - hold_net: + means the stop SAVED money, - means it cost money.
-- t_days = day-clustered. Refresh data first: sh kdb/update.sh

CREATE OR REPLACE VIEW stops AS
SELECT *, net - hold_net AS delta,
       date_diff('second', exit_ts, close_ts) / 60.0 AS mins_left_at_exit
FROM nos
WHERE (exit_reason IN ('misprice_failed', 'no_catastrophe') OR exit_reason LIKE 'stop%')
  AND hold_net IS NOT NULL;

.print '== 1. stops vs hold, by month =='
WITH d AS (SELECT strftime(date_et, '%Y-%m') AS month, date_et, sum(delta) AS dd, count(*) AS c,
                  sum(net) AS n_, sum(hold_net) AS h_, sum((NOT won)::INT) AS saved
           FROM stops GROUP BY ALL)
SELECT coalesce(month, 'ALL') AS month, sum(c) AS n_stops, count(*) AS n_day,
       round(sum(n_), 2) AS stop_net, round(sum(h_), 2) AS hold_net, round(sum(dd), 2) AS stop_vs_hold,
       sum(saved) AS band_settled_in,       -- stop was right: NO would have lost
       round(avg(dd) / nullif(stddev_samp(dd), 0) * sqrt(count(*)), 2) AS t_days
FROM d GROUP BY ROLLUP (month) ORDER BY month NULLS LAST;

.print ''
.print '== 2. by when it fired (minutes left at the stop) =='
WITH d AS (SELECT CASE WHEN mins_left_at_exit > 30 THEN '1: >30m' WHEN mins_left_at_exit > 15 THEN '2: 15-30m'
                       WHEN mins_left_at_exit > 5 THEN '3: 5-15m' ELSE '4: <5m' END AS when_,
                  date_et, sum(delta) AS dd, count(*) AS c, sum((NOT won)::INT) AS saved
           FROM stops GROUP BY ALL)
SELECT when_ AS fired_with, sum(c) AS n_stops, sum(saved) AS band_settled_in,
       round(sum(dd), 2) AS stop_vs_hold, round(sum(dd) / sum(c), 3) AS per_stop,
       round(avg(dd) / nullif(stddev_samp(dd), 0) * sqrt(count(*)), 2) AS t_days
FROM d GROUP BY ALL ORDER BY 1;

.print ''
.print '== 3. by the price it sold at (NO exit price) =='
WITH d AS (SELECT CASE WHEN exit_px < 0.40 THEN '1: <.40' WHEN exit_px < 0.55 THEN '2: .40-.55'
                       WHEN exit_px < 0.70 THEN '3: .55-.70' ELSE '4: >=.70' END AS px,
                  date_et, sum(delta) AS dd, count(*) AS c, sum((NOT won)::INT) AS saved
           FROM stops GROUP BY ALL)
SELECT px AS sold_at, sum(c) AS n_stops, sum(saved) AS band_settled_in,
       round(sum(dd), 2) AS stop_vs_hold, round(sum(dd) / sum(c), 3) AS per_stop,
       round(avg(dd) / nullif(stddev_samp(dd), 0) * sqrt(count(*)), 2) AS t_days
FROM d GROUP BY ALL ORDER BY 1;

.print ''
.print '== 4. the hour as a whole: stopped NO + that hour''s wing =='
SELECT CASE WHEN w.event IS NULL THEN 'no wing' WHEN w.won THEN 'wing WON' ELSE 'wing lost' END AS wing,
       count(*) AS n_stops, sum((NOT s.won)::INT) AS band_settled_in,
       round(sum(s.delta), 2) AS stop_vs_hold,
       round(sum(w.net), 2) AS wing_net
FROM stops s
LEFT JOIN (SELECT event, bool_or(won) AS won, sum(net) AS net FROM wings GROUP BY event) w
  ON w.event = s.event
GROUP BY ALL ORDER BY 1;

.print ''
.print '== 5. every stop, newest first =='
SELECT entry_ts::TIMESTAMP AS entry, ticker, count, round(entry_px, 2) AS paid, round(exit_px, 2) AS sold,
       round(mins_left_at_exit, 1) AS mins_left, round(net, 2) AS net, round(hold_net, 2) AS if_held,
       round(delta, 2) AS stop_vs_hold, expiration_value AS settled, lo, hi
FROM stops ORDER BY entry_ts DESC LIMIT 40;
