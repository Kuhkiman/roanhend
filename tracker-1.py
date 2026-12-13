"""Solana meme coin screener with Telegram alerts.

An alert means "no red flags found by these checks". It does NOT mean safe.
Uses only the Python standard library.
"""
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime

# ---------------- Settings you can change ----------------
MIN_LIQUIDITY_USD = 5_000     # skip pools thinner than this
MIN_AGE_MIN = 5               # wait before judging a new coin
MAX_AGE_MIN = 45              # stop retrying after this
MAX_RISK_SCORE = 30           # RugCheck normalised score, higher = riskier
MAX_TOP_HOLDER_PCT = 10
MAX_TOP10_PCT = 35
MIN_LP_LOCKED_PCT = 90
MAX_DROP_1H_PCT = 30          # skip if price fell more than this in 1 hour
MAX_DROP_6H_PCT = 50          # same, over 6 hours
MAX_RISE_1H_PCT = 150         # skip if it already shot up this much
MAX_RISE_5M_PCT = 40          # skip if it is spiking right now
MIN_BUYERS_1H = 30            # skip coins almost nobody is buying now
WALLETS_TO_TRACE = 10         # top holders whose funding we check
MIN_WALLETS_TRACED = 6        # fewer than this = cannot verify, no alert
SAME_TIME_SECONDS = 60        # wallets first funded this close together
MAX_CHECKS_PER_RUN = 15
NEW_POOL_PAGES = 5
# ---------------------------------------------------------

GECKO = "https://api.geckoterminal.com/api/v2/networks/solana/new_pools?page="
RUGCHECK = "https://api.rugcheck.xyz/v1/tokens/{}/report"
POOLS = "https://api.geckoterminal.com/api/v2/networks/solana/tokens/{}/pools"
STATE_FILE = "state.json"


def http_json(url, payload=None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, headers={
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": "coin-screener/1.0",
    })
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as err:
            if err.code != 429 or attempt == 2:
                raise
            time.sleep(10 * (attempt + 1))


# ---------- finding new coins ----------
def new_coins():
    """Return {mint: created_timestamp} for new pools with enough liquidity."""
    found = {}
    for page in range(1, NEW_POOL_PAGES + 1):
        try:
            pools = http_json(GECKO + str(page)).get("data", [])
        except Exception as err:
            print(f"new pools page {page} failed: {type(err).__name__}")
            break
        for pool in pools:
            try:
                attrs = pool["attributes"]
                if float(attrs.get("reserve_in_usd") or 0) < MIN_LIQUIDITY_USD:
                    continue
                token_id = pool["relationships"]["base_token"]["data"]["id"]
                mint = token_id.split("_", 1)[1]
                created = datetime.fromisoformat(
                    attrs["pool_created_at"].replace("Z", "+00:00")).timestamp()
                found[mint] = created
            except (KeyError, IndexError, ValueError, TypeError):
                continue
        time.sleep(6)
    return found


# ---------- contract and holder checks ----------
def holder_wallets(report):
    """Top holders, leaving out liquidity pools and other labelled accounts."""
    known = report.get("knownAccounts") or {}
    out = []
    for h in report.get("topHolders") or []:
        owner = h.get("owner")
        label = known.get(owner) or known.get(h.get("address")) or {}
        if label.get("type") in ("AMM", "LOCKER", "EXCHANGE"):
            continue
        if owner:
            out.append(h)
    return out


def contract_flags(report):
    flags = []
    if report.get("rugged"):
        flags.append("already marked as rugged")
    if report.get("mintAuthority"):
        flags.append("creator can mint more coins")
    if report.get("freezeAuthority"):
        flags.append("creator can freeze your coins")

    score = report.get("score_normalised")
    if score is None:
        flags.append("no risk score")
    elif score > MAX_RISK_SCORE:
        flags.append(f"risk score {score}")
    for risk in report.get("risks") or []:
        if risk.get("level") == "danger":
            flags.append(str(risk.get("name")))

    holders = holder_wallets(report)
    if not holders:
        flags.append("no holder data")
    else:
        pcts = sorted((float(h.get("pct") or 0) for h in holders), reverse=True)
        if pcts[0] > MAX_TOP_HOLDER_PCT:
            flags.append(f"one wallet holds {pcts[0]:.1f}%")
        if sum(pcts[:10]) > MAX_TOP10_PCT:
            flags.append(f"top 10 hold {sum(pcts[:10]):.1f}%")
    if any(h.get("insider") for h in holders):
        flags.append("insider wallets among top holders")
    if report.get("graphInsidersDetected"):
        flags.append("RugCheck found a connected insider network")

    locked = [(m.get("lp") or {}).get("lpLockedPct") for m in report.get("markets") or []]
    locked = [x for x in locked if x is not None]
    if not locked:
        flags.append("liquidity lock unknown")
    elif max(locked) < MIN_LP_LOCKED_PCT:
        flags.append(f"only {max(locked):.0f}% of liquidity locked")
    return flags


# ---------- wallet connection checks ----------
def rpc(method, params):
    url = "https://mainnet.helius-rpc.com/?api-key=" + os.environ["HELIUS_API_KEY"]
    reply = http_json(url, {"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
    if "error" in reply:
        raise RuntimeError("RPC error")
    time.sleep(0.15)
    return reply.get("result")


def first_funding(wallet):
    """(funder, time) of a wallet's first transaction, or None if unknown."""
    sigs = rpc("getSignaturesForAddress", [wallet, {"limit": 1000}])
    if not sigs or len(sigs) >= 1000:   # busy wallet: first funding not visible
        return None
    tx = rpc("getTransaction", [sigs[-1]["signature"], {
        "encoding": "jsonParsed", "maxSupportedTransactionVersion": 0}])
    if not tx:
        return None
    instructions = list(tx["transaction"]["message"]["instructions"])
    for inner in (tx.get("meta") or {}).get("innerInstructions") or []:
        instructions += inner["instructions"]
    for ins in instructions:
        parsed = ins.get("parsed")
        if ins.get("program") != "system" or not isinstance(parsed, dict):
            continue
        info = parsed.get("info", {})
        if wallet in (info.get("destination"), info.get("newAccount")):
            return info.get("source"), tx.get("blockTime")
    return None


def connection_flags(holders, creator):
    """Return (flags, number_of_wallets_traced)."""
    wallets = list(dict.fromkeys(h["owner"] for h in holders))[:WALLETS_TO_TRACE]
    traced = {}
    for wallet in wallets:
        try:
            result = first_funding(wallet)
        except Exception as err:
            print(f"trace failed: {type(err).__name__}")
            continue
        if result:
            traced[wallet] = result

    flags = []
    by_funder = {}
    for wallet, (funder, _) in traced.items():
        by_funder.setdefault(funder, []).append(wallet)
    for funder, group in by_funder.items():
        if funder and len(group) > 1:
            flags.append(f"{len(group)} top holders funded by the same wallet")
        if funder in traced:
            flags.append("one top holder funded another")
    if creator and any(f == creator for f, _ in traced.values()):
        flags.append("creator funded a top holder")

    times = sorted(t for _, t in traced.values() if t)
    if any(times[i + 2] - times[i] <= SAME_TIME_SECONDS for i in range(len(times) - 2)):
        flags.append("3+ top holders first funded within a minute of each other")

    if len(traced) < MIN_WALLETS_TRACED:
        flags.append(f"could only trace {len(traced)} wallets, cannot verify")
    return list(dict.fromkeys(flags)), len(traced)


# ---------- is it still alive right now? ----------
def market_flags(mint):
    pools = http_json(POOLS.format(mint)).get("data") or []
    time.sleep(6)
    if not pools:
        return ["no market data"]
    try:
        best = max((p["attributes"] for p in pools),
                   key=lambda a: float(a.get("reserve_in_usd") or 0))
        liquidity = float(best.get("reserve_in_usd") or 0)
        change_1h = float(best["price_change_percentage"]["h1"])
        change_6h = float(best["price_change_percentage"]["h6"])
        change_5m = float(best["price_change_percentage"]["m5"])
        buyers = int(best["transactions"]["h1"]["buyers"])
    except (KeyError, TypeError, ValueError):
        return ["market data incomplete"]
    flags = []
    if liquidity < MIN_LIQUIDITY_USD:
        flags.append(f"liquidity now only ${liquidity:,.0f}")
    if change_1h < -MAX_DROP_1H_PCT:
        flags.append(f"down {-change_1h:.0f}% in 1 hour")
    if change_6h < -MAX_DROP_6H_PCT:
        flags.append(f"down {-change_6h:.0f}% in 6 hours")
    if change_1h > MAX_RISE_1H_PCT:
        flags.append(f"already up {change_1h:.0f}% in 1 hour")
    if change_5m > MAX_RISE_5M_PCT:
        flags.append(f"spiking, up {change_5m:.0f}% in 5 minutes")
    if change_5m < -MAX_DROP_1H_PCT:
        flags.append(f"down {-change_5m:.0f}% in 5 minutes")
    if buyers < MIN_BUYERS_1H:
        flags.append(f"only {buyers} buyers in the last hour")
    return flags


def evaluate(mint, report):
    flags = contract_flags(report)
    if not flags:
        flags = market_flags(mint)
    if flags:                      # skip slow tracing for obvious fails
        return flags, 0
    return connection_flags(holder_wallets(report), report.get("creator"))


# ---------- alerts and main loop ----------
def telegram(text):
    token = os.environ["TELEGRAM_TOKEN"]
    http_json(f"https://api.telegram.org/bot{token}/sendMessage", {
        "chat_id": os.environ["TELEGRAM_CHAT_ID"],
        "text": text,
        "disable_web_page_preview": True,
    })


def alert_text(mint, report, traced):
    meta = report.get("tokenMeta") or {}
    name = str(meta.get("symbol") or "unknown")[:20]
    return (f"EARLY alert, unproven: {name}\n"
            f"Risk score: {report.get('score_normalised')}\n"
            f"Wallets traced: {traced}, no links found\n"
            f"Address: {mint}\n"
            f"Chart: https://dexscreener.com/solana/{mint}\n"
            f"Report: https://rugcheck.xyz/tokens/{mint}\n"
            "Not proof it is safe.")


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"pending": {}, "done": {}}


def main():
    missing = [k for k in ("TELEGRAM_TOKEN", "TELEGRAM_CHAT_ID", "HELIUS_API_KEY")
               if not os.environ.get(k)]
    if missing:
        sys.exit("Missing secrets: " + ", ".join(missing))
    if os.environ.get("SEND_TEST") == "true":
        telegram("Test message: your coin screener can reach you.")

    state = load_state()
    now = time.time()
    found = new_coins()
    for mint, created in found.items():
        if mint not in state["done"]:
            state["pending"].setdefault(mint, created)
    state["done"] = {m: t for m, t in state["done"].items() if now - t < 86400}
    state["pending"] = {m: t for m, t in state["pending"].items()
                        if now - t <= MAX_AGE_MIN * 60}

    ready = sorted((m for m, t in state["pending"].items()
                    if now - t >= MIN_AGE_MIN * 60),
                   key=state["pending"].get)[:MAX_CHECKS_PER_RUN]
    alerts = 0
    for mint in ready:
        try:
            report = http_json(RUGCHECK.format(mint))
            flags, traced = evaluate(mint, report)
            if not flags:
                telegram(alert_text(mint, report, traced))
                alerts += 1
            print(f"{mint}: {'PASS' if not flags else 'fail - ' + '; '.join(flags)}")
            state["done"][mint] = now
            del state["pending"][mint]
        except Exception as err:       # stays pending, retried next run
            print(f"{mint}: check failed ({type(err).__name__})")
        time.sleep(3)

    with open(STATE_FILE, "w") as f:
        json.dump(state, f)
    print(f"found {len(found)}, checked {len(ready)}, alerts {alerts}, "
          f"waiting {len(state['pending'])}")
    if not found:
        sys.exit("No pools returned. The data source may be down or changed.")


if __name__ == "__main__":
    main()
