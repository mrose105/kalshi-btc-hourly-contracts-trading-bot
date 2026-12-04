from . import config as _C
from .config import (
    MAX_HOURS, MAX_OTM_B, MAX_OTM_T, MIN_HOURS, MIN_RANGE_BOUNDARY_BUFFER,
    NO_CASH_MIN_PCT, NO_DIST_MAX, NO_DIST_MIN, NO_HOURS_MAX, NO_HOURS_MIN,
    NO_TRUE_PROB_MAX, NO_YES_ASK_MAX, NO_YES_ASK_MIN, TIME_EXIT_MINS,
    SNIPE_MAX_ENTRY_PRICE, SNIPE_MIN_EDGE_RATIO, SNIPE_MIN_ENTRY_PRICE, STRIKE_CLUSTER_DIST,
    BOUNDARY_NO_OTM_MIN, BOUNDARY_NO_OTM_MAX,
    BOUNDARY_NO_HOURS_MIN, BOUNDARY_NO_HOURS_MAX,
    BOUNDARY_NO_YES_ASK_MIN, BOUNDARY_NO_YES_ASK_MAX,
)
# MIN_EDGE and MIN_EDGE_COMPRESSION intentionally NOT imported as local names —
# read via _C.MIN_EDGE so that run_backtest()'s C.MIN_EDGE = override takes effect.
#
# NO_OVERPRICING_MIN, BOUNDARY_NO_ZSCORE_MIN and BOUNDARY_NO_OVERPRICING_MIN
# get the same treatment, for the same reason, after the same bug actually
# bit: `from .config import NO_OVERPRICING_MIN` binds a name-local snapshot
# at import time, so kalshi_btc_backtest.py's `C.NO_OVERPRICING_MIN = thr`
# (mutating the module attribute mid-process, exactly like the MIN_EDGE
# override above) silently did nothing here — every threshold in
# sweep_no_thresholds()'s 7-value grid produced byte-identical trades
# (2026-08-03, see docs/QUANT_STANDARDS_AUDIT.md). BOUNDARY_NO_ZSCORE_MIN and
# BOUNDARY_NO_OVERPRICING_MIN have no override path in the backtest today,
# but they're the exact same import shape and are named in that same doc's
# priority list as parameters that still need a real out-of-sample sweep —
# fixed pre-emptively so that future sweep doesn't silently no-op the same way.

def _cluster_dist(contract: dict | None = None) -> float:
    """Minimum strike separation, adapted to the grid Kalshi actually listed.

    Kalshi does not always list the hourly on a 100-wide grid. Measured over
    ~700k recorded market-observations, 97% of bands are 100 wide but 3% are
    250 — and it varies by WINDOW, not by time to expiry: 26AUG2514/15/16 were
    each 186 markets at 100 wide, while 26AUG2517 was 78 markets at 250 wide
    for its whole life, from 4 hours out to expiry. Coverage is held roughly
    constant (186x100 ~ 78x250 ~ $19k) and the grid is chosen per window.

    A fixed 150 is 1.5 bands on the 100 grid — it blocks the adjacent strike,
    which is the entire point. On a 250 grid adjacent strikes are 250 apart, so
    150 can NEVER fire and the control silently disappears. That is the exact
    failure it was added for: 2026-07-07, four RANGE positions opened within
    two minutes on adjacent strikes (62550-62850), then one breakout busted all
    four at once and filled every slot with dead positions.

    So this gate scales with band width, because its job is "which band in the
    ladder", not "how far will spot travel". The sigma-based distance gates
    (BOUNDARY_NO_OTM_*, BOUNDARY_RISK_DIST, TIME_EXIT_NEAR_DIST) deliberately
    stay in dollars: a $250 move is a $250 move whatever grid it is priced on,
    and scaling those would change the risk profile rather than relabel it.

    Falls back to the configured constant when the contract carries no band
    geometry, so nothing changes for callers that never had it.
    """
    base = STRIKE_CLUSTER_DIST
    if not contract:
        return base
    lo, hi = contract.get("low"), contract.get("high")
    if lo is None or hi is None:
        return base
    width = abs(float(hi) - float(lo))
    if width <= 0:
        return base
    # 1.5 x width reproduces the calibrated 150 exactly on the 100 grid.
    return max(base, 1.5 * width)


def _clustered(ticker: str, strike: float, existing: dict,
               contract: dict | None = None) -> bool:
    """True if `ticker` (in the same expiry window, i.e. same ticker prefix
    minus the strike suffix) has a strike within the cluster distance of an
    already-open position. Prevents filling every MAX_POSITIONS slot with
    correlated same-direction bets that a single BTC move busts together."""
    limit = _cluster_dist(contract)
    exp_key = ticker.rsplit("-", 1)[0]
    for tk, pos in existing.items():
        if tk.rsplit("-", 1)[0] != exp_key:
            continue
        other_strike = pos["contract"].get("strike", 0)
        if abs(other_strike - strike) < limit:
            return True
    return False

# ─────────────────────────────────────────────
# SIGNAL ENGINE
# ─────────────────────────────────────────────
class SignalEngine:
    def __init__(self, dist, use_market_posterior: bool = True):
        self.dist = dist
        self.use_market_posterior = use_market_posterior

    def _posterior(self, c: dict, spot: float, vol: float, regime: dict) -> dict:
        if not self.use_market_posterior:
            prior = self.dist.true_prob(c, spot, vol, c["hours"], regime)
            return {
                "prior_prob": prior,
                "market_prob": None,
                "true_prob": prior,
                "market_weight": 0.0,
            }
        return self.dist.posterior_prob(
            c, spot, vol, c["hours"], regime,
            bid=c.get("bid"), ask=c.get("ask"),
        )

    def find_best(self, spot, vol, regime, ladder, existing,
                  vol_term=None) -> dict | None:
        """
        vol_term: optional KalshiVolTerm — when provided, adds a vega-weighted vol-edge
        boost to contracts at expiry windows where Kalshi's lag is largest. This ranks
        contracts by actual arbitrage edge (vol-space × vega) rather than prob-space alone.
        Live bot passes None (unchanged); backtest passes a fitted KalshiVolTerm.
        """
        vol_comp  = regime.get("vol_compression", False)
        if _C.TRADE_ONLY_COMPRESSION and not vol_comp:
            return None
        use_t     = regime["use_t"]
        direction = regime["direction"]

        # During vol compression Kalshi's lagged model overestimates vol →
        # RANGE contracts are structurally cheap → lower edge bar + allow wider OTM
        # During normal/high vol: tighten OTM gate to avoid directional lottery tickets
        eff_min_edge = _C.MIN_EDGE_COMPRESSION if vol_comp else _C.MIN_EDGE
        otm_gate     = MAX_OTM_B if vol_comp else 50   # non-compression: only $50 OTM max

        best_edge = eff_min_edge
        best      = None

        for c in ladder:
            if c["ticker"] in existing:
                continue
            if _clustered(c["ticker"], c["strike"], existing, c):
                continue
            if c["hours"] < MIN_HOURS or c["hours"] > MAX_HOURS:
                continue
            ctype = c["type"]
            if use_t:
                if ctype == "ABOVE" and direction == "DN":
                    continue
                if ctype == "BELOW" and direction == "UP":
                    continue
                if ctype in ("ABOVE", "BELOW") and c["otm_dist"] < -MAX_OTM_T:
                    continue
                if ctype == "RANGE" and c["otm_dist"] < -MAX_OTM_B:
                    continue
            else:
                if ctype != "RANGE":
                    continue
                if c["otm_dist"] < -otm_gate:
                    continue

            # Near-boundary RANGE entries are pure flip risk regardless of regime
            # read — a 3-bar TRENDING/REVERTING/BREAKOUT signal doesn't guarantee
            # the boundary holds through expiry any more than RANGING does.
            # Previously this guard only ran in the non-trending (use_t=False)
            # branch above, so a trending regime read let RANGE contracts sail in
            # right on the boundary with only the wide MAX_OTM_B floor — observed
            # live 2026-07-03 on B62050, repeatedly re-entered at the same
            # boundary and stopped out three times via boundary_risk in 36 min.
            # Vol compression is still exempt: that's structural mispricing, not
            # a directional read, so it's not the same flip risk.
            if (ctype == "RANGE" and not vol_comp
                    and abs(c["otm_dist"]) < MIN_RANGE_BOUNDARY_BUFFER):
                continue

            # Tighten OTM limits as expiry approaches
            mins_left     = c["hours"] * 60
            dynamic_otm   = otm_gate
            if mins_left < 20:   dynamic_otm   = min(otm_gate, 30)
            elif mins_left < 30: dynamic_otm   = min(otm_gate, 60)
            dynamic_otm_t = 30 if mins_left < 20 else 60 if mins_left < 30 else MAX_OTM_T
            if ctype == "RANGE" and c["otm_dist"] < -dynamic_otm:
                continue
            if ctype in ("ABOVE", "BELOW") and c["otm_dist"] < -dynamic_otm_t:
                continue

            # Skip if time exit would fire immediately after entry
            if mins_left < TIME_EXIT_MINS and not c["itm"]:
                continue

            p_info    = self._posterior(c, spot, vol, regime)
            true_p    = p_info["true_prob"]
            raw_edge  = true_p - c["ask"]

            # Boost near-money RANGE contracts during compression:
            # Kalshi prices at historical-high vol, we see vol has dropped →
            # the true probability of staying in range is higher than Kalshi thinks
            comp_boost = 0.0
            if vol_comp and ctype == "RANGE" and c["otm_dist"] >= -30:
                comp_boost = 0.015  # structural underpricing bonus

            rank_edge = raw_edge * 1.15 if c["itm"] else raw_edge
            rank_edge += comp_boost

            # Vol-term surface expiry preference: nudge rank_edge for the expiry window
            # where Kalshi's implied vol lag is largest. A tiny 0.2¢ preference is enough
            # to break ties between similar contracts without lowering the effective edge
            # bar (which would double-count the vol compression already in raw_edge).
            if (vol_term is not None and vol_term.fitted and ctype == "RANGE"
                    and vol_term.best_expiry is not None
                    and abs(c["hours"] - vol_term.best_expiry) < 0.01
                    and vol_term.best_edge_vol > 0):
                rank_edge += 0.002  # 0.2¢ tiebreaker — does NOT expand trade universe

            if rank_edge > best_edge:
                best_edge  = rank_edge
                vol_edge_v = (vol_term.vol_edge(c["hours"]) if vol_term and vol_term.fitted
                              else 0.0)
                best = {**c, "true_prob": true_p, "edge": raw_edge,
                        "prior_prob": p_info["prior_prob"],
                        "market_prob": p_info["market_prob"],
                        "market_weight": p_info["market_weight"],
                        "vol_compression": vol_comp,
                        "vol_term_edge": vol_edge_v}

        return best

    def find_snipe(self, spot, vol, regime, ladder, existing) -> dict | None:
        """Deep-OTM lottery tickets: cheap ask, ranked by ROI (true_prob/ask) instead
        of raw probability-point edge. find_best() never surfaces these — see config.py
        SNIPE_* comment for why. Directional gate reused from find_best() to avoid
        buying a long-shot straight into a confirmed opposing trend."""
        if _C.TRADE_ONLY_COMPRESSION and not regime.get("vol_compression", False):
            return None
        use_t     = regime["use_t"]
        direction = regime["direction"]

        best_ratio = 1.0 + SNIPE_MIN_EDGE_RATIO
        best       = None

        for c in ladder:
            if c["ticker"] in existing:
                continue
            if _clustered(c["ticker"], c["strike"], existing, c):
                continue
            if c["hours"] < MIN_HOURS or c["hours"] > MAX_HOURS:
                continue
            if c["ask"] < SNIPE_MIN_ENTRY_PRICE or c["ask"] > SNIPE_MAX_ENTRY_PRICE:
                continue
            ctype = c["type"]
            if use_t:
                if ctype == "ABOVE" and direction == "DN":
                    continue
                if ctype == "BELOW" and direction == "UP":
                    continue

            p_info = self._posterior(c, spot, vol, regime)
            true_p = p_info["true_prob"]
            if true_p <= c["ask"]:
                continue
            ratio = true_p / c["ask"]
            if ratio > best_ratio:
                best_ratio = ratio
                best = {**c, "true_prob": true_p, "edge": true_p - c["ask"],
                        "prior_prob": p_info["prior_prob"],
                        "market_prob": p_info["market_prob"],
                        "market_weight": p_info["market_weight"],
                        "edge_ratio": ratio - 1.0}

        return best

    def find_no_scalp(self, spot, vol, regime, ladder, existing,
                      real_cash: float, start_total: float) -> dict | None:
        """Scan for overpriced YES contracts worth fading via NO."""
        r = regime["regime"]
        d = regime["direction"]
        # Don't fade into strong upside momentum
        if (r == "TRENDING" and d == "UP") or (r == "BREAKOUT" and d == "UP"):
            return None
        if start_total > 0 and real_cash < start_total * NO_CASH_MIN_PCT:
            return None

        best_ratio = _C.NO_OVERPRICING_MIN
        best       = None

        for c in ladder:
            if c["ticker"] in existing:
                continue
            if _clustered(c["ticker"], c["strike"], existing, c):
                continue
            if c["hours"] < NO_HOURS_MIN or c["hours"] > NO_HOURS_MAX:
                continue
            yes_ask = c["ask"]
            if yes_ask < NO_YES_ASK_MIN or yes_ask > NO_YES_ASK_MAX:
                continue
            yes_bid = c.get("bid", yes_ask)
            no_cost = 1.0 - yes_bid
            d_val = c["otm_dist"]
            if d_val < NO_DIST_MIN or d_val > NO_DIST_MAX:
                continue

            p_info = self._posterior(c, spot, vol, regime)
            true_p = p_info["true_prob"]
            if true_p <= 0 or true_p >= NO_TRUE_PROB_MAX:
                continue

            # Buying NO executes against the YES bid, never the YES ask.
            ratio    = yes_bid / true_p
            edge_pct = (yes_bid - true_p) / true_p * 100

            if ratio > best_ratio:
                best_ratio = ratio
                best = {
                    **c,
                    "signal":            "MISPRICE_NO",
                    "true_prob":         true_p,
                    "prior_prob":        p_info["prior_prob"],
                    "market_prob":       p_info["market_prob"],
                    "market_weight":     p_info["market_weight"],
                    "overpricing_ratio": ratio,
                    "edge_pct":          edge_pct,
                    # Cost of BUYING no is 1 - yes_bid (lifting a resting YES bid),
                    # not 1 - yes_ask, which is the NO bid. Reporting the bid
                    # understated every BOUNDARY_NO/MISPRICE_NO entry by the
                    # full spread. See Portfolio.buy_no.
                    "no_cost":           no_cost,
                }

        return best

    def find_boundary_no(self, spot: float, vol: float, regime: dict,
                         ladder: list, existing: dict,
                         real_cash: float, start_total: float,
                         all_matches: bool = False):
        """Sell OTM premium at range extremes.

        Returns the single best-ratio candidate, or — with all_matches=True —
        every qualifying candidate sorted best-ratio first.

        Why all_matches exists: delayed entry (config.DELAYED_ENTRY_DIP) can
        only re-check a queued ticker on a scan where that ticker is returned.
        Returning just the top-ranked contract meant a queued ticker stopped
        being evaluated the moment any other contract outranked it, and then
        expired unfilled no matter what its price did. Measured 2026-08-20 on
        one live day: 4 of 11 queued contracts dipped 20-35% below their
        reference, several for hundreds of consecutive ticks, and none filled.
        The gates below are unchanged — this only widens what is REPORTED, and
        the caller still buys at most one.

        When z-score shows BTC at the top or bottom of its recent range, the
        OTM contracts in the continuation direction are overpriced — the market
        assigns too much probability to a breakout that mean reversion says
        won't happen. We collect that premium by buying NO.

        Top of range (z > +threshold): target OTM contracts ABOVE current BTC
          (range [low, high) where low > spot — needs BTC to rally to settle ITM)
        Bottom of range (z < -threshold): target OTM contracts BELOW current BTC
          (range where high <= spot — needs BTC to drop to settle ITM)
        """
        r      = regime.get("regime", "")
        zscore = regime.get("zscore", 0.0)

        _empty = [] if all_matches else None
        if r not in ("RANGING", "REVERTING"):
            return _empty
        if abs(zscore) < _C.BOUNDARY_NO_ZSCORE_MIN:
            return _empty
        if start_total > 0 and real_cash < start_total * NO_CASH_MIN_PCT:
            return _empty

        best_ratio = _C.BOUNDARY_NO_OVERPRICING_MIN
        best       = None
        matches    = []

        for c in ladder:
            if c["ticker"] in existing:
                continue
            if _clustered(c["ticker"], c["strike"], existing, c):
                continue
            if c["hours"] < BOUNDARY_NO_HOURS_MIN or c["hours"] > BOUNDARY_NO_HOURS_MAX:
                continue

            yes_ask = c["ask"]
            if yes_ask < BOUNDARY_NO_YES_ASK_MIN or yes_ask > BOUNDARY_NO_YES_ASK_MAX:
                continue

            otm_d = c["otm_dist"]
            if otm_d >= 0:
                continue  # skip ITM — want OTM continuation contracts

            # Directional gate: z > 0 (BTC elevated) → fade OTM contracts above BTC
            #                   z < 0 (BTC depressed) → fade OTM contracts below BTC
            low  = c.get("low",  c["strike"] - 50)
            high = c.get("high", c["strike"] + 50)
            if zscore > 0 and not (spot < low):
                continue   # not the above-BTC OTM we want
            if zscore < 0 and not (spot >= high):
                continue   # not the below-BTC OTM we want

            if otm_d < BOUNDARY_NO_OTM_MIN or otm_d > BOUNDARY_NO_OTM_MAX:
                continue
            # Optional distance hole (None = off, under test 2026-11-30): live
            # NO trades $100-125 from the band lost in both halves. otm_d is
            # negative here, so -otm_d is $ from spot to the band's near edge.
            _skip = getattr(_C, "BOUNDARY_NO_SKIP_DIST", None)
            if _skip is not None and _skip[0] <= -otm_d < _skip[1]:
                continue

            # Lag filter. Kalshi's quotes trail the underlying — measured peak
            # correlation at 20s, absorbing only 30-40% of a move. Entering
            # right after spot has moved TOWARD the band means paying a price
            # that has not caught up yet and is about to fall. That is what the
            # systematic entry drawdown was (100% of entries, median MAE
            # -13.6%). See config.LAG_FILTER_MAX_ADVERSE.
            _adv = _C.LAG_FILTER_MAX_ADVERSE
            if _adv and _adv > 0:
                _d = regime.get("dspot_lag")
                if _d is not None:
                    # Which way hurts a NO depends on the side we are fading.
                    # Band ABOVE spot (z>0): rising spot walks into it.
                    # Band BELOW spot (z<0): falling spot walks into it.
                    _toward = _d if spot < low else -_d
                    if _toward > _adv:
                        continue

            p_info = self._posterior(c, spot, vol, regime)
            true_p = p_info["true_prob"]
            if true_p <= 0 or true_p >= NO_TRUE_PROB_MAX:
                continue

            # Overpricing must be measured at the price we TRANSACT at. Buying
            # NO at 1-yes_bid is economically SELLING YES at the bid, so the
            # edge is yes_bid vs true_prob — not yes_ask, which is what a YES
            # BUYER would pay and we never do. Using the ask flatters the ratio
            # by exactly ask/bid (~1.18x at a 3c spread on a 20c contract), and
            # at the margin it inverts the signal: ask 0.20 / bid 0.17 sitting
            # exactly on the 1.15 gate is really 0.98x — selling YES for LESS
            # than the model says it is worth. Same class of error as pricing
            # no_cost off the ask (fixed 731be85).
            yes_bid = c.get("bid", yes_ask)
            no_cost = 1.0 - yes_bid
            ratio = yes_bid / true_p
            # Absolute edge on the side we actually buy. The ratio test is
            # scale-free, so a big ratio on a tiny true_prob still leaves almost
            # no edge once you pay 90c for the NO. See config.
            net_edge = (1.0 - true_p) - no_cost
            if net_edge < _C.BOUNDARY_NO_MIN_NET_EDGE:
                continue
            # The ratio bar is the SAME for both paths: best_ratio starts at
            # BOUNDARY_NO_OVERPRICING_MIN, so a candidate must clear the config
            # minimum to be recorded at all. all_matches must not relax it.
            if ratio > _C.BOUNDARY_NO_OVERPRICING_MIN:
                cand = {
                    **c,
                    "signal":            "BOUNDARY_NO",
                    "net_edge":          net_edge,
                    "true_prob":         true_p,
                    "prior_prob":        p_info["prior_prob"],
                    "market_prob":       p_info["market_prob"],
                    "market_weight":     p_info["market_weight"],
                    "overpricing_ratio": ratio,
                    "edge_pct":          (yes_bid - true_p) / true_p * 100,
                    # Cost of BUYING no is 1 - yes_bid (lifting a resting YES bid),
                    # not 1 - yes_ask, which is the NO bid. Reporting the bid
                    # understated every BOUNDARY_NO/MISPRICE_NO entry by the
                    # full spread. See Portfolio.buy_no.
                    "no_cost":           1.0 - c.get("bid", yes_ask),
                    "zscore":            zscore,
                }
                matches.append(cand)
                if ratio > best_ratio:
                    best_ratio = ratio
                    best = cand

        if all_matches:
            return sorted(matches, key=lambda m: -m["overpricing_ratio"])
        return best
