"""Weekly Nifty iron condor: does the stop-loss help? The live rule against other stops and no stop, 5 years.

Structure (as live): sell the CE and PE 200 pts out, buy 400 pts out, 5 lots (325 qty), entered at 09:30
two trading days before the weekly expiry (Friday for a Tuesday expiry), closed at 15:15 on expiry day.
Each calendar year is rescaled so its median close is 25,000 (the 200/400-pt distances mean the same % move).

Stops compared (all checked on every 5-minute candle; a gap through the level fills at the candle's open,
otherwise at the stop level):
  none            hold to expiry (the wings cap the loss at width - credit, about Rs 35k)
  Rs 15k/20k/25k/30k   exit when the condor's loss reaches the tighter of that or 1 x the credit (25k = live)
  short-strike touch   exit when Nifty touches a short strike

PRICES ARE A MODEL: Black-Scholes on the real Nifty path with India VIX (previous close) as implied vol, a skew
term, and an IV multiplier calibrated so the modelled credits match the four real credits you got in October.
Costs: the project's Zerodha charge model for entry and, if stopped out, exit. Treat rupees as estimates
(+/- a few thousand a week); the comparison between stops is what matters.

Data: the 5-year file from `ribbon_exit_test.py --multiyear` + latest days from Yahoo; --yahoo = 60-day check.
Usage on the VPS:  ~/venv/bin/python condor_stop_test.py [--slip 1] [--ivbump 3]
"""
from __future__ import annotations

import argparse
from bisect import bisect_left
from datetime import date, timedelta

import pandas as pd

import ribbon_exit_test as rx
import ribbon_filter_test as ft
import supertrend_spread_backtest as st
from nifty_iron_condor_backtest import leg_charges

QTY, SHORT, LONG, SKEW = 325, 200, 400, 0.004
REAL = [("2026-10-01 09:45", "2026-10-06", 22392), ("2026-10-09 09:35", "2026-10-13", 22578),
        ("2026-10-16 09:30", "2026-10-19", 19029), ("2026-10-23 09:30", "2026-10-27", 28164)]
VARIANTS = [("no stop (hold to expiry)", ("none", 0)), ("stop Rs 15k", ("amt", 15000)), ("stop Rs 20k", ("amt", 20000)),
            ("stop Rs 25k (LIVE)", ("amt", 25000)), ("stop Rs 30k", ("amt", 30000)), ("short-strike touch", ("touch", 0))]


class Vix:
    def __init__(self, s: pd.Series):
        s = s.sort_index()
        self.d, self.v = list(s.index), list(s.values)

    def prev(self, day: date) -> float:
        i = bisect_left(self.d, day) - 1
        return float(self.v[max(i, 0)])


class Condor:
    def __init__(self, s0: float, end: pd.Timestamp, vix: Vix, mult: float):
        r = lambda x: round(x / 50) * 50
        self.kc, self.kp, self.lc, self.lp = r(s0 + SHORT), r(s0 - SHORT), r(s0 + LONG), r(s0 - LONG)
        self.end, self.vix, self.mult = end, vix, mult

    def legs(self, s: float, ts: pd.Timestamp, bump: float = 0.0) -> dict:
        t = max((self.end - ts).total_seconds(), 0) / (365 * 86400)
        base = self.vix.prev(ts.date()) / 100 * self.mult + bump / 100
        iv = lambda k: max(base + SKEW * (1 - k / s) * 100, 0.05)
        return dict(sc=st.bs(s, self.kc, t, iv(self.kc), True), sp=st.bs(s, self.kp, t, iv(self.kp), False),
                    bc=st.bs(s, self.lc, t, iv(self.lc), True), bp=st.bs(s, self.lp, t, iv(self.lp), False))

    @staticmethod
    def net(L: dict) -> float:
        return L["sc"] + L["sp"] - L["bc"] - L["bp"]


def charges(L: dict, closing: bool) -> float:
    return sum(leg_charges(L[k], QTY, (not k.startswith("b")) if closing else k.startswith("b")) for k in L)


def calibrate(d: pd.DataFrame, vix: Vix) -> float | None:
    """IV multiplier at which the modelled credits match the real October credits."""
    pts = []
    for entry, expiry, real in REAL:
        x = d[d.ts >= pd.Timestamp(entry)]
        if x.empty or x.ts.iloc[0].date() != pd.Timestamp(entry).date():
            return None
        pts.append((x.open.iloc[0], pd.Timestamp(entry).replace(hour=x.ts.iloc[0].hour, minute=x.ts.iloc[0].minute),
                    pd.Timestamp(expiry) + pd.Timedelta(hours=15, minutes=30), real))
    best = None
    for m in [i / 100 for i in range(60, 111)]:
        err = 0.0
        for s0, ts, end, real in pts:
            c = Condor(s0, end, vix, m)
            err += (Condor.net(c.legs(s0, ts)) * QTY / real - 1) ** 2
        if best is None or err < best[0]:
            best = (err, m)
    return best[1]


def expiries(tdays: list[date]) -> list[date]:
    """Weekly expiry days: Tuesday from Sep 2025, Thursday before; the previous trading day if a holiday."""
    ts = sorted(tdays)
    out, seen = [], set()
    for d0 in ts:
        monday = d0 - timedelta(days=d0.weekday())
        if monday in seen:
            continue
        seen.add(monday)
        wd = 1 if monday >= date(2025, 8, 25) else 3
        e = monday + timedelta(days=wd)
        while e not in set(ts) and e > monday:
            e -= timedelta(days=1)
        if e in set(ts):
            out.append(e)
    return sorted(set(out))


def week_results(bars: pd.DataFrame, cd: Condor, entry_ts: pd.Timestamp, slip: float = 0.0, bump: float = 0.0) -> dict:
    """P&L (Rs, before entry charges) of each stop variant for one week.
    slip: bid-ask slippage in option points per leg when the 4 legs are CLOSED (every variant; entry slippage is
    already inside the credits the model is calibrated to, which are your real fills).
    bump: implied-vol points added to every MARK after entry (real IV jumps when the market moves toward a strike);
    it only matters to variants that exit early -- hold-to-expiry ends at intrinsic value whatever the IV."""
    s0 = bars.open.iloc[0]
    L0 = cd.legs(s0, entry_ts)
    credit = Condor.net(L0)
    pnl = lambda s, ts: (credit - Condor.net(cd.legs(s, ts, bump))) * QTY
    res = {"credit": credit * QTY, "entry_ch": charges(L0, False)}
    for name, (kind, amt) in VARIANTS:
        stop = -min(credit * QTY, amt) if kind == "amt" else None
        out, ch = None, 0.0
        for r in bars.itertuples():
            if kind == "amt":
                mo = pnl(r.open, r.ts)
                worst = min(pnl(r.high, r.ts), pnl(r.low, r.ts))
                if mo <= stop:
                    out = mo
                elif worst <= stop:
                    out = stop
            elif kind == "touch":
                if r.open >= cd.kc or r.open <= cd.kp:
                    out = pnl(r.open, r.ts)
                elif r.high >= cd.kc or r.low <= cd.kp:
                    out = min(pnl(cd.kc if r.high >= cd.kc else r.open, r.ts), pnl(cd.kp if r.low <= cd.kp else r.open, r.ts))
            if out is not None:
                ch = charges(cd.legs(r.close, r.ts, bump), True) + slip * 4 * QTY
                break
        stopped = out is not None
        if not stopped:
            last = bars.iloc[-1]
            out = pnl(last.close, last.ts)
            ch = slip * 4 * QTY
        res[name] = (out - res["entry_ch"] - ch, stopped)
    return res


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--yahoo", action="store_true", help="quick check: last 60 days from Yahoo, no files")
    ap.add_argument("--slip", type=float, default=0.0,
                    help="stress: bid-ask slippage when closing, option points per leg (try 1)")
    ap.add_argument("--ivbump", type=float, default=0.0,
                    help="stress: implied-vol points added to every mark after entry (try 2-4)")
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
    vix = Vix(pd.Series(v.c.values, index=v.date.values))
    m = calibrate(d, vix)
    print(f"{d.ts.dt.date.min()} .. {d.ts.dt.date.max()}.", end=" ")
    if m is None:
        m = 0.88
        print(f"October 2026 data not present: using the default IV multiplier {m}.")
    else:
        print(f"IV multiplier calibrated to your 4 real October credits: {m:.2f} x VIX.")
    if args.slip or args.ivbump:
        print(f"STRESS: slippage {args.slip:g} pts per leg when closing (4 legs), "
              f"+{args.ivbump:g} vol points on every mark after entry.")
    rows = []
    for yr in sorted(set(d.ts.dt.year)):
        part = d[(d.ts >= pd.Timestamp(yr, 1, 1) - pd.Timedelta(days=15)) & (d.ts < pd.Timestamp(yr + 1, 1, 1))].copy()
        inyr = part[part.ts.dt.year == yr]
        if inyr.ts.dt.date.nunique() < 40:
            continue
        part[["open", "high", "low", "close"]] *= 25000 / inyr.close.median()
        tdays = sorted(set(part.ts.dt.date))
        for e in expiries(tdays):
            if e.year != yr:
                continue
            monday = e - timedelta(days=e.weekday())
            before = [x for x in tdays if x < monday]
            if not before:
                continue
            ed = before[-1]                              # live rule: the last trading day of the previous week
            ent = part[(part.ts.dt.date == ed) & (part.ts.dt.strftime("%H:%M") == "09:30")]
            if ent.empty:
                continue
            bars = part[(part.ts >= ent.ts.iloc[0]) & (part.ts.dt.date <= e)
                        & ~((part.ts.dt.date == e) & (part.ts.dt.strftime("%H:%M") >= "15:15"))]
            if len(bars) < 100 or (bars.ts.dt.date == e).sum() < 60:
                continue
            cd = Condor(bars.open.iloc[0], pd.Timestamp(e) + pd.Timedelta(hours=15, minutes=30), vix, m)
            r = week_results(bars, cd, bars.ts.iloc[0], args.slip, args.ivbump)
            r.update(week=str(ed), yr=yr, era="Tuesday" if monday >= date(2025, 8, 25) else "Thursday")
            rows.append(r)
        print(f"  {yr}: {sum(1 for r in rows if r['yr'] == yr)} weeks", flush=True)
    pd.set_option("display.width", 250)

    def report(rs: list, title: str) -> None:
        n = len(rs)
        if n == 0:
            return
        out, base = [], {nm: [r[nm][0] for r in rs] for nm, _ in VARIANTS}
        for nm, _ in VARIANTS:
            pnl = pd.Series(base[nm])
            eq = pnl.cumsum()
            yrs = pnl.groupby([r["yr"] for r in rs]).sum()
            out.append({"stop": nm, "weeks": n, "total_Rs": round(pnl.sum()), "avg/week": round(pnl.mean()),
                        "win%": f"{(pnl > 0).mean():.0%}", "worst_wk": round(pnl.min()), "best_wk": round(pnl.max()),
                        "max_dd": round((eq.cummax() - eq).max()), "stopped_wks": int(sum(r[nm][1] for r in rs)),
                        "losing_yrs": f"{int((yrs < 0).sum())}/{len(yrs)}"})
        print(f"\n=== {title}: {n} weeks, 5 lots (Rs after charges; model prices) ===")
        print(pd.DataFrame(out).to_string(index=False))
        yr = pd.DataFrame({nm: pd.Series(base[nm]).groupby([r["yr"] for r in rs]).sum().round() for nm, _ in VARIANTS})
        print("Per calendar year (Rs):\n" + yr.to_string())
        live, none = "stop Rs 25k (LIVE)", "no stop (hold to expiry)"
        hurt = [(r["week"], r[none][0] - r[live][0]) for r in rs if r[live][1] and r[none][0] > r[live][0]]
        saved = [(r["week"], r[live][0] - r[none][0]) for r in rs if r[live][1] and r[none][0] <= r[live][0]]
        print(f"The live Rs 25k stop fired in {len(hurt) + len(saved)} of {n} weeks: SAVED Rs {sum(x for _, x in saved):,.0f} in "
              f"{len(saved)} weeks and COST Rs {sum(x for _, x in hurt):,.0f} in {len(hurt)} weeks versus holding to expiry.")
        print("  stop hurt most:", ", ".join(f"{w} Rs {x:,.0f}" for w, x in sorted(hurt, key=lambda z: -z[1])[:4]),
              "| stop saved most:", ", ".join(f"{w} Rs {x:,.0f}" for w, x in sorted(saved, key=lambda z: -z[1])[:4]))

    report([r for r in rows if r["era"] == "Tuesday"], "TUESDAY-EXPIRY era (the live structure, since Sep 2025)")
    report([r for r in rows if r["era"] == "Thursday"], "THURSDAY-EXPIRY era (older years; entered the Friday before, 6 days to expiry)")
    report(rows, "ALL WEEKS")
    cr = pd.Series([r["credit"] for r in rows])
    print(f"\nAverage credit Rs {cr.mean():,.0f}; the loss cap per week (wings) is about Rs {200 * QTY - cr.mean():,.0f}.")


if __name__ == "__main__":
    main()
