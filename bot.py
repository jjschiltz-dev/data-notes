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


def p_above