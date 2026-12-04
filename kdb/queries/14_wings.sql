-- Q14  Wings (paired YES, held to settlement since 2026-11-14).  By entry context.
SELECT CASE WHEN vol_h IS NULL THEN '?' WHEN vol_h < 0.0021 THEN 'a <0.21%' WHEN vol_h < 0.0035 THEN 'b 0.21-0.35%' ELSE 'c >0.35%' END AS vol_h,
       coalesce(regime, '?') AS regime,
       count(*) AS n, round(avg(won::INT), 3) AS settled_yes, round(avg(entry_px), 3) AS avg_price,
       round(sum(net), 2) AS net, round(sum(hold_net), 2) AS if_held
FROM wings GROUP BY ALL ORDER BY vol_h, regime;
-- Every wing settled since the hold trial began, nearest misses first
SELECT entry_ts, ticker, count, entry_px, won, net, expiration_value, lo, hi,
       round(least(abs(expiration_value - lo), abs(expiration_value - hi)), 2) AS edge_distance
FROM wings WHERE entry_ts >= TIMESTAMPTZ '2026-11-14 15:57:00-05' ORDER BY won, edge_distance;
