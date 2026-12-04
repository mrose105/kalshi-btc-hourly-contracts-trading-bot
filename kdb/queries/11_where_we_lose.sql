-- Q11  BOUNDARY_NO by HOW it ended.  exit_minus_hold > 0 = the exit beat holding to settlement.
SELECT exit_reason, count(*) AS n, round(avg(profit::INT), 3) AS win_rate,
       round(sum(net), 2) AS net, round(avg(net), 3) AS avg_net,
       round(sum(hold_net), 2) AS if_held, round(sum(exit_minus_hold), 2) AS exit_vs_hold,
       round(sum(entry_fee + exit_fee), 2) AS fees
FROM nos GROUP BY ALL ORDER BY net;
