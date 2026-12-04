-- 23_wing_replay.sql — query the wing replay (python3 kdb/wing_replay.py builds it).
-- One row per wing the live code would have bought; units = $ per 1-contract wing.
-- pnl_book = priced at the recorded book ask (what live fills at); pnl_feed = stale feed.

CREATE OR REPLACE TEMP VIEW wr AS
SELECT *, day::DATE AS d FROM read_parquet('recordings/parquet/wing_replay.parquet')
WHERE won IS NOT NULL;

.print '== 1. coverage'
SELECT count(*) wings, count(pnl_book) with_book_price, min(d) first_day, max(d) last_day
FROM wr;

.print '== 2. by gap between wing band and NO band (0 = adjacent), book-priced'
SELECT gap_bands, wing_width, count(*) n, round(avg(book_ask),3) ask,
       round(avg(won),3) win_rate, round(avg(pnl_book),4) per_contract,
       round(sum(pnl_book),2) total
FROM wr WHERE pnl_book IS NOT NULL GROUP BY ALL ORDER BY ALL;

.print '== 3. gap x where spot sits in the wing band (1 = edge facing the NO band)'
SELECT gap_bands,
       CASE WHEN pos_in_wing < .25 THEN 'a 0-.25' WHEN pos_in_wing < .5 THEN 'b .25-.5'
            WHEN pos_in_wing < .75 THEN 'c .5-.75' ELSE 'd .75-1' END AS spot_pos,
       count(*) n, round(avg(book_ask),3) ask, round(avg(won),3) win_rate,
       round(avg(pnl_book),4) per_contract, round(sum(pnl_book),2) total
FROM wr WHERE pnl_book IS NOT NULL GROUP BY ALL ORDER BY ALL;

.print '== 4. adjacent-only vs all wings, by month (book-priced)'
SELECT strftime(d, '%Y-%m') AS month, count(*) all_n, round(sum(pnl_book),2) all_wings,
       count(*) FILTER (WHERE gap_bands = 0) adj_n,
       round(sum(pnl_book) FILTER (WHERE gap_bands = 0),2) adjacent_only,
       round(sum(pnl_book) FILTER (WHERE gap_bands >= 1),2) skipped_part
FROM wr WHERE pnl_book IS NOT NULL GROUP BY 1 ORDER BY 1;

.print '== 5. is the gap just a proxy for something else? (book-priced)'
SELECT gap_bands, regime,
       CASE WHEN vol_h < .0021 THEN 'a <.21%' WHEN vol_h < .0035 THEN 'b .21-.35%' ELSE 'c >.35%' END vol,
       count(*) n, round(avg(won),3) win_rate, round(avg(pnl_book),4) per_contract
FROM wr WHERE pnl_book IS NOT NULL GROUP BY ALL HAVING count(*) >= 10 ORDER BY ALL;
