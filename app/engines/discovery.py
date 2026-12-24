"""Recursive wallet discovery: qualification queue, recursive early-buyer crawling."""
import asyncio
import time
from datetime import datetime, timedelta, timezone

from app.config import CONFIG
from app.db import DiscoveryEvent, SessionLocal, Token, Transaction, Wallet, event, log, utcnow
from app.engines import scoring
from app.engines.scoring import _epoch
from app.sources import dexscreener, provider

_seen_wallets = set()
_eval_queue = asyncio.Queue()
_evaluating = set()


def now():
    return utcnow()


async def register_wallet(wallet, source, parent_wallet=None, parent_token=None, generation=0, ts=None):
    if not wallet or wallet in _seen_wallets:
        return False
    _seen_wallets.add(wallet)
    with SessionLocal() as session:
        exists = session.get(Wallet, wallet)
        if exists:
            exists.last_seen = now()
            session.commit()
            return False
        session.add(Wallet(address=wallet, classification="pending", source=source,
                           parent_wallet=parent_wallet, parent_token=parent_token,
                           generation=generation or 0, first_seen=ts or now(), last_seen=now(),
                           evaluation_status="pending"))
        session.commit()
    event("wallet_found", wallet=wallet, parent=parent_wallet, token=parent_token,
          generation=generation, note=source)
    try:
        _eval_queue.put_nowait(wallet)
    except Exception:
        pass
    return True


def _db_pending_candidates(limit):
    """Wallets waiting for evaluation straight from the DB, oldest first.

    Covers wallets whose queue entries were lost on restart and any backlog
    the in-memory queue never saw.
    """
    with SessionLocal() as session:
        rows = (session.query(Wallet)
                .filter(Wallet.evaluation_status.in_(["pending", "failed"]))
                .order_by(Wallet.last_evaluated.asc().nullsfirst())
                .limit(limit).all())
        return [r.address for r in rows]


async def evaluate_pending(max_wallets=None):
    if _backfill_status.get("running"):
        return []
    d = CONFIG["discovery"]
    max_wallets = max_wallets or d["wallets_evaluated_per_cycle"]
    sol_price = await dexscreener.sol_price()
    evaluated = []
    candidates = []
    while len(candidates) < max_wallets:
        try:
            candidates.append(_eval_queue.get_nowait())
        except asyncio.QueueEmpty:
            break
    if len(candidates) < max_wallets:
        candidates += [w for w in _db_pending_candidates(max_wallets - len(candidates))
                       if w not in candidates]
    for wallet in candidates:
        if wallet in _evaluating:
            continue
        _evaluating.add(wallet)
        try:
            metrics = await evaluate_wallet(wallet, sol_price)
            if metrics:
                evaluated.append((wallet, metrics))
        except Exception as exc:
            log("discovery", f"evaluation failed for {str(wallet)[:8]}: {exc}", "warn")
            with SessionLocal() as session:
                row = session.get(Wallet, wallet)
                if row:
                    row.evaluation_status = "failed"
                    session.commit()
        finally:
            _evaluating.discard(wallet)
    return evaluated


async def evaluate_wallet(wallet, sol_price):
    d = CONFIG["discovery"]
    swaps = await provider.fetch_wallet_swaps(wallet, limit=d["wallet_history_tx_limit"])
    return await asyncio.to_thread(_persist_evaluation, wallet, swaps, sol_price)


def _persist_evaluation(wallet, swaps, sol_price):
    with SessionLocal() as session:
        row = session.get(Wallet, wallet)
        if not row:
            return None
        births = {}
        mints = list({swap["mint"] for swap in swaps if swap.get("mint")})
        toks = {}
        if mints:
            toks = {t.address: t for t in session.query(Token).filter(Token.address.in_(mints)).all()}
        for swap in swaps:
            tok = toks.get(swap["mint"])
            if tok and tok.created_at:
                births[swap["mint"]] = _epoch(tok.created_at)
        now_ts = now().timestamp()
        metrics = scoring.evaluate_wallet(swaps, births, sol_price or 0.0, now_ts)
        existing = set()
        for (th, mint, side,) in (session.query(Transaction.tx_hash, Transaction.token, Transaction.side)
                                  .filter(Transaction.wallet == wallet,
                                          Transaction.tx_hash.isnot(None)).all()):
            existing.add((th, mint, side))
        for swap in swaps:
            sig = swap.get("sig")
            if sig and (sig, swap["mint"], swap["side"]) in existing:
                continue
            session.add(Transaction(wallet=wallet, token=swap["mint"], side=swap["side"],
                                    token_amount=swap["token_amount"], sol_amount=swap["sol_amount"],
                                    ts=swap["ts"], tx_hash=sig,
                                    wallet_class=metrics["classification"], source="history"))
        row.classification = metrics["classification"]
        row.score = metrics["score"]
        row.score_7d = metrics["score_parts"]["s7"]
        row.score_14d = metrics["score_parts"]["s14"]
        row.score_30d = metrics["score_parts"]["s30"]
        for days in (7, 14, 30):
            m = metrics[str(days)]
            setattr(row, f"realized_pnl_{days}d", m["realized_pnl_usd"])
            setattr(row, f"win_rate_{days}d", m["win_rate"])
            setattr(row, f"profit_factor_{days}d", m["profit_factor"])
            setattr(row, f"trades_{days}d", m["trades"])
        row.avg_roi_30d = metrics["30"]["avg_roi"]
        row.median_roi_30d = metrics["30"]["median_roi"]
        row.max_drawdown_pct = metrics["30"]["max_drawdown_pct"]
        row.consistency = metrics["30"]["consistency"]
        row.early_entry_score = metrics["30"]["early_entry"] if metrics["30"]["early_entry"] is not None else 0.0
        row.exit_score = metrics["30"]["exit_quality"] if metrics["30"]["exit_quality"] is not None else 0.0
        row.total_buys = len([s for s in swaps if s["side"] == "buy"])
        row.total_sells = len([s for s in swaps if s["side"] == "sell"])
        row.volume_usd = sum(s["sol_amount"] for s in swaps) * (sol_price or 0)
        row.last_evaluated = now()
        row.evaluation_status = "evaluated"
        row.flags = sorted(set((metrics.get("flags") or []) + list(row.flags or [])))
        session.commit()
        cls = metrics["classification"]
        event("wallet_evaluated" if cls != "rejected" else "wallet_rejected",
              wallet=wallet, note=f"{cls} score {metrics['score']} pnl30 ${metrics['30']['realized_pnl_usd']:.0f}")
        return metrics


async def recursive_step():
    """For qualified wallets, re-crawl the earliest buyers of their profitable tokens."""
    d = CONFIG["discovery"]
    with SessionLocal() as session:
        qualified = session.query(Wallet).filter(
            Wallet.classification.in_(["tier_a", "tier_b", "tier_c"]),
            Wallet.generation < d["max_generation_depth"]).all()
    parents, tokens_investigated = 0, 0
    for w in qualified[:15]:
        with SessionLocal() as session:
            sells = (session.query(Transaction)
                     .filter(Transaction.wallet == w.address, Transaction.side == "sell")
                     .order_by(Transaction.ts.desc()).limit(20).all())
            good_tokens = []
            for sell in sells:
                buy = (session.query(Transaction)
                       .filter(Transaction.wallet == w.address, Transaction.token == sell.token,
                               Transaction.side == "buy")
                       .order_by(Transaction.ts).first())
                if buy and (sell.sol_amount or 0) > (buy.sol_amount or 0) * 1.3:
                    good_tokens.append((sell.token, buy))
        for token, _buy in good_tokens[:3]:
            with SessionLocal() as session:
                tok = session.get(Token, token)
            if not tok or not tok.pool_address:
                continue
            tokens_investigated += 1
            buyers = await provider.fetch_pool_early_buyers(tok.pool_address,
                                                            max_buyers=d["early_buyers_per_token_cycle"])
            for b in buyers[: d["max_children_per_token"]]:
                if b.get("sol_amount") and b["sol_amount"] < d["min_buy_amount_sol"]:
                    continue
                await register_wallet(b["wallet"], source="recursive", parent_wallet=w.address,
                                      parent_token=token, generation=w.generation + 1, ts=b.get("ts"))
            if buyers:
                event("token_investigated", wallet=w.address, token=token,
                      note=f"{len(buyers)} early buyers queued")
        parents += 1
        if tokens_investigated >= 5:
            break
    return {"wallets_crawled": parents, "tokens_investigated": tokens_investigated}


def stats():
    day_start = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    week_start = day_start - timedelta(days=7)
    with SessionLocal() as session:
        total = session.query(Wallet).count()
        counts = {}
        for cls in ("tier_a", "tier_b", "tier_c", "rejected", "pending"):
            counts[cls] = session.query(Wallet).filter(Wallet.classification == cls).count()
        new_today = session.query(Wallet).filter(Wallet.first_seen >= day_start).count()
        new_week = session.query(Wallet).filter(Wallet.first_seen >= week_start).count()
        qualified = counts["tier_a"] + counts["tier_b"] + counts["tier_c"]
        rejected = counts["rejected"]
        gens = len({g for (g,) in session.query(Wallet.generation).distinct().all()})
        tokens_investigated = session.query(DiscoveryEvent).filter(
            DiscoveryEvent.kind == "token_investigated").count()
        buyers_identified = session.query(DiscoveryEvent).filter(
            DiscoveryEvent.kind == "token_investigated").count()
    return {"total": total, "pending": counts["pending"], "tier_a": counts["tier_a"],
            "tier_b": counts["tier_b"], "tier_c": counts["tier_c"], "rejected": rejected,
            "qualified": qualified, "new_today": new_today, "new_week": new_week,
            "generations": gens, "tokens_investigated": tokens_investigated,
            "buyers_identified": buyers_identified}

# ---------------- PnL backfill (one-time rebuild after the swap-parser fix) ----------------

_backfill_status = {"running": False, "done": 0, "total": 0, "started": None, "finished": None,
                    "errors": 0, "wallets_with_trips": 0}


def backfill_active():
    return bool(_backfill_status.get("running"))


def backfill_status():
    return dict(_backfill_status)


_backfill_task = None
_backfill_last_started = None


async def backfill_all(resume: bool = False):
    """Rebuild every wallet's history with real SOL legs, then rescore.
    resume=True skips wallets evaluated in the last 6 hours, so a run killed
    by a deploy or restart picks up where it left off."""
    import time as _time
    from datetime import timedelta
    from app.sources import dexscreener as _ds
    global _backfill_status, _backfill_last_started
    if _backfill_status["running"]:
        return _backfill_status
    log("backfill", f"backfill starting (resume={resume})", "info")
    _backfill_last_started = now().isoformat()
    _backfill_status.update({"running": True, "done": 0, "total": 0, "errors": 0,
                             "wallets_with_trips": 0, "started": _backfill_last_started,
                             "finished": None})
    try:
        try:
            sol_price = await _ds.sol_price() or 0.0
        except Exception as exc:
            log("backfill", f"sol_price failed, using 0: {exc}", "warn")
            sol_price = 0.0
        with SessionLocal() as session:
            q = session.query(Wallet.address)
            if resume:
                cutoff = now() - timedelta(hours=6)
                q = q.filter(or_(Wallet.last_evaluated == None,  # noqa: E711
                                 Wallet.last_evaluated < cutoff))
            addrs = [a for (a,) in q.all()]
        log("backfill", f"{len(addrs)} wallets queued", "info")
        _backfill_status["total"] = len(addrs)
        limit = CONFIG["discovery"]["wallet_history_tx_limit"]
        t_run = time.monotonic()
        slow_worst = 0.0

        def _do_one(addr):
            async def _inner():
                t0 = time.monotonic()
                nonlocal slow_worst
                swaps = []
                try:
                    try:
                        swaps = await asyncio.wait_for(provider.fetch_wallet_swaps(addr, limit=limit), timeout=150)
                    except asyncio.TimeoutError:
                        swaps = []
                        log("backfill", f"{addr[:8]}: fetch timed out after 150s", "warn")
                    with SessionLocal() as session:
                        session.query(Transaction).filter(Transaction.wallet == addr,
                                                          Transaction.source == "history").delete()
                        session.commit()
                    await asyncio.wait_for(asyncio.to_thread(_persist_evaluation, addr, swaps or [], sol_price),
                                           timeout=180)
                    if swaps:
                        _backfill_status["wallets_with_trips"] += 1
                except Exception as exc:
                    _backfill_status["errors"] += 1
                    log("backfill", f"{addr[:8]}: {exc}", "warn")
                finally:
                    took = time.monotonic() - t0
                    if took > slow_worst:
                        slow_worst = took
            return _inner

        BATCH = 3
        done_total = 0
        for start in range(0, len(addrs), BATCH):
            chunk = addrs[start:start + BATCH]
            await asyncio.gather(*[_do_one(a)() for a in chunk])
            done_total += len(chunk)
            _backfill_status["done"] = done_total
            if done_total % 25 < BATCH:
                rate = (time.monotonic() - t_run) / max(done_total, 1)
                log("backfill", f"progress {done_total}/{len(addrs)} avg {rate:.1f}s/wallet worst {slow_worst:.1f}s "
                                f"errors {_backfill_status['errors']}")
        _backfill_status["running"] = False
        _backfill_status["finished"] = now().isoformat()
        log("admin", f"backfill complete: {len(addrs)} wallets, {_backfill_status['errors']} errors")
    except Exception as exc:
        _backfill_status["running"] = False
        _backfill_status["finished"] = now().isoformat()
        _backfill_status["errors"] += 1
        log("backfill", f"backfill crashed: {type(exc).__name__}: {exc}", "warn")
        raise
    return _backfill_status
