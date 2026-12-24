"""Chooses the wallet-history provider: Helius when a key is configured, else public RPC."""
import asyncio
import logging
import os
import time

from app.sources import helius, solana_rpc

log = logging.getLogger("provider")


def helius_enabled():
    return bool(os.environ.get("HELIUS_API_KEY"))


async def fetch_wallet_swaps(wallet, limit=60):
    if helius_enabled():
        t0 = time.monotonic()
        try:
            swaps = await asyncio.wait_for(helius.wallet_swaps(wallet, limit=limit), timeout=90)
        except asyncio.TimeoutError:
            log.warning("helius %s: timed out after 90s", wallet[:8])
            swaps = None
        if swaps is not None:
            return swaps
        log.warning("helius %s: failed in %.1fs, falling back to public RPC (capped)",
                    wallet[:8], time.monotonic() - t0)
    try:
        return await asyncio.wait_for(solana_rpc.wallet_swaps(wallet, limit=min(limit, 40)), timeout=75)
    except asyncio.TimeoutError:
        log.warning("rpc fallback %s: timed out after 75s, returning what we have", wallet[:8])
        return []


async def fetch_pool_early_buyers(pool, max_buyers=30, max_sigs=60):
    if helius_enabled():
        try:
            buyers = await asyncio.wait_for(helius.pool_early_buyers(pool, max_buyers=max_buyers), timeout=60)
        except asyncio.TimeoutError:
            log.warning("helius pool %s: timed out after 60s", pool[:8])
            buyers = []
        if buyers:
            return buyers
    try:
        return await asyncio.wait_for(solana_rpc.pool_early_buyers(pool, max_buyers=max_buyers,
                                                                   max_sigs=min(max_sigs, 30)), timeout=75)
    except asyncio.TimeoutError:
        log.warning("rpc pool fallback %s: timed out after 75s", pool[:8])
        return []
