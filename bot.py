"""Solana memecoin PAPER-trading bot (fake money). One run = one scan + manage cycle.
Scanner: DexScreener (free, no key). GMGN can be plugged into scan() once you have a GMGN API key.
Safety check: mint/freeze authority via public Solana RPC.
"""
import csv, json, os, time
import requests

# ---------- settings (edit these) ----------
START_CASH   = 5.0      # fake starting dollars
TRADE_USD    = 1.0      # size per trade
MAX_POSITIONS = 1
MIN_LIQ      = 15000    # min liquidity USD
MIN_VOL_H1   = 20000    # min 1h volume USD
MIN_AGE_H, MAX_AGE_H = 1, 48
MIN_CHG_H1, MAX_CHG_H1 = 5, 120   # % price change last hour (avoid dead and already-pumped)
MIN_BUY_RATIO = 1.15    # buys/sells in last hour
TAKE_PROFIT  = 0.60
STOP_LOSS    = -0.25
MAX_HOLD_H   = 3
COST_PCT     = 0.03     # simulated slippage+fees per side
STOP_IF_EQUITY_BELOW = 0.6   # stop opening trades if equity < 60% of start
RPC = "https://api.mainnet-beta.solana.com"
DS = "https://api.dexscreener.com"
# --------------------------------------------

def get(url, **kw):
    try:
        r = requests.get(url, timeout=20, **kw)
        r.raise_for_status()
        return r.json()
    except Exception as e:
        print("request failed:", url[:80], e)
        return None

def load():
    if os.path.exists("state.json"):
        return json.load(open("state.json"))
    return {"cash": START_CASH, "positions": [], "recent": {}}

def save(s):
    json.dump(s, open("state.json", "w"), indent=2)

def log_trade(row):
    new = not os.path.exists("trades.csv")
    with open("trades.csv", "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["time", "action", "symbol", "mint", "price", "usd", "pnl_usd", "reason"])
        w.writerow(row)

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

def scan():
    """Return candidate Solana mints. Swap/extend this with GMGN when you have an API key."""
    mints = []
    for path in ("/token-boosts/latest/v1", "/token-profiles/latest/v1", "/token-boosts/top/v1"):
        d = get(DS + path)
        if isinstance(d, list):
            mints += [x["tokenAddress"] for x in d if x.get("chainId") == "solana"]
    return list(dict.fromkeys(mints))[:60]

def mint_is_safe(mint):
    """Fail closed: only True if mint & freeze authority are both renounced."""
    try:
        r = requests.post(RPC, json={"jsonrpc": "2.0", "id": 1, "method": "getAccountInfo",
                          "params": [mint, {"encoding": "jsonParsed"}]}, timeout=20).json()
        info = r["result"]["value"]["data"]["parsed"]["info"]
        return info.get("mintAuthority") is None and info.get("freezeAuthority") is None
    except Exception as e:
        print("safety check failed:", e)
        return False

def passes(p):
    try:
        liq = (p.get("liquidity") or {}).get("usd", 0)
        vol = (p.get("volume") or {}).get("h1", 0)
        chg = (p.get("priceChange") or {}).get("h1", 0)
        tx = (p.get("txns") or {}).get("h1", {})
        buys, sells = tx.get("buys", 0), tx.get("sells", 0)
        created = p.get("pairCreatedAt")
        if not created:
            return False
        age_h = (time.time() * 1000 - created) / 3.6e6
        return (liq >= MIN_LIQ and vol >= MIN_VOL_H1 and MIN_AGE_H <= age_h <= MAX_AGE_H
                and MIN_CHG_H1 <= chg <= MAX_CHG_H1 and buys >= MIN_BUY_RATIO * max(sells, 1)
                and float(p.get("priceUsd") or 0) > 0)
    except Exception:
        return False

def now():
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())

def manage(s):
    if not s["positions"]:
        return
    pairs = pairs_for([p["mint"] for p in s["positions"]])
    keep = []
    for pos in s["positions"]:
        pr = best_pair(pos["mint"], pairs)
        age_h = (time.time() - pos["t"]) / 3600
        if not pr:
            # no price data: force exit after hold limit at last known price minus penalty
            if age_h >= MAX_HOLD_H:
                price = pos["entry"] * 0.5
                reason = "no price data (assumed -50%)"
            else:
                keep.append(pos); continue
        else:
            price = float(pr["priceUsd"])
            ch = price / pos["entry"] - 1
            reason = ("take profit" if ch >= TAKE_PROFIT else "stop loss" if ch <= STOP_LOSS
                      else "time exit" if age_h >= MAX_HOLD_H else None)
            if not reason:
                keep.append(pos); continue
        proceeds = pos["usd"] * (price / pos["entry"]) * (1 - COST_PCT)
        pnl = proceeds - pos["usd"]
        s["cash"] += proceeds
        log_trade([now(), "SELL", pos["symbol"], pos["mint"], price, round(proceeds, 4), round(pnl, 4), reason])
        print(f"SELL {pos['symbol']} pnl {pnl:+.3f} ({reason})")
    s["positions"] = keep

def equity(s):
    return s["cash"] + sum(p["usd"] for p in s["positions"])

def enter(s):
    if len(s["positions"]) >= MAX_POSITIONS or s["cash"] < TRADE_USD:
        return
    if equity(s) < START_CASH * STOP_IF_EQUITY_BELOW:
        print("Loss limit hit - not opening new trades.")
        return
    mints = [m for m in scan() if m not in s["recent"] and m not in [p["mint"] for p in s["positions"]]]
    pairs = pairs_for(mints)
    for m in mints:
        p = best_pair(m, pairs)
        if not p or not passes(p):
            continue
        if not mint_is_safe(m):
            s["recent"][m] = time.time(); continue
        price = float(p["priceUsd"])
        usd = TRADE_USD * (1 - COST_PCT)
        s["cash"] -= TRADE_USD
        s["positions"].append({"mint": m, "symbol": p["baseToken"]["symbol"], "entry": price,
                               "usd": usd, "t": time.time()})
        s["recent"][m] = time.time()
        log_trade([now(), "BUY", p["baseToken"]["symbol"], m, price, TRADE_USD, 0, "signal"])
        print(f"BUY {p['baseToken']['symbol']} @ {price}")
        return
    print("no entry this cycle")

if __name__ == "__main__":
    s = load()
    s["recent"] = {k: v for k, v in s["recent"].items() if time.time() - v < 86400}
    manage(s)
    enter(s)
    save(s)
    print(f"cash {s['cash']:.3f} open {len(s['positions'])} equity~{equity(s):.3f}")
