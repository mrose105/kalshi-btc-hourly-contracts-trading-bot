-- 18_wing_sell_vs_hold.sql — for HELD wings: what would simple sell rules have paid?
-- Uses the recorded order book (YES best_bid), not hindsight: each rule only looks at
-- bids up to the moment it sells. Sales pay the taker fee (conservative; maker = 0).
-- Needs 00_setup.sql first. Book data ends at the last build_books run.

SET VARIABLE hold_start = TIMESTAMPTZ '2026-11-14 15:57:00-05';

CREATE OR REPLACE TEMP VIEW hw AS
SELECT entry_ts, close_ts, ticker, count, entry_px, entry_fee, won, hold_net, date_et
FROM read_parquet('recordings/parquet/trips.parquet')
WHERE strategy='WING' AND won IS NOT NULL AND entry_ts >= getvariable('hold_start');

CREATE OR REPLACE TEMP VIEW path AS
SELECT hw.*, b.ts, b.best_bid AS bid,
       epoch(hw.close_ts) - epoch(b.ts) AS secs_left
FROM hw JOIN read_parquet('recordings/parquet/books/*/*.parquet', hive_partitioning=true) b
  ON b.ticker = hw.ticker AND b.ts > hw.entry_ts AND b.ts < hw.close_ts
WHERE b.best_bid IS NOT NULL;

-- one exit price per wing per rule (NULL = rule never fired -> hold to settlement)
CREATE OR REPLACE TEMP VIEW rules AS
SELECT ticker, entry_ts,
  arg_min(bid, CASE WHEN secs_left <= 600 THEN -secs_left END) AS t10,   -- first bid at/after T-10m
  arg_min(bid, CASE WHEN secs_left <= 300 THEN -secs_left END) AS t5,    -- first bid at/after T-5m
  arg_min(bid, CASE WHEN bid >= 2*entry_px THEN epoch(ts) END) AS tp2x,  -- first time bid doubles
  arg_min(bid, CASE WHEN bid >= 1.5*entry_px THEN epoch(ts) END) AS tp15x,
  max(bid) AS peak_bid_hindsight
FROM path GROUP BY 1,2;

CREATE OR REPLACE TEMP VIEW pnl AS
SELECT hw.date_et, hw.ticker, hw.count n, hw.entry_px, hw.won, hw.hold_net,
       r.peak_bid_hindsight,
       unnest(['sell_T-10m','sell_T-5m','take_profit_2x','take_profit_1.5x']) AS rule,
       unnest([r.t10, r.t5, r.tp2x, r.tp15x]) AS exit_bid
FROM hw JOIN rules r USING (ticker, entry_ts);

.print '== held wings with book coverage'
SELECT count(*) wings, round(sum(hold_net),2) hold_net,
       round(avg(peak_bid_hindsight),3) avg_peak_bid,
       round(avg(entry_px),3) avg_entry
FROM hw JOIN rules USING (ticker, entry_ts);

.print '== each rule vs holding (rule_minus_hold > 0 means selling beat holding)'
WITH x AS (
  SELECT *, CASE WHEN exit_bid IS NULL THEN hold_net
                 ELSE n*exit_bid - n*entry_px
                      - (SELECT entry_fee FROM hw WHERE hw.ticker=pnl.ticker LIMIT 1)
                      - ceil(7*n*exit_bid*(1-exit_bid))/100 END AS rule_net
  FROM pnl),
d AS (SELECT rule, date_et, sum(rule_net - hold_net) dd FROM x GROUP BY 1,2)
SELECT x.rule, count(*) wings, count(exit_bid) fired,
       round(sum(rule_net),2) rule_net, round(sum(hold_net),2) hold_net,
       round(sum(rule_net - hold_net),2) rule_minus_hold,
       (SELECT round(avg(dd)/nullif(stddev_samp(dd)/sqrt(count(*)),0),2) FROM d WHERE d.rule=x.rule) t_days
FROM x GROUP BY x.rule ORDER BY rule_minus_hold DESC;

.print '== losers that were up big first (held to 0 after bid >= 2x entry)'
SELECT date_et, ticker, count AS n, entry_px, round(peak_bid_hindsight,2) peak_bid, won, hold_net
FROM hw JOIN rules USING (ticker, entry_ts)
WHERE NOT won AND peak_bid_hindsight >= 2*entry_px ORDER BY date_et;
