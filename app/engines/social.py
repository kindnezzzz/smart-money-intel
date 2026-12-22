"""Twitter/X social intelligence module. Primary intelligence stays on-chain;
X is a secondary discovery + confirmation channel. Requires X API credentials
(X_BEARER_TOKEN) to go live; without them the module stays dormant and the
dashboard shows its status honestly."""
import logging
import os
import re
from collections import Counter
from datetime import datetime, timedelta, timezone

import httpx

from app.config import CONFIG
from app.db import SessionLocal, SocialItem, Token, dump_json, utcnow, event, log
from app.engines import accumulation, discovery

log_ = logging.getLogger("social")
BEARER = os.environ.get("X_BEARER_TOKEN", "")
BASE = "https://api.twitter.com/2"
DEFAULT_KEYWORDS = ["pump.fun", "solana meme", "$SOL", "memecoin", "ai agent coin", "new launch"]
SOL_ADDRESS_RE = re.compile(r"\b[1-9A-HJ-NP-Za-km-z]{32,44}\b")
CASHTAG_RE = re.compile(r"\$([A-Za-z][A-Za-z0-9]{1,9})\b")

keywords = list(DEFAULT_KEYWORDS)


def configured():
    return bool(BEARER)


async def scan():
    if not configured():
        log_.debug("social module dormant: no X credentials")
        return {"status": "dormant", "reason": "X API credentials not configured"}
    found = []
    for kw in keywords:
        try:
            async with httpx.AsyncClient(timeout=20, headers={"Authorization": f"Bearer {BEARER}"}) as client:
                r = await client.get(f"{BASE}/tweets/search/recent",
                                     params={"query": f"{kw} -is:retweet lang:en",
                                             "max_results": 25, "tweet.fields": "created_at,public_metrics,author_id"})
            if r.status_code != 200:
                log_.warning("x search failed for %s: %s", kw, r.status_code)
                continue
            data = r.json().get("data") or []
            for tweet in data:
                text = tweet.get("text", "")
                metrics = tweet.get("public_metrics", {})
                for match in SOL_ADDRESS_RE.findall(text):
                    found.append({"token": match, "text": text[:400], "url": tweet.get("id"),
                                  "metrics": metrics, "keyword": kw})
        except Exception as exc:
            log_.warning("x scan error: %s", exc)
    with SessionLocal() as session:
        seen_tokens = set()
        for item in found:
            exists = session.query(SocialItem).filter(SocialItem.url == str(item["url"]),
                                                      SocialItem.token == item["token"]).first()
            if exists:
                continue
            session.add(SocialItem(source="x", kind="trending_token", token=item["token"],
                                   text=item["text"], url=str(item["url"]),
                                   metrics=item["metrics"], social_score=_score(item)))
            if item["token"] not in seen_tokens:
                seen_tokens.add(item["token"])
                tok = session.get(Token, item["token"])
                if not tok:
                    session.add(Token(address=item["token"], name=None, ticker=None,
                                      status="monitoring", discovered_via=f"twitter_x:{item['keyword']}"))
                event("token_found", token=item["token"], note="twitter_x")
    if found:
        log("social", f"x scan: {len(found)} candidate tokens from {len(keywords)} keywords")
    return {"status": "ok", "candidates": len(found)}


def _score(item):
    m = item.get("metrics") or {}
    return float((m.get("like_count", 0) + 2 * m.get("retweet_count", 0) + m.get("reply_count", 0)))


def stats():
    day_start = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    with SessionLocal() as session:
        total = session.query(SocialItem).count()
        today = session.query(SocialItem).filter(SocialItem.ts >= day_start).count()
        tokens = session.query(SocialItem.token).distinct().count()
    return {"total": total, "today": today, "unique_tokens": tokens, "live": configured()}
