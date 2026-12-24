"""Optional Helius Enhanced-API adapter (fast path when HELIUS_API_KEY is set)."""
import logging
import os
import time
from datetime import datetime, timezone

from app.sources.common import RateLimitedClient

log = logging.getLogger("helius")
client = RateLimitedClient(rps=5.0)
KEY = os.environ.get("HELIUS_API_KEY", "")
BASE = "https://api.helius.xyz/v0"
WSOL = "So11111111111111111111111111111111111111112"


def _ui(t):
    """Decimal-adjusted amount for an Enhanced-API transfer."""
    return float(t.get("tokenAmount") or 0)


def _raw(t):
    """Raw on-chain amount (integer units) for an Enhanced-API transfer."""
    return float(t.get("amount") or 0)


def _raw_amt(entry):
    """Swap-event token leg -> UI amount. Helius nests the raw figure in
    rawTokenAmount {tokenAmount, decimals}; some responses also carry a flat
    rawAmount/decimals pair, so try both."""
    raw = entry.get("rawTokenAmount") or {}
    amt = float(raw.get("tokenAmount") or 0)
    dec = int(raw.get("decimals") or 0)
    if not amt:
        amt = float(entry.get("rawAmount") or 0)
        dec = int(entry.get("decimals") or 0)
    return amt / (10 ** dec) if dec else amt


def _swaps_from_tx(tx, wallet, ts):
    """Per-mint buy/sell events for one Enhanced-API transaction.

    Primary path: events.swap (covers pump.fun and Raydium swaps where the SOL
    leg is a program-internal transfer, invisible to nativeTransfers). Falls
    back to WSOL transfers when no swap event is present."""
    sig = tx.get("signature")
    out = []
    ev = (tx.get("events") or {}).get("swap")
    if ev:
        native_in = float((ev.get("nativeInput") or {}).get("amount") or 0) / 1e9
        native_out = float((ev.get("nativeOutput") or {}).get("amount") or 0) / 1e9
        if native_in <= 0:
            for t in ev.get("tokenInputs") or []:
                if t.get("mint") == WSOL:
                    native_in = _raw_amt(t) / 1e9
        if native_out <= 0:
            for t in ev.get("tokenOutputs") or []:
                if t.get("mint") == WSOL:
                    native_out = _raw_amt(t) / 1e9
        for t in ev.get("tokenOutputs") or []:
            mint = t.get("mint")
            if not mint or mint == WSOL or native_in <= 0:
                continue
            amt = _raw_amt(t)
            if amt <= 0:
                continue
            out.append({"wallet": wallet, "mint": mint, "side": "buy",
                        "token_amount": amt, "sol_amount": native_in, "ts": ts, "sig": sig})
        for t in ev.get("tokenInputs") or []:
            mint = t.get("mint")
            if not mint or mint == WSOL or native_out <= 0:
                continue
            amt = _raw_amt(t)
            if amt <= 0:
                continue
            out.append({"wallet": wallet, "mint": mint, "side": "sell",
                        "token_amount": amt, "sol_amount": native_out, "ts": ts, "sig": sig})
        return out

    # Fallback: no swap event. Derive the SOL leg from WSOL transfers / native SOL.
    transfers = tx.get("tokenTransfers") or []
    native = tx.get("nativeTransfers") or []
    sol_in = sum(_raw(t) for t in transfers if t.get("mint") == WSOL
                 and t.get("fromUserAccount") == wallet) / 1e9
    sol_out = sum(_raw(t) for t in transfers if t.get("mint") == WSOL
                  and t.get("toUserAccount") == wallet) / 1e9
    sol_in += sum(float(n.get("lamports") or 0) for n in native
                  if n.get("fromUserAccount") == wallet) / 1e9
    sol_out += sum(float(n.get("lamports") or 0) for n in native
                   if n.get("toUserAccount") == wallet) / 1e9
    for t in transfers:
        mint = t.get("mint")
        if not mint or mint == WSOL:
            continue
        amt = _ui(t)
        if amt <= 0:
            continue
        if t.get("toUserAccount") == wallet and sol_in > 0:
            out.append({"wallet": wallet, "mint": mint, "side": "buy",
                        "token_amount": amt, "sol_amount": sol_in, "ts": ts, "sig": sig})
        elif t.get("fromUserAccount") == wallet and sol_out > 0:
            out.append({"wallet": wallet, "mint": mint, "side": "sell",
                        "token_amount": amt, "sol_amount": sol_out, "ts": ts, "sig": sig})
    return out


async def wallet_swaps(wallet, limit=100):
    """Returns swaps, [] when Helius answered cleanly with none, or None when
    the call failed (caller may fall back to public RPC)."""
    if not KEY:
        return None
    t0 = time.monotonic()
    r = await client.get(f"{BASE}/addresses/{wallet}/transactions", params={"api-key": KEY, "limit": min(limit, 100)})
    if not r or r.status_code != 200:
        log.warning("helius %s: HTTP %s after %.1fs", wallet[:8],
                    getattr(r, "status_code", None), time.monotonic() - t0)
        return None
    out = []
    for tx in r.json():
        ts = datetime.fromtimestamp(tx.get("timestamp", 0), tz=timezone.utc).replace(tzinfo=None) if tx.get("timestamp") else None
        out.extend(_swaps_from_tx(tx, wallet, ts))
    return out


async def pool_early_buyers(pool_address, max_buyers=30, max_sigs=60):
    if not KEY:
        return []
    r = await client.get(f"{BASE}/addresses/{pool_address}/transactions", params={"api-key": KEY, "limit": min(max_sigs, 100)})
    if not r or r.status_code != 200:
        return []
    buyers, seen = [], set()
    for tx in sorted(r.json(), key=lambda t: t.get("timestamp", 0)):
        ts = datetime.fromtimestamp(tx.get("timestamp", 0), tz=timezone.utc).replace(tzinfo=None) if tx.get("timestamp") else None
        for s in _swaps_from_tx(tx, wallet=None, ts=ts):
            if s["side"] != "buy":
                continue
            w = s["wallet"]
            if not w or w in seen:
                continue
            seen.add(w)
            buyers.append({"wallet": w, "ts": ts, "token_amount": s["token_amount"],
                           "sol_amount": s["sol_amount"], "sig": s["sig"], "mint": s["mint"]})
            if len(buyers) >= max_buyers:
                break
    return buyers
