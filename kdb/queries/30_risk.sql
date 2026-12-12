-- 30_risk.sql — CI, Sharpe, VaR/CVaR and drawdown for ONE replay run (daily P&L, $).
-- The replay itself is python (no_exit_replay.py --dump-days ...); this reads its stored trades.
-- Build first: python3 kdb/build_replay_trips.py
-- In duckdb (project root):
--   SET VARIABLE run = 'current';        -- current paper setup through the latest replay (see below)
--   SET VARIABLE run = 'stopskip5';      -- or any single run name
--   .read kdb/queries/30_risk.sql
-- Bootstrap = resample whole DAYS with replacement, 10,000 draws, seeded (threads=1 so it repeats).

SET threads = 1;
.output /dev/null
SELECT setseed(0.42);
.output

-- run = 'current' stitches the trial setup together: stopskip5 (08-12..11-29) + stopskip5_tail (11-30..).
CREATE OR REPLACE TEMP VIEW tr AS
SELECT * REPLACE (CASE WHEN getvariable('run') = 'current' THEN 'current' ELSE run END AS run)
FROM read_parquet('recordings/parquet/replay_trips.parquet')
WHERE CASE WHEN getvariable('run') = 'current'
           THEN (run = 'stopskip5' AND day < DATE '2026-11-30') OR (run = 'stopskip5_tail' AND day >= DATE '2026-11-30')
           ELSE run = coalesce(getvariable('run'), 'stopskip5') END;

-- Calendar: every recorded day (universe + books + quotes parquet) between the run's first and
-- last trade day, plus the trade days themselves, so no-trade days count as $0. (The replay's
-- --dump-days file lists only days WITH trades, so it can't be used for this.)
CREATE OR REPLACE TEMP TABLE cal AS
WITH part AS (
  SELECT replace(split_part(file, '/', -2), 'date=', '')::DATE AS day, split_part(file, '/', -3) AS src
  FROM glob('recordings/parquet/*/date=*/*.parquet') g(file)),
rec AS (SELECT day FROM part WHERE src IN ('universe', 'books', 'quotes')
        GROUP BY day HAVING count(DISTINCT src) = 3)
SELECT day FROM rec WHERE day BETWEEN (SELECT min(day) FROM tr) AND (SELECT max(day) FROM tr)
UNION SELECT DISTINCT day FROM tr;

CREATE OR REPLACE TEMP TABLE daily AS
SELECT c.day, coalesce(sum(t.net), 0) AS pnl, count(t.net) AS trades
FROM cal c LEFT JOIN tr t ON t.day = c.day
GROUP BY c.day ORDER BY c.day;

.print '== 1. summary (per day unless noted)'
SELECT (SELECT any_value(run) FROM tr) AS run, min(day) AS first_day, max(day) AS last_day,
       count(*) AS days, sum(trades) AS trades,
       round(sum(pnl), 2) AS total, round(avg(pnl), 3) AS mean_day, round(stddev_samp(pnl), 3) AS sd_day,
       round(avg(pnl) / (stddev_samp(pnl) / sqrt(count(*))), 2) AS t_days,
       round(avg(pnl) / stddev_samp(pnl) * sqrt(365), 2) AS sharpe_ann,
       round(avg((pnl > 0)::INT), 3) AS win_days,
       round((SELECT avg(net) FROM tr), 4) AS mean_trade,
       round((SELECT avg((net > 0)::INT) FROM tr), 3) AS win_trades
FROM daily;

.print '== 2. bootstrap 95% CI (day resampling, 10k draws)'
CREATE OR REPLACE TEMP TABLE boot AS
WITH d AS (SELECT row_number() OVER (ORDER BY day) - 1 AS i, pnl FROM daily),
     n AS (SELECT count(*)::INT AS n FROM d),
     draws AS (SELECT b, floor(random() * n.n)::INT AS i
               FROM range(10000) t(b), n, range(n.n) k(j))
SELECT b, avg(pnl) AS mean_day, sum(pnl) AS total,
       quantile_cont(pnl, 0.05) AS var95
FROM draws JOIN d USING (i) GROUP BY b;
SELECT round(quantile_cont(mean_day, 0.025), 3) AS mean_lo, round(quantile_cont(mean_day, 0.975), 3) AS mean_hi,
       round(quantile_cont(total, 0.025), 2) AS total_lo, round(quantile_cont(total, 0.975), 2) AS total_hi,
       round(avg((mean_day <= 0)::INT), 4) AS p_mean_le_0,
       round(quantile_cont(var95, 0.025), 2) AS var95_lo, round(quantile_cont(var95, 0.975), 2) AS var95_hi
FROM boot;

.print '== 3. VaR / CVaR of daily P&L ($; on $500 capital in %) — historical and normal'
WITH q AS (SELECT quantile_cont(pnl, 0.05) AS v95, quantile_cont(pnl, 0.01) AS v99,
                  avg(pnl) AS mu, stddev_samp(pnl) AS sd FROM daily)
SELECT round(v95, 2) AS var95_hist, round((SELECT avg(pnl) FROM daily WHERE pnl <= v95), 2) AS cvar95_hist,
       round(v99, 2) AS var99_hist, round((SELECT avg(pnl) FROM daily WHERE pnl <= v99), 2) AS cvar99_hist,
       round(mu - 1.645 * sd, 2) AS var95_normal, round(mu - 2.326 * sd, 2) AS var99_normal,
       round(100 * v95 / 500, 2) AS var95_pct_cap,
       round((SELECT min(pnl) FROM daily), 2) AS worst_day,
       round((SELECT min(net) FROM tr), 2) AS worst_trade
FROM q;

.print '== 4. weekly P&L and VaR (ISO weeks)'
WITH w AS (SELECT date_trunc('week', day) AS wk, sum(pnl) AS pnl FROM daily GROUP BY 1)
SELECT count(*) AS weeks, round(avg(pnl), 2) AS mean_wk, round(stddev_samp(pnl), 2) AS sd_wk,
       round(avg((pnl > 0)::INT), 3) AS win_weeks, round(quantile_cont(pnl, 0.05), 2) AS var95_wk,
       round(min(pnl), 2) AS worst_wk, round(max(pnl), 2) AS best_wk
FROM w;

.print '== 5. drawdown of cumulative daily P&L'
WITH c AS (SELECT day, sum(pnl) OVER (ORDER BY day) AS eq FROM daily),
     p AS (SELECT day, eq, max(eq) OVER (ORDER BY day) AS peak FROM c),
     dd AS (SELECT day, eq, peak, eq - peak AS dd,
                   sum((eq >= peak)::INT) OVER (ORDER BY day) AS run_id FROM p)
SELECT round(min(dd), 2) AS max_dd,
       (SELECT day FROM dd ORDER BY dd LIMIT 1) AS trough_day,
       (SELECT max(cnt) FROM (SELECT run_id, count(*) - 1 AS cnt FROM dd GROUP BY run_id)) AS longest_dd_days,
       round((SELECT sum(pnl) FROM daily) / nullif(-min(dd), 0), 2) AS total_over_maxdd
FROM dd;

.print '== 6. by month'
SELECT strftime(day, '%Y-%m') AS month, count(*) AS days, sum(trades) AS trades,
       round(sum(pnl), 2) AS total, round(avg(pnl), 3) AS mean_day,
       round(avg(pnl) / nullif(stddev_samp(pnl) / sqrt(count(*)), 0), 2) AS t_days,
       round(min(pnl), 2) AS worst_day
FROM daily GROUP BY 1 ORDER BY 1;

.print '== 7. ten worst days'
SELECT day, trades, round(pnl, 2) AS pnl FROM daily ORDER BY pnl LIMIT 10;

RESET threads;
