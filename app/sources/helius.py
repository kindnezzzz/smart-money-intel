"""Optional Helius Enhanced-API adapter (fast path when HELIUS_API_KEY is set)."""
import logging
import os
from datetime import datetime, timezone

from app.sources.common import RateLimitedClient

log = logging.getLogger("helius")
client = RateLimitedClient(rps=5.0)
KEY = os.environ.get("HELIUS_API_KEY", "")
BASE = "https://api.helius.xyz/v0"


async def wallet_swaps(wallet, limit=100):
    if not KEY:
        return []
    r = await client.get(f"{BASE}/addresses/{wallet}/transactions", params={"api-key": KEY, "limit": min(limit, 100)})
    if not r or r.status_code != 200:
        return []
    out = []
    for tx in r.json():
        ts = datetime.fromtimestamp(tx.get("timestamp", 0), tz=timezone.utc).replace(tzinfo=None) if tx.get("timestamp") else None
        transfers = tx.get("tokenTransfers") or []
        native = tx.get("nativeTransfers") or []
        for t in transfers:
            mint = t.get("mint")
            amount = float(t.get("tokenAmount") or 0)
            if not mint or amount <= 0:
                continue
            to = t.get("toUserAccount")
            frm = t.get("fromUserAccount")
            sol = 0.0
            if to == wallet:
                side = "buy"
                sol = sum(float(n.get("lamports", 0)) for n in native
                          if n.get("fromUserAccount") == wallet) / 1e9
            elif frm == wallet:
                side = "sell"
                sol = sum(float(n.get("lamports", 0)) for n in native
                          if n.get("toUserAccount") == wallet) / 1e9
            else:
                continue
            out.append({"wallet": wallet, "mint": mint, "side": side, "token_amount": amount,
                        "sol_amount": sol, "ts": ts, "sig": tx.get("signature")})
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
        for t in tx.get("tokenTransfers") or []:
            to = t.get("toUserAccount")
            mint, amount = t.get("mint"), float(t.get("tokenAmount") or 0)
            if not to or not mint or amount <= 0 or to in seen or to == pool_address:
                continue
            seen.add(to)
            buyers.append({"wallet": to, "ts": ts, "token_amount": amount, "sol_amount": 0.0,
                           "sig": tx.get("signature"), "mint": mint})
            if len(buyers) >= max_buyers:
                break
    return buyers
