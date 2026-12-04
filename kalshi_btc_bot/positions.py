import datetime
import time

def _hours_from(close_time: str) -> float:
    """Hours until (positive) or since (negative) close_time."""
    try:
        ct = datetime.datetime.fromisoformat(close_time.replace("Z", "+00:00"))
        return (ct - datetime.datetime.now(datetime.timezone.utc)).total_seconds() / 3600
    except Exception:
        return 1.0

from .config import (
    BID_EXIT_THRESHOLD, BOUNDARY_RISK_DIST, BOUNDARY_RISK_HARD_STOP,
    BOUNDARY_RISK_MIN_LOSS, BOUNDARY_RISK_MINS, GAMMA_HIGH_THRESHOLD,
    GAMMA_LOCK_MIN_BID, GAMMA_LOCK_MIN_PROFIT,
    MOMENTUM_LOCK_PCT, PEAK_GIVEBACK_HARD_LOSS_PCT, PEAK_GIVEBACK_MIN_BID,
    PEAK_GIVEBACK_MIN_BID_MULT, PEAK_GIVEBACK_MIN_PEAK, PROFIT_EXIT_MEGA,
    SCALP_LOCK_MIN_BID, SCALP_LOCK_PCT, SNIPE_STOP_PCT, STOP_UNCOVERED_PCT,
    SNIPE_PROFIT_LOCK_MIN_BID, SNIPE_PROFIT_LOCK_PEAK,
    SNIPE_PROFIT_LOCK_MIN_PNL, STRONG_PROFIT_PCT, TIME_EXIT_MINS,
    TIME_EXIT_NEAR_DIST,
)
from .contracts import is_in_money, otm_distance
from . import config as _C   # module-qualified: `from .config import X` freezes
                             # the value at import, so a sweep setting config.X
                             # silently no-ops. Hit three times in this repo.
from . import live_view
from . import recorder

# ─────────────────────────────────────────────
# POSITION MANAGER — exits NEVER blocked
# ─────────────────────────────────────────────
class PositionManager:
    # A position quote older than this falls back to a direct fetch. One scan
    # cycle is SCAN_INTERVAL (2s); 3s tolerates a single slow refresh without
    # ever letting an exit decide on a materially stale price.
    QUOTE_MAX_AGE = 3.0

    def __init__(self, client, portfolio, dist, feed, ladder=None):
        self.client    = client
        self.portfolio = portfolio
        self.dist      = dist
        self.feed      = feed
        self.ladder    = ladder     # optional: bulk quote source, see get_price
        # ticker -> epoch seconds when the NO stop first tripped. See the
        # arm/fire block in manage() for why the stop is delayed rather than
        # immediate.
        self._stop_armed: dict = {}
        # ticker -> (epoch first seen settled, epoch of last result fetch).
        # See _official_result and the settlement branch in manage().
        self._settle_wait: dict = {}

    RESULT_REFETCH_SECS = 10.0

    def _official_result(self, ticker):
        """Kalshi's own outcome for a market: "yes", "no", or None if not out yet.

        Paper settlement used to book win/loss from is_in_money(OUR spot) at
        the moment the bot noticed the market had finalized — often a minute or
        more after close, and never Kalshi's index (an average over the final
        60s). 2026-11-15 KXBTC-26NOV1506-B65550: official value $65,546.60
        inside [65,500, 65,600), result YES, book bidding $0.98 at close — the
        bot read spot a minute later, outside the band, and booked a $0 loss.
        Throttled to one direct fetch per RESULT_REFETCH_SECS per ticker.
        """
        now = time.time()
        first, last = self._settle_wait.get(ticker, (now, 0.0))
        if now - last < self.RESULT_REFETCH_SECS:
            self._settle_wait[ticker] = (first, last)
            return None
        self._settle_wait[ticker] = (first, now)
        try:
            m   = self.client._request("GET", f"/markets/{ticker}", timeout=8)
            mkt = m.get("market", m) or {}
            res = str(mkt.get("result") or "").strip().lower()
        except Exception:
            return None
        return res if res in ("yes", "no") else None

    def get_price(self, ticker):
        """Live (bid, ask, close_time, status) for one position.

        Prefers the bulk /markets response the Ladder already fetches every
        SCAN_INTERVAL. Measured 2026-08-13: /markets?limit=200 returns ALL
        markets in 28ms, while /markets/<ticker> returns one in 83ms — so
        pricing N positions individually cost N*83ms of avoidable latency
        inside a 2s cycle and 30*N API calls a minute.

        Falls back to the direct fetch whenever the bulk snapshot is missing
        the ticker or is older than QUOTE_MAX_AGE. That matters: a held
        position can be absent from the ladder's FILTERED rows (its ask may
        drift past MAX_ASK), which is why this reads the ladder's raw quote map
        rather than its ladder list. Exits are never blocked, so a miss must
        degrade to the old path, not to no price.
        """
        lad = self.ladder
        if lad is not None:
            q = getattr(lad, "_quotes", None)
            if q:
                hit = q.get(ticker)
                if hit and (time.time() - getattr(lad, "_quotes_t", 0)) <= self.QUOTE_MAX_AGE:
                    return hit
        try:
            m   = self.client._request("GET", f"/markets/{ticker}", timeout=8)
            mkt = m.get("market", m)
            bid    = float(mkt.get("yes_bid_dollars") or 0)
            ask    = float(mkt.get("yes_ask_dollars") or 0)
            ct     = mkt.get("close_time", "")
            status = mkt.get("status", "")
            return bid, ask, ct, status
        except:
            return 0.0, 0.0, "", ""

    def _confirm_profit(self, ticker: str, pos: dict, entry: float,
                        nominal_px: float) -> tuple:
        """Is this exit still a PROFIT at the price real depth supports?

        Returns (ok, price_to_sell_at). The price returned is the executable
        one, so the sell is logged at what it will actually get rather than at
        the top-of-book quote the decision was made on.

        Only reached when a profit rule has already fired, so the extra
        orderbook fetch is rare rather than once per position per 2s scan.
        """
        if not _C.CONFIRM_EXIT_DEPTH:
            return True, nominal_px
        filled, px = self.portfolio.executable_exit(
            ticker, pos.get("count", 0), pos.get("is_no", False))
        if filled <= 0 or px is None:
            # No resting depth at all. Do not claim a profit we cannot realise;
            # the stop and expiry exits still apply on later scans.
            return False, nominal_px
        if entry <= 0:
            return False, nominal_px
        return ((px - entry) / entry > 0), px

    def manage(self, spot: float, vol: float, regime: dict):
        """
        ALWAYS runs regardless of session stop or any other gate.
        Exits are unconditional.
        """
        # Drop armed stops for positions that are no longer held — closed by any
        # other tier, settled, or synced away. A stale entry would make the very
        # next re-entry on that ticker fire its stop instantly, before the
        # position had a chance to move at all.
        if self._stop_armed:
            for tk in [t for t in self._stop_armed
                       if t not in self.portfolio.positions]:
                self._stop_armed.pop(tk, None)

        for ticker in list(self.portfolio.positions.keys()):
            pos = self.portfolio.positions.get(ticker)
            if not pos:
                continue

            # A rested profit exit is checked BEFORE the ladder re-evaluates.
            # If the book has come to our price we are done, and re-running the
            # tiers could otherwise replace a maker fill with a taker one.
            if getattr(_C, "MAKER_EXIT_ENABLED", False):
                try:
                    if self.portfolio.try_maker_fill(ticker):
                        continue
                except Exception:
                    pass          # instrumentation must never block the ladder

            bid, ask, close_time, status = self.get_price(ticker)

            # RE-PRICE THE EXIT MARK OFF RESTING ORDERS.
            #
            # get_price() serves the bulk /markets feed, which LAGS the book.
            # Entries were protected against this by BOUNDARY_NO_VALIDATE_BOOK
            # (0683a03); exits were not, and the whole exit ladder — the stop
            # trigger, edge_gone, gamma_lock, every peak and pnl_pct below —
            # runs off `bid`/`ask` set here.
            #
            # Measured 2026-09-14 on C-26SEP1413-B78850. The feed quoted
            # yes_ask 0.30, implying a NO mark of 0.70 and a position at
            # -22.2%. The order book's best resting NO bid at that instant was
            # 0.41, implying yes_ask 0.59 and a position at -54%. The mark was
            # 29c wrong, and the "recovery" from -46.7% to -22.2% that the
            # marks stream records never happened — the sell filled at 0.41
            # seconds later, against 124 contracts resting there the whole
            # time.
            #
            # A stale mark here is worse than a stale mark at entry: entry
            # errors cost a trade you should not have taken, exit errors mean
            # holding or dumping a position on a price that does not exist.
            #
            # Fail-soft by design. book_quote returns (0, 0) on an empty,
            # crossed or unreachable book, in which case the feed quote stands
            # — an exit must never be blocked by instrumentation. Results are
            # cached BOOK_QUOTE_CACHE_SECS so this costs one fetch per position
            # per cycle, not one per read.
            if getattr(_C, "EXIT_VALIDATE_BOOK", True):
                _bb, _ba = self.portfolio.book_quote(ticker)
                if _bb > 0 and _ba > 0:
                    bid, ask = _bb, _ba

            # Detect settled/expired contracts and purge from local tracking.
            # Live mode: Kalshi auto-credits the settlement payout, next portfolio.sync()
            # reflects it, so a plain delete is correct. Paper mode has no real exchange
            # crediting cash — sync_step() never calls portfolio.sync() for paper — so we
            # must credit/debit the settlement value ourselves via portfolio.sell() or
            # paper P&L silently loses the cost basis on every settled position.
            # "closed" is NOT settled. On Kalshi it means trading has stopped;
            # the outcome is determined later. Including it here made the bot
            # book an outcome from is_in_money(spot) at the moment it noticed
            # the close, using OUR spot rather than Kalshi's settlement value.
            #
            # Observed 2026-08-23: KXBTC-26AUG2323-B77250 has close_time
            # 23:00:00 and was still quoting 0.17/0.20 at 22:50:14, yet was
            # booked settled at 22:50:20 and credited the full $1.00 (+$1.87).
            # Spot was $77,359 against a band of [77,200, 77,300) — only $59
            # outside, with ten minutes left. That outcome was not determined;
            # it was a coin flip recorded as a certainty. It happened to win.
            #
            # A closed-but-undetermined market now simply waits. The _expired
            # fallback below still catches the case where the status never
            # updates: once close_time has passed AND both sides have stopped
            # quoting, settle from spot at that point — which is at least the
            # right moment, even if it is our index rather than Kalshi's.
            _SETTLED = {"finalized", "settled", "determined"}
            _expired = _hours_from(close_time) < -0.05 and bid == 0 and ask == 0
            if status in _SETTLED or _expired:
                itm_flag = is_in_money(pos["contract"], spot)
                if _C.PAPER_TRADING:
                    # OFFICIAL RESULT, not our spot. See _official_result. Wait
                    # while Kalshi has not published it; only after
                    # SETTLE_RESULT_WAIT_SECS fall back to spot, loudly, so an
                    # API outage cannot strand a position forever.
                    res = self._official_result(ticker)
                    if res is None:
                        first = self._settle_wait.get(ticker, (time.time(), 0))[0]
                        if time.time() - first < _C.SETTLE_RESULT_WAIT_SECS:
                            continue
                        print(f"  ⚠️  no official result for {ticker} after "
                              f"{_C.SETTLE_RESULT_WAIT_SECS:.0f}s — settling "
                              f"from spot ${spot:,.2f} (ITM={itm_flag})")
                        yes_won = itm_flag
                    else:
                        yes_won = (res == "yes")
                    self._settle_wait.pop(ticker, None)
                    is_no = pos.get("is_no", False)
                    won   = (not yes_won) if is_no else yes_won
                    # settle_paper_position() logs the outcome AND removes the
                    # position — no separate print() needed here.
                    self.portfolio.settle_paper_position(
                        ticker, 1.0 if won else 0.0,
                    )
                else:
                    print(f"  🏁 SETTLED {ticker[-22:]} status={status or 'expired'} "
                          f"ITM={'✅' if itm_flag else '❌'} — removing from tracking")
                    with self.portfolio.lock:
                        self.portfolio.positions.pop(ticker, None)
                    live_view.drop_position(ticker)
                continue

            # Record the latest liquidation mark so portfolio.market_value()
            # can price the book mark-to-market. YES liquidates into the YES
            # bid; NO liquidates into the NO bid (= 1 - YES ask). Only written
            # when the corresponding side actually quotes, so a one-sided book
            # leaves the previous mark standing rather than marking to zero.
            if pos.get("is_no", False):
                if ask > 0:
                    self.portfolio.positions[ticker]["last_bid"] = max(0.0, 1.0 - ask)
            elif bid > 0:
                self.portfolio.positions[ticker]["last_bid"] = bid

            entry    = pos["entry"]
            peak     = pos.get("peak", entry)
            contract = pos["contract"]
            is_no    = pos.get("is_no", False)

            # An exit hits the *bid*, never the ask: a YES long sells into the
            # YES bid, a NO long sells into the NO bid (= 1 - YES ask). The old
            # guard skipped the entire ladder — stop loss, time exit, peak
            # giveback, near_settlement — on any ask <= 0, so a one-sided book
            # (every offer lifted, bid still standing, ordinary near expiry)
            # left the position unable to exit until settlement. That directly
            # contradicts this module's "exits NEVER blocked" contract. Skip
            # only when the side we would actually sell into has no quote.
            can_liquidate = (ask > 0) if is_no else (bid > 0)
            if not can_liquidate:
                # Nothing to sell into — refresh snapshot so the dashboard still
                # shows live dist/mins_left, then wait for a quote.
                if live_view.ENABLED:
                    _e = pos.get("entry", 0)
                    _c = pos.get("contract", "")
                    _h = max(0.0, _hours_from(close_time))
                    _p_info = self.dist.posterior_prob(
                        _c, spot, vol, _h, regime, bid=bid, ask=ask,
                    )
                    live_view.update_position(ticker, {
                        "bid": bid,
                        "pnl_pct": (bid - _e) / _e if _e > 0 else 0,
                        "true_prob": _p_info["true_prob"],
                        "itm": is_in_money(_c, spot),
                        "dist": otm_distance(_c, spot),
                        "mins_left": _h * 60,
                        "is_snipe": pos.get("is_snipe", False),
                    })
                continue

            # Crossed/locked book — only meaningful when both sides quote. The
            # ask > 0 guard matters now that a missing ask no longer short-
            # circuits above: bid >= 0 is trivially true against ask == 0 and
            # would re-block every one-sided exit this change just enabled.
            if bid > 0 and ask > 0 and bid >= ask:
                print(f"  ⚠️  {ticker[-18:]} crossed quote bid=${bid:.4f} >= ask=${ask:.4f} — skipping this cycle")
                continue

            # YES: track YES mid. NO: track NO value (= 1 - YES ask).
            # Previously used YES mid for both — wrong for NO peak tracking.
            # With no ask quoted, the YES bid is the only fair-value estimate
            # available (is_no can't reach here without ask > 0).
            mid = ((1.0 - ask) if is_no
                   else ((bid + ask) / 2 if (bid > 0 and ask > 0) else bid))

            if mid > peak:
                self.portfolio.positions[ticker]["peak"] = mid
                peak = mid

            # Separate bid-only peak for the giveback tiers below. `peak`
            # above tracks mid, which overstates achievable value — you can
            # never actually sell at mid, only bid or worse. Comparing a
            # mid-based peak_pnl_pct against bid-based pnl_pct let a spread
            # widening ALONE (ask jumping while bid sat flat) clear
            # PEAK_GIVEBACK_MIN_PEAK and the 75%-retention check in the same
            # tick, with zero ticks of a real peak forming or fading. Live
            # 2026-07-29 B64450: bid sat below entry for over a minute (peak
            # stuck at entry, 0%), then one tick moved bid $0.19->$0.26 while
            # ask jumped further to $0.31 — mid-based peak read +35.7% and
            # fired peak_giveback instantly. Bid-based peak on that same tick
            # reads +23.8%, below the 25% bar, so it does not fire until a
            # real bid move earns it. NO positions are unaffected: there is
            # no separate NO bid quoted, `mid` (= 1-ask) already IS the sole
            # achievable NO-sell price, and no_pnl_pct downstream compares
            # against fixed thresholds, never peak-relative.
            peak_mark = mid if is_no else bid
            if peak_mark > pos.get("peak_bid", entry):
                self.portfolio.positions[ticker]["peak_bid"] = peak_mark

            # Hours left
            hours     = max(0.0, _hours_from(close_time))
            mins_left = hours * 60

            # Raw GBM probability drives model-risk exits. A market-conditioned
            # posterior is recorded separately so quote repricing is visible
            # without turning gamma/snipe/boundary exits into quote-momentum exits.
            p_info = self.dist.posterior_prob(
                contract, spot, vol, hours, regime, bid=bid, ask=ask,
            )
            true_prob = p_info["prior_prob"]
            tp_prev   = pos.get("true_prob_prev", true_prob)
            tp_curr   = pos.get("true_prob_curr", true_prob)
            self.portfolio.positions[ticker]["true_prob"]      = true_prob
            self.portfolio.positions[ticker]["true_prob_prev"] = tp_curr
            self.portfolio.positions[ticker]["true_prob_curr"] = true_prob
            self.portfolio.positions[ticker]["posterior_prob"] = p_info["true_prob"]
            self.portfolio.positions[ticker]["prior_prob"]     = true_prob
            self.portfolio.positions[ticker]["market_prob"]    = p_info["market_prob"]
            self.portfolio.positions[ticker]["market_weight"]  = p_info["market_weight"]

            itm  = is_in_money(contract, spot)
            dist = otm_distance(contract, spot)

            # The real bid an exit would hit, at the moment the ladder ran.
            # This is the stream that removes the backtest's circular exit
            # pricing — see recorder.py.
            recorder.record_mark(ticker, bid, ask, hours, pos, true_prob, spot)

            # Time-decay urgency (CHANGE 3)
            if hours < 0.08:   time_urgency = 1.5
            elif hours < 0.15: time_urgency = 1.2
            else:              time_urgency = 1.0

            # ── NO POSITION (MISPRICE_NO exits) ──────────────────────────
            if is_no:
                no_mid     = mid             # = 1.0 - ask, already computed above
                no_bid_px  = mid             # what we receive selling NO
                no_pnl_pct = (no_mid - entry) / entry if entry > 0 else 0
                overprice_r = ask / true_prob if true_prob > 0 else 0

                repriced   = no_pnl_pct > 0.15
                rep_str    = "repriced:YES ⬆" if repriced else "repriced:NO  "

                if live_view.ENABLED:
                    # Report the NO side's own exit price and mark the row as NO.
                    # This passed `bid` (the YES bid) and raw `itm` (YES-side ITM),
                    # so a NO position rendered as if it were a YES one: the price
                    # shown was the wrong leg entirely (YES ~$0.10 vs NO ~$0.87 on
                    # the same contract), and the ✅ lit up exactly when the NO
                    # position was LOSING. live_view flips the glyph for is_no.
                    live_view.update_position(ticker, {
                        "bid": no_bid_px, "pnl_pct": no_pnl_pct, "true_prob": true_prob,
                        "itm": itm, "dist": dist, "mins_left": mins_left,
                        "is_snipe": False, "is_no": True,
                    })
                else:
                    # Same correction as the live_view branch above: show the NO
                    # exit price, and invert the glyph — a NO position wins when
                    # the YES side is OTM.
                    print(f"  👁  {ticker[-22:]:<22} NO bid=${no_bid_px:.4f} "
                          f"pnl={no_pnl_pct:+.0%} true={true_prob:.0%} "
                          f"{'❌' if itm else '✅'} dist={dist:+.0f} "
                          f"{rep_str} {mins_left:.0f}m left")

                # Minimum hold. Before ~60s an adverse move does not predict the
                # settlement (it mildly predicts the OPPOSITE at 10s), so an
                # exit fired inside that window is reacting to quote noise and
                # pays the round-trip spread for nothing. Expiry-forced exits
                # and a catastrophe floor stay exempt. See config.MIN_HOLD_SECS.
                held = time.time() - float(pos.get("opened") or 0.0)
                fresh = (_C.MIN_HOLD_SECS > 0
                         and pos.get("opened")
                         and held < _C.MIN_HOLD_SECS
                         and no_pnl_pct > -_C.MIN_HOLD_CATASTROPHE
                         and hours >= 0.03)

                # A PROFIT exit must be confirmed against the depth the whole
                # position needs. no_bid_px is top-of-book with no size, and
                # sell() fills by walking the ladder — booking a "win" at a
                # price that does not exist at size is how a take-profit became
                # -$1.82. Stops deliberately skip this check: if the executable
                # price is worse, a stop is MORE valid, not less.
                # ABSOLUTE PRICE TARGET — "let it trickle toward 1 and sell
                # at 0.95-0.99".
                #
                # NO_PROFIT_CAPTURE below is a GAIN PERCENTAGE and is dead code
                # for this strategy: 80% from a $0.75 entry is $1.35 against a
                # $1.00 cap, and it is unreachable for ANY entry above $0.56.
                # Measured entries run $0.70-$0.84, so the only profit exits that
                # can actually fire are edge_gone (convergence, ~2c) and the
                # buzzer. There was no tier that sold near certainty at all.
                #
                # Gated on the BID, not the mark: this must be a price we can
                # actually leave at. _confirm_profit then re-checks it against
                # the depth the whole position needs.
                _tgt = getattr(_C, "NO_TARGET_PRICE", None)
                if _tgt and no_bid_px >= _tgt and not fresh:
                    ok, px = self._confirm_profit(ticker, pos, entry, no_bid_px)
                    if ok:
                        self.portfolio.sell(ticker, px, reason="target_price 🎯")
                        continue

                if no_pnl_pct >= _C.NO_PROFIT_CAPTURE and not fresh:
                    ok, px = self._confirm_profit(ticker, pos, entry, no_bid_px)
                    if ok:
                        self.portfolio.sell(ticker, px, reason="misprice_captured ✅")
                        continue
                if no_pnl_pct >= _C.NO_TIME_PROFIT and hours < 0.08 and not fresh:
                    ok, px = self._confirm_profit(ticker, pos, entry, no_bid_px)
                    if ok:
                        self.portfolio.sell(ticker, px, reason="misprice_time 💰")
                        continue
                # edge_gone is gated on a MINIMUM GAIN, not merely on being up.
                #
                # Measured 2026-08-25 across 41 settlement-resolved armings over
                # 33 expiries: firing on any positive pnl produced 27 exits worth
                # +$7.64 where holding the same 27 to settlement was worth
                # +$19.21 — the tier cost $11.57, about $0.43 a trade. Only ~$1
                # of that is the exit fee (settlement is free, an early exit is
                # not); the rest is forfeited convergence. A NO that settles pays
                # $1.00, and selling at 0.95 gives back the last five cents of a
                # premium whose risk had already been carried.
                #
                # `no_pnl_pct > 0` is a near-vacuous condition on a position that
                # decays toward $1.00 — almost every winner crosses it early,
                # which is why this fired on 27 of 41. Requiring a real gain
                # keeps the thesis-exit for cases where the edge genuinely
                # collapsed while leaving ordinary convergence alone.
                _eg_min = getattr(_C, "NO_EDGE_GONE_MIN_GAIN", 0.0)
                # Optional price floor (None = off, under test 2026-11-30): live
                # edge_gone exits below ~0.94 sold ~5-9c under the realised win
                # rate. See CONFIG_RATIONALE#no_edge_gone_min_bid.
                _eg_bid = getattr(_C, "NO_EDGE_GONE_MIN_BID", None)
                if (overprice_r < _C.NO_EDGE_GONE_RATIO
                        and no_pnl_pct > _eg_min and not fresh
                        and (_eg_bid is None or no_bid_px >= _eg_bid)):
                    ok, px = self._confirm_profit(ticker, pos, entry, no_bid_px)
                    if ok:
                        self.portfolio.sell(ticker, px, reason="edge_gone ✅")
                        continue
                # CATASTROPHE FIRST, and never delayed. Checked ahead of the
                # stop so the confirmation window below can never sit on a
                # position that is still collapsing.
                if no_pnl_pct <= -_C.MIN_HOLD_CATASTROPHE:
                    self._stop_armed.pop(ticker, None)
                    self.portfolio.sell(ticker, no_bid_px, reason="no_catastrophe 🛑")
                    continue

                # THE STOP IS ARMED, THEN FIRED — it does not sell on the tick
                # that trips it.
                #
                # Measured 2026-09-03 (exit_counterfactual.py) over 34 live
                # misprice_failed exits, following each contract forward through
                # the recorded ladder:
                #
                #     realized at the stop      -0.3572 / contract
                #     same position at +1m      -0.1626
                #     same position at +2m      -0.1524
                #     same position at +5m      -0.1626
                #     same position at +20m     -0.1624
                #     held to settlement        -0.3535
                #
                # Holding two minutes past the stop was worth +0.2049 a
                # contract — about $2.25 on an 11-lot. Settlement is as bad as
                # the stop, so THESE TRADES DO FAIL; the loss is not the
                # decision to exit, it is the price. The stop reads one
                # instantaneous tick of a book that whipsaws violently near
                # expiry: 2026-09-03 B77650 ran -36.1% -> -8.4% -> -41.0% in
                # 145 seconds and was sold at the bottom of that swing.
                #
                # Firing unconditionally at the deadline is deliberate and is
                # what was measured. Cancelling on recovery would re-expose the
                # position to the same spike a minute later — which is exactly
                # the path B77650 took — and the +2m figure above already
                # averages the trades that recovered together with those that
                # did not.
                #
                # NO_STOP_CONFIRM_SECS = 0 restores the immediate stop.
                _delay = getattr(_C, "NO_STOP_CONFIRM_SECS", 0.0)
                # Optional late-stop blackout (None = off, under test 2026-12-02):
                # live stops in the final 5 min cost -$13.5 vs holding over 21.
                # Inside the window the stop neither arms nor fires; the
                # catastrophe floor above and time_forced_no below still apply.
                # See CONFIG_RATIONALE#no_stop_skip_mins.
                _skip_m = getattr(_C, "NO_STOP_SKIP_MINS", None)
                _late = _skip_m is not None and hours * 60 < _skip_m
                if no_pnl_pct <= -_C.NO_STOP and not fresh and not _late:
                    if _delay <= 0:
                        self.portfolio.sell(ticker, no_bid_px,
                                            reason="misprice_failed ❌")
                        continue
                    armed_at = self._stop_armed.get(ticker)
                    if armed_at is None:
                        self._stop_armed[ticker] = time.time()
                        live_view.log_event(
                            f"⏳ stop armed {ticker[-18:]} at {no_pnl_pct:+.1%} "
                            f"— firing in {_delay:.0f}s")
                if (_delay > 0 and ticker in self._stop_armed and not _late
                        and time.time() - self._stop_armed[ticker] >= _delay):
                    self._stop_armed.pop(ticker, None)
                    self.portfolio.sell(ticker, no_bid_px,
                                        reason="misprice_failed ❌")
                    continue
                # FORCED EXIT NEAR EXPIRY. Threshold is config so it can be
                # swept; a value <= 0 disables it and lets the position settle.
                # NOT shared with the `hours >= 0.03` in the `fresh` test above,
                # which means something else ("not in the final scramble") and
                # stays where it is.
                if hours < _C.TIME_FORCED_NO_HOURS:
                    self.portfolio.sell(ticker, no_bid_px, reason="time_forced_no")
                    continue
                continue

            # ── YES POSITION (unified tiered ladder) ─────────────────────
            pnl_pct      = (bid - entry) / entry if entry > 0 else 0
            peak_bid_val = pos.get("peak_bid", entry)
            peak_pnl_pct = (peak_bid_val - entry) / entry if entry > 0 else 0
            # Mid-based pnl for stop-loss only. Marking a fresh position to bid
            # assumes we'd exit into the bid immediately — but on a 25% spread
            # that's an instant -25% "loss" that's really just paid-once entry
            # cost, not price movement. _C.STOP_LOSS_PCT is meant to catch actual
            # adverse BTC moves, so measure against mid (fair value) — was live
            # 2026-07-23 four stops in 15 min, all peak_pnl=0, one at 12s hold.
            mid_pnl_pct  = (mid - entry) / entry if entry > 0 else 0
            gam      = self.dist.gamma(contract, spot, vol, hours, regime)
            is_snipe = pos.get("is_snipe", False)

            repriced = pnl_pct > 0.15
            rep_str  = "repriced:YES ⬆" if repriced else "repriced:NO  "
            snipe_tag = " 🎯SNIPE" if is_snipe else ""

            if live_view.ENABLED:
                live_view.update_position(ticker, {
                    "bid": bid, "pnl_pct": pnl_pct, "true_prob": true_prob,
                    "itm": itm, "dist": dist, "mins_left": mins_left,
                    "is_snipe": is_snipe,
                })
            else:
                print(f"  👁  {ticker[-22:]:<22} bid=${bid:.4f} "
                      f"pnl={pnl_pct:+.0%} true={true_prob:.0%} gam={gam:+.1f} "
                      f"{'✅' if itm else '❌'} dist={dist:+.0f} "
                      f"{rep_str} {mins_left:.0f}m left{snipe_tag}")

            # WING HOLD-TO-SETTLE (paper trial). A wing skips the whole YES
            # ladder — profit locks AND stops — and resolves at expiry through
            # the settlement path above. Measured on the wings bought so far,
            # holding was -7.4c/contract vs -2.1c sold (p=0.42); this trial
            # collects forward evidence. See CONFIG_RATIONALE#wing_hold_to_settle.
            if (getattr(_C, "WING_HOLD_TO_SETTLE", False)
                    and (pos.get("contract") or {}).get("signal") == "WING"):
                continue

            # SNIPE positions skip most early profit-lock/stop tiers by design —
            # those exist to protect ordinary trades, but a snipe's whole thesis
            # is riding a cheap entry to a 1000%+ payout. Fixed % stops defeat
            # that purpose. Peak_giveback IS applied though: it's peak-relative,
            # so it doesn't cap upside, only floors giveback. Without it a snipe
            # can round-trip peak +100% to -100% at expiry (observed live
            # 2026-07-23 B64875). The ITM guard on peak_giveback below keeps
            # settlement plays intact (B65450 same day: peak +125% mid-hold →
            # rode back ITM → settled +733%).
            if not is_snipe:
                # TIER 0.5 — Gamma-aware convexity lock: profitable + true_prob reversing
                # (2-tick fade) + high convexity risk (near strike/expiry) → lock in now
                # rather than wait for a fixed P&L tier, since edge can flip fast here.
                # Gated on absolute bid too — pnl% alone was locking cheap entries at
                # $0.17-$0.37, cutting real winners short before they reached meaningful value.
                if (bid >= GAMMA_LOCK_MIN_BID and pnl_pct >= GAMMA_LOCK_MIN_PROFIT
                        and tp_curr < tp_prev and abs(gam) >= GAMMA_HIGH_THRESHOLD):
                    self.portfolio.sell(ticker, bid, reason="gamma_lock 📐")
                    continue

            # TIER 0.75 — Peak giveback: once a real gain has formed, exit once
            # price has faded back to _C.PEAK_GIVEBACK_FRACTION of its own peak.
            # Now applies to snipes too, but only while OTM — an ITM snipe is
            # on the settlement path and mid-hold fades are expected.
            # TIER 0.75b: a real crash can fall below _pg_min_bid in a single tick,
            # skipping the whole window this tier needs to act in — this OR-branch
            # bypasses the bid floor once pnl has cratered well past the giveback
            # fraction anyway, so the position isn't left to ride unprotected.
            # min(absolute, MULT * entry) — see config.PEAK_GIVEBACK_MIN_BID_MULT.
            # Never stricter than the absolute floor, but relaxes it for cheap
            # entries where a fixed 20c gate is unreachable or, worse, sits above
            # the tier's own trigger price so it could never fire at all.
            _pg_abs     = _C.SNIPE_PEAK_GIVEBACK_MIN_BID if is_snipe else PEAK_GIVEBACK_MIN_BID
            _pg_min_bid = min(_pg_abs, PEAK_GIVEBACK_MIN_BID_MULT * entry) if entry > 0 else _pg_abs
            if ((not is_snipe or not itm)
                    and peak_pnl_pct >= PEAK_GIVEBACK_MIN_PEAK
                    and ((bid >= _pg_min_bid and pnl_pct <= peak_pnl_pct * _C.PEAK_GIVEBACK_FRACTION)
                         or pnl_pct <= -PEAK_GIVEBACK_HARD_LOSS_PCT)):
                self.portfolio.sell(ticker, bid, reason="peak_giveback 📉")
                continue

            if not is_snipe:
                # TIER 1 — Scalp lock: up 40% + < 15 min left, bid at a meaningful absolute price
                if bid >= SCALP_LOCK_MIN_BID and pnl_pct >= SCALP_LOCK_PCT and hours < 0.25:
                    self.portfolio.sell(ticker, bid, reason="scalp_lock 🔄")
                    continue

                # TIER 2 — Momentum lock: up 100% + < 9 min
                if bid > 0 and pnl_pct >= MOMENTUM_LOCK_PCT and hours < 0.15:
                    self.portfolio.sell(ticker, bid, reason="momentum_locked 💰")
                    continue

                # TIER 3 — Strong profit: up 150% + < 15 min
                if bid > 0 and pnl_pct >= STRONG_PROFIT_PCT and hours < 0.25:
                    self.portfolio.sell(ticker, bid, reason="profit_extracted 💰")
                    continue

            if is_snipe:
                # TIER 3.75 — Snipe reversal lock. Fires on true_prob reversal
                # once a real run (>=+50%) has formed. Doesn't cap upside — a
                # snipe that keeps climbing without a tp reversal is untouched.
                # Thresholds live in config (SNIPE_PROFIT_LOCK_PEAK / _MIN_PNL).
                # They were hardcoded here while config carried an unused
                # SNIPE_PROFIT_LOCK_PCT = 1.50, so the documented +150% gate was
                # never the running behaviour — at 50%/15% this fires as a scalp.
                if (bid >= SNIPE_PROFIT_LOCK_MIN_BID
                        and peak_pnl_pct >= SNIPE_PROFIT_LOCK_PEAK
                        and pnl_pct >= SNIPE_PROFIT_LOCK_MIN_PNL
                        and tp_curr < tp_prev):
                    self.portfolio.sell(ticker, bid, reason="snipe_lock 🔒")
                    continue

            # TIER 3.5 — Near-settlement exit: bid at 75¢+ means expiry ITM is near-certain.
            # Critical for vol-compression plays entered at 2-4¢ — without this, PROFIT_EXIT_MEGA
            # (300%) would fire at 8¢ from a 2¢ entry, leaving 92¢ of settlement value on the table.
            # Stays active for snipes too — for a 5-10¢ entry this is already the 650-1400%+
            # payout, and near-certain settlement isn't worth risking for the last few cents.
            if bid >= BID_EXIT_THRESHOLD:
                self.portfolio.sell(ticker, bid, reason="near_settlement 🏆")
                continue

            if not is_snipe:
                # TIER 4 — Mega: up 300%
                if bid > 0 and pnl_pct >= PROFIT_EXIT_MEGA:
                    self.portfolio.sell(ticker, bid, reason="mega_profit 🚀")
                    continue

            # TIER 5 — Time exit OTM. Skipped while still within TIME_EXIT_NEAR_DIST of the
            # boundary — a near-boundary position can still flip ITM by the buzzer, so only
            # force-exit once it's far enough OTM that a flip is no longer realistic.
            if (mins_left < TIME_EXIT_MINS and not itm and bid > 0
                    and abs(dist) > TIME_EXIT_NEAR_DIST):
                self.portfolio.sell(ticker, bid, reason="time_exit_OTM")
                continue

            if not is_snipe:
                # TIER 5.25 — Boundary risk: ITM but marginal + underwater + near
                # expiry. TIER 5 above only protects positions once already OTM;
                # a marginal ITM position carries the same flip risk right up
                # until it crosses. Momentum-gated (2-tick true_prob fade, same
                # signal as gamma_lock) so ordinary chop doesn't trigger it — gives
                # room to be volatile — but exits once the move works against it.
                # Hard floor fires unconditionally as a backstop.
                if (itm and bid > 0 and pnl_pct <= BOUNDARY_RISK_MIN_LOSS
                        and mins_left < BOUNDARY_RISK_MINS
                        and abs(dist) <= BOUNDARY_RISK_DIST
                        and (tp_curr < tp_prev or pnl_pct <= BOUNDARY_RISK_HARD_STOP)):
                    self.portfolio.sell(ticker, bid, reason="boundary_risk ⚠️")
                    continue

                # TIER 6 — Stop loss (gated: only fires with > _C.STOP_MIN_HOURS left).
                # Short-duration contracts are binary — TIME_EXIT_MINS handles OTM exits
                # and expiry_settle captures ITM wins. Stopping in the final bars kills
                # positions that would resolve naturally.
                # Uses mid_pnl_pct not pnl_pct so the spread cost paid at entry
                # doesn't count as a "loss" against the stop threshold.
                # _C.STOP_MIN_HOURS keeps a long-held binary from being panic-sold
                # in its final bars while the payoff is still resolving. But
                # MIN_HOURS (0.10 = 6 min) permits entries well inside that
                # gate, so anything opened under _C.STOP_MIN_HOURS never had stop
                # coverage for a single tick of its life. 2026-07-28 session:
                # the 4 entries with coverage netted +$53.53 (one stopping
                # cleanly at -35%), the 2 without netted -$143.53, both riding
                # to boundary_risk at -77% and -92%. Give those the stop they
                # never got; positions that genuinely aged into the window keep
                # the original protection.
                entry_hours   = pos.get("entry_hours")
                never_covered = entry_hours is not None and entry_hours <= _C.STOP_MIN_HOURS
                if never_covered:
                    # Catastrophe floor, not a stop. A tight stop this close to
                    # settlement would cut winners on ordinary non-monotonic
                    # wobble, which is why _C.STOP_MIN_HOURS exists — but a
                    # position opened inside the gate had no floor whatsoever.
                    # -65% cannot cut a winner; it only catches a near-total
                    # loss. No time_urgency scaling: this is a fixed backstop.
                    stop_thr, stop_ok = -STOP_UNCOVERED_PCT, True
                else:
                    stop_thr, stop_ok = -(_C.STOP_LOSS_PCT / time_urgency), hours > _C.STOP_MIN_HOURS
                if (bid > 0 and mid_pnl_pct <= stop_thr and stop_ok
                        and not (itm and mins_left < TIME_EXIT_MINS)):
                    self.portfolio.sell(ticker, bid, reason=f"stop_{abs(stop_thr):.0%}")
                    continue

                # Safety — near zero
                if mid <= 0.005 and bid > 0:
                    self.portfolio.sell(ticker, bid, reason="near_zero")
                    continue

            if is_snipe:
                # TIER 6-snipe — catastrophe floor. Snipes skip TIER 5.25/6 above by
                # design (a fixed % stop defeats their whole 1000%+-payout thesis),
                # but that leaves a snipe that never builds a peak with NO floor at
                # all. 2026-08-05: 179 of 196 losing snipe exits in a 59d/$500
                # backtest rode to an average -94.7% pnl_pct (vs -45.7% for non-snipe
                # stopped/boundary_risk losses) — 99% of all snipe-loss dollars.
                # mid_pnl_pct like the general stop, same rationale (spread paid at
                # entry shouldn't count as loss against the floor).
                if (bid > 0 and mid_pnl_pct <= -SNIPE_STOP_PCT
                        and not (itm and mins_left < TIME_EXIT_MINS)):
                    self.portfolio.sell(ticker, bid, reason="snipe_stop 🛑")
                    continue
