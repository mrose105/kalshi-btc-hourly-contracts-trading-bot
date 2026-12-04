-- Q16  Is there edge AT ENTRY, before any exit rule?  For NO: the price paid is the market's
--      implied P(NO wins).  If settled_no beats price + fee, entries are good and any loss
--      comes from exits.  If not, no exit rule can fix it.
SELECT CASE WHEN entry_px < 0.80 THEN 'a <0.80' WHEN entry_px < 0.85 THEN 'b 0.80-0.85'
            WHEN entry_px < 0.88 THEN 'c 0.85-0.88' ELSE 'd 0.88+' END AS price,
       count(*) AS n, round(avg(entry_px), 3) AS implied_p_no,
       round(avg(won::INT), 3) AS settled_no,
       round(avg(won::INT) - avg(entry_px) - avg(entry_fee / count), 3) AS edge_after_fee,
       round(avg(1 - model_p_yes), 3) AS model_p_no
FROM nos GROUP BY ALL ORDER BY price;
