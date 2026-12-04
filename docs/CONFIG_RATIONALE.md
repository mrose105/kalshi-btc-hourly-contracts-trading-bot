# Configuration Rationale

Why each parameter holds the value it does: the measurement behind it, what was
tried and rejected, and what breaks if it moves.

Extracted from `kalshi_btc_bot/config.py`, which had grown to 1,040 lines to hold
123 settings — an 86% comment ratio. **Nothing was deleted.** The evidence moved
here; the settings stayed there, each carrying a link to its section.

> Comments never cost anything at runtime. Python strips them at compile time and
> the cached bytecode is byte-identical with or without them — verified at 714
> bytes either way, a 4.7 KB `.pyc`, and a 0.21 ms module load. This split is
> purely so the settings can be read at a glance.

---

## PAPER_CAPITAL

simulated capital for paper mode — matches the
backtest's capacity-curve reference point where
the strategy is shown to work (docs/BACKTEST_INTEGRITY.md
§7); $10K sizes positions past what real Kalshi
depth can absorb without severe exit slippage.

## MAX_EXPOSURE_PCT

Risk controls
2026-07-06: tightened across the board after a live session lost ~7% in under
40 minutes via repeated max-Kelly-sized re-entries on the same boundary
(see boundary_risk cooldown fix same week). Smaller per-trade size + smaller
exposure cap + faster stop + faster session breaker compound together so no
single bad regime can reproduce that drawdown rate.

## STRIKE_CLUSTER_DIST

skip a new entry if its strike is within this many
dollars of an existing open position's strike in the
same expiry window — MAX_POSITIONS caps capital
concentration but not directional correlation. 2026-07-07:
observed live — 4 RANGE positions opened within 2 min on
adjacent strikes (62550-62850), then one BTC breakout
busted all 4 simultaneously and filled every slot with
dead positions, locking out a genuinely better ATM entry.

## UNTRACKED_EXPOSURE_LIMIT

block new trades if live exposure exceeds tracked exposure by this much

## SETTLE_RESULT_WAIT_SECS

Paper positions that ride to expiry now settle on **Kalshi's own `result`**
(`/markets/{ticker}`), not on `is_in_money(spot)`. The old rule read the bot's
spot at whatever moment it noticed the market had finalized, often a minute or
more after close. Kalshi settles on its index averaged over the last 60s.

2026-11-15 KXBTC-26NOV1506-B65550: a YES wing, official value $65,546.60 inside
[65,500, 65,600), result YES, book bidding $0.98 at close. The bot read spot at
11:01:17, a minute later and outside the band, and booked a $0 loss: -$3.74
instead of +$7.26.

Audit of all 35 paper `expired_settled` rows in trades.csv (2026-07-07..11-15)
against official results: **2 booked the wrong way.** 2026-07-23 B65450 YES x56
was booked a $1.00 win but settled NO (+$56 overstated), and the 11-15 wing
(-$11 understated). Net: paper history overstated by $45; booked -$1,214.50,
official -$1,259.50. The replay was already on official results (fe83aac), so
paper and replay scored settlements differently until this fix.

While the result is unpublished the position waits. After this many seconds
from the first settled sighting it falls back to spot and logs a warning, so an
API outage cannot strand a position forever. 1800s: Kalshi publishes within
minutes, and a short fallback would bring the bug back.

## EXIT_VALIDATE_BOOK

**Added 2026-09-14 at True.** The exit ladder now prices
off resting orders instead of the bulk /markets feed.

Entries were protected against feed lag by
BOUNDARY_NO_VALIDATE_BOOK. Exits were not, and the whole
ladder — the stop trigger, edge_gone, gamma_lock, every
peak and pnl_pct — derives from the bid/ask taken once at
the top of PositionManager.manage().

MEASURED 2026-09-14 on C-26SEP1413-B78850, from the
recorded order payload:

    feed quoted   yes_ask 0.30 -> NO mark 0.70 -> -22.2%
    resting book  best NO bid 0.41 -> yes_ask 0.59 -> -54%

The mark was 29c wrong. The marks stream records an
apparent recovery from -46.7% to -22.2% at 16:56:51 that
never happened: the sell filled at 0.41 seconds later
against 124 contracts that had been resting there
throughout. Every exit decision in that window was made
against a price that did not exist.

A stale mark hurts more at exit than at entry. An entry
error costs a trade that should not have been taken; an
exit error means holding, or dumping, a live position on a
fiction. It also means some of the "gaps" attributed to the
market in this period — the wing's 0.13 -> 0.05, this
position's 0.48 -> 0.70 -> 0.41 — may be the feed catching
up rather than the book moving.

FAIL-SOFT IS THE POINT. book_quote returns (0, 0) for an
empty, one-sided, crossed or unreachable book, and the feed
quote then stands. An exit must never be blocked by
instrumentation. Quotes are cached BOOK_QUOTE_CACHE_SECS,
so this costs one fetch per position per cycle, not one per
read — with MAX_POSITIONS = 4 that is at most 4 extra calls
per 2s cycle. Set False to restore feed-only pricing;
test_exit_book_marks.py pins both paths.

NOT FIXED HERE, and still open: Portfolio.sell() passes no
limit_price_c to _walk_book (portfolio.py:1104) while both
buy paths do, and _walk_book's limit test (`eff >
limit_price_c`) is written for buys — a sell needs `eff <
limit_price_c`. Today that cost nothing because 124
contracts rested at the top level, but on a thin book the
walk has no floor.

## EXIT_COOLDOWN_SECS

2026-07-28: added at 120s after snipe_lock exited B63550 at
$0.27 and the bot re-bought the same ticker 47s later at
$0.34 (+26%), losing $64.02 — a real, single-incident cost.
2026-08-04: cooldown_sweep.py swept this against a genuine
tuning/validation split (40d tune, 19d held out, never seen
during selection) at the $500 paper scale. 0s won clearly on
BOTH windows independently (Sharpe 6.82 vs 6.20 tuning, 7.44
vs 6.05 validation — 15s through 300s were all identical to
each other, meaning any cooldown above 0 was blocking the
exact same handful of re-entries with no added benefit).
The Jul 28 incident is real and still happens sometimes at
0s — the aggregate evidence across ~1,200 trades is that
pressing a signal that's still working outweighs the
occasional worse-price re-chase. STOP_COOLDOWN_SECS (loss
cooldown) is untouched — this only removed the brake on
re-entries the exit itself already proved were profitable.
2026-08-11: REVERTED to 300. Two independent reasons.
(1) That sweep could not test what it appeared to. Backtest
bars are BAR_MINUTES=5 (300s) and fills queue to the NEXT
bar's open, so "0s" means a ~5-MINUTE effective gap, not
zero; 15s-300s all push the signal one further bar (~10 min),
which is exactly why they were byte-identical. The sweep's
real finding is "~5 min beats ~10 min". Live polls every
PRICE_FETCH=2s, so live 0s permits re-entry 150x faster than
the fastest case ever simulated. That regime was untested.
(Re-ran on the corrected RANGE_WIDTH=100 instrument: 0s still
"wins" both windows, and still means ~5 min.)
(2) Real fills say the fast re-chase is the toxic one. FIFO
round trips over all paper history, split by how the PRIOR
trade on that same contract ended:
after a WINNING exit  n=27  WR 44.4%  -24.1% per $ risked
median gap 132s
after a LOSING  exit  n=17  WR 41.2%  +11.8% per $ risked
median gap 419s
Re-entry after a win LOSES; after a loss it gains — and the
only structural difference is that losses already carry
STOP_COOLDOWN_SECS=300 while wins carried none. A winning
exit fires precisely BECAUSE the move is over (scalp_lock,
peak_giveback), so re-entering two minutes later buys the
fade. Observed again live 2026-08-10 B63850: +$1.60 win,
re-entered 51s later, -$6.72.
300 chosen to match the ~5-minute gap the backtest actually
endorses. It is the floor of what has been tested, not a
tuned optimum — the backtest cannot resolve anything shorter,
so revisit as more live re-entry data accrues.

## MIN_EDGE

Entry filters (YES signals)

## DIST_TAIL_DF

None  = lognormal / Gaussian (the historical behaviour)
float = Student-t with this many degrees of freedom, rescaled so the variance
still equals the vol input (t variance is df/(df-2), so the scale is
divided by sqrt(df/(df-2))). Must be > 2 or the variance is infinite.
2026-08-20. The Gaussian was measured MISCALIBRATED on 9,110 settlement-
resolved contract-observations across 87 expiries: it understated P(YES) in
EVERY bucket, and at both ends at once —
model says P(YES)   n      model   market   ACTUAL   error
0-5%              303       3.9%     9.1%    14.5%  -10.6%
10-20%          3,534      14.7%    18.1%    19.5%   -4.8%
35-55%            447      41.3%    58.1%    59.5%  -18.2%
55%+               72      66.6%    86.0%    90.3%  -23.6%
Under-predicting the PEAK and the TAIL simultaneously is not a sigma error —
no sigma fixes both. Raising vol degraded Brier monotonically (0.1726 ->
0.1921 at x2.5); lowering it bottomed at 0.1712. That signature is
leptokurtosis: BTC drifts in a tight range over an hour and occasionally
jumps hard, which a Gaussian denies in both directions.
Tune/validate, split BY EXPIRY so none straddles the boundary (TUNE 13,329
obs / 43 expiries, VALID 23,030 / 44):
df        TUNE Brier   VALID Brier   VALID log-loss
normal        0.2031        0.1525           0.4868
2.5           0.1810        0.1503           0.4763
3.0           0.1850        0.1493           0.4735
8             0.1978        0.1513           0.4815
20            0.2011        0.1521           0.4848
EVERY df beat the Gaussian on BOTH windows. Market mid scores 0.1506 on
VALID, so this takes the model from clearly-worse to level with the price.
WHY 3.0 AND NOT TUNE'S ARGMIN OF 2.5: 2.5 was the bottom edge of the grid,
and t-variance df/(df-2) diverges as df->2, so the search was walking toward
a singularity. Since every value in the range wins both windows, the choice
within it is not critical, and 3.0 sits clear of the boundary. This is a
deliberate deviation from strict tune-selection, made for numerical
stability, NOT because 3.0 scored better on VALID.
WHAT THIS DOES NOT DO: it does not create edge. Level-with-the-market means
zero alpha, and the bot still pays ~2.70% round-trip spread. Its value is
that signals fire on `yes_bid / true_prob`, which was largest exactly where
true_prob was most understated — the signal was detecting its own bias. A
calibrated prior stops manufacturing those trades.

## KALSHI_TAKER_FEE_RATE

Reinstated 2026-08-22. Fee accounting was deleted along with the mistaken
60/40 entry-price cap on 08-18 because the two had been written together.
The cap was wrong; the fee arithmetic was not, and removing it meant every
backtest, replay and paper P&L since has overstated results.
fee = ceil(rate * multiplier * count * price * (1 - price)) per order,
rounded UP to the cent. Measured on the 39 settlement-resolved NO entries at
a realistic 14-lot size: median 1.83% of capital deployed, p90 2.76%. At 1
lot the ceil dominates and it is 2.70% median — small orders are
disproportionately expensive.
Settlement is FREE, so a held contract pays once on entry; anything exited
early pays again on the way out. Blended drag at ~35% early exits is ~2.45%.
For scale: the best stop setting measured -4.1% ROC before fees, -6.6% after.

## BAYES_MARKET_WEIGHT_BASE

Market-price probability update. DistModel.true_prob remains the raw GBM
prior; live entry/position code may blend it with the current top-of-book
quote as evidence. Keep this conservative until real_price_edge_test.py proves
the posterior improves out-of-sample EV ranking.

## MIN_HOURS

6 min — keeps entries clear of the TIME_EXIT_MINS kill zone
2026-07-06: was a flat ENTRY_PRICE_IMPROVE_CENTS=4 cross on every entry regardless
of price, sourced from the ladder's up-to-LADDER_CACHE_SECONDS-old snapshot. On a
cheap contract (e.g. ask=$0.13) that flat 4c cross alone produced an instant ~-35%
mark-to-bid loss on fill, tripping STOP_LOSS_PCT with zero real BTC movement.
Replaced with a fresh single-ticker quote fetch immediately before order
submission (Portfolio._fresh_quote) and a limit set to that live best ask
directly — no artificial cross needed since the quote is no longer stale.

## MIN_RANGE_BOUNDARY_BUFFER

skip RANGE entries within $40 of either boundary (ITM or
OTM side), all regimes. Old logic only guarded the OTM side
(dist < -20) — near-money ITM entries like dist +1..+38 with
no directional confirmation were let through and flipped OTM
by expiry on ordinary spot drift (observed: B61650 losers,
2026-07-01/02 overnight session). Widened to 40 and applied
both-sides/all-regimes on 2026-07-06, which fixed the whipsaw
but cut entry frequency ~4x vs the Sharpe-5.66 baseline
(601 trades/wk -> 143/wk). Narrowed back to 20 same day,
but 2026-07-09 head-to-head backtest (identical code,
buffer-only diff) showed 20 nearly quintuples max drawdown
(-3.5% -> -16.0%) and drags Sharpe/profit-factor/win-rate
down vs 40 — reverted to 40, trading entry frequency for
materially better risk-adjusted return. Matches the old gate's
magnitude while keeping the
both-sides/all-regimes fix that closed the whipsaw hole.

## GAMMA_LOCK_MIN_PROFIT

Exit thresholds — unified tiered ladder
TIER 0.5: Gamma-aware convexity lock — closes the asymmetry where YES positions
had no "sell when overpriced" check (the NO side already has one via NO_EDGE_GONE_RATIO).
Fires when profitable + true_prob is reversing (2-tick fade) + gamma is high, i.e. we're
in the near-strike/near-expiry zone where the model's edge can flip faster than the fixed
P&L tiers below would catch. GAMMA_HIGH_THRESHOLD is an initial estimate, not backtested —
tune it from the "gam=" values printed in the live position ticker once you've watched a
session or two.

## GAMMA_HIGH_THRESHOLD

Calibrated from live overnight gam= prints (2026-07-01):
deep-OTM/quiet positions showed |gam| ~1,000-30,000,
near-strike/high-true_prob positions ~60,000-150,000+.
50.0 was non-selective (fired on nearly every tick).

## GAMMA_LOCK_MIN_BID

price — observed live fires at bid $0.17-$0.37 on cheap
entries cut real winners short before they reached meaningful
value (2026-07-01/02 overnight session).

## PEAK_GIVEBACK_MIN_PEAK

TIER 0.75: Peak giveback — `peak` was tracked per-position but never used to
gate an exit. A trade that ran to +140% and fully round-tripped back to
breakeven/loss had zero protection unless it happened to cross gamma_lock or
one of the fixed pnl tiers below. This generalizes the snipe-reversal-lock
idea (TIER 3.75) to ordinary trades: once a real gain has formed, give back
only so much of it before locking. Independent of gamma/convexity, so it
catches reversals gamma_lock's high-convexity gate would miss.

## PEAK_GIVEBACK_FRACTION

(i.e. give back only 25% of the peak). Was 0.50 — a live
trade with peak +85% pnl round-tripped to +41% before this
tier fired, giving back ~52% of the peak. 60-day $5K
backtest showed 0.75 improves Sharpe 6.47 -> 7.57, return
+2621% -> +3262%, and max DD -9.2% -> -8.0% vs 0.50 — the
tighter setting also lets more winners survive to reach
momentum_locked (+32% more trades in that tier), so both
profit tiers work together better.

## PEAK_GIVEBACK_MIN_BID

same rationale as GAMMA_LOCK_MIN_BID — don't lock trivial cents

## PEAK_GIVEBACK_MIN_BID_MULT

A FIXED 20c floor demands a different amount of profit
depending on entry price — +150% for an 8c entry, 0% for
a 20c one — so the cheapest positions, which need the
giveback protection most, effectively had none.
Worse, it can be STRUCTURALLY unreachable: peak_giveback
triggers at entry*(1+peak_pnl*PEAK_GIVEBACK_FRACTION), and
when that price is below the floor the tier can never fire
at ANY price path. Live 2026-08-10 B64150: entry $0.13,
peak $0.21 (+61.5%), trigger $0.19 < $0.20 floor -> exit
window [0.20, 0.19] was empty, and it rode +61.5% to a
total loss (-$7.28). Four such cases observed live; the
corrected-instrument backtest shows 36 of 193 positions
(19%) structurally blocked this way in a 40d window.
min() form, not a pure multiple: a bare 1.3x floor would
be STRICTER than $0.20 for entries above ~15c and would
remove protection those positions already have.
2026-08-10 counterfactual (snipe_giveback_floor_
counterfactual.py, replays real tick paths so nothing
compounds): every candidate beat the status quo on BOTH
windows — unlike earlier sweeps where the sign flipped.
min($0.20,1.20x)  tuning +68.52  validation +14.30
min($0.20,1.30x)  tuning +39.80  validation +17.01
1.30 chosen: it wins the HELD-OUT window, and the two
leaders are within noise on the tuning one.

## SNIPE_PEAK_GIVEBACK_MIN_BID

snipe-specific floor for the same tier — kept equal to
PEAK_GIVEBACK_MIN_BID for now (no-op default). 2026-08-04:
a real snipe (entry $0.13) ran to peak +42% then +46% (bid
$0.17-$0.185) and lost it all — peak_giveback never engaged
because it never crossed $0.20. Snipes enter at 10-25c
(SNIPE_MIN/MAX_ENTRY_PRICE) — a shared $0.20 floor sits
INSIDE that range, so a real percentage-sized run can still
never clear the absolute-cents gate meant to protect it.
Split out so a lower snipe-specific value can be tested
(peak_giveback_bid_sweep.py) without touching the general
entries this floor was calibrated for.
2026-08-05: swept [0.02,0.05,0.08,0.10,0.15,0.20] with a
40d-tune/19d-validate split. Tuning picked $0.10 (Sharpe
6.78); validation picked $0.15 (5.90) and ranked $0.10 WORST
of the four re-checked candidates (5.24) — did not
generalize. Different winner per window = fails the same bar
that validated EXIT_COOLDOWN_SECS -> 0. Left at $0.20 (no-op)
pending more data; re-run the sweep periodically.

## PEAK_GIVEBACK_HARD_LOSS_PCT

TIER 0.75b: once a position has cleared MIN_PEAK, exit
even if bid is below the min-bid floor above, once pnl_pct
has cratered past this threshold. 2026-08-05: exit_coverage_
analysis.py on a 59d/$500 backtest found time_exit_OTM trades
averaged peak +105.5% -> exit -94.9% (200pp giveback, $2,848
total) — fast single-bar crashes fell straight through the
bid floor, skipping the whole window peak_giveback needs to
act, and no other tier is peak-aware. 1.50 is a true no-op
(pnl_pct floors at -100% at bid=0).
2026-08-05: swept [0.30,0.50,0.65,0.80] with the standard
40d-tune/19d-validate split. No-op (1.50) won tuning outright
(Sharpe 6.60 vs 5.89-6.31 for every real threshold — adding
this exit made the tuning window worse, not better); 0.50 won
validation (5.68 vs 5.46) — different winner per window, fails
the bar. Left at 1.50 (no-op): the anecdotal giveback was real,
but exiting early into it cuts more recoveries than it saves,
consistent with STOP_UNCOVERED_PCT's own non-monotonic-price
rationale below.

## SCALP_LOCK_MIN_BID

TIER 1 gate: same rationale — pnl% alone let tiny-entry
positions lock at trivial absolute prices.

## TIME_EXIT_MINS

TIER 5: OTM with < 3 min left — let late-window mispricing play out

## TIME_EXIT_NEAR_DIST

TIER 5 override: skip the force-exit above if still within this
many points of the strike boundary — a near-boundary OTM position
can flip ITM by the buzzer, so only force-exit while still far OTM.
2026-07-07: added after a snipe was force-closed for a modest gain
at TIME_EXIT_MINS while sitting close to the boundary.

## STOP_LOSS_PCT

TIER 6: base stop. 2026-07-06: tightened from 0.60 (which had
itself been widened from 0.40 on 2026-07-01 "to allow late
recoveries") — cut losers quickly, let winners ride via the
profit-lock tiers above instead of hoping for a comeback.

## STOP_UNCOVERED_PCT

2026-07-03 the user judged that a tight stop near expiry is
wrong by design: binary prices don't move monotonically into
settlement, so a 35% stop there cuts winners on ordinary
wobble as often as it saves losers. That reasoning holds for
a position riding INTO expiry — but MIN_HOURS (6 min) lets
positions be OPENED inside the gate, and those never had any
floor at all. 2026-07-28: the 4 entries with stop coverage
netted +$53.53, the 2 without netted -$143.53, riding to -77%
and -92%. This is a catastrophe floor, not a stop — at -65% it
cannot cut a winner, only a position already most of the way
to a total loss. Same number the user chose for
BOUNDARY_RISK_HARD_STOP, for the same reason.

## CUT_NEVER_GREEN_MINS

The premise looked strong: 58 of 313 backtest
trades never traded above entry and lost
-$324.47, only 7 recovering. But "never green
YET" at 5 minutes is a completely different
population from "never green EVER", and the
difference is the whole trade.
Measured by shadow instrumentation (green_by_N,
which records status at each age without acting
on it), of positions still red at 5 minutes:
67% went green later
39% ended winners
net P&L +$251.59, not negative
Their winners average +$16.20 against losers at
-$4.32 — a 3.75:1 payoff living entirely inside
the cohort this rule would have killed. That is
structural, not a fluke: a cheap OTM binary is
SUPPOSED to sit underwater while spot works
toward the strike. Being red early is the normal
state of the eventual winner.
never_green_sweep.py confirms: every value on
0/5/10/15/20/30 loses to OFF on BOTH windows,
monotonically worse the tighter the cut
(tuning +88.9% -> +69.7% at 5 min).

## REENTRY_SIZE_DECAY

0 = disabled. If > 0, any entry on a ticker
already traded this expiry is capped at
DECAY x the dollars deployed on the previous
entry in that same ticker. 1.0 = "never bigger
than last time", 0.5 = each attempt half the
last.
WHY: Kelly sizes UP as a contract collapses.
f* = (true_prob - ask)/(1 - ask), so with the
MODEL UNCHANGED at true_prob=0.20, an ask
falling 0.21 -> 0.09 takes f* from 0 to 0.121
while each dollar also buys 2.3x more
contracts. The model does not have to be wrong
for size to explode — it only has to stay the
same while the market disagrees harder.
Observed live, B63625 on 2026-08-13:
16:10  19 @ $0.21 ($3.99)  -> stop  -$1.90
16:16  33 @ $0.15 ($4.95)  -> stop  -$2.31
16:29 138 @ $0.09 ($12.42) -> stop  -$6.90
7x the contracts on the third attempt, and the
single worst loss of the session. STOP_COOLDOWN
did not stop it: the re-entries landed at 5:01
and 5:02 after each stop, just past the 300s
timer. The cooldown is a timer with no memory —
it never learns that this contract already beat
us. This is the memory.
TESTED, AND NOT ENABLED. The mechanism above
is real, but neither test supports acting:
* Backtest VALIDATION window: 28 trades, 28
distinct tickers — ZERO re-entries. The cap
cannot bind, so all values return
byte-identical results. The window carries
no information about this parameter.
* Backtest TUNING window: only 14 re-entries
in 213 trades. DECAY=0.75 gives return
+88.9% -> +76.4%, maxDD -12.2% -> -11.1%,
Sharpe 6.39 -> 6.48. Underpowered either
way.
* Live-book counterfactual (same fills, fewer
contracts) is the decisive one and it says
NO: return on deployed capital goes -12.3%
(off) -> -17.4% (0.75/0.5). The re-entries
were better per dollar than the first
entries, matching the by-attempt split
where attempt 3+ averages +$21.11 (n=17).
The backtest structurally UNDER-REPRESENTS
re-entry — 5-min bars leave far less room to
re-enter inside a contract's life than 2s live
ticks, which is why live shows 53 re-entries
against the backtest's 14. Treat any future
re-entry rule as untestable on bars.

## STOP_MIN_HOURS

Below this, TIME_EXIT_MINS handles OTM exits and
expiry_settle captures ITM wins — don't stop binary
options in their last bars when the binary payoff
hasn't resolved yet.

## SNIPE_STOP_PCT

above entirely (gated `not is_snipe`) — a fixed % stop
defeats their whole 1000%+-payout thesis. But that leaves
a snipe that never builds a peak with NO floor at all.
2026-08-05: exit_coverage_analysis.py on a 59d/$500
backtest found 179 of 196 losing snipe exits averaged
-94.7% pnl_pct (vs -45.7% for non-snipe stopped/
boundary_risk losses) — 99% of all snipe-loss dollars,
spread across entry times (not just the near-expiry
window).
Swept [0.50,0.65,0.80,0.95] vs the no-op (1.50) with the
standard 40d-tune/19d-validate split: no-op won tuning
outright (Sharpe 6.60 vs 5.84-6.14) but 0.50 won validation
(5.66 vs 5.46) — different winner per window, so initially
left at 1.50 pending more evidence. 2026-08-06: real
paper+live history (FIFO-matched across 61 closed snipe
lots, 5 weeks) settled the disagreement — snipes are net
-$653.41 despite a 57.4% win rate, because expired_settled +
time_exit_OTM (both unprotected) total -$1,712.53, more than
snipe_lock's +$938.08 in wins recovers. That's real fills,
not a model; turned the floor on at 0.50, the validated
out-of-sample winner.

## BOUNDARY_RISK_DIST

TIER 5.25: Boundary risk — ITM but marginal + underwater + near expiry.
TIME_EXIT_MINS (TIER 5) only protects positions once already OTM; a marginal ITM
position carries the same flip risk right up until it crosses. Momentum-gated
(2-tick true_prob fade, same signal as gamma_lock) so ordinary chop doesn't
trigger it — gives the position room to be volatile — but exits once the move
is actually working against it. Hard floor below fires unconditionally as a
backstop even without momentum confirmation.

## BOUNDARY_RISK_MINS

window before expiry this tier is active — wider
than TIME_EXIT_MINS so it can act before the flip

## SNIPE_MIN_ENTRY_PRICE

2026-07-07: floor added — trade log showed 1-9c snipes were
── SNIPE MODE — deep-OTM cheap lottery tickets aimed at asymmetric 1000%+ payouts ──
find_best()'s ranking picks the largest raw probability-point edge, which structurally
favors near-money contracts (both true_prob and ask are larger there). A 3¢ contract
with true_prob=8% has only 5pts of raw edge and never wins that ranking even though its
ROI (true_prob/ask) is 167%. find_snipe() is a separate ROI-ranked scan so these aren't
starved out by the main signal.
a coin flip (2 of 3 resolved outcomes settled for a total
loss of stake), and none had ever reached the 75c
near_settlement tier. Raising the floor screens out the
deepest-OTM tickets where the ask is cheap because Kalshi's
own model already prices them near-zero, not because of lag.

## SNIPE_TRADE_PCT

sized down vs MAX_TRADE_PCT — tail-probability estimates
are noisier, so size the bet down rather than Kelly-size
off an uncertain edge. 2026-07-16: cut 0.02 → 0.01 after
a single 516-contract paper snipe lost $117 (~1.2% of
$10K account) — one bad snipe was wiping out weeks of
small wins. 1% caps single-snipe max loss to ~$100
while backtest still shows the tier remains net-positive.

## SNIPE_PROFIT_LOCK_PEAK

TIER 3.75 — snipe reversal lock. Fires when a snipe that has already run gives
back into a 2-tick true_prob fade (same signal as gamma_lock), NOT a fixed price
cap: a snipe still climbing without a reversal is untouched.
PEAK raised 0.50 -> 1.50 on 2026-08-04, resolving the design question the
previous comment here deliberately left open. Evidence: a 2026-08-04 paper
session saw this tier fire twice at peak 50.0%/54.6%, exiting at +50%/+37%
pnl — essentially at first wobble past the old 50% gate. Snipes enter at
10-13c targeting settlement near $1.00 (a 700-900% gain); locking a third
to half of that is capturing a sliver of the position's designed upside, and
reacting to any 2-tick fade the moment peak crosses 50% behaves like
gamma_lock (fast, convexity-driven) rather than a patient lock that only
protects against a genuine reversal after a genuine run. 1.50 restores the
ORIGINAL documented intent (the dead SNIPE_PROFIT_LOCK_PCT this tier's
thresholds were hardcoded around before being wired to config on Jul 28) —
a snipe must have actually run before this tier can even become eligible.

## SNIPE_PROFIT_LOCK_MIN_BID

absolute price floor — same rationale as GAMMA_LOCK_MIN_BID

## NO_OVERPRICING_MIN

MISPRICE_NO entry filters
Threshold sweep (Jul 22): synthetic backtest can't discriminate thresholds — SMA/EWMA spread
always exceeds 1.40, so all values fire identical trades. Starting at 1.18 for paper to let
real Kalshi pricing tell us where the edge actually lives.

## NO_PROFIT_CAPTURE

MISPRICE_NO exit thresholds
Backtest (Jul 22): no_stop at -30% was the dominant drag (-$90k on 188 stops vs +$60k wins).
Tightened to -20% to cut reversals sooner — BTC spiking into the range rarely recovers.

## NO_STOP_CONFIRM_SECS

**Added 2026-09-03 at 90s.** The NO stop arms on the tick
that trips it and fires 90 seconds later, instead of
selling immediately.

exit_counterfactual.py followed all 34 live misprice_failed
exits forward through the recorded ladder — same contract,
same entry, same size, only the exit moved:

    realized at the stop     -0.3572 / contract
    same position at +1m     -0.1626
    same position at +2m     -0.1524
    same position at +5m     -0.1626
    same position at +20m    -0.1624
    held to settlement       -0.3535

Holding two minutes past the stop was worth +0.2049 a
contract, 95% CI [+0.1714, +0.2355], day-clustered.
34 of 34 trades improved — universal, not a few large
recoveries.

WHAT THIS IS NOT. Settlement (-0.3535) is as bad as the
stop, so these trades genuinely fail and the exit decision
is correct. Only the PRICE is wrong. A threshold stop fires
at the moment of maximum adverse excursion by construction,
so on a book that mean-reverts almost any later price is
better. Observed 2026-09-03 on B77650: -36.1% -> -8.4% ->
-41.0% in 145 seconds, sold at the bottom of the swing.

WHY IT FIRES UNCONDITIONALLY at the deadline rather than
re-checking. Cancelling on recovery re-exposes the position
to the same spike a minute later, which is the exact path
B77650 took. The +2m figure above already averages the
trades that recovered with those that did not.

SCOPE IS DELIBERATELY NARROW — the NO stop only. The same
measurement on stop_35% (YES side) reads +0.0518 at
settlement but only 2 of 17 trades improved: a mean carried
by two outliers over a negative median. A delay there would
lose money.

The catastrophe floor (MIN_HOLD_CATASTROPHE) is checked
BEFORE arming and is never delayed, so the confirmation
window can never sit on a collapsing position. Set to 0 to
restore the immediate stop; test_stop_confirm.py pins both
paths.

## NO_STOP

**0.40 as of 2026-08-28.** Reverted from 0.30; both halves of `3fb56d5` went
back.

REVERSED BY `3b8459a`, for the same reason as NO_EDGE_GONE_MIN_GAIN: the sweep
below resolved settlement from a stream that stopped recording ~307s before
every close, so every win rate it rests on is overstated.

The economic argument does not survive either, and the arithmetic was never the
problem — the framing was. "A 40% stop realises 1.7x the premium, so one loss
erases 1.7 winners" counts what a stop-out costs and ignores what stopping costs
in the positions that recover. Across 14 real stop-outs the stop turned -$23.81
into -$57.20, destroying $33.39. About half of stopped positions come back: the
stop is not predictive, only early. test_no_exits.py no longer asserts the 1.7x
bound and records why.

So 0.40 is a tripwire, not a tuned level, and it is deliberately not a tight one
near expiry — inside the entry gate only the MIN_HOLD_CATASTROPHE floor (0.65)
applies, by design.

--- RETRACTED 2026-08-26 SWEEP BELOW, KEPT FOR THE RECORD ---

A stop must be read against the payoff it is protecting. This strategy risks
~$0.81 to win ~$0.19, so a stop at X% of cost realises a loss of 0.81X against
a maximum gain of 0.19:

    stop 40%  ->  $0.32 lost  =  1.7x the entire premium  ->  erases 1.7 winners
    stop 30%  ->  $0.24 lost  =  1.3x the premium         ->  erases 1.3 winners

A stop that costs several times the max gain is structurally wrong for premium
selling, and 40% was doing exactly that.

Swept over 41 settlement-resolved armings across 33 expiries, 2026-08-18 to
08-25, edge_gone disabled, fees charged, expiry-clustered bootstrap:

    stop |  WR      ROC     PF    total          95% CI   P>0 |   TUNE    VALID
     15% | 59%    +0.8%   1.13    +4.55   [-5.2%, +6.4%]  60% |  +2.4%    -0.4%
     20% | 66%    -0.1%   1.09    +3.87   [-8.4%, +7.0%]  51% |  +4.6%    -3.4%
     25% | 73%    +2.1%   1.34   +12.64   [-6.6%, +9.5%]  71% |  +5.9%    -0.5%
     30% | 76%    +3.7%   1.44   +16.28  [-5.9%, +12.4%]  79% |  +5.9%    +2.1%
     35% | 76%    -0.7%   1.03    +1.51  [-12.6%, +10.1%] 47% |  +0.9%    -1.8%
     40% | 76%    -2.2%   0.94    -3.36   [-15.4%, +9.2%] 37% |  -2.6%    -2.0%
     50% | 78%    -4.6%   0.81   -12.78   [-18.4%, +8.4%] 26% |  -5.6%    -3.9%
    none | 78%    -5.4%   0.78   -15.35   [-19.4%, +7.9%] 23% |  -6.5%    -4.6%

30% is the only level positive on BOTH halves of an expiry-clustered split.

WHAT TO TRUST HERE, AND WHAT NOT TO. The direction is well supported: decay
from 30% upward is monotonic (+3.7 -> -0.7 -> -2.2 -> -4.6 -> -5.4) and the
economics above predict it independently. The exact value is not: n=41, the
95% CI on +3.7% is [-5.9%, +12.4%] and includes zero, P(ROC>0) is 79% rather
than 95%, and roughly 24 configurations were swept the same day across dip
levels, exit variants and stop levels — enough tests that one surviving a
split is unsurprising by chance. Treat 0.30 as "40% was too loose", not as an
optimum. Re-measure before tightening further.

Supersedes the Jul 22 sweep (z2.5 / stop 0.40, "best overall return 1407%"),
which was run on the 250-wide RANGE band that does not trade — see
BACKTEST_INTEGRITY.md section 4 and QUANT_STANDARDS_AUDIT.md section 1d.

## MAKER_EXIT_FLOOR_GAIN

**0.0 — the 72-day re-test (2026-11-06) rejects both 0.10 and 0.15.** The paper
trial at 0.15 ran 2026-10-16..10-21 and ended at go-live.

| Floor | Net (08-12..10-23, official settlement, $500) | Δ vs 0.0 | Paired p | Sign test | `time_forced_no` | Maker exits | Near-expiry fallback books |
|---|---|---|---|---|---|---|---|
| 0.0  | **+$26.55** | — | — | — | 46 (−$69.08) | 138 (avg +$0.78) | 266 |
| 0.10 | +$19.41 | −$7.14, CI [−$46, +$24] | 0.74 | 33/48 better, p=0.013 | 57 (−$85.12) | 116 (avg +$1.12) | 325 |
| 0.15 | +$15.97 | −$10.58, CI [−$59, +$31] | 0.67 | 34/55 better, p=0.10 | 65 (−$85.87) | 91 (avg +$1.43) | 768 |

The shape is the one the trial was watching for: the floor wins a little on most
days (sign test) and loses more on the few days the NO never reaches the higher
rest — those fall through to `time_forced_no`, and holding longer adds stops
(`misprice_failed` 17 → 20 → 23). The extra 18 days flipped 0.15 from +$8.34
(54 days) to −$10.58, so the earlier result was window luck. Fallback-book use
rises with the floor, which flatters the treated arms, so the true gap is if
anything wider.

Rest profit exits no lower than
`entry × (1 + x)`; 0.0 keeps the historical behaviour of resting one tick inside
the standing bid.

**The problem.** `edge_gone` fires on `no_pnl_pct > 0`, and a NO decaying toward
$1.00 crosses that within a tick or two, so realized exits run +2-4% — live
round trips of +$0.26, +$0.27, +$0.39 on a ~$9.75 position. The standing user
thesis is that a NO bought at $0.75 should ride toward $0.95-0.99.

**Why this is a different lever from NO_EDGE_GONE_MIN_GAIN.** That knob moves
the TRIGGER — it makes the tier wait — and measured ~10x worse at 0.20/0.25
(see below). The mechanism of that failure is the point: while the tier is
suppressed **no order is resting at all**, so the position falls through to
`time_forced_no` and CROSSES a thin buzzer book, paying the taker fee the maker
exit exists to avoid. Maker share collapsed 52% → 6%.

This moves the PRICE instead. The trigger stays where it is, so an order is on
the book the whole way up and convergence toward $1.00 fills it for free on a
favourable tick, while the stop and catastrophe tiers stay live underneath if
the move reverses.

Capped at $0.99, not skipped: `0.84 × 1.20 = 1.008`, and the `0.0 < rest_px <
1.0` guard would reject that and silently fall through to crossing — losing the
free exit on exactly the high-cost entries that most need it.

**Indicative first reading**, 08-20..08-23 only (4 day-clusters against a
MIN_CLUSTERS=30 bar — establishes nothing, recorded because it is the first
evidence this lever behaves differently from the trigger version):

                        floor 0.0    floor 0.15
    net                   -$6.43        -$3.97
    median per trip       +$0.115       +$1.250
    edge_gone avg/trade   +$0.55        +$1.40
    edge_gone total      +$13.72       +$19.54
    maker share              78%           47%
    time_forced_no    5 / -$10.73   10 / -$15.32
    win rate               78.1%         60.0%

The predicted cost is real and visible — maker share halves, the buzzer doubles
— but total maker profit RISES on 11 fewer maker exits. That is the opposite
signature from the trigger version, where gross fell too.

Do not ship on this. 4 clusters, and `time_forced_no` getting worse is the
failure mode that killed the previous two attempts at this thesis
(NO_EDGE_GONE_MIN_GAIN below, and `#no_target_price`). Needs the full 60-day
run, a `paired_delta.py` comparison, the median-day shape test, and a
max-statistic permutation p across every floor scanned.

**Full paired run, 2026-10-15** — 08-12..10-14, 54 day-clusters, both arms
pinned to the same `--end` (`.replay_out/paired_f0{00,15}.*`):

                        floor 0.0    floor 0.15
    net                  +$20.22       +$28.80
    gross                +$58.97       +$69.87
    taker fees           -$38.75       -$41.07
    win rate               78.0%         69.8%
    maker share              54%           36%
    edge_gone maker  132 / +$99.33   87 / +$122.02  (avg +$0.75 → +$1.40)
    expired_settled   46 / +$58.78   64 / +$76.88
    time_forced_no    42 / -$60.71   59 / -$70.64
    misprice_failed   15 / -$41.52   21 / -$60.77
    book staleness p90     10.1s         63.0s
    near-expiry fallback     260           759

    paired delta  +$8.58   95% CI [-$33.01, +$42.84]   two-sided p=0.62
    sign test     31/49 days better, two-sided p=0.085

**Not significant; stays 0.0.** The per-exit mechanism replicates at 60 days
(maker exits nearly double their average, fewer of them, more ride to
settlement), and so does the known cost (maker share 54% → 36%, below the ~65%
live break-even; `time_forced_no` and `misprice_failed` both grow). Net, the
two wash inside the noise.

Fidelity caveat on the treated arm: holding longer pushes it into the
near-expiry window, where the replay serves fallback books — fallback use
triples and p90 book staleness goes 10s → 63s. Part of its extra
`expired_settled` / maker profit is priced off staler books than the baseline,
so the +$8.58 is if anything optimistic. Only one floor was run at full length,
so no max-statistic correction applies; 0.25 was abandoned mid-run, behind
baseline at 09-01. Re-test at 80+ days alongside `#no_target_price`, which is
the same thesis.

Settled by the spot rule, which flatters holding into the close (see
`#time_forced_no_hours`, 2026-10-15 block). The treated arm held more
positions to expiry, so this result is also biased toward the floor; re-run
on official settlement before quoting it.

**Re-run on official settlement, 2026-10-16** (`.replay_out/off_f015.*` vs
`off_base.*`): baseline +$32.44, floor 0.15 +$40.78, delta **+$8.34**, 95% CI
[-$32.94, +$42.45], two-sided p=0.63; sign test **32/48, p=0.029**. Settlement
barely moved it: the spot rule disagreed on only 1 of 64 settled positions.

Unlike every hold-longer variant, the shape is broad, not three lucky days:
median day +$0.655, 10%-trimmed +$0.506, best three days +$9.79 against
-$1.45 for the rest. Risk does not rise either: daily SD 3.90 → 4.12, worst
5-day run -$16.15 → -$13.54. Still 0.0. The day-bootstrap spans zero, and
the sign test is uncorrected for the other treatments run the same session
(hold, hold+stop, the maker-entry grid). Of the "ride toward $1" variants it is
the strongest candidate so far.

## NO_EDGE_GONE_MIN_GAIN

**0.0 as of 2026-08-28** (0.15 for the two days between). `edge_gone` fires on
any positive pnl — the historical behaviour.

REVERSED BY `3b8459a`. Everything below the line was measured against settlement
labels the recorder could not actually see. Until that commit the `universe`
stream went dark a median of 307s before each close — zero contracts were ever
observed within 60s of expiry — so "held to settlement" was resolved from spot
at roughly T-5min. That overstated NO win rates, which made holding look better
than it is, which is the entire case for gating this tier.

Re-measured against true fills from the `quotes` stream — the only source
continuous through expiry — the sign flips:

    biased labels     edge_gone COSTS  -$11.57  over 41 armings
    true settlement   edge_gone SAVES  +$52.01  over 43 real exits

The tier is not leaking; it is the profitable half of the ladder. Gating it cost
$52. Keep 0.0, and re-derive from `quotes`, never from `universe`, before
touching it again — see test_expiring_window.py.

Corroborated live 2026-08-31 on KXBTC-26AUG3109-B77950: bought $0.77 with the
ask ~1.5x the model, sold 2m39s later at $0.90, +$1.56 (+16.9%). Note what it
did NOT do — with the model at 5.1% against a $0.93 NO bid the ratio was 1.38,
above NO_EDGE_GONE_RATIO, so it held. It fired eight seconds later when spot
rallied back toward the band edge and the model repriced UP to meet the market.
The tier sells convergence, not profit, and it reads a `true_prob` recomputed
every 2s scan (positions.py:250-253, 282).

--- RETRACTED 2026-08-25 STUDY BELOW, KEPT FOR THE RECORD ---

`edge_gone` sells when the overpricing ratio collapses AND the position is up.
The second condition was near-vacuous: a NO position decays toward $1.00, so
almost every eventual winner crosses "up" early. It fired on 27 of 41 armings.

Measured 2026-08-25, settlement-resolved, fees both sides:

    those 27 exits    ->  +$7.64
    holding the same  ->  +$19.21
    tier cost         ->  -$11.57  (about $0.43/trade)

Only ~$1 of that is the exit fee. Settlement is FREE and an early exit is not,
but the bulk is forfeited convergence: selling at 0.95 gives back the last five
cents of a premium whose risk had already been carried.

Whole-ladder effect, same 41 armings:

    edge_gone ON,  40% stop  ->  -3.8% ROC, PF 0.59, -$14.22
    edge_gone OFF, 30% stop  ->  +3.7% ROC, PF 1.44, +$16.28

0.15 keeps the thesis-exit available for cases where the edge genuinely
collapsed while leaving ordinary convergence alone. Note that 0.15 measured
better than 0.0 (-3.8%) or 0.30 (-2.4%) in the same sweep, and a non-monotonic
interior optimum on n=41 is a noise signature — the defensible claim is "> 0",
not "0.15 exactly".

The 40% stop was measured as GOOD in the same run (+$6.19 vs holding). Only
edge_gone leaks. Do not disable both.

## MIN_HOLD_SECS

0 = off (the historical behaviour: a position could be opened and closed on
consecutive 2s scans).
2026-08-21. A BOUNDARY_NO position was bought at $0.650 and sold 2 SECONDS
later at $0.520 for -$1.82, reason `edge_gone` — a rule that can only fire
when the position is UP. Nothing about the world changed in two seconds; only
the quote did. The bot paid the ~2.70% round-trip spread twice for nothing.
Live book, 286 round trips, by hold time:
< 10s     n=  7   total -$179.63   win rate   0%
10-60s    n= 20   total  -$27.49   win rate  45%
1-5m      n=117   total +$366.70   win rate  54%   <- only + band
5-30m     n=124   total -$952.68   win rate  52%
30m+      n= 18   total -$304.08   win rate  28%
Sub-10-second round trips are 0 for 7. (Era-contaminated — spans the
RANGE_WIDTH bug and the YES/snipe lanes — so read the direction, not the $.)
60s is where an adverse move STOPS being noise. Settlement-resolved, 39 NO
episodes, P(NO settles our way) conditioned on having dipped >2% by time t:
at  10s   dipped 76%  vs  not-dipped 59%   gap +17pp  (WRONG way)
at  30s          65%              68%           -3pp
at  60s          52%              83%          -31pp
at 300s          50%              84%          -34pp
Before ~60s a dip mildly predicts WINNING; after it, losing. Every exit
inside the first minute is therefore triggered by noise. Corroborating: all
26 winners went green at some point, median time-to-first-green 59s (p25 0s,
p75 353s) — exiting sub-minute cuts winners before they turn.
Exempt from the hold, deliberately: expiry-forced exits (never hold into
settlement) and a catastrophe floor, matching the existing design note that
only a -65% floor covers positions opened inside the expiry gate. Of the 7
episodes that reached -40%, only 1 settled our way, so the STOP is doing real
work — it is the FAST exits that are not.
Scope: wired into the NO exit ladder only, which is the lane that trades.
The YES ladder has the same defect and the same symptom on record
(positions.py: "live 2026-07-23 four stops in 15 min, all peak_pnl=0, one at
12s hold") but is disabled, so it is left alone rather than changed blind.

## CONFIRM_EXIT_DEPTH

False = the historical behaviour (decide on top-of-book, fill on depth).
The exit ladder decides using `1 - yes_ask`, a top-of-book quote carrying NO
quantity, while Portfolio.sell() fills by walking the resting ladder for the
whole position. Those are different prices, and on a thin book they are very
different. 2026-08-21: `edge_gone` — a rule that can only fire when the
position is UP — booked -$1.82, because the decision saw a winner and 14 lots
actually cleared 13c lower.
109 recorded exit attempts, fill vs the price the decision used:
median  +0.00%      p10 -13.68%      p90 +2.60%      worst -75.47%
edge_gone        n=43   median +0.00%   worst -24.64%
stop_35%         n=20   median +0.00%   worst -29.84%
snipe_lock       n= 7   median +0.00%   worst -75.47%
Usually free, occasionally ruinous — a fat left tail, not a constant drag.
Applied to PROFIT exits only (misprice_captured, misprice_time, edge_gone):
they claim a gain that may not exist at size, so they are re-checked against
the executable price and skipped if it is not actually a gain. STOPS
deliberately skip the check — if the real price is worse, a stop is MORE
valid, not less, and deferring it would be the opposite of the intent.
Cost: one extra orderbook fetch, and only when a profit rule has already
fired — not once per position per 2s scan.

## ENABLE_BOUNDARY_NO

BOUNDARY_NO — sell OTM premium at range extremes
When z-score shows BTC at the top or bottom of its recent range, fade the
OTM contracts in the continuation direction. Market overprices a breakout
that mean reversion says won't happen. Same `is_no` position + exit logic
as MISPRICE_NO, different entry gate (z-score extremes instead of raw overpricing).

## WIDENED_FOR_EXIT_TESTING

**2026-09-08. These are the LONG-RUN values as of
2026-09-11 — DO NOT REVERT MID-RUN.**
BOUNDARY_NO_ZSCORE_MIN 1.40 -> 1.00 and
BOUNDARY_NO_HOURS 0.08/0.30 -> 0.05/0.80.

The original wording here said "temporary, revert when the
stop test finishes". That was wrong in a way that invites
damage: the stop test NEEDS this configuration to run
uninterrupted for weeks, so reverting while it is in
progress destroys the sample it exists to collect. Revert
only between runs.

BOUNDARY_NO_HOURS_MIN = 0.05 IS INERT. Ladder.find_window()
filters on config.MIN_HOURS = 0.10 before any strategy gate
runs, so the 3-minute floor is unreachable. Only the |z| and
HOURS_MAX changes actually took effect.

The purpose is statistical, not economic.
NO_STOP_CONFIRM_SECS — the delayed stop, and the change
with the largest measured effect in this repo
(+0.2049/contract, 34 of 34 trades improved) — had never
ARMED. At ~1 trade/day it produced zero misprice_failed
exits in the five days after shipping. Wider gates buy
trade count, and a slightly worse entry population produces
MORE -40% breaches, which is exactly the sample the exit
test needs. PAPER_TRADING is True; the cost is notional.

    old gates      6.0 qualifying expiries/day   net +0.0180/$1
    widened       11.1 qualifying expiries/day   net +0.0109/$1

1.85x volume for ~0.7c/$1 of measured edge.

TWO LEVERS WERE TRIED AND REJECTED, both by tests rather
than by judgement:

  ask ceiling 0.30 -> 0.45   test_live_gates.py flags that
      this admits NO entries below $0.55, a population
      measured at -36% ROC, and it bought only +1.3
      expiries/day. Reverted.
  OTM -250 -> -400           bought ZERO extra expiries/day
      and broke the config-vs-instrument guard in
      test_instrument_distances.py. Reverted.

READ THE LEVELS WITH SUSPICION. Both net/$1 figures come
from the recorded LADDER bid, which lags the resting book
(see BOUNDARY_NO_VALIDATE_BOOK). NO cost is 1 - bid, so a
stale-high bid makes every entry look cheaper than it was
and biases both numbers optimistically. The COMPARISON
between them is meaningful because both carry the same
bias; the levels are not. Rebuilding this measurement off
the `books` stream is in progress.

TO REVERT: BOUNDARY_NO_ZSCORE_MIN = 1.40,
BOUNDARY_NO_HOURS_MIN = 0.08, BOUNDARY_NO_HOURS_MAX = 0.30.

## BOUNDARY_NO_ZSCORE_MIN

|z| must exceed this to count as a range extreme (Aug 17 sweep: 1.40-1.50 best NO band)

## BOUNDARY_NO_OVERPRICING_MIN

**1.25 as of 2026-08-26.** Was 1.15, raised to 1.60 on 08-22 to "raise the
quality bar", now lowered again because that reasoning was backwards.

The gate requires `yes_bid / true_prob >= X` — the market's price must exceed
the model's probability by X. Raising it sounds like demanding a bigger
mispricing. It is not, because the model is the thing being divided by, and the
model is known to be miscalibrated:

    the ratio is largest exactly where true_prob is most UNDERSTATED

That is already documented as the foundational result of this repo (the model
does not beat the market price; five independent tests). So a high bar does not
select for better mispricings, it selects for **larger model errors**. Demanding
1.60 was asking for the contracts the model gets most wrong.

Swept over 91 armings across 61 expiries, 15-min window, z>=1.40,
settlement-resolved, fees charged, expiry-clustered bootstrap:

     ratio     n   /day     WR      ROC     PF               95% CI   P>0     TUNE    VALID
      1.00    91   13.0    82%    +3.3%   1.22   [-6.1%, +12.4%]   76%    +1.0%    +5.1%
      1.15    91   13.0    82%    +3.3%   1.22   [-6.1%, +12.4%]   76%    +1.0%    +5.1%
      1.25    85   12.1    84%    +4.2%   1.29   [-5.3%, +13.8%]   81%    +1.7%    +6.0%
      1.40    67     9.6    82%    +2.9%   1.17   [-8.9%, +14.1%]   70%    +0.1%    +5.4%
      1.60    32     4.6    81%    -2.2%   0.93  [-20.0%, +13.8%]   40%   -13.3%    +3.6%
      1.80    11     1.6    73%   -14.0%   0.55  [-43.3%, +15.9%]   16%   -29.1%    -1.5%
      2.00     7     1.0    57%   -30.4%   0.32   [-68.1%, +9.4%]   10%   -40.8%   -16.6%

Monotonic above 1.25 and positive on BOTH halves of the split from 1.00 to
1.40. It also triples the trade rate, 4.6/day to 12.1.

Note 1.00 / 1.10 / 1.15 are identical — 91 armings each. Below about 1.20 the
ratio admits everything the net-edge gate already admits, so it stops binding
at all. That is the same "provably inert" property the ORIGINAL 1.15 had, and
why the 08-22 note called it inert. The correct reading was that the gate does
little useful work, not that it needed to do more.

1.25 rather than 1.15 keeps a token amount of separation between the two gates
while sitting at the measured peak. Do not read 1.25 as an optimum — n=85, the
CI includes zero, and it is the best cell of a sweep.

Superseded: the 08-22 note claiming 1.15 was inert and 1.60 raised quality.
Half right. It was inert; raising it made things worse, not better.

## NO_EXEMPT_FROM_COOLDOWN

The re-entry cooldown exists to stop MOMENTUM
chasing: a YES position exits on scalp_lock /
peak_giveback, which are PRICE-based, so the move
is over and re-entering buys the fade — measured
at -24.1% per $ risked over 27 round trips.
NO exits are EDGE-based (edge_gone: the
overpricing corrected), and a NO re-entry cannot
happen unless |z| >= BOUNDARY_NO_ZSCORE_MIN, the
overpricing ratio clears, AND net edge clears
BOUNDARY_NO_MIN_NET_EDGE — all on current prices.
The cooldown was guarding against something those
gates already prevent, while blocking re-entry
into a mispricing that had genuinely returned.
Evidence is thin (1 observed NO re-entry: bought
0.78 at +14.5% edge, exited +$1.44, re-entered
0.87 at +4.8% edge, exited +$0.22 — smaller edge,
smaller profit, still positive). Note that
re-entry would now be blocked anyway by the 5%
net-edge floor, so this mainly frees genuinely
strong repeat signals. Set False to restore.

## BOUNDARY_NO_VALIDATE_BOOK

**Added 2026-09-08 at True.** Candidates are re-priced
against the ORDER BOOK before a signal is emitted, ranked
or logged.

find_boundary_no ranks on the ladder, which comes from the
bulk /markets feed, and that feed LAGS the resting book.
Measured 2026-09-03, twelve three-way samples taken
0.1-0.2s apart: the order book agreed with
/markets/<ticker> 7/12 and with bulk /markets 1/12, gaps up
to 5c. On a recorded case (B81450, 23:52 UTC) the bulk feed
held a 0.16 YES bid for ~30s while the book's best resting
YES bid was 0.06-0.08 — the bulk value was what the book
had shown ten seconds earlier.

WHY IT MATTERS RATHER THAN JUST BEING UNTIDY.
overprice_r = yes_bid / true_prob, so a stale-HIGH bid
inflates the ratio on exactly the contracts that then
cannot fill. Ranking on it means ranking by which quote is
most stale — close to adversarial selection. On 2026-09-08
all seven overnight signals were phantom; the worst priced
a 0.27 YES bid against a book whose best bid was 0.06, and
the "no book depth" rejections were the same error surfacing
one gate later.

THIS DOES NOT CREATE TRADES. buy_no already rejected these
against its fresh quote. What changes is that the ranking
becomes honest and the SIGNAL line stops describing prices
that do not exist.

SAFETY. Only the top BOUNDARY_NO_MAX_ATTEMPTS are re-priced
(~90ms each; at most one contract is bought per scan). The
SAME gate constants are reapplied — validation can only
remove a candidate, never add one or loosen a bar. A failed
or crossed book returns (0,0) and the candidate keeps its
ladder price, because instrumentation must never block a
trade. Both sides of a Kalshi book are bids, so the YES ask
is derived as 1 - (best NO bid); test_book_quote.py pins
that inversion against a hand-computed book and the real
recorded one. Set False to restore ladder-only pricing.

## BOUNDARY_NO_MAX_ATTEMPTS

**Added 2026-09-03 at 3.** When the top-ranked candidate
fails its fresh-quote re-validation, the scan now tries the
next qualifying one instead of ending.

buy_no re-checks the ratio and net edge against a FRESH
quote, while the candidate was ranked on a ladder snapshot
up to SCAN_INTERVAL old. Near expiry the bid moves inside
that window. Observed 2026-09-02 15:51 on
C-26SEP0216-B77350: ranked on bid $0.17, fresh bid $0.13,
ratio 1.31x -> 1.09x. Rejected correctly — and then the
cycle ended, so the same stale contract was selected and
rejected on five consecutive scans while nothing else was
attempted.

NOT AN ASK/BID BUG. signals.py has priced the ratio off
yes_bid since 731be85; this was mis-diagnosed as an
ask-ranking defect during the 2026-09-03 session and it is
not. The ranking is correct. The gap is staleness between
ranking and execution, and the fix is to let the scan move
on rather than to change any price.

LOOSENS NOTHING. Every attempted candidate already cleared
the same z, distance, price, ratio and net-edge gates, and
each still faces its own fresh-quote re-validation before
filling. At most one NO leg opens per scan, and the wing
still pairs to whichever leg actually filled.

Capped at 3 because each attempt costs a fresh quote plus a
book fetch; an unbounded loop would spend the scan interval
working a ladder that has already moved.

## BOUNDARY_NO_MIN_NET_EDGE

**Loosening to 0.03 is significantly worse (2026-11-07).** 72-day paired replay,
08-12..10-23, official settlement, $500: 430 entries vs 262, net **−$38.79 vs
+$26.55**, Δ −$65.37, CI [−$113, −$20], **p=0.004** — the only paired
replay P&L delta here whose bootstrap CI excludes zero; it is not the first
significant result overall (the delayed-stop CI and maker-exit sign test came
earlier), and it is full-sample, not out of sample. Gross margin collapses 3.03% → 0.59% of
notional while fees only fall to 1.70%; `time_forced_no` doubles (46 → 96). A
gate funnel over the same window (every contract on the right side of spot,
110,118 distinct ticker-minutes, 983 pass all gates) has net edge as the SOLE
blocker on 2,008 and |z| on 2,272 — so these two gates do bind, but what they
remove loses money. Stays 0.04.

**0.05 -> 0.04, measured 2026-08-30.** The old bar was rejecting trades by
fractions of a cent on the fresh quote — observed live skipping net edge
$0.043 and $0.042 against a $0.050 bar, twice in three seconds on the same
contract.

Swept against 327 candidates over 129 expiries, settlement resolved from the
QUOTES stream at true close_time (never `universe` — see the blind spot in
3b8459a / b2052b3), expiry-split into tune and validate halves:

    net-edge  ratio    n    WR      ROC     PF    total     TUNE    VALID
       0.050   1.25   19   89%    +9.4%   1.83   +15.18    -0.3%   +22.8%  <- was
       0.040   1.25   35   91%    +8.7%   1.96   +26.85    +5.4%   +11.8%  <- now
       0.030   1.25   55   87%    +1.6%   1.08    +5.36    -3.2%    +7.3%
       0.020   1.25   81   89%    +1.5%   1.10    +8.81    +0.4%    +2.6%

0.04 nearly doubles the trade count while holding ROC (+8.7% vs +9.4%),
RAISES profit factor (1.96 vs 1.83), and is positive on both halves — which
0.05 is not (tune -0.3%). Below 0.04 it collapses: +8.7% -> +1.6% -> +1.5%,
with 0.03 negative on tune. A clean gradient either side, not an isolated
spike, which is what makes 0.04 credible rather than cherry-picked.

The RATIO bar was checked in the same sweep and stays at 1.25: at 0.04 net
edge, loosening it to 1.15 buys 6 more trades and costs 3 points of ROC
(+8.7% -> +5.8%). It is doing real work. The net-edge bar was the tight one.

Caveat: n=35, and 12 combinations were swept. The gradient and the
both-halves result are what carry this, not the point estimate.

minimum ABSOLUTE edge on the NO side:
HELD AT 0.05 alongside the raised BOUNDARY_NO_OVERPRICING_MIN (1.60).
2026-08-22, measured at ratio >= 1.60, net of fees, split by expiry:
net_edge    TUNE     VALID      ALL    n    WR
>= 0.00    -0.9%     +3.7%    +1.7%   98   88%
>= 0.05    -1.4%     +3.2%    +0.8%   64   84%   <- kept
>= 0.08       (fewer than 8 candidates — not measurable)
0.00 scores better on this sample, and there is a real argument for it: this
gate keys off (1 - true_prob) - cost, which selects contracts where the MODEL
most disagrees with the price, and the 2026-08-20 calibration work showed
that disagreement is largely the model's own bias. By that logic the gate
partly selects for model error, while the ratio test is relative and less
bias-sensitive.
Kept at 0.05 anyway, deliberately. Requiring a positive absolute edge is the
economic floor of the trade — paying 80c for something the model values at
82c is a coherent bet, and a gate at 0.00 would accept a 0.1c edge that
cannot survive a 2.5% fee-and-spread load. The +0.9pp that 0.00 buys on 118
expiries is not worth removing the one gate that enforces the trade's own
arithmetic. Raise it above 0.05 only when there is enough data to measure it.
(1 - true_prob) - no_cost  >=  this
The overpricing gate above is a RATIO, which is
scale-free and therefore blind to what the position
costs. At true_prob=0.066 / yes_ask=0.10 the ratio is
1.52 — sails through — while the absolute edge is
3.4pp on a 92c position.
2026-08-13, the eight BOUNDARY_NO entries taken so far,
by NO cost: risk/reward and edge degrade together.
cost 0.65  R:R 1.9:1  edge +18.8%
cost 0.78  R:R 3.5:1  edge +14.5%
cost 0.82  R:R 4.6:1  edge  +5.6%
cost 0.86  R:R 6.1:1  edge  +3.2%
cost 0.92  R:R 11.5:1 edge  +1.4%   <- +$0.10 realised
A 92c NO risks 92c to win 8c: one loss erases eleven
wins. Worse, 1.4pp sits INSIDE our own model error —
calibration_check.py measured true_prob predicting
13.6% where 18.3% occurred, a ~4.7pp miss. An edge
smaller than the model's known error is noise with a
sign, not edge. 0.05 is set at roughly that error
floor; it would have kept the +18.8% and +14.5%
entries and rejected the four thinnest.

## BOUNDARY_NO_HOURS_MAX

**0.25 -> 0.30 (15 -> 18 min), measured 2026-08-30.** The 15-minute value was
chosen on 2026-08-27 under the OLD thresholds — net edge 0.05, before the
0.04 change. Re-swept at current gates against 762 candidates over 247
expiries, settlement resolved from the QUOTES stream, expiry-split:

    cumulative      n     ROC     PF     total   P(ROC>0)   TUNE    VALID
    4.8-15 min    131   +5.7%   1.45    +$65        95%    +0.5%   +7.8%
    4.8-18 min    188   +7.1%   1.65   +$118        99%    +4.3%  +15.0%
    4.8-20 min    220   +4.7%   1.35    +$89        96%
    4.8-22 min    248   +3.3%   1.23    +$72        90%

18 dominates 15 on every metric — ROC, profit factor, dollars, and P(ROC>0).
Then it falls off a cliff, and the fine slices show exactly where:

    5-10 min    n=60   +10.5%  PF 2.22   TUNE +13.5%  VALID  +8.6%
    10-15 min   n=71    +1.6%  PF 1.10   TUNE  -2.5%  VALID  +5.6%
    15-18 min   n=57   +10.3%  PF 2.47   TUNE  +4.3%  VALID +15.0%
    18-20 min   n=32    -9.5%  PF 0.60   TUNE -31.8%
    20-24 min   n=63   -13.8%  PF 0.49   TUNE -24.2%
    24-33 min  n=224    -4.6%  PF 0.76   TUNE  -2.0%  VALID  -8.7%

The 15-18 slice is one of the two strongest in the hour and was being thrown
away. Everything past 18 is negative with a negative tune half.

Do NOT widen further to "collect more data". Past 20 minutes the population
runs -4.6% to -13.8%; that is paying for losses, not for information. The
`universe` stream already records the uncensored ladder, so any window can be
evaluated counterfactually without trading it — the 762 candidates above were
measured that way, none of them traded.

Caveat: the 18-20 cliff rests on n=32. What carries the change is that 4.8-18
beats 4.8-15 on every metric simultaneously, and that both halves of the split
agree, not the sharpness of the edge.

**0.25 (15 min) — re-confirmed 2026-08-27 under the corrected gates.**

Entries run from BOUNDARY_NO_HOURS_MIN (0.08h = 4.8 min) to here, a 10.2-minute
slice — 17% of an hourly contract's life, and the single biggest cut in the
funnel at -84% of rows. The floor exists so an entry cannot land inside its own
exit window: time_forced_no fires under 2 minutes and NO_TIME_PROFIT under 5.

An earlier sweep suggested opening the window to 60 minutes (-1.6% against
-2.2% at 15 min), and that result is VOID. It ran at ratio 1.60 and ask ceiling
0.65 — the first selecting for model error, the second admitting the cheap-NO
population that measured -36% ROC. Both interact with time to expiry, because a
band further from expiry has more time to be reached and prices closer to a
coin flip. Correcting them flips the ordering completely.

Re-swept at ratio 1.25 / ask 0.30, settlement-resolved, expiry-clustered:

     max    n   /day    WR    cost     ROC     PF    total          95% CI   P>0    TUNE   VALID
     15m   88   11.0   85%   0.805   +4.5%   1.31  +$35.07  [-4.6%,+13.5%]  83%   +1.9%   +6.6%
     21m  136   17.0   82%   0.808   +0.5%   1.03   +$6.67   [-7.4%,+8.0%]  56%   -7.2%   +6.1%
     30m  178   22.2   80%   0.812   -2.4%   0.88  -$37.88   [-8.7%,+3.8%]  23%   -7.8%   +2.2%
     45m  225   28.1   82%   0.818   -1.3%   0.93  -$27.02   [-6.3%,+3.7%]  32%   -5.3%   +2.6%
     60m  277   34.6   82%   0.822   -1.0%   0.94  -$28.03   [-5.3%,+3.0%]  30%   -3.1%   +1.0%

15m is the only row positive on both halves of the split, the only one with
P(ROC>0) above 56%, and the only one that makes money. 60 minutes buys 3x the
trades and turns +$35 into -$28.

Sliced rather than accumulated, so a good early bucket cannot carry the average:

    entry at        n     WR    cost      ROC     PF     total
    4.8-15 min     52    85%   0.814    +2.6%   1.17   +$12.15
    15-24 min      57    81%   0.817    -2.7%   0.87   -$12.89
    24-36 min      45    82%   0.827    -1.1%   0.90    -$7.40
    36-63 min     123    82%   0.825    -1.8%   0.90   -$19.89

Only the final 15 minutes makes money. Every other slice of the hour is
negative, consistently, at -1% to -3%.

WHY, most likely: this sells premium, and premium decays fastest into expiry.
Inside the last 15 minutes an OTM band that has not been reached is running out
of time to be reached, and the position converges to $1.00. Earlier in the hour
the same band still has real probability of being touched, and is priced for
it — you collect less and carry the risk longer.

DO NOT re-open this window without re-running the sweep. It has now been tested
twice and reversed once, purely because two other gates were wrong at the time.

This is also the gate that explains the live exit mix: entering inside the last
15 minutes means most positions run into time_forced_no rather than any
thesis exit. Both trades on 2026-08-26 exited that way, at 0.9518 and 0.98
against a mean of 0.8857 for the edge_gone exits they replaced.

## DELAYED_ENTRY_DIP

When a NO signal first fires, record its cost and DON'T buy. Buy only once the
same signal re-fires at DELAYED_ENTRY_DIP below that first-sighting cost.
Entry price is the binding constraint on this strategy's break-even WR: a NO
bought at X has max gain (1-X)/X, so 0.74 caps you at +35% and needs 74% to
break even, while 0.60 pays +67% and needs 60%.
0.0 = OFF = current behaviour, buy on first sighting. THE DEFAULT.
2026-08-20 settlement-resolved study, 39 NO episodes / 28 expiry clusters,
recorded marks + uncensored universe spot. The dip is real and common —
72% of positions dip >=5% below the signal price, 56% dip 10%, 46% dip 15% —
but on this sample it did NOT pay, because break-even and win rate fall
together:
policy       avg cost   BE needed   P(win)    edge
at signal      0.74        74%        67%     -7.0%
wait -5%       0.67        66%        61%     -5.8%
wait -10%      0.64        64%        55%     -9.6%
wait -15%      0.60        60%        56%     -4.1%
wait -20%      0.56        56%        47%     -9.7%
ROC -6.9% to -18.6% vs -9.5% holding the undelayed entry; -10% being worse
than both neighbours is noise at n=18-22, not a sweet spot. Second cost:
waiting FILTERS OUT WINNERS. At -15% you skip 21 of 39 trades and 16 of the
skipped ones settled in our favour — positions that never dip are the good
ones.
WHY IT IS SHIPPED ANYWAY, and what is genuinely untested: that study bought
every dip unconditionally. This implementation cannot — a ticker only fills
if find_boundary_no/find_no_scalp RE-FIRES at the dipped price, with fresh
spot, fresh true_prob, fresh z-score and fresh net edge. Dips caused by spot
walking into the band stop re-firing and expire unfilled; dips that are quote
noise still qualify. The recording cannot answer whether that separation
works, because it has no counterfactual for "would the signal still fire
here". That is the open question this flag exists to measure. Treat any
result as unvalidated until it holds on data recorded AFTER it was switched
on. See also MIN_RANGE_BOUNDARY_BUFFER below: 72% of these entries carried
less than $40 of spot cushion against a $100-wide band, and the $0-20 cushion
bucket alone ran -35.7% ROC. That may be the bigger lever.
2026-08-20: switched ON at 0.10 in PAPER mode, by explicit request, to record
the data the recording could not provide. It is a measurement run, not a
validated parameter. test_delayed_entry.py refuses to let it be > 0 while
PAPER_TRADING is False.
2026-08-20 (second pass): the trigger is a BAND, not a floor.
`DELAYED_ENTRY_DIP` is the minimum dip; `DELAYED_ENTRY_DIP_MAX` caps it. A dip
that goes straight past the cap is ABANDONED, not bought.
Why: a floor buys the cheaper contract by accepting a worse one, which is why
the edge was flat in entry price. Settlement-resolved, 39 NO episodes:
policy              P(win)  avg cost   BE     edge
enter at signal       67%     0.74    74%    -7.0%
dip >= 5%, no cap     61%     0.67    66%    -5.8%
dip >= 10%, no cap    55%     0.64    64%    -9.6%
dip in [5%, 10%]      67%     0.71    71%    -4.4%
dip in [5%, 15%]      65%     0.69    69%    -4.2%
The band is the only shape that holds win rate at the 67% base while paying
less. Dips that blow THROUGH the band settle at 50% ([5,10]) / 40% ([5,15]).
Shallow dips are price moving without information; deep dips are information.
Tune (first 19 episodes) / validate (last 20): every capped band beat the
undelayed baseline on BOTH windows; every uncapped floor lost the tuning
window. NOT VALIDATED — n is 9-11 per window, the baseline itself swings
-21.5% to +1.9% between them, 5 of 11 policies clear the bar, and every
variant is still negative (best -3.2%). Least-bad, not proven.
Cap widened 0.10 -> 0.12 on 2026-08-20. Reason is the offline grid, which
preferred [5%,12%] over [5%,10%] on BOTH windows before any live data existed
(TUNE -19.4% vs -20.0%, VALID +11.6% vs +6.9%, ALL -4.2% vs -6.2%); 0.10 was
picked to match a spoken number, not because it scored best.
Live evidence is consistent but is NOT the reason and must not become it:
on 2026-08-20 both delayed fills overshot 10% (-12.0% and -10.3%), so
[5%,10%] would have taken zero trades and abandoned the day's only winner by
$0.002. That is n=2 — treat it as a sanity check on band WIDTH, never as
threshold selection.
Why live dips overshoot a narrow band: the scan runs every ~2s and no_cost
moves in whole cents, so a 5-point band on a 68c contract is ~3.4c and one
tick of movement can clear it entirely.
2026-08-21: TURNED OFF. Not because the band was disproven — it was never
measured — but because it starves the funnel. One live day produced
11 queued -> 1 filled -> 9 expired, a ~9% conversion rate. (Four of those
nine were the all_matches bug, since fixed; the rest genuinely never dipped
into the band.) At ~1 fill/day the paper run cannot accumulate the 30+ fills
across 25+ expiries needed to tell a -2.9% edge from a -7.0% one, so the
measurement this flag exists to perform is unreachable while it is on.
Re-enable once the undelayed book has enough volume to be a baseline worth
comparing against.

## DELAYED_ENTRY_DIP_MAX

NOTE: 0.0 no longer disables ARMING — WATCHLIST_ENTRY_DIP arms on its own now
(pending.PendingEntries._arming_on). Until 2026-08-24 this flag gated both,
so shipping 0.0 alongside WATCHLIST_ENTRY_DIP = 0.05 left the watchlist
permanently inert. Setting BOTH to 0.0 is the real off switch.

## WATCHLIST_ENTRY_DIP

**0.0 — OFF as of 2026-08-26.**

The idea was that a cheaper entry lowers break-even, so waiting for a dip
should widen a margin that has none. It does lower break-even. It lowers the
win rate faster.

Swept over 41 settlement-resolved armings, 33 expiries, fees charged,
expiry-clustered split:

     dip |  n   WR    cost      ROC    PF |    TUNE    VALID
    0.0% | 41  80%  $0.814    -3.4%  0.87 |   -8.4%    +0.0%
    2.5% | 25  68%  $0.725   -10.6%  0.72 |  -21.3%    -2.2%
    5.0% | 21  62%  $0.690   -15.4%  0.65 |  -36.0%    -2.7%
    7.5% | 18  56%  $0.668   -21.2%  0.55 |  -43.7%    -6.9%
   10.0% | 18  56%  $0.660   -20.1%  0.58 |  -40.7%    -7.0%
   12.5% | 15  47%  $0.613   -26.0%  0.51 |  -40.9%   -13.0%
   15.0% | 13  38%  $0.586   -35.6%  0.41 |  -54.2%   -19.8%
   20.0% | 11  36%  $0.545   -33.9%  0.45 |  -72.9%    -1.3%
   25.0% |  9  33%  $0.513   -35.5%  0.45 | -103.6%   +19.0%
   30.0% |  6  33%  $0.495   -38.3%  0.47 | -103.8%   +27.2%

Monotonic. No level is positive on both halves. The apparent winners at
25-30% are n=3-5 against a TUNE of -103%.

WHY IT FAILS, which is the part worth keeping: the discount is not free
information. It arrives on the contracts that were going to lose anyway. Cost
falls 11 points and the win rate falls 18, straight through the 69% break-even
a $0.69 entry needs.

This is the THIRD independent confirmation of the same effect. Scale-in was
rejected for it (P(win) decaying monotonically with dip depth, 67% -> 36% at
-30%). Dip-adding was rejected for it. Now the watchlist. Treat "buy it
cheaper" as a known-dead direction on this instrument unless something
genuinely new is measured.

An earlier run measured +12.0% at n=14 over 6 days and is superseded. It armed
on a different pricer and covered a shorter window; 7 days and n=21 give
-15.4%.

Note it also spent its entire life inert before this — arming was gated behind
DELAYED_ENTRY_DIP, so nothing was ever queued. See `pending.py::_arming_on`.

## LAG_FILTER_SECS

0 or None = OFF.
Kalshi's contract prices LAG the underlying. Measured 2026-08-2x over 1.2M
observations, correlating a PAST Coinbase move against Kalshi's SUBSEQUENT
repricing of the same contract:
lag     corr     Kalshi repricing per $100 of spot move
2s    +0.026            +0.06c
10s    +0.133            +0.63c
20s    +0.180            +0.93c   <- peak
60s    +0.083            +0.43c
120s    +0.049            +0.25c
A clean inverted-U peaking at 20s: Kalshi is still absorbing the move 20
seconds later and has finished by ~2 minutes. Confirmed independently by
backing Kalshi's implied spot out of the band ladder — it moves only 30-40%
of a Coinbase move over the following 10-60s. There is NO persistent basis:
the band Kalshi prices highest is the band containing Coinbase spot 75% of
the time and the median offset is exactly $0, so this is timing, not a
different index.
WHY A FILTER AND NOT A TRADE. Trading the lag directly needs the repricing to
beat the ~2c spread, i.e. a ~$200 spot move inside 20s. That happens 0.19% of
the time. As a FILTER it costs nothing — nothing is crossed.
WHAT IT FIXES. 256 of 257 signalled contracts (100%) drew down after entry,
median MAE -13.6%. Buying right after an unpriced adverse move means paying a
quote that is about to fall. That is what the drawdown is.
Measured, rejecting an arm when spot moved more than X toward the band over
the prior ~20s (arming only, the larger sample):
reject if moved >   n    WR      ROC   P(>0)
(no filter)        38   79%    -1.0%    45%
$100               37   78%    -1.5%    44%
$50                32   81%    +1.8%    62%
$25                27   85%    +7.4%    81%   <- shipped
$10                16   88%    +6.9%    77%
$0                 11   91%    +8.3%    73%
Win rate climbs MONOTONICALLY as the filter tightens, 79 -> 91%. A
dose-response, not one lucky cell, and it retains 71% of the sample. With the
watchlist on, $25 gives +18.0% at P(>0) 87% (n=11).
NOT VALIDATED. n=27 armed / 11 with the watchlist, and $25 came from a
five-value grid. What makes it worth shipping over the other candidates is
that it has a measured MECHANISM rather than a grid search behind it.

## ZSCORE_WINDOW_SECS

Lookback for `feed.zscore()`, the |z| that gates every BOUNDARY_NO entry.

**Was hardcoded as `feed.zscore(300)` at regime.py:30.** Moved to config
2026-08-30 purely so it can be swept — the default is the same 300s, so
behaviour is byte-identical. A sweep against a literal silently does nothing,
which is the frozen-import failure this repo has already paid for: seven values
of `NO_OVERPRICING_MIN` once produced byte-identical trades because signals.py
had bound a name-local snapshot at import time.

It is a DIFFERENT window from `MOMENTUM_WINDOW_SECS` (600s), so `mom` and `z`
on the dashboard measure 10 and 5 minutes respectively and routinely disagree
without contradicting each other.

**What the number means, and why it is not what it looks like.** This is the
z-score of the price LEVEL — how far the last tick sits from the window mean,
in sample stdevs of that same window. Not a z-score of returns.

Measured over 138,150 live ticks:

    p50  1.12      p75  1.67      p90  2.19      p95  2.53      p99  3.30

    |z| >= 1.40 (the entry bar):     36% of ticks
    if z were normally distributed:  16%

The typical tick already sits 1.1 sigma from its own mean, and the entry bar
admits a THIRD of all ticks. That is structural rather than a miscalibration:
this is the endpoint of a random walk measured against that walk's own running
mean, and the mean LAGS — dragged by where price has been, while the last tick
is wherever price got to. The distribution is far fatter than normal theory.

So `BOUNDARY_NO_ZSCORE_MIN = 1.40` is a coarse filter, not a rare-event
detector, and raising it measured as inert for exactly this reason: the density
right there is enormous. The real rationing comes from the 15-minute window
(-84% of rows) and the yes_ask band (-97% of what survives).

## MOMENTUM_WINDOW_SCALED

2026-08-11 sweep (momentum_window_sweep.py, 40d tune / 19d held out), real-time
windows vs the 60s-scaled baseline:
TUNING                     VALIDATION
baseline 60s   +24.9%  Sharpe 3.71  WR 33.1%   +21.6%  Sharpe  9.99  WR 51.4%
600s           +72.7%  Sharpe 5.61  WR 44.4%   +22.9%  Sharpe 15.30  WR 56.8%
900s           +14.0%  Sharpe 2.18            +25.8%  Sharpe 15.37
1800s          +59.3%  Sharpe 4.70            +17.1%  Sharpe  7.85
3600s          +16.5%  Sharpe 2.29            +12.4%  Sharpe  6.18
900s edges 600s on validation but is the WORST on tuning — erratic, so noise.
600s is the only window strong on both, and beats the baseline on both for
Sharpe, return and win rate. Note it does NOT trade more: validation goes
70 -> 37 trades. The gain is selection (WR 51.4% -> 56.8%, PF 1.91 -> 2.75),
not volume.
Whether the BACKTEST stretches that window by TIME_SCALE (150x at 5-min bars
/ 2s polling). True reproduces the historical behaviour, in which the same
constant meant 60s live but 2.5 HOURS in the backtest — which is why the two
reported near-opposite regime mixes (backtest 43% TRENDING / 18% BREAKOUT vs
live 0.37% / 0.00%) and why nothing regime-dependent has ever been validly
backtested. False makes both sides measure the same real-time window.

## BREAKOUT_MOM_MULT

Was hardcoded 2 in regime.py, which coupled it to
TRENDING's threshold — you could not calibrate one
without moving the other. Split out so BREAKOUT can
be tuned while TRENDING (now firing 20.8% of ticks
after the 2026-08-11 window fixes) stays put.
2026-08-13, measured on 38,257 paired live
observations at MOMENTUM_WINDOW_SECS=600, the JOINT
probability of both BREAKOUT gates clearing:
accel 0.0040 / mom 0.0030 -> 0.144%  (current)
accel 0.0025 / mom 0.0020 -> 1.012%
accel 0.0017 / mom 0.0015 -> 3.550%
accel 0.0013 / mom 0.0015 -> 5.617%
accel 0.0013 / mom 0.0010 -> 7.227%
|accel| p99 is 0.00267, so the 0.004 gate sits near
the 99.8th percentile — BREAKOUT has never once
fired in 267,868 recorded live ticks.

## KELLY_FRACTION

Kelly position sizing

## VOL_RATIO_COMPRESSION

Vol compression (Kalshi pricing-lag) signal
When fast EWMA << slow EWMA, Kalshi's lagged model overestimates vol →
RANGE contracts are mispriced cheap → buy YES, target 80¢+ or full settlement

## MIN_EDGE_COMPRESSION

lower entry bar when compressed (structural edge is larger)

## TRADE_ONLY_COMPRESSION

gate the YES entries (find_best and find_snipe) on the
compression regime, rather than merely lowering the edge
bar inside it. Deliberately does NOT gate find_no_scalp or
find_boundary_no: those sell overpriced OTM premium at
z-score range extremes, a different edge thesis from the
EWMA-vs-SMA vol lag this gate is derived from, and the
validation below was YES-only (the backtest omits NO
signals unless --no-threshold is passed). Gating them
would extend an unvalidated constraint to a strategy it
was never tested against. See [NO strategy status] —
BOUNDARY_NO is still unproven on its own tiny sample.
2026-08-08: once RANGE_WIDTH was corrected
to the real 100-wide band (see kalshi_btc_backtest.py),
segmenting the 59d/$500 run showed the entire loss comes
from trading OUTSIDE compression:
compression  n=132  WR 43.2%  +$88.44  (+18.4%/$ risked)
normal vol   n=338  WR 17.5%  -$443.86 (-47.3%/$ risked)
Normal-vol trades also carry the LARGEST model edge
(median 0.0645 vs 0.0163) while losing — outside
compression the EWMA/SMA gap is noise, not mispricing, so
the model manufactures fake edge exactly where it is least
reliable. That is the mechanism behind the
"edge is anti-predictive" result in calibration_check.py.
Gating on compression flips the sign on BOTH windows of a
40d-tune/19d-validate split, which no other change this
session managed:
tuning      -53.6% Sharpe -6.91  ->  +41.2% Sharpe 4.03
validation  -32.1% Sharpe -9.92  ->  +23.8% Sharpe 9.49
with max drawdown cut ~4-5x (-66%/-32% -> -14%/-6.9%).
Set False to restore the old all-regimes behaviour.

## BOOK_RECORD_NEAREST

Recording only (KALSHI_RECORD=1). The book-capture thread also fetches the
resting order book for the N bands nearest spot, for the whole hour including
the final minutes. 0 restores the old behaviour (visible ladder + held only).

Why: the visible ladder drops contracts inside MIN_HOURS and entry scanning
stops at BOUNDARY_NO_HOURS_MIN, so the `books` stream was almost empty exactly
where near-expiry pricing is decided. Measured 2026-11-17 over 89 days: 404
book snapshots / 54 hours in the last 2 minutes, every one a held position.
The universe feed showed the band spot sits in underpriced by 4-9c near
expiry, but on the snapshots where both exist the real resting ask was worse
than the feed ask by 1.4c (10-30 min), 4.8c (5-10 min) and 6.4c (2-5 min),
growing toward expiry — so the final-minutes number could not be trusted or
rejected without real books there.

Cost: up to N extra orderbook requests per RECORD_BOOK_INTERVAL (10 per 5s,
~2/s), on the recorder thread, never on the trading path. A band count rather
than a dollar range so it is instrument-neutral.

**BOOK_RECORD_WORKERS = 4.** Fetched one at a time, ~13 tickers made each cycle
~13s, and the loop then waited a further RECORD_BOOK_INTERVAL, so every ticker
— held positions included — was sampled only every ~18s (measured live
2026-11-17). Replays price exits off the most recent recorded book, so that
staleness flows straight into replay fills. The fetches now run on 4 workers
(held positions first) and the book thread waits only the remainder of its
interval. Same request count, ~2.6/s; 1 restores sequential fetching.

The same change records a held position's real hours-to-close; it used to be a
hard 0.0 whenever the position was outside the visible ladder (0.6% of rows,
concentrated in the final minutes).

## RECORD_BOOK_INTERVAL

Intervals
Market-data recording (KALSHI_RECORD=1). Book capture runs on its own thread
and its own cadence so it never sits on the trading path, and so its API rate
can be tuned independently of SCAN_INTERVAL. Each cycle costs one orderbook
request per visible ladder contract plus one per open position — typically
2-8 calls.

## BARS_PER_HOUR

Ticks per hour, derived from the actual polling interval. model.py and
regime.py annualize per-tick vol with sqrt(BARS_PER_HOUR); this was
hardcoded 900 (4s ticks) after PRICE_FETCH dropped to 2s, silently
understating hourly vol by sqrt(2) (~29%) and inflating every RANGE edge.

## BOUNDARY_NO_YES_ASK_MAX

**0.30 as of 2026-08-27.** Was 0.65, which never bound.

This is a tail-selling strategy and it works in proportion to how far out the
tail actually is. A cheap NO means yes_bid is HIGH, which means the band sits
near spot and genuinely gets hit; an expensive NO is a far-OTM band that mostly
does not. Since no_cost = 1 - yes_bid, the ask ceiling is what decides how
close to a coin flip the bot is willing to go.

Found by asking the opposite question — whether entries ABOVE $0.85 were the
losers. They are the best group. Two independent datasets agree:

  REAL trade log, 58 NO round trips across three config eras:
    bucket        n    WR   b/e   margin     total    on risk     ret
    $0.50-0.70    8   50%   65%   -14.7%    -$9.14    $75.84   -12.1%
    $0.70-0.78   12   42%   75%   -33.4%   -$15.52   $114.02   -13.6%
    $0.78-0.82   12   67%   79%   -12.4%    -$1.16   $113.88    -1.0%
    $0.82-0.85   14   57%   83%   -25.4%    -$3.65   $133.77    -2.7%
    $0.85-1.01   12   92%   87%    +4.8%    -$0.02   $113.73    -0.0%

  REPLAY, 100 armings under the current gates, settlement-resolved:
    $0.00-0.70    7   43%   66%   -22.7%   -$18.74   ROC -36.0%   PF 0.37
    $0.70-0.75   17   76%   72%    +4.4%    +$5.42   ROC  +4.7%   PF 1.16
    $0.75-0.80   25   84%   77%    +6.7%   +$14.96   ROC  +7.1%   PF 1.43
    $0.80-0.85   31   84%   82%    +1.7%    +$2.30   ROC  +0.7%   PF 1.05
    $0.85-0.90   19   95%   86%    +8.3%   +$15.49   ROC  +8.6%   PF 2.60

Break-even rises with entry cost, so expensive entries SHOULD be harder. They
are not, because the win rate rises faster than the bar does. That is the whole
finding.

Sweep of the ceiling, 100 armings / 70 expiries, expiry-clustered:

    ask_max    n   /day    WR   cost     ROC     PF           95% CI   P>0    TUNE   VALID
       0.65  100   12.5   82%  0.790   +2.0%   1.13   [-7.1%,+11.3%]  68%   +2.9%   +1.3%
       0.40  100   12.5   82%  0.790   +2.0%   1.13   (identical)
       0.35   97   12.1   82%  0.795   +2.0%   1.13   [-7.2%,+10.6%]  66%   +1.7%   +2.1%
       0.30   88   11.0   85%  0.805   +4.5%   1.31   [-4.9%,+13.1%]  84%   +1.3%   +6.9%
       0.25   67    8.4   87%  0.824   +3.6%   1.28   [-5.9%,+12.6%]  78%   -0.8%   +6.8%
       0.20   36    4.5   92%  0.852   +6.5%   1.78   [-5.5%,+16.1%]  87%   +1.2%   +9.9%
       0.15    8    1.0  100%  0.877  +13.1%   9.99  [+12.2%,+13.8%] 100%     nan  +13.1%

0.40 / 0.50 / 0.65 are byte-identical at n=100: nothing clearing the other
gates ever had an ask above 0.40, so the old ceiling never bound. Third inert
gate found in this codebase after the 1.15 overpricing bar and the 1.40
z-score, and the same signature every time — identical results across a range.

0.30 doubles ROC, lifts PF 1.13 -> 1.31, and is positive on BOTH halves of the
split at a cost of 12 of 100 armings. 0.25 fails the split (TUNE -0.8%). 0.20
is better still but cuts volume to 4.5/day. IGNORE 0.15 — 100% win rate on n=8
with a CI excluding zero is eight coin flips landing the same way, not an edge.

RELATED, and the reason to believe the direction: waiting for a dip moves you
DOWN this cost axis, from ~$0.81 toward ~$0.69 — exactly the direction this
table says is worse. The dip-buying failure and this finding are the same
gradient observed twice. See #watchlist_entry_dip.

n=88 and the CI includes zero. 0.30 means "0.65 never bound and the cheap end
loses", not that 0.30 is optimal.

## WING_ENABLED

**True as of 2026-09-01 — PAPER OBSERVATION ONLY. This is not an edge claim.**

The wing buys a YES leg one strike toward spot alongside each BOUNDARY_NO fill.
It is enabled to watch how the second leg interacts with the live exit ladder —
position slots, `MAX_POSITIONS`, strike clustering, cooldowns, and whether the
two legs fight each other on exit. It must not be read as acting on the
rationale in `wing.py`'s docstring, which is retracted.

MEASURED NEGATIVE, twice. `wing_calibration.py`, 2026-09-01, resolving
settlement from the quotes stream (the only source continuous through expiry)
over 949 band-observations at BOUNDARY_NO-qualifying moments across 187
independent expiries:

    distance    implied   realized   YES edge   YES net (per-obs fees)
    $0-100        0.259      0.263     +0.005                  -0.014
    $100-200      0.112      0.046     -0.066                  -0.076

    $0-100 clustered by expiry: mean -0.0276/$1, 95% CI [-0.0526, -0.0006]

The original claim — $0-100 implied 0.326 against realized 0.416, a +7.8c
underpricing — does NOT replicate. It was produced by resolving contracts from
the last `universe` observation at ~T-5min, before 3b8459a let the recorder see
the final six minutes. Same correction that took the companion ATM study from
93% win / +99.8% ROC to 40% / -26.7%.

The near band is priced almost exactly right: 0.259 implied against 0.263
realized. There is no 7.8c to harvest, and after the taker fee the whole bucket
is significantly negative.

Directional split (does the band spot CAME FROM pay, per the mean-reversion
thesis?) — none of the three cells is significant:

    behind (came from)   n=328   mean -0.0210   CI [-0.0699, +0.0306]
    in     (spot inside) n=250   mean +0.0036   CI [-0.0641, +0.0718]
    ahead  (running to)  n=371   mean -0.0349   CI [-0.0859, +0.0208]

Note `behind` prices at 0.234 and pays 0.244 — the reversion is already in the
price, not mispriced. NOTE ALSO that this split classifies bands by the SIGN of
the z-score, which is a proxy for "the band spot came from", not the thing
itself. The spot-path version of that question is a separate, still-open test.

WHAT WOULD TURN THIS INTO AN EDGE CLAIM: a positive, fee-adjusted, expiry-
clustered interval that excludes zero, on the spot-path definition, out of
sample. Until then this flag is an observation harness. Turn it off when the
observation is over.

Prior state: OFF since 2026-08-28 (`aa53649`), after being committed live by
accident on the retracted analysis. Do not let that happen twice — this flag is
now deliberately on, and the reason is above.

## WING_HOLD_TO_SETTLE

**PAPER TRIAL from 2026-11-12, at the user's request.** When True, a position
whose entry signal is `WING` skips the entire YES exit ladder (gamma_lock,
peak_giveback, scalp/momentum/strong locks, near_settlement, mega, time exit,
boundary_risk, stops) and resolves at expiry through the settlement path. NO
legs are untouched. The replay does not model wings, so backtests are unchanged.

The evidence going in does NOT favour it (official settlement, 2026-11-08):

- Actual paper wings, 23 settled: sold −2.1c/contract, held −7.4c; held minus
  sold −$13.48 at 11 contracts, p=0.42. The 18 sold at a profit averaged
  $0.387 and finished YES 27.8%: holding them would have been −$18.53, p=0.30.
- 159 rebuilt wings over 72 days: never taking profit (stop kept) +$2.05 vs
  current, CI [−$98, +$102], p=0.98.

Why run it anyway: 23 wings over 13 days is thin, and wings are paper-only with
a negative measured edge, so the trial costs no real money. Judge it after ~60
held wings, paired against what the ladder would have sold at (the `marks`
stream still records the bid). Turn it off if held wings keep finishing YES
less often than their mid-hold bid.

## WING_MAX_VOL_H

**None (off). Measured 2026-11-23: the filter LOSES money — do not turn it on.**
When set, `wing.toward_spot()` declines the wing if the regime's `vol_h` is above
the ceiling, or missing.

Where the idea came from: an unconditioned DuckDB snapshot (every hour, the band
spot sat in 20-25 min before close, 1,461 hours) showed the occupied band
losing after ask + fee in high vol (>0.35%: −4.4c / −1.2c in the two halves)
and winning in low vol. 37% of high-vol hours settled more than a band away.

The test that decides it is on the population the bot actually buys
(scratchpad `wing_vol_test.py`, output `.replay_out/wing_vol_test.txt`): every
tick where the live `find_boundary_no()` fires, the band `toward_spot()` picks,
first fire per wing ticker, held to Kalshi's official settlement, 08-12..11-22:

    vol_h          n    ask    won    net/contract
    <0.21%        42  0.347  0.381    +0.015
    0.21-0.35%   402  0.331  0.383    +0.032
    >0.35%       312  0.290  0.362    +0.052

    skip if vol_h >  skipped   delta (1-lot $)   95% CI            half1   half2
    0.25%              641     −33.08         [−52.7, −13.9]    −10.2   −22.9
    0.30%              475     −20.71         [−39.3,  −3.2]     −9.0   −11.7
    0.35%              311     −16.54         [−32.7,  −0.9]     −3.6   −13.0
    0.40%              240      −6.37         [−20.1,  +7.5]     +0.9    −7.2
    0.45%              182      −5.96         [−18.7,  +6.5]     +2.1    −8.0

Re-priced at the recorded book ask (750 of the 756 wings had a book quote within
15 s): the book is ~1c worse than the feed in both groups, and high vol stays
the better group (+4.5c vs +2.2c per contract).

Why the two disagree: the wing only exists when BOUNDARY_NO fires — a z-extreme
in a ranging/reverting regime with an overpriced band nearby. In high vol the
market prices the occupied band cheaper (0.29 vs 0.33) by more than its win rate
falls (0.362 vs 0.383). The unconditioned hourly snapshot is a different
population and does not transfer. Kept as a knob only so the question can be
re-run; leave it None.

## DRIFT_REVERTING_COEF

**0.0 as of 2026-09-01 — the term is OFF.** Was a hardcoded 0.15 in
`model.true_prob`.

`drift = -zscore * vol_t * COEF` shifts the forecast distribution AWAY from the
direction of the move — a mean-reversion prior. BOUNDARY_NO buys NO on OTM bands
in exactly that direction, so the term lowered `true_prob` on precisely the
contracts the strategy trades.

Measured 2026-09-01 by `model_error_decomp.py` over 17,613 band-observations at
BOUNDARY_NO-qualifying moments (RANGING/REVERTING, |z| >= 1.40), settlement
resolved as-of close from the quotes stream:

    side            n     model   no-drift  realized   ratio
    continuation  6291   0.1196    0.1602    0.1725    1.44x under
    occupied      3828   0.2559    0.2809    0.2503    0.98x
    counter       7494   0.1910    0.1485    0.1536    0.80x over

It under-predicted continuation bands by 44% and over-predicted counter bands by
20%. THOSE CANCEL: the whole population reads 1.01x (model 0.1796 vs realized
0.1813), which is why the error survived review for so long. But the strategy
only ever buys the continuation side, so it took the full 44%.

Disabling the term fixes both sides simultaneously, holding vol, tail shape and
floors identical — continuation 1.44x -> 1.08x, counter 0.80x -> 1.03x. Nothing
else in the model was touched, which is what makes this a clean attribution
rather than a fit.

WHY IT MATTERS BEYOND CALIBRATION. An understated `true_prob` inflates
`ask / true_prob`, and that ratio IS the entry gate
(`BOUNDARY_NO_OVERPRICING_MIN = 1.25`). At z=2.5 the term roughly HALVED
true_prob (0.113 -> 0.0543), doubling the apparent overpricing. So the signal
was substantially manufactured by the model's own prior, not observed in the
market. `config.py`'s existing note on BOUNDARY_NO_OVERPRICING_MIN — "raising
this selected for model error" — turns out to be true at the current value too.

Corroborating: across 176 live NO round trips resolved against Kalshi
settlement, the model said those bands get hit 14.0% of the time and they were
hit 27.3% (1.95x). The market's own price said 22.6% — closer to the truth than
our model by a wide margin.

EXPECT FEWER ENTRIES. Continuation `true_prob` rises ~34%, cutting the
overpricing ratio ~25% against a 1.25 gate, so many current signals will no
longer clear it. That is the intended consequence: those entries were priced off
the error.

EVERY DOWNSTREAM NUMBER IS NOW STALE. The exit replay, the capacity curve, the
60-day backtest and the wing calibration all consume `true_prob`. They were all
measured under the biased version and must be re-run before being quoted.

TRENDING (0.3) and BREAKOUT (0.5) are unchanged and UNMEASURED — TRENDING does
not trade (find_boundary_no gates on RANGING/REVERTING) so there was no
population to measure them on. They are config-gated now only so they are
sweepable. Do not read their presence as validation.

## MAKER_EXIT_ENABLED

`True`. A PROFIT exit rests at a limit one tick inside the standing bid instead
of crossing. A STOP always crosses.

### Why

The binding constraint on this strategy is arithmetic, not forecasting. Gross
edge is about ±1.6% of notional against roughly 2.5% in round-trip taker fees,
and the fee rate is size-invariant (1.08% at 12 contracts, 1.03% at 1,200), so
nothing about sizing fixes it. Kalshi charges the **taker only** and settlement
is free. Every exit that rests instead of crossing removes one of the two fees
from the round trip and keeps the spread rather than paying it.

### Why stops still cross

The user's call, and it is the right one: *"rest only on profit exits, stops
keep crossing."* On a stop the objective is to be out. A resting order that does
not fill leaves the position live in exactly the scenario that motivated exiting
it. `sell()` classifies `stop`, `time`, `near_zero`, `failed`, `forced` as
urgent — that is `stop_35%`, `stop_65%`, `misprice_failed`, `time_forced_no` —
and those bypass the rest branch entirely. An urgent exit also calls
`cancel_maker_rest()` first, so a stop is never competing with our own stale
limit for the same contracts. The cancel lives inside `sell()` rather than at
the call sites because `sell()` is the only place that executes: a new urgent
caller (expiry sweep, position sync, watchlist) would otherwise silently skip
it.

### Why there is no timeout

Measured 2026-09-27 in `maker_exit_policy.py` over 71 profit exits with a
workable spread: "rest T seconds, then cancel and cross at the then-current
price" was **worse than crossing immediately at every T tested** — −$8.69 at
60s. The price drifts while you wait and you pay the fee anyway, so the timeout
is where the loss comes from, not the resting. An earlier `maker_fill_rate.py`
estimate of +2.7¢/exit was wrong for the opposite reason: it scored unfilled
rests as zero change rather than as a later, worse cross.

So a rest has no expiry. If it never fills the position stays open and the
ladder keeps running over it — the stop and `time_forced_no` tiers are still
live underneath, so nothing can get stuck, and worst case the contract settles,
which is free. The order is also **pegged, not parked**: while the profit rule
keeps firing, `sell()` rewrites the limit one tick inside the current bid every
tick, so it tracks the market instead of going stale.

### The fill test is deliberately conservative

`try_maker_fill()` fills only when the standing bid on our side reaches our
price — someone came to us. A real resting order can also be hit by a taker
crossing the spread without top-of-book ever printing there, so this
**undercounts** fills. That is the safe direction: a maker simulation that
flatters itself silently inflates every paper result that follows it, which is
worse than the fee it is trying to save. Expect live maker fills to beat what
paper records here, not the reverse.

### Scope

`_C.PAPER_TRADING` only. Live Kalshi orders are all IOC today; there is no GTC
order plumbing yet, so enabling this for real money needs a resting-order path
and cancel-on-fill reconciliation first. Pinned by `test_maker_exit.py`
(32 checks), including that `MAKER_EXIT_ENABLED = False` restores the previous
crossing behaviour exactly.

## MAKER_EXIT_TICKS_INSIDE

`1`. Ticks better than the standing bid to rest at. One tick is the smallest
improvement that puts us ahead of the queue at a price better than crossing.
Larger values ask for more and fill less often; the fee saved is the same either
way, so the extra ticks are pure fill-rate risk with no fee benefit.

## MAKER_EXIT_REASONS

An **allowlist** of the exit reasons permitted to rest. Everything else crosses.

### Why an allowlist and not a token test

The first implementation asked whether `reason` contained any of `stop`, `time`,
`near_zero`, `failed`, `forced`. That is a blacklist, which makes **resting the
default**: every exit reason it does not happen to name leaks onto the maker
path silently.

The 08-12 → 09-26 replay caught it. `no_catastrophe 🛑` — the -65% catastrophe
floor, the single hardest stop in the ladder — contains none of those tokens, so
it **rested at a limit**, logged as `no_catastrophe 🛑 (maker)` for -$6.38.
`boundary_risk ⚠️` was the same latent bug: it fires only when
`pnl_pct <= BOUNDARY_RISK_MIN_LOSS`, i.e. only ever underwater, and it simply did
not fire in that window.

Inverted, the failure mode inverts with it. An exit tier nobody classified now
crosses, which costs one taker fee. The blacklist's failure mode was leaving a
stop unfilled, which costs the position.

`test_maker_exit.py` scrapes every `reason=` string out of `positions.py`,
`portfolio.py` and `app.py` and asserts each loss-driven one is absent from the
allowlist, so a new exit tier cannot leak in unnoticed. It also fails on a dead
allowlist entry that no longer exists in the code.

### What may rest, and why

`misprice_captured`, `edge_gone`, `gamma_lock`, `peak_giveback`, `scalp_lock`,
`momentum_locked`, `profit_extracted`, `snipe_lock`, `near_settlement`,
`mega_profit`. All are profit locks — the position is up and the only question
is the price we leave at.

`near_settlement 🏆` is on the list deliberately even though it is time-critical:
it fires on `bid >= BID_EXIT_THRESHOLD`, a near-certain win, so an unfilled rest
settles at $1 for free. Crossing there pays a fee for something settlement
would have handed us.

`misprice_time 💰` is a profit capture but is NOT on the list. It fires inside
`hours < 0.08`, and if a rest goes unfilled in the last five minutes a reversal
turns a locked profit into zero. Locking it is worth the fee.

### Measured effect

Same window, same config, `MAKER_EXIT_ENABLED` the only difference:

| | cross | rest | delta |
|---|---|---|---|
| NET | -$10.89 | -$2.82 | +$8.07 |
| taker fees | 2.51% of notional | 1.83% | -0.68pp |
| gross | +$31.74 | +$27.73 | -$4.01 |
| net win rate/trip | 62.9% | 75.8% | +12.9pp |

Gross falling is expected: an unfilled rest runs to settlement instead
(`expired_settled`, 35 trades / +$40.14, present only in the maker run), trading
a slightly worse gross price for a zero fee. The win-rate jump on a flat gross
win rate is the `ceil()` in the fee — a small win is wiped out entirely by the
exit fee, and removing it converts scratches into wins.

Still net negative and still not significant (one-sided bootstrap p = 0.537).
Fees at 1.83% remain larger than gross edge at 1.66% of notional.

## BOUNDARY_NO_ZSCORE_MIN (re-tested 2026-09-27)

Raising it above `1.00` does not survive correction.

**Back to 1.00 on 2026-11-11, ending the 0.80 paper trial.** The trial ran
2026-11-08..11-11, too short to judge on its own. On the 72-day replay 0.80 nets +$15.69 against +$26.71 at
1.00, with fewer up days (35/63 vs 38/62), fewer positive 7-day windows (60% vs
69%) and a deeper drawdown (−$19.04 vs −$16.15).

**PAPER TRIAL at 0.80 from 2026-11-08, for trade count, not profit** (ended,
see above). Reset to 1.00 before any live run. The 57 trades only 0.80 admits were −$0.63 net
(ROC −0.13%, CI [−$31, +$27], p=0.99); the −$10 below is the 10 baseline trades
worth +$8.31 that they displace. Forward tests of the 1.00 baseline must now set
the value explicitly, since replay reads this constant.

**Lowering it to 0.8 also loses (2026-11-07).** 72-day paired replay,
08-12..10-23, official settlement: 309 entries vs 262, net +$15.53 vs +$26.55,
Δ −$10.34, CI [−$42, +$18], p=0.51. Gross margin 3.03% → 2.46%;
`time_forced_no` 46 → 57. See BOUNDARY_NO_MIN_NET_EDGE for the gate funnel.

Sliced 194 replay round trips (08-12..09-26) by |z| at entry. The best-looking
cut, |z| in [2.0, 2.5), is +$16.68 on 33 trips (+$0.505/trip) at an uncorrected
one-sided p of 0.0386. It fails three ways:

**Max-statistic permutation p = 0.1764.** Twelve cuts were scanned (eight floors,
four bands) and the winner reported. Shuffling the z labels and re-running the
whole scan gives a best cut of +$14.52 median and +$30.40 at p95 — the observed
+$22.61 is unremarkable against that. The uncorrected p was 4.6x too optimistic.
This is the same error that produced the retracted compression-gate result.

**Not monotone.** Per-trip net across bands: -0.104, -0.142, **+0.505**, -0.215
for 1.0-1.5, 1.5-2.0, 2.0-2.5, 2.5+. A real edge does not reverse at the extreme.

**21 day-clusters**, below the MIN_CLUSTERS=30 bar for quoting an interval.

### The "RANGING at high z" idea is structurally unavailable

`RANGING` is the `else` branch of `RegimeEngine.detect`. A bar with
`abs(z) > REVERT_ZSCORE` (1.5) and `abs(accel) < 0.001` is classified
`REVERTING`, and `find_boundary_no` already accepts
`r in ("RANGING", "REVERTING")`. So a RANGING bar at |z|>=2 is high-z *and
accelerating* — an early trend that has not yet strung together `TREND_BARS`
consecutive bars. It is 2.3% of RANGING bars.

From 991,232 September regime samples:

| | share of time | |z|>=2 within regime |
|---|---|---|
| \|z\| >= 1.0 (live gate) | 55.0% | — |
| \|z\| >= 2.0 | 14.1% | — |
| RANGING | | 2.3% |
| REVERTING | | 45.8% |
| TRENDING | | 17.8% |

There is no candidate set hidden behind the z floor; the high-z opportunity is
already in scope through REVERTING.

### Regime split, also noise

RANGING -$11.87 (118 trips, 38 clusters, p=0.558) vs REVERTING +$9.05 (76 trips,
33 clusters, p=0.553). Paired within-day, REVERTING - RANGING is +$0.354/trip,
95% [-0.183, +0.906], p=0.204, 18/32 days. The sign is opposite to the earlier
"RANGING is the only positive regime" finding, but at p=0.204 that weakens
confidence in it rather than replacing it. TRENDING is untouched — the gate
excludes it, so this sample contains none.

## TIME_FORCED_NO_HOURS

Stays at `0.03` (1.8 minutes). Disabling it looks like a large win and does not
survive inspection.

### 2026-10-15 — re-measured on Kalshi's official settlement (commit fe83aac)

Everything below this block was settled by the replay from **recorded spot at
close_time**. Kalshi settles on its averaged index, and the two disagree near a
band edge — which is exactly where a buzzer-dumped position sits. On the 42
baseline `time_forced_no` positions, holding to expiry was worth -$46.86 under
the spot rule and **-$78.50** under the official results: the buzzer dump beats
holding there, the opposite of the original finding. The replay now settles on
official results (cached in `recordings/official_settlements.json`).

08-12..10-14, 54 day-clusters, official settlement throughout:

| | entries | net | fees | daily SD | worst day | worst 5 days |
|---|---|---|---|---|---|---|
| current ladder | 245 | **+$32.44** | $39.30 | $3.90 | -$11.92 | -$16.15 |
| hold, catastrophe floor only¹ | 226 | +$63.72 | $29.64 | $8.12 | -$21.71 | -$42.20 |
| hold, stop kept² | 225 | +$70.62 | $33.85 | $8.02 | -$22.47 | -$53.75 |

¹ `--edge-gone-ratio 0 --no-stop 9 --time-forced-hours 0`
² `--edge-gone-ratio 0 --time-forced-hours 0`

    hold vs ladder        +$31.28  95% CI [-$75, +$140]  p=0.56  32/53 days
    hold+stop vs ladder   +$38.18  95% CI [-$70, +$145]  p=0.48  32/53 days

**Not shipped.** Both point estimates are positive and neither is close to
significant, and the shape is the familiar one: the three best days are
+$53 / +$53 and the other 51 days sum to -$22 / -$15. Risk roughly doubles
(daily SD 3.9 → 8.0, worst 5-day run -$16 → -$43/-$54). Holding also costs
~20 entries, because a held position keeps its slot and its cash.

Note the baseline itself moved: the current ladder is +$32.44 on official
settlement, not the +$20.22 the spot rule reported.

### The headline

Same window, same config, only this threshold varied:

| | NET | on capital | win rate | fees |
|---|---|---|---|---|
| 0.03 (current) | -$2.82 | -0.56% | 76.3% | 1.83% of notional |
| 0.015 | -$2.82 | -0.56% | 76.3% | 1.83% |
| disabled (<=0) | **+$14.21** | **+2.84%** | **85.9%** | **1.54%** |

Disabling it flips the strategy positive. Paired over 39 days the delta is
+$17.13 (+3.43% on capital).

### Why it is not shipped anyway

**One day is the entire effect.** Median day delta is +$0.020. The three best
days are +$31.44 and the other 36 are **-$14.31** — negative. 2026-09-15 alone is
+$17.46, and 09-15 was already identified as `time_forced_no`'s worst day
(-$13.63 over 4 trades). This is one bad day recovered, not an edge. Contrast
MAKER_EXIT_ENABLED, where the median day was +$0.380 and the trimmed mean was
*double* the raw total; that is what a real effect looks like from this angle.

**Sign test 20/30 days, p=0.0987.** Weaker than maker exits (28/38, p=0.0051)
despite a larger dollar figure. Bootstrap on the sum: p=0.57, 95%
[-$38.86, +$76.77].

**Risk goes up materially.** Removing an exit means full binary settlement
exposure:

| | force_dump | hold_to_settle |
|---|---|---|
| per-day SD | 4.437 | 5.589 |
| MC drawdown p95 | $47.30 (9.5%) | $57.89 (11.6%) |
| P(down 10% of capital) | 0.3% | 1.4% |

A 4.7x increase in the chance of a 10% drawdown, to buy an effect that is one
day wide.

### The mechanism is real even though the result is not

A PREDICTION MADE AND MISSED, recorded because the reasoning was wrong in a way
worth keeping. The expectation was that disabling the rule would be WORSE: a NO
position down at the buzzer is one whose NO price fell, so YES is winning, so the
band likely contains spot, so it settles at $0 and salvaging the bid must beat
holding.

The win rate moving 76.3% -> 85.9% falsifies that. Those positions recovered more
often than the buzzer bid implied. Two things the argument missed: the final 1.8
minutes is a thin, wide book, so the "salvage" sells at a distressed discount;
and it pays a taker fee to do so, where settlement is free. Fees fall 1.83% ->
1.54% of notional when the rule is off.

So the direction of the mechanism is sound and survives this sample being
inadequate. It is worth re-testing on more data rather than dismissing. What it
does not support is a config change on 39 days and one decisive day.

Also note 0.015 is indistinguishable from 0.03: this is not a threshold to tune,
it is a rule that either exists or does not.

### Not coupled to the `fresh` boundary

`positions.py` has a separate `hours >= 0.03` inside the `fresh` test that gates
MIN_HOLD. It means "not in the final scramble", a different question from when to
dump, and is deliberately left hardcoded so sweeping this constant does not move
MIN_HOLD's boundary as a side effect.

## BOUNDARY_NO_VALIDATE_BOOK — measured drop rate

Measured 2026-09-28 with `book_drop_rate.py` over 09-10..09-26, replaying
app.py's validation block against the recorded order book. 896 candidate checks,
230 distinct contracts.

    DROPPED            577 / 896   (64.4% of checked)
    survived           319 / 896   (35.6%)
    reason             both=455   net_edge=118   ratio=4

    distinct contracts ever proposed          230
                       ever survived the book  99  (43%)
                       killed outright        131  (57%)

**57% of distinct opportunities are phantom.** 13.5 contracts proposed per day
collapse to 5.8 real ones, which reconciles with the replay's 4.5 entries/day
once MAX_POSITIONS and cooldowns take their cut.

### The bias is one-directional, as designed for

    LADDER BID minus BOOK BID
      mean +0.0275   median +0.0200   p90 +0.0700   max +0.1900
      ladder ABOVE the book  68.0%
      agreed exactly         25.4%
      ladder BELOW            6.6%
      among DROPPED candidates: mean +0.0436, median +0.0400

This is the adversarial selection app.py:250 warns about, quantified.
`overprice_r = yes_bid / true_prob`, so a stale-high bid inflates the ratio on
exactly the contracts that then fail at buy time. Dropped candidates carry a
4.4c mean gap against 2.75c overall: the worse the staleness, the more likely a
contract is selected AND the more likely it is then killed. Ranking without this
gate is ranking by which quote is most stale.

### net_edge is the binding gate, not the ratio

`ratio` alone failed 4 times out of 577. `BOUNDARY_NO_MIN_NET_EDGE` does
essentially all the rejecting. Tune that one if the entry rate ever needs
changing; `BOUNDARY_NO_OVERPRICING_MIN` is nearly inert at the validation step.

### The live log is accurate — an earlier claim here was wrong

app.py only prints `📕 N candidate(s) dropped on the book` when
`_dropped and not _checked`, so it looked like partial drops would be silent. In
practice there is ~1 candidate per scan (896 checks across 885 scans), and the
split is 566 all-dropped against **1** partial. The dashboard line reports
essentially every scan that lost a candidate.

### Not a defect

Nothing here is a bug to fix. The gate is measuring how much of the advertised
ladder is real, and filling against depth that is not there is what produced the
pre-gate YES book. The finding is that the true opportunity set is about half
what the ladder shows.

## Why the wing keeps getting declined — measured 2026-10-02

`wing_decline_rate.py` over 09-10..09-26, attributing each decline to the first
gate in `Portfolio.buy` that refuses. 885 ticks where a BOUNDARY_NO candidate
existed.

    no occupied band on the ladder   202  (22.8%)   -> no wing possible

    of the 683 attempts that FOUND a band:
      depth  (BUY no depth)          282  (41.3%)
      edge   (true - ask < MIN_EDGE)  91  (13.3%)
      PASS   (would buy)             310  (45.4%)

    distinct wing contracts: 183 seen, 76 ever buyable (42%)

### Depth is the main cause, but it is a 2.4c miss, not missing liquidity

    quoted YES ask            $0.327
    NO bid NEEDED             $0.673   (= 1 - ask)
    best NO bid PRESENT       $0.649   median $0.650   max $0.810
    -> effective YES cost     $0.351   against a $0.327 limit
    book-implied minus ladder ask:  mean +0.024, median +0.020
    declines with an EMPTY NO book: 1 of 282 (0%)

Buying YES matches resting NO bids at (1 - no_price), so a $0.327 ask needs
$0.673 resting. The book holds $0.649 — two or three ticks short. This is the
same one-directional ladder staleness `book_drop_rate.py` measured on the NO leg,
landing on the wing.

### Nothing to fix: the declines are protective

Set the 2.4c gap against what the wing is worth (WING_ENABLED above, 949
observations across 187 expiries):

    $0-100 band   implied 0.259   realized 0.263   gross +0.005   NET -0.014
    clustered by expiry: -0.0276/$1, 95% CI [-0.0526, -0.0006]

Gross edge is +0.5c and net after fees is -1.4c. Filling a depth-declined wing
means paying 2.4c above the quote on that, taking roughly -1.4c to -3.8c per
contract. Every depth decline is a trade we should not want at the price the book
actually offers. Do NOT widen the limit, relax MAX_SPREAD, or pay up to raise the
wing fill rate.

### A WRONG DIAGNOSIS THIS REPLACES, and the log line that caused it

On 2026-09-26 wing declines were blamed on a hollow NO book — "resting bids only
at 1-3c, effective YES cost 97-99c against a 0.34-0.42 limit". That is wrong by
an order of magnitude. The real best bid averages $0.649 and only 1 decline in
282 had an empty book.

The error came from the diagnostic itself. `buy()` printed
`no_levels={no_levels[:3]}`, and those levels are sorted ASCENDING by price, so
the first three are the WORST bids on the book — typically 1-5c. A real book
reads `first3=[[2.0,'80.00'],[4.0,'80.00'],[5.0,'100.00']]` while its best bid
sits at the END at 79c. `_walk_book` walks best-price-first and was always
finding the real level; only the log lied. It now prints the best bid, the
implied YES cost, the limit and the level count.

## Entry capacity on the current configuration — measured 2026-10-02

`entry_capacity.py` over 09-10..09-26. For every BOUNDARY_NO candidate whose
price survives book validation, walks the recorded book exactly as `buy_no` does
and finds the largest size that fills COMPLETELY at our own limit. One sample per
contract per minute, so repeated 2s ticks cannot make a few moments look like
depth. 130 priced-good moments.

    fills at least 1 contract      127  (97.7%)
    fills  10 fully                116  (89.2%)
    fills  50 fully                108  (83.1%)
    fills 100 fully                 95  (73.1%)
    fills 250 fully                 46  (35.4%)
    fills 500 fully                 10  ( 7.7%)

    largest FULL fill at our limit:  median 100   mean 151   p75 250
      as notional:                   median $84   mean $122  p75 $198

Independently reproduces the earlier ~100-contract / ~$85-per-position capacity
figure by a different method.

### Depth is not the binding constraint — MAX_TRADE_PCT is

Live trades since 09-20 average **8.1 contracts, $5.82 notional**, pinned near
$9.5 by `MAX_TRADE_PCT = 0.025` and `KELLY_CAP = 0.025` on $500. Against a median
$84 of available depth that is about **11% utilisation, roughly 8.8x headroom**.

### Why that headroom must stay unused for now

The round-trip fee rate is flat in size — the `ceil()` only amortises slightly:

    N=8    2.56%      N=100   2.50%
    N=12   2.56%      N=250   2.49%
    N=50   2.51%      N=500   2.49%

So scaling multiplies gross and fees alike and NET scales roughly linearly,
keeping its sign. At the current measured net of -0.56% of capital (43-day
replay, maker exits on), taking the full 8.8x turns a -$2.82 result into about
**-$24.82** over the same window.

Capacity is therefore ready and not the blocker. Raise `MAX_TRADE_PCT` only once
net is reliably positive — the depth will still be there.

## The number to watch: maker share, break-even ~65%

Noted 2026-10-02, 8 live round trips after maker exits shipped.

The 43-day A/B gives two anchor points for the round-trip fee rate: 2.51% of
notional at 0% maker fills, 1.83% at the 52% the replay modelled. Against a
measured gross edge of 1.66% of notional:

    maker share     fee rate    vs gross
         0%           2.51%      +0.85pp
        52%           1.83%      +0.17pp   <- replay -> net -0.56%
        65%           1.66%       0.00pp   <- BREAK-EVEN
        88%           1.36%      -0.30pp   <- live so far
       100%           1.20%      -0.46pp

**Live is filling at 88% (7 of 8) against the replay's 52%.** That is the
deliberately conservative fill test in `try_maker_fill` behaving as predicted: it
only fills when the standing bid REACHES our price, while a real resting order is
also hit by takers crossing the spread without top-of-book printing there. Paper
was always expected to understate this.

### Why maker share and not P&L

Maker share is a near-deterministic mechanism with one observation per trade, so
it converges fast: 7/8 is 88% +/- 11.5pp (1 SE) and its interval's lower edge sits
ON 65%, which is suggestive and not established. At ~54 round trips (~12 days at
4.5/day) the interval tightens to roughly [79%, 97%] and clears break-even
cleanly.

P&L over the same 8 trades says nothing: 8 wins in 8 is a 10.9% event at the
measured 76% win rate, and +$4.55 is +0.77 SD against an expectation of
-$0.12 +/- $6.04. Establishing +$0.569/trip directly would need ~54 trips too, but
through a fat-tailed payoff rather than a binomial — maker share gets there on
the same sample with far less variance.

**Falsifiable:** if maker share settles below 65% over the next ~50 round trips,
the replay's -0.56% stands and nothing has changed. If it holds above, net is
positive for a reason that has nothing to do with forecasting.

## Is this scalable to $1,000+ positions? No. Ceiling is ~$164.

`size_slippage.py`, 09-10..09-26, 130 priced-good entry moments. Measured as
SLIPPAGE, not fill rate: walking deeper always fills eventually, at a worse
price, and the whole gross edge is 1.66% of notional while ONE CENT on a $0.78
contract is 1.28%. Size is limited by what you pay for it, not by whether depth
exists.

    target  contracts  fills  slip    slip%   net@maker  net@taker
    $   85       109    100%  0.00c   0.00%     +0.30%     -0.85%
    $  250       321    100%  0.49c   0.63%     -0.33%     -1.48%
    $  500       641     95%  1.94c   2.43%     -2.13%     -3.28%
    $1,000     1,282     67%  4.43c   5.43%     -5.13%     -6.28%
    $2,000     2,564     33%  6.12c   7.36%     -7.06%     -8.21%
    $5,000     6,410      9%  6.93c   8.64%     -8.34%     -9.49%

A $1,000 position costs 5.43% of notional in slippage against 0.30% of available
margin — **18x the entire headroom** — and fully fills only 67% of the time.

### Break-even size depends entirely on the maker share

    size     slip%   net @89% maker   net @52% maker
                     (live, 9 trips)  (replay, 39 days)
    $   10   0.00%        +0.30%           -0.17%
    $   85   0.00%        +0.30%           -0.17%
    $  150   0.25%        +0.05%           -0.42%
    $  250   0.63%        -0.33%           -0.80%
    $1,000   5.43%        -5.13%           -5.60%

    at 89% maker (live):   break-even ≈ $164/position
    at 52% maker (replay): NEGATIVE AT ANY SIZE
    current live sizing:   ~$9.50/position

Slippage is flat to about $85 — the top of book absorbs it — then rises fast.
So the ceiling is not set by liquidity drying up but by the margin being thin
enough that a fraction of a tick erases it.

**The strategy has ~17x of size headroom ($9.50 -> $164), not 100x.** And that
headroom exists ONLY if the 89% live maker share holds; at the replay's 52% there
is no profitable size at all, which is the same thing the maker-share break-even
of ~65% says from the other direction.

### What this does not say

Scaling the STRATEGY is not scaling the ACCOUNT. `MAX_POSITIONS = 4` and ~4.5
entries/day cap deployed capital independently of position size. At the $164
ceiling and 4 slots that is ~$650 of simultaneous exposure, whatever the account
holds.

The measurement is OPTIMISTIC BY CONSTRUCTION: it assumes our order does not move
the market, every resting contract is reachable, and queue position does not
matter. All three are false in our favour, so the true ceiling is below $164.

## NO_EDGE_GONE_MIN_GAIN re-tested 2026-10-05 — stays 0.0

Re-run because the August revert was measured BEFORE maker exits existed, and
the note above says to re-derive from `quotes` before touching it. The replay now
resolves settlement from `quotes`. Hypothesis under test: positions bought near
$0.78 should ride to $0.98-0.99 (20-25c/contract) instead of exiting at +2c.

Same window, same config, only this constant varied:

    min_gain        NET      ROC    win%  maker%  fees%    gross
    0.0  (current) -$2.82  -0.56%  76.3%    52%   1.83%  +$27.73
    0.20          -$28.75  -5.75%  65.8%    13%   2.31%   +$7.95
    0.25          -$31.96  -6.39%  65.3%     6%   2.38%   +$5.68

**Holding for the big move is ~10x worse.** Three things break together:

    tier                 0.0   0.20   0.25
    edge_gone (maker)    101     24     11
    expired_settled       35     10      4
    time_forced_no        34    129    152
    misprice_failed       13     19     19

1. THE MAKER PATH DISAPPEARS. `edge_gone` is the tier that rests and pays no fee.
   Gating it on a large gain stops it firing, and the positions fall through to
   `time_forced_no`, which CROSSES at full taker fee: 34 -> 152 trades. Maker
   share 52% -> 6%, fee rate 1.83% -> 2.38% of notional. The free exit is traded
   for the expensive one.

2. GROSS P&L ALSO FALLS, +$27.73 -> +$5.68. This is what refutes the thesis
   directly: if those contracts did run to 98-99, holding would capture more
   gross even while paying more fees. It captures less. Positions up 2-3% do not
   reliably reach 25%; they give it back.

3. WIN RATE DROPS 76.3% -> 65.3%. Waiting converts winners into losers.

So 2c is roughly where the edge actually is. `edge_gone` sells CONVERGENCE, not
profit — it fires when model and market stop disagreeing, and that disagreement
is small and short-lived. The 20-25c outcome exists but lies on the settlement
path, reachable only by holding through the buzzer, which costs more than it
pays.

Independently reproduces the August "-$52 to gate it" result, with the mechanism
now visible, and worse than before precisely BECAUSE maker exits made the early
exit free.

Curve covered: 0.0, 0.20, 0.25 (0.10 cancelled mid-run). Monotone across the
three.

## NO_TARGET_PRICE — measured 2026-10-05, stays None

Added because the ladder had NO tier that sold near certainty: NO_PROFIT_CAPTURE
is an 80% GAIN, unreachable for any entry above $0.56 against a $1.00 cap, and
measured entries run $0.70-$0.84. The hypothesis was that NO positions bought at
$0.75 are tails being sold, likely to settle at $1.00, and should be ridden to
$0.95-0.99 rather than exited at +2c.

Two configurations, same window:

                              NET      ROC   win%  maker%   gross
    baseline (no target)   -$2.82   -0.56%  76.3%    52%  +$27.73
    t95   target + edge_gone -$0.79  -0.16%  75.6%    64%  +$30.55
    t95ride target, edge_gone
            OFF, stop 0.65 -$16.98   -3.40%  66.0%    34%  +$19.94

### The tier performs, but the performance is selection

    target_price 🎯 (maker)   39 trades  +$53.48  avg +$1.37
    edge_gone ✅   (maker)    87 trades  +$56.93  avg +$0.65

+$1.37/trade is 2.1x edge_gone, which reads as the best tier in the ladder. It is
not marginal value. Those trades came from somewhere:

    edge_gone        101 -> 87   (-14, were earning +$0.65 each)
    expired_settled   35 -> 24   (-11, were earning +$1.15 each, FEE-FREE)
    target_price       0 -> 39

It is mostly harvesting trades that were already winning. Net of what they would
have earned anyway the gain is small, and on most days negative.

### Paired and shape tests, both negative

    Delta +$2.03   95% [-$13.87, +$25.53]   two-sided p=0.9304
    Days better 6/39, WORSE 13, unchanged 20
    Sign test 6/19 better, p=0.1671 — pointing the wrong way
    median day +0.000; 3 best days +$11.33, other 36 days -$9.30
    trimmed mean -$0.120/day -> -$4.69 over 39 days
    09-18 alone is +$9.36, i.e. the entire result

Same signature as the buzzer-dump result: a headline carried by one day, a
median of zero and a negative trimmed mean.

### What survives

The MOVE IS REAL. With the stop loosened in t95ride, target_price fired 65 times
instead of 39 at +$1.58 each — positions genuinely do trickle toward $0.95 when
not stopped out first. What fails is the economics of reaching it: silencing
edge_gone sends 115 trades to the buzzer for -$89.56 and drops maker share to
34%.

t95 is also the CLOSEST any configuration has come: -0.16% against the baseline's
-0.56%, with maker share at 64%, essentially on the ~65% break-even. Unlike the
|z| floor or the buzzer dump it is not structurally broken, only unproven on 39
days. Re-test at 80+ days before discarding.

Default stays None. The knob and the `target_price` tier remain in place.

## NO_EDGE_GONE_MIN_BID

**Added 2026-11-30, REJECTED at 0.94. Default None.** `edge_gone` may not sell
below this NO bid.

Lead (live paper trips since 09-01, official settlement, kdb/queries/20): edge_gone
exits sold at 0.907 on average while those NOs settled as winners 95.6% of the time
(−$67.6 vs holding, t_days −1.98). All of it came from exits below 0.94 (83 trades,
−$63).

Paired replay 08-12..11-29, 88 days (.replay_out/eg_base vs eg_bid94, book-priced,
official settlement): **+$8.72, 95% CI [−$52.87, +$74.76], p=0.81**; better on 35
days, worse on 45; halves −$4.87 / +$15.82. Mechanism is the old MIN_GAIN failure:
blocked positions fall through to `time_forced_no` (107 → 236 trades) and cross the
buzzer book; maker share 45% → 24%, fees +$20. The live gap was real per trade but
the policy that harvests it hands most of it back in fees and timing.

## BOUNDARY_NO_SKIP_DIST

**Added 2026-11-30, REJECTED at (100, 125). Default None.** Skip BOUNDARY_NO
candidates whose near edge is this many $ from spot.

Lead (live trips, kdb/queries/22): NO trades $100–125 from the band lost −$48.5
over 54 (t_days −3.04), negative in both halves.

Paired replay, same window (eg_base vs eg_skip100): **−$26.73, 95% CI [−$56.21,
+$2.60], p=0.073; sign test 22 better / 39 worse, p=0.040**; both halves negative
(−$14.11 / −$10.39). The 109 trades the skip removes made +$21.49 on replay (NO won
91%). The live −$48 was ~50 trades of noise; the full signal population says the
$100–125 entries are among the profitable ones.

## NO_STOP_SKIP_MINS

**Added 2026-12-02, UNDER TEST. Default None.** Inside this many minutes of the close
the NO stop (misprice_failed) neither arms nor fires; the catastrophe floor and
time_forced_no (TIME_FORCED_NO_HOURS, ~1.8 min) still apply.

Lead (live trips, kdb/queries/28_stop_vs_hold.sql): stops fired with <5 min left cost
−$13.50 vs holding over 21 trades; the stop overall is neutral (+$7.95/42, t 0.24).

Paired replay 08-13..11-29, 87 days (.replay_out/eg_base vs stopskip5, book-priced,
official settlement): **+$11.13, 95% CI [+$1.75, +$23.54], p=0.0075; 14 days better,
3 worse, sign test p=0.013.** BUT: 12 of 18 "blocked" stops were post-close relabels
($0); the money is 5 trades (+$7.35; stop ~.53 → buzzer ~.75 on 4 of 5) plus +$3.78
knock-on. Half 1 $0.00 / half 2 +$11.13 — every changed trade is 10-16 or later.
Direction agrees with live; evidence is thin. Candidate for a paper trial at 5.
Queries: kdb/queries/29_stop_skip.sql, 24_replay_compare.sql.

**Paper trial started 2026-12-03: set to 5** (was None). Judge it on live trades with
`kdb/queries/28_stop_vs_hold.sql`: NO positions that hit −40% inside the last 5 min now
ride to the buzzer/settlement instead of stopping. Revert to None if those lose more
than the stops they replaced would have.
