"""Multi-wallet accumulation detector and signal generation."""
import asyncio
from datetime import datetime, timedelta, timezone

from app.config import CONFIG
from app.db import SessionLocal, Signal, Token, Transaction, Wallet, dump_json, utcnow, event, log
from app.engines import relationships

alert_callbacks = []


def on_alert(fn):
    alert_callbacks.append(fn)


async def qualified_buys_in_window(minutes=None):
    acc = CONFIG["accumulation"]
    minutes = minutes or acc["window_minutes"]
    cutoff = utcnow() - timedelta(minutes=minutes)
    with SessionLocal() as session:
        rows = (session.query(Transaction)
                .filter(Transaction.side == "buy", Transaction.ts >= cutoff,
                        Transaction.wallet_class.in_(["tier_a", "tier_b", "tier_c"]))
                .order_by(Transaction.ts)
                .all())
        return rows


async def scan():
    acc = CONFIG["accumulation"]
    if not acc.get("min_wallets"):
        return []
    rows = await qualified_buys_in_window()
    by_token = {}
    for row in rows:
        by_token.setdefault(row.token, []).append(row)
    signals = []
    for mint, txs in by_token.items():
        wallets = [t.wallet for t in txs]
        if acc.get("require_independence"):
            independent = relationships.dedupe_independent(wallets)
        else:
            independent = list(dict.fromkeys(wallets))
        counts = {"tier_a": 0, "tier_b": 0, "tier_c": 0}
        for t in txs:
            if t.wallet in independent and t.wallet_class in counts:
                counts[t.wallet_class] += 1
        total = sum(counts.values())
        if total < acc["min_wallets"] or counts["tier_a"] < acc.get("min_tier_a_wallets", 0):
            continue
        combined = sum(t.usd_amount or 0 for t in txs if t.wallet in independent)
        if combined < acc.get("min_combined_usd", 0):
            continue
        weights = {"tier_a": acc["tier_weight_a"], "tier_b": acc["tier_b"], "tier_c": acc["tier_weight_c"]}
        weights = {"tier_a": acc["tier_weight_a"], "tier_b": acc["tier_weight_b"], "tier_c": acc["tier_weight_c"]}
        score = sum(weights.get(t.wallet_class, 0) for t in txs if t.wallet in independent)
        if score < acc.get("min_score_to_alert", 0):
            continue
        ts_list = sorted([t.ts for t in txs if t.ts])
        spread = int((ts_list[-1] - ts_list[0]).total_seconds()) if len(ts_list) > 1 else 0
        with SessionLocal() as session:
            token = session.get(Token, mint)
            recent = (session.query(Signal)
                      .filter(Signal.token == mint, Signal.created_at >= utcnow() - timedelta(minutes=acc["cooldown_minutes_per_token"]))
                      .first())
            selling = session.query(Transaction).filter(
                Transaction.token == mint, Transaction.side == "sell",
                Transaction.wallet_class.in_(["tier_a", "tier_b"]),
                Transaction.ts >= utcnow() - timedelta(minutes=acc["window_minutes"])).count() > 0
            if recent:
                continue
            sig = Signal(
                token=mint, token_name=token.name if token else None, token_ticker=token.ticker if token else None,
                price_usd=token.price_usd if token else None, market_cap_usd=token.market_cap_usd if token else None,
                liquidity_usd=token.liquidity_usd if token else None, curve_progress=token.curve_progress if token else None,
                wallets_involved=total, tier_a_count=counts["tier_a"], tier_b_count=counts["tier_b"], tier_c_count=counts["tier_c"],
                combined_buy_usd=round(combined, 2), window_minutes=acc["window_minutes"], time_spread_seconds=spread,
                score=round(score, 2), selling_started=selling,
                purchase_details=[{"wallet": t.wallet, "wallet_class": t.wallet_class, "usd": round(t.usd_amount or 0, 2),
                                   "sol": round(t.sol_amount or 0, 3), "ts": t.ts.isoformat() if t.ts else None} for t in txs if t.wallet in independent],
                notes="accumulation trigger")
            session.add(sig)
            session.commit()
            signals.append(sig)
            event("signal_created", token=mint, note=f"{total} wallets, score {sig.score}, ${combined:.0f}")
            log("accumulation", f"signal #{sig.id} for {sig.token_ticker or mint[:8]}: {total} qualified wallets, score {sig.score}", "info")
    for sig in signals:
        for cb in alert_callbacks:
            try:
                asyncio.get_event_loop().create_task(cb(dump_json(_as_dict(sig))))
            except Exception as exc:
                log("accumulation", f"alert callback failed: {exc}", "warn")
    return signals


def _as_dict(sig):
    return {c.name: getattr(sig, c.name) for c in sig.__table__.columns}
