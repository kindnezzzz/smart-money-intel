"""Background scanning loops (APScheduler) + heartbeats surfaced on /health."""
import asyncio
import logging
from datetime import datetime, timedelta, timezone

from apscheduler.schedulers.asyncio import AsyncIOScheduler

from app.config import CONFIG
from app.db import SessionLocal, Signal, SystemLog, Token, Transaction, Wallet, event, log, utcnow
from app.engines import accumulation, backtest, discovery, paper, relationships, scoring, social
from app.sources import dexscreener, gecko

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
log_ = logging.getLogger("scanner")

scheduler = AsyncIOScheduler()
HEARTBEATS = {}


def heartbeat(name):
    HEARTBEATS[name] = {"last_run": utcnow().isoformat()}


async def _wrap(name, coro_fn):
    try:
        await coro_fn()
        heartbeat(name)
    except Exception as exc:
        log(name, f"job failed: {exc}", "error")
        log_.exception("job %s failed", name)
        heartbeat(name + " (error)")


async def job_new_tokens():
    for page in (1, 2):
        pools = await gecko.new_pools(page=page)
        with SessionLocal() as session:
            for p in pools:
                if not p["mint"]:
                    continue
                tok = session.get(Token, p["mint"])
                curve = min(1.0, (p["market_cap_usd"] or 0) / scoring.GRADUATION_MCUSD) if p["market_cap_usd"] else None
                if not tok:
                    try:
                        session.add(Token(address=p["mint"], name=p["name"], ticker=p["symbol"],
                                          pool_address=p["pool"], status="graduated" if p["dex"] != "pump" else "monitoring",
                                          price_usd=p["price_usd"], market_cap_usd=p["market_cap_usd"],
                                          liquidity_usd=p["liquidity_usd"], volume_24h_usd=p["volume_24h_usd"],
                                          curve_progress=curve, created_at=p["created_at"],
                                          discovered_via=f"gecko:{p['dex']}"))
                        session.commit()
                        event("token_found", token=p["mint"], note=f"gecko new pool {p['dex']}")
                    except Exception:
                        session.rollback()
                else:
                    tok.price_usd = tok.price_usd or p["price_usd"]
                    tok.pool_address = tok.pool_address or p["pool"]
                    tok.ticker = tok.ticker or p["symbol"]
                    tok.name = tok.name or p["name"]
            session.commit()
    log("tokens", f"new_tokens scan done", "info")


_crawled_tokens = set()


async def job_bootstrap():
    """Step 1 of the spec: seed candidate wallets from the earliest buyers of the
    newest pump tokens. The evaluation queue takes it from there."""
    from app.sources import provider
    d = CONFIG["discovery"]
    cutoff = utcnow() - timedelta(days=3)
    with SessionLocal() as session:
        toks = (session.query(Token)
                .filter(Token.pool_address != None, Token.created_at >= cutoff)  # noqa: E711
                .order_by(Token.created_at.desc()).limit(6).all())
    fresh = [t for t in toks if t.address not in _crawled_tokens][:3]
    for tok in fresh:
        _crawled_tokens.add(tok.address)
        try:
            buyers = await provider.fetch_pool_early_buyers(tok.pool_address,
                                                            max_buyers=d["early_buyers_per_token_cycle"])
        except Exception as exc:
            log("bootstrap", f"early-buyer crawl failed for {tok.address[:8]}: {exc}", "warn")
            continue
        registered = 0
        for b in buyers:
            if b.get("sol_amount") and b["sol_amount"] < d["min_buy_amount_sol"]:
                continue
            if await discovery.register_wallet(b["wallet"], source="early_buyer",
                                               parent_token=tok.address, generation=0, ts=b.get("ts")):
                registered += 1
        if registered:
            log("bootstrap", f"{tok.ticker or tok.address[:8]}: {registered} early buyers queued")


async def job_price_refresh():
    with SessionLocal() as session:
        mints = [t[0] for t in (session.query(Token.address)
                                .filter(Token.status.in_(["monitoring", "alerted"]))
                                .order_by(Token.discovered_at.desc()).limit(60).all())]
    if not mints:
        heartbeat("price_refresh")
        return
    pairs = await dexscreener.token_pairs(mints)
    with SessionLocal() as session:
        for mint, pair in pairs.items():
            s = dexscreener.summarize(pair)
            tok = session.get(Token, mint)
            if not tok:
                continue
            tok.price_usd = s.get("price_usd") or tok.price_usd
            tok.market_cap_usd = s.get("market_cap_usd") or tok.market_cap_usd
            tok.liquidity_usd = s.get("liquidity_usd") or tok.liquidity_usd
            tok.volume_24h_usd = s.get("volume_24h_usd") or tok.volume_24h_usd
            tok.logo = s.get("logo") or tok.logo
            tok.pool_address = tok.pool_address or s.get("pool")
            if s.get("market_cap_usd"):
                tok.curve_progress = min(1.0, s["market_cap_usd"] / scoring.GRADUATION_MCUSD)
            tok.last_checked = utcnow()
        session.commit()
    heartbeat("price_refresh")


async def job_wallet_monitor():
    """Rotate over qualified wallets: pull their newest transactions, record them,
    then run the accumulation detector."""
    if discovery.backfill_active():
        heartbeat("wallet_monitor")
        return
    monitor_batch = 8
    with SessionLocal() as session:
        wallets = (session.query(Wallet)
                   .filter(Wallet.classification.in_(["tier_a", "tier_b", "tier_c"]))
                   .order_by(Wallet.score.desc())
                   .limit(200).all())
        roster = [w.address for w in wallets]
    if not roster:
        heartbeat("wallet_monitor")
        return
    # round-robin cursor persisted in memory
    global _cursor
    batch = roster[_cursor % len(roster): (_cursor % len(roster)) + monitor_batch]
    _cursor += len(batch)
    known_classes = {}
    with SessionLocal() as session:
        for addr in batch:
            w = session.get(Wallet, addr)
            if w:
                known_classes[addr] = w.classification
    new_txs = 0
    for addr in batch:
        seen_tokens = set()
        try:
            swaps = await __import__("app.sources.provider", fromlist=["fetch_wallet_swaps"]).fetch_wallet_swaps(addr, limit=10)
        except Exception as exc:
            log("monitor", f"fetch failed for {addr[:8]}: {exc}", "warn")
            continue
        with SessionLocal() as session:
            w = session.get(Wallet, addr)
            for s in swaps:
                dup = (session.query(Transaction)
                       .filter(Transaction.wallet == addr, Transaction.tx_hash == s.get("sig"),
                               Transaction.side == s["side"], Transaction.token == s["mint"]).first())
                if dup:
                    continue
                session.add(Transaction(wallet=addr, token=s["mint"], side=s["side"],
                                        token_amount=s["token_amount"], sol_amount=s["sol_amount"],
                                        ts=s["ts"], tx_hash=s.get("sig"),
                                        wallet_class=known_classes.get(addr), source="live"))
                new_txs += 1
                if s["mint"] not in seen_tokens:
                    seen_tokens.add(s["mint"])
                    tok = session.get(Token, s["mint"])
                    if not tok:
                        session.add(Token(address=s["mint"], status="monitoring",
                                          discovered_via=f"wallet_monitor:{addr[:8]}"))
                        event("token_found", token=s["mint"], note=f"tracked wallet buy {addr[:8]}")
                if w:
                    w.last_activity = s["ts"] or utcnow()
            session.commit()
    if new_txs:
        log("monitor", f"recorded {new_txs} new tracked-wallet transactions")
        await accumulation.scan()
    heartbeat("wallet_monitor")


_cursor = 0


async def job_evaluation():
    await discovery.evaluate_pending()
    heartbeat("evaluation")


async def job_recursive():
    result = await discovery.recursive_step()
    if result.get("tokens_investigated"):
        log("discovery", f"recursive crawl: {result}")
    heartbeat("recursive")


async def job_accumulation():
    await accumulation.scan()
    heartbeat("accumulation")


async def job_decay():
    """Re-evaluate qualified wallets on rotation so classifications stay current."""
    with SessionLocal() as session:
        wallets = (session.query(Wallet)
                   .filter(Wallet.classification.in_(["tier_a", "tier_b", "tier_c"]))
                   .order_by(Wallet.last_evaluated.asc().nullsfirst())
                   .limit(6).all())
        addresses = [w.address for w in wallets]
    sol_price = await dexscreener.sol_price()
    for addr in addresses:
        try:
            await discovery.evaluate_wallet(addr, sol_price)
        except Exception as exc:
            log("decay", f"re-evaluation failed for {addr[:8]}: {exc}", "warn")
    heartbeat("decay")


async def job_relationships():
    with SessionLocal() as session:
        wallets = [w[0] for w in session.query(Wallet.address)
                   .filter(Wallet.classification.in_(["tier_a", "tier_b", "tier_c"]),
                           Wallet.funding_wallet == None).limit(10).all()]  # noqa: E711
    if wallets:
        await relationships.build_clusters_for(wallets)
    heartbeat("relationships")


async def job_paper():
    await paper.tick()
    heartbeat("paper_tick")


async def job_social():
    await social.scan()
    heartbeat("social")


async def job_backtest():
    await backtest.run(limit=10)
    heartbeat("backtest")


async def alert_webhook(payload):
    import os
    import httpx
    url = os.environ.get("SIGNAL_WEBHOOK_URL")
    if not url:
        return
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            await client.post(url, json={"type": "smart_money_signal", "signal": payload})
        log("signals", "webhook alert delivered")
    except Exception as exc:
        log("signals", f"webhook failed: {exc}", "warn")


def start():
    intervals = CONFIG["scanner_intervals_seconds"]
    accumulation.on_alert(alert_webhook)
    accumulation.on_alert(lambda payload: log("signals", f"ALERT {payload.get('token_ticker') or payload.get('token')} score {payload.get('score')} wallets {payload.get('wallets_involved')}"))

    def add(name, fn, seconds):
        scheduler.add_job(_wrap, "interval", seconds=seconds, args=[name, fn], id=name, max_instances=1)

    add("new_tokens", job_new_tokens, intervals["new_tokens"])
    add("price_refresh", job_price_refresh, intervals["price_refresh"])
    add("wallet_monitor", job_wallet_monitor, intervals["trade_feed"])
    add("evaluation", job_evaluation, intervals["evaluation"])
    add("recursive", job_recursive, intervals["recursive"])
    add("accumulation", job_accumulation, max(30, intervals["trade_feed"]))
    add("decay", job_decay, intervals["decay"])
    add("relationships", job_relationships, 900)
    add("paper_tick", job_paper, intervals["paper_tick"])
    add("social", job_social, intervals["social"])
    add("backtest", job_backtest, 1800)
    add("bootstrap", job_bootstrap, 240)
    scheduler.start()
    log("scanner", "scheduler started")


def health():
    intervals = CONFIG["scanner_intervals_seconds"]
    out = {}
    for name, seconds in intervals.items():
        hb = HEARTBEATS.get(name)
        if hb:
            age = (utcnow() - datetime.fromisoformat(hb["last_run"])).total_seconds()
            out[name] = {"ok": age < max(seconds * 4, 300), "last_run": hb["last_run"], "age_seconds": round(age)}
    return out
