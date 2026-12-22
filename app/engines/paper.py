"""Paper trading engine: every signal gets a simulated entry; positions are
marked to market and closed by configurable rules."""
from datetime import datetime, timezone

from app.config import CONFIG
from app.db import PaperTrade, SessionLocal, Signal, Token, Transaction, dump_json, utcnow, log
from app.sources import dexscreener


def now():
    return utcnow()


async def open_from_signal(sig):
    cfg = CONFIG["paper_trading"]
    if not cfg.get("enabled"):
        return None
    with SessionLocal() as session:
        open_count = session.query(PaperTrade).filter(PaperTrade.open == True).count()  # noqa: E712
        if open_count >= cfg["max_open_positions"]:
            return None
        token = session.get(Token, sig.token)
        entry = token.price_usd if token and token.price_usd else sig.price_usd
        if not entry or entry <= 0:
            return None
        size = cfg["position_size_usd"]
        gross_tokens = size / entry
        fees = 1 - (cfg["fee_pct_per_side"] + cfg["slippage_pct"]) / 100.0
        trade = PaperTrade(signal_id=sig.id, token=sig.token, size_usd=size, entry_price=entry,
                           tokens_bought=gross_tokens * fees, peak_price=entry)
        session.add(trade)
        session.commit()
        sig.paper_trade_id = trade.id
        sig.outcome = "open"
        session.commit()
        log("paper", f"opened #{trade.id} on {sig.token_ticker or sig.token[:8]} at ${entry:.8f}")
        return trade


async def tick():
    cfg = CONFIG["paper_trading"]
    with SessionLocal() as session:
        open_trades = session.query(PaperTrade).filter(PaperTrade.open == True).all()  # noqa: E712
        mints = list({t.token for t in open_trades})
    if not mints:
        return []
    pairs = await dexscreener.token_pairs(mints)
    closed = []
    with SessionLocal() as session:
        for trade in session.query(PaperTrade).filter(PaperTrade.open == True).all():  # noqa: E712
            pair = pairs.get(trade.token)
            price = dexscreener.summarize(pair).get("price_usd") if pair else None
            if not price:
                continue
            trade.peak_price = max(trade.peak_price or trade.entry_price, price)
            change = (price / trade.entry_price - 1) * 100
            reason = None
            if change >= cfg["take_profit_pct"]:
                reason = "take_profit"
            elif change <= -cfg["stop_loss_pct"]:
                reason = "stop_loss"
            elif (change >= cfg["trailing_activate_pct"]
                  and change <= cfg["trailing_activate_pct"] - cfg["trailing_stop_pct"]):
                reason = "trailing_stop"
            else:
                sells = session.query(Transaction).filter(
                    Transaction.token == trade.token, Transaction.side == "sell",
                    Transaction.wallet_class.in_(["tier_a", "tier_b"]),
                    Transaction.ts >= (trade.entry_ts or now())).count()
                if sells >= cfg["exit_after_n_wallet_sells"]:
                    reason = "smart_money_exit"
            if reason:
                exit_price = price
                gross = trade.tokens_bought * exit_price
                fees = gross * (cfg["fee_pct_per_side"] + cfg["slippage_pct"]) / 100.0
                pnl = gross - fees - trade.size_usd
                trade.exit_price = exit_price
                trade.exit_ts = now()
                trade.exit_reason = reason
                trade.open = False
                trade.pnl_usd = round(pnl, 4)
                trade.pnl_pct = round((exit_price / trade.entry_price - 1) * 100, 2)
                if trade.signal_id:
                    sig = session.get(Signal, trade.signal_id)
                    if sig:
                        sig.outcome = "win" if pnl > 0 else "loss"
                closed.append(trade)
                log("paper", f"closed #{trade.id} ({reason}) pnl ${pnl:.2f} ({trade.pnl_pct}%)")
        session.commit()
    return [dump_json({c.name: getattr(t, c.name) for c in t.__table__.columns}) for t in closed]


def stats():
    with SessionLocal() as session:
        trades = session.query(PaperTrade).all()
    open_t = [t for t in trades if t.open]
    closed_t = [t for t in trades if not t.open]
    wins = [t for t in closed_t if (t.pnl_usd or 0) > 0]
    return {"open": len(open_t), "closed": len(closed_t), "wins": len(wins),
            "losses": len(closed_t) - len(wins),
            "total_pnl": round(sum(t.pnl_usd or 0 for t in closed_t), 2)}
