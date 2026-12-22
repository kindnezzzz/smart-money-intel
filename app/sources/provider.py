"""Chooses the wallet-history provider: Helius when a key is configured, else public RPC."""
import logging
import os

from app.sources import helius, solana_rpc

log = logging.getLogger("provider")


def helius_enabled():
    return bool(os.environ.get("HELIUS_API_KEY"))


async def fetch_wallet_swaps(wallet, limit=60):
    if helius_enabled():
        swaps = await helius.wallet_swaps(wallet, limit=limit)
        if swaps:
            return swaps
    return await solana_rpc.wallet_swaps(wallet, limit=limit)


async def fetch_pool_early_buyers(pool, max_buyers=30, max_sigs=60):
    if helius_enabled():
        buyers = await helius.pool_early_buyers(pool, max_buyers=max_buyers)
        if buyers:
            return buyers
    return await solana_rpc.pool_early_buyers(pool, max_buyers=max_buyers, max_sigs=max_sigs)
