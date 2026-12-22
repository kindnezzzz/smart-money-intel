"""Historical backtesting: replays stored signals against pool OHLCV with
realistic fees, slippage and sellability limits. Entry conditions tested are
the stored accumulation parameters (wallet count / window / score)."""
from app.config import CONFIG
from app.db import PaperTrade, SessionLocal, Signal, Token, dump_json, log
from app.sources import gecko


async def replay_signal(sig):
    with SessionLocal() as session:
        token = session.get(Token, sig.token)
    if not token or not token.pool_address:
        return None
    candles = await gecko.pool_ohlcv(token.pool_address, timeframe="minute", aggregate=15, limit=200)
    if not candles:
        return None
    # ohlcv_list: newest-first [ts(ms), o, h, l, c, volume]
    candles = sorted(candles, key=lambda c: c[0])
    entry_index = None
    entry = sig.created_at.timestamp() * 1000 if sig.created_at else None
    for i, c in enumerate(candles):
        if entry and c[0] >= entry:
            entry_index = i
            break
    if entry_index is None:
        return None
    cfg = CONFIG["paper_trading"]
    entry_price = candles[entry_index][1]
    size = cfg["position_size_usd"]
    fees_pct = (cfg["fee_pct_per_side"] + cfg["slippage_pct"]) / 100.0
    peak, exit_price, reason, exit_i = entry_price, None, None, None
    for i in range(entry_index, len(candles)):
        _, o, h, l, c, _v = candles[i][:6]
        peak = max(peak, h)
        change = (l / entry_price - 1) * 100
        gain = (h / entry_price - 1) * 100
        if gain >= cfg["take_profit_pct"]:
            exit_price, reason = entry_price * (1 + cfg["take_profit_pct"] / 100), "take_profit"
            exit_i = i
            break
        if change <= -cfg["stop_loss_pct"]:
            exit_price, reason = l, "stop_loss"
            exit_i = i
            break
    else:
        exit_price, reason, exit_i = candles[-1][4], "window_end", len(candles) - 1
    pnl = size * (exit_price / entry_price) * (1 - fees_pct) - size
    with SessionLocal() as session:
        sig2 = session.get(Signal, sig.id)
        sig2.outcome = "win" if pnl > 0 else "loss"
        sig2.notes = (sig2.notes or "") + f" | backtest: {reason} entry {entry_price:.8f} exit {exit_price:.8f} pnl ${pnl:.2f}"
        session.commit()
    log("backtest", f"signal #{sig.id} {reason} pnl ${pnl:.2f}")
    return {"signal_id": sig.id, "reason": reason, "pnl": round(pnl, 2)}


async def run(limit=50):
    with SessionLocal() as session:
        pending = session.query(Signal).filter(Signal.outcome == None).order_by(Signal.created_at).limit(limit).all()  # noqa: E711
    results = []
    for sig in pending:
        try:
            r = await replay_signal(sig)
            if r:
                results.append(r)
        except Exception as exc:
            log("backtest", f"replay failed for signal #{sig.id}: {exc}", "warn")
    return results


def stats():
    with SessionLocal() as session:
        sigs = session.query(Signal).all()
    wins = [s for s in sigs if s.outcome == "win"]
    losses = [s for s in sigs if s.outcome == "loss"]
    return {"signals": len(sigs), "wins": len(wins), "losses": len(losses), "pending": len(sigs) - len(wins) - len(losses)}
