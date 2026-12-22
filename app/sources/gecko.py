"""GeckoTerminal adapter: new pool discovery, pool trades, OHLCV, pool stats."""
import logging
from datetime import datetime, timezone

from app.sources.common import RateLimitedClient

log = logging.getLogger("gecko")
client = RateLimitedClient(rps=2.0)
BASE = "https://api.geckoterminal.com/api/v2"


def _ts(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except Exception:
        return None


async def new_pools(page=1):
    r = await client.get(f"{BASE}/networks/solana/new_pools?page={page}")
    if not r or r.status_code != 200:
        return []
    out = []
    for item in r.json().get("data", []):
        a = item.get("attributes", {})
        rel = item.get("relationships", {})
        base = (rel.get("base_token", {}).get("data") or {}).get("id", "")
        dex = (rel.get("dex", {}).get("data") or {}).get("id", "")
        mint = base.split("_", 1)[-1] if "_" in base else base
        out.append({
            "mint": mint,
            "pool": item.get("id", "").split("_", 1)[-1],
            "dex": dex,
            "name": a.get("name"),
            "symbol": a.get("symbol"),
            "price_usd": _f(a.get("base_token_price_usd")),
            "market_cap_usd": _f(a.get("market_cap_usd")),
            "fdv_usd": _f(a.get("fdv_usd")),
            "liquidity_usd": _f(a.get("reserve_in_usd")),
            "volume_24h_usd": _f((a.get("volume_usd") or {}).get("h24")),
            "created_at": _ts(a.get("pool_created_at")),
        })
    return out


async def pool_trades(pool, limit=60):
    r = await client.get(f"{BASE}/networks/solana/pools/{pool}/trades?trade_volume_in_usd_greater_than=0")
    if not r or r.status_code != 200:
        return []
    out = []
    for item in r.json().get("data", []):
        a = item.get("attributes", {})
        out.append({
            "kind": a.get("kind"),  # buy/sell from pool perspective
            "ts": _ts(a.get("block_timestamp")),
            "tx_hash": a.get("tx_hash"),
            "volume_usd": _f(a.get("volume_usd")),
            "from_amount": _f(a.get("from_token_amount")),
            "to_amount": _f(a.get("to_token_amount")),
            "price_usd": _f(a.get("price_to_in_usd") or a.get("price_from_in_usd")),
        })
    return out


async def pool_ohlcv(pool, timeframe="hour", aggregate=1, limit=100):
    r = await client.get(f"{BASE}/networks/solana/pools/{pool}/ohlcv/{timeframe}"
                         f"?aggregate={aggregate}&limit={limit}&currency=usd")
    if not r or r.status_code != 200:
        return []
    try:
        return r.json()["data"]["attributes"]["ohlcv_list"]
    except Exception:
        return []


async def pool_info(pool):
    r = await client.get(f"{BASE}/networks/solana/pools/{pool}")
    if not r or r.status_code != 200:
        return None
    try:
        return r.json()["data"][0]["attributes"]
    except Exception:
        return None


def _f(v):
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None
