import asyncio
import time
import httpx


class RateLimitedClient:
    """Tiny async rate limiter around httpx."""

    def __init__(self, rps: float = 2.5, timeout: float = 25.0):
        self._interval = 1.0 / max(rps, 0.1)
        self._last = 0.0
        self._lock = asyncio.Lock()
        self.client = httpx.AsyncClient(timeout=timeout, headers={"User-Agent": "Mozilla/5.0"})

    async def _slot(self):
        async with self._lock:
            now = time.monotonic()
            wait = self._last + self._interval - now
            if wait > 0:
                await asyncio.sleep(wait)
            self._last = time.monotonic()

    async def get(self, url, **kw):
        for attempt in range(4):
            await self._slot()
            try:
                r = await self.client.get(url, **kw)
                if r.status_code in (429, 500, 502, 503, 520):
                    backoff = 4.0 * (attempt + 1) if r.status_code == 429 else 1.5 * (attempt + 1)
                    await asyncio.sleep(backoff)
                    continue
                return r
            except httpx.HTTPError:
                await asyncio.sleep(1.0 * (attempt + 1))
        return None

    async def post(self, url, **kw):
        for attempt in range(4):
            await self._slot()
            try:
                r = await self.client.post(url, **kw)
                if r.status_code in (429, 500, 502, 503):
                    await asyncio.sleep(1.5 * (attempt + 1))
                    continue
                return r
            except httpx.HTTPError:
                await asyncio.sleep(1.0 * (attempt + 1))
        return None
