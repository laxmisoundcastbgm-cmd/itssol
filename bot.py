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
    """Newest Solana pools that pass the quick filters. Returns list of (mint, buyers_m5)."""
    d = get(f"{GT}/networks/solana/new_pools?page=1", headers={"accept": "application/json;version=20230302"})
    if not d:
        return []
    out = []
    for pool in d.get("data", []):
        try:
            a = pool["attributes"]
            rel = pool["relationships"]
            base = rel["base_token"]["data"]["id"].replace("solana_", "")
            quote = rel["quote_token"]["data"]["id"].replace("solana_", "")
            if quote != SOL:
                continue
            created = datetime.fromisoformat(a["pool_created_at"].replace("Z", "+00:00"))
            age_min = (datetime.now(timezone.utc) - created).total_seconds() / 60
            tx = (a.get("transactions") or {}).get("m5", {})
            buys, sells, buyers = tx.get("buys", 0), tx.get("sells", 0), tx.get("buyers", 0)
            vol5 = f((a.get("volume_usd") or {}).get("m5"))
            chg5 = f((a.get("price_change_percentage") or {}).get("m5"))
            chg1 = f((a.get("price_change_percentage") or {}).get("h1"))
            liq = f(a.get("reserve_in_usd"))
            if (MIN_AGE_MIN <= age_min <= MAX_AGE_MIN and liq >= MIN_LIQ and vol5 >= MIN_VOL_M5
                    and buyers >= MIN_BUYERS_M5 and buys >= MIN_BUY_RATIO * max(sells, 1)
                    and MIN_CHG_M5 <= chg5 <= MAX_CHG_M5 and chg1 <= MAX_CHG_H1):
                out.append((base, buyers))
        except Exception:
            continue
    out.sort(key=lambda x: -x[1])
    return [m for m, _ in out]

def mint_is_safe(mint):
    """Fail closed: mint and freeze authority must both be renounced."""
    try:
        r = requests.post(RPC, json={"jsonrpc": "2.0", "id": 1, "method": "getAccountInfo",
                          "params": [mint, {"encoding": "jsonParsed"}]}, timeout=20).json()
        info = r["result"]["value"]["data"]["parsed"]["info"]
        return info.get("mintAuthority") is None and info.get("freezeAuthority") is None
    except Exception as e:
        print("safety check failed:", e)
        return None   # unknown: try again later

def equity(s):
    return s["cash"] + sum(p["usd"] for p in s["positions"])

def sell(s, pos, price, reason):
    proceeds = pos["usd"] * (price / pos["entry"]) * (1 - COST_PCT)
    pnl = proceeds - TRADE_USD
    s["cash"] += proceeds
    log_trade([now(), "SELL", pos["symbol"], pos["mint"], price, round(proceeds, 4), round(pnl, 4), reason])
    print(f"SELL {pos['symbol']} pnl {pnl:+.3f} ({reason})")

def manage(s):
    if not s["positions"]:
        return
    pairs = pairs_for([p["mint"] for p in s["positions"]])
    keep = []
    for pos in s["positions"]:
        pr = best_pair(pos["mint"], pairs)
        age_min = (time.time() - pos["t"]) / 60
        if not pr:
            if age_min >= MAX_HOLD_MIN:
                sell(s, pos, pos["entry"] * 0.5, "no price data (assumed -50%)")
            else:
                keep.append(pos)
            continue
        price = f(pr.get("priceUsd"))
        liq = (pr.get("liquidity") or {}).get("usd", 0)
        pos["peak"] = max(pos.get("peak", pos["entry"]), price)
        ch = price / pos["entry"] - 1
        peak_ch = pos["peak"] / pos["entry"] - 1
        if liq and pos.get("liq") and liq < pos["liq"] * (1 - RUG_LIQ_DROP):
            sell(s, pos, price * 0.7, "liquidity drop (rug?)")
        elif ch <= STOP_LOSS:
            sell(s, pos, price, "stop loss")
        elif ch >= TAKE_PROFIT:
            sell(s, pos, price, "take profit")
        elif peak_ch >= TRAIL_START and price <= pos["peak"] * (1 - TRAIL_GAP):
            sell(s, pos, price, "trailing stop")
        elif age_min >= MAX_HOLD_MIN:
            sell(s, pos, price, "time exit")
        else:
            keep.append(pos)
    s["positions"] = keep

def enter(s):
    if len(s["positions"]) >= MAX_POSITIONS or s["cash"] < TRADE_USD:
        return
    if equity(s) < START_CASH * STOP_IF_EQUITY_BELOW:
        print("Loss limit hit - not opening new trades.")
        return
    held = {p["mint"] for p in s["positions"]}
    mints = [m for m in new_pool_candidates() if m not in s["recent"] and m not in held]
    if not mints:
        print("no new candidates")
        return
    pairs = pairs_for(mints[:30])
    for m in mints:
        if len(s["positions"]) >= MAX_POSITIONS or s["cash"] < TRADE_USD:
            break
        p = best_pair(m, pairs)
        if not p:
            continue
        liq = (p.get("liquidity") or {}).get("usd", 0)
        price = f(p.get("priceUsd"))
        if liq < MIN_LIQ or price <= 0:
            s["recent"][m] = time.time(); continue
        safe = mint_is_safe(m)
        if safe is None:
            continue
        s["recent"][m] = time.time()
        if not safe:
            continue
        s["cash"] -= TRADE_USD
        s["positions"].append({"mint": m, "symbol": p["baseToken"]["symbol"], "entry": price,
                               "usd": TRADE_USD * (1 - COST_PCT), "t": time.time(), "peak": price, "liq": liq})
        log_trade([now(), "BUY", p["baseToken"]["symbol"], m, price, TRADE_USD, 0, "new pool signal"])
        print(f"BUY {p['baseToken']['symbol']} @ {price} (liq ${liq:,.0f})")

if __name__ == "__main__":
    s = load()
    end = time.time() + LOOP_SECONDS
    i = 0
    while True:
        s["recent"] = {k: v for k, v in s["recent"].items() if time.time() - v < 86400}
        manage(s)
        if i % SCAN_EVERY == 0:
            enter(s)
        save(s)
        i += 1
        if time.time() + POLL > end:
            break
        time.sleep(POLL)
    print(f"cash {s['cash']:.3f} open {len(s['positions'])} equity~{equity(s):.3f}")
