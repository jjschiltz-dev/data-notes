#!/usr/bin/env python3
"""
Paper trader v2 for Kalshi daily crypto contracts. NO REAL MONEY, NO LOGINS.

Changes from v1 (v1 bought far-out tails because its volatility was about
2x what the market priced, and it stacked ~20 near-identical bets per expiry):
  - no volatility inflation; volatility blends the 12-day and 2-day readings
  - the model's probability is blended 50/50 with the market's before looking for an edge
  - at most 3 trades per coin per expiry (they are one bet, not many)
  - skips contracts priced below 10c or above 90c
  - logs to trades_v2.csv so v1 data stays untouched
  - daily summary shows what the model predicted vs what actually happened
"""
import csv
import json
import math
import os
import time
import traceback
from datetime import datetime, timedelta, timezone

import requests

KALSHI = "https://api.elections.kalshi.com/trade-api/v2"
COINBASE = "https://api.exchange.coinbase.com"
SERIES = {"KXBTCD": "BTC-USD", "KXBTC": "BTC-USD", "KXETHD": "ETH-USD", "KXETH": "ETH-USD"}

CONTRACTS = 10             # pretend contracts per trade (about $5)
MIN_EDGE = 0.04            # needed edge per contract after fees, vs the blended probability
BLEND = 0.5                # weight on the model; the rest goes to the market's own price
MAX_DISAGREE = 0.30        # skip if raw model and market differ by more (likely model error)
PRICE_RANGE = (0.10, 0.90)
MIN_HOURS, MAX_HOURS = 0.5, 36
MAX_PER_EXPIRY = 3
MAX_NEW_PER_DAY = 30
GATE_MONTHLY_LOWER = 100.0
GATE_MIN_DAYS = 20
SUMMARY_HOUR_UTC = 14      # about 8-9am US Central
TRADES, STATE = "trades_v2.csv", "state.json"
FIELDS = ["ticker", "series", "side", "price", "contracts", "fee", "p_win", "p_mkt_win",
          "sig_hour", "hours_left", "opened", "close_time", "result", "pnl"]


def now():
    return datetime.now(timezone.utc)


def num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def parse(s):
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except Exception:
        return None


def get(url, **params):
    for i in range(3):
        try:
            r = requests.get(url, params=params, timeout=30)
            r.raise_for_status()
            return r.json()
        except Exception:
            if i == 2:
                raise
            time.sleep(2 * (i + 1))


def notify(title, msg):
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    print(f"[notify] {title}\n{msg}")
    if not topic:
        return
    try:
        requests.post(f"https://ntfy.sh/{topic}", data=msg.encode("utf-8"),
                      headers={"Title": title}, timeout=10)
    except Exception as e:
        print("ntfy failed:", e)


# ---------- model ----------
def cdf(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def p_above(k, s, sd):
    mu = -0.5 * sd * sd
    return 1 - cdf((math.log(k / s) - mu) / sd)


def model_prob(m, spot, sig_hour, hours):
    sd = sig_hour * math.sqrt(hours)
    if sd <= 0:
        return None
    t = m.get("strike_type")
    fl, cp = num(m.get("floor_strike")), num(m.get("cap_strike"))
    if t in ("greater", "greater_or_equal") and fl:
        return p_above(fl, spot, sd)
    if t in ("less", "less_or_equal") and cp:
        return 1 - p_above(cp, spot, sd)
    if t == "between" and fl and cp:
        return p_above(fl, spot, sd) - p_above(cp, spot, sd)
    return None


def stdev(x):
    mean = sum(x) / len(x)
    return math.sqrt(sum((v - mean) ** 2 for v in x) / (len(x) - 1))


def market_inputs(product):
    spot = float(get(f"{COINBASE}/products/{product}/ticker")["price"])
    candles = sorted(get(f"{COINBASE}/products/{product}/candles", granularity=3600))
    closes = [c[4] for c in candles if c[4]]
    rets = [math.log(b / a) for a, b in zip(closes, closes[1:])]
    long_sd, short_sd = stdev(rets), stdev(rets[-48:])
    return spot, math.sqrt(0.5 * long_sd ** 2 + 0.5 * short_sd ** 2)


def fee_total(price, n):
    return math.ceil(0.07 * n * price * (1 - price) * 100) / 100


def kalshi_markets(series, t0):
    out, cur = [], None
    for _ in range(10):
        q = dict(series_ticker=series, status="open", limit=1000,
                 max_close_ts=int((t0 + timedelta(hours=MAX_HOURS)).timestamp()))
        if cur:
            q["cursor"] = cur
        d = get(f"{KALSHI}/markets", **q)
        out += d.get("markets", [])
        cur = d.get("cursor")
        if not cur:
            break
    return out


# ---------- storage ----------
def load_rows():
    if not os.path.exists(TRADES):
        return []
    with open(TRADES, newline="") as f:
        return list(csv.DictReader(f))


def save_rows(rows):
    with open(TRADES, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        w.writerows(rows)


def load_state():
    try:
        with open(STATE) as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(st):
    with open(STATE, "w") as f:
        json.dump(st, f, indent=1, sort_keys=True)


# ---------- steps ----------
def settle(rows):
    t0 = now()
    done = 0
    for r in rows:
        if r["result"] or parse(r["close_time"]) > t0:
            continue
        try:
            m = get(f"{KALSHI}/markets/{r['ticker']}")["market"]
        except Exception as e:
            print("settle error", r["ticker"], e)
            continue
        res = (m.get("result") or "").lower()
        if res not in ("yes", "no"):
            continue
        n, price, fee = int(r["contracts"]), float(r["price"]), float(r["fee"])
        win = res == r["side"]
        r["result"] = "win" if win else "loss"
        r["pnl"] = round(n * (1 - price) - fee if win else -n * price - fee, 2)
        done += 1
    return done


def scan(rows, st):
    t0 = now()
    today = t0.date().isoformat()
    opened_today = sum(1 for r in rows if r["opened"][:10] == today)
    have = {r["ticker"] for r in rows}
    per = {}
    for r in rows:
        k = (SERIES.get(r["series"]), r["close_time"])
        per[k] = per.get(k, 0) + 1
    cache, modelled, cands = {}, 0, []
    lo, hi = PRICE_RANGE
    for series, product in SERIES.items():
        markets = kalshi_markets(series, t0)
        if not markets:
            continue
        if product not in cache:
            cache[product] = market_inputs(product)
        spot, sig = cache[product]
        for m in markets:
            close = parse(m.get("close_time"))
            if not close or m["ticker"] in have:
                continue
            hours = (close - t0).total_seconds() / 3600
            if not (MIN_HOURS <= hours <= MAX_HOURS):
                continue
            p = model_prob(m, spot, sig, hours)
            if p is None:
                continue
            modelled += 1
            p = min(max(p, 0.01), 0.99)
            ya, na = num(m.get("yes_ask_dollars")), num(m.get("no_ask_dollars"))
            if not ya or not na:
                continue
            pm = (ya + (1 - na)) / 2          # the market's own view of P(yes)
            if abs(p - pm) > MAX_DISAGREE:
                continue
            pb = BLEND * p + (1 - BLEND) * pm  # blended view
            ys = num(m.get("yes_ask_size_fp")) or 0
            ns = num(m.get("yes_bid_size_fp")) or 0   # a NO buy matches a YES bid
            opts = []
            if lo <= ya <= hi and ys >= CONTRACTS:
                opts.append(("yes", ya, pb - ya - 0.07 * ya * (1 - ya)))
            if lo <= na <= hi and ns >= CONTRACTS:
                opts.append(("no", na, (1 - pb) - na - 0.07 * na * (1 - na)))
            if not opts:
                continue
            side, price, edge = max(opts, key=lambda o: o[2])
            if edge < MIN_EDGE:
                continue
            row = dict(ticker=m["ticker"], series=series, side=side, price=price,
                       contracts=CONTRACTS, fee=fee_total(price, CONTRACTS),
                       p_win=round(p if side == "yes" else 1 - p, 3),
                       p_mkt_win=round(pm if side == "yes" else 1 - pm, 3),
                       sig_hour=round(sig, 5), hours_left=round(hours, 1),
                       opened=t0.isoformat(), close_time=close.isoformat(),
                       result="", pnl="")
            cands.append((edge, (product, close.isoformat()), row))
    cands.sort(key=lambda c: -c[0])
    added = 0
    for edge, key, row in cands:
        if per.get(key, 0) >= MAX_PER_EXPIRY or opened_today + added >= MAX_NEW_PER_DAY:
            continue
        rows.append(row)
        per[key] = per.get(key, 0) + 1
        added += 1
        print(f"  pretend buy {row['side'].upper()} {row['ticker']} @ {row['price']:.2f}"
              f" (model {row['p_win']:.0%}, market {row['p_mkt_win']:.0%})")
    st["last_scan"] = dict(time=t0.isoformat(), modelled=modelled, added=added)
    return added


def stats(rows):
    done = [r for r in rows if r["result"] in ("win", "loss")]
    days = {}
    for r in done:
        d = r["close_time"][:10]
        days[d] = days.get(d, 0.0) + float(r["pnl"])
    vals = list(days.values())
    n = len(vals)
    out = dict(trades=len(done), wins=sum(r["result"] == "win" for r in done),
               days=n, total=sum(vals),
               avg_price=(sum(float(r["price"]) for r in done) / len(done)) if done else 0)
    if n >= 2:
        mean = sum(vals) / n
        sd = math.sqrt(sum((v - mean) ** 2 for v in vals) / (n - 1))
        tcrit = 1.96 + 2.4 / (n - 1)
        out["monthly"] = mean * 30
        out["lower"] = mean * 30 - tcrit * 30 * sd / math.sqrt(n)
    return out


def summary(rows, st):
    s = stats(rows)
    done = [r for r in rows if r["result"] in ("win", "loss")]
    openpos = sum(1 for r in rows if not r["result"])
    ls = st.get("last_scan", {})
    lines = []
    if s["trades"]:
        lines.append(f"Settled: {s['trades']} trades, win rate {s['wins'] / s['trades']:.0%}, "
                     f"avg price paid {s['avg_price']:.2f}")
        avg_p = sum(float(r["p_win"]) for r in done) / len(done)
        lines.append(f"Model predicted {avg_p:.0%} wins on average; actual {s['wins'] / s['trades']:.0%}")
        lines.append(f"Paper P/L: ${s['total']:+.2f} over {s['days']} days")
    else:
        lines.append("No settled trades yet.")
    if "monthly" in s:
        lines.append(f"Est. monthly: ${s['monthly']:+.0f}  (lower 95%: ${s['lower']:+.0f})")
    if s["days"] >= GATE_MIN_DAYS and s.get("lower", -1e9) >= GATE_MONTHLY_LOWER:
        lines.append("GATE: MET. Review before any real money.")
    else:
        lines.append(f"GATE: not met (needs {GATE_MIN_DAYS}+ days and lower bound "
                     f">= ${GATE_MONTHLY_LOWER:.0f}; have {s['days']} days)")
    lines.append(f"Open: {openpos}. Last scan: {ls.get('modelled', 0)} markets modelled, "
                 f"{ls.get('added', 0)} new trades.")
    if ls.get("modelled", 1) == 0:
        lines.append("WARNING: 0 markets modelled. Series names may need fixing.")
    return "\n".join(lines)


def main():
    st, rows = load_state(), load_rows()
    today = now().date().isoformat()
    try:
        settle(rows)
        scan(rows, st)
    except Exception:
        err = traceback.format_exc()
        print(err)
        if st.get("err_day") != today:
            notify("Paper bot error", err[-350:])
            st["err_day"] = today
    save_rows(rows)
    if now().hour >= SUMMARY_HOUR_UTC and st.get("summary_day") != today:
        notify("Paper bot daily summary", summary(rows, st))
        st["summary_day"] = today
    save_state(st)


if __name__ == "__main__":
    main()
