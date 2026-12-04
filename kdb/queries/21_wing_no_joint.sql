-- 21_wing_no_joint.sql — use the wing as a label for what BTC did in the hour.
-- Wing = YES on the band spot is in; NO = the boundary band next to it.
--   both_won    : BTC stayed in its band            (the ideal hour)
--   no_only_won : BTC left, but away from our NO band
--   both_lost   : BTC moved INTO / through our NO band (the hour that hurts)
-- What did the entry look like in each group? Needs 00_setup.sql first.

CREATE OR REPLACE TEMP VIEW pair AS
SELECT n.date_et, n.event, n.entry_ts, n.ticker AS no_ticker, w.ticker AS wing_ticker,
       n.net AS no_net, w.hold_net AS wing_net, n.exit_reason AS no_exit,
       n.regime, n.direction, n.z, n.mom, n.vol_h, n.band_side, n.dist_to_band,
       n.mins_to_close, n.entry_px AS no_px, w.entry_px AS wing_px, n.width,
       CASE WHEN w.won AND n.won THEN 'both_won'
            WHEN n.won THEN 'no_only_won'
            WHEN w.won THEN 'wing_only_won'
            ELSE 'both_lost' END AS outcome
FROM nos n JOIN trips w
  ON w.strategy='WING' AND w.event=n.event
 AND abs(epoch(w.entry_ts) - epoch(n.entry_ts)) <= 2
WHERE w.won IS NOT NULL;

.print '== 1. hours by joint outcome'
SELECT outcome, count(*) n_hours, round(sum(no_net),2) no_net, round(sum(wing_net),2) wing_net,
       round(sum(no_net)+sum(wing_net),2) combined
FROM pair GROUP BY 1 ORDER BY 1;

.print '== 2. entry context by joint outcome (what does a both_lost hour look like?)'
SELECT outcome, count(*) n_hours,
       round(avg(abs(z)),2) avg_abs_z, round(avg(mom),5) avg_mom,
       round(avg(vol_h)*100,3) vol_h_pct, round(avg(dist_to_band),0) avg_dist,
       round(avg(mins_to_close),1) mins_left, round(avg(no_px),3) no_px, round(avg(wing_px),3) wing_px,
       round(avg((band_side='band_above_spot')::INT),2) share_band_above
FROM pair GROUP BY 1 ORDER BY 1;

.print '== 3. does momentum point AT the NO band in the losing hours?'
-- toward = momentum sign points from spot toward the NO band
SELECT CASE WHEN mom IS NULL OR band_side IS NULL THEN '?'
            WHEN (band_side='band_above_spot' AND mom > 0) OR (band_side='band_below_spot' AND mom < 0)
                 THEN 'mom_toward_no_band' ELSE 'mom_away' END AS momentum,
       count(*) n_hours,
       round(avg((outcome='both_lost')::INT),3) share_both_lost,
       round(sum(no_net),2) no_net, round(sum(wing_net),2) wing_net
FROM pair GROUP BY 1 ORDER BY 1;

.print '== 4. the same momentum split on ALL NO trades (not just hours with a wing)'
WITH d AS (
  SELECT CASE WHEN mom IS NULL OR band_side IS NULL OR band_side='spot_inside' THEN '?'
              WHEN (band_side='band_above_spot' AND mom > 0) OR (band_side='band_below_spot' AND mom < 0)
                   THEN 'mom_toward_no_band' ELSE 'mom_away' END AS momentum,
         date_et, won, net FROM nos)
SELECT momentum, count(*) n_trades, round(avg(won::INT),3) win_rate, round(sum(net),2) net,
       round(avg(net),3) per_trade
FROM d GROUP BY 1 ORDER BY 1;
