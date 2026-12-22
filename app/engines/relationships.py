"""Wallet relationship detection: funding-source graph + cluster ids, so related
wallets are never counted as independent smart-money confirmations."""
import asyncio
import uuid

from app.db import SessionLocal, Wallet, log
from app.sources import solana_rpc

_funder_cache = {}
_edges = {}  # wallet -> funder
_budget = {"rpc_calls": 0}


def cluster_id(wallet):
    """Union-find style cluster: wallets sharing a funder share a cluster."""
    seen = set()
    root = wallet
    chain = [wallet]
    while root in _edges and root not in seen and len(seen) < 20:
        seen.add(root)
        root = _edges[root]
        chain.append(root)
    return f"fund:{root[:12]}"


def related(wallet_a, wallet_b):
    return wallet_a != wallet_b and cluster_id(wallet_a) == cluster_id(wallet_b)


def dedupe_independent(wallets):
    """Keep one representative per funding cluster."""
    seen_clusters, out = set(), []
    for w in wallets:
        c = cluster_id(w)
        if c not in seen_clusters:
            seen_clusters.add(c)
            out.append(w)
    return out


async def ensure_funder(wallet, max_sigs=12):
    if wallet in _funder_cache:
        return _funder_cache[wallet]
    if _budget["rpc_calls"] > 400:  # per-process budget guard for the free RPC
        return None
    try:
        funder = await solana_rpc.find_funder(wallet, max_sigs=max_sigs)
        _budget["rpc_calls"] += max_sigs + 1
    except Exception:
        funder = None
    if funder and funder != wallet:
        _edges[wallet] = funder
    _funder_cache[wallet] = funder
    try:
        with SessionLocal() as session:
            row = session.get(Wallet, wallet)
            if row:
                row.funding_wallet = funder
                row.cluster_id = cluster_id(wallet)
                if funder and funder != wallet:
                    row.flags = list(row.flags or []) + (["shared_funding"] if "shared_funding" not in (row.flags or []) else [])
                session.commit()
    except Exception as exc:
        log("relationships", f"funder persist failed: {exc}", "warn")
    return funder


async def build_clusters_for(wallets, concurrency=4):
    sem = asyncio.Semaphore(concurrency)

    async def one(w):
        async with sem:
            await ensure_funder(w)

    await asyncio.gather(*[one(w) for w in wallets])
