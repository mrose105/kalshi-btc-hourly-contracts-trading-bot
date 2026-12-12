-- 33_scenario_map.sql — which entry-time scenarios want a DIFFERENT path? (pattern search, honest)
--
-- Population: every BOUNDARY_NO fire moment in band_snaps (what the bot would trade), official
-- settlement, recorded BOOK prices only (fires without a book are dropped), 1-lot, fee
-- 0.07·p·(1-p) per contract, held to settlement. Exit rules (edge_gone/stop) are NOT scored here.
--
-- Scenario dimensions (all known AT the fire, no look-ahead; cut points fixed, see bottom):
--   pos    spot's place in its band, measured from the edge FACING the NO band (near/mid/far)
--   mv5    5-min spot move relative to the NO side (toward / flat / away, ±$20)
--   mv15   15-min move, same (±$40)
--   mins   minutes left (<12 / 12-21 / 21+)
--   vol    vol_h (<0.30% / 0.30-0.37% / 0.37%+)
--   zmag   |z| (1-1.25 / 1.25-1.6 / 1.6+)
--   nodist NO band distance in bands (1 / 2 / 3+)
--   sess   ET session (asia 20-03 / europe 03-09 / us 09-16 / late 16-20)
-- Cells: every level of every dimension, and every PAIR of levels of two dimensions.
--
-- Decisions scored per cell (cents per contract; day-clustered t):
--   wing_spot    edge of the current wing (spot band). Negative → "skip the wing here"
--   toward_vs    wing one band toward the NO minus the spot-band wing (paired). Positive → switch
--   away_vs      wing one band away from the NO minus the spot-band wing (paired)
--   no_hold      edge of the NO we sell, held to settlement. Negative → "skip the NO here"
--
-- A cell SURVIVES only if: >= 25 days, |t| above the Bonferroni bar for ALL tests run (printed),
-- and the same sign in both halves of the day range. Everything else is noise until proven.
-- In duckdb (project root):   .read kdb/queries/33_scenario_map.sql

SET threads = 4;
.maxrows 500

CREATE OR REPLACE TEMP TABLE s AS
SELECT b.*, (st.expiration_value >= b.lo AND st.expiration_value < b.hi)::INT AS won
FROM read_parquet('recordings/parquet/band_snaps/*/*.parquet', hive_partitioning = true) b
JOIN read_parquet('recordings/parquet/settlements.parquet') st USING (event)
WHERE b.is_fire AND b.no_pick_k IS NOT NULL AND b.no_pick_k <> 0;

-- one row per fire: spot band (k=0), toward-NO neighbour, away neighbour, the NO band
CREATE OR REPLACE TEMP TABLE f AS
SELECT s0.snap, s0.day, s0.ts, sign(s0.no_pick_k)::INT AS sd, s0.no_pick_k,
       CASE WHEN s0.no_pick_k < 0 THEN s0.pos_in_band ELSE 1 - s0.pos_in_band END AS pos_no,
       s0.mv300 * sign(s0.no_pick_k) AS mv5_no, s0.mv900 * sign(s0.no_pick_k) AS mv15_no,
       s0.mins_left, s0.vol_h, abs(s0.z) AS zabs,
       s0.won - s0.book_ask - 0.07 * s0.book_ask * (1 - s0.book_ask) AS e_spot,
       tw.won - tw.book_ask - 0.07 * tw.book_ask * (1 - tw.book_ask) AS e_toward,
       aw.won - aw.book_ask - 0.07 * aw.book_ask * (1 - aw.book_ask) AS e_away,
       (1 - nb.won) - (1 - nb.book_bid) - 0.07 * nb.book_bid * (1 - nb.book_bid) AS e_no
FROM s s0
LEFT JOIN s tw ON tw.snap = s0.snap AND tw.k = sign(s0.no_pick_k)
                AND tw.book_ask BETWEEN 0.01 AND 0.99 AND tw.k <> s0.no_pick_k
LEFT JOIN s aw ON aw.snap = s0.snap AND aw.k = -sign(s0.no_pick_k) AND aw.book_ask BETWEEN 0.01 AND 0.99
LEFT JOIN s nb ON nb.snap = s0.snap AND nb.k = s0.no_pick_k AND nb.book_bid BETWEEN 0.01 AND 0.99
WHERE s0.k = 0 AND s0.book_ask BETWEEN 0.01 AND 0.99;
-- (toward neighbour = the NO band itself when the NO is adjacent: buying both sides of one
--  contract is not a wing, so those fires leave toward_vs empty)

CREATE OR REPLACE TEMP TABLE dl AS
UNPIVOT (
  SELECT snap,
    CASE WHEN pos_no < 1/3 THEN '1 near NO edge' WHEN pos_no < 2/3 THEN '2 middle' ELSE '3 far edge' END AS pos,
    CASE WHEN mv5_no > 20 THEN '1 toward NO' WHEN mv5_no < -20 THEN '3 away' ELSE '2 flat' END AS mv5,
    CASE WHEN mv15_no > 40 THEN '1 toward NO' WHEN mv15_no < -40 THEN '3 away' ELSE '2 flat' END AS mv15,
    CASE WHEN mins_left < 12 THEN '1 <12' WHEN mins_left < 21 THEN '2 12-21' ELSE '3 21+' END AS mins,
    CASE WHEN vol_h < 0.0030 THEN '1 low' WHEN vol_h < 0.0037 THEN '2 mid' ELSE '3 high' END AS vol,
    CASE WHEN zabs < 1.25 THEN '1 <1.25' WHEN zabs < 1.6 THEN '2 1.25-1.6' ELSE '3 1.6+' END AS zmag,
    CASE abs(no_pick_k) WHEN 1 THEN '1 adjacent' WHEN 2 THEN '2 two' ELSE '3 three+' END AS nodist,
    CASE WHEN hour(timezone('America/New_York', ts)) >= 20 OR hour(timezone('America/New_York', ts)) < 3 THEN '1 asia'
         WHEN hour(timezone('America/New_York', ts)) < 9 THEN '2 europe'
         WHEN hour(timezone('America/New_York', ts)) < 16 THEN '3 us' ELSE '4 late' END AS sess
  FROM f)
ON pos, mv5, mv15, mins, vol, zmag, nodist, sess INTO NAME dim VALUE lvl;

-- cells: single levels + all pairs of levels across two dimensions
CREATE OR REPLACE TEMP TABLE cellsnap AS
SELECT dim || '=' || lvl AS cell, snap FROM dl
UNION ALL
SELECT a.dim || '=' || a.lvl || ' & ' || b.dim || '=' || b.lvl, a.snap
FROM dl a JOIN dl b ON a.snap = b.snap AND a.dim < b.dim;

CREATE OR REPLACE TEMP TABLE m AS
UNPIVOT (SELECT snap, day, e_spot AS wing_spot, e_toward - e_spot AS toward_vs,
                e_away - e_spot AS away_vs, e_no AS no_hold FROM f)
ON wing_spot, toward_vs, away_vs, no_hold INTO NAME metric VALUE v;

CREATE OR REPLACE TEMP TABLE mid_day AS SELECT median(day) AS d FROM f;

-- per cell × metric × day sums (1-lot $/day), then day-clustered stats
CREATE OR REPLACE TEMP TABLE cd AS
SELECT c.cell, m.metric, m.day, sum(m.v) AS v, count(*) AS n
FROM cellsnap c JOIN m USING (snap) WHERE m.v IS NOT NULL GROUP BY ALL;

CREATE OR REPLACE TEMP TABLE res AS
SELECT cell, metric, sum(n) AS n, count(*) AS days,
       100 * sum(v) / sum(n) AS c_per_ct,
       avg(v) / nullif(stddev_samp(v) / sqrt(count(*)), 0) AS t_days,
       100 * sum(v) FILTER (WHERE day < (SELECT d FROM mid_day)) / nullif(sum(n) FILTER (WHERE day < (SELECT d FROM mid_day)), 0) AS h1,
       100 * sum(v) FILTER (WHERE day >= (SELECT d FROM mid_day)) / nullif(sum(n) FILTER (WHERE day >= (SELECT d FROM mid_day)), 0) AS h2
FROM cd GROUP BY cell, metric;

-- Bonferroni bar: two-sided 5% over every test with >= 25 days (normal quantile,
-- Abramowitz–Stegun 26.2.23)
CREATE OR REPLACE TEMP TABLE bar AS
WITH k AS (SELECT count(*) AS tests FROM res WHERE days >= 25),
     p AS (SELECT tests, 0.025 / tests AS p, sqrt(-2 * ln(0.025 / tests)) AS w FROM k)
SELECT tests, w - (2.515517 + 0.802853 * w + 0.010328 * w * w)
                / (1 + 1.432788 * w + 0.189269 * w * w + 0.001308 * w * w * w) AS t_bar
FROM p;

.print '== 0. population and the multiple-testing bar'
SELECT (SELECT count(*) FROM f) AS fires, (SELECT count(DISTINCT day) FROM f) AS days,
       (SELECT min(day) FROM f) AS first_day, (SELECT max(day) FROM f) AS last_day,
       tests, round(t_bar, 2) AS t_bar FROM bar;

.print '== 1. baseline over ALL fires (c/contract)'
SELECT metric, sum(n) AS n, round(100 * sum(v) / sum(n), 2) AS c_per_ct,
       round(avg(v) / (stddev_samp(v) / sqrt(count(*))), 2) AS t_days
FROM (SELECT metric, day, sum(v) AS v, count(*) AS n FROM m WHERE v IS NOT NULL GROUP BY ALL)
GROUP BY metric ORDER BY metric;

.print '== 2. SURVIVORS (|t| >= bar, >= 25 days, same sign both halves)'
SELECT metric, cell, n, days, round(c_per_ct, 2) AS c_per_ct, round(t_days, 2) AS t_days,
       round(h1, 2) AS h1, round(h2, 2) AS h2
FROM res, bar
WHERE days >= 25 AND abs(t_days) >= t_bar AND sign(h1) = sign(h2) AND sign(h1) = sign(c_per_ct)
ORDER BY metric, abs(t_days) DESC;

.print '== 3. leads: top 8 per metric by |t| (>= 25 days, halves agree) — hypotheses, NOT findings'
SELECT metric, cell, n, days, round(c_per_ct, 2) AS c_per_ct, round(t_days, 2) AS t_days,
       round(h1, 2) AS h1, round(h2, 2) AS h2
FROM (SELECT *, row_number() OVER (PARTITION BY metric ORDER BY abs(t_days) DESC) AS r
      FROM res WHERE days >= 25 AND sign(h1) = sign(h2) AND sign(h1) = sign(c_per_ct))
WHERE r <= 8 ORDER BY metric, r;

.print '== 4. single-dimension map (all levels, for reading the shape)'
SELECT cell, metric, n, days, round(c_per_ct, 2) AS c_per_ct, round(t_days, 2) AS t_days,
       round(h1, 2) AS h1, round(h2, 2) AS h2
FROM res WHERE cell NOT LIKE '% & %'
ORDER BY metric, cell;

RESET threads;
-- Cut points were set once from the fire-population quantiles (2026-12-09: mv300 p33/p67 ≈ ∓$20,
-- mv900 ≈ ∓$40, mins ≈ 11/21, vol_h ≈ 0.30/0.37%, |z| ≈ 1.22/1.62). Keep them FIXED; re-cutting
-- after looking at results is how a scan manufactures a pattern.
