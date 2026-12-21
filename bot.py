"""Solana NEW-COIN paper trader v2 (fake money).
One run loops ~4 minutes, checking every ~20s. GitHub schedules a new run every ~5 min.
Newest pools: GeckoTerminal new_pools (DexScreener has no 'new pairs' feed).
Prices/liquidity confirmation and position tracking: DexScreener.
"""
import csv, json, os, time
from datetime import datetime, timezone
import requests

# ---------------- settings ----------------
START_CASH    = 10.0
TRADE_USD     = 1.0
MAX_POSITIONS = 7
LOOP_SECONDS  = 255       # how long one run keeps working
POLL          = 20        # seconds between checks
SCAN_EVERY    = 3         # look for new coins every 3rd check (~60s, matches API cache)
# entry filters (new pools)
MIN_AGE_MIN, MAX_AGE_MIN = 2, 45
MIN_LIQ       = 8000
MIN_VOL_M5    = 2000
MIN_BUYERS_M5 = 12
MIN_BUY_RATIO = 1.3
MIN_CHG_M5, MAX_CHG_M5 = 2, 40     # % in last 5 min (momentum but not already exploded)
MAX_CHG_H1    = 300
# exits
TAKE_PROFIT   = 0.30
STOP_LOSS     = -0.15
TRAIL_START   = 0.12      # once up 12%, start trailing
TRAIL_GAP     = 0.08      # sell if price falls 8% from the peak
MAX_HOLD_MIN  = 20
RUG_LIQ_DROP  = 0.40      # liquidity down 40% vs entry = likely rug, exit now
COST_PCT      = 0.06      # simulated fees + slippage per side (new coins are costly)
STOP_IF_EQUITY_BELOW = 0.6
SOL = "So11111111111111111111111111111111111111112"
RPC = "https://api.mainnet-beta.solana.com"
DS  = "https://api.dexscreener.com"
GT  = "https://api.geckoterminal.com/api/v2"
# ------------------------------------------

def get(url, **kw):
    try:
        r = requests.get(url, timeout=20, **kw)
        r.raise_for_status()
        return r.json()
    except Exception as e:
        print("request failed:", url[:90], e)
        return None

def f(x):
    try:
        return float(x)
    except Exception:
        return 0.0

def now():
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())

def load():
    if os.path.exists("state.json"):
        try:
            s = json.load(open("state.json"))
            if s.get("v") == 2:
                return s
        except Exception:
            pass
    # fresh start for v2 (also resets the trade log)
    with open("trades.csv", "w", newline="") as fh:
        csv.writer(fh).writerow(["time", "action", "symbol", "mint", "price", "usd", "pnl_usd", "reason"])
    return {"v": 2, "cash": START_CASH, "positions": [], "recent": {}}

def save(s):
    json.dump(s, open("state.json", "w"), indent=2)

def log_trade(row):
    if not os.path.exists("trades.csv"):
        with open("trades.csv", "w", newline="") as fh:
            csv.writer(fh).writerow(["time", "action", "symbol", "mint", "price", "usd", "pnl_usd", "reason"])
    with open("trades.csv", "a", newline="") as fh:
        csv.writer(fh).writerow(row)

def pairs_for(mints):
    out = []
    for i in range(0, len(mints), 30):
        d = get(f"{DS}/latest/dex/tokens/{','.join(mints[i:i+30])}")
        if d and d.get("pairs"):
            out += [p for p in d["pairs"] if p.get("chainId") == "solana"]
    return out

def best_pair(mint, pairs):
    c = [p for p in pairs if p["baseToken"]["address"] == mint]
    return max(c, key=lambda p: (p.get("liquidity") or {}).get("usd", 0), default=None)

def new_pool_candidates():
    """Newest Solana pools that pass the quick filters. Prints a report of why pools were rejected."""
    d = get(f"{GT}/networks/solana/new_pools?page=1", headers={"accept": "application/json;version=20230302"})
    if not d:
        return []
    pools = d.get("data", [])
    why = {"not_sol_quote": 0, "age": 0, "liq": 0, "vol": 0, "buyers": 0, "ratio": 0, "momentum": 0, "error": 0}
    first_err = ""
    out = []
    for pool in pools:
        try:
            a = pool["attributes"]
            rel = pool["relationships"]
            base = rel["base_token"]["data"]["id"].replace("solana_", "")
            quote = rel["quote_token"]["data"]["id"].replace("solana_", "")
            if quote != SOL:
                why["not_sol_quote"] += 1; continue
            created = datetime.fromisoformat(a["pool_created_at"].replace("Z", "+00:00"))
            age_min = (datetime.now(timezone.utc) - created).total_seconds() / 60
            tx = (a.get("transactions") or {}).get("m5", {})
            buys, sells, buyers = tx.get("buys", 0), tx.get("sells", 0), tx.get("buyers", 0)
            vol5 = f((a.get("volume_usd") or {}).get("m5"))
            chg5 = f((a.get("price_change_percentage") or {}).get("m5"))
            chg1 = f((a.get("price_change_percentage") or {}).get("h1"))
            liq = f(a.get("reserve_in_usd"))
            if not (MIN_AGE_MIN <= age_min <= MAX_AGE_MIN):
                why["age"] += 1
            elif liq < MIN_LIQ:
                why["liq"] += 1
            elif vol5 < MIN_VOL_M5:
                why["vol"] += 1
            elif buyers < MIN_BUYERS_M5:
                why["buyers"] += 1
            elif buys < MIN_BUY_RATIO * max(sells, 1):
                why["ratio"] += 1
            elif not (MIN_CHG_M5 <= chg5 <= MAX_CHG_M5 and chg1 <= MAX_CHG_H1):
                why["momentum"] += 1
            else:
                out.append((base, buyers))
        except Exception as e:
            why["error"] += 1
            if not first_err:
                first_err = repr(e)[:120]
    print(f"scan: {len(pools)} pools, passed {len(out)}, rejected {why}" + (f" first_error={first_err}" if first_err else ""))
    out.sort(key=lambda x: -x[1])
    return [m for m, _ in out]
