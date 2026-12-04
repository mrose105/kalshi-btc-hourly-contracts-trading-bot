-- Q15  The 25 worst NO trades, with everything known at entry.  Look for a shared pattern.
SELECT entry_ts, ticker, count, entry_px, exit_reason, net, hold_net, regime, direction,
       round(z, 2) AS z, round(mom * 100, 3) AS mom_pct, round(vol_h * 100, 3) AS vol_h_pct,
       round(dist_to_band) AS dist, band_side, round(mins_to_close) AS mins_left
FROM nos ORDER BY net LIMIT 25;
