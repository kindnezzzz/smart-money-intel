"""Central, editable configuration for the Smart Money Intelligence System.

Every scoring weight, tier rule, accumulation alert condition and paper-trading
rule lives here and is overridable through data/scoring_config.json, so
criteria can be tuned later without touching code. Recalculate wallets after
changing the config via the /admin/recalculate endpoint.
"""
import copy
import json
import os

DATA_DIR = os.environ.get("DATA_DIR", "data")
CONFIG_PATH = os.path.join(DATA_DIR, "scoring_config.json")

DEFAULTS = {
    "scoring_weights": {
        "realized_profitability": 0.20,
        "win_rate": 0.15,
        "profit_factor": 0.15,
        "consistency": 0.15,
        "early_entry": 0.15,
        "exit_quality": 0.10,
        "drawdown_control": 0.10,
    },
    "qualification": {
        "windows_days": [7, 14, 30],
        "min_trades_to_score": 3,
        "tier_a": {
            "min_trades_30d": 8,
            "min_profit_factor": 1.5,
            "min_win_rate": 0.40,
            "min_realized_pnl_usd": 100.0,
            "max_drawdown_pct": 0.50,
            "min_score": 60.0,
        },
        "tier_b": {
            "min_trades_30d": 4,
            "min_profit_factor": 1.2,
            "min_win_rate": 0.35,
            "min_realized_pnl_usd": 25.0,
            "max_drawdown_pct": 0.65,
            "min_score": 45.0,
        },
        "decay_rules": {
            "downgrade_if_7d_negative_and_14d_negative": True,
            "reject_if_7d_profit_factor_below": 0.8,
            "reject_if_30d_win_rate_below": 0.25,
        },
    },
    "accumulation": {
        "min_wallets": 3,
        "min_tier_a_wallets": 1,
        "window_minutes": 30,
        "min_combined_usd": 100.0,
        "require_independence": True,
        "tier_weight_a": 1.0,
        "tier_weight_b": 0.5,
        "tier_weight_c": 0.25,
        "cooldown_minutes_per_token": 240,
        "min_score_to_alert": 2.5,
    },
    "paper_trading": {
        "enabled": True,
        "position_size_usd": 50.0,
        "take_profit_pct": 50.0,
        "stop_loss_pct": 30.0,
        "trailing_stop_pct": 20.0,
        "trailing_activate_pct": 25.0,
        "exit_after_n_wallet_sells": 2,
        "max_open_positions": 10,
        "fee_pct_per_side": 1.0,
        "slippage_pct": 2.0,
    },
    "discovery": {
        "max_generation_depth": 3,
        "max_children_per_wallet": 20,
        "max_children_per_token": 40,
        "wallets_evaluated_per_cycle": 3,
        "wallet_history_tx_limit": 100,
        "early_buyers_per_token_cycle": 30,
        "min_buy_amount_sol": 0.05,
        "max_wallet_age_days_for_early_tag": 30,
    },
    "scanner_intervals_seconds": {
        "new_tokens": 60,
        "trade_feed": 20,
        "evaluation": 150,
        "recursive": 600,
        "price_refresh": 45,
        "decay": 3600,
        "paper_tick": 60,
        "social": 300,
    },
    "solana": {
        "rpc_url": "https://api.mainnet-beta.solana.com",
        "requests_per_second": 1.5,
        "timeout_seconds": 25,
    },
}


def _deep_merge(base, override):
    out = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def load_config():
    cfg = copy.deepcopy(DEFAULTS)
    try:
        with open(CONFIG_PATH) as fh:
            stored = json.load(fh)
        cfg = _deep_merge(cfg, stored)
    except (FileNotFoundError, json.JSONDecodeError):
        pass
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(CONFIG_PATH, "w") as fh:
        json.dump(cfg, fh, indent=2)
    return cfg


def save_config(cfg):
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(CONFIG_PATH, "w") as fh:
        json.dump(cfg, fh, indent=2)


CONFIG = load_config()
