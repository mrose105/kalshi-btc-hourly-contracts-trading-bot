-- 34_session.sql — live PAPER session report: trade log, win rates, P&L, drawdown, exits, vs hold.
-- Reads recordings/parquet/trips.parquet (python3 kdb/build_trips.py refreshes it; official results).
-- In duckdb (project root):
--   SET VARIABLE since = '2026-12-03 22:15';   -- session start, ET (default: NO_STOP_SKIP_MINS trial restart)
--   .read kdb/queries/34_session.sql
-- Capital for % figures: $500.

.maxrows 500
CREATE OR REPLACE TEMP VIEW st AS
SELECT *, timezone('America/New_York', entry_ts) AS entry_et, timezone('America/New_York', exit_ts) AS exit_et,
       CASE WHEN strategy = 'WING' THEN 'WING' ELSE 'NO' END AS leg
FROM read_parquet('recordings/parquet/trips.parquet')
WHERE timezone('America/New_York', entry_ts) >= coalesce(getvariable('since'), '2026-12-03 22:15')::TIMESTAMP;

-- every ET calendar day since the start (no-trade days count as $0), by exit day
CREATE OR REPLACE TEMP TABLE daily AS
WITH cal AS (SELECT unnest(generate_series(coalesce(getvariable('since'), '2026-12-03 22:15')::TIMESTAMP::DATE,
                                           (SELECT max(exit_et) FROM st)::DATE, INTERVAL 1 DAY))::DATE AS day)
SELECT cal.day, coalesce(sum(st.net), 0) AS pnl, count(st.net) AS trades,
       coalesce(sum(st.net) FILTER (WHERE leg = 'NO'), 0) AS no_pnl,
       coalesce(sum(st.net) FILTER (WHERE leg = 'WING'), 0) AS wing_pnl
FROM cal LEFT JOIN st ON st.exit_et::DATE = cal.day
GROUP BY cal.day ORDER BY cal.day;

.print '== 1. trade log (ET)'
SELECT strftime(entry_et, '%m-%d %H:%M') AS entry, strftime(exit_et, '%H:%M') AS exit, leg,
       replace(ticker, 'KXBTC-', '') AS ticker, count AS n, entry_px, round(exit_px, 3) AS exit_px,
       exit_reason, round(mins_to_close, 1) AS min_left_at_entry, round(net, 2) AS net,
       round(hold_net, 2) AS hold_net, round(sum(net) OVER (ORDER BY exit_ts, entry_ts), 2) AS cum
FROM st ORDER BY entry_ts, leg DESC;

.print '== 2. summary by leg'
SELECT coalesce(leg, 'ALL') AS leg, count(*) AS trips, count(net) AS closed,
       round(avg((net > 0)::INT), 3) AS win_rate,
       round(sum(net), 2) AS net, round(avg(net), 3) AS expectancy,
       round(avg(net) FILTER (WHERE net > 0), 2) AS avg_win, round(avg(net) FILTER (WHERE net <= 0), 2) AS avg_loss,
       round(sum(net) FILTER (WHERE net > 0) / nullif(-sum(net) FILTER (WHERE net <= 0), 0), 2) AS profit_factor,
       round(max(net), 2) AS best, round(min(net), 2) AS worst,
       round(sum(entry_fee + coalesce(exit_fee, 0)), 2) AS fees,
       round(sum(hold_net), 2) AS if_held, round(sum(net - hold_net), 2) AS exits_vs_hold
FROM st GROUP BY ROLLUP (leg) ORDER BY leg NULLS LAST;

.print '== 3. daily P&L (ET exit day) and equity'
SELECT day, trades, round(no_pnl, 2) AS no_pnl, round(wing_pnl, 2) AS wing_pnl, round(pnl, 2) AS pnl,
       round(sum(pnl) OVER (ORDER BY day), 2) AS cum
FROM daily ORDER BY day;

.print '== 4. risk: drawdown, daily stats, streaks'
WITH tr AS (SELECT exit_ts, net, sum(net) OVER (ORDER BY exit_ts, entry_ts) AS eq FROM st WHERE net IS NOT NULL),
     tdd AS (SELECT eq - greatest(0, max(eq) OVER (ORDER BY exit_ts ROWS UNBOUNDED PRECEDING)) AS dd FROM tr),
     de AS (SELECT day, pnl, sum(pnl) OVER (ORDER BY day) AS eq FROM daily),
     ddd AS (SELECT eq - greatest(0, max(eq) OVER (ORDER BY day ROWS UNBOUNDED PRECEDING)) AS dd FROM de),
     runs AS (SELECT net > 0 AS w, row_number() OVER (ORDER BY exit_ts, entry_ts)
                     - row_number() OVER (PARTITION BY net > 0 ORDER BY exit_ts, entry_ts) AS g
              FROM st WHERE net IS NOT NULL)
SELECT (SELECT count(*) FROM daily) AS days, round((SELECT sum(pnl) FROM daily), 2) AS total,
       round(100 * (SELECT sum(pnl) FROM daily) / 500, 2) AS pct_on_500,
       round((SELECT avg(pnl) FROM daily), 2) AS mean_day, round((SELECT stddev_samp(pnl) FROM daily), 2) AS sd_day,
       round((SELECT avg(pnl) / stddev_samp(pnl) * sqrt(365) FROM daily), 2) AS sharpe_ann,
       round((SELECT avg((pnl > 0)::INT) FROM daily WHERE trades > 0), 3) AS win_days,
       round((SELECT min(pnl) FROM daily), 2) AS worst_day, round((SELECT max(pnl) FROM daily), 2) AS best_day,
       round((SELECT min(dd) FROM tdd), 2) AS max_dd_trades, round((SELECT min(dd) FROM ddd), 2) AS max_dd_days,
       (SELECT max(c) FROM (SELECT count(*) AS c FROM runs WHERE NOT w GROUP BY g)) AS longest_losing_streak,
       (SELECT max(c) FROM (SELECT count(*) AS c FROM runs WHERE w GROUP BY g)) AS longest_winning_streak;

.print '== 5. exits'
SELECT leg, exit_reason, count(*) AS n, round(avg((net > 0)::INT), 3) AS win_rate, round(sum(net), 2) AS net,
       round(avg(net), 3) AS avg, round(sum(hold_net), 2) AS if_held, round(sum(net - hold_net), 2) AS exit_vs_hold
FROM st WHERE net IS NOT NULL GROUP BY ALL ORDER BY leg, n DESC;

.print '== 6. NO entries by minutes left at entry (frozen lead from 12-09: late entries carry the replay)'
SELECT CASE WHEN mins_to_close < 6.5 THEN 'a <6.5 (no stop possible)' WHEN mins_to_close < 10 THEN 'b 6.5-10'
            ELSE 'c 10+' END AS entry_min_left,
       count(*) AS n, round(avg((net > 0)::INT), 3) AS win_rate, round(sum(net), 2) AS net, round(avg(net), 3) AS avg
FROM st WHERE leg = 'NO' AND net IS NOT NULL GROUP BY 1 ORDER BY 1;

.print '== 7. NO_STOP_SKIP_MINS trial: NO trades that were down >= 40% inside the last 5 min'
-- needs the books parquet for the session days (sh kdb/update.sh); empty until built
WITH b AS (SELECT ticker, ts, hours_left, list_max(no_px) AS nb
           FROM read_parquet('recordings/parquet/books/*/*.parquet', hive_partitioning = true)
           WHERE date >= coalesce(getvariable('since'), '2026-12-03 22:15')::TIMESTAMP::DATE AND len(no_px) > 0)
SELECT replace(s.ticker, 'KXBTC-', '') AS ticker, s.entry_px, s.exit_reason, round(s.net, 2) AS net,
       round(min(b.nb), 2) AS low_bid_last5, round(arg_min(b.hours_left * 60, b.nb), 1) AS at_min_left
FROM st s JOIN b ON b.ticker = s.ticker AND b.ts BETWEEN s.entry_ts AND s.exit_ts AND b.hours_left * 60 < 5
WHERE s.leg = 'NO'
GROUP BY ALL HAVING min(b.nb) <= 0.6 * s.entry_px ORDER BY 1;
