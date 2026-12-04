-- Q13  Is each EXIT rule earning its keep?  Per rule: how often the exit beat holding to
--      official settlement, and the total it added (+) or cost (-) vs holding.
SELECT exit_reason, count(*) AS n,
       round(avg((exit_minus_hold > 0)::INT), 3) AS share_exit_better,
       round(sum(exit_minus_hold), 2) AS exit_vs_hold_total,
       round(avg(exit_minus_hold), 3) AS per_trade,
       round(avg(won::INT), 3) AS would_have_won_if_held
FROM nos WHERE exit_minus_hold IS NOT NULL
GROUP BY ALL ORDER BY exit_vs_hold_total;
-- The stop specifically, case by case: where did BTC settle relative to the band?
SELECT entry_ts, ticker, count, entry_px, round(exit_px, 3) AS exit_px, net, hold_net, exit_minus_hold,
       expiration_value, lo, hi,
       round(CASE WHEN expiration_value < lo THEN expiration_value - lo
                  WHEN expiration_value > hi THEN expiration_value - hi ELSE 0 END, 2) AS settled_outside_by
FROM nos WHERE exit_reason IN ('misprice_failed', 'no_catastrophe') OR exit_reason LIKE 'stop%'
ORDER BY entry_ts;
