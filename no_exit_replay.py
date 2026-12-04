"""Replay the REAL exit ladder against recorded Kalshi quotes and book depth.

This closes docs/BACKTEST_INTEGRITY.md §3 for the NO book.

WHY THIS EXISTS
---------------
kalshi_btc_backtest.py prices exits with `_exit_bid(true_prob, hours)` — the
bot's own DistModel, discounted. There is no order book anywhere in that
pipeline, so whenever a tier exits, the simulation books a profit that depends
on the model being right, which is the thing the backtest is supposed to test.

For the NO ladder that is not merely a bias, it is a structural blind spot.
The synthetic NO exit price is built as

    yes_ask_now = yes_tp + KALSHI_SPREAD + markup          (backtest line 663-671)

from the same DistModel that then supplies `true_prob_curr`, so

    overpricing = yes_ask_now / true_p  ~=  1 + (0.015 + markup) / true_p

is structurally >= 1 and only dips under NO_EDGE_GONE_RATIO (1.05) when true_p
exceeds ~0.30 — while `edge_gone` ALSO requires the position to be up, which for
a NO means true_p has fallen small, which makes the ratio large. The two
conditions are mathematically opposed. Measured 2026-08-31 over 60 days:
`no_edge_gone` fired 0 times in 101 trades, and 89 of 101 exits were
hold-to-expiry — while live over the same period edge_gone is the DOMINANT exit
(6 of 12 round trips on 08-31 alone).

So the synthetic backtest has never tested the exit ladder at all. It measures
"enter on BOUNDARY_NO and hold to expiry", which is not the strategy the bot
runs. The exits are where the design lives, and they had no backtest.

WHAT THIS DOES INSTEAD
----------------------
Drives the bot's ACTUAL kalshi_btc_bot.positions.PositionManager and
kalshi_btc_bot.portfolio.Portfolio over the recorded streams:

    universe_*.jsonl.gz   per-tick ladder, every contract, real top-of-book
    books_*.jsonl.gz      real resting depth, every RECORD_BOOK_INTERVAL secs
    quotes_*.jsonl.gz     per-tick regime + spot (settlement source)

Nothing about the ladder is reimplemented. `Portfolio._orderbook` is overridden
to return the recorded book, so both entry (`_walk_book` over real yes_levels)
and exit (`_walk_book` over real no_levels) fill against depth that actually
rested on the exchange. Every exit tier — edge_gone, misprice_captured,
misprice_time, the stop, time_forced_no, the catastrophe floor — runs its real
code against real prices.

WHAT IT STILL CANNOT TELL YOU
-----------------------------
* Latency. The recorded book is up to RECORD_BOOK_INTERVAL (5s) stale, and the
  replay assumes an exit decided at tick T fills against the last book at or
  before T. Live, the bot re-fetches. Reported as `stale_book_secs`.
* Market impact beyond the top of the recorded ladder. Walking the book assumes
  our own order does not move it, same assumption live paper trading makes.
* Queue position. A resting size of 80 does not mean 80 were available to us.
* Coverage. Depth is only recorded for a subset of tickers; exits with no
  recorded book at all are counted and reported separately rather than filled
  on a guess. See `no_book` in the output.

Usage:
    python3 no_exit_replay.py --start 2026-08-12 --end 2026-08-31
    python3 no_exit_replay.py --start 2026-08-12 --end 2026-08-31 --no-stop 0.30
"""
from __future__ import annotations

import argparse
import bisect
import datetime as dt
import glob
import gzip
import json
import sys
import zlib
import contextlib
import io
import time as _wall
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from kalshi_btc_bot import config as C
from kalshi_btc_bot import portfolio as portfolio_mod
from kalshi_btc_bot import positions as positions_mod
from kalshi_btc_bot import recorder as recorder_mod
from kalshi_btc_bot.fees import taker_fee
from kalshi_btc_bot.model import DistModel
from kalshi_btc_bot.portfolio import Portfolio
from kalshi_btc_bot.positions import PositionManager
from kalshi_btc_bot.signals import SignalEngine

from boundary_no_quote_replay import (
    join_regimes,
    normalize_universe,
    tolerant_jsonl_gz,
)

UTC = dt.timezone.utc


# ─────────────────────────────────────────────────────────────
# SIMULATED CLOCK
#
# positions.py and portfolio.py both read wall-clock time directly: MIN_HOLD_SECS
# compares against time.time(), and _hours_from() compares close_time against
# datetime.now(). Replaying recorded ticks under a real clock would make every
# position look infinitely old and every contract long expired, so both modules
# are pointed at a clock this driver advances tick by tick.
# ─────────────────────────────────────────────────────────────
class _Clock:
    now: float = 0.0


CLOCK = _Clock()


class _TimeShim:
    @staticmethod
    def time() -> float:
        return CLOCK.now

    @staticmethod
    def sleep(_seconds) -> None:
        return None


def _hours_from_sim(close_time: str) -> float:
    """positions._hours_from against the simulated clock. Same contract as the
    original, including the 1.0 fallback on an unparseable close_time."""
    try:
        ct = dt.datetime.fromisoformat(str(close_time).replace("Z", "+00:00"))
        now = dt.datetime.fromtimestamp(CLOCK.now, UTC)
        return (ct - now).total_seconds() / 3600
    except Exception:
        return 1.0


def install_sim_clock() -> None:
    positions_mod.time = _TimeShim
    portfolio_mod.time = _TimeShim
    positions_mod._hours_from = _hours_from_sim


# ─────────────────────────────────────────────────────────────
# RECORDED DEPTH
# ─────────────────────────────────────────────────────────────
class BookStore:
    """Recorded order books, looked up as 'the most recent book at or before t'.

    Never interpolates and never looks forward: a book stamped after the moment
    being priced is not knowledge the bot could have had.
    """

    def __init__(self) -> None:
        self._ts: dict[str, list[float]] = defaultdict(list)
        self._bk: dict[str, list[dict]] = defaultdict(list)
        self.rows = 0

    def load(self, paths: list[str]) -> None:
        for path in paths:
            self.load_day(path)

    def load_day(self, path: str) -> None:
        """Merge one day's books in, keeping each ticker's series time-sorted.

        Called once per day by the streaming loop rather than once for the whole
        range. Loading every day at once is what killed a 40-day replay with the
        OOM reaper (exit 137, 2026-09-21): six days is ~440k book rows, each
        holding two level lists, and forty days is ~3M.
        """
        staged: dict[str, list[tuple[float, dict]]] = defaultdict(list)
        for row in tolerant_jsonl_gz(path):
            tk = row.get("tk")
            if not tk:
                continue
            try:
                ts = dt.datetime.fromisoformat(row["t"]).timestamp()
            except Exception:
                continue
            staged[tk].append((ts, {"yes": row.get("yes") or [],
                                    "no": row.get("no") or []}))
            self.rows += 1
        for tk, items in staged.items():
            items.sort(key=lambda x: x[0])
            if tk in self._ts:
                merged = sorted(list(zip(self._ts[tk], self._bk[tk])) + items,
                                key=lambda x: x[0])
                self._ts[tk] = [t for t, _ in merged]
                self._bk[tk] = [b for _, b in merged]
            else:
                self._ts[tk] = [t for t, _ in items]
                self._bk[tk] = [b for _, b in items]

    def prune(self, before: float) -> int:
        """Drop books stamped before `before`; forget tickers left with none.

        A position here is an hourly contract, so no book older than its life can
        be needed to price an exit. Pruning too TIGHT would be silent and wrong —
        at() would return (None, inf) for a live position and the exit would fill
        on the near-expiry fallback instead of the real book — so the retention
        window is set from how long a position can live, not from a memory
        target.
        """
        dropped = 0
        for tk in list(self._ts):
            ts = self._ts[tk]
            i = bisect.bisect_left(ts, before)
            if i <= 0:
                continue
            dropped += i
            if i >= len(ts):
                del self._ts[tk]
                del self._bk[tk]
            else:
                self._ts[tk] = ts[i:]
                self._bk[tk] = self._bk[tk][i:]
        return dropped

    def live_rows(self) -> int:
        return sum(len(v) for v in self._ts.values())

    def at(self, ticker: str, when: float) -> tuple[dict | None, float]:
        """Returns (book, staleness_seconds). (None, inf) when nothing was
        recorded for this ticker at or before `when`."""
        ts = self._ts.get(ticker)
        if not ts:
            return None, float("inf")
        i = bisect.bisect_right(ts, when) - 1
        if i < 0:
            return None, float("inf")
        return self._bk[ticker][i], when - ts[i]


# ─────────────────────────────────────────────────────────────
# REPLAY SHIMS
# ─────────────────────────────────────────────────────────────
class ReplayClient:
    """Serves PositionManager.get_price()'s per-ticker fallback from recordings.

    That fallback is not an edge case here, it is the near-expiry path. The
    universe feed drops a contract ~5 minutes before its close (recorder blind
    spot, fixed for recording in 3b8459a but the feed still stops listing them),
    so a held position disappears from `_quotes` exactly when time_forced_no and
    the stop fire. get_price() then falls through to /markets/<ticker>, and a
    raising client would be swallowed by its bare `except:` and return
    (0, 0, "", "") — silently pricing the most important window at zero.

    The books stream still covers those minutes, because the recorder marks held
    positions (`held: true`) and captures them every RECORD_BOOK_INTERVAL. So
    answer from real recorded top-of-book, and count how often it was needed.
    """

    def __init__(self, books: "BookStore", close_times: dict[str, str]) -> None:
        self.calls = 0
        self.served = 0
        self.unserved = 0
        self._books = books
        self._ct = close_times

    def _request(self, method, endpoint, *args, **kwargs):
        self.calls += 1
        if not endpoint.startswith("/markets/"):
            raise RuntimeError(f"replay attempted an unsupported request: {endpoint}")
        ticker = endpoint.split("/markets/", 1)[1].split("/")[0]
        book, _stale = self._books.at(ticker, CLOCK.now)
        if book is None:
            self.unserved += 1
            raise RuntimeError(f"no recorded book for {ticker}")
        self.served += 1
        yes = book.get("yes") or []
        no = book.get("no") or []
        # Top of book from resting depth: best YES bid is the highest yes level;
        # the YES ask is the complement of the best NO bid (Kalshi books are
        # buy-side only on both sides).
        yes_bid = max((p for p, _ in yes), default=0.0) / 100.0
        no_bid = max((p for p, _ in no), default=0.0) / 100.0
        yes_ask = (1.0 - no_bid) if no_bid > 0 else 0.0
        return {"market": {
            "yes_bid_dollars": yes_bid,
            "yes_ask_dollars": yes_ask,
            "close_time": self._ct.get(ticker, ""),
            "status": "active",
        }}

    def login(self):
        return None


class ReplayLadder:
    """Stands in for ladder.Ladder as PositionManager.get_price() sees it: a
    `_quotes` map of ticker -> (yes_bid, yes_ask, close_time, status) plus the
    time it was refreshed. Rebuilt from the universe row every tick, so it is
    always fresh and get_price never falls through to a direct fetch."""

    def __init__(self) -> None:
        self._quotes: dict[str, tuple] = {}
        self._quotes_t: float = 0.0

    def publish(self, row: dict, now_epoch: float) -> None:
        quotes = {}
        for m in row.get("m") or []:
            tk = m.get("tk")
            if not tk:
                continue
            quotes[tk] = (float(m.get("b") or 0.0), float(m.get("a") or 0.0),
                          m.get("ct", ""), "active")
        self._quotes = quotes
        self._quotes_t = now_epoch


class ReplayPortfolio(Portfolio):
    """The bot's Portfolio with its two market-data reads redirected at the
    recordings. Everything else — sizing, fees, _walk_book, the sell path,
    settle_paper_position — is the production code, unmodified."""

    def __init__(self, client, books: BookStore, ladder: ReplayLadder) -> None:
        super().__init__(client)
        self._books = books
        self._ladder = ladder
        self.stale_samples: list[float] = []
        self.no_book_events = 0
        self.fresh_from_book = 0     # _fresh_quote answered from the recorded book
        self.fresh_from_feed = 0     # ... fell back to the bulk feed (no book)
        self.log: list[dict] = []
        # ticker -> the regime/signal context at ENTRY, for slicing exits by a
        # gate afterwards. Written by the driver when a position opens; survives
        # the position being popped on close, which is why it lives here.
        self._ctx_seen: dict[str, dict] = {}

    def _log_trade(self, action, ticker, side, count, price, true_prob=None,
                   pnl=None, peak_pnl_pct=None, reason="", **kw):
        """Capture to memory instead of appending to trades.csv.

        The base implementation appends to the LIVE trade log. On the first run
        of this harness that wrote 18 replayed 08-29/08-30 round trips into
        trades.csv stamped with the wall-clock date, mixed in among the running
        bot's real rows — the same file every P&L number in this repo is
        computed from. Removed by hand; this override is why it cannot recur.
        """
        # EVERY close path pops the position BEFORE logging (sell, try_maker_fill,
        # settle_paper_position), so reading pos["_ctx"] here always finds
        # nothing. The entry context is kept in a side table instead, written
        # when the position is opened and read here.
        ctx = self._ctx_seen.get(ticker) or {} if action == "sell" else {}
        self.log.append({
            "t": dt.datetime.fromtimestamp(CLOCK.now, UTC),
            "action": action, "ticker": ticker, "count": count,
            "price": price, "pnl": pnl, "reason": (reason or "").strip(),
            "ctx": ctx,
        })

    def _orderbook(self, ticker: str) -> dict:
        book, stale = self._books.at(ticker, CLOCK.now)
        if book is None:
            self.no_book_events += 1
            # BOTH SIDES MUST BE PRESENT, even when empty. buy_no and sell index
            # the result directly — `self._orderbook(ticker)["yes"]`
            # (portfolio.py:925) and `["no"]` (portfolio.py:1104) — so returning
            # a bare {} raises KeyError instead of declining. Crashed a 40-day
            # run on 2026-09-21 the moment it reached a ticker with no recorded
            # depth; it had never surfaced because the session stop was halting
            # the replay on day 14 before it got there.
            #
            # Empty levels are the honest answer: _walk_book returns (0, 0.0),
            # the caller logs "no book depth" and declines. Depth is only
            # recorded for a subset of tickers, so this is a routine outcome,
            # not an error.
            return {"yes": [], "no": []}
        self.stale_samples.append(stale)
        return {"yes": book.get("yes") or [], "no": book.get("no") or []}

    def _fresh_quote(self, ticker: str, attempts: int = 3) -> tuple:
        """Top of the RECORDED BOOK, not the universe (bulk-feed) quote.

        Live, _fresh_quote() hits /markets/<ticker>, which tracks the book
        closely (2026-09-03: agreed with the book 7/12, bulk feed 1/12). The
        replay used to answer it from the universe row, i.e. the bulk feed —
        measured 2026-11-17 to lag the resting book by ~20-30 s (best match 4
        snapshots back). buy_no() sets its limit price and re-checks spread and
        net edge off this quote, so the replay was gating entries on a quote
        the live bot never sees. Falls back to the feed only when no book was
        recorded for the ticker, and counts how often.
        """
        book, _stale = self._books.at(ticker, CLOCK.now)
        if book is not None:
            yes = book.get("yes") or []
            no = book.get("no") or []
            bid = max((float(p) for p, _ in yes), default=0.0) / 100.0
            no_bid = max((float(p) for p, _ in no), default=0.0) / 100.0
            ask = round(1.0 - no_bid, 4) if no_bid > 0 else 0.0
            self.fresh_from_book += 1
            if bid > 0 and ask > 0 and ask > bid:
                return bid, ask
            return 0.0, 0.0
        self.fresh_from_feed += 1
        hit = self._ladder._quotes.get(ticker)
        if not hit:
            return 0.0, 0.0
        bid, ask = hit[0], hit[1]
        if bid > 0 and ask > 0:
            return bid, ask
        return 0.0, 0.0


# ─────────────────────────────────────────────────────────────
# DRIVER
# ─────────────────────────────────────────────────────────────
class OfficialSettlements:
    """Kalshi's own result for each settled contract, cached beside the
    recordings.

    WHY NOT RECORDED SPOT. The replay used to settle a position from recorded
    spot at close_time. Kalshi settles on its index, averaged into the close,
    and the two disagree exactly where it matters: near a band edge at expiry.
    Measured 2026-10-15 over the 42 baseline positions dumped by
    time_forced_no — the ones still near the band at the buzzer — holding them
    was worth -$46.86 under the spot rule and -$78.50 under Kalshi's official
    results. The spot rule agreed on 45/46 positions that rode to expiry
    untroubled, which is why it looked fine. Any treatment that holds more
    positions into the close was being flattered by it.

    Fetched lazily, one contract at a time (the event-level listing is large
    enough that the proxy truncates it), and cached so every later run is
    offline. A failed lookup falls back to the spot rule and is COUNTED, so a
    run that leaned on the fallback says so.
    """

    URL = "https://api.elections.kalshi.com/trade-api/v2/markets/{}"

    def __init__(self, path: str, enabled: bool = True) -> None:
        self.path = path
        self.enabled = enabled
        self.cache: dict[str, str] = {}
        self.official = self.fallback = self.disagree = 0
        self._dirty = False
        try:
            with open(path) as fh:
                self.cache = json.load(fh)
        except (OSError, ValueError):
            self.cache = {}

    def result(self, ticker: str) -> str | None:
        """'yes' / 'no', or None when Kalshi's result is unavailable."""
        if not self.enabled:
            return None
        if ticker in self.cache:
            return self.cache[ticker]
        import urllib.request
        for attempt in range(3):
            try:
                with urllib.request.urlopen(self.URL.format(ticker),
                                            timeout=15) as r:
                    m = json.load(r).get("market") or {}
                res = m.get("result")
                if res in ("yes", "no"):
                    self.cache[ticker] = res
                    self._dirty = True
                    return res
                return None                     # not settled yet
            except Exception:
                _wall.sleep(1 + attempt)
        return None

    def save(self) -> None:
        if not self._dirty:
            return
        import os
        # per-process temp name: parallel replays shared ".tmp" and the loser
        # of the os.replace race crashed after a full 2-hour run (2026-11-30)
        tmp = f"{self.path}.{os.getpid()}.tmp"
        with open(tmp, "w") as fh:
            json.dump(self.cache, fh)
        os.replace(tmp, self.path)


def recordings_dir() -> str:
    """Where this instrument's recordings live.

    Mirrors recorder._DIR exactly: BTC keeps the bare recordings/ path so the
    452MB of existing history and every tool globbing it keep working, and any
    other instrument sits in a subdirectory. Reading the recorder rather than
    rebuilding the rule means the two cannot drift apart.
    """
    from kalshi_btc_bot import recorder as _rec
    return str(_rec._DIR)


def last_recorded_day(stream: str = "universe") -> str:
    """The newest recorded UTC day, for use as the default --end.

    --end was hardcoded to "2026-08-31". Recording continued past it, so every
    run that did not pass an explicit range silently measured the first 20 days
    of a 65-day archive and reported 14 day-clusters against a MIN_CLUSTERS=30
    bar — while looking, from the output, like a full-history run. A stale
    constant here does not fail, it just quietly shrinks the sample, so it is
    derived from the files instead.
    """
    days = sorted(Path(p).stem.split("_")[1][:10]
                  for p in glob.glob(f"{recordings_dir()}/{stream}_*.jsonl.gz"))
    return days[-1] if days else "2026-08-31"


def daterange_paths(stream: str, start: str, end: str) -> list[str]:
    out = []
    for p in sorted(glob.glob(f"{recordings_dir()}/{stream}_*.jsonl.gz")):
        day = Path(p).stem.split("_")[1][:10]
        if start <= day <= end:
            out.append(p)
    return out


def build_spot_series(quote_paths: list[str]) -> tuple[list[float], list[float]]:
    ts, sp = [], []
    for path in quote_paths:
        for row in tolerant_jsonl_gz(path):
            s = row.get("spot")
            if s is None:
                continue
            try:
                ts.append(dt.datetime.fromisoformat(row["t"]).timestamp())
            except Exception:
                continue
            sp.append(float(s))
    order = sorted(range(len(ts)), key=lambda i: ts[i])
    return [ts[i] for i in order], [sp[i] for i in order]


def spot_at(ts: list[float], sp: list[float], when: float,
            tolerance: float = 120.0) -> float | None:
    """Recorded spot nearest `when`. test_expiring_window.py documents the quotes
    stream as the settlement source — it is the only one continuous through
    expiry, since the universe feed drops contracts ~5 min before close."""
    if not ts:
        return None
    i = bisect.bisect_left(ts, when)
    best, bestd = None, float("inf")
    for j in (i - 1, i, i + 1):
        if 0 <= j < len(ts):
            d = abs(ts[j] - when)
            if d < bestd:
                best, bestd = sp[j], d
    return best if bestd <= tolerance else None


def run(start: str, end: str, capital: float, verbose: bool,
        spot_settle: bool = False) -> dict:
    install_sim_clock()
    import os
    settlements = OfficialSettlements(
        os.path.join(recordings_dir(), "official_settlements.json"),
        enabled=not spot_settle)

    uni_paths = daterange_paths("universe", start, end)
    bk_paths = daterange_paths("books", start, end)
    q_paths = daterange_paths("quotes", start, end)
    if not uni_paths:
        raise SystemExit(f"no universe recordings in {start}..{end} "
                         "(universe starts 2026-08-12)")

    # STREAMED DAY BY DAY. Holding the whole range killed a 40-day run with the
    # OOM reaper (exit 137) and made 13 days time out: the tick list, the quote
    # list and every ticker's book series were all resident at once, and six days
    # alone is ~195k ticks and ~440k book rows. Days are now loaded one at a time
    # and books are pruned behind the cursor, so peak memory tracks the retention
    # window rather than the length of the range.
    #
    # The spot series is the one thing still read whole: it is only timestamps
    # and floats (~35k/day), and settlement for a 23:00 expiry has to resolve
    # into the FOLLOWING day's file, so it cannot be streamed alongside the rest.
    books = BookStore()
    s_ts, s_sp = build_spot_series(q_paths)
    print(f"  {len(uni_paths)} universe / {len(bk_paths)} book / "
          f"{len(q_paths)} quote days · {len(s_ts):,} spot samples · "
          f"streaming one day at a time")

    def _day_of(p: str) -> str:
        return Path(p).stem.split("_")[1][:10]

    by_u = {_day_of(p): p for p in uni_paths}
    by_b = {_day_of(p): p for p in bk_paths}
    by_q = {_day_of(p): p for p in q_paths}

    # A position is an hourly contract, so two hours of book history is twice
    # what any live exit can reach back for.
    BOOK_RETENTION_SECS = 2 * 3600

    # ticker -> close_time, so the near-expiry fallback answers with the real
    # close rather than "", which _hours_from() turns into 1.0 and would make an
    # expired contract look like it had an hour left. Populated as days stream;
    # ReplayClient holds this dict by reference, and a ticker is always seen on
    # the ladder before it can be held, so it is filled before it is needed.
    close_times: dict[str, str] = {}

    def tick_stream():
        """Yields regime-joined universe ticks, one day's worth at a time."""
        for d in sorted(by_u):
            if d in by_b:
                books.load_day(by_b[d])
            rows = tolerant_jsonl_gz(by_u[d])
            rows.sort(key=lambda r: r.get("t", ""))
            qrows = tolerant_jsonl_gz(by_q[d]) if d in by_q else []
            qrows.sort(key=lambda r: r.get("t", ""))
            # The universe stream carries {t, spot, win, m} and NO regime —
            # regime lives in the quotes stream. Reading row["rg"] off a
            # universe row yields None for every tick, which skips the signal
            # call entirely and reports a clean zero rather than an error.
            joined = join_regimes(rows, qrows, tolerance_secs=5)
            del rows, qrows
            for r in joined:
                for m in r.get("m") or []:
                    tk, ct = m.get("tk"), m.get("ct")
                    if tk and ct:
                        close_times[tk] = ct
            yield from joined
            # Prune AFTER the day, so a position still open across midnight
            # keeps the history its exit will price against.
            if joined:
                try:
                    last = dt.datetime.fromisoformat(joined[-1]["t"]).timestamp()
                    books.prune(last - BOOK_RETENTION_SECS)
                except Exception:
                    pass
            del joined

    # Never write recordings from a replay.
    recorder_mod.ENABLED = False

    client = ReplayClient(books, close_times)
    ladder = ReplayLadder()
    pf = ReplayPortfolio(client, books, ladder)
    pf.sync()                      # paper baseline: cash = PAPER_CAPITAL
    pf.real_cash = capital
    pf.start_total = capital
    pf.peak_total = capital

    dist = DistModel()
    engine = SignalEngine(dist, use_market_posterior=True)
    pm = PositionManager(client, pf, dist, None, ladder=ladder)

    # The production ladder print()s a watch line per position per tick and a
    # banner per fill. Over ~800k replayed ticks that is the single largest cost
    # in the run and it buries the summary. Swallow it; progress goes to stderr.
    class _Null(io.TextIOBase):
        def write(self, _s):
            return 0

    entries = 0
    started = _wall.time()
    day = None
    sink = _Null()
    n_ticks = 0
    for i, row in enumerate(tick_stream()):
        n_ticks = i + 1
        try:
            now = dt.datetime.fromisoformat(row["t"])
        except Exception:
            continue
        if now.date() != day:
            # SESSION STOP IS PER SESSION, SO RESET ITS PEAK EACH DAY.
            #
            # can_trade() halts new entries when equity falls SESSION_STOP_PCT
            # below peak_total, and peak_total is never reset. Live that is a
            # per-session circuit breaker — every restart re-baselines it — but
            # a multi-day replay treats it as an ALL-TIME halt. Measured
            # 2026-09-21 on the first 40-day run: entries froze at 18 on
            # 2026-08-25 and the remaining 26 days traded nothing, while the
            # Sep 15-20 window alone produces 36 entries.
            #
            # Re-baselining the peak (not the equity) at each day boundary makes
            # it a DAILY drawdown limit, which is the closest honest analogue to
            # how the bot actually runs. Cumulative P&L is untouched.
            if day is not None:
                pf.peak_total = pf.total_value()
            day = now.date()
            # No total to count against — the stream is not materialised.
            # `books` is the live row count after pruning, which is the number
            # worth watching: if it grows without bound the pruning is broken.
            print(f"    {day}  tick {i:>8,}  entries={entries}  "
                  f"P&L=${pf.realized_pnl:+.2f}  books={books.live_rows():,}  "
                  f"[{_wall.time()-started:.0f}s]", file=sys.stderr, flush=True)
        CLOCK.now = now.timestamp()
        ladder.publish(row, CLOCK.now)

        rg = row.get("rg") or {}
        spot, vol = row.get("spot"), rg.get("v")
        if spot is None or not vol:
            continue
        regime = {
            "regime": rg.get("r"), "direction": rg.get("d"), "vol": vol,
            "zscore": rg.get("z") or 0.0, "mom": rg.get("m") or 0.0,
        }

        # 1. EXITS FIRST, exactly as app.py orders them: exits are never gated.
        with contextlib.redirect_stdout(sink):
            pm.manage(float(spot), float(vol), regime)

        # 2. Settle anything whose close_time has passed. Live, Kalshi's status
        #    flips and positions.manage() catches it; the recordings carry no
        #    status field, so resolve from recorded spot at close instead.
        for tk in list(pf.positions.keys()):
            pos = pf.positions[tk]
            ct = pos.get("close_time") or ""
            if not ct or _hours_from_sim(ct) > 0:
                continue
            try:
                close_epoch = dt.datetime.fromisoformat(
                    ct.replace("Z", "+00:00")).timestamp()
            except Exception:
                continue
            ss = spot_at(s_ts, s_sp, close_epoch)
            c = pos["contract"]
            spot_yes = (None if ss is None
                        else float(c["low"]) <= ss < float(c["high"]))
            official = settlements.result(tk)
            if official is not None:
                yes_won = official == "yes"
                settlements.official += 1
                if spot_yes is not None and spot_yes != yes_won:
                    settlements.disagree += 1
            elif spot_yes is None:
                pf.positions.pop(tk, None)      # unresolvable, drop uncounted
                continue
            else:
                yes_won = spot_yes
                settlements.fallback += 1
            with contextlib.redirect_stdout(sink):
                pf.settle_paper_position(tk, 0.0 if yes_won else 1.0)

        # 3. ENTRIES, behind the same gate live uses.
        with contextlib.redirect_stdout(sink):
            tradeable = pf.can_trade()
        if not tradeable:
            continue
        lad = normalize_universe(row, now)
        sig = engine.find_boundary_no(
            float(spot), float(vol), regime, lad, pf.positions,
            real_cash=pf.real_cash, start_total=pf.start_total,
        )
        if sig is None:
            continue
        with contextlib.redirect_stdout(sink):
            ok = pf.buy_no(sig, float(sig.get("true_prob") or 0.0), dist,
                           float(spot), float(vol), regime)
        if ok:
            entries += 1
            # Stamp the ENTRY CONTEXT onto the position. Slicing exits by a gate
            # afterwards needs the gate's value AT ENTRY, and nothing in
            # trades.csv or the log carries it. Kept out of the bot's own
            # Portfolio on purpose: this is harness instrumentation.
            _ctx = None
            if sig["ticker"] in pf.positions:
                _ctx = {
                    "z": float(regime.get("zscore") or 0.0),
                    "regime": regime.get("regime"),
                    "direction": regime.get("direction"),
                    "true_prob": float(sig.get("true_prob") or 0.0),
                    "hours": float(sig.get("hours") or 0.0),
                    "vr": float((row.get("rg") or {}).get("vr") or 0.0),
                }
                pf._ctx_seen[sig["ticker"]] = _ctx
            if verbose:
                print(f"  [{now:%m-%d %H:%M}] BUY_NO {sig['ticker'][-18:]} "
                      f"true={float(sig.get('true_prob') or 0):.0%}")

    settlements.save()
    return {
        "entries": entries, "portfolio": pf, "client": client,
        "ticks": n_ticks, "settlements": settlements,
    }


def report(res: dict, capital: float, dump: str | None = None) -> None:
    pf: ReplayPortfolio = res["portfolio"]
    sells = [r for r in pf.log if r["action"] == "sell"]
    print(f"\n{'═'*62}\n  EXIT-LADDER REPLAY — real quotes, real depth\n{'─'*62}")
    # FEES ARE NOT IN realized_pnl. portfolio.sell computes
    # pnl = (bid - entry) * count and charges the taker fee against cash
    # separately, so pf.realized_pnl is GROSS. Reporting it as "return" without
    # saying so overstates the result by roughly 2.8% of notional per round
    # trip — which on this strategy is larger than the gross edge itself.
    # A MAKER FILL PAYS NO FEE. try_maker_fill credits cash at the resting
    # price and charges nothing, so summing taker_fee over every log row would
    # invent a fee the replay never paid and hide the entire effect of the
    # change being measured. Maker sells are tagged "(maker)" by _log_trade.
    fees = 0.0
    notional = 0.0
    maker_sells = 0
    for r in pf.log:
        try:
            n, px = int(r["count"]), float(r["price"])
        except (KeyError, TypeError, ValueError):
            continue
        if r["action"] == "sell" and "(maker)" in (r.get("reason") or ""):
            maker_sells += 1
            r["fee"] = 0.0
        elif r["action"] == "sell" and (r.get("reason") or "") == "expired_settled":
            r["fee"] = 0.0          # settlement is free on Kalshi
        else:
            r["fee"] = taker_fee(n, px)
        fees += r["fee"]
        if r["action"] == "buy":
            notional += n * px
    net = pf.realized_pnl - fees

    print(f"  Entries:            {res['entries']}")
    print(f"  Still open at end:  {len(pf.positions)}")
    print(f"  Gross P&L:          ${pf.realized_pnl:+.2f}   "
          f"({pf.realized_pnl / notional:+.2%} of notional)" if notional else "")
    print(f"  Taker fees:         ${-fees:+.2f}   "
          f"({fees / notional:.2%} of notional)" if notional else "")
    print(f"  NET P&L:            ${net:+.2f}")
    print(f"  Return on capital:  {net / capital:+.2%}   "
          f"(gross {pf.realized_pnl / capital:+.2%})")
    print(f"  Notional traded:    ${notional:,.0f}")
    if pf.stale_samples:
        s = sorted(pf.stale_samples)
        print(f"  Book staleness:     median {s[len(s)//2]:.1f}s  "
              f"p90 {s[int(len(s)*0.9)]:.1f}s  n={len(s):,}")
    print(f"  Exits with no recorded book: {pf.no_book_events}")
    print(f"  Fresh quotes from book:      {getattr(pf, 'fresh_from_book', 0)} "
          f"(feed fallback {getattr(pf, 'fresh_from_feed', 0)})")
    print(f"  Near-expiry book fallback:   {res['client'].served} served, "
          f"{res['client'].unserved} unserved")
    st = res.get("settlements")
    if st is not None:
        print(f"  Settled by Kalshi result:     {st.official}  "
              f"(spot rule would disagree on {st.disagree}); "
              f"spot fallback {st.fallback}")
    if sells:
        wins = [r for r in sells if (r["pnl"] or 0) > 0]
        print(f"  Round trips:        {len(sells)}   win rate {len(wins)/len(sells):.1%}")
        agg: dict[str, list] = {}
        for r in sells:
            a = agg.setdefault(r["reason"] or "?", [0, 0.0])
            a[0] += 1
            a[1] += r["pnl"] or 0.0
        print(f"{'─'*62}\n  Exit breakdown:")
        for k, (n, p) in sorted(agg.items(), key=lambda x: -x[1][1]):
            print(f"    {k:24s} {n:4d} trades   ${p:+9.2f}   avg ${p/n:+6.2f}")
    if maker_sells:
        print(f"  Maker exits (no fee): {maker_sells} of {len(sells)} "
              f"({maker_sells/len(sells):.0%})")
    print(f"{'═'*62}")
    _stats(pf, capital, dump)


def _stats(pf: "ReplayPortfolio", capital: float,
           dump: str | None = None) -> None:
    """Day-clustered bootstrap and an equity-path Monte Carlo.

    WHY CLUSTERED BY DAY, not by trade. Trades inside one hour share a spot
    path, a regime read and often a band, so their P&Ls are not independent —
    an i.i.d. trade bootstrap understates the interval by roughly the square
    root of the intra-day cluster size and will report significance that is not
    there. This repo has made that error before; MIN_CLUSTERS = 30 is the bar
    for quoting an interval at all.

    THE P-VALUE IS ONE-SIDED AGAINST ZERO and is a bootstrap p, not a t-test:
    the share of resampled universes in which net P&L lands on the wrong side
    of zero. With ~40 day-clusters its resolution is about 0.025, so read 0.00
    as "< 0.03", never as "p < 0.001".
    """
    import numpy as np

    # Net per round trip: realised P&L minus the fees on BOTH legs. Fees were
    # stamped onto the log rows in report(); a maker exit carries 0.
    buys: dict[str, list] = {}
    trips = []
    for r in pf.log:
        if r["action"] == "buy":
            buys.setdefault(r["ticker"], []).append(r)
        elif r["action"] == "sell":
            b = buys.get(r["ticker"]) or None
            br = b.pop(0) if b else {}
            entry_fee = br.get("fee", 0.0)
            trips.append({
                "day": r["t"].date(),
                "net": (r["pnl"] or 0.0) - entry_fee - r.get("fee", 0.0),
                "reason": r.get("reason") or "",
                # Enough to find the entry again in the recorded books, for
                # studies that ask "what if this entry had been done
                # differently" (maker_entry_study.py) without re-running here.
                "ticker": r["ticker"],
                "entry_t": br["t"].isoformat() if br.get("t") else None,
                "entry_px": br.get("price"),
                "entry_fee": entry_fee,
                "exit_t": r["t"].isoformat(),
                "exit_px": r.get("price"),
                "count": r.get("count"),
                **(r.get("ctx") or {}),
            })
    if not trips:
        return

    days = sorted({t["day"] for t in trips})
    by_day = {d: sum(t["net"] for t in trips if t["day"] == d) for d in days}
    vals = np.array([by_day[d] for d in days], dtype=float)
    total = float(vals.sum())

    print(f"\n{'─'*62}\n  STATISTICS  "
          f"({len(trips)} round trips over {len(days)} day-clusters)")
    if len(days) < 30:
        print(f"  ⚠️  {len(days)} clusters is below the MIN_CLUSTERS=30 bar — "
              f"interval below is indicative only.")

    if dump:
        # Per-day nets, for a PAIRED comparison against another run. Comparing
        # two runs by their totals alone cannot separate the treatment from
        # day-luck, because both runs saw the same 39 days; the paired
        # difference can. See paired_delta.py.
        import json
        with open(dump, "w") as fh:
            json.dump({str(d): by_day[d] for d in days}, fh)
        print(f"  per-day nets written to {dump}")
        # Per-TRIP records too, carrying the entry context. One run then
        # supports slicing by any entry gate without re-running the replay.
        tpath = dump.replace(".json", "") + "_trips.json"
        with open(tpath, "w") as fh:
            json.dump([{**t, "day": str(t["day"])} for t in trips], fh)
        print(f"  per-trip records written to {tpath}")

    rng = np.random.default_rng(20260927)
    B = 20000
    draws = rng.choice(vals, size=(B, len(vals)), replace=True).sum(axis=1)
    lo, hi = np.percentile(draws, [2.5, 97.5])
    p_one = float((draws <= 0).mean())          # H1: net > 0
    print(f"  Net P&L:            ${total:+.2f}  "
          f"({total/capital:+.2%} on ${capital:.0f})")
    print(f"  Day-clustered 95%:  [${lo:+.2f}, ${hi:+.2f}]  "
          f"([{lo/capital:+.2%}, {hi/capital:+.2%}])")
    print(f"  One-sided p (>0):   {p_one:.3f}   "
          f"{'NOT significant' if p_one > 0.05 else 'significant'}")
    print(f"  Per day:            ${vals.mean():+.3f} ± {vals.std(ddof=1):.3f}"
          f"   ({int((vals > 0).sum())}/{len(vals)} days positive)")
    per = np.array([t["net"] for t in trips])
    print(f"  Per round trip:     ${per.mean():+.3f}   "
          f"median ${float(np.median(per)):+.3f}   "
          f"win rate {(per > 0).mean():.1%}")

    # Equity-path Monte Carlo: same trades, shuffled order. Tells you what
    # drawdown this edge can produce by sequencing luck alone — the number that
    # decides whether the account survives to realise the mean.
    M = 5000
    idx = rng.permuted(np.tile(np.arange(len(per)), (M, 1)), axis=1)
    paths = np.cumsum(per[idx], axis=1)
    peaks = np.maximum.accumulate(paths, axis=1)
    dd = (peaks - paths).max(axis=1)
    ruin = float((paths.min(axis=1) <= -capital * 0.10).mean())
    print(f"  MC max drawdown:    median ${np.median(dd):.2f}   "
          f"p95 ${np.percentile(dd, 95):.2f}   "
          f"(on ${capital:.0f}: {np.percentile(dd, 95)/capital:.1%})")
    print(f"  P(down 10% of capital at some point): {ruin:.1%}")

    # LONGER-HORIZON PROJECTION — read the caveat, it is not optional.
    #
    # This scales the DAY-CLUSTERED bootstrap out to a year of trading days. It
    # answers "what would this sample, repeated, pay?" and nothing else. It is
    # NOT a forecast, for a specific measured reason: the sample is not
    # stationary. NO entry prices over this same period got +0.030 MORE
    # expensive (2.5 SE), so the later days are not draws from the same
    # distribution as the earlier ones, and a bootstrap cannot see that.
    #
    # Quoted as an interval on purpose. If the interval spans zero — which it
    # has every time this has been run — the point estimate is not a number to
    # plan around, in either direction.
    TD = 252
    ann = draws / len(vals) * TD
    a_lo, a_hi = np.percentile(ann, [2.5, 97.5])
    print(f"{'─'*62}\n  PROJECTED TO {TD} TRADING DAYS "
          f"(scaled from {len(vals)} day-clusters — see caveat in source)")
    print(f"  Net:                ${vals.mean()*TD:+,.0f}   "
          f"95% [${a_lo:+,.0f}, ${a_hi:+,.0f}]")
    print(f"  On ${capital:.0f} capital:   {vals.mean()*TD/capital:+.1%}   "
          f"95% [{a_lo/capital:+.1%}, {a_hi/capital:+.1%}]")
    if a_lo < 0 < a_hi:
        print(f"  ⚠️  The interval SPANS ZERO. This sample does not establish "
              f"a sign, let alone a rate.")
    print(f"{'═'*62}")


def main() -> None:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--start", default="2026-08-12")
    ap.add_argument("--end", default=None,
                    help="default: the newest recorded day (was hardcoded to "
                         "2026-08-31, silently capping every run at 20 days)")
    ap.add_argument("--capital", type=float, default=500.0)
    ap.add_argument("--no-stop", type=float, default=None,
                    help="override NO_STOP for this run")
    ap.add_argument("--edge-gone-ratio", type=float, default=None,
                    help="override NO_EDGE_GONE_RATIO for this run")
    ap.add_argument("--target-price", type=float, default=None,
                    help="sell when the NO bid reaches this absolute price")
    ap.add_argument("--edge-gone-min-gain", type=float, default=None,
                    help="require this much gain before edge_gone may fire")
    ap.add_argument("--maker-floor-gain", type=float, default=None,
                    help="rest profit exits no lower than entry*(1+x) instead "
                         "of one tick inside the bid (moves the exit PRICE, "
                         "where --edge-gone-min-gain moves the TRIGGER)")
    ap.add_argument("--edge-gone-min-bid", type=float, default=None,
                    help="edge_gone may not sell below this NO bid")
    ap.add_argument("--skip-dist", default=None,
                    help="'lo,hi' $: skip BOUNDARY_NO bands this far from spot")
    ap.add_argument("--stop-skip-mins", type=float, default=None,
                    help="no NO stop inside this many minutes of close")
    ap.add_argument("--time-forced-hours", type=float, default=None,
                    help="override TIME_FORCED_NO_HOURS; <=0 holds to settlement")
    ap.add_argument("--spot-settle", action="store_true",
                    help="settle from recorded spot at close instead of "
                         "Kalshi's official result (the pre-2026-10-15 rule)")
    ap.add_argument("--verbose", action="store_true")
    ap.add_argument("--dump-days", default=None,
                    help="write per-day net P&L to this JSON, for paired_delta.py")
    args = ap.parse_args()
    if args.end is None:
        args.end = last_recorded_day()

    if args.no_stop is not None:
        C.NO_STOP = args.no_stop
    if args.edge_gone_ratio is not None:
        C.NO_EDGE_GONE_RATIO = args.edge_gone_ratio
    if args.time_forced_hours is not None:
        C.TIME_FORCED_NO_HOURS = args.time_forced_hours
    if args.edge_gone_min_gain is not None:
        C.NO_EDGE_GONE_MIN_GAIN = args.edge_gone_min_gain
    if args.maker_floor_gain is not None:
        C.MAKER_EXIT_FLOOR_GAIN = args.maker_floor_gain
    if args.target_price is not None:
        C.NO_TARGET_PRICE = args.target_price
    if args.edge_gone_min_bid is not None:
        C.NO_EDGE_GONE_MIN_BID = args.edge_gone_min_bid
    if args.skip_dist is not None:
        lo, hi = (float(x) for x in args.skip_dist.split(","))
        C.BOUNDARY_NO_SKIP_DIST = (lo, hi)
    if args.stop_skip_mins is not None:
        C.NO_STOP_SKIP_MINS = args.stop_skip_mins
    print(f"  NO_EDGE_GONE_MIN_BID={getattr(C, 'NO_EDGE_GONE_MIN_BID', None)}  "
          f"BOUNDARY_NO_SKIP_DIST={getattr(C, 'BOUNDARY_NO_SKIP_DIST', None)}  "
          f"NO_STOP_SKIP_MINS={getattr(C, 'NO_STOP_SKIP_MINS', None)}")

    print(f"\n  🔁 EXIT-LADDER REPLAY  {args.start} -> {args.end}  "
          f"${args.capital:.0f}")
    print(f"  NO_STOP={C.NO_STOP}  NO_EDGE_GONE_RATIO={C.NO_EDGE_GONE_RATIO}  "
          f"MIN_HOLD_SECS={C.MIN_HOLD_SECS}  "
          f"TIME_FORCED_NO_HOURS={C.TIME_FORCED_NO_HOURS}")
    print(f"  NO_EDGE_GONE_MIN_GAIN={C.NO_EDGE_GONE_MIN_GAIN}  "
          f"MAKER_EXIT_FLOOR_GAIN={C.MAKER_EXIT_FLOOR_GAIN}  "
          f"NO_TARGET_PRICE={getattr(C, 'NO_TARGET_PRICE', None)}")
    res = run(args.start, args.end, args.capital, args.verbose,
              spot_settle=args.spot_settle)
    report(res, args.capital, args.dump_days)


if __name__ == "__main__":
    main()
