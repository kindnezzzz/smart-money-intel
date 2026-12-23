"""Wallet profitability engine: metrics per 7/14/30-day window, composite score,
tier classification and decay. All thresholds come from app.config.CONFIG."""
import math
import statistics
from collections import defaultdict
from datetime import timezone

from app.config import CONFIG

GRADUATION_MCUSD = 69000.0  # pump.fun bonding curve completes near $69k market cap


def _epoch(dt):
    if dt is None:
        return 0.0
    if isinstance(dt, (int, float)):
        return float(dt)
    if getattr(dt, "tzinfo", None) is None:
        return dt.replace(tzinfo=timezone.utc).timestamp()
    return dt.timestamp()


def _window_trips(round_trips, now_ts, days):
    cut = now_ts - days * 86400
    return [rt for rt in round_trips if _epoch(rt["exit_ts"]) >= cut]


def compute_round_trips(swaps):
    """FIFO round trips per (wallet, mint). swaps: [{mint, side, token_amount,
    sol_amount, ts, ...}] Returns round trips with pnl in SOL."""
    lots = defaultdict(list)
    trips = []
    for s in sorted(swaps, key=lambda x: _epoch(x["ts"])):
        mint, side, amt = s["mint"], s["side"], float(s["token_amount"] or 0)
        if amt <= 0:
            continue
        if side == "buy":
            # cost basis per token: sol spent / tokens received
            unit = float(s["sol_amount"] or 0) / amt
            lots[mint].append({"qty": amt, "unit": unit, "ts": s["ts"]})
        else:
            remaining = amt
            cost, qty_used, entry_ts = 0.0, 0.0, None
            while remaining > 1e-12 and lots[mint]:
                lot = lots[mint][0]
                take = min(remaining, lot["qty"])
                cost += take * lot["unit"]
                qty_used += take
                entry_ts = entry_ts or lot["ts"]
                lot["qty"] -= take
                remaining -= take
                if lot["qty"] <= 1e-12:
                    lots[mint].pop(0)
            if qty_used <= 0:
                continue
            proceeds = float(s["sol_amount"] or 0) * (qty_used / max(amt, 1e-12))
            pnl = proceeds - cost
            roi = pnl / cost if cost > 0 else 0.0
            trips.append({
                "mint": mint, "entry_ts": entry_ts, "exit_ts": s["ts"],
                "qty": qty_used, "cost_sol": cost, "proceeds_sol": proceeds,
                "pnl_sol": pnl, "roi": roi, "win": pnl > 0,
            })
    return trips


def _max_drawdown(pnls):
    peak, cum, max_dd = 0.0, 0.0, 0.0
    for p in pnls:
        cum += p
        peak = max(peak, cum)
        if peak > 0:
            max_dd = max(max_dd, (peak - cum) / peak)
        elif cum < 0:
            max_dd = max(max_dd, min(1.0, abs(cum) / max(abs(cum) + abs(peak), 1)))
    return max_dd


def window_metrics(trips, now_ts, days, sol_usd):
    ts = _window_trips(trips, now_ts, days)
    n = len(ts)
    if n == 0:
        return {"trades": 0, "win_rate": 0.0, "realized_pnl_usd": 0.0, "profit_factor": 0.0,
                "avg_roi": 0.0, "median_roi": 0.0, "avg_hold_hours": 0.0, "max_drawdown_pct": 0.0,
                "consistency": 0.0, "early_entry": None, "exit_quality": None}
    wins = [t for t in ts if t["win"]]
    losses = [t for t in ts if not t["win"]]
    gross_win = sum(max(t["pnl_sol"], 0) for t in ts)
    gross_loss = abs(sum(min(t["pnl_sol"], 0) for t in ts))
    pf = (gross_win / gross_loss) if gross_loss > 0 else (4.0 if gross_win > 0 else 0.0)
    pf = min(pf, 10.0)
    rois = [t["roi"] for t in ts]
    holds = [_epoch(t["exit_ts"]) - _epoch(t["entry_ts"]) for t in ts if t["entry_ts"]]
    mean_roi = statistics.mean(rois)
    stdev_roi = statistics.pstdev(rois) if n > 1 else 0.0
    consistency = max(0.0, 1.0 - (stdev_roi / (abs(mean_roi) + 0.15)))
    consistency = min(consistency, 1.0)
    m = {
        "trades": n,
        "win_rate": len(wins) / n,
        "realized_pnl_usd": sum(t["pnl_sol"] for t in ts) * sol_usd,
        "profit_factor": pf,
        "avg_roi": mean_roi,
        "median_roi": statistics.median(rois),
        "avg_hold_hours": (statistics.mean(holds) / 3600) if holds else 0.0,
        "max_drawdown_pct": _max_drawdown([t["pnl_sol"] for t in ts]),
        "consistency": consistency,
        "early_entry": None,
        "exit_quality": None,
    }
    # early entry & exit quality need token birth info; filled in by the caller when known
    return m


def score_window(m, weights=None):
    w = weights or CONFIG["scoring_weights"]
    if m["trades"] == 0:
        return 0.0
    pnl_norm = max(0.0, min(1.0, (m["realized_pnl_usd"] / 500.0) if m["realized_pnl_usd"] > 0 else 0))
    win_norm = m["win_rate"]
    pf_norm = max(0.0, min(1.0, (m["profit_factor"] - 1.0) / 3.0)) if m["profit_factor"] > 1 else 0.0
    cons_norm = m["consistency"]
    early_norm = m["early_entry"] if m["early_entry"] is not None else 0.5  # neutral when unknown
    exit_norm = m["exit_quality"] if m["exit_quality"] is not None else 0.5
    dd_norm = max(0.0, 1.0 - m["max_drawdown_pct"] / 0.8)
    total_w = (w["realized_profitability"] + w["win_rate"] + w["profit_factor"] + w["consistency"]
               + w["early_entry"] + w["exit_quality"] + w["drawdown_control"])
    score = (w["realized_profitability"] * pnl_norm + w["win_rate"] * win_norm
             + w["profit_factor"] * pf_norm + w["consistency"] * cons_norm
             + w["early_entry"] * early_norm + w["exit_quality"] * exit_norm
             + w["drawdown_control"] * dd_norm)
    return round(100 * score / total_w, 1)


def classify(metrics_by_window, flags=None):
    """Returns (classification, score, blended_parts)."""
    q = CONFIG["qualification"]
    m30, m14, m7 = metrics_by_window["30"], metrics_by_window["14"], metrics_by_window["7"]
    s30, s14, s7 = m30["_score"], m14["_score"], m7["_score"]
    blended = 0.5 * s30 + 0.3 * s14 + 0.2 * s7
    flags = flags or []
    a = q["tier_a"]
    b = q["tier_b"]
    decay = q["decay_rules"]

    def meets(rule, m):
        return (m["trades"] >= rule["min_trades_30d"] and m["profit_factor"] >= rule["min_profit_factor"]
                and m["win_rate"] >= rule["min_win_rate"] and m["realized_pnl_usd"] >= rule["min_realized_pnl_usd"]
                and m["max_drawdown_pct"] <= rule["max_drawdown_pct"] and blended >= rule["min_score"])

    if m30["trades"] < q["min_trades_to_score"]:
        cls = "tier_c"
    elif meets(a, m30):
        cls = "tier_a"
    elif meets(b, m30):
        cls = "tier_b"
    else:
        cls = "rejected"
    # decay / downgrade rules
    if cls in ("tier_a", "tier_b"):
        if (decay.get("downgrade_if_7d_negative_and_14d_negative")
                and m7["realized_pnl_usd"] < 0 and m14["realized_pnl_usd"] < 0):
            cls = "tier_c" if cls == "tier_a" else "rejected"
            flags.append("deteriorating")
        if m7["profit_factor"] and m7["profit_factor"] < decay.get("reject_if_7d_profit_factor_below") and m30["trades"] >= 10:
            flags.append("short_term_cold")
    if m7["trades"] >= 5 and m7["win_rate"] < decay.get("reject_if_30d_win_rate_below"):
        flags.append("recent_losses")
    if m30["trades"] < a["min_trades_30d"] and cls in ("tier_a", "tier_b") and "one_big_trade" not in flags:
        flags.append("thin_history")
    return cls, round(blended, 1), {"s7": s7, "s14": s14, "s30": s30}


def enrich(trips, token_births, sol_usd, now_ts):
    """Attach early-entry and exit-quality metrics using known token birth times."""
    early_flags, exit_flags = [], []
    for t in trips:
        birth = token_births.get(t["mint"])
        if birth and t["entry_ts"]:
            age_at_entry = _epoch(t["entry_ts"]) - birth
            early_flags.append(1 if age_at_entry <= max(600, 0.05 * max(_epoch(t["exit_ts"]) - birth, 1)) else 0)
        if t["exit_ts"] and t["entry_ts"]:
            exit_flags.append(1 if t["roi"] > -0.10 else 0)
    return (statistics.mean(early_flags) if early_flags else None,
            statistics.mean(exit_flags) if exit_flags else None)


def evaluate_wallet(swaps, token_births, sol_usd, now_ts):
    """Full evaluation: returns dict with all metrics + classification + score."""
    trips = compute_round_trips(swaps)
    metrics = {}
    for days in CONFIG["qualification"]["windows_days"]:
        m = window_metrics(trips, now_ts, days, sol_usd)
        early, exit_q = enrich([t for t in trips if _epoch(t["exit_ts"]) >= now_ts - days * 86400], token_births, sol_usd, now_ts)
        m["early_entry"], m["exit_quality"] = early, exit_q
        m["_score"] = score_window(m)
        metrics[str(days)] = m
    flags = []
    if metrics["30"]["trades"] < CONFIG["qualification"]["tier_a"]["min_trades_30d"] and metrics["30"]["avg_roi"] > 1.0:
        flags.append("one_big_trade")
    cls, score, parts = classify(metrics, flags)
    metrics["classification"], metrics["score"], metrics["score_parts"] = cls, score, parts
    return metrics
