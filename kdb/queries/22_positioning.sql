-- 22_positioning.sql — geometry of wing band vs NO band at entry.
--   wing band = band spot is in (YES); NO band = boundary band we sell.
--   pos_in_wing : where spot sits inside the wing band, 0 = far edge from the NO band,
--                 1 = edge facing the NO band (closer to 1 = closer to danger)
--   gap_bands   : full bands BETWEEN the wing band and the NO band (0 = adjacent)
--   dist        : $ from spot to the near edge of the NO band
-- Needs 00_setup.sql first.

CREATE OR REPLACE TEMP VIEW geo AS
SELECT n.date_et, n.event, n.ticker AS no_ticker, w.ticker AS wing_ticker,
       n.spot, n.lo AS no_lo, n.hi AS no_hi, w.lo AS w_lo, w.hi AS w_hi,
       n.width AS no_width, w.width AS wing_width,
       n.won AS no_won, w.won AS wing_won, n.net AS no_net, w.hold_net AS wing_net,
       n.dist_to_band AS dist, n.mins_to_close,
       CASE WHEN n.lo > w.hi THEN 'no_above' ELSE 'no_below' END AS no_side,
       CASE WHEN n.lo > w.hi THEN (n.spot - w.lo) / (w.hi - w.lo)
            ELSE (w.hi - n.spot) / (w.hi - w.lo) END AS pos_in_wing,
       CASE WHEN n.lo > w.hi THEN round((n.lo - w.hi) / n.width)
            ELSE round((w.lo - n.hi) / n.width) END AS gap_bands
FROM nos n JOIN trips w
  ON w.strategy='WING' AND w.event=n.event
 AND abs(epoch(w.entry_ts) - epoch(n.entry_ts)) <= 2
WHERE w.won IS NOT NULL AND n.spot IS NOT NULL AND w.lo IS NOT NULL;

.print '== 1. layout: how far apart are the wing and NO bands?'
SELECT gap_bands, no_width, wing_width, count(*) n_hours,
       round(avg(no_won::INT),3) no_win, round(avg(wing_won::INT),3) wing_win,
       round(sum(no_net),2) no_net, round(sum(wing_net),2) wing_net,
       round(sum(no_net)+sum(wing_net),2) combined
FROM geo GROUP BY ALL ORDER BY ALL;

.print '== 2. where spot sits inside the wing band (1 = right next to the NO band)'
SELECT CASE WHEN pos_in_wing < .25 THEN 'a 0-.25 far side' WHEN pos_in_wing < .5 THEN 'b .25-.50'
            WHEN pos_in_wing < .75 THEN 'c .50-.75' ELSE 'd .75-1 near NO band' END AS spot_pos,
       count(*) n_hours, round(avg(dist),0) avg_dist,
       round(avg(no_won::INT),3) no_win, round(avg(wing_won::INT),3) wing_win,
       round(sum(no_net),2) no_net, round(sum(wing_net),2) wing_net,
       round(sum(no_net)+sum(wing_net),2) combined
FROM geo GROUP BY 1 ORDER BY 1;

.print '== 3. same split, NO band above vs below spot'
SELECT no_side,
       CASE WHEN pos_in_wing < .5 THEN 'far half' ELSE 'near half' END AS spot_pos,
       count(*) n_hours, round(avg(no_won::INT),3) no_win, round(avg(wing_won::INT),3) wing_win,
       round(sum(no_net),2) no_net, round(sum(wing_net),2) wing_net
FROM geo GROUP BY ALL ORDER BY ALL;

.print '== 4. ALL NO trades: $ distance to the NO band, finer buckets'
WITH d AS (
  SELECT (floor(dist_to_band/25)*25)::INT AS dist_bucket, date_et, won, net FROM nos
  WHERE dist_to_band IS NOT NULL),
dd AS (SELECT dist_bucket, date_et, sum(net) p FROM d GROUP BY 1,2)
SELECT d.dist_bucket, count(*) n_trades, round(avg(won::INT),3) win_rate,
       round(sum(net),2) net, round(avg(net),3) per_trade,
       (SELECT round(avg(p)/nullif(stddev_samp(p)/sqrt(count(*)),0),2) FROM dd
         WHERE dd.dist_bucket=d.dist_bucket) t_days
FROM d GROUP BY 1 ORDER BY 1;

.print '== 5. losing hours: where did BTC settle relative to the two bands?'
SELECT date_et, no_ticker, wing_ticker, round(spot,0) spot_at_entry,
       round(pos_in_wing,2) pos_in_wing, gap_bands, round(dist,0) dist,
       round(t.expiration_value,0) settled, no_won, wing_won,
       round(no_net,2) no_net, round(wing_net,2) wing_net
FROM geo JOIN (SELECT DISTINCT ticker, expiration_value FROM trips) t ON t.ticker = geo.no_ticker
WHERE NOT no_won ORDER BY date_et;
