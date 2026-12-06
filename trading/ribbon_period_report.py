"""Live intraday Nifty ribbon rule: how it did over the last N months and over the year to date.

Exactly the live intraday setup: 10-min candles, EMA9/21/50 stack, RSI 60/40, MACD histogram, trending/quiet
switch, max 2 trades a day, no repeat in a direction after a stop-loss, 60-pt stop, exit 20 pts through EMA21,
trailing stop 150/80, flat by 15:10. Every signal is assumed to be traded (your real log differs where a login,
funds or a hand-closed trade got in the way). Prices are the REAL Nifty points, not rescaled.

Results per 1 lot of 65:
  points       Nifty points per trade, after 2 pts of futures cost (that is what a Nifty future would have made)
  Rs (future)  points x 65
  Rs (ATM opt) rough estimate for buying the ATM option instead: 0.55 x the Nifty move - 3 option points of costs
               per trade (your real fills moved 0.53-0.66 option points per Nifty point). Rough, not a fill.

Data: the 5-year file from `ribbon_exit_test.py --multiyear` plus the latest days from Yahoo, or --yahoo (last 60
days only, so only the last-two-months part can be answered).
Usage on the VPS:  ~/venv/bin/python ribbon_period_report.py
"""
from __future__ import annotations

import argparse

import pandas as pd

import ribbon_exit_test as rx
import ribbon_filter_test as ft

LOT, DELTA, OPT_COST = 65, 0.55, 3.0
LIVE = dict(exit_mode="touch", touch_buf=20, trail=(150, 80))


def block(t: pd.DataFrame, title: str, show_trades: bool = False) -> None:
    print(f"\n=== {title} ===")
    if t.empty:
        print("no trades")
        return
    t = t.copy()
    t["opt"] = DELTA * (t.pts + rx.COST) - OPT_COST
    eq = t.pts.cumsum()
    print(f"{len(t)} trades, {int((t.pts > 0).sum())} winners ({(t.pts > 0).mean():.0%}), "
          f"best {t.pts.max():+.0f}, worst {t.pts.min():+.0f}, longest dip {(eq.cummax() - eq).max():.0f} pts")
    print(f"  NIFTY POINTS per lot : {t.pts.sum():+,.0f}   (= Rs {t.pts.sum() * LOT:+,.0f} on a Nifty future)")
    print(f"  ATM-option estimate  : {t.opt.sum():+,.0f} option points = Rs {t.opt.sum() * LOT:+,.0f} per lot (rough)")
    t["month"] = pd.to_datetime(t.day).dt.strftime("%Y-%m")
    m = t.groupby("month").agg(trades=("pts", "size"), win=("pts", lambda x: f"{(x > 0).mean():.0%}"),
                               points=("pts", "sum"), Rs_future=("pts", lambda x: x.sum() * LOT),
                               Rs_option_est=("opt", lambda x: x.sum() * LOT)).round(0)
    print(m.to_string())
    if show_trades:
        x = t[["day", "side", "pts", "why"]].copy()
        x["side"] = x.side.map({1: "BUY", -1: "SELL"})
        x["pts"] = x.pts.round(0)
        x["why"] = x.why.map({"stop": "60-pt stop", "touch": "20 thru EMA21", "trail": "trailing stop", "15:10": "15:10 close"}).fillna(x.why)
        print("\n" + x.to_string(index=False))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--yahoo", action="store_true", help="last 60 days only, no files")
    ap.add_argument("--months", type=int, default=2, help="length of the 'recent' window (default 2)")
    args = ap.parse_args()
    if args.yahoo:
        d = ft.normalize(rx.yahoo_recent())
    else:
        d = ft.normalize(pd.read_csv(rx.MULTI_CACHE if rx.MULTI_CACHE.exists() else ft.CACHE))
        y = rx.yahoo_recent()
        if y is not None:
            y = ft.normalize(y)
            d = pd.concat([d, y[y.ts > d.ts.max()]], ignore_index=True)
        d = d[d.ts >= pd.Timestamp(d.ts.max().year - 1, 10, 1)].reset_index(drop=True)      # warm-up + the year
    last = d.ts.max()
    t = rx.simulate(d, **LIVE)
    t["day"] = pd.to_datetime(t.day)
    print(f"Data to {last:%a %d %b %Y %H:%M}. Live ribbon rule, every signal traded, 1 lot = {LOT}.")
    start = (last - pd.DateOffset(months=args.months)).normalize()
    block(t[t.day >= start], f"LAST {args.months} MONTHS ({start:%d %b} - {last:%d %b %Y})", show_trades=True)
    ytd = pd.Timestamp(last.year, 1, 1)
    if d.ts.min() <= ytd:
        block(t[t.day >= ytd], f"YEAR TO DATE ({ytd:%d %b} - {last:%d %b %Y})")
    else:
        print(f"\nYear to date needs data from {ytd:%d %b}; this run starts {d.ts.min():%d %b} "
              f"(Yahoo gives only 60 days of 5-minute data). Run it on the VPS for the full year.")


if __name__ == "__main__":
    main()
