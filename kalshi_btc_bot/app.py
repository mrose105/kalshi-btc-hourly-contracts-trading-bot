import datetime
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from kalshi_es_analysis import KalshiClient

from . import config as _C
from .config import (
    MAX_EXPOSURE_PCT, NO_TRADE_PCT, ENABLE_BOUNDARY_NO, ENABLE_MISPRICE_NO,
    ENABLE_SNIPE, ENABLE_YES, NO_EXEMPT_FROM_COOLDOWN, POSITION_CHECK,
    PRICE_FETCH, SCAN_INTERVAL, SYNC_INTERVAL, RECORD_BOOK_INTERVAL,
)
from .feed import SLOW_BARS
from .instrument import ACTIVE as INSTRUMENT, make_feed
from .ladder import Ladder
from .model import DistModel
from .portfolio import Portfolio
from .positions import PositionManager
from .regime import RegimeEngine
from .signals import SignalEngine
from .pending import PendingEntries
from .shadow import ShadowRecorder
from . import wing as wing_mod
from . import live_view
from . import recorder

# ─────────────────────────────────────────────
# MAIN
# ─────────────────────────────────────────────
def main():
    signals_on = [name for name, on in (
        ("YES", ENABLE_YES), ("SNIPE", ENABLE_SNIPE),
        ("BOUNDARY_NO", ENABLE_BOUNDARY_NO), ("MISPRICE_NO", ENABLE_MISPRICE_NO),
    ) if on]
    print("="*62)
    print(f"  🧠 KALSHI {INSTRUMENT.name} QUANT v5.0")
    print(f"  Sizing: {_C.MAX_TRADE_PCT:.1%}/trade | Max exposure: {MAX_EXPOSURE_PCT:.0%} | "
          f"NO sizing: {NO_TRADE_PCT:.1%}")
    print(f"  Signals: {' + '.join(signals_on)}")
    print(f"  YES exits: gamma_lock · peak_giveback · scalp · momentum · "
          f"strong · mega · time · stop · near_settlement")
    if recorder.ENABLED:
        # Print the REAL directory. It is namespaced per instrument, and a
        # banner claiming "recordings/" while SPX writes to recordings/SPX/ is
        # how someone concludes the isolation did not work.
        print(f"  📼 Recording market data -> "
              f"{recorder._DIR.relative_to(Path(__file__).parent.parent)}/ "
              f"(books every {RECORD_BOOK_INTERVAL}s)")
    print(f"  Sync every {SYNC_INTERVAL}s | scan every {SCAN_INTERVAL}s")
    print("="*62 + "\n")

    client    = KalshiClient(
        api_key_id=os.environ["KALSHI_API_KEY_ID"],
        private_key_path=os.environ["KALSHI_PRIVATE_KEY_PATH"],
        base_url=os.environ.get("KALSHI_BASE_URL",
                                "https://api.elections.kalshi.com/trade-api/v2"),
    )
    client.login()

    feed      = make_feed()
    regime_e  = RegimeEngine()
    dist      = DistModel()
    ladder_e  = Ladder(client)
    portfolio = Portfolio(client)
    signal_e  = SignalEngine(dist)
    pos_mgr   = PositionManager(client, portfolio, dist, feed, ladder=ladder_e)
    pending_e = PendingEntries()
    shadow_e  = ShadowRecorder()

    print("  Bootstrapping 24h of 5-min bars for vol_ratio parity...")
    n_bars = feed.bootstrap_history(hours=24)
    print(f"  ✓ {n_bars} 5-min bars loaded")
    if n_bars < SLOW_BARS:
        # vol_ratio()'s denominator is the SLOW_BARS window. Short history does
        # not disable the signal, it biases it: a partially filled window
        # understates realized vol, and understated slow vol is what reads as
        # compression — the regime that lowers MIN_EDGE and widens the OTM gate.
        print(f"  ⚠️  Only {n_bars}/{SLOW_BARS} slow-window bars — vol_ratio "
              f"stays neutral until the window fills")

    print("  Warming up (60s)...")
    for _ in range(15):
        feed.fetch()
        time.sleep(4)

    portfolio.sync()
    if not portfolio.startup_safety_check():
        return
    print(f"  Ready. {INSTRUMENT.name}={INSTRUMENT.fmt_strike(feed.last)} | "
          f"Cash=${portfolio.real_cash:.2f} | Port=${portfolio.real_port:.2f}\n")

    # ── Independent daemon loops ──────────────────────────────────
    # Each subsystem runs on its own timer/thread so a slow API call in one
    # (e.g. a laggy ladder fetch) can no longer delay another (e.g. an exit
    # check on an open position). Shared mutable state (feed.prices,
    # portfolio.real_cash/real_port/positions) is either append-only/GIL-safe
    # (feed) or protected by portfolio.lock (see portfolio.py).
    stop_event = threading.Event()

    def _loop(fn, interval, name):
        while not stop_event.is_set():
            try:
                fn()
            except Exception as e:
                print(f"  ⚠️  {name} loop error: {e}")
            stop_event.wait(interval)

    def _loop_paced(fn, interval, name):
        """Like _loop, but waits only the REMAINDER of `interval` after fn().
        Used by the book recorder alone: its step does many network fetches,
        and a fixed wait on top of them stretched each ticker's sampling
        interval from 5s to ~18s. Every other thread keeps _loop's timing."""
        while not stop_event.is_set():
            t0 = time.time()
            try:
                fn()
            except Exception as e:
                print(f"  ⚠️  {name} loop error: {e}")
            stop_event.wait(max(0.5, interval - (time.time() - t0)))

    def price_step():
        feed.fetch()

    def sync_step():
        if _C.PAPER_TRADING:
            # Mark-to-market, not cost basis — see Portfolio.market_value().
            # exposure() here made paper equity blind to unrealized loss, so the
            # SESSION_STOP_PCT drawdown breaker could not fire in the one mode
            # it was being validated in.
            portfolio.real_port = portfolio.market_value()
        # sync() advances the peak_total high-water mark the breaker measures
        # against. Paper mode previously skipped it entirely, so peak_total
        # stayed frozen at the startup baseline forever.
        portfolio.sync()

    def position_step():
        spot = feed.last
        if spot > 0:
            regime = regime_e.detect(feed)
            # Price with the same EWMA vol the regime engine uses (and the
            # backtest prices with) — previously passed volatility(300), a plain
            # 5-min tick stdev, so regime and pricer saw different vols.
            pos_mgr.manage(spot, regime["vol"], regime)

    def scan_step():
        spot = feed.last
        if spot <= 0:
            return
        t      = datetime.datetime.now().strftime("%H:%M:%S")
        regime = regime_e.detect(feed)
        vol    = regime["vol"]
        ladder = ladder_e.get(spot)
        for _tk in pending_e.expire():
            _m = f"⏳✗ EXPIRED {_tk[-18:]} — dip never came"
            live_view.log_event(_m) if live_view.ENABLED else print(f"     {_m}")

        # DISPLAY ONLY: show the Kalshi-implied settlement price, not the
        # Coinbase spot the model trades on. Falls back to spot, labelled, when
        # no bands are quoted. `spot` itself is unchanged below.
        try:
            _kx = ladder_e.implied_price()
        except Exception:
            _kx = None
        _shown = (f"{INSTRUMENT.fmt_strike(_kx)} Kalshi" if _kx
                  else f"{INSTRUMENT.fmt_strike(spot)} cb")
        header = (f"[{t}] {INSTRUMENT.name}={_shown} | "
                  f"{regime['regime']} {regime['direction']} "
                  f"conf={regime['conf']:.0%} | "
                  f"mom={regime['mom']:+.3%} accel={regime['accel']:+.3%} "
                  f"z={regime['zscore']:+.2f} | "
                  f"cash=${portfolio.real_cash:.2f} "
                  f"pos=${live_view.mark_to_market(portfolio.positions) if live_view.ENABLED else portfolio.exposure():.2f} "
                  f"n={len(portfolio.positions)}")
        ladder_rows: list[str] = []
        if ladder:
            for c in sorted(ladder, key=lambda x: abs(x["otm_dist"]))[:8]:
                ladder_rows.append(
                    f"  📋 {c['ticker'][-18:]} ask=${c['ask']:.2f} bid=${c['bid']:.2f} "
                    f"dist={c['otm_dist']:+.0f} vol={c['vol']:.0f} hrs={c['hours']:.2f}"
                )
        if not live_view.ENABLED:
            print(header)
            for row in ladder_rows:
                print(row)

        if portfolio.can_trade() and ladder:
            # Filter out recently-stopped tickers. Reassignment happens under
            # portfolio.lock since sell() can concurrently add a cooldown entry
            # to this same dict from the position-management thread.
            _now = time.time()
            with portfolio.lock:
                portfolio.stop_cooldowns = {
                    tk: e for tk, e in portfolio.stop_cooldowns.items() if _now < e
                }
                _cd = set(portfolio.stop_cooldowns)
            _ladder = [c for c in ladder if c["ticker"] not in _cd]

            # YES signal
            sig = None
            if ENABLE_YES:
                sig = signal_e.find_best(
                    spot, vol, regime, _ladder, portfolio.positions)
            if sig:
                if live_view.ENABLED:
                    itm = "✅" if sig["itm"] else f"OTM{sig['otm_dist']:+.0f}"
                    live_view.log_event(
                        f"🎯 SIGNAL {sig['type']} {sig['ticker'][-18:]} "
                        f"ask=${sig['ask']:.3f} true={sig['true_prob']:.0%} "
                        f"edge={sig['edge']:.0%} {itm}"
                    )
                else:
                    print(f"\n  🎯 [{sig['type']}] {sig['ticker'][-22:]}")
                    print(f"     Window: {sig['label']} | "
                          f"Ask: ${sig['ask']:.4f} | "
                          f"True: {sig['true_prob']:.0%} | "
                          f"Edge: {sig['edge']:.0%}")
                    print(f"     ITM: {'✅' if sig['itm'] else '❌'} "
                          f"dist={sig['otm_dist']:+.0f} | "
                          f"Hours: {sig['hours']:.2f}h | "
                          f"Vol: {sig['vol']:.0f}\n")
                portfolio.buy(sig, sig["true_prob"], dist, spot, vol, regime)

            # NO scalp signal
            no_sig = None
            if ENABLE_MISPRICE_NO:
                # NO scans may see cooled-off tickers — see
                # config.NO_EXEMPT_FROM_COOLDOWN.
                _no_ladder = ladder if NO_EXEMPT_FROM_COOLDOWN else _ladder
                no_sig = signal_e.find_no_scalp(
                    spot, vol, regime, _no_ladder, portfolio.positions,
                    portfolio.real_cash, portfolio.start_total)
            if no_sig:
                if live_view.ENABLED:
                    live_view.log_event(
                        f"🎯 SIGNAL MISPRICE_NO {no_sig['ticker'][-18:]} "
                        f"YES_ask=${no_sig['ask']:.2f} overpriced={no_sig['edge_pct']:.0f}% "
                        f"NO_cost=${no_sig['no_cost']:.2f} {no_sig['hours']*60:.0f}m"
                    )
                else:
                    print(f"\n  🎯 [MISPRICE_NO] {no_sig['ticker'][-22:]}")
                    print(f"     YES ask=${no_sig['ask']:.2f} true={no_sig['true_prob']:.0%} "
                          f"overpriced_by={no_sig['edge_pct']:.0f}% "
                          f"NO_cost=${no_sig['no_cost']:.2f} "
                          f"dist={no_sig['otm_dist']:+.0f} "
                          f"{no_sig['hours']*60:.0f}m left")
                # Delayed entry: hold the signal back until it re-fires at a
                # dip. Gating here and not inside buy_no keeps the wait a
                # SIGNAL-side policy — buy_no stays the pure execution path.
                _sig, _st = pending_e.gate(no_sig)
                _msg = pending_e.describe(no_sig, _st)
                if _msg:
                    live_view.log_event(_msg) if live_view.ENABLED else print(f"     {_msg}")
                if _sig:
                    portfolio.buy_no(_sig, _sig["true_prob"], dist, spot, vol, regime)

            # BOUNDARY_NO — sell OTM premium at z-score extremes in ranging market
            bno_sig, bno_all = None, []
            if ENABLE_BOUNDARY_NO:
                # With delayed entry on, ask for EVERY qualifying candidate:
                # a queued ticker can only be re-checked on a scan that returns
                # it, and returning just the top-ranked one silently stranded
                # queued entries (see find_boundary_no's all_matches note).
                bno_all = signal_e.find_boundary_no(
                    spot, vol, regime,
                    ladder if NO_EXEMPT_FROM_COOLDOWN else _ladder,
                    portfolio.positions,
                    portfolio.real_cash, portfolio.start_total,
                    all_matches=True)
                # RE-PRICE AGAINST THE ORDER BOOK BEFORE BELIEVING A SIGNAL.
                #
                # find_boundary_no ranks on the ladder, which comes from the
                # bulk /markets feed, and that feed LAGS the real book.
                # Measured 2026-09-03 across twelve three-way samples taken
                # 0.1-0.2s apart: the book agreed with /markets/<ticker> 7/12
                # and with bulk /markets 1/12. On 2026-09-08 overnight all
                # SEVEN signals were phantom — the worst quoted a 0.27 YES bid
                # against a book whose best resting bid was 0.06.
                #
                # The bias is one-directional. overprice_r = yes_bid /
                # true_prob, so a stale-high bid inflates the ratio on exactly
                # the contracts that then fail at buy time. Ranking on it means
                # ranking by WHICH QUOTE IS MOST STALE, which is close to
                # adversarial selection.
                #
                # Only the top few are re-priced: one order-book fetch is ~90ms
                # and we buy at most one contract per scan, so validating the
                # whole ladder would spend the scan interval to no purpose.
                # A failed fetch returns (0,0) and the candidate keeps its
                # ladder price — instrumentation must never block a trade.
                if bno_all and getattr(_C, "BOUNDARY_NO_VALIDATE_BOOK", True):
                    _checked, _dropped = [], 0
                    for _c in bno_all[:max(1, getattr(_C, "BOUNDARY_NO_MAX_ATTEMPTS", 3))]:
                        _bb, _ba = portfolio.book_quote(_c["ticker"])
                        if _bb <= 0:
                            _checked.append(_c)          # no book — keep as-is
                            continue
                        _tp = _c["true_prob"]
                        _r  = (_bb / _tp) if _tp > 0 else 0.0
                        _ne = (1.0 - _tp) - (1.0 - _bb)
                        if (_r < _C.BOUNDARY_NO_OVERPRICING_MIN
                                or _ne < _C.BOUNDARY_NO_MIN_NET_EDGE):
                            _dropped += 1
                            continue
                        # Carry the REAL prices forward so the log line, the
                        # ranking and buy_no all speak about the same book.
                        _checked.append({**_c, "bid": _bb, "ask": _ba,
                                         "no_cost": 1.0 - _bb,
                                         "overpricing_ratio": _r,
                                         "net_edge": _ne,
                                         "book_validated": True})
                    if _dropped and not _checked:
                        _m = (f"📕 {_dropped} candidate(s) dropped on the book "
                              f"(ladder price not resting)")
                        live_view.log_event(_m) if live_view.ENABLED else print(f"     {_m}")
                    bno_all = sorted(_checked,
                                     key=lambda m: -m["overpricing_ratio"])
                bno_sig = bno_all[0] if bno_all else None
            if bno_sig:
                if live_view.ENABLED:
                    live_view.log_event(
                        f"📐 SIGNAL BOUNDARY_NO {bno_sig['ticker'][-18:]} "
                        f"YES_ask=${bno_sig['ask']:.3f} no_cost=${bno_sig['no_cost']:.3f} "
                        f"z={bno_sig['zscore']:+.2f} overprice={bno_sig['overpricing_ratio']:.2f}x "
                        f"dist={bno_sig['otm_dist']:+.0f}"
                    )
                else:
                    print(f"\n  📐 [BOUNDARY_NO] {bno_sig['ticker'][-22:]}")
                    print(f"     YES_ask=${bno_sig['ask']:.3f} | "
                          f"no_cost=${bno_sig['no_cost']:.3f} | "
                          f"z={bno_sig['zscore']:+.2f} | "
                          f"overpriced={bno_sig['overpricing_ratio']:.2f}x | "
                          f"dist={bno_sig['otm_dist']:+.0f} | "
                          f"{bno_sig['hours']*60:.0f}m left\n")
                # Gate EVERY candidate so queued tickers keep being evaluated,
                # then buy at most one — the best-ratio candidate that fired.
                # bno_all is already sorted best-ratio first.
                _ready = []
                for _c in bno_all:
                    _s, _st = pending_e.gate(_c)
                    _msg = pending_e.describe(_c, _st)
                    if _msg:
                        live_view.log_event(_msg) if live_view.ENABLED else print(f"     {_msg}")
                    if _s:
                        _ready.append(_s)

                # TRY THE RUNNER-UP. buy_no re-validates against a FRESH quote
                # and can decline — the ladder snapshot it was ranked on is up
                # to SCAN_INTERVAL old, and near expiry the bid moves inside
                # that window (observed 2026-09-02 15:51: ranked on bid $0.17,
                # fresh bid $0.13, ratio 1.31x -> 1.09x). Previously the cycle
                # ended there, so a stale top candidate blocked every other
                # qualifying contract for as long as it stayed top-ranked: that
                # one ticker was selected and rejected on five consecutive
                # cycles while nothing else was attempted.
                #
                # This loosens NO GATE. Every candidate here already cleared the
                # same z, distance, price, ratio and net-edge tests, and each
                # still faces its own fresh-quote re-validation. It only stops
                # one contract's staleness from consuming the whole scan.
                #
                # Capped because each attempt costs a fresh quote plus a book
                # fetch, and an unbounded loop would spend the scan interval on
                # a ladder that has moved on.
                _fire, _ok = None, False
                _cap = getattr(_C, "BOUNDARY_NO_MAX_ATTEMPTS", 3)
                for _cand in _ready[:max(1, _cap)]:
                    if portfolio.buy_no(_cand, _cand["true_prob"], dist,
                                        spot, vol, regime):
                        _fire, _ok = _cand, True
                        break

                if _fire:
                    # PAIRED WING. Only after the NO leg actually fills — the
                    # wing is a companion to a position, not a trade of its
                    # own, and buying it alone would be an untested strategy.
                    # Wrapped: the wing is optional and must never be able to
                    # break or block the leg that was measured.
                    if _ok:
                        try:
                            _w = wing_mod.toward_spot(ladder, _fire, spot, regime)
                            if _w is not None:
                                _pos = portfolio.positions.get(_fire["ticker"])
                                _n = wing_mod.size_for((_pos or {}).get("count", 0))
                                _wp = dist.posterior_prob(
                                    _w, spot, vol, _w.get("hours", 0.0), regime,
                                    bid=_w.get("bid"), ask=_w.get("ask"))["true_prob"]
                                # LOG THE OUTCOME, NOT THE INTENTION. This used
                                # to print before buy(), so the panel showed
                                # "🪽 WING ... x11" for wings that were never
                                # bought — observed 2026-09-01 18:44:15, logged
                                # against no fill in trades.csv because true=28%
                                # against a $0.29 ask is -1c of edge and buy()'s
                                # MIN_EDGE gate declined it. While the wing is
                                # being evaluated live that overstates how often
                                # it fires, which is the one thing the
                                # observation exists to measure.
                                #
                                # _n is the SIZE, not decoration. It used to
                                # reach only the log line while Kelly sized the
                                # actual fill — see Portfolio.buy(count_override).
                                _filled = portfolio.buy(
                                    {**_w, "signal": "WING", "wing_of": _fire["ticker"]},
                                    _wp, dist, spot, vol, regime,
                                    count_override=_n)
                                _got = (portfolio.positions.get(_w["ticker"]) or {}).get("count", 0)
                                _m = (f"🪽 WING {_w['ticker'][-18:]} YES x{_got} "
                                      f"@ ${_w.get('ask', 0):.3f} true={_wp:.0%} "
                                      f"(pairs {_fire['ticker'][-18:]})") if _filled else (
                                      f"🪽 wing declined {_w['ticker'][-18:]} "
                                      f"ask=${_w.get('ask', 0):.3f} true={_wp:.0%} "
                                      f"edge={_wp - _w.get('ask', 0):+.3f}")
                                live_view.log_event(_m) if live_view.ENABLED else print(f"     {_m}")
                        except Exception:
                            pass

            # Watchlist fills. Armed tickers are re-priced off the CURRENT
            # ladder, NOT off a re-fired signal — the gates going stale is the
            # discount this is trying to buy. See config.WATCHLIST_ENTRY_DIP.
            if pending_e and ladder:
                _rows = {c["ticker"]: c for c in ladder}
                for _tk, _row in pending_e.watchlist_fills(
                        _rows, dist, spot, vol, regime):
                    _m = (f"⏳→📉 WATCHLIST {_tk[-18:]} ${_row['no_cost']:.3f} "
                          f"(ref ${_row['watchlist_ref']:.3f}, "
                          f"{(_row['no_cost'] - _row['watchlist_ref']) / _row['watchlist_ref']:+.1%}) "
                          f"true={_row['true_prob']:.0%}")
                    live_view.log_event(_m) if live_view.ENABLED else print(f"     {_m}")
                    portfolio.buy_no(_row, _row["true_prob"], dist, spot, vol, regime)

            # SHADOW — price what the LOOSER gate set would take, without
            # trading it. Instrumentation only: `universe` already answers every
            # selection question, but nothing answers the execution ones (is the
            # quote still there, is there depth at size) without an order
            # attempt. The live gates give ~6 signals a day, far too slow for
            # that. This samples the same fresh quote and book a real order
            # would meet, at the looser rate, while the money stays on the tight
            # set. Wrapped because instrumentation must never break trading.
            try:
                shadow_e.scan(portfolio, dist, spot, vol, regime, ladder)
            except Exception:
                pass

            # SNIPE signal — deep-OTM lottery tickets, ROI-ranked, separate scan from
            # find_best() (see config.py SNIPE_* comment for why they'd otherwise be
            # starved out by the main edge ranking)
            snipe_sig = None
            if ENABLE_SNIPE:
                snipe_sig = signal_e.find_snipe(spot, vol, regime, _ladder, portfolio.positions)
            if snipe_sig:
                if live_view.ENABLED:
                    live_view.log_event(
                        f"🎯 SIGNAL SNIPE {snipe_sig['ticker'][-18:]} "
                        f"ask=${snipe_sig['ask']:.3f} true={snipe_sig['true_prob']:.0%} "
                        f"ROI={snipe_sig['edge_ratio']:.0%} dist={snipe_sig['otm_dist']:+.0f}"
                    )
                else:
                    print(f"\n  🎯 [SNIPE] {snipe_sig['ticker'][-22:]}")
                    print(f"     Window: {snipe_sig['label']} | "
                          f"Ask: ${snipe_sig['ask']:.4f} | "
                          f"True: {snipe_sig['true_prob']:.0%} | "
                          f"ROI edge: {snipe_sig['edge_ratio']:.0%} | "
                          f"dist={snipe_sig['otm_dist']:+.0f} | "
                          f"Hours: {snipe_sig['hours']:.2f}h\n")
                portfolio.buy(snipe_sig, snipe_sig["true_prob"],
                              dist, spot, vol, regime, is_snipe=True)

            if not sig and not no_sig and not bno_sig and not snipe_sig and not live_view.ENABLED:
                cd_str = f" [{len(_cd)} cooling]" if _cd else ""
                print(f"  — No edge (ladder: {len(_ladder)} contracts{cd_str})")

        recorder.record_quotes(spot, regime, ladder)

        if live_view.ENABLED:
            live_view.render(header, ladder_rows, portfolio)

    def book_step():
        """Sample full resting depth for the visible ladder and every open
        position. Runs on its own thread and cadence so orderbook requests
        never delay a scan or, more importantly, an exit."""
        if not recorder.ENABLED:
            return
        spot = feed.last
        if spot <= 0:
            return
        # ladder_e.get() reads Ladder's own LADDER_CACHE_SECONDS cache — scan_step
        # already refreshes it every SCAN_INTERVAL, so this is not an extra
        # /markets call in practice. Reuse its bid/ask instead of a second
        # _fresh_quote() round trip per contract; only held positions (which may
        # not currently be in the visible ladder) need one.
        quotes: dict[str, tuple] = {}
        for c in (ladder_e.get(spot) or []):
            quotes[c["ticker"]] = (c.get("bid", 0.0), c.get("ask", 0.0), c.get("hours", 0.0), False)
        def _hours_to(ct):
            try:
                return (datetime.datetime.fromisoformat(ct.replace("Z", "+00:00"))
                        - datetime.datetime.now(datetime.timezone.utc)
                        ).total_seconds() / 3600
            except Exception:
                return None

        # NEAR-SPOT BANDS FOR THE WHOLE HOUR. The visible ladder drops contracts
        # once they are inside MIN_HOURS, and entry scanning stops at
        # BOUNDARY_NO_HOURS_MIN, so the `books` stream had almost nothing in the
        # final minutes — measured 2026-11-17: 404 snapshots / 54 hours in the
        # last 2 min across 89 days, 100% held positions. That left the
        # near-expiry pricing question (is the feed's last-minute quote real?)
        # unanswerable. Sample the N bands nearest spot from the raw window the
        # ladder already fetched, expiring hour included. Recording only —
        # nothing here reaches the ladder, signals or exits. Unit-free (a band
        # count, not a dollar range), so it carries across instruments.
        n_near = int(getattr(_C, "BOOK_RECORD_NEAREST", 0) or 0)
        if n_near > 0:
            near = []
            for m in (getattr(ladder_e, "_recorded_markets", None) or []):
                lo, hi, tk = m.get("floor_strike"), m.get("cap_strike"), m.get("ticker")
                h = _hours_to(m.get("close_time") or "")
                if lo is None or hi is None or not tk or h is None or h < 0:
                    continue
                try:
                    d = abs((float(lo) + float(hi)) / 2.0 - spot)
                except (TypeError, ValueError):
                    continue
                near.append((d, tk, h, m))
            for _, tk, h, m in sorted(near, key=lambda x: x[0])[:n_near]:
                if tk not in quotes:
                    quotes[tk] = (float(m.get("yes_bid_dollars") or 0),
                                  float(m.get("yes_ask_dollars") or 0), h, False)

        for tk in list(portfolio.positions.keys()):
            if tk in quotes:
                b, a, h, _ = quotes[tk]
                quotes[tk] = (b, a, h, True)
            else:
                bid, ask = portfolio._fresh_quote(tk)
                # Was a hard 0.0, which recorded held positions as already
                # expired (0.6% of book rows, concentrated in the final
                # minutes). Use the real close time when the ladder has it.
                ct = ((getattr(ladder_e, "_quotes", None) or {}).get(tk) or (0, 0, "", ""))[2]
                h = _hours_to(ct) if ct else None
                quotes[tk] = (bid, ask, h if h is not None and h >= 0 else 0.0, True)
        # PARALLEL FETCH. With BOOK_RECORD_NEAREST the cycle holds ~13 tickers;
        # fetched one at a time that took ~13s, so every ticker — held
        # positions included — was sampled only every ~18s (measured
        # 2026-11-17), and replays price exits off the most recent recorded
        # book. A few workers bring the cycle back near RECORD_BOOK_INTERVAL
        # without adding requests. Held positions go first. The shared client
        # session is already used concurrently by the price/scan/position
        # threads, and record_book() only enqueues.
        items = sorted(quotes.items(), key=lambda kv: not kv[1][3])

        def _one(item):
            tk, (bid, ask, hrs, held) = item
            recorder.record_book(tk, portfolio._orderbook(tk), bid, ask, hrs, spot, held)

        workers = max(1, int(getattr(_C, "BOOK_RECORD_WORKERS", 1) or 1))
        if workers == 1 or len(items) <= 1:
            for it in items:
                _one(it)
        else:
            with ThreadPoolExecutor(max_workers=workers) as ex:
                list(ex.map(_one, items))

    def summary_step():
        portfolio.summary()

    threads = [
        threading.Thread(target=_loop, args=(price_step, PRICE_FETCH, "price"),
                          daemon=True, name="price"),
        threading.Thread(target=_loop, args=(sync_step, SYNC_INTERVAL, "sync"),
                          daemon=True, name="sync"),
        threading.Thread(target=_loop, args=(position_step, POSITION_CHECK, "position"),
                          daemon=True, name="position"),
        threading.Thread(target=_loop, args=(scan_step, SCAN_INTERVAL, "scan"),
                          daemon=True, name="scan"),
        threading.Thread(target=_loop, args=(summary_step, 180, "summary"),
                          daemon=True, name="summary"),
        threading.Thread(target=_loop_paced, args=(book_step, RECORD_BOOK_INTERVAL, "book"),
                          daemon=True, name="book"),
    ]
    for th in threads:
        th.start()

    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\n  Shutting down...")
        stop_event.set()
        if recorder.ENABLED:
            recorder.close()
            print(f"  📼 {recorder.stats()}")
