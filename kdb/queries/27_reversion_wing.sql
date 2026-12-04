-- 27_reversion_wing.sql — after a sharp move, is the band spot just LEFT a buy (YES at ask + fee)?
-- Minute rows, one band away (|k|=1), spot was in it within 15 min, held to settlement.
-- HYPOTHESIS SCAN, not a test: pick one cell and replay it before believing it.
.read kdb/queries/25_thesis_view.sql
WITH r AS (
  SELECT day, regime,
         CASE WHEN mv300 <= -200 THEN '1: away >200' WHEN mv300 <= -100 THEN '2: away 100-200'
              WHEN mv300 <= -30 THEN '3: away 30-100' ELSE '4: other' END AS move5,
         CASE WHEN mins_left > 30 THEN '1: 30-55m' WHEN mins_left > 15 THEN '2: 15-30m' ELSE '3: 5-15m' END AS t_left,
         won - book_ask - ceil(7 * book_ask * (1 - book_ask) - 1e-9) / 100 AS v, book_ask, won
  FROM snaps WHERE is_minute AND abs(k) = 1 AND in_band_15m AND won IS NOT NULL
    AND mins_left BETWEEN 5 AND 55 AND book_ask BETWEEN 0.03 AND 0.45),
d AS (SELECT move5, t_left, day, avg(v) AS dv, count(*) AS c, avg(book_ask) AS a, avg(won) AS w FROM r GROUP BY ALL)
SELECT move5, t_left, sum(c) AS n_rows, count(*) AS n_day, round(sum(a*c)/sum(c),3) AS ask,
       round(sum(w*c)/sum(c),3) AS won_rate, round(avg(dv),4) AS yes_net,
       round(avg(dv) / nullif(stddev_samp(dv), 0) * sqrt(count(*)), 2) AS t_days
FROM d GROUP BY ALL ORDER BY move5, t_left;
