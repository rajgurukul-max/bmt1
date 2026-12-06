"""Live BUY / SELL / EXIT alerts for the Nifty 'EMA ribbon' intraday rule with
the market-type switch. Signals only, unless --live (real orders) is given.

Rule (10-minute candles, same code as ribbon_trend_backtest.py):
  BUY   close > EMA9 > EMA21 > EMA50, RSI(14) > 60, MACD histogram > 0 and rising
  SELL  close < EMA9 < EMA21 < EMA50, RSI(14) < 40, MACD histogram < 0 and falling
  STOP  60 Nifty points from the signal price
  EXIT  price trades 20 pts back through EMA21 (EMA21 of the last finished
        10-min candle; checked every poll, no waiting for the candle close), the
        stop is touched, or 15:10. 1-year test: +2,955 pts vs +2,559 for the old
        "candle closes through EMA21" exit, better in both halves of the year.
  TRAIL once the trade is +150 pts, exit on an 80-pt pullback from its best
        price (1-year test: +3,007 vs +2,862 pts, better in both halves).
  Entries 09:35-14:30, at most 2 signals a day. After a stop-loss, no more
  signals in that same direction for the rest of the day (1-year test: total
  +2,237 -> +2,457 pts, max drawdown 442 -> 380, better in both halves).
Market-type switch, decided at the open from the previous 5 days:
  TRENDING (4+ of them had a first hour >= 120 pts) -> signals from 09:35
  QUIET    -> signals only after 10:15, and only if TODAY's first hour >= 120 pts
Backtest (Sep 2025 - Oct 2026): ~104 signals, about +22 points per signal on
average after costs; a 50-80 point stop all gave similar results.

Trading (each signal): BUY -> buy ATM CE, SELL -> buy ATM PE, --lots lots
(default 5), MIS product (Zerodha squares MIS off itself ~15:20 as a backstop);
the option is sold on the signal's EXIT (stop / EMA21 / 15:10). Without --live
the same trades are PAPER-traded at real option prices (no orders). Expiry =
the nearest weekly after today (never an expiry-day option); if that strike is
a leg of the open Nifty condor, one strike ITM is used instead so the two never
share a symbol. A file RIBBON_KILL_SWITCH stops new trades (exits still run).

Profit protection (intraday setup): once a trade is +60 pts the stop moves up to the entry price, and from
+150 pts a trailing stop follows 80 pts behind the best price. 5-year test: +6,892 pts vs +7,456 without the
break-even step, but a 20% smaller worst dip (780 vs 972 pts) and better in the weak years.

A separate CARRY setup can run alongside (--carry-lots N, paper unless
--carry-live): the same entries, but a trade that is in profit at 15:10 is kept
overnight (NRML, options with >= 5 days to expiry) and ends on the stop / EMA21
exit / a 200-100 trailing stop; a gap through an exit level exits at the open.
1-year test in Nifty points: +4,899 vs +3,007 intraday, max drawdown 457 vs 309,
worst trade -100. Its state and trades are in logs/ribbon_carry_*.

Alerts go to the terminal/log and, if a topic is set, to your phone through the
free ntfy app (https://ntfy.sh): install ntfy, subscribe to a hard-to-guess
topic name, and pass it with --ntfy TOPIC (or NTFY_TOPIC=... in .env).

Run on the VPS each trading day (it waits for the morning token):
    12 9 * * 1-5  cd /home/ubuntu/bmt1/trading && flock -n /tmp/ribbon.lock ~/venv/bin/python nifty_ribbon_signals.py --live --lots 5 >> logs/ribbon_signals.log 2>&1
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time as time_module
from datetime import datetime, timedelta

import pandas as pd

import condor_live_core as core
import ribbon_trend_backtest as rb
from config import BASE_DIR

logger = logging.getLogger("ribbon_signals")

NIFTY_TOKEN = 256265          # NSE:NIFTY 50 index
STATE_FILE = BASE_DIR / "logs" / "ribbon_signal_state.json"
SIGNALS_CSV = BASE_DIR / "logs" / "ribbon_signals.csv"
TRADES_CSV = BASE_DIR / "logs" / "ribbon_trades.csv"
KILL_SWITCH = BASE_DIR / "RIBBON_KILL_SWITCH"
CONDOR_STATE = BASE_DIR / "nifty_condor_state.json"
EXIT_TRIES = 3
STOP_PTS = 60.0
EMA_EXIT_BUFFER = 20.0        # exit when price is this far through EMA21
TRAIL_START, TRAIL_GAP = 150.0, 80.0   # once +150 pts, exit on an 80-pt pullback from the best price
BE_AT = 60.0                           # once +60 pts, the stop moves up to the entry price (intraday setup only)
# The separate CARRY setup (--carry-lots N): same entries, but a trade that is in profit at 15:10
# is kept overnight; it ends on the stop / EMA21 / a wider trailing stop (a gap exits at the open).
CARRY_TRAIL = (200.0, 100.0)
CARRY_MIN_PTS = 0.0                    # carried overnight only if at least this many pts in profit at 15:10
CARRY_MIN_EXPIRY_DAYS = 5              # carry options need >= 5 calendar days to expiry when bought
CARRY_STATE_FILE = BASE_DIR / "logs" / "ribbon_carry_state.json"
CARRY_TRADES_CSV = BASE_DIR / "logs" / "ribbon_carry_trades.csv"
RSI_BUY, RSI_SELL = 60.0, 40.0   # 1-year test: 55/45 made 167 pts less (2,290 vs 2,457)
FIRST_HOUR_MIN = 120.0
TREND_DAYS, TREND_NEEDED = 5, 4
MAX_SIGNALS = 2
EXIT_HHMM = "15:10"
POLL_S = 20


class Alerts:
    def __init__(self, topic: str | None):
        self.topic = topic

    def send(self, kind: str, title: str, body: str) -> None:
        icon = {"BUY": "🟢🟢🟢 BUY", "SELL": "🔴🔴🔴 SELL", "EXIT": "⚪⚪⚪ EXIT", "INFO": "ℹ️  INFO",
                "ORDER": "✅ ORDER", "ERROR": "🚨🚨 ACTION NEEDED"}[kind]
        bar = "=" * 70
        logger.warning("\n%s\n%s  %s\n%s\n%s", bar, icon, title, body, bar)
        core.append_csv({"time_ist": core.now_ist().strftime("%Y-%m-%d %H:%M:%S"), "kind": kind,
                         "title": title, "body": body.replace("\n", " | ")}, SIGNALS_CSV)
        if not self.topic:
            return
        try:
            import requests
            requests.post(f"https://ntfy.sh/{self.topic}", data=body.encode("utf-8"), timeout=10, headers={
                "Title": f"{kind}: {title}".encode("utf-8"),
                "Priority": "5" if kind in ("BUY", "SELL", "EXIT", "ORDER", "ERROR") else "3",
                "Tags": {"BUY": "green_circle", "SELL": "red_circle", "EXIT": "white_circle",
                         "ORDER": "white_check_mark", "ERROR": "rotating_light"}.get(kind, "information_source"),
            })
        except Exception as exc:
            logger.warning("Phone alert failed (%s) -- the terminal/log alert above still stands.", exc)


class Prefixed:
    """Alerts with a prefix on every title, so the carry setup's messages stand apart."""

    def __init__(self, alerts, prefix: str):
        self.alerts, self.prefix = alerts, prefix

    def send(self, kind: str, title: str, body: str) -> None:
        self.alerts.send(kind, self.prefix + title, body)


class OptionTrader:
    """Buys the ATM CE (long signal) / PE (short signal) and sells it on exit.
    live=False paper-trades at real option prices (place_and_wait dry run).
    The carry setup uses product NRML (can be held overnight), options with at
    least `min_expiry_days` to expiry, and its own trades file."""

    def __init__(self, kite, alerts, lots: int, live: bool, product: str | None = None,
                 min_expiry_days: int = 1, trades_csv=None, carry: bool = False):
        self.kite, self.alerts, self.lots, self.live = kite, alerts, lots, live
        self.product = product or kite.PRODUCT_MIS
        self.min_expiry_days, self.trades_csv, self.carry = min_expiry_days, trades_csv or TRADES_CSV, carry
        self.tag = "LIVE" if live else "PAPER"
        self._chain: list[dict] | None = None
        self._chain_day = None

    def chain(self, today) -> list[dict]:
        if self._chain is None or self._chain_day != today:
            opts = [i for i in self.kite.instruments(core.EXCHANGE)
                    if i["name"] == "NIFTY" and i["segment"] == "NFO-OPT"]
            expiry = min(i["expiry"] for i in opts if (i["expiry"] - today).days >= self.min_expiry_days)
            self._chain, self._chain_day = [i for i in opts if i["expiry"] == expiry], today
        return self._chain

    def pick(self, side: int, spot: float, today) -> dict:
        typ = "CE" if side > 0 else "PE"
        ch = sorted((i for i in self.chain(today) if i["instrument_type"] == typ), key=lambda i: i["strike"])
        strikes = [i["strike"] for i in ch]
        k = core.nearest_strike(strikes, spot)
        condor = core.load_state(CONDOR_STATE) if CONDOR_STATE.exists() else None
        if condor and condor.expiry == ch[0]["expiry"].isoformat():
            taken = {l["strike"] for l in condor.legs if l["opt_type"] == typ}
            while k in taken:          # never trade a symbol the condor holds: step ITM
                k = strikes[strikes.index(k) + (-1 if typ == "CE" else 1)]
        return next(i for i in ch if i["strike"] == k)

    def enter(self, side: int, spot: float, now: datetime) -> dict | None:
        what = "BUY" if side > 0 else "SELL"
        if KILL_SWITCH.exists():
            self.alerts.send("INFO", f"{what} not traded (RIBBON_KILL_SWITCH)", "Signal only -- delete the "
                             "RIBBON_KILL_SWITCH file to trade again.")
            return None
        try:
            inst = self.pick(side, spot, now.date())
            sym, qty = inst["tradingsymbol"], int(inst["lot_size"]) * self.lots
            ltp = core.get_ltps(self.kite, [sym])[sym]
            need = ltp * qty * 1.03
            if self.live:
                try:
                    free = float(self.kite.margins("equity")["net"])
                except Exception as exc:
                    free = None
                    logger.warning("Could not read funds (%s) -- trying the order anyway.", exc)
                if free is not None and free < need:
                    self.alerts.send("ERROR", f"{what} NOT traded: not enough funds",
                                     f"{sym} x{qty} needs ~Rs {need:,.0f}, available Rs {free:,.0f}.")
                    return None
            try:
                _, px = core.place_and_wait(self.kite, sym, True, qty, not self.live, self.product)
                filled = qty
            except core.OrderNotFilled as exc:
                filled, px = exc.filled_qty, exc.avg_price
                if not filled:
                    self.alerts.send("ERROR", f"{what} order NOT filled -- no position",
                                     f"{sym} x{qty}: {exc}. Signal is still tracked; nothing to exit.")
                    return None
                self.alerts.send("ERROR", f"{what} order PART filled: {filled}/{qty}",
                                 f"{sym}: holding {filled} @ {px:.2f}; it will be sold on the exit signal.")
        except Exception as exc:
            self.alerts.send("ERROR", f"{what} order FAILED -- check Kite", f"{exc}. If an order shows in "
                             f"Kite, sell it yourself; this script is not tracking it.")
            return None
        t = {"symbol": sym, "qty": filled, "left": filled, "entry": px, "exit_value": 0.0,
             "side": side, "time": now.strftime("%H:%M"), "live": self.live, "warned": False,
             "day": now.date().isoformat(), "expiry": inst["expiry"].isoformat()}
        self.alerts.send("ORDER", f"{self.tag}: bought {filled} {sym} @ {px:.2f}",
                         f"Cost Rs {px * filled:,.0f}. It is sold automatically on the EXIT signal " +
                         ("(stop / EMA21 / trailing stop); kept overnight only if in profit at 15:10."
                          if self.carry else "(stop / EMA21 / 15:10)."))
        return t

    def held(self, symbol: str) -> int | None:
        """This setup's quantity of `symbol` in the account now, None if Kite can't say."""
        try:
            return sum(int(p["quantity"]) for p in self.kite.positions()["net"]
                       if p["tradingsymbol"] == symbol and p.get("product") == self.product)
        except Exception as exc:
            logger.warning("Could not read positions (%s) -- selling the recorded quantity.", exc)
            return None

    def exit(self, t: dict, why: str) -> bool:
        """Sell what is left; True when flat. Called again on later polls if not."""
        if t["live"] and t["left"] > 0:
            held = self.held(t["symbol"])
            if held is not None and held < t["left"]:      # you sold some/all yourself in Kite
                done = t["left"] - max(held, 0)
                t["left"], t["qty"] = max(held, 0), t["qty"] - done
                self.alerts.send("INFO", f"{done} {t['symbol']} already sold in Kite",
                                 f"Selling only the {t['left']} still held." if t["left"] else
                                 "Nothing left to sell -- that trade's P&L is in Kite, not in this log.")
                if t["qty"] == 0:
                    return True
        for _ in range(EXIT_TRIES):
            if t["left"] <= 0:
                break
            try:
                _, px = core.place_and_wait(self.kite, t["symbol"], False, t["left"], not t["live"],
                                            self.product)
                t["exit_value"] += px * t["left"]
                t["left"] = 0
            except core.OrderNotFilled as exc:
                t["exit_value"] += exc.avg_price * exc.filled_qty
                t["left"] -= exc.filled_qty
                logger.warning("Exit order not fully filled (%s) -- retrying.", exc)
            except Exception as exc:
                logger.warning("Exit order failed (%s) -- retrying.", exc)
        if t["left"] > 0:
            if not t["warned"]:
                t["warned"] = True
                self.alerts.send("ERROR", f"EXIT NOT DONE: {t['left']} {t['symbol']} still open",
                                 "Retrying every poll. If it stays open, SELL IT IN KITE NOW." +
                                 ("" if self.carry else " (MIS is squared off by Zerodha around 15:20 "
                                                        "as a last resort.)"))
            return False
        sold = t["qty"]
        exit_px = t["exit_value"] / sold
        pnl = t["exit_value"] - t["entry"] * sold
        self.alerts.send("ORDER", f"{'LIVE' if t['live'] else 'PAPER'}: sold {sold} {t['symbol']} @ {exit_px:.2f}"
                         f"  P&L Rs {pnl:+,.0f}", f"{why}. Bought @ {t['entry']:.2f} at {t['time']}"
                         f"{' on ' + t['day'] if self.carry and t.get('day') else ''}.")
        core.append_csv({"date": core.now_ist().strftime("%Y-%m-%d"), "mode": "LIVE" if t["live"] else "PAPER",
                         "symbol": t["symbol"], "qty": sold,
                         **({"entry_day": t.get("day", "")} if self.carry else {}),   # intraday file keeps its columns
                         "entry_time": t["time"],
                         "exit_time": core.now_ist().strftime("%H:%M"), "entry": round(t["entry"], 2),
                         "exit": round(exit_px, 2), "pnl_rs": round(pnl), "why": why}, self.trades_csv)
        return True


class Engine:
    """Feed it 5-minute candles + the latest price; it emits alerts. Pure logic,
    so it can be tested without Kite."""

    def __init__(self, alerts, state: dict | None = None, trader: OptionTrader | None = None,
                 carry: bool = False, trail: tuple[float, float] = (TRAIL_START, TRAIL_GAP), quiet: bool = False,
                 be_at: float | None = None):
        self.alerts = alerts
        self.be_at = be_at                      # move the stop to the entry price once this many pts in profit
        self.s = state or {}
        self.trader = trader
        self.carry = carry                      # keep a trade overnight when it is in profit at 15:10
        self.trail_start, self.trail_gap = trail
        self.quiet = quiet                      # no market-type / skipped-signal INFO alerts (the main setup sends them)

    def _today(self, day: str) -> dict:
        if self.s.get("day") != day:
            old = self.s
            self.s = {"day": day, "signals": 0, "pos": None, "last_bar": None, "announced": False,
                      "hour1_announced": False,
                      "stopped": [], "block_announced": [], "trade": None, "carry_note": False}
            if self.carry:                      # the position and its option survive the night
                self.s["pos"], self.s["trade"] = old.get("pos"), old.get("trade")
        return self.s

    def _info(self, title: str, body: str) -> None:
        if not self.quiet:
            self.alerts.send("INFO", title, body)

    def step(self, now: datetime, five_min: pd.DataFrame, ltp: float | None) -> None:
        day = now.date()
        st = self._today(day.isoformat())
        # only COMPLETED candles: a 10-min candle that started at t is done at t+10
        b = rb.bars10(five_min)
        b = b[b.ts + pd.Timedelta(minutes=10) <= pd.Timestamp(now)].reset_index(drop=True)
        f = rb.day_features(five_min, None)
        wide = (f["hour1_range"] >= FIRST_HOUR_MIN).astype(int)
        prev = wide[wide.index < day].tail(TREND_DAYS)
        trending = len(prev) == TREND_DAYS and prev.sum() >= TREND_NEEDED
        today_bars = b[b.day == day]

        if not st["announced"]:
            st["announced"] = True
            if trending:
                msg = (f"Market type: TRENDING ({int(prev.sum())}/{TREND_DAYS} recent days had a first hour >= "
                       f"{FIRST_HOUR_MIN:.0f} pts). Signals allowed from 09:35.")
            else:
                msg = (f"Market type: QUIET ({int(prev.sum())}/{TREND_DAYS} recent days had a wide first hour). "
                       f"Signals only after 10:15 and only if today's first hour >= {FIRST_HOUR_MIN:.0f} pts.")
            self._info(f"Nifty ribbon signals {day}", msg)
        h1 = f["hour1_range"].get(day) if day in f.index else None
        if not trending and not st["hour1_announced"] and now.strftime("%H:%M") >= "10:15" and h1 is not None:
            st["hour1_announced"] = True
            ok = h1 >= FIRST_HOUR_MIN
            self._info(f"First hour range {h1:.0f} pts",
                       "Today qualifies -- signals are ON for the rest of the day." if ok else
                       "Below 120 pts -- no signals today (quiet day).")

        pos = st["pos"]
        if self.trader and st.get("trade") and not pos:      # an earlier exit did not complete
            if self.trader.exit(st["trade"], "retried exit"):
                st["trade"] = None
        # stop check on every poll, using the live price
        if pos and ltp is not None:
            side = pos["side"]
            # If the EMA21 exit level sits inside the stop and a gap jumps both, it is an EMA exit, not a
            # stop-loss (as backtested) -- so it does not block that direction for the rest of the day.
            ema_first = not b.empty and (float(b.iloc[-1].e21) - side * EMA_EXIT_BUFFER - pos["stop"]) * side > 0
            if not ema_first and ((side > 0 and ltp <= pos["stop"]) or (side < 0 and ltp >= pos["stop"])):
                at_entry = bool(pos.get("be_on"))
                self._exit(st, ltp, (f"BREAK-EVEN STOP at {ltp:.0f} (stop had been moved to the entry {pos['stop']:.0f})"
                                     if at_entry else f"STOP HIT at {ltp:.0f} (stop {pos['stop']:.0f})"))
                if not at_entry:                # only a real 60-pt stop-out blocks that direction for the day
                    st.setdefault("stopped", []).append(side)
                return
            best = pos.get("best", pos["entry"])
            if (best - pos["entry"]) * side >= self.trail_start:
                lvl = best - side * self.trail_gap
                if (side > 0 and ltp <= lvl) or (side < 0 and ltp >= lvl):
                    self._exit(st, ltp, f"TRAILING STOP: best was {best:.0f} "
                                        f"({(best - pos['entry']) * side:+.0f} pts), price came back to {ltp:.0f}")
                    return
            if not b.empty:
                e21 = float(b.iloc[-1].e21)
                lvl = e21 - side * EMA_EXIT_BUFFER
                if (side > 0 and ltp <= lvl) or (side < 0 and ltp >= lvl):
                    self._exit(st, ltp, f"Price {ltp:.0f} went {EMA_EXIT_BUFFER:.0f} pts "
                                        f"{'below' if side > 0 else 'above'} EMA21 ({e21:.0f})")
                    return
            pos["best"] = max(best, ltp) if side > 0 else min(best, ltp)
            if self.be_at and not pos.get("be_on") and (pos["best"] - pos["entry"]) * side >= self.be_at:
                pos["be_on"], pos["stop"] = True, pos["entry"]
                self.alerts.send("INFO", f"Stop moved to your entry ({pos['entry']:.0f})",
                                 f"+{self.be_at:.0f} pts reached: from here this trade can no longer end as a "
                                 f"60-pt loss. Exit at {pos['entry']:.0f} if price comes back to it.")
            if not pos.get("trail_on") and (pos["best"] - pos["entry"]) * side >= self.trail_start:
                pos["trail_on"] = True
                self.alerts.send("INFO", f"Trailing stop ON (+{self.trail_start:.0f} pts reached)",
                                 f"Exit if Nifty comes back {self.trail_gap:.0f} pts from its best "
                                 f"(now {pos['best'] - side * self.trail_gap:.0f}, moves with the best price).")
        if pos and now.strftime("%H:%M") >= EXIT_HHMM:
            px = ltp if ltp is not None else float(b.close.iloc[-1]) if not b.empty else pos["entry"]
            if not self.carry:
                self._exit(st, px, "15:10 time exit")
                return
            pts = (px - pos["entry"]) * pos["side"]
            expiring = (st.get("trade") or {}).get("expiry") == day.isoformat()
            # decided at 15:10, 15:15, 15:20 and 15:25 (as backtested), not on every poll in between
            slot = f"{now.hour:02d}:{now.minute - now.minute % 5:02d}"
            check, st["carry_slot"] = st.get("carry_slot") != slot, slot
            if check and (pts < CARRY_MIN_PTS or expiring):
                self._exit(st, px, f"Its option expires today -- closed at {slot}" if expiring else
                                   f"Not in profit at {slot} ({pts:+.0f} pts) -- not carried overnight")
                return
            if not st.get("carry_note"):
                st["carry_note"] = True
                self.alerts.send("INFO", f"CARRYING overnight ({pts:+.0f} pts at 15:10)",
                                 f"Entry {pos['entry']:.0f}. Still protected by the stop {pos['stop']:.0f}, the EMA21 "
                                 f"exit and the trailing stop; a gap through them exits at tomorrow's open.")

        if today_bars.empty or len(b) < 2:
            return
        last = b.iloc[-1]
        if st["last_bar"] == str(last.ts) or last.day != day:
            return
        st["last_bar"] = str(last.ts)
        prevb = b.iloc[-2]
        if pos:
            return
        hhmm = last.hhmm
        if not ("09:35" <= hhmm < "14:30") or st["signals"] >= MAX_SIGNALS or st.get("trade"):
            return
        if not trending and not (hhmm >= "10:15" and h1 is not None and h1 >= FIRST_HOUR_MIN):
            return
        lg = last.close > last.e9 > last.e21 > last.e50 and last.rsi > RSI_BUY and last.mh > 0 and last.mh > prevb.mh
        sh = last.close < last.e9 < last.e21 < last.e50 and last.rsi < RSI_SELL and last.mh < 0 and last.mh < prevb.mh
        if not (lg or sh):
            return
        side = 1 if lg else -1
        if side in st.setdefault("stopped", []):
            if side not in st.setdefault("block_announced", []):
                st["block_announced"].append(side)
                what = "BUY" if side > 0 else "SELL"
                self._info(f"{what} signal skipped at {last.close:.0f}",
                           f"A {what} already hit its stop today -- no more {what}s today "
                           f"(the opposite side is still allowed).")
            return
        px = float(last.close)
        stop = px - side * STOP_PTS
        st["pos"] = {"side": side, "entry": px, "stop": stop, "time": now.strftime("%H:%M"),
                     "day": day.isoformat()}
        st["signals"] += 1
        what = "BUY" if side > 0 else "SELL"
        self.alerts.send(what, f"Nifty {what} at {px:.0f}  (signal {st['signals']}/{MAX_SIGNALS} today)",
                         f"Candle {hhmm}: close {px:.0f}, EMA9/21/50 {last.e9:.0f}/{last.e21:.0f}/{last.e50:.0f}, "
                         f"RSI {last.rsi:.0f}, MACD hist {last.mh:+.1f}\n"
                         f"STOP {stop:.0f} ({STOP_PTS:.0f} pts). Exit if price goes {EMA_EXIT_BUFFER:.0f} pts "
                         f"{'below' if side > 0 else 'above'} EMA21 (now {last.e21:.0f} -> exit at "
                         f"{last.e21 - side * EMA_EXIT_BUFFER:.0f}, moves with EMA21)"
                         f"{'; kept overnight only if in profit at 15:10' if self.carry else ', or at 15:10'}. "
                         f"{f'At +{self.be_at:.0f} pts the stop moves up to your entry. ' if self.be_at else ''}"
                         f"Once +{self.trail_start:.0f} pts: trailing stop {self.trail_gap:.0f} pts from the best.\n"
                         f"Futures: {'buy' if side > 0 else 'sell'} Nifty fut | Options: buy ATM "
                         f"{'CE' if side > 0 else 'PE'}.")
        if self.trader:
            st["trade"] = self.trader.enter(side, ltp if ltp is not None else px, now)

    def _exit(self, st: dict, px: float, why: str) -> None:
        pos = st["pos"]
        pts = (px - pos["entry"]) * pos["side"]
        self.alerts.send("EXIT", f"Exit {'long' if pos['side'] > 0 else 'short'} at {px:.0f}  ({pts:+.0f} pts)",
                         f"{why}. Entry {pos['entry']:.0f} at {pos['time']}"
                         f"{' on ' + pos['day'] if self.carry and pos.get('day') and pos['day'] != st['day'] else ''}.")
        st["pos"] = None
        if self.trader and st.get("trade"):
            if self.trader.exit(st["trade"], why):
                st["trade"] = None


def fetch_5min(kite, now: datetime) -> pd.DataFrame:
    rows = kite.historical_data(NIFTY_TOKEN, now - timedelta(days=20), now, "5minute")
    d = pd.DataFrame(rows)
    d["ts"] = pd.to_datetime(d["date"])
    if d["ts"].dt.tz is None:
        d["ts"] = d["ts"].dt.tz_localize(core.IST)
    d = d[["ts", "open", "high", "low", "close"]]
    return d[d.ts + pd.Timedelta(minutes=5) <= pd.Timestamp(now)]   # drop the candle still forming


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ntfy", default=None, help="ntfy.sh topic for phone alerts (or NTFY_TOPIC in .env)")
    ap.add_argument("--test-alert", action="store_true", help="send one test alert and exit")
    ap.add_argument("--live", action="store_true", help="place REAL orders (default: paper trades)")
    ap.add_argument("--lots", type=int, default=5, help="option lots per signal (default 5)")
    ap.add_argument("--carry-lots", type=int, default=0,
                    help="also run the separate CARRY setup with this many lots (0 = off): a trade in profit "
                         "at 15:10 is kept overnight. Paper unless --carry-live")
    ap.add_argument("--carry-live", action="store_true", help="place REAL orders for the carry setup")
    args = ap.parse_args()
    (BASE_DIR / "logs").mkdir(exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s",
                        handlers=[logging.StreamHandler(sys.stdout)])
    from dotenv import load_dotenv
    load_dotenv(BASE_DIR / ".env")
    alerts = Alerts(args.ntfy or os.environ.get("NTFY_TOPIC"))
    if args.test_alert:
        alerts.send("BUY", "TEST alert -- not a real signal", "If you see this on your phone, alerts work.")
        return
    if not core.is_trading_day(core.now_ist().date(), core.load_holidays()):
        logger.info("Exchange holiday -- no signals today.")
        return
    kite = core.connect_when_token_valid()
    state = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else None
    today = core.now_ist().date().isoformat()
    if state and (state.get("trade") or {}).get("live") and state.get("day") != today:
        old = BASE_DIR / "logs" / f"ribbon_trade_unclosed_{state['day']}.json"
        old.write_text(json.dumps(state))
        t = state["trade"]
        alerts.send("ERROR", f"{t['symbol']} from {state['day']} may still be open",
                    f"The script did not record its exit ({t['left']} qty). Check Kite positions. Saved to {old.name}.")
    trader = OptionTrader(kite, alerts, args.lots, args.live)
    eng = Engine(alerts, state, trader, be_at=BE_AT)
    mode = (f"LIVE ORDERS: {args.lots} lots ATM CE/PE per signal" if args.live
            else f"PAPER trades ({args.lots} lots), no orders")
    ceng = None
    if args.carry_lots > 0:
        calerts = Prefixed(alerts, "CARRY ")
        cstate = json.loads(CARRY_STATE_FILE.read_text()) if CARRY_STATE_FILE.exists() else None
        ctrader = OptionTrader(kite, calerts, args.carry_lots, args.carry_live, product=kite.PRODUCT_NRML,
                               min_expiry_days=CARRY_MIN_EXPIRY_DAYS, trades_csv=CARRY_TRADES_CSV, carry=True)
        ceng = Engine(calerts, cstate, ctrader, carry=True, trail=CARRY_TRAIL, quiet=True)
        mode += (f". CARRY setup: {args.carry_lots} lots, {'LIVE ORDERS' if args.carry_live else 'PAPER'}, "
                 f"kept overnight if in profit at 15:10")
        held = (cstate or {}).get("pos")
        if held:
            mode += f" (carrying a {'long' if held['side'] > 0 else 'short'} from {held.get('day', '?')})"
    alerts.send("INFO", f"Ribbon {'LIVE' if args.live else 'paper'} trading started",
                f"{mode}. Max 2 signals a day, exits on stop / EMA21 / 15:10.")
    logger.info("Watching Nifty for ribbon signals until 15:30 (%s).", mode)
    while core.now_ist().time() < core.MARKET_CLOSE:
        now = core.now_ist()
        if now.time() < core.MARKET_OPEN:
            time_module.sleep(30)
            continue
        try:
            five = fetch_5min(kite, now)
            ltp = kite.ltp(["NSE:NIFTY 50"])["NSE:NIFTY 50"]["last_price"]
            eng.step(now, five, ltp)
            STATE_FILE.write_text(json.dumps(eng.s))
        except Exception as exc:
            logger.warning("Poll failed (%s) -- retrying.", exc)
            five = None
        if ceng and five is not None:           # its own try: a carry problem must never stop the main setup
            try:
                ceng.step(now, five, ltp)
                CARRY_STATE_FILE.write_text(json.dumps(ceng.s))
            except Exception as exc:
                logger.warning("Carry setup poll failed (%s) -- retrying.", exc)
        time_module.sleep(POLL_S)
    logger.info("Market closed -- done for today.")


if __name__ == "__main__":
    main()
