"""Does buying 'high' (far above EMA21) lose?  Live ribbon rule, every trade bucketed by how many points the entry
close was from the 10-min EMA21 (for a SELL: below it).  Per bucket: trades, win %, average points, total points.

Prices are rescaled per calendar year like the other multi-year tests, so a 60-pt gap means the same in 2021 as in 2026.
Usage on the VPS (no login):  ~/venv/bin/python ribbon_entry_distance.py            # 5 years
                              ~/venv/bin/python ribbon_entry_distance.py --yahoo    # last 60 days only
"""
from __future__ import annotations

import argparse

import pandas as pd

import ribbon_exit_test as rx
import ribbon_filter_test as ft

LIVE = dict(exit_mode="touch", touch_buf=20, trail=(150, 80), be=60)
BUCKETS = [(-999, 30), (30, 45), (45, 60), (60, 80), (80, 100), (100, 999)]


def table(t: pd.DataFrame, title: str) -> None:
    print(f"\n=== {title}: {len(t)} trades, {t.pts.sum():+,.0f} pts ===")
    rows = []
    for lo, hi in BUCKETS:
        x = t[(t.ext >= lo) & (t.ext < hi)]
        if x.empty:
            continue
        rows.append(dict(entry_above_EMA21=f"{lo if lo > -999 else 0}-{hi if hi < 999 else '+'}", trades=len(x),
                         win=f"{(x.pts > 0).mean():.0%}", stopped=f"{(x.why == 'stop').mean():.0%}",
                         avg_pts=round(x.pts.mean(), 1), total_pts=round(x.pts.sum())))
    print(pd.DataFrame(rows).to_string(index=False))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--yahoo", action="store_true")
    args = ap.parse_args()
    if args.yahoo:
        d = ft.normalize(rx.yahoo_recent())
        t = rx.simulate(d, **LIVE)
        table(t.dropna(subset=["ext"]), "last 60 days")
        return
    d = ft.normalize(pd.read_csv(rx.MULTI_CACHE))
    y = rx.yahoo_recent()
    if y is not None:
        y = ft.normalize(y)
        d = pd.concat([d, y[y.ts > d.ts.max()]], ignore_index=True)
    parts = []
    for yr in sorted(set(d.ts.dt.year)):
        part = d[(d.ts >= pd.Timestamp(yr, 1, 1) - pd.Timedelta(days=40)) & (d.ts < pd.Timestamp(yr + 1, 1, 1))].copy()
        in_year = part[part.ts.dt.year == yr]
        if in_year.ts.dt.date.nunique() < 40:
            continue
        part[["open", "high", "low", "close"]] *= 25000 / in_year.close.median()     # same rescale as --multiyear
        t = rx.simulate(part, **LIVE)
        t = t[pd.to_datetime(t.day).dt.year == yr].copy()
        t["year"] = yr
        parts.append(t)
    t = pd.concat(parts, ignore_index=True).dropna(subset=["ext"])
    table(t, "ALL YEARS (rescaled to Nifty 25,000)")
    for y, g in t.groupby("year"):
        table(g, str(y))


if __name__ == "__main__":
    main()
