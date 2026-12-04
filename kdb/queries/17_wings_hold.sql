-- 17_wings_hold.sql — did holding wings to settlement help?
-- Needs 00_setup.sql first (TimeZone). Hold trial live from 2026-11-14 15:57 ET.
-- hold_net exists for EVERY wing, so sold-era wings also tell us what holding would have done.

SET VARIABLE hold_start = TIMESTAMPTZ '2026-11-14 15:57:00-05';

CREATE OR REPLACE TEMP VIEW w AS
SELECT *,
       CASE WHEN entry_ts >= getvariable('hold_start') THEN 'held' ELSE 'sold' END AS era,
       count * entry_px AS stake
FROM read_parquet('recordings/parquet/trips.parquet')
WHERE strategy = 'WING' AND won IS NOT NULL;

.print '== 1. era summary (net = what we actually got; hold_net = if held to settlement)'
SELECT era, count(*) n, sum(won::INT) wins,
       round(avg(entry_px),3) avg_px,
       round(avg(won::INT),3) win_rate,
       round(sum(stake),2) staked,
       round(sum(net),2) net,
       round(sum(hold_net),2) hold_net,
       round(sum(net - hold_net),2) exit_minus_hold,
       round(sum(net)/sum(stake),3) roi
FROM w GROUP BY era ORDER BY era;

.print '== 2. sold era: what the ladder exit did vs holding, by exit reason'
SELECT exit_reason, count(*) n,
       round(avg(exit_px),3) avg_exit_px,
       round(avg(won::INT),3) settled_yes,
       round(sum(net),2) net, round(sum(hold_net),2) hold_net,
       round(sum(net - hold_net),2) exit_minus_hold
FROM w WHERE era='sold' GROUP BY 1 ORDER BY exit_minus_hold;

.print '== 3. calibration: YES win rate vs price paid (+fee), all wings'
SELECT CASE WHEN entry_px < .10 THEN 'a <.10' WHEN entry_px < .20 THEN 'b .10-.20'
            WHEN entry_px < .30 THEN 'c .20-.30' WHEN entry_px < .45 THEN 'd .30-.45'
            ELSE 'e .45+' END AS px,
       count(*) n, round(avg(entry_px),3) px_paid,
       round(avg(entry_fee/count),3) fee_per,
       round(avg(won::INT),3) win_rate,
       round(avg(won::INT) - avg(entry_px) - avg(entry_fee/count),3) edge_per_contract,
       round(sum(hold_net),2) hold_net
FROM w GROUP BY 1 ORDER BY 1;

.print '== 4. hold_net by entry context (all wings; day-clustered t)'
WITH b AS (
  SELECT date_et, hold_net, unnest([
    'regime:' || coalesce(regime,'?'),
    'band_side:' || coalesce(band_side,'?'),
    'vol:' || CASE WHEN vol_h IS NULL THEN '?' WHEN vol_h < .0021 THEN '<.21%'
                   WHEN vol_h < .0035 THEN '.21-.35%' ELSE '>.35%' END,
    'mins_left:' || CASE WHEN mins_to_close < 10 THEN '<10' WHEN mins_to_close < 20 THEN '10-20'
                         WHEN mins_to_close < 40 THEN '20-40' ELSE '40+' END,
    'size:' || CASE WHEN count <= 2 THEN '1-2' WHEN count <= 6 THEN '3-6' ELSE '7+' END
  ]) AS bucket FROM w),
d AS (SELECT bucket, date_et, sum(hold_net) day_pnl, count(*) k FROM b GROUP BY 1,2)
SELECT bucket, sum(k) n, count(*) n_days, round(sum(day_pnl),2) hold_net,
       round(avg(day_pnl) / nullif(stddev_samp(day_pnl)/sqrt(count(*)),0),2) t_days
FROM d GROUP BY 1 ORDER BY bucket;

.print '== 5. held era: the wing vs its NO leg in the same hour'
SELECT w.era, count(*) n_hours,
       round(sum(w.net),2) wing_net,
       round(sum(n.net),2) no_net,
       round(sum(w.net)+sum(n.net),2) combined,
       round(corr(w.hold_net, n.net),2) corr_wing_no
FROM w JOIN read_parquet('recordings/parquet/trips.parquet') n
  ON n.strategy='BOUNDARY_NO' AND n.event=w.event
 AND abs(epoch(n.entry_ts) - epoch(w.entry_ts)) <= 2
GROUP BY 1 ORDER BY 1;

.print '== 6. held wings, cumulative by day'
SELECT date_et, count(*) n, sum(won::INT) wins, round(sum(net),2) day_net,
       round(sum(sum(net)) OVER (ORDER BY date_et),2) cum
FROM w WHERE era='held' GROUP BY 1 ORDER BY 1;
