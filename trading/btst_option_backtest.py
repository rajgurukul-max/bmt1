"""BTST Nifty option buying -- backtest of the rule described by the user.

RULE
  09:25   look at the nearest weekly expiry that is still alive tomorrow. On the CALL side and on the PUT side pick the
          strike whose premium is closest to 62.5 (the "62-63" zone; strikes are 50 apart so it is approximate).
  09:25+  wait. The first of those two options whose premium reaches 90 is bought (one lot, filled at 90).
          Only one trade a day; entries until 15:15 (variants below).
  stop    45 (premium points: 90 -> 45 is a 45-point loss), checked on every 5-minute candle; a gap straight through
          it fills at the open.
  hold    overnight; sell at 09:20 the next trading day (a stop-out before that exits earlier).
  BTST    = buy today, sell tomorrow.

NO REAL OPTION PRICES exist in the data here, so every premium is a MODEL: Black-Scholes on the real 5-minute Nifty
path, with
  * implied vol = India VIX x 1.02, the VIX moving linearly across each day between its previous and its own close,
    and a skew (+0.6 vol points per 1% the strike is below spot);
  * plain calendar time to expiry (weekends count in full);
  * both settings were FITTED TO 16 REAL OPTION PRICES from your account (the 16 and 23 Oct condor legs and the live
    and paper ribbon fills in Oct-Nov). Calendar time with IV ~ VIX fits best; an earlier guess (IV = 0.89 x VIX with
    shortened weekends) underpriced the real options by about half. The fit is still only +/-19% per price (the real
    skew flips sign from day to day), which is the error to keep in mind for every number below;
  * costs: 1 point of slippage on each fill and the project's Zerodha charge model.
Each year's Nifty is rescaled so its median close is 25,000, so premium levels (62 / 90 / 45) mean the same thing
in every year. Results are in option points; 1 lot = 65, so Rs = points x 65.

WHAT THE MODEL CANNOT SEE: intraday IV spikes and crushes, real bid-ask spreads at 09:20, and the true price you
would get on a fast move. Treat the rupee figures as estimates and the COMPARISONS between variants as the result.

Data: the 5-year file from `ribbon_exit_test.py --multiyear` + latest days from Yahoo; --yahoo = 60-day quick check.
Usage on the VPS:  ~/venv/bin/python btst_option_backtest.py
"""
from __future__ import annotations

import argparse
import bisect
import math
from datetime import date, timedelta

import pandas as pd

import ribbon_exit_test as rx
import ribbon_filter_test as ft
import supertrend_spread_backtest as st
from nifty_iron_condor_backtest import leg_charges

LOT = 65
IV_MULT, SKEW, WEEKEND_W = 1.02, 0.006, 1.0     # fitted to 16 real fills, see the docstring
OPEN_MIN, CLOSE_MIN = 9 * 60 + 15, 15 * 60 + 30
MIN5 = pd.Timedelta(minutes=5)
# Real option prices from the live account (timestamp, Nifty, strike, call?, expiry, premium, what it was); the paper
# fills had a 2% buffer, so their LTP is taken as fill / 1.02.
REAL = [("2026-10-16 09:30", 22953.2, 23150, True, "2026-10-19", 35.85, "condor 16 Oct sold CE"),
        ("2026-10-16 09:30", 22953.2, 22750, False, "2026-10-19", 55.55, "condor 16 Oct sold PE"),
        ("2026-10-16 09:30", 22953.2, 23350, True, "2026-10-19", 10.40, "condor 16 Oct wing CE"),
        ("2026-10-16 09:30", 22953.2, 22550, False, "2026-10-19", 22.45, "condor 16 Oct wing PE"),
        ("2026-10-23 09:30", 22730.0, 22950, True, "2026-10-27", 82.35, "condor 23 Oct sold CE"),
        ("2026-10-23 09:30", 22730.0, 22550, False, "2026-10-27", 71.06, "condor 23 Oct sold PE"),
        ("2026-10-23 09:30", 22730.0, 23150, True, "2026-10-27", 34.45, "condor 23 Oct wing CE"),
        ("2026-10-23 09:30", 22730.0, 22350, False, "2026-10-27", 32.30, "condor 23 Oct wing PE"),
        ("2026-11-12 09:45", 25350.0, 25350, True, "2026-11-17", 214.0, "12 Nov ATM CE, 5 days"),
        ("2026-11-16 09:55", 25327.0, 25350, True, "2026-11-17", 99.78, "16 Nov CE, 1 day"),
        ("2026-10-28 09:45", 22606.0, 22600, False, "2026-11-03", 197.31, "28 Oct ATM PE, 6 days"),
        ("2026-10-30 11:25", 23020.0, 23000, True, "2026-11-03", 129.25, "30 Oct CE, 4 days (Fri)"),
        ("2026-11-02 09:45", 23304.0, 23300, True, "2026-11-03", 107.08, "2 Nov ATM CE, 1 day"),
        ("2026-11-04 13:35", 23886.0, 23900, True, "2026-11-09", 168.75, "4 Nov CE, 5 days (weekend)"),
        ("2026-11-13 11:15", 25189.0, 25150, False, "2026-11-24", 228.8, "13 Nov PE, 11 days"),
        ("2026-11-16 09:55", 25327.0, 25350, True, "2026-11-24", 218.2, "16 Nov CE, 8 days")]
BASE = dict(start=62.5, trigger=90.0, stop=45.0, window="15:15", overnight=True, exit="09:20", expiry=1,
            skip_dte=0, slip=1.0, charges=True)


class Clock:
    """Market time: weekdays 1, weekend days WEEKEND_W; position of a timestamp on that axis (in days)."""

    def __init__(self, first: date, last: date):
        self.cum, acc, d = {}, 0.0, first
        while d <= last:
            self.cum[d] = acc
            acc += WEEKEND_W if d.weekday() >= 5 else 1.0
            d += timedelta(days=1)

    def pos(self, ts: pd.Timestamp) -> float:
        d = ts.date()
        w = WEEKEND_W if d.weekday() >= 5 else 1.0
        return self.cum[d] + w * (ts.hour * 3600 + ts.minute * 60 + ts.second) / 86400


class Vix:
    def __init__(self, s: pd.Series):
        self.v = {k: float(x) for k, x in s.items()}
        self.d = sorted(self.v)

    def level(self, ts: pd.Timestamp) -> float:
        day = ts.date()
        i = bisect.bisect_left(self.d, day)
        vprev = self.v[self.d[max(i - 1, 0)]]
        vday = self.v.get(day, vprev)
        m = ts.hour * 60 + ts.minute
        f = min(max((m - OPEN_MIN) / (CLOSE_MIN - OPEN_MIN), 0.0), 1.0)
        return vprev + (vday - vprev) * f


def prem(S: float, K: float, ts: pd.Timestamp, end: pd.Timestamp, call: bool, ck: Clock, vx: Vix) -> float:
    t = (ck.pos(end) - ck.pos(ts)) / 365
    iv = max(vx.level(ts) / 100 * IV_MULT + SKEW * (1 - K / S) * 100, 0.05)
    return st.bs(S, K, t, iv, call)


def next_expiry(day: date, tset: set, last: date) -> date:
    """Weekly Nifty expiry strictly after `day`: Thursday until 28 Aug 2025, Tuesday from 2 Sep 2025; a holiday moves
    it to the previous trading day (only checkable inside the data range)."""
    cursor = day
    while True:
        e = cursor + timedelta(days=1)
        while e.weekday() != 3:
            e += timedelta(days=1)
        if e > date(2025, 8, 28):
            e = cursor + timedelta(days=1)
            while e.weekday() != 1:
                e += timedelta(days=1)
            e = max(e, date(2025, 9, 2))
        raw = e
        while e <= last and e not in tset and e > cursor:
            e -= timedelta(days=1)
        if e > day:
            return e
        cursor = raw


def trade_for_day(day: date, E: date, cs: list, ns: list, cfg: dict, ck: Clock, vx: Vix) -> dict | None:
    end = pd.Timestamp(E) + pd.Timedelta(hours=15, minutes=30)
    sel = next((x for x in cs if x[0].strftime("%H:%M") == "09:20"), None)
    if sel is None or not ns:
        return None
    S0, t0 = sel[4], sel[0] + MIN5
    strikes = {}
    for call in (True, False):
        best = None
        for j in range(80):
            K = math.ceil(S0 / 50) * 50 + 50 * j if call else math.floor(S0 / 50) * 50 - 50 * j
            p = prem(S0, K, t0, end, call, ck, vx)
            if best is None or abs(p - cfg["start"]) < abs(best[1] - cfg["start"]):
                best = (K, p)
            if p < cfg["start"] - 25:
                break
        strikes[call] = best
    stop, slip = cfg["stop"], cfg["slip"]

    def finish(pos: dict, exit_p: float, why: str, exit_ts: pd.Timestamp, eod: float | None) -> dict:
        ent, ext = cfg["trigger"] + slip, max(exit_p - slip, 0.05)
        ch = (leg_charges(ent, LOT, True) + leg_charges(ext, LOT, False)) / LOT if cfg["charges"] else 0.0
        return dict(day=day, side="CALL" if pos["call"] else "PUT", K=pos["K"], expiry=E, dte=(E - day).days,
                    sel_prem=round(pos["sel_p"], 1), entry_ts=pos["entry_ts"], exit_ts=exit_ts, entry=ent, exit=ext,
                    eod=None if eod is None else eod, why=why, pts=ext - ent - ch)

    pos = None
    for x in cs:
        ts, o, h, l, cl = x
        hhmm = ts.strftime("%H:%M")
        if hhmm < "09:25":
            continue
        te = ts + MIN5
        if pos is None:
            if hhmm >= cfg["window"]:
                break
            hit = []
            for call in (True, False):
                K, p0 = strikes[call]
                if abs(p0 - cfg["start"]) > 25:
                    continue
                if prem(h if call else l, K, te, end, call, ck, vx) >= cfg["trigger"]:
                    hit.append(call)
            if hit:
                call = hit[0] if len(hit) == 1 else (cl >= o)
                pos = dict(call=call, K=strikes[call][0], entry_ts=te, sel_p=strikes[call][1])
            continue
        K, call = pos["K"], pos["call"]
        if stop is not None and prem(l if call else h, K, te, end, call, ck, vx) <= stop:
            return finish(pos, stop, "stop the same day", te, None)
        if not cfg["overnight"] and te.strftime("%H:%M") >= "15:15":
            return finish(pos, prem(cl, K, te, end, call, ck, vx), "sold 15:15 the same day (not BTST)", te, None)
    if pos is None:
        return None
    K, call = pos["K"], pos["call"]
    eod = prem(cs[-1][4], K, cs[-1][0] + MIN5, end, call, ck, vx)
    for j, x in enumerate(ns):
        ts, o, h, l, cl = x
        te = ts + MIN5
        if j == 0 and stop is not None:
            p_open = prem(o, K, ts, end, call, ck, vx)
            if p_open <= stop:
                return finish(pos, p_open, "gap through the stop at the open", ts, eod)
        if stop is not None and prem(l if call else h, K, te, end, call, ck, vx) <= stop:
            return finish(pos, stop, "stop the next morning", te, eod)
        if te.strftime("%H:%M") >= cfg["exit"]:
            return finish(pos, prem(cl, K, te, end, call, ck, vx), f"sold {cfg['exit']} next day", te, eod)
    return None


def stats(t: pd.DataFrame) -> dict:
    if t.empty:
        return dict(trades=0)
    eq = t.pts.cumsum()
    loss = -t.pts[t.pts < 0].sum()
    yrs = t.pts.groupby(pd.to_datetime(t.day).dt.year).sum()
    return dict(trades=len(t), win=f"{(t.pts > 0).mean():.0%}", avg_pts=round(t.pts.mean(), 1), total_pts=round(t.pts.sum()),
                total_Rs=round(t.pts.sum() * LOT), PF=round(t.pts[t.pts > 0].sum() / loss, 2) if loss else 99.0,
                max_dd_pts=round((eq.cummax() - eq).max()), worst=round(t.pts.min()), best=round(t.pts.max()),
                losing_yrs=f"{int((yrs < 0).sum())}/{len(yrs)}")


def check_model(vx: Vix) -> None:
    ck = Clock(date(2026, 9, 1), date(2026, 12, 31))
    errs = []
    print(f"Model (IV = {IV_MULT} x VIX, skew {SKEW}, calendar time) against {len(REAL)} real option prices:")
    for ts, S, K, call, ex, real, lab in REAL:
        m = prem(S, K, pd.Timestamp(ts), pd.Timestamp(ex) + pd.Timedelta(hours=15, minutes=30), call, ck, vx)
        errs.append(math.log(m / real))
        print(f"  {lab:28s} real {real:7.2f}   model {m:7.2f}   {m / real * 100 - 100:+4.0f}%")
    print(f"Typical error {100 * math.sqrt(sum(e * e for e in errs) / len(errs)):.0f}% of the premium, "
          f"average bias {100 * sum(errs) / len(errs):+.0f}%.")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--yahoo", action="store_true", help="quick check: last 60 days from Yahoo, no files")
    ap.add_argument("--check-model", action="store_true", help="only print the model-vs-real-prices table")
    args = ap.parse_args()
    if args.yahoo:
        d = ft.normalize(rx.yahoo_recent())
    else:
        d = ft.normalize(pd.read_csv(rx.MULTI_CACHE if rx.MULTI_CACHE.exists() else ft.CACHE))
        y = rx.yahoo_recent()
        if y is not None:
            y = ft.normalize(y)
            d = pd.concat([d, y[y.ts > d.ts.max()]], ignore_index=True)
    v = st.yahoo_daily("%5EINDIAVIX", "indiavix")
    vx = Vix(pd.Series(v.c.values, index=v.date.values))
    check_model(vx)
    if args.check_model:
        return
    d["day"] = d.ts.dt.date
    tdays = sorted(set(d.day))
    tset, last = set(tdays), tdays[-1]
    scale = {yr: 25000 / g.close.median() for yr, g in d.groupby(d.ts.dt.year)}
    groups = {k: g for k, g in d.groupby("day")}
    ck = Clock(tdays[0] - timedelta(days=10), last + timedelta(days=60))
    cache: dict = {}

    def candles(day: date, yr: int) -> list:
        if (day, yr) not in cache:
            f = scale[yr]
            cache[(day, yr)] = [(r.ts, r.open * f, r.high * f, r.low * f, r.close * f) for r in groups[day].itertuples()]
        return cache[(day, yr)]

    def run(over: dict) -> pd.DataFrame:
        cfg = {**BASE, **over}
        out = []
        for i, day in enumerate(tdays[:-1]):
            yr = day.year
            E = next_expiry(day, tset, last)
            for _ in range(cfg["expiry"] - 1):
                E = next_expiry(E, tset, last)
            if (E - day).days <= cfg["skip_dte"]:
                continue
            tr = trade_for_day(day, E, candles(day, yr), candles(tdays[i + 1], yr), cfg, ck, vx)
            if tr:
                out.append(tr)
        return pd.DataFrame(out)

    days = len(tdays) - 1
    print(f"{tdays[0]} .. {last}: {days} trading days. Model option prices, today-sized Nifty (~25,000), 1 lot = {LOT}.")
    variants = [("BASE: your rule (trigger 90, stop 45, sell 9:20 next day)", {}),
                ("trigger 80", dict(trigger=80.0)), ("trigger 100", dict(trigger=100.0)),
                ("stop 35", dict(stop=35.0)), ("stop 55", dict(stop=55.0)), ("no stop", dict(stop=None)),
                ("entries only until 11:00", dict(window="11:00")), ("entries only until 13:00", dict(window="13:00")),
                ("skip the day before expiry (expiry <= 1 day away)", dict(skip_dte=1)),
                ("use the 2nd weekly expiry", dict(expiry=2)),
                ("sell at 9:30 next day", dict(exit="09:30")), ("sell at 10:00 next day", dict(exit="10:00")),
                ("NOT BTST: sell 15:15 the same day", dict(overnight=False)),
                ("start premium 50 instead of 62.5", dict(start=50.0)), ("start premium 80", dict(start=80.0)),
                ("BASE with no slippage and no charges", dict(slip=0.0, charges=False))]
    rows, res = [], {}
    for name, over in variants:
        t = run(over)
        res[name] = t
        rows.append({"variant": name, **stats(t)})
    pd.set_option("display.width", 250)
    pd.set_option("display.max_columns", 30)
    print("\n=== Variants (points per option after slippage + charges unless stated; Rs = points x 65) ===")
    print(pd.DataFrame(rows).to_string(index=False))
    t = res[variants[0][0]]
    if t.empty:
        print("\nNo trades triggered.")
        return
    t["yr"] = pd.to_datetime(t.day).dt.year
    print(f"\nBASE: a trade on {len(t)} of {days} days ({len(t) / days:.0%}); average premium picked at 09:25 "
          f"{t.sel_prem.mean():.0f}; average days to expiry {t.dte.mean():.1f}.")
    g = lambda col: t.groupby(col).agg(trades=("pts", "size"), win=("pts", lambda x: f"{(x > 0).mean():.0%}"),
                                       avg_pts=("pts", "mean"), total_pts=("pts", "sum")).round(1)
    print("\nBy year:\n" + g("yr").to_string())
    print("\nBy side:\n" + g("side").to_string())
    t["weekday"] = pd.to_datetime(t.day).dt.day_name().str[:3]
    print("\nBy weekday of entry:\n" + g("weekday").reindex(["Mon", "Tue", "Wed", "Thu", "Fri"]).to_string())
    t["dte_bucket"] = pd.cut(t.dte, [0, 1, 2, 4, 7, 14], labels=["1 day", "2 days", "3-4 days", "5-7 days", "8+ days"])
    print("\nBy days to expiry at entry:\n" + g("dte_bucket").to_string())
    t["entry_time"] = pd.cut(t.entry_ts.dt.hour * 60 + t.entry_ts.dt.minute, [0, 600, 720, 840, 1000],
                             labels=["before 10:00", "10:00-12:00", "12:00-14:00", "after 14:00"])
    print("\nBy entry time:\n" + g("entry_time").to_string())
    print("\nHow the trades ended:\n" + g("why").to_string())
    held = t[t.eod.notna()]
    print(f"\nOvernight effect on the {len(held)} trades that survived the entry day: premium at the 15:30 close vs the "
          f"entry price {(held.eod - held.entry).mean():+.1f} pts on average, then close -> next-morning exit "
          f"{(held.exit - held.eod).mean():+.1f} pts on average (gap + a night of time decay).")


if __name__ == "__main__":
    main()
