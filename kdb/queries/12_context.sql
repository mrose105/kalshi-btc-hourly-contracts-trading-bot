-- Q12  BOUNDARY_NO P&L by entry context.  t_days ~ mean daily net / its standard error:
--      |t| < 2 is noise.  Scanning many buckets WILL produce some |t| > 2 by luck — confirm
--      any bucket on the other half of the data before acting (see 19_split_half.sql).
WITH b AS (
  SELECT *, unnest([
    {k: 'regime',        v: coalesce(regime || ' ' || direction, '?')},
    {k: 'abs_z',         v: CASE WHEN z IS NULL THEN '?' WHEN abs(z) < 1.5 THEN '1.0-1.5' WHEN abs(z) < 2 THEN '1.5-2.0' WHEN abs(z) < 3 THEN '2.0-3.0' ELSE '3.0+' END},
    {k: 'vol_h',         v: CASE WHEN vol_h IS NULL THEN '?' WHEN vol_h < 0.0021 THEN 'a <0.21%' WHEN vol_h < 0.0035 THEN 'b 0.21-0.35%' ELSE 'c >0.35%' END},
    {k: 'entry_px',      v: CASE WHEN entry_px < 0.80 THEN 'a <0.80' WHEN entry_px < 0.85 THEN 'b 0.80-0.85' WHEN entry_px < 0.88 THEN 'c 0.85-0.88' ELSE 'd 0.88+' END},
    {k: 'mins_to_close', v: CASE WHEN mins_to_close < 10 THEN 'a <10' WHEN mins_to_close < 20 THEN 'b 10-20' WHEN mins_to_close < 30 THEN 'c 20-30' ELSE 'd 30+' END},
    {k: 'dist_to_band',  v: CASE WHEN dist_to_band IS NULL THEN '?' WHEN dist_to_band < 75 THEN 'a <$75' WHEN dist_to_band < 125 THEN 'b $75-125' WHEN dist_to_band < 175 THEN 'c $125-175' ELSE 'd $175+' END},
    {k: 'band_side',     v: coalesce(band_side, '?')},
    {k: 'width',         v: coalesce(width::VARCHAR, '?')},
    {k: 'hour_et',       v: lpad(hour_et::VARCHAR, 2, '0')},
    {k: 'weekday',       v: weekday}
  ]) AS g FROM nos),
d AS (SELECT g.k AS k, g.v AS v, date_et, sum(net) AS day_net, count(*) AS n, sum(profit::INT) AS wins FROM b GROUP BY ALL)
SELECT k AS dimension, v AS bucket, sum(n) AS trades, round(sum(wins) / sum(n), 3) AS win_rate,
       round(sum(day_net), 2) AS net, round(sum(day_net) / sum(n), 3) AS per_trade,
       count(*) AS days,
       round(avg(day_net) / nullif(stddev_samp(day_net) / sqrt(count(*)), 0), 2) AS t_days
FROM d GROUP BY ALL ORDER BY dimension, bucket;
