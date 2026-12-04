-- 26_wing_momentum.sql — at NO fire moments, does a momentum-side wing beat the spot band
-- when momentum / z is strong?  (band_snaps; needs 25_thesis.sql view `snaps` → this file creates it)
.read kdb/queries/25_thesis_view.sql
WITH f AS (
  SELECT *, k * sign(no_pick_k) AS toward_no,
         won - book_ask - ceil(7 * book_ask * (1 - book_ask) - 1e-9) / 100 AS v
  FROM snaps WHERE is_fire AND no_pick_k IS NOT NULL AND won IS NOT NULL
    AND book_ask BETWEEN 0.03 AND 0.45
  QUALIFY row_number() OVER (PARTITION BY ticker ORDER BY ts) = 1),
g AS (SELECT *,
        CASE WHEN abs(mom) < 0.0015 THEN '1: |mom| <0.15%' WHEN abs(mom) < 0.004 THEN '2: 0.15-0.4%'
             ELSE '3: >0.4%' END AS mom_b,
        CASE WHEN mins_left > 30 THEN '1: 30-60m' WHEN mins_left > 15 THEN '2: 15-30m' ELSE '3: <15m' END AS t_b,
        CASE WHEN toward_no = 0 THEN 'spot band' WHEN toward_no = 1 THEN 'toward NO / momentum?' WHEN toward_no = -1 THEN 'away' END AS cand
      FROM f WHERE toward_no BETWEEN -1 AND 1),
d AS (SELECT mom_b, cand, day, sum(v) AS dv, count(*) AS c FROM g GROUP BY ALL)
SELECT mom_b, cand, sum(c) AS n, count(*) AS n_day, round(sum(dv)/sum(c), 4) AS net_per_contract,
       round(avg(dv) / nullif(stddev_samp(dv), 0) * sqrt(count(*)), 2) AS t_days
FROM d GROUP BY ALL ORDER BY mom_b, cand;
