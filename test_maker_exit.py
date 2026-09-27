"""Profit exits rest; stops always cross. Neither may strand a position.

Resting an exit is the one change here that can leave a position open after the
ladder decided to close it, so the failure modes are pinned harder than the
happy path:

  - STOPS NEVER REST. stop_35%, stop_65%, misprice_failed, time_forced_no all
    cross, and cancel any resting order first so a stop is not competing with
    our own stale limit.
  - A rested exit has NO TIMEOUT and cannot get stuck: the ladder keeps running
    over the position every tick, so the stop and expiry tiers are still live
    underneath it.
  - A maker fill pays NO taker fee — that is the entire point.
  - The fill test is CONSERVATIVE: filled only when the standing bid reaches our
    price. A real resting order can also be hit without top-of-book printing
    there, so this undercounts. It must never overcount.

Run:  python3 test_maker_exit.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from kalshi_btc_bot import config as C
from kalshi_btc_bot.fees import taker_fee
from kalshi_btc_bot.portfolio import Portfolio

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"  {'PASS' if cond else 'FAIL'}  {name}{('' if cond else ': ' + detail)}")


pf_src = open("kalshi_btc_bot/portfolio.py").read()
po_src = open("kalshi_btc_bot/positions.py").read()

# ── stops must cross, and cancel any rest first ────────────────────────────
i_urgent = pf_src.find("urgent = any(token in reason")
i_maker = pf_src.find("if (_C.MAKER_EXIT_ENABLED and not urgent")
check("the maker branch is gated on `not urgent`", 0 < i_urgent < i_maker,
      "a stop could rest instead of crossing")
for tok in ("stop", "failed", "forced", "time"):
    check(f"'{tok}' exits classify as urgent", f'"{tok}"' in pf_src[i_urgent:i_urgent + 220])
check("cancel_maker_rest exists", "def cancel_maker_rest" in pf_src)
# The cancel lives in sell() itself, not at the call sites: sell() is the only
# place that executes, so a NEW urgent caller cannot forget it.
i_cancel = pf_src.find("self.cancel_maker_rest(ticker)", i_urgent)
check("an urgent exit cancels the resting order inside sell()",
      0 < i_cancel < i_maker, "a stop would compete with our own stale limit")
check("the cancel happens before any fill path",
      0 < i_cancel < pf_src.find("if _C.PAPER_TRADING:", i_maker))

# ── no timeout, and the ladder still runs underneath ───────────────────────
check("a rested exit has no timeout that crosses",
      "MAKER_EXIT_TIMEOUT" not in pf_src and "MAKER_EXIT_TIMEOUT" not in C.__dict__,
      "a timeout would reintroduce the taker fee this avoids")
i_fill = po_src.find("try_maker_fill(ticker)")
i_price = po_src.find("bid, ask, close_time, status = self.get_price(ticker)")
check("the fill is attempted BEFORE the ladder re-prices", 0 < i_fill < i_price)
check("a failed fill does not skip the ladder",
      "if self.portfolio.try_maker_fill(ticker):" in po_src,
      "only a SUCCESSFUL fill may continue past the tiers")

# ── a maker fill pays no taker fee ─────────────────────────────────────────
i_tmf = pf_src.find("def try_maker_fill")
i_end = pf_src.find("def cancel_maker_rest")
body = pf_src[i_tmf:i_end]
check("try_maker_fill charges NO taker fee", "taker_fee" not in body,
      "a maker fill that pays the taker fee defeats the change")
check("it credits cash at the resting price", "self.real_cash += px * count" in body)
check("it retires the cost basis", "self.real_port" in body)

# ── behavioural: the conservative fill rule ────────────────────────────────
class _Stub(Portfolio):
    def __init__(self, book, pos):
        self._book = book
        self._book_quote_cache = {}
        self.positions = pos
        self.real_cash = 100.0
        self.real_port = 5.0
        self.realized_pnl = 0.0
        self.trades = 0
        self.log = []
        self.stop_cooldowns = {}
        self.peak_total = 0.0
        import threading
        self.lock = threading.RLock()

    def _orderbook(self, ticker):
        return self._book

    def _log_trade(self, *a, **k):
        self.log.append((a, k))


def mk(book, rest_px, entry=0.80, count=10):
    pos = {"T": {"count": count, "entry": entry, "cost": entry * count,
                 "is_no": True, "peak_bid": entry,
                 "maker_rest": {"price": rest_px, "reason": "edge_gone",
                                "since": 0.0}}}
    return _Stub(book, pos)


# best NO bid 0.85 vs our 0.86 limit -> must NOT fill
s = mk({"no": [[85.0, "200"]], "yes": []}, 0.86)
check("does not fill when the bid is below our limit",
      s.try_maker_fill("T") is False and "T" in s.positions)

# best NO bid 0.86 vs our 0.86 -> fills at OUR price
s = mk({"no": [[86.0, "200"]], "yes": []}, 0.86)
ok = s.try_maker_fill("T")
check("fills when the bid reaches our limit", ok is True and "T" not in s.positions)
check("credits the RESTING price, not the bid", abs(s.real_cash - (100.0 + 0.86 * 10)) < 1e-9,
      f"cash {s.real_cash}")
check("pays no taker fee",
      abs(s.real_cash - (100.0 + 0.86 * 10)) < 1e-9,
      f"a taker fill would be {100.0 + 0.86*10 - taker_fee(10, 0.86)}")
check("books the P&L", abs(s.realized_pnl - (0.86 - 0.80) * 10) < 1e-9)

# a better bid still fills at our limit, never above it
s = mk({"no": [[92.0, "200"]], "yes": []}, 0.86)
s.try_maker_fill("T")
check("never fills better than the resting price",
      abs(s.real_cash - (100.0 + 0.86 * 10)) < 1e-9, f"cash {s.real_cash}")

# degenerate books
for name, book in (("empty", {"no": [], "yes": []}),
                   ("wrong side only", {"no": [], "yes": [[90.0, "10"]]})):
    s = mk(book, 0.86)
    check(f"{name} book does not fill", s.try_maker_fill("T") is False)

# no resting order -> no-op
s = mk({"no": [[99.0, "200"]], "yes": []}, 0.86)
s.positions["T"].pop("maker_rest")
check("no-op when nothing is resting", s.try_maker_fill("T") is False)

# cancel clears it
s = mk({"no": [[99.0, "200"]], "yes": []}, 0.86)
s.cancel_maker_rest("T")
check("cancel_maker_rest removes the order",
      "maker_rest" not in s.positions["T"])

# ── end to end through sell(): profit rests, stop crosses ──────────────────
# These are the two cases that matter live. The source checks above can pass
# while the wiring is wrong, so drive the real sell().
from kalshi_btc_bot import recorder

recorder.record_order = lambda *a, **k: None
C.PAPER_TRADING = True
C.CHARGE_FEES = True
C.MAKER_EXIT_ENABLED = True


def sellable(book, count=10, entry=0.80, rest=None):
    pos = {"count": count, "entry": entry, "cost": entry * count,
           "is_no": True, "peak": entry, "peak_bid": entry}
    if rest is not None:
        pos["maker_rest"] = {"price": rest, "reason": "edge_gone", "since": 0.0}
    s = _Stub(book, {"T": pos})
    s._fresh_quote = lambda t, attempts=1: (0.0, 0.0)
    return s


# A PROFIT exit rests: no fill, no fee, position still open, order recorded.
s = sellable({"no": [[86.0, "200"]], "yes": []})
out = s.sell("T", 0.86, reason="edge_gone")
check("a profit exit rests instead of selling", out is False and "T" in s.positions)
check("resting books no cash and no fee", abs(s.real_cash - 100.0) < 1e-9)
check("resting records the limit price",
      abs(s.positions["T"]["maker_rest"]["price"] - 0.87) < 1e-9,
      str(s.positions.get("T", {}).get("maker_rest")))

# A STOP on the same position crosses and clears the stale rest.
s = sellable({"no": [[86.0, "200"]], "yes": []}, rest=0.90)
out = s.sell("T", 0.86, reason="stop_35%")
check("a stop crosses even with an order resting", out is True and "T" not in s.positions)
expected = 100.0 + 0.86 * 10 - taker_fee(10, 0.86)
check("a stop pays the taker fee", abs(s.real_cash - expected) < 1e-9,
      f"cash {s.real_cash} vs {expected}")

# Killing the flag restores today's behaviour exactly.
C.MAKER_EXIT_ENABLED = False
s = sellable({"no": [[86.0, "200"]], "yes": []})
out = s.sell("T", 0.86, reason="edge_gone")
check("MAKER_EXIT_ENABLED=False crosses profit exits as before",
      out is True and abs(s.real_cash - expected) < 1e-9)
C.MAKER_EXIT_ENABLED = True

check("MAKER_EXIT_ENABLED exists", isinstance(getattr(C, "MAKER_EXIT_ENABLED", None), bool))
check("MAKER_EXIT_TICKS_INSIDE is a small positive tick count",
      0 < getattr(C, "MAKER_EXIT_TICKS_INSIDE", 0) <= 5)

print(f"\n{len(PASS)}/{len(PASS) + len(FAIL)} passed")
sys.exit(1 if FAIL else 0)
