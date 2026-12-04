-- Q10  Where does the money go overall?  Strategy x mode x month, net of fees.
--      hold_net = what holding every entry to Kalshi's official settlement would have made.
SELECT strategy, mode, strftime(date_et, '%Y-%m') AS month,
       count(*) AS trades, round(avg(profit::INT), 3) AS win_rate,
       round(sum(net), 2) AS net, round(sum(hold_net), 2) AS if_held,
       round(sum(entry_fee + exit_fee), 2) AS fees
FROM (SELECT *, net > 0 AS profit FROM trips WHERE net IS NOT NULL)
GROUP BY ALL ORDER BY strategy, mode, month;
