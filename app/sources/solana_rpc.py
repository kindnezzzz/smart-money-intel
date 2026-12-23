"""Solana RPC adapter (works on the free public RPC; set HELIUS_API_KEY for speed)."""
import base64
import logging
from datetime import datetime, timezone

from app.config import CONFIG
from app.sources.common import RateLimitedClient

log = logging.getLogger("rpc")
cfg = CONFIG["solana"]
client = RateLimitedClient(rps=cfg["requests_per_second"], timeout=cfg["timeout_seconds"])


async def _rpc(method, params):
    r = await client.post(cfg["rpc_url"], json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
    if not r:
        return None
    if r.status_code == 200:
        body = r.json()
        if "error" in body:
            log.debug("rpc error %s: %s", method, body["error"])
            return None
        return body.get("result")
    return None


async def get_signatures(address, limit=50, before=None):
    opts = {"limit": min(limit, 100)}
    if before:
        opts["before"] = before
    res = await _rpc("getSignaturesForAddress", [address, opts])
    return res or []


async def get_transaction(sig):
    res = await _rpc("getTransaction", [sig, {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 0}])
    return res


def parse_swaps(tx, wallet_filter=None, min_lamports=20000):
    """Extract per-wallet token buy/sell events from a raw RPC transaction.

    Returns [{wallet, mint, side, token_amount, sol_amount, ts, sig}]."""
    if not tx or not tx.get("meta"):
        return []
    meta = tx["meta"]
    pre_tok = meta.get("preTokenBalances") or []
    post_tok = meta.get("postTokenBalances") or []
    if not pre_tok and not post_tok:
        return []

    def index(balances):
        out = {}
        for b in balances:
            owner = b.get("owner") or (b.get("account") or "")
            key = (owner, b.get("mint"))
            amt = ((b.get("uiTokenAmount") or {}).get("uiAmount") or 0)
            out[key] = out.get(key, 0.0) + float(amt or 0)
        return out

    pre, post = index(pre_tok), index(post_tok)
    keys = set(pre) | set(post)
    # account-level SOL deltas
    keys_pub = tx.get("transaction", {}).get("message", {}).get("accountKeys", [])
    pre_bal = meta.get("preBalances") or []
    post_bal = meta.get("postBalances") or []
    sol_delta = {}
    for i, pub in enumerate(keys_pub):
        address = pub.get("pubkey") if isinstance(pub, dict) else pub
        if i < len(pre_bal) and i < len(post_bal):
            sol_delta[address] = (post_bal[i] - pre_bal[i]) / 1e9

    ts = None
    block_time = tx.get("blockTime")
    if block_time:
        ts = datetime.fromtimestamp(block_time, tz=timezone.utc).replace(tzinfo=None)
    sig = tx.get("transaction", {}).get("signatures", [None])[0]

    swaps = []
    WSOL = "So11111111111111111111111111111111111111112"
    for owner, mint in keys:
        if not owner or owner == mint or mint == WSOL:
            continue
        if wallet_filter and owner != wallet_filter:
            continue
        delta = post.get((owner, mint), 0.0) - pre.get((owner, mint), 0.0)
        if abs(delta) < 1e-9:
            continue
        lam = sol_delta.get(owner, 0.0)
        if delta > 0 and lam < -min_lamports / 1e9:
            side = "buy"
        elif delta < 0 and lam > min_lamports / 1e9:
            side = "sell"
        else:
            continue
        swaps.append({
            "wallet": owner, "mint": mint, "side": side,
            "token_amount": abs(delta), "sol_amount": abs(lam),
            "ts": ts, "sig": sig,
        })
    return swaps


async def wallet_swaps(wallet, limit=60):
    sigs = await get_signatures(wallet, limit=limit)
    out = []
    for entry in sigs[:limit]:
        sig = entry.get("signature")
        if not sig or entry.get("err"):
            continue
        tx = await get_transaction(sig)
        out.extend(parse_swaps(tx, wallet_filter=wallet))
    return out


async def pool_early_buyers(pool_address, max_buyers=30, max_sigs=60):
    """Earliest buyers of a token's pool: walk oldest signatures and parse buys."""
    sigs = await get_signatures(pool_address, limit=max_sigs)
    sigs = list(reversed(sigs))  # oldest first
    buyers = []
    seen = set()
    for entry in sigs:
        if len(buyers) >= max_buyers:
            break
        sig = entry.get("signature")
        if not sig or entry.get("err"):
            continue
        tx = await get_transaction(sig)
        if not tx:
            continue
        block_time = tx.get("blockTime")
        ts = datetime.fromtimestamp(block_time, tz=timezone.utc).replace(tzinfo=None) if block_time else None
        for swap in parse_swaps(tx):
            if swap["side"] != "buy":
                continue
            if swap["wallet"] in seen:
                continue
            seen.add(swap["wallet"])
            buyers.append({"wallet": swap["wallet"], "ts": ts, "token_amount": swap["token_amount"],
                           "sol_amount": swap["sol_amount"], "sig": swap["sig"]})
    return buyers


async def find_funder(wallet, max_sigs=15):
    """Heuristic funding source: an incoming SOL transfer in the wallet's early txs."""
    sigs = await get_signatures(wallet, limit=max_sigs)
    for entry in list(reversed(sigs[:max_sigs])):
        sig = entry.get("signature")
        if not sig or entry.get("err"):
            continue
        tx = await get_transaction(sig)
        if not tx:
            continue
        meta = tx.get("meta") or {}
        keys = tx.get("transaction", {}).get("message", {}).get("accountKeys", [])
        pre_bal, post_bal = meta.get("preBalances") or [], meta.get("postBalances") or []
        for i, pub in enumerate(keys):
            address = pub.get("pubkey") if isinstance(pub, dict) else pub
            if address == wallet and i < len(pre_bal):
                gain = post_bal[i] - pre_bal[i]
                if gain > 100000:
                    # find a sender that lost lamports in the same tx
                    for j, pub2 in enumerate(keys):
                        addr2 = pub2.get("pubkey") if isinstance(pub2, dict) else pub2
                        if addr2 != wallet and j < len(post_bal) and (pre_bal[j] - post_bal[j]) > gain // 2:
                            return addr2
    return None
