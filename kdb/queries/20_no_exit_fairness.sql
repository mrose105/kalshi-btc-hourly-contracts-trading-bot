-- 20_no_exit_fairness.sql — the wing lesson applied to NO exits.
-- Wings: the bid before close was FAIR on average, so selling only paid spread+fee
-- and cut the winners. Is the same true of each NO exit?
--   gap_per_contract = P(NO actually won) - price we sold at.
--   gap > 0  -> we sold too cheap (holding would have paid more on average)
--   gap < 0  -> the exit got out above fair (the rule is adding value)
-- Needs 00_setup.sql first (uses the `nos` view and `since`).

.print '== 1. exit price vs how often NO actually won, by exit rule'
WITH d AS (SELECT exit_reason, date_et, sum(exit_minus_hold) dd FROM nos GROUP BY 1,2)
SELECT n.exit_reason, count(*) n_trades,
       round(avg(exit_px),3) avg_exit_px,
       round(avg(won::INT),3) no_won,
       round(avg(won::INT) - avg(exit_px),3) gap_per_contract,
       round(sum(exit_minus_hold),2) exit_minus_hold,
       (SELECT round(avg(dd)/nullif(stddev_samp(dd)/sqrt(count(*)),0),2)
          FROM d WHERE d.exit_reason=n.exit_reason) t_days
FROM nos n GROUP BY 1 ORDER BY exit_minus_hold;

.print '== 2. edge_gone by the price it sold at (is the cheap end the problem?)'
SELECT CASE WHEN exit_px < .90 THEN 'a <.90' WHEN exit_px < .94 THEN 'b .90-.94'
            WHEN exit_px < .97 THEN 'c .94-.97' ELSE 'd .97+' END AS sold_at,
       count(*) n_trades, round(avg(exit_px),3) avg_exit_px, round(avg(won::INT),3) no_won,
       round(avg(won::INT) - avg(exit_px),3) gap_per_contract,
       round(sum(exit_minus_hold),2) exit_minus_hold
FROM nos WHERE exit_reason='edge_gone' GROUP BY 1 ORDER BY 1;

.print '== 3. edge_gone by minutes left when it sold'
SELECT CASE WHEN m < 5 THEN 'a <5' WHEN m < 10 THEN 'b 5-10' WHEN m < 20 THEN 'c 10-20'
            ELSE 'd 20+' END AS mins_left_at_exit,
       count(*) n_trades, round(avg(exit_px),3) avg_exit_px, round(avg(won::INT),3) no_won,
       round(avg(won::INT) - avg(exit_px),3) gap_per_contract,
       round(sum(exit_minus_hold),2) exit_minus_hold
FROM (SELECT *, (epoch(close_ts) - epoch(exit_ts))/60 AS m FROM nos WHERE exit_reason='edge_gone')
GROUP BY 1 ORDER BY 1;

.print '== 4. edge_gone trades that settled as losers (what holding would have cost)'
SELECT date_et, ticker, count AS n, entry_px, exit_px,
       round((epoch(close_ts) - epoch(exit_ts))/60,1) mins_left,
       round(expiration_value,2) settled, lo, hi, hold_net, net
FROM nos WHERE exit_reason='edge_gone' AND NOT won ORDER BY date_et;
