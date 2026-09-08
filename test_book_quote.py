"""Order-book re-pricing must be right about which side is which.

Both sides of a Kalshi book are BIDS — "selling" YES is a resting NO buy — so
the YES ask is 1 - (best NO bid), never read directly. Inverting that would
silently corrupt every overprice ratio and would look like a working feature,
so the derivation is pinned here against hand-computable books, plus a real
recorded one.

Also pinned: a failed or crossed book must return (0, 0) so callers fall back
to the ladder rather than trading on nonsense, and validation must never be
able to ADD a candidate the gates rejected.

Run:  python3 test_book_quote.py
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from kalshi_btc_bot import config as C
from kalshi_btc_bot.portfolio import Portfolio

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"  {'PASS' if cond else 'FAIL'}  {name}{('' if cond else ': ' + detail)}")


class _Stub(Portfolio):
    """Only book_quote is under test; skip Portfolio's real __init__."""
    def __init__(self, book):
        self._book = book
        self._book_quote_cache = {}
        self.calls = 0

    def _orderbook(self, ticker):
        self.calls += 1
        return self._book


# Levels are [price_cents, "qty"], sorted ASCENDING, so top-of-book is last.
b = _Stub({"yes": [[1.0, "80"], [4.0, "105"], [7.0, "388"]],
           "no":  [[80.0, "50"], [88.0, "120"], [91.0, "200"]]})
bid, ask = b.book_quote("T")
check("YES bid is the highest resting YES level", abs(bid - 0.07) < 1e-9,
      f"got {bid}")
check("YES ask is 1 - highest NO bid", abs(ask - 0.09) < 1e-9,
      f"got {ask} (expected 1 - 0.91)")
check("ask is above bid", ask > bid)

# The recorded 2026-09-03 23:52 book for B81450 — the case that started this.
# yes top 0.07, no top 0.91  ->  0.07 / 0.09, NOT the 0.16/0.18 the bulk feed
# was reporting at that moment.
r = _Stub({"yes": [[1.0, "80"], [3.0, "24"], [4.0, "80"], [6.0, "215"], [7.0, "140"]],
           "no":  [[85.0, "40"], [89.0, "100"], [91.0, "300"]]})
rb, ra = r.book_quote("B81450")
check("reproduces the recorded book (0.07 / 0.09)",
      abs(rb - 0.07) < 1e-9 and abs(ra - 0.09) < 1e-9, f"got {rb}/{ra}")
check("and disagrees with the stale bulk quote 0.16/0.18", abs(rb - 0.16) > 0.05)

# Degenerate books must not produce a price.
for name, book in (("empty", {"yes": [], "no": []}),
                   ("yes-only", {"yes": [[5.0, "10"]], "no": []}),
                   ("no-only", {"yes": [], "no": [[90.0, "10"]]}),
                   ("crossed", {"yes": [[60.0, "10"]], "no": [[60.0, "10"]]})):
    s = _Stub(book)
    q = s.book_quote("T")
    check(f"{name} book returns (0,0)", q == (0.0, 0.0), f"got {q}")

# Cache: one fetch per ticker inside the TTL.
c = _Stub({"yes": [[7.0, "1"]], "no": [[91.0, "1"]]})
c.book_quote("T"); c.book_quote("T"); c.book_quote("T")
check("cached within TTL (one fetch for three calls)", c.calls == 1,
      f"{c.calls} fetches")
c._book_quote_cache["T"] = (time.time() - 999, 0.07, 0.09)
c.book_quote("T")
check("refetches once the TTL expires", c.calls == 2, f"{c.calls} fetches")

# Config
check("BOUNDARY_NO_VALIDATE_BOOK exists",
      getattr(C, "BOUNDARY_NO_VALIDATE_BOOK", None) is not None)
check("BOOK_QUOTE_CACHE_SECS is short", 0 < getattr(C, "BOOK_QUOTE_CACHE_SECS", 0) <= 10)

# ── wiring: validation may only REMOVE candidates, never add or loosen ──────
app = open("kalshi_btc_bot/app.py").read()
i_val = app.find("BOUNDARY_NO_VALIDATE_BOOK")
i_sig = app.find("bno_sig = bno_all[0] if bno_all else None", i_val)
i_log = app.find("SIGNAL BOUNDARY_NO", i_sig)
check("validation runs BEFORE the signal is chosen", 0 < i_val < i_sig,
      "a phantom signal would still be logged")
check("validation runs BEFORE the signal is logged", 0 < i_val < i_log)
check("re-priced candidates use the SAME gate constants",
      "_C.BOUNDARY_NO_OVERPRICING_MIN" in app[i_val:i_sig]
      and "_C.BOUNDARY_NO_MIN_NET_EDGE" in app[i_val:i_sig],
      "validation must not invent its own thresholds")
check("a failed book fetch keeps the candidate (never blocks a trade)",
      "if _bb <= 0:" in app and "_checked.append(_c)" in app)
check("real book prices are carried into the candidate",
      '"no_cost": 1.0 - _bb' in app and '"overpricing_ratio": _r' in app,
      "the log and buy_no must speak about the same book")
check("only the top N are re-priced",
      "bno_all[:max(1, getattr(_C, \"BOUNDARY_NO_MAX_ATTEMPTS\"" in app)

print(f"\n{len(PASS)}/{len(PASS) + len(FAIL)} passed")
sys.exit(1 if FAIL else 0)
