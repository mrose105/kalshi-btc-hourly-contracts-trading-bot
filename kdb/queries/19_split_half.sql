-- Q19  Before believing ANY bucket from Q12: does it hold in both halves of the window?
--      Edit the CASE to the bucket you are testing.
WITH t AS (SELECT *,
  CASE WHEN date_et < getvariable('since') + ((SELECT max(date_et) FROM nos) - getvariable('since'))::INTEGER // 2
       THEN 'half1' ELSE 'half2' END AS half,
  CASE WHEN vol_h >= 0.0035 THEN 'test bucket' ELSE 'rest' END AS bucket   -- <- edit me
  FROM nos)
SELECT bucket, half, count(*) AS n, round(sum(net), 2) AS net, round(avg(net), 3) AS per_trade
FROM t GROUP BY ALL ORDER BY bucket, half;
