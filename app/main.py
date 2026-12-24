"""FastAPI app: dark trading-intelligence dashboard + health endpoint."""
import os
from collections import Counter
from datetime import datetime, timedelta, timezone

import asyncio
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import func

from app.config import CONFIG, load_config
from app.db import (DiscoveryEvent, PaperTrade, SessionLocal, Signal, SocialItem,
                    SystemLog, Token, Transaction, Wallet, dump_json, utcnow, init_db, log)
from app.engines import accumulation, backtest, discovery, paper, social
from app.scanners import health as scanner_health, start as start_scanners
from app.sources import provider

init_db()
app = FastAPI(title="Smart Money Intelligence", docs_url=None, redoc_url=None)
templates = Jinja2Templates(directory="templates")
app.mount("/static", StaticFiles(directory="static"), name="static")


def q(scalar_query):
    with SessionLocal() as session:
        return scalar_query(session)


def short(addr, n=4):
    return f"{addr[:n]}…{addr[-4:]}" if addr and len(addr) > 2 * n + 2 else addr


templates.env.globals["short"] = short
templates.env.globals["getattr"] = getattr


def fmt_age(dt):
    if not dt:
        return "—"
    delta = (utcnow() - dt).total_seconds()
    if delta < 90:
        return "just now"
    if delta < 3600:
        return f"{int(delta // 60)}m ago"
    if delta < 86400:
        return f"{int(delta // 3600)}h ago"
    return f"{int(delta // 86400)}d ago"


templates.env.globals["age"] = fmt_age
templates.env.filters["short"] = short
templates.env.filters["age"] = fmt_age


def _tiers(session):
    return {cls: session.query(Wallet).filter(Wallet.classification == cls).count()
            for cls in ("tier_a", "tier_b", "tier_c", "rejected", "pending")}


@app.on_event("startup")
async def startup():
    start_scanners()


_helius_check_cache = {"ok": None, "at": 0.0}


async def _helius_key_ok():
    """True when the configured HELIUS_API_KEY is accepted by the Helius API."""
    import time as _time
    from app.sources import helius as helius_mod
    if not helius_mod.KEY:
        return None
    now = _time.monotonic()
    if _helius_check_cache["ok"] is not None and now - _helius_check_cache["at"] < 600:
        return _helius_check_cache["ok"]
    try:
        r = await helius_mod.client.get(
            f"{helius_mod.BASE}/addresses/So11111111111111111111111111111111111111112/transactions",
            params={"api-key": helius_mod.KEY, "limit": 1})
        ok = bool(r and r.status_code == 200)
    except Exception:
        ok = False
    _helius_check_cache.update(ok=ok, at=now)
    return ok


@app.get("/health")
async def health():
    loops = scanner_health()
    with SessionLocal() as session:
        last_log = session.query(SystemLog).order_by(SystemLog.ts.desc()).first()
        tokens = session.query(Token).count()
        wallets = session.query(Wallet).count()
    return {
        "status": "ok" if all(v["ok"] for v in loops.values()) else "degraded",
        "service": "smart-money-intel",
        "wallets": wallets, "tokens": tokens,
        "loops": loops,
        "last_log": last_log.message if last_log else None,
        "helius": provider.helius_enabled(), "helius_key_ok": await _helius_key_ok(),
        "x_api": social.configured(),
    }


@app.get("/", response_class=HTMLResponse)
async def overview(request: Request):
    with SessionLocal() as session:
        tiers = _tiers(session)
        stats = {
            "wallets": sum(tiers.values()),
            "qualified": tiers["tier_a"] + tiers["tier_b"] + tiers["tier_c"],
            "tiers": tiers,
            "tokens": session.query(Token).count(),
            "tokens_monitored": session.query(Token).filter(Token.status.in_(["monitoring", "alerted"])).count(),
            "txs": session.query(Transaction).count(),
            "buys": session.query(Transaction).filter(Transaction.side == "buy").count(),
            "sells": session.query(Transaction).filter(Transaction.side == "sell").count(),
            "signals": session.query(Signal).count(),
            "signal_wins": session.query(Signal).filter(Signal.outcome == "win").count(),
            "signal_losses": session.query(Signal).filter(Signal.outcome == "loss").count(),
        }
        recent_signals = (session.query(Signal).order_by(Signal.created_at.desc()).limit(8).all())
        hot = (session.query(Token).filter(Token.qualified_buyers > 0).order_by(Token.qualified_buyers.desc()).limit(6).all())
        recent_txs = (session.query(Transaction).order_by(Transaction.ts.desc()).limit(12).all())
        chart = session.query(func.date(Signal.created_at), func.count(Signal.id)).group_by(func.date(Signal.created_at)).all()
    pstats, bstats = paper.stats(), backtest.stats()
    return templates.TemplateResponse("overview.html", {"request": request, "stats": stats,
        "recent_signals": recent_signals, "hot": hot, "recent_txs": recent_txs,
        "chart": chart, "paper": pstats, "backtest": bstats, "loops": scanner_health(),
        "discovery": discovery.stats()})


@app.get("/wallets", response_class=HTMLResponse)
async def wallets_page(request: Request, cls: str = "", search: str = ""):
    with SessionLocal() as session:
        query = session.query(Wallet).order_by(Wallet.score.desc())
        if cls:
            query = query.filter(Wallet.classification == cls)
        if search:
            query = query.filter(Wallet.address.ilike(f"%{search}%"))
        rows = query.limit(300).all()
    return templates.TemplateResponse("list.html", {"request": request, "title": "Smart Money Wallets",
        "columns": [("address", "Wallet", "wallet"), ("classification", "Class", "badge"),
                    ("score", "Score", "num"), ("realized_pnl_7d", "PnL 7d", "money"),
                    ("realized_pnl_14d", "PnL 14d", "money"), ("realized_pnl_30d", "PnL 30d", "money"),
                    ("win_rate_30d", "Win rate", "pct"), ("profit_factor_30d", "PF", "num"),
                    ("trades_30d", "Trades", "num"), ("last_evaluated", "Evaluated", "age"),
                    ("source", "Source", "text")],
        "rows": rows, "entity": "wallets", "filters": cls, "search": search})


@app.get("/wallets/{address}", response_class=HTMLResponse)
async def wallet_detail(request: Request, address: str):
    with SessionLocal() as session:
        w = session.get(Wallet, address)
        txs = (session.query(Transaction).filter(Transaction.wallet == address)
               .order_by(Transaction.ts.desc()).limit(60).all())
        events = (session.query(DiscoveryEvent).filter(DiscoveryEvent.wallet == address)
                  .order_by(DiscoveryEvent.ts.desc()).limit(15).all())
    return templates.TemplateResponse("wallet_detail.html", {"request": request, "w": w, "txs": txs, "events": events})


@app.get("/tokens", response_class=HTMLResponse)
async def tokens_page(request: Request, search: str = ""):
    with SessionLocal() as session:
        query = session.query(Token).order_by(Token.discovered_at.desc())
        if search:
            like = f"%{search}%"
            query = query.filter((Token.name.ilike(like)) | (Token.ticker.ilike(like)) | (Token.address.ilike(like)))
        rows = query.limit(300).all()
    return templates.TemplateResponse("list.html", {"request": request, "title": "Tokens",
        "columns": [("logo", "", "logo"), ("ticker", "Ticker", "token"), ("name", "Name", "text"),
                    ("price_usd", "Price", "money8"), ("market_cap_usd", "Mcap", "money"),
                    ("liquidity_usd", "Liquidity", "money"), ("curve_progress", "Curve", "pct"),
                    ("qualified_buyers", "SM wallets", "num"), ("status", "Status", "badge"),
                    ("discovered_at", "Found", "age")],
        "rows": rows, "entity": "tokens", "search": search, "filters": ""})


@app.get("/tokens/{address}", response_class=HTMLResponse)
async def token_detail(request: Request, address: str):
    with SessionLocal() as session:
        t = session.get(Token, address)
        txs = (session.query(Transaction).filter(Transaction.token == address)
               .order_by(Transaction.ts.desc()).limit(60).all())
        sigs = (session.query(Signal).filter(Signal.token == address)
                .order_by(Signal.created_at.desc()).limit(10).all())
    return templates.TemplateResponse("token_detail.html", {"request": request, "t": t, "txs": txs, "sigs": sigs})


@app.get("/transactions", response_class=HTMLResponse)
async def transactions_page(request: Request, side: str = ""):
    with SessionLocal() as session:
        query = session.query(Transaction).order_by(Transaction.ts.desc())
        if side in ("buy", "sell"):
            query = query.filter(Transaction.side == side)
        rows = query.limit(300).all()
    return templates.TemplateResponse("list.html", {"request": request, "title": "Wallet Transactions",
        "columns": [("ts", "Time", "age"), ("wallet", "Wallet", "wallet"), ("token", "Token", "token"),
                    ("side", "Side", "side"), ("token_amount", "Qty", "num"), ("sol_amount", "SOL", "num"),
                    ("wallet_class", "Class", "badge"), ("source", "Source", "text")],
        "rows": rows, "entity": "transactions", "filters": side, "search": ""})


@app.get("/accumulation", response_class=HTMLResponse)
async def accumulation_page(request: Request):
    with SessionLocal() as session:
        sigs = session.query(Signal).order_by(Signal.created_at.desc()).limit(50).all()
    return templates.TemplateResponse("list.html", {"request": request, "title": "Smart Money Accumulation",
        "columns": [("token_ticker", "Token", "token"), ("created_at", "Detected", "age"),
                    ("wallets_involved", "Wallets", "num"), ("tier_a_count", "Tier A", "num"),
                    ("tier_b_count", "Tier B", "num"), ("combined_buy_usd", "Volume", "money"),
                    ("score", "Score", "num"), ("market_cap_usd", "Mcap", "money"),
                    ("price_usd", "Price", "money8"), ("outcome", "Outcome", "badge")],
        "rows": sigs, "entity": "accumulation", "filters": "", "search": ""})


@app.get("/discovery", response_class=HTMLResponse)
async def discovery_page(request: Request):
    stats = discovery.stats()
    with SessionLocal() as session:
        events = session.query(DiscoveryEvent).order_by(DiscoveryEvent.ts.desc()).limit(80).all()
    return templates.TemplateResponse("discovery.html", {"request": request, "stats": stats, "events": events})


@app.get("/signals", response_class=HTMLResponse)
async def signals_page(request: Request):
    with SessionLocal() as session:
        sigs = session.query(Signal).order_by(Signal.created_at.desc()).limit(50).all()
        trades = session.query(PaperTrade).order_by(PaperTrade.id.desc()).limit(50).all()
    return templates.TemplateResponse("signals.html", {"request": request, "sigs": sigs, "trades": trades, "paper": paper.stats()})


@app.get("/social", response_class=HTMLResponse)
async def social_page(request: Request):
    s = social.stats()
    with SessionLocal() as session:
        items = session.query(SocialItem).order_by(SocialItem.ts.desc()).limit(80).all()
    return templates.TemplateResponse("list.html", {"request": request, "title": "Social Intelligence (Twitter/X)",
        "columns": [("ts", "Time", "age"), ("kind", "Kind", "text"), ("token", "Token", "token"),
                    ("text", "Post", "text"), ("social_score", "Score", "num"), ("source", "Source", "text")],
        "rows": items, "entity": "social", "filters": "", "search": "", "banner":
        (None if s["live"] else "Twitter/X module is dormant: an X API bearer token is required (X_BEARER_TOKEN). On-chain intelligence continues running without it.")})


@app.get("/logs", response_class=HTMLResponse)
async def logs_page(request: Request):
    with SessionLocal() as session:
        rows = session.query(SystemLog).order_by(SystemLog.ts.desc()).limit(200).all()
    return templates.TemplateResponse("list.html", {"request": request, "title": "System Activity & Logs",
        "columns": [("ts", "Time", "age"), ("level", "Level", "badge"), ("component", "Component", "text"),
                    ("message", "Message", "text")],
        "rows": rows, "entity": "logs", "filters": "", "search": "", "loops": scanner_health()})


_backfill_task = None


@app.post("/admin/backfill")
async def start_backfill(resume: bool = False):
    """One-time rebuild: refetch wallet history with the fixed swap parser and rescore.
    resume=true continues the last run, skipping wallets already rebuilt."""
    global _backfill_task
    _backfill_task = asyncio.create_task(discovery.backfill_all(resume=resume))
    return {"started": True, "resume": resume, "status": discovery.backfill_status()}




@app.get("/admin/helius_probe")
async def helius_probe(wallet: str = "3wySUKHiD15kUD7sunNe1FQpogv2FK7Tw7TzSJyC9Ft8", limit: int = 100):
    """Times a direct Helius wallet fetch so slowness or failures show up as data."""
    import time as _time
    from app.sources import helius as helius_mod
    if not helius_mod.KEY:
        return {"helius": False}
    t0 = _time.monotonic()
    r = await helius_mod.client.get(
        f"{helius_mod.BASE}/addresses/{wallet}/transactions",
        params={"api-key": helius_mod.KEY, "limit": min(limit, 100)})
    t1 = _time.monotonic()
    count = 0
    swaps = 0
    sample = []
    if r is not None and r.status_code == 200:
        try:
            txs = r.json()
            count = len(txs)
            for tx in txs:
                swaps += len(helius_mod._swaps_from_tx(tx, wallet, None))
            for tx in txs[:3]:
                ev = (tx.get("events") or {})
                swap = ev.get("swap") or {}
                sample.append({
                    "type": tx.get("type"),
                    "has_swap_event": bool(swap),
                    "nativeInput": swap.get("nativeInput"),
                    "nativeOutput": swap.get("nativeOutput"),
                    "tokenInputs": [(t.get("mint", "")[:6], t.get("rawAmount"), t.get("decimals"))
                                    for t in (swap.get("tokenInputs") or [])][:4],
                    "tokenOutputs": [(t.get("mint", "")[:6], t.get("rawAmount"), t.get("decimals"))
                                     for t in (swap.get("tokenOutputs") or [])][:4],
                    "tokenTransferCount": len(tx.get("tokenTransfers") or []),
                    "firstTokenTransfer": (tx.get("tokenTransfers") or [{}])[0],
                    "nativeTransferCount": len(tx.get("nativeTransfers") or []),
                    "eventsKeys": sorted(ev.keys()),
                })
        except Exception as exc:
            return {"helius": True, "status": r.status_code, "fetch_s": round(t1 - t0, 1),
                    "parse_error": str(exc)[:200]}
    return {"helius": True, "status": getattr(r, "status_code", None), "fetch_s": round(t1 - t0, 1),
            "txs": count, "swaps": swaps, "sample": sample}


@app.get("/admin/backfill_status")
async def backfill_status():
    return discovery.backfill_status()


@app.post("/admin/recalculate")
async def recalculate():
    load_config()
    with SessionLocal() as session:
        wallets = session.query(Wallet.address).filter(Wallet.evaluation_status == "evaluated").all()
    n = 0
    from app.sources import dexscreener as ds
    sol_price = await ds.sol_price()
    for (addr,) in wallets:
        try:
            await discovery.evaluate_wallet(addr, sol_price)
            n += 1
        except Exception:
            pass
    log("admin", f"recalculated {n} wallets against current config")
    return {"recalculated": n}


@app.get("/api/stats")
async def api_stats():
    with SessionLocal() as session:
        tiers = _tiers(session)
    return {"tiers": tiers, "paper": paper.stats(), "backtest": backtest.stats(),
            "discovery": discovery.stats(), "social": social.stats(), "loops": scanner_health()}
