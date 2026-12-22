"""DexScreener adapter: prices, liquidity, volume, token logos, SOL price."""
import time

from app.sources.common import RateLimitedClient

client = RateLimitedClient(rps=2.0)
BASE = "https://api.dexscreener.com/latest/dex"
_sol_price_cache = {"price": None, "at": 0.0}


async def token_pairs(mints):
    """Map mint -> best (deepest) pair dict for a list of up to 30 mints."""
    if not mints:
        return {}
    r = await client.get(f"{BASE}/tokens/{','.join(mints[:30])}")
    if not r or r.status_code != 200:
        return {}
    best = {}
    for pair in r.json().get("pairs") or []:
        if pair.get("chainId") != "solana":
            continue
        mint = pair.get("baseToken", {}).get("address")
        if not mint:
            continue
        liq = (pair.get("liquidity") or {}).get("usd") or 0
        if mint not in best or liq > ((best[mint].get("liquidity") or {}).get("usd") or 0):
            best[mint] = pair
    return best


def summarize(pair):
    if not pair:
        return {}
    info = pair.get("info") or {}
    return {
        "price_usd": _f(pair.get("priceUsd")),
        "market_cap_usd": _f(pair.get("marketCap")) or _f(pair.get("fdv")),
        "fdv_usd": _f(pair.get("fdv")),
        "liquidity_usd": _f((pair.get("liquidity") or {}).get("usd")),
        "volume_24h_usd": _f((pair.get("volume") or {}).get("h24")),
        "logo": info.get("imageUrl"),
        "pool": pair.get("pairAddress"),
        "dex": pair.get("dexId"),
        "created_ms": pair.get("pairCreatedAt"),
    }


def _f(v):
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


async def sol_price():
    now = time.time()
    if _sol_price_cache["price"] and now - _sol_price_cache["at"] < 300:
        return _sol_price_cache["price"]
    r = await client.get(f"{BASE}/search?q=SOL/USDC")
    price = None
    if r and r.status_code == 200:
        for pair in r.json().get("pairs") or []:
            base = (pair.get("baseToken") or {}).get("symbol", "").upper()
            quote = (pair.get("quoteToken") or {}).get("symbol", "").upper()
            if {base, quote} == {"SOL", "USDC"}:
                price = _f(pair.get("priceUsd"))
                if pair.get("quoteToken", {}).get("address", "").endswith("So111111"):
                    break
    if price:
        _sol_price_cache.update(price=price, at=now)
    return price or _sol_price_cache["price"]
