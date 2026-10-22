import csv
import datetime
import os
import shutil
import threading
import time
import uuid
from pathlib import Path

from .instrument import ACTIVE as _PF_INST
_INSTRUMENT_NAME = _PF_INST.name

# Same namespacing as the recorder: a second instance must not append its fills
# to BTC's trade log, which every P&L tool reads as one book. BTC keeps
# trades.csv unchanged; another instrument writes trades_<NAME>.csv.
_LOG_PATH = Path(__file__).parent.parent / (
    "trades.csv" if _INSTRUMENT_NAME == "BTC" else f"trades_{_INSTRUMENT_NAME}.csv")
_LOG_FIELDS = ["timestamp", "action", "ticker", "side", "count", "price", "true_prob", "pnl", "peak_pnl_pct", "reason", "mode"]


def _ensure_log_schema() -> None:
    """Guarantee trades.csv on disk carries the current column set.

    The header was only ever written when the file did not already exist, so
    adding a field (peak_pnl_pct) left every row written afterwards one column
    wider than the header it would be read back against. csv.DictReader shifts
    silently rather than erroring: `reason` came back holding the peak number,
    `mode` held the reason, and the real mode was dropped. 66 of 300 rows were
    corrupt on read — enough to poison any analysis of the trade log.

    Migrate legacy rows up to the current field set instead of rotating the
    file, so no trade history is lost, and keep a one-time backup alongside.
    Matching by column name means future field additions or reorders migrate
    on the next start rather than silently desyncing again.
    """
    if not _LOG_PATH.exists():
        with open(_LOG_PATH, "w", newline="") as f:
            csv.DictWriter(f, fieldnames=_LOG_FIELDS).writeheader()
        return

    with open(_LOG_PATH, newline="") as f:
        rows = list(csv.reader(f))
    if rows and rows[0] == _LOG_FIELDS:
        return

    header, body = (rows[0], rows[1:]) if rows else (_LOG_FIELDS, [])
    migrated = []
    for r in body:
        # A row as wide as the current schema was written by current code and
        # is already in _LOG_FIELDS order; anything else predates the change
        # and maps by the on-disk header.
        names = _LOG_FIELDS if len(r) == len(_LOG_FIELDS) else header
        rec   = dict(zip(names, r))
        migrated.append({k: rec.get(k, "") for k in _LOG_FIELDS})

    backup = _LOG_PATH.with_name(f"{_LOG_PATH.stem}.pre-migration.csv")
    if not backup.exists():
        shutil.copyfile(_LOG_PATH, backup)
    with open(_LOG_PATH, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=_LOG_FIELDS)
        w.writeheader()
        w.writerows(migrated)
    print(f"  🗃  trades.csv migrated to current schema "
          f"({len(migrated)} rows, backup: {backup.name})")

# Only true process-mode flags are bound at import. Every TUNABLE constant is
# read module-qualified as _C.X at call time instead.
#
# WHY THIS MATTERS: `from .config import X` snapshots the value once, at import.
# A sweep that does `config.X = v` then rebinds nothing here, so the sweep runs
# the ORIGINAL value for every candidate and reports a flat/byte-identical
# curve — which reads as "this parameter does not matter" when it was never
# actually varied. That exact bug has now been found three times in this
# codebase (regime.py MOMENTUM_WINDOW_SECS, signals.py, and here). Live
# behaviour was never wrong; the TOOLING silently lied, which is worse, because
# a no-op sweep looks like a finished experiment.
#
# SCOPE, checked rather than assumed: no PAST result is void. Every existing
# sweep drives run_backtest(), and the backtest reads C.X module-qualified
# already (kalshi_btc_backtest.py:885 for the cooldowns), so cooldown_sweep.py
# and friends did vary what they claimed to vary. This closes a latent trap for
# anything that sweeps against the LIVE portfolio, which nothing does yet.
from . import config as _C
from .config import PAPER_CAPITAL
from .fees import taker_fee
from . import live_view
from . import recorder

_ORDER_CREATE_ENDPOINT = "/portfolio/events/orders"

# ─────────────────────────────────────────────
# PORTFOLIO — syncs from real Kalshi API
# ─────────────────────────────────────────────
class Portfolio:
    def __init__(self, client):
        self.client       = client
        self.positions    = {}
        self.trades       = 0
        self.realized_pnl = 0.0
        self.start_total  = 0.0
        self.peak_total   = 0.0   # running high-water mark — SESSION_STOP_PCT checks
                                  # against this, not start_total, so the breaker stays
                                  # a real drawdown guard after the account has grown
                                  # (start_total alone goes stale the moment equity
                                  # compounds past it — see 2026-07-06 60-day backtest
                                  # audit: -14.1% real drawdown while the "3% breaker"
                                  # never fired because it was still comparing against
                                  # the day-one balance).

        self.real_cash    = 0.0
        self.real_port    = 0.0
        self.stop_cooldowns: dict = {}   # ticker → expiry timestamp after stop loss
        # ticker → (fetched_at, yes_bid, yes_ask) from the order book. See
        # book_quote(): the bulk /markets feed lags the real book, so candidates
        # are re-priced against resting orders before a signal is believed.
        self._book_quote_cache: dict = {}
        self._session_day = None         # UTC date of the current session — see
                                         # _roll_session(). Without this the
                                         # SESSION_STOP_PCT breaker latches for
                                         # the life of the process.

        # Guards real_cash/real_port/positions/stop_cooldowns mutation now that
        # entry scanning and position management run on independent threads.
        # Network calls (order placement) stay OUTSIDE this lock so a slow buy
        # never blocks an exit — see positions.py "exits NEVER blocked".
        self.lock = threading.Lock()

        _ensure_log_schema()

    def _log_trade(self, action, ticker, side, count, price, true_prob=None,
                   pnl=None, peak_pnl_pct=None, reason=""):
        row = {
            "timestamp":    datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "action":       action,
            "ticker":       ticker,
            "side":         side,
            "count":        count,
            "price":        round(price, 4),
            "true_prob":    round(true_prob, 4) if true_prob is not None else "",
            "pnl":          round(pnl, 4) if pnl is not None else "",
            "peak_pnl_pct": round(peak_pnl_pct, 4) if peak_pnl_pct is not None else "",
            "reason":       reason,
            "mode":         "paper" if _C.PAPER_TRADING else "live",
        }
        with open(_LOG_PATH, "a", newline="") as f:
            csv.DictWriter(f, fieldnames=_LOG_FIELDS).writerow(row)

    def _roll_session(self) -> None:
        """Re-baseline the SESSION_STOP_PCT high-water mark on a new UTC day.

        WHY THIS EXISTS. can_trade() halts trading when total_value() is
        SESSION_STOP_PCT below peak_total, and peak_total only ever ratchets UP
        (sync() takes a max against it). Nothing lowered it, so the breaker had
        no way to un-trip: once tripped it stayed tripped for the life of the
        process.

        Observed 2026-08-15. Four consecutive stop_35% exits took the paper book
        to -$17.79 on $500 — past the 3% / $15.00 threshold — at 16:39. The
        process then sat alive and halted for 1 day 18 hours, scanning and
        refusing every signal, until it was noticed.

        The backtest never showed this because BacktestPortfolio._roll_session
        (kalshi_btc_backtest.py:467) re-baselines every simulated day, on the
        stated assumption that "the live bot is restarted each session". That
        assumption is what actually broke: the bot is now left up for days, so
        the backtest was modelling a daily reset the live path did not have —
        the same class of backtest/live divergence as RANGE_WIDTH and the
        momentum window, and it made SESSION_STOP_PCT untestable in the only
        place it was ever validated.

        Re-baselining to CURRENT equity rather than to start_total is
        deliberate: it keeps the breaker a real drawdown guard on the day's
        capital instead of resurrecting a stale day-one number, matching the
        reasoning already recorded on peak_total in __init__.
        """
        day = datetime.datetime.now(datetime.timezone.utc).date()
        if self._session_day is None:
            self._session_day = day
            return
        if day != self._session_day:
            self._session_day = day
            prev, self.peak_total = self.peak_total, self.total_value()
            print(f"  🔄 New session day ({day}) — drawdown baseline "
                  f"${prev:.2f} → ${self.peak_total:.2f}")

    def sync(self):
        if _C.PAPER_TRADING:
            with self.lock:
                if self.start_total == 0.0:
                    self.real_cash   = PAPER_CAPITAL
                    self.real_port   = 0.0
                    self.start_total = PAPER_CAPITAL
                    self.peak_total  = PAPER_CAPITAL
                    print(f"  📊 [PAPER] Session baseline: ${self.start_total:.2f}")
                else:
                    self._roll_session()
                    self.peak_total = max(self.peak_total, self.total_value())
            return
        try:
            b = self.client._request("GET", "/portfolio/balance")
            with self.lock:
                self.real_cash = b.get("balance", 0) / 100
                self.real_port = b.get("portfolio_value", 0) / 100
                if self.start_total == 0.0:
                    self.start_total = self.total_value()
                    self.peak_total  = self.start_total
                    print(f"  📊 Session baseline: ${self.start_total:.2f}")
                else:
                    self._roll_session()
                    self.peak_total = max(self.peak_total, self.total_value())
        except Exception as e:
            print(f"  ⚠️  Sync failed: {e}")

    def total_value(self) -> float:
        return self.real_cash + self.real_port

    def exposure(self) -> float:
        return sum(p["cost"] for p in self.positions.values())

    def market_value(self) -> float:
        """Mark-to-market value of open positions, from the latest liquidation
        price PositionManager records on each cycle (`last_bid`).

        exposure() sums what a position *cost*, not what it is *worth*. Paper
        mode set real_port from exposure() (app.py sync_step), so total_value()
        could not see an unrealized loss at all: four positions bought at $250
        each and collapsed to zero still reported a 0% drawdown, and
        SESSION_STOP_PCT only ever fired on realized P&L. Live mode never had
        this problem — real_port there is Kalshi's own mark-to-market
        portfolio_value — which meant the breaker being validated in paper was
        not the breaker that would run live. Falls back to entry for a position
        the manager has not marked yet (first cycle after a fill)."""
        with self.lock:
            return sum(
                p["count"] * p.get("last_bid", p["entry"])
                for p in self.positions.values()
            )

    def current_exposure(self) -> float:
        return max(self.real_port, self.exposure())

    def can_trade(self) -> bool:
        total = self.total_value()
        if self.peak_total > 0:
            loss_pct = 1 - total / self.peak_total
            if loss_pct > _C.SESSION_STOP_PCT:
                print(f"  🛑 Session stop ({loss_pct:.0%} down, ${total:.2f} vs peak ${self.peak_total:.2f})")
                return False
        if len(self.positions) >= _C.MAX_POSITIONS:
            print(f"  🛑 Max positions ({_C.MAX_POSITIONS})")
            return False
        if self.real_cash < _C.MIN_CASH_FLOOR:
            print(f"  🛑 Cash floor (${self.real_cash:.2f})")
            return False
        if (
            not _C.PAPER_TRADING
            and not self.positions
            and self.real_port > _C.UNTRACKED_EXPOSURE_LIMIT
        ):
            print(f"  🛑 Untracked live exposure (${self.real_port:.2f}); reconcile before new entries")
            return False
        exposure = self.current_exposure()
        if exposure >= total * _C.MAX_EXPOSURE_PCT:
            print(f"  🛑 Max exposure (${exposure:.2f} / ${total * _C.MAX_EXPOSURE_PCT:.2f})")
            return False
        # MIN_CASH_PCT reserve check was here — redundant. MAX_EXPOSURE_PCT
        # already caps positions at 18% of total → cash floor is implicitly
        # 82%. MIN_CASH_FLOOR still guards the absolute-dollar minimum above.
        return True

    @staticmethod
    def kelly_fraction(true_prob: float, ask: float) -> float:
        """Quarter-Kelly fraction for binary bet, capped at KELLY_CAP.

        Binary Kelly: f* = (p × (1/ask) − 1) / ((1−ask)/ask)
                        = (p − ask) / (1 − ask)
        Quarter-Kelly multiplier keeps us well inside the Kelly curve.
        Falls back to MAX_TRADE_PCT when edge is zero or negative."""
        if ask <= 0 or ask >= 1 or true_prob <= ask:
            # No edge → no size. Was MAX_TRADE_PCT — i.e. maximum size on a
            # zero/negative-edge input — only saved by the caller's MIN_EDGE
            # recheck upstream.
            return 0.0
        edge   = true_prob - ask
        f_star = edge / (1.0 - ask)
        return min(_C.KELLY_CAP, max(0.005, f_star * _C.KELLY_FRACTION))

    def budget(self, trade_pct: float = _C.MAX_TRADE_PCT) -> float:
        total         = self.total_value()
        max_trade     = total * trade_pct
        exposure_room = total * _C.MAX_EXPOSURE_PCT - self.current_exposure()
        # MIN_CASH_PCT reserve removed — MAX_EXPOSURE_PCT already caps cash
        # deployment at 82% of total (18% max in positions).
        return max(0, min(max_trade, self.real_cash, exposure_room))

    def live_positions(self) -> list[dict]:
        if _C.PAPER_TRADING:
            return []
        data = self.client._request("GET", "/portfolio/positions", params={"limit": 100})
        positions = []
        for pos in data.get("market_positions", []):
            position = abs(float(pos.get("position_fp") or 0))
            exposure = float(pos.get("market_exposure_dollars") or 0)
            if position > 0 or exposure > 0:
                positions.append(pos)
        return positions

    def cancel_resting_orders(self) -> int:
        if _C.PAPER_TRADING:
            return 0
        try:
            data = self.client._request("GET", "/portfolio/orders", params={"status": "resting"})
        except Exception as e:
            print(f"  ⚠️  Could not fetch resting orders: {e}")
            return 0
        canceled = 0
        for order in data.get("orders", []):
            order_id = order.get("order_id") or order.get("id")
            if not order_id:
                continue
            try:
                self.client._request("DELETE", f"{_ORDER_CREATE_ENDPOINT}/{order_id}")
                canceled += 1
            except Exception as e:
                print(f"  ⚠️  Could not cancel order {order_id}: {e}")
        if canceled:
            print(f"  🧯 Canceled {canceled} resting order(s) at startup")
        return canceled

    def startup_safety_check(self) -> bool:
        if _C.PAPER_TRADING:
            return True
        self.cancel_resting_orders()
        positions = self.live_positions()
        if not positions:
            return True
        print("  🛑 Live positions already exist. Refusing to start unmanaged.")
        for pos in positions:
            print(
                f"     {pos.get('ticker')} position={pos.get('position_fp')} "
                f"exposure=${float(pos.get('market_exposure_dollars') or 0):.2f}"
            )
        return False

    def cancel_order(self, order: dict, label: str) -> None:
        if order.get("status") in {"canceled", "cancelled", "executed", "filled"}:
            return
        order_id = (
            order.get("order_id")
            or order.get("id")
        )
        if not order_id:
            print(f"  ⚠️  {label} resting but no order_id returned")
            return
        try:
            self.client._request("DELETE", f"{_ORDER_CREATE_ENDPOINT}/{order_id}")
            print(f"  🧯 Canceled resting {label}: {order_id}")
        except Exception as e:
            print(f"  ⚠️  Cancel {label} failed: {e}")

    def order_payload(
        self,
        ticker: str,
        action: str,
        side: str,
        count: int,
        price: float,
        reduce_only: bool = False,
    ) -> dict:
        if action not in {"buy", "sell"}:
            raise ValueError(f"unsupported order action: {action!r}")
        if side not in {"yes", "no"}:
            raise ValueError(f"unsupported outcome side: {side!r}")

        # The V2 event-order endpoint is a single YES-leg book: bid means buy
        # YES and ask means sell YES. Keep callers expressed in outcome terms
        # and translate only here. Buying NO at 38c is therefore an ASK at a
        # 62c YES-leg price; selling NO is the complementary BID.
        long_yes = (action == "buy" and side == "yes") or (
            action == "sell" and side == "no"
        )
        v2_side = "bid" if long_yes else "ask"
        yes_leg_price = price if side == "yes" else 1.0 - price
        price_str = f"{max(0.01, min(0.99, yes_leg_price)):.4f}"
        payload = {
            "ticker": ticker,
            "side": v2_side,
            "count": str(count),
            "price": price_str,
            "time_in_force": "immediate_or_cancel",
            "self_trade_prevention_type": "taker_at_cross",
            "client_order_id": f"btc-v43-{int(time.time() * 1000)}-{uuid.uuid4().hex[:8]}",
            "cancel_order_on_pause": True,
        }
        if reduce_only:
            payload["reduce_only"] = True
        return payload

    @staticmethod
    def _parse_fill(result: dict, fallback_price: float,
                    outcome_side: str = "yes") -> tuple:
        """Extract (filled_count, avg_fill_price_dollars) from an order
        response. Kalshi wraps the order as {"order": {...}}; fill-count field
        naming varies (fill_count / fill_count_fp / taker_fill_count) and avg
        price may come as average_fill_price (dollars) or taker_fill_cost
        (total cents), so parse defensively rather than pinning one shape."""
        order  = result.get("order", result)
        filled = 0
        for key in ("fill_count", "fill_count_fp", "taker_fill_count"):
            v = order.get(key)
            if v is not None:
                filled = int(float(v))
                break
        if filled <= 0:
            return 0, 0.0
        avg = order.get("average_fill_price")
        if avg is not None:
            yes_price = float(avg)
            return filled, yes_price if outcome_side == "yes" else 1.0 - yes_price
        cost_c = order.get("taker_fill_cost")
        if cost_c is not None:
            return filled, float(cost_c) / filled / 100.0
        return filled, fallback_price

    def _fresh_quote(self, ticker: str, attempts: int = 3) -> tuple:
        """Fetch the live best bid/ask for `ticker` directly, bypassing the
        ladder's up-to-LADDER_CACHE_SECONDS-old snapshot, so entries price off
        the actual current market rather than a quote that may have moved.
        Returns (0.0, 0.0) on failure so the caller aborts the trade rather
        than acting on stale/fallback data.

        Retries before giving up. This is the FIRST gate every entry passes, and
        a single transient timeout here used to kill a fully-validated signal
        silently — no log line, no recorder entry, nothing to distinguish "the
        market moved" from "one HTTP call blipped". Observed 2026-08-11 on a
        BOUNDARY_NO with z=+3.54 and 1.19x overpricing: signal printed, no order,
        no trace. Aborting on a real quote failure is right; aborting on one
        dropped packet is not.
        """
        last_err = None
        for i in range(max(1, attempts)):
            try:
                m   = self.client._request("GET", f"/markets/{ticker}", timeout=8)
                mkt = m.get("market", m)
                bid = float(mkt.get("yes_bid_dollars") or 0)
                ask = float(mkt.get("yes_ask_dollars") or 0)
                if bid > 0 and ask > 0:
                    return bid, ask
                last_err = f"empty quote (bid={bid}, ask={ask})"
            except Exception as e:
                last_err = f"{type(e).__name__}: {e}"
            if i + 1 < attempts:
                time.sleep(0.35 * (i + 1))
        self._log_reject(ticker, f"fresh quote failed after {attempts} tries — {last_err}")
        return 0.0, 0.0

    def _log_reject(self, ticker: str, why: str) -> None:
        """Say why an entry was dropped. buy()/buy_no() abort through several
        guards that all used to `return False` silently, so a signal could be
        printed and then vanish with no way to tell which gate stopped it."""
        msg = f"🚫 skipped {ticker[-18:]} — {why}"
        if live_view.ENABLED:
            live_view.log_event(msg)
        else:
            print(f"  {msg}")

    def _orderbook(self, ticker: str) -> dict:
        """Fetch live order-book depth for `ticker`. Only resting bids exist on
        Kalshi's book (both sides are buy orders — "selling" YES is a NO bid) —
        yes_levels are resting buy-YES orders, no_levels are resting buy-NO
        orders. Returns {} on failure so callers can treat it as no liquidity."""
        try:
            book = self.client.get_orderbook(ticker) or {}
            return {"yes": book.get("yes") or [], "no": book.get("no") or []}
        except Exception as e:
            print(f"  ⚠️  orderbook fetch failed {ticker[-18:]}: {e}")
            return {"yes": [], "no": []}

    def try_maker_fill(self, ticker: str) -> bool:
        """Fill a rested profit exit if the book has reached its limit.

        Called every position-check tick. Returns True when the position was
        closed at the resting price, paying NO taker fee — Kalshi charges the
        taker only.

        THE FILL TEST IS CONSERVATIVE AND MUST STAY THAT WAY. Our order is
        filled here only when the standing bid on our side reaches our price,
        i.e. someone came to us. A real resting order can also be hit by a
        taker crossing the spread without top-of-book ever printing there, so
        this UNDERCOUNTS fills. That is the safe direction: a maker simulation
        that flatters itself silently inflates every paper result that follows,
        which is worse than the fee it is trying to save.

        THE ORDER IS PEGGED, NOT PARKED. The ladder re-runs the exit tiers on
        the position every tick, so as long as the profit rule keeps firing
        sell() overwrites maker_rest one tick inside the CURRENT bid. The limit
        therefore follows the market instead of going stale, and `since` is a
        last-repriced stamp rather than an age. If the profit rule stops firing
        the last limit simply stays put: it can only fill if someone bids up to
        it, which is a price we were happy with when we set it.

        Cancels itself if the position is gone or the count has gone to zero.
        There is no timeout and no cancel-on-drift — see the MAKER EXIT note in
        sell() for why.
        """
        with self.lock:
            pos = self.positions.get(ticker)
            rest = (pos or {}).get("maker_rest")
        if not pos or not rest:
            return False

        is_no = bool(pos.get("is_no"))
        book = self._orderbook(ticker)
        levels = book.get("no" if is_no else "yes") or []
        best = 0.0
        for lv in levels:
            p = self._parse_level(lv)
            if p is not None:
                best = max(best, p[0])
        best /= 100.0
        if best <= 0:
            return False

        # Someone is bidding at or above our limit — we get our price.
        if best + 1e-9 < rest["price"]:
            return False

        count = int(pos.get("count") or 0)
        if count <= 0:
            with self.lock:
                self.positions.get(ticker, {}).pop("maker_rest", None)
            return False

        px = rest["price"]
        with self.lock:
            pos = self.positions.get(ticker)
            if not pos:
                return False
            pos.pop("maker_rest", None)
            cost_basis = pos["cost"]
            # NO taker fee: this is a maker fill.
            self.real_cash += px * count
            self.real_port = max(0.0, self.real_port - cost_basis)
            pnl = (px - pos["entry"]) * count
            self.realized_pnl += pnl
            peak_val = pos.get("peak_bid", pos["entry"])
            peak_pct = ((peak_val - pos["entry"]) / pos["entry"]
                        if pos["entry"] > 0 else 0.0)
            self.positions.pop(ticker, None)
            self.trades += 1

        reason = f"{rest['reason'].strip()} (maker)"
        self._log_trade("sell", ticker, "no" if is_no else "yes", count, px,
                        pnl=pnl, peak_pnl_pct=peak_pct, reason=reason)
        # log_trade, NOT log_event. They feed different panels: log_trade goes to
        # TRADE LOG, log_event to RECENT EVENTS, which is a short rolling buffer.
        # This closed a position, so it belongs with every other exit — logging
        # it as an event made a maker fill vanish from the panel where you look
        # for exits, while its buy stayed there. Caught live on the FIRST real
        # maker exit, 2026-09-28 KXBTC-26SEP2816-B83450 (14 @ 0.71 -> 0.85).
        # trades.csv was always correct; this was observability only.
        if live_view.ENABLED:
            live_view.log_trade(
                f"📤 SELL ✅ [{reason.strip():18}] {ticker[-18:]} "
                f"x{count} @ ${px:.3f} pnl=${pnl:+.2f} — MAKER, no fee")
        else:
            mode = "[PAPER] " if _C.PAPER_TRADING else ""
            print(f"  📤 {mode}SELL ✅ [{reason:22}] {ticker[-22:]} "
                  f"x{count} @ ${px:.4f} pnl=${pnl:+.4f} — MAKER, no fee")
        live_view.drop_position(ticker)
        return True

    def cancel_maker_rest(self, ticker: str) -> None:
        """Drop a resting exit. Called before any urgent exit crosses, so a
        stop is never competing with our own stale limit."""
        with self.lock:
            pos = self.positions.get(ticker)
            if pos and pos.pop("maker_rest", None):
                live_view.log_event(f"↩️  cancelled rest {ticker[-18:]}")

    def book_quote(self, ticker: str) -> tuple:
        """(yes_bid, yes_ask) from the ORDER BOOK, or (0.0, 0.0) on failure.

        WHY THIS EXISTS. The ladder prices every candidate off the bulk
        /markets feed, and that feed LAGS the real book. Measured 2026-09-03,
        twelve three-way samples taken 0.1-0.2s apart: the order book agreed
        with /markets/<ticker> 7/12 and with bulk /markets only 1/12, with gaps
        up to 5c. On a recorded example (B81450, 23:52 UTC) the bulk feed
        reported a 0.16 YES bid for ~30 seconds while the book's best resting
        YES bid was 0.06-0.08 — the bulk value was what the book had held ten
        seconds earlier.

        The bias is one-directional and it matters: overprice_r = yes_bid /
        true_prob, so a stale-high bid inflates the ratio on exactly the
        contracts that then cannot fill. 2026-09-08 overnight, all seven
        signals were phantom, one of them pricing a 0.27 YES bid against a book
        whose best bid was 0.06.

        BOTH SIDES ARE BIDS on Kalshi — "selling" YES is a resting NO buy — so
        the YES ask is derived as 1 - (best NO bid), not read directly. Getting
        that inversion wrong would silently corrupt every ratio, which is what
        test_book_quote.py pins.

        Cached briefly so a scan that evaluates the same ticker repeatedly costs
        one fetch rather than one per candidate per tick.
        """
        now = time.time()
        ttl = getattr(_C, "BOOK_QUOTE_CACHE_SECS", 2.0)
        hit = self._book_quote_cache.get(ticker)
        if hit and now - hit[0] < ttl:
            return hit[1], hit[2]

        book = self._orderbook(ticker)
        def _top(levels):
            best = 0.0
            for lv in levels or []:
                p = self._parse_level(lv)
                if p is not None:
                    best = max(best, p[0])
            return best / 100.0

        yes_bid = _top(book.get("yes"))
        no_bid  = _top(book.get("no"))
        yes_ask = (1.0 - no_bid) if no_bid > 0 else 0.0
        if not (0.0 < yes_bid < 1.0) or not (0.0 < yes_ask <= 1.0) or yes_ask <= yes_bid:
            # An empty or crossed book is not a price. Return (0,0) so callers
            # fall back to their existing path instead of trading on nonsense.
            self._book_quote_cache[ticker] = (now, 0.0, 0.0)
            return 0.0, 0.0
        self._book_quote_cache[ticker] = (now, yes_bid, yes_ask)
        return yes_bid, yes_ask

    def executable_exit(self, ticker: str, count: int, is_no: bool) -> tuple:
        """(filled, blended_price) that `count` lots would ACTUALLY clear at.

        The exit ladder in positions.py decides against `1 - yes_ask`, a
        top-of-book quote with no quantity attached, while sell() fills by
        walking real depth. On 2026-08-21 that gap turned an `edge_gone`
        take-profit into -$1.82: the decision saw a winner, 14 lots cleared 13c
        lower. Recorded order attempts put the median gap at 0.00% but p10 at
        -13.7% and the worst at -75.5% — usually free, occasionally ruinous.

        Returns (0, None) when the book is empty so callers can distinguish
        "no liquidity" from "priced at zero".
        """
        levels = self._orderbook(ticker).get("no" if is_no else "yes") or []
        filled, px = self._walk_book(levels, max(1, int(count)))
        return (filled, px) if filled > 0 else (0, None)

    @staticmethod
    def _walk_book(levels: list, target_qty: int, transform=None,
                    limit_price_c: float = None) -> tuple:
        """Simulate an IOC-limit fill against real resting depth instead of
        assuming infinite size at the flat top-of-book quote — paper mode was
        sizing positions (hundreds-to-thousands of contracts) purely off
        dollar budget with no check against what's actually resting in the
        book (typically only 1-4k contracts total, spread across many price
        levels). Walks levels best-price-first, consuming worse levels only
        once better ones are exhausted, so size beyond real depth gets a
        realistically worse blended price instead of a fantasy fill.
        `transform` converts a complementary-side price (cents) into the
        effective price for this side (e.g. buying YES matches NO bids at
        effective price 100-p). `limit_price_c` caps how far the walk can go
        (cents) — a real IOC-limit order never fills worse than its limit, so
        without this cap a thin book can blend the fill price far past what
        the signal was validated against (e.g. a snipe quoted at 17c filling
        at an average of 37c, blowing through SNIPE_MAX_ENTRY_PRICE).
        Returns (filled_qty, avg_price_dollars); (0, 0.0) if no depth at all."""
        if not levels or target_qty <= 0:
            return 0, 0.0
        parsed = [Portfolio._parse_level(lv) for lv in levels]
        parsed = [lv for lv in parsed if lv is not None]
        ordered = sorted(parsed, key=lambda lv: lv[0], reverse=True)
        filled  = 0
        cost_c  = 0.0
        for price_c, qty in ordered:
            if filled >= target_qty:
                break
            eff = transform(price_c) if transform else price_c
            if limit_price_c is not None and eff > limit_price_c:
                break
            take = min(int(qty), target_qty - filled)
            if take <= 0:
                continue
            cost_c += take * eff
            filled += take
        if filled == 0:
            return 0, 0.0
        return filled, (cost_c / filled) / 100.0

    @staticmethod
    def _parse_level(lv) -> tuple | None:
        """Normalize one orderbook level to (price_cents, qty) regardless of
        whether the API returns [price, qty] pairs or {"price":.., "quantity":..}
        objects. Verified against a live KXBTC book 2026-07-28: levels come back
        as [price_cents, "qty_string"] — a float price and a STRING quantity —
        sorted ASCENDING, so top-of-book is the last element, not the first.
        _walk_book re-sorts descending and consumes highest-price-first, which is
        correct for both directions: selling YES wants the highest YES bid, and
        buying YES matches NO bids where the highest NO price is the cheapest
        effective YES. Still fails soft on an unexpected format rather than
        crashing a live sell/buy."""
        try:
            if isinstance(lv, (list, tuple)) and len(lv) >= 2:
                return float(lv[0]), float(lv[1])
            if isinstance(lv, dict):
                price = lv.get("price", lv.get("yes_price", lv.get("no_price")))
                qty   = lv.get("quantity", lv.get("qty", lv.get("count")))
                if price is not None and qty is not None:
                    return float(price), float(qty)
        except (TypeError, ValueError):
            pass
        return None

    def buy(self, contract: dict, true_prob: float, dist=None, spot: float = None,
            vol: float = None, regime: dict = None, is_snipe: bool = False,
            count_override: int = None) -> bool:
        """Buy YES contracts. Position size is Kelly-derived (quarter-Kelly, capped)
        for normal entries, or fixed SNIPE_TRADE_PCT for is_snipe entries — Kelly
        sizing off a noisy deep-OTM tail probability isn't trustworthy enough to
        let it drive size on a lottery-ticket bet.

        `count_override` forces an exact contract count, for a caller whose size
        is decided elsewhere. The wing is the case that needs it: app.py computed
        wing.size_for(no_count) and then never passed it anywhere, so the value
        reached only the log string while Kelly did the real sizing. Observed
        live 2026-09-01 12:52:26 — the panel said "YES x13", the fill was 29,
        because Kelly saw true=48% against a $0.41 ask and leaned in. That made
        the wing $11.89 of capital against its own NO leg's $9.62, inverting the
        1:2 split wing.py documents and rendering WING_SIZE_RATIO inert.

        The override is still subject to every guard below it — cash, budget,
        MAX_POSITIONS, and the real depth walk — so it can only ever size DOWN
        from what it asks for, never past a limit.
        """
        ticker    = contract["ticker"]
        bid, ask  = self._fresh_quote(ticker)
        if ask <= 0 or bid <= 0 or ask <= bid or ask > _C.MAX_ASK:
            return False
        spread = ask - bid
        # Cent precision. Kalshi quotes on a 1c grid but binary float
        # subtraction does not: 0.33 - 0.28 is 0.050000000000000044 while
        # 0.38 - 0.33 is 0.04999999999999999. Against MAX_SPREAD = 0.05 a
        # spread of EXACTLY five cents was therefore accepted or rejected
        # depending on which cents composed it — 41% of the 95 possible 5c
        # spreads were wrongly rejected. Observed 2026-08-25 killing a
        # watchlist fill at a -25.3% discount: "spread $0.050 over MAX_SPREAD
        # $0.05". Same class as the taker_fee ceil bug (fees.py).
        #
        # This is the YES path, where `ask` IS the capital at risk, so both the
        # absolute and percentage tests are meaningful here. The NO path below
        # measures against the NO cost instead — see the note there.
        if round(spread, 9) > _C.MAX_SPREAD or round(spread / ask, 9) > _C.MAX_SPREAD_PCT:
            return False
        p_info = None
        if dist is not None and spot is not None and vol is not None and regime is not None:
            p_info = dist.posterior_prob(
                contract, spot, vol, contract.get("hours", 0.0), regime,
                bid=bid, ask=ask,
            )
            true_prob = p_info["true_prob"]
        # The wing may carry its OWN edge floor. It is a different instrument
        # from the main book — an ATM band bought as a companion leg, not a
        # standalone signal — so forcing it through MIN_EDGE couples two
        # unrelated decisions. None keeps the shared floor, which is the
        # historical behaviour.
        _min_edge = _C.MIN_EDGE
        if contract.get("signal") == "WING" and _C.WING_MIN_EDGE is not None:
            _min_edge = _C.WING_MIN_EDGE
        if true_prob - ask < _min_edge:
            return False
        limit = ask

        no_levels = self._orderbook(ticker)["no"] if _C.PAPER_TRADING else []

        with self.lock:
            if ticker in self.positions:
                return False
            # Re-check under lock: can_trade() runs once per scan tick, but up
            # to 4 signals (YES/NO/BOUNDARY_NO/SNIPE) can each call buy in that
            # tick — without this, MAX_POSITIONS could be exceeded by 3.
            if len(self.positions) >= _C.MAX_POSITIONS:
                return False
            kelly_pct = _C.SNIPE_TRADE_PCT if is_snipe else Portfolio.kelly_fraction(true_prob, ask)
            budget    = self.budget(trade_pct=kelly_pct)
            count     = int(budget / limit) if limit > 0 else 0

            if count_override is not None:
                # Caller-decided size. Budget still binds — an override cannot
                # spend more than Kelly's own allowance would have, so a wing
                # can never become the larger position by asking for it.
                count  = max(0, int(count_override))
                budget = max(budget, self.budget(trade_pct=_C.MAX_TRADE_PCT))

            # Kelly rounds to 0 — fall back to 1 contract within MAX_TRADE_PCT
            if count <= 0 and count_override is None:
                fallback_pct = _C.SNIPE_TRADE_PCT if is_snipe else _C.MAX_TRADE_PCT
                budget = self.budget(trade_pct=fallback_pct)
                count  = int(budget / limit) if limit > 0 else 0

            cost = limit * count
            if cost > self.real_cash or cost > budget or count <= 0:
                return False
            wanted = count

            if _C.PAPER_TRADING:
                # Cap the fill to real resting depth (buying YES matches NO bids,
                # effective yes price = 1 - no_price) instead of assuming the
                # full Kelly-sized count fills at the flat quoted ask.
                filled, fill_price = self._walk_book(
                    no_levels, count, transform=lambda p: 100 - p,
                    limit_price_c=limit * 100)
                if filled <= 0:
                    # Report the BEST bid and the arithmetic, not no_levels[:3].
                    #
                    # These levels are sorted ASCENDING by price, so the first
                    # three are the WORST bids on the book — typically 1-5c.
                    # _walk_book walks best-price-first and was always finding
                    # the real level, but the diagnostic showed the bottom of
                    # the book and read as "the NO side is hollow". That cost a
                    # wrong root-cause call on 2026-09-26 (wing declines blamed
                    # on absent depth at an effective 97-99c, when the true best
                    # bid was ~66c and the miss was ~2c).
                    _best = 0.0
                    for _l in no_levels:
                        try:
                            _best = max(_best, float(
                                _l[0] if isinstance(_l, (list, tuple))
                                else _l.get("price")))
                        except Exception:
                            pass
                    _eff = (1.0 - _best / 100.0) if _best > 0 else None
                    if _eff is None:
                        print(f"  ⚠️  BUY no book: {ticker[-22:]} "
                              f"wanted={count} — nothing resting at all")
                    else:
                        # "no depth" is the wrong words and sent the 2026-09-26
                        # wing diagnosis down the wrong path. A refusal here is
                        # almost never absent size: the measured case is 64
                        # levels with hundreds of contracts resting 2-3c above
                        # our limit. Say which of the two it actually is.
                        print(f"  ⚠️  BUY limit too low: {ticker[-22:]} "
                              f"wanted={count} limit=${limit:.2f} but best "
                              f"offer is ${_eff:.2f} (short {_eff - limit:+.2f}, "
                              f"{len(no_levels)} levels resting)")
                    return False
                count = filled
                ask   = fill_price
                cost  = ask * count
                recorder.record_order("buy", ticker, "yes", bid, ask,
                                       {"no": no_levels}, limit, wanted,
                                       filled, fill_price,
                                       reason="snipe" if is_snipe else "",
                                       true_prob=true_prob)
                # Kalshi charges the taker on entry. Omitting it overstated
                # every paper result by ~1.8-2.5% of deployed capital.
                self.real_cash -= cost + (taker_fee(filled, fill_price)
                                          if _C.CHARGE_FEES else 0.0)

        if not _C.PAPER_TRADING:
            try:
                result = self.client._request(
                    "POST",
                    _ORDER_CREATE_ENDPOINT,
                    json_body=self.order_payload(ticker, "buy", "yes", count, limit),
                )
                filled, avg_px = Portfolio._parse_fill(result, ask)
                if filled <= 0:
                    print(f"  ⚠️  BUY IOC not filled (limit=${limit:.4f})")
                    self.cancel_order(result.get("order", result), "BUY")
                    return False
                ask   = avg_px
                count = filled
                cost  = ask * count
                recorder.record_order("buy", ticker, "yes", bid, ask, None,
                                       limit, count, filled, ask,
                                       reason="snipe" if is_snipe else "",
                                       true_prob=true_prob)
                with self.lock:
                    self.real_cash -= cost
                    self.real_port += cost
            except Exception as e:
                body = ""
                if hasattr(e, "response") and e.response is not None:
                    body = f" — {e.response.text}"
                print(f"  ❌ BUY {ticker[-18:]}: {e}{body}")
                return False

        with self.lock:
            self.trades += 1
            self.positions[ticker] = {
                "count":          count,
                "entry":          ask,
                "cost":           cost,
                "peak":           ask,
                "true_prob":      true_prob,
                "true_prob_prev": true_prob,
                "true_prob_curr": true_prob,
                "posterior_prob": true_prob,
                "prior_prob":     (p_info or contract).get("prior_prob"),
                "market_prob":    (p_info or contract).get("market_prob"),
                "market_weight":  (p_info or contract).get("market_weight"),
                "contract":       contract,
                "close_time":     contract.get("close_time", ""),
                # Wall-clock open, for config.MIN_HOLD_SECS. Without it nothing
                # stops a position being opened and closed on consecutive 2s
                # scans, which the live book shows is 0-for-7.
                "opened":         time.time(),
                "is_no":          False,
                "is_snipe":       is_snipe,
                # Hours to expiry at entry — TIER 6 uses this to tell a position
                # held into its final bars from one opened there, which never had
                # stop coverage at all. See positions.py.
                "entry_hours":    float(contract.get("hours") or 0.0),
            }
        edge     = true_prob - ask
        itm_str  = "✅ITM" if contract["itm"] else ("❌OTM " + str(round(contract["otm_dist"])))
        mode     = "[PAPER] " if _C.PAPER_TRADING else ""
        tag      = "🎯SNIPE " if is_snipe else ""
        if live_view.ENABLED:
            live_view.log_trade(
                f"📥 {tag}BUY {ticker[-18:]} x{count} @ ${ask:.3f} "
                f"true={true_prob:.0%} edge={edge:.0%} {itm_str}"
            )
        else:
            print(f"  📥 {mode}{tag}BUY [{contract['type']:5}] {ticker[-22:]} "
                  f"x{count} @ ${ask:.4f} true={true_prob:.0%} edge={edge:.0%} {itm_str}")
        self._log_trade("buy", ticker, "yes", count, ask, true_prob,
                         reason="snipe" if is_snipe else "")
        return True

    def buy_no(self, contract: dict, true_prob: float, dist=None,
               spot: float = None, vol: float = None,
               regime: dict = None) -> bool:
        """Buy NO contracts (fade an overpriced YES)."""
        ticker       = contract["ticker"]
        bid, yes_ask = self._fresh_quote(ticker)
        if yes_ask <= 0 or bid <= 0 or yes_ask <= bid:
            # _fresh_quote already logged the failure reason
            return False
        spread = yes_ask - bid
        # MEASURE THE SPREAD AGAINST WHAT THIS PATH ACTUALLY PAYS.
        #
        # The spread in dollars is identical on both legs (no_ask - no_bid =
        # yes_ask - yes_bid), but what it COSTS depends on the capital at risk,
        # and a NO buyer risks 1 - yes_bid, not yes_ask. Dividing by yes_ask
        # measured the wrong leg — and BOUNDARY_NO targets yes_ask 0.10-0.65 by
        # construction, so the denominator was always the small one and the
        # ratio always inflated:
        #
        #     yes 0.15/0.20 -> NO cost 0.850, spread 5c = 25% of yes_ask
        #                                                  6% of what you risk
        #     yes 0.10/0.14 -> NO cost 0.900, spread 4c = 29% of yes_ask
        #                                                  4% of what you risk
        #
        # So the gate rejected hardest exactly where trading is CHEAPEST: the
        # high-cost, deep-OTM NOs this strategy is built to buy. An absolute
        # cent cap has the same defect in a different form — 5c is 6% of an 85c
        # NO and 33% of a 15c one — so on this path the percentage against the
        # NO cost is the whole economic test and the absolute cap is dropped.
        #
        # Cent precision matters too: float subtraction makes an exact 5c
        # spread 0.050000000000000044 for some cent pairs and 0.04999999999999999
        # for others, so 41% of the 95 possible 5c spreads were wrongly
        # rejected. Observed 2026-08-25 killing a watchlist fill at a -25.3%
        # discount: "spread $0.050 over MAX_SPREAD $0.05". Same class as the
        # taker_fee ceil bug (fees.py).
        no_cost_q = 1.0 - bid
        spread_pct = spread / no_cost_q if no_cost_q > 0 else 1.0
        if round(spread_pct, 9) > _C.MAX_SPREAD_PCT:
            self._log_reject(ticker, f"spread ${spread:.3f} ({spread_pct:.0%} of "
                                     f"${no_cost_q:.3f} NO cost) over "
                                     f"MAX_SPREAD_PCT {_C.MAX_SPREAD_PCT:.0%}")
            return False
        p_info = None
        if dist is not None and spot is not None and vol is not None and regime is not None:
            p_info = dist.posterior_prob(
                contract, spot, vol, contract.get("hours", 0.0), regime,
                bid=bid, ask=yes_ask,
            )
            true_prob = p_info["true_prob"]

        # Re-validate the mispricing against the fresh quote before committing.
        # buy() rechecks MIN_EDGE against the live ask for exactly this reason:
        # the signal was ranked off a ladder snapshot up to
        # LADDER_CACHE_SECONDS old, and _fresh_quote() exists precisely so we
        # don't trade a market that has since moved. This side had no such
        # recheck — if YES cheapened between the scan and order submission the
        # overpricing that justified the fade could be entirely gone and the NO
        # was bought anyway. BOUNDARY_NO carries its own (lower) bar because
        # the z-score extreme supplies independent conviction.
        # WATCHLIST FILLS ARE EXEMPT FROM THE RATIO RECHECK, and must be.
        #
        # The ratio gate is a SELECTION test — it is how a candidate is found.
        # The watchlist exists because those selection gates going stale IS the
        # discount: as spot drifts toward the band, true_prob rises, the ratio
        # collapses, and find_boundary_no stops firing precisely while the
        # contract gets cheap. Re-imposing the selection gate at execution
        # undoes the entire feature.
        #
        # It is not a close call, it is arithmetic. From the identity below,
        # ratio = bid / true_p, and a dip IS yes_bid falling. Every cent of
        # discount the watchlist waits for lowers the ratio. So the deeper the
        # discount, the more certain this gate rejects it — the gate is
        # anti-correlated with the strategy it guards, and can only ever refuse
        # what the watchlist finds.
        #
        # Observed 2026-08-25, the first fill the watchlist ever produced:
        #   ⏳→📉 WATCHLIST C-26AUG2509-B79150 $0.740 (ref $0.870, -14.9%) true=21%
        #   🚫 skipped — overpricing 1.19x fell under 1.60x (bid $0.240)
        # A 14.9% discount the model still valued, thrown away for being
        # discounted. It also made live unable to reproduce the policy that was
        # measured: the n=14 / +12.0% replay applied no ratio recheck at fill.
        #
        # What is NOT exempt is the net-edge check below. That is a VALUATION
        # test — whether the contract is worth its price at the moment of
        # buying — and it stays live on the fresh quote. Freezing valuation at
        # arming time is how you buy a knife: if spot walked into the band,
        # true_prob genuinely rose and the NO is genuinely worth less. Lock the
        # selection criteria, never the valuation.
        _from_watchlist = contract.get("watchlist_ref") is not None
        min_ratio = (_C.BOUNDARY_NO_OVERPRICING_MIN
                     if contract.get("signal") == "BOUNDARY_NO"
                     else _C.NO_OVERPRICING_MIN)
        if true_prob <= 0:
            self._log_reject(ticker, "true_prob <= 0 on the fresh quote")
            return False
        if not _from_watchlist and bid / true_prob < min_ratio:
            _r = bid / true_prob
            self._log_reject(ticker, f"overpricing {_r:.2f}x fell under {min_ratio:.2f}x "
                                     f"on the fresh quote (bid ${bid:.3f})")
            return False

        # The RATIO gate above does not imply the ABSOLUTE edge gate, and for the
        # contracts BOUNDARY_NO actually trades it is close to vacuous. Since
        # no_cost = 1 - bid:
        #     net_edge = (1 - true_p) - (1 - bid) = bid - true_p
        #     ratio    = bid / true_p
        #     =>  net_edge = true_p * (ratio - 1)
        # At BOUNDARY_NO_OVERPRICING_MIN = 1.15, clearing a 0.05 net edge needs
        # true_p >= 0.333 — but this signal deliberately targets OTM continuation
        # contracts far below that. So a contract selected at true_p 0.10 /
        # bid 0.15 (ratio 1.50) still cleared the fresh-quote recheck after the
        # bid decayed to 0.115, a 23% adverse move, entering at net_edge 0.015 —
        # under a third of the bar find_boundary_no (signals.py) required to
        # select it in the first place.
        #
        # The synthetic fill path already re-checks this at the next bar's open
        # (kalshi_btc_backtest.py:1239). Live did not, so live could fill trades
        # the backtest would refuse — a parity gap in the direction that costs
        # money. Mirrors that check, including applying only to BOUNDARY_NO.
        if contract.get("signal") == "BOUNDARY_NO":
            _net_edge = (1.0 - true_prob) - (1.0 - bid)
            if _net_edge < _C.BOUNDARY_NO_MIN_NET_EDGE:
                self._log_reject(
                    ticker,
                    f"net edge ${_net_edge:.3f} under "
                    f"${_C.BOUNDARY_NO_MIN_NET_EDGE:.3f} on the fresh quote "
                    f"(bid ${bid:.3f}, true {true_prob:.3f})")
                return False

        # Buying NO means lifting a resting YES BID, so what you PAY is
        # 1 - yes_bid (the NO ask). 1 - yes_ask is the NO *bid* — the price you
        # would RECEIVE selling NO — and using it as a buy limit is short by the
        # whole spread, so the order can only fill on a crossed book. That is
        # why zero NO buys ever executed in paper mode. Observed 2026-08-12:
        # yes_bid 33c / yes_ask 39c meant the cheapest NO available was $0.67
        # while the limit went out at $0.61, rejected identically on every retry.
        no_cost = 1.0 - bid                      # NO ask — what a buy actually costs
        no_bid  = 1.0 - yes_ask                  # NO bid — for reference/logging

        yes_levels = self._orderbook(ticker)["yes"] if _C.PAPER_TRADING else []

        with self.lock:
            if ticker in self.positions:
                self._log_reject(ticker, "already holding this contract")
                return False
            if len(self.positions) >= _C.MAX_POSITIONS:
                self._log_reject(ticker, f"MAX_POSITIONS {_C.MAX_POSITIONS} already open")
                return False
            if no_cost <= 0 or no_cost >= 1.0:
                self._log_reject(ticker, f"no_cost ${no_cost:.3f} out of range")
                return False

            budget = self.budget(_C.NO_TRADE_PCT)
            count  = int(budget / no_cost) if no_cost > 0 else 0
            cost   = no_cost * count

            if cost > self.real_cash or cost > budget or count <= 0:
                self._log_reject(ticker, f"size: budget ${budget:.2f} / no_cost ${no_cost:.3f} "
                                         f"-> {count} contracts (cash ${self.real_cash:.2f})")
                return False
            wanted = count

            if _C.PAPER_TRADING:
                # Buying NO matches resting YES bids (effective no price = 1 - yes_price).
                filled, fill_price = self._walk_book(
                    yes_levels, count, transform=lambda p: 100 - p,
                    limit_price_c=no_cost * 100)
                if filled <= 0:
                    # Same trap as the YES side: yes_levels is sorted ASCENDING
                    # by price, so [:3] shows the WORST bids and reads as an
                    # empty book. Report the best bid and the shortfall instead.
                    _b = 0.0
                    for _l in yes_levels:
                        try:
                            _b = max(_b, float(
                                _l[0] if isinstance(_l, (list, tuple))
                                else _l.get("price")))
                        except Exception:
                            pass
                    if _b <= 0:
                        self._log_reject(ticker, f"no YES book at all "
                                                 f"(wanted {count} NO)")
                    else:
                        _eff = 1.0 - _b / 100.0
                        self._log_reject(
                            ticker,
                            f"NO limit too low: want <=${no_cost:.2f} but best "
                            f"is ${_eff:.2f} (short {_eff - no_cost:+.2f}, "
                            f"{len(yes_levels)} levels, wanted {count})")
                    return False
                count   = filled
                no_cost = fill_price
                cost    = no_cost * count
                # BUY_NO order recording — buy_no() previously never called
                # record_order at all, so NO entries were invisible in
                # orders/*.jsonl and the depth behind them unauditable.
                recorder.record_order(
                    "buy", ticker, "no", bid, yes_ask,
                    {"yes": yes_levels}, 1.0 - bid, wanted, filled, fill_price,
                    reason=contract.get("signal", "MISPRICE_NO"),
                    true_prob=true_prob,
                )
                self.real_cash -= cost + (taker_fee(filled, fill_price)
                                          if _C.CHARGE_FEES else 0.0)

        if not _C.PAPER_TRADING:
            try:
                result = self.client._request(
                    "POST",
                    _ORDER_CREATE_ENDPOINT,
                    json_body=self.order_payload(ticker, "buy", "no", count, no_cost),
                )
                filled, avg_px = Portfolio._parse_fill(result, no_cost, "no")
                if filled <= 0:
                    order = result.get("order", result)
                    print(f"  ⚠️  BUY_NO IOC not filled: {order.get('status')}")
                    self.cancel_order(order, "BUY_NO")
                    return False
                count   = filled
                no_cost = avg_px
                cost    = no_cost * count
                recorder.record_order("buy", ticker, "no", bid, yes_ask, None,
                                       no_cost, count, filled, no_cost,
                                       true_prob=true_prob)
                with self.lock:
                    self.real_cash -= cost
                    self.real_port += cost
            except Exception as e:
                print(f"  ❌ BUY NO: {e}")
                print(f"     payload: "
                      f"{self.order_payload(ticker, 'buy', 'no', count, no_cost)}")
                return False

        with self.lock:
            self.trades += 1
            self.positions[ticker] = {
                "count":          count,
                "entry":          no_cost,
                "cost":           cost,
                "peak":           no_cost,
                "true_prob":      true_prob,
                "true_prob_prev": true_prob,
                "true_prob_curr": true_prob,
                "posterior_prob": true_prob,
                "prior_prob":     (p_info or contract).get("prior_prob"),
                "market_prob":    (p_info or contract).get("market_prob"),
                "market_weight":  (p_info or contract).get("market_weight"),
                "contract":       contract,
                "close_time":     contract.get("close_time", ""),
                "opened":         time.time(),
                "is_no":          True,
            }
        mode = "[PAPER] " if _C.PAPER_TRADING else ""
        sig  = contract.get("signal", "MISPRICE_NO")
        if live_view.ENABLED:
            live_view.log_trade(
                f"📥 BUY_NO {ticker[-18:]} x{count} @ ${no_cost:.3f} "
                f"(YES_ask=${yes_ask:.3f}) true={true_prob:.0%}"
            )
        else:
            print(f"  📥 {mode}BUY_NO [{sig}] {ticker[-22:]} "
                  f"x{count} @ NO=${no_cost:.4f} (YES_ask=${yes_ask:.4f}) true={true_prob:.0%}")
        # buy() logs every fill to trades.csv; buy_no() only ever called
        # recorder.record_order(), so NO ENTRIES WERE MISSING FROM trades.csv
        # entirely (0 buys logged against 2 sells as of 2026-08-09). That left
        # every NO position as an unmatched sell — which is what produced the
        # phantom "open positions" in FIFO reconstruction, and made NO entry
        # prices and edge unauditable from the trade log.
        self._log_trade("buy", ticker, "no", count, no_cost, true_prob,
                        reason=sig)
        return True

    def settle_paper_position(self, ticker: str, payout: float) -> bool:
        """Credit final settlement payout directly and remove position — bypasses
        the orderbook walk that regular sell() uses. A settled contract has no
        resting depth (there's nothing left to fill against), so routing through
        sell() would fail with "no depth" and leave the position stuck in state
        forever, corrupting cash accounting and the dashboard's OPEN POSITIONS
        panel. This path treats Kalshi's own settlement as the fill: $1 × count
        if won (payout=1.0), $0 if lost (payout=0.0)."""
        with self.lock:
            if ticker not in self.positions:
                return False
            pos     = self.positions[ticker]
            count   = pos["count"]
            proceeds = payout * count
            pnl     = (payout - pos["entry"]) * count
            self.real_cash += proceeds
            self.real_port = max(0, self.real_port - pos["cost"])
            self.realized_pnl += pnl
            is_no = pos.get("is_no", False)
            del self.positions[ticker]
        emoji = "✅" if pnl > 0 else "❌"
        if live_view.ENABLED:
            live_view.log_trade(
                f"🏁 SETTLED {emoji} {ticker[-18:]} x{count} @ ${payout:.2f} pnl=${pnl:+.2f}"
            )
        else:
            print(f"  🏁 [PAPER] SETTLED {emoji} {ticker[-22:]} "
                  f"x{count} @ ${payout:.2f} pnl=${pnl:+.4f}")
        live_view.drop_position(ticker)
        peak_val = pos.get("peak_bid", pos["peak"])
        peak_pct = (peak_val - pos["entry"]) / pos["entry"] if pos["entry"] > 0 else 0
        self._log_trade("sell", ticker, "no" if is_no else "yes", count, payout,
                        pnl=pnl, peak_pnl_pct=peak_pct, reason="expired_settled")
        return True

    def sell(self, ticker: str, bid: float,
             count: int = None, reason: str = "") -> bool:
        with self.lock:
            if ticker not in self.positions:
                return False
            pos   = self.positions[ticker]
            count = count or pos["count"]
            count = min(count, pos["count"])
            requested = count
            is_no = pos.get("is_no", False)

            if not _C.PAPER_TRADING:
                now = time.time()
                last_attempt = pos.get("last_exit_attempt", 0)
                if now - last_attempt < _C.EXIT_RETRY_COOLDOWN:
                    return False
                self.positions[ticker]["last_exit_attempt"] = now

        urgent = any(token in reason for token in (
            "stop", "time", "near_zero", "failed", "forced",
        ))
        # MAY THIS EXIT REST? An ALLOWLIST, not a token blacklist.
        #
        # The first version of this tested `reason` for "stop"/"time"/"failed"/
        # "forced"/"near_zero" and rested everything else. That is backwards:
        # a blacklist makes RESTING the default, so every exit reason it does
        # not happen to name leaks onto the maker path silently. The 40-day
        # replay caught it — `no_catastrophe 🛑`, the -65% floor and the single
        # hardest stop in the ladder, contains none of those tokens and RESTED,
        # for -$6.38. `boundary_risk ⚠️` (fires only when already underwater)
        # was the same latent bug and simply did not fire in that window.
        #
        # An allowlist fails the safe way: an exit reason nobody thought about
        # crosses, which costs a fee. The blacklist's failure mode was leaving a
        # stop unfilled, which costs the position.
        _tag = (reason or "").strip().split()
        may_rest = bool(_C.MAKER_EXIT_ENABLED and _tag
                        and _tag[0] in _C.MAKER_EXIT_REASONS)

        if _C.MAKER_EXIT_ENABLED and not may_rest:
            # Any exit that is about to CROSS cancels a standing limit first, so
            # it never competes with our own stale order for the same contracts.
            # Done here rather than at the call sites because sell() is the only
            # place that executes: a new caller (expiry sweep, sync, watchlist)
            # would otherwise silently skip the cancel.
            self.cancel_maker_rest(ticker)

        if urgent:
            fresh_bid, fresh_ask = self._fresh_quote(ticker, attempts=1)
            fresh_exit = (max(0.0, 1.0 - fresh_ask)
                          if is_no and fresh_ask > 0 else fresh_bid)
            if fresh_exit > bid:
                bid = fresh_exit

        # ── MAKER EXIT ──────────────────────────────────────────────────────
        # A PROFIT exit rests at a limit instead of crossing. Crossing pays the
        # taker fee AND gives up the spread; resting one tick inside the
        # standing bid does neither, and on this strategy the round-trip fee
        # (~2.5% of notional) is larger than the gross edge (~1.6%).
        #
        # STOPS ALWAYS CROSS — see the MAKER_EXIT_REASONS allowlist above. On a
        # stop the point is to be out: an unfilled resting order leaves the
        # position live in precisely the case that motivated exiting it. That
        # covers stop_*, no_catastrophe, boundary_risk, misprice_failed,
        # time_forced_no, snipe_stop, time_exit_OTM and near_zero.
        #
        # THERE IS NO TIMEOUT, on purpose. If a rested profit exit never fills,
        # the position simply stays open and the ladder keeps running over it —
        # the stop and time_forced_no tiers are still live underneath, so
        # nothing can get stuck. A timeout that crossed on expiry would
        # reintroduce the taker fee this exists to avoid, and a 2026-09-27
        # measurement of "rest T seconds then cross" was WORSE than crossing
        # immediately at every T (-$8.69 at 60s over 71 exits), because the
        # price drifts while you wait and you pay the fee anyway.
        if may_rest and _C.PAPER_TRADING:
            tick = _C.MAKER_EXIT_TICKS_INSIDE / 100.0
            rest_px = round(bid + tick, 2)
            # ── AMBITIOUS REST: move the PRICE, not the TRIGGER ─────────────
            # edge_gone fires on `no_pnl_pct > 0`, which a NO decaying toward
            # $1.00 crosses almost immediately, so the realized exits are +2-4%
            # — $0.26 on a $9.75 position. The obvious fix is to make the tier
            # wait (NO_EDGE_GONE_MIN_GAIN), and that measured ~10x WORSE at
            # 0.20/0.25: suppressing the tier means no order is resting at all
            # during the ride, so the position falls through to time_forced_no
            # and CROSSES a thin buzzer book, paying the taker fee it was
            # resting to avoid. Maker share collapsed 52% -> 6%.
            #
            # This keeps the trigger where it is and raises where we REST. An
            # order sits on the book the whole way up, so convergence toward
            # $1.00 fills it for free on a favorable tick, while the stop and
            # catastrophe tiers stay live underneath if the move reverses.
            # 0.0 keeps the current behavior exactly.
            _floor = getattr(_C, "MAKER_EXIT_FLOOR_GAIN", 0.0)
            if _floor > 0 and pos.get("entry", 0) > 0:
                # CAPPED AT $0.99, not skipped. `0.0 < rest_px < 1.0` below
                # would reject an over-$1.00 price and silently drop the whole
                # position back to crossing — and it is the HIGH entries
                # ($0.84 x 1.20 = $1.008) that most need the free exit.
                rest_px = max(rest_px,
                              min(round(pos["entry"] * (1 + _floor), 2), 0.99))
            if 0.0 < rest_px < 1.0:
                with self.lock:
                    pos_now = self.positions.get(ticker)
                    if pos_now is not None:
                        pos_now["maker_rest"] = {
                            "price": rest_px, "reason": reason,
                            "since": time.time(),
                        }
                live_view.log_event(
                    f"⏳ resting {ticker[-18:]} @ ${rest_px:.2f} "
                    f"({reason.strip()}) — bid ${bid:.2f}, no taker fee if hit")
                return False

        if _C.PAPER_TRADING:
            # Closing a YES long matches resting YES bids directly (no price
            # transform); closing a NO long matches resting NO bids directly.
            levels = self._orderbook(ticker)["no" if is_no else "yes"]
            filled, fill_price = self._walk_book(levels, requested)
            if filled <= 0:
                print(f"  ⚠️  SELL no depth: {ticker[-22:]} reason={reason}")
                return False
            recorder.record_order("sell", ticker, "no" if is_no else "yes",
                                   bid, 0.0,
                                   {"no" if is_no else "yes": levels},
                                   bid, requested, filled, fill_price,
                                   reason=reason)
            with self.lock:
                if ticker not in self.positions:
                    return False
                count = min(filled, self.positions[ticker]["count"])
                # Cash and P&L must use the depth-walk fill recorded above. A
                # fresh top quote has no quantity attached, so crediting the
                # whole exit at max(fill_price, quote) can book proceeds that
                # were never available (and makes orders/*.jsonl disagree with
                # trades.csv).
                bid = fill_price
                # Early exits are taker orders too and pay a SECOND fee.
                # Settlement is free and does not route through here — see
                # settle_paper_position().
                self.real_cash += bid * count - (taker_fee(count, bid)
                                                 if _C.CHARGE_FEES else 0.0)

        if not _C.PAPER_TRADING:
            filled_count = 0
            proceeds  = 0.0
            side      = "no" if is_no else "yes"
            order_bid = bid
            if urgent:
                order_bid = max(0.01, bid - _C.FORCE_EXIT_SLIPPAGE_CENTS / 100)
            try:
                result = self.client._request(
                    "POST",
                    _ORDER_CREATE_ENDPOINT,
                    json_body=self.order_payload(
                        ticker,
                        "sell",
                        side,
                        requested,
                        order_bid,
                        reduce_only=True,
                    ),
                )
                filled, fill_price = Portfolio._parse_fill(result, bid, side)
                if filled > 0:
                    filled_count = filled
                    proceeds    += fill_price * filled_count
            except Exception as e:
                body = ""
                if hasattr(e, "response") and e.response is not None:
                    body = f" — {e.response.text}"
                print(f"  ⚠️  SELL {ticker[-18:]}: {e}{body}")
                return False
            # Retry unfilled remainder (YES only — NO retry pricing is complex)
            if not is_no:
                remaining = requested - filled_count
                if remaining > 0:
                    # Anchor the retry price off the actual primary fill (if any),
                    # not the stale target bid — avoids under/over-cutting the cross.
                    anchor = (proceeds / filled_count) if filled_count > 0 else bid
                    if anchor > 0.01:
                        retry_price = max(1, int(round(anchor * 100)) - 1)
                        try:
                            r2 = self.client._request(
                                "POST",
                                _ORDER_CREATE_ENDPOINT,
                                json_body=self.order_payload(
                                    ticker,
                                    "sell",
                                    "yes",
                                    remaining,
                                    retry_price / 100,
                                    reduce_only=True,
                                ),
                            )
                            r2_filled, r2_price = Portfolio._parse_fill(r2, retry_price / 100)
                            if r2_filled > 0:
                                filled_count += r2_filled
                                proceeds     += r2_price * r2_filled
                                print(f"  🔄 Retry filled {r2_filled} more @ ${r2_price:.4f}")
                        except:
                            pass

            if filled_count <= 0:
                print(f"  ⚠️  SELL IOC not filled: {ticker[-22:]} reason={reason}")
                return False
            count = min(filled_count, requested)
            recorder.record_order("sell", ticker, "no" if is_no else "yes",
                                   bid, 0.0, None, order_bid, requested,
                                   filled_count, proceeds / filled_count,
                                   reason=reason)
            # bid becomes the proceeds-weighted average fill price across the
            # primary + retry orders — previously this stayed pinned to the
            # primary order's price even when the retry filled at a different
            # price, overstating both real_cash and the logged/printed pnl.
            bid = proceeds / filled_count
            with self.lock:
                cost_basis = pos["cost"] * (count / pos["count"]) if pos["count"] else 0
                self.real_cash += proceeds
                self.real_port = max(0, self.real_port - cost_basis)

        pnl = (bid - pos["entry"]) * count
        self.realized_pnl += pnl

        emoji = "✅" if pnl > 0 else "❌"
        mode  = "[PAPER] " if _C.PAPER_TRADING else ""
        if live_view.ENABLED:
            live_view.log_trade(
                f"📤 SELL {emoji} [{reason.strip():18}] {ticker[-18:]} "
                f"x{count} @ ${bid:.3f} pnl=${pnl:+.2f}"
            )
        else:
            print(f"  📤 {mode}SELL {emoji} [{reason:22}] {ticker[-22:]} "
                  f"x{count} @ ${bid:.4f} pnl=${pnl:+.4f}")
        peak_val = pos.get("peak_bid", pos["peak"])
        peak_pct = (peak_val - pos["entry"]) / pos["entry"] if pos["entry"] > 0 else 0
        self._log_trade("sell", ticker, "no" if is_no else "yes", count, bid,
                        pnl=pnl, peak_pnl_pct=peak_pct, reason=reason)

        # Any loss-cutting exit (not just literal stop_*) means the signal that
        # justified re-entry is still there — without a cooldown here, the same
        # ticker gets immediately re-bought at escalating Kelly size and whipsaws
        # (observed live 2026-07-03: boundary_risk exits with no cooldown led to
        # 3 re-entries on B62050 in 36 min, -$4.98).
        #
        # Classified on ACTUAL realized pnl sign, not the exit-reason string.
        # The reason-based version mislabeled time_exit_OTM as a non-loss (0%
        # WR in every 2026-08 backtest run, but its reason string matches
        # neither "stop_" nor "boundary_risk") and couldn't catch an
        # occasional loss from a normally-profitable tier. 2026-08-04
        # cooldown_sweep.py: with EXIT_COOLDOWN_SECS -> 0 for real wins (loss
        # cooldown left at 300s), Sharpe improved on BOTH an in-sample tuning
        # window and a held-out validation window it never touched — a
        # confirmed edge, not an in-sample artifact.
        is_loss_cut = pnl < 0
        with self.lock:
            _pos = self.positions.get(ticker)
            if _pos is None:
                done = True
            else:
                # Retire cost basis alongside the contracts it paid for. Only
                # `count` was decremented here, so a partially-filled exit left
                # the position holding its full original cost: exposure() then
                # overstated the book (400 of 1000 contracts sold still read
                # $250 rather than $150) and the *next* sell's cost_basis —
                # pos["cost"] * (count / pos["count"]) — over-decremented
                # real_port by that same stale amount. Partial fills are
                # routine on both paths: a live IOC can fill short, and
                # _walk_book deliberately fills only to real depth in paper.
                prev = _pos["count"]
                if prev > 0:
                    _pos["cost"] *= (prev - count) / prev
                _pos["count"] = prev - count
                done = _pos["count"] <= 0
            if done:
                self.positions.pop(ticker, None)
                # Every exit now sets a cooldown, not just loss-cuts. A
                # profit-lock previously left the ticker immediately re-buyable,
                # so the bot re-chased the contract it had just sold at a worse
                # price. Loss-cuts still get the longer block.
                cooldown = _C.STOP_COOLDOWN_SECS if is_loss_cut else _C.EXIT_COOLDOWN_SECS
                self.stop_cooldowns[ticker] = time.time() + cooldown
        if done:
            live_view.drop_position(ticker)
        if done:
            _secs = _C.STOP_COOLDOWN_SECS if is_loss_cut else _C.EXIT_COOLDOWN_SECS
            _kind = "Stop" if is_loss_cut else "Re-entry"
            if live_view.ENABLED:
                live_view.log_event(f"🚫 {_kind} cooldown {ticker[-18:]} ({_secs//60}m)")
            else:
                print(f"  🚫 {_kind} cooldown: {ticker[-22:]} blocked for {_secs//60}m")
        return True

    def summary(self):
        if live_view.ENABLED:
            return
        total    = self.total_value()
        pnl      = total - self.start_total if self.start_total > 0 else 0
        mode_tag = "📝 PAPER MODE" if _C.PAPER_TRADING else "🔴 LIVE TRADING"
        print(f"\n{'═'*62}")
        print(f"  💰 {_PF_INST.name} QUANT v5.0 | "
              f"{datetime.datetime.now().strftime('%H:%M:%S')} | {mode_tag}")
        print(f"{'─'*62}")
        label = "Simulated" if _C.PAPER_TRADING else "Real"
        print(f"  Cash ({label}): ${self.real_cash:>7.2f} | Positions:     ${self.exposure():>7.2f}")
        pct = (pnl/self.start_total*100) if self.start_total > 0 else 0.0
        print(f"  Total:        ${total:>7.2f} | P&L:          ${pnl:>+7.2f} ({pct:>+.1f}%)")
        print(f"  Trades: {self.trades} | Realized: ${self.realized_pnl:>+.2f}")
        if self.positions:
            print(f"{'─'*62}")
            for t, p in self.positions.items():
                c    = p["contract"]
                side = "NO" if p.get("is_no") else "YES"
                print(f"  {t[-24:]:<24} x{p['count']:>3} {side} @ ${p['entry']:.4f} "
                      f"[{c['type']}] {c['label']} true={p['true_prob']:.0%}")
        print(f"{'═'*62}\n")
