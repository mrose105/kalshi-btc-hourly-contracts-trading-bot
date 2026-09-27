"""Is the difference between two replay runs real, or is it day-luck?

WHY A PAIRED TEST. Two `no_exit_replay.py` runs over the same window are NOT
independent samples. They see the same 39 days, the same spot path, the same
candidate ladder, and mostly the same entries — the only difference is the
treatment. Comparing their totals and eyeballing the gap ignores that, and
comparing their two separate confidence intervals is worse: both intervals are
±$50 wide because BTC days are volatile, so any real effect of a few dollars
disappears inside them and every treatment looks like noise.

The paired difference cancels the shared day. If both runs lost $12 on 08-21
because BTC ran, the difference on 08-21 is ~0 and that day contributes nothing
to the uncertainty. What is left is the treatment.

STILL CLUSTERED BY DAY. The bootstrap resamples whole days, not trades, because
trades inside one hour share a spot path and a regime read. MIN_CLUSTERS = 30 is
this repo's bar for quoting an interval at all.

TWO-SIDED, and stated as such. We are asking "did this change anything", not
"please confirm it helped".

Usage:
    python3 no_exit_replay.py --start S --end E --dump-days /tmp/a.json
    python3 no_exit_replay.py --start S --end E --dump-days /tmp/b.json   # treated
    python3 paired_delta.py /tmp/a.json /tmp/b.json --labels cross,rest
"""
from __future__ import annotations

import argparse
import json

import numpy as np

MIN_CLUSTERS = 30


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("baseline")
    ap.add_argument("treated")
    ap.add_argument("--labels", default="baseline,treated")
    ap.add_argument("--capital", type=float, default=500.0)
    ap.add_argument("--draws", type=int, default=50000)
    args = ap.parse_args()
    lo_name, hi_name = (args.labels.split(",") + ["treated"])[:2]

    a = json.load(open(args.baseline))
    b = json.load(open(args.treated))
    days = sorted(set(a) & set(b))
    only = (set(a) ^ set(b))
    if not days:
        raise SystemExit("  no overlapping days — nothing to pair")

    av = np.array([a[d] for d in days])
    bv = np.array([b[d] for d in days])
    d = bv - av

    print(f"\n{'═'*64}\n  PAIRED DAY-CLUSTERED DELTA — {hi_name} vs {lo_name}\n{'─'*64}")
    print(f"  Paired days:        {len(days)}"
          + (f"   ({len(only)} day(s) in only one run, dropped)" if only else ""))
    if len(days) < MIN_CLUSTERS:
        print(f"  ⚠️  below MIN_CLUSTERS={MIN_CLUSTERS} — indicative only")
    print(f"  {lo_name:<18}  ${av.sum():+8.2f}")
    print(f"  {hi_name:<18}  ${bv.sum():+8.2f}")
    print(f"  Delta:              ${d.sum():+8.2f}   "
          f"({d.sum()/args.capital:+.2%} on ${args.capital:.0f})")

    rng = np.random.default_rng(20260927)
    draws = rng.choice(d, size=(args.draws, len(d)), replace=True).sum(axis=1)
    lo, hi = np.percentile(draws, [2.5, 97.5])
    # Two-sided bootstrap p: the share of resampled universes landing on the
    # opposite side of zero from the observed effect, doubled.
    p = 2 * min((draws <= 0).mean(), (draws >= 0).mean())
    p = min(1.0, float(p))
    print(f"  95% CI on delta:    [${lo:+.2f}, ${hi:+.2f}]")
    print(f"  Two-sided p:        {p:.4f}   "
          f"{'SIGNIFICANT' if p < 0.05 else 'not significant'}")
    print(f"  Days better:        {int((d > 0).sum())}/{len(d)}   "
          f"worse {int((d < 0).sum())}   unchanged {int((d == 0).sum())}")
    print(f"  Per day:            ${d.mean():+.3f} ± {d.std(ddof=1):.3f}")

    # A sign test as a non-parametric cross-check. It ignores magnitude
    # entirely, so it cannot be carried by one lucky day — which is the failure
    # mode a mean-based test has on 39 fat-tailed clusters.
    nz = d[d != 0]
    if len(nz):
        k = int((nz > 0).sum())
        n = len(nz)
        # Exact two-sided binomial against p=0.5, no scipy dependency.
        from math import comb
        tail = sum(comb(n, i) for i in range(0, min(k, n - k) + 1)) / 2 ** n
        print(f"  Sign test:          {k}/{n} days better, "
              f"two-sided p={min(1.0, 2*tail):.4f}")
    print(f"{'═'*64}")


if __name__ == "__main__":
    main()
