"""Database layer. SQLite by default, Postgres via DATABASE_URL (Neon free
tier is the recommended zero-cost persistent option; see README)."""
import json
import os
from datetime import datetime, timezone

from sqlalchemy import (JSON, Boolean, Column, DateTime, Float, Integer, String,
                        Text, create_engine)
from sqlalchemy.orm import declarative_base, sessionmaker

from app.config import DATA_DIR

DATABASE_URL = os.environ.get("DATABASE_URL") or f"sqlite:///{DATA_DIR}/smartmoney.db"
if DATABASE_URL.startswith("sqlite"):
    os.makedirs(DATA_DIR, exist_ok=True)
    engine = create_engine(DATABASE_URL, connect_args={"check_same_thread": False})
else:
    engine = create_engine(DATABASE_URL, pool_pre_ping=True)

SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
Base = declarative_base()


def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Wallet(Base):
    __tablename__ = "wallets"
    address = Column(String, primary_key=True)
    classification = Column(String, default="pending")  # tier_a/tier_b/tier_c/rejected/pending
    score = Column(Float, default=0.0)
    score_7d = Column(Float, default=0.0)
    score_14d = Column(Float, default=0.0)
    score_30d = Column(Float, default=0.0)
    realized_pnl_7d = Column(Float, default=0.0)
    realized_pnl_14d = Column(Float, default=0.0)
    realized_pnl_30d = Column(Float, default=0.0)
    win_rate_7d = Column(Float, default=0.0)
    win_rate_14d = Column(Float, default=0.0)
    win_rate_30d = Column(Float, default=0.0)
    profit_factor_7d = Column(Float, default=0.0)
    profit_factor_14d = Column(Float, default=0.0)
    profit_factor_30d = Column(Float, default=0.0)
    avg_roi_30d = Column(Float, default=0.0)
    median_roi_30d = Column(Float, default=0.0)
    trades_7d = Column(Integer, default=0)
    trades_14d = Column(Integer, default=0)
    trades_30d = Column(Integer, default=0)
    max_drawdown_pct = Column(Float, default=0.0)
    consistency = Column(Float, default=0.0)
    early_entry_score = Column(Float, default=0.0)
    exit_score = Column(Float, default=0.0)
    total_buys = Column(Integer, default=0)
    total_sells = Column(Integer, default=0)
    volume_usd = Column(Float, default=0.0)
    funding_wallet = Column(String)
    cluster_id = Column(String)
    generation = Column(Integer, default=0)
    source = Column(String)          # how it was found: trade_feed/recursive/social/seed
    parent_wallet = Column(String)
    parent_token = Column(String)
    flags = Column(JSON, default=list)
    first_seen = Column(DateTime, default=utcnow)
    last_seen = Column(DateTime)
    last_activity = Column(DateTime)
    last_evaluated = Column(DateTime)
    evaluation_status = Column(String, default="pending")  # pending/evaluating/evaluated/failed
    notes = Column(Text, default="")


class Token(Base):
    __tablename__ = "tokens"
    address = Column(String, primary_key=True)
    name = Column(String)
    ticker = Column(String)
    logo = Column(String)
    network = Column(String, default="solana")
    pool_address = Column(String)
    status = Column(String, default="monitoring")   # monitoring/graduated/alerted/closed
    price_usd = Column(Float)
    market_cap_usd = Column(Float)
    liquidity_usd = Column(Float)
    volume_24h_usd = Column(Float)
    curve_progress = Column(Float, default=0.0)     # fraction of bonding curve filled
    created_at = Column(DateTime)                    # token launch time
    discovered_at = Column(DateTime, default=utcnow)
    discovered_via = Column(String, default="scanner")
    qualified_buyers = Column(Integer, default=0)
    tracked_buy_volume_usd = Column(Float, default=0.0)
    tracked_sell_volume_usd = Column(Float, default=0.0)
    txs_processed = Column(Integer, default=0)
    last_checked = Column(DateTime)


class Transaction(Base):
    __tablename__ = "transactions"
    id = Column(Integer, primary_key=True, autoincrement=True)
    wallet = Column(String, index=True)
    token = Column(String, index=True)
    side = Column(String)            # buy / sell
    token_amount = Column(Float)
    sol_amount = Column(Float)
    usd_amount = Column(Float)
    price_usd = Column(Float)
    market_cap_usd = Column(Float)
    ts = Column(DateTime, index=True)
    tx_hash = Column(String)
    wallet_class = Column(String)    # classification snapshot at tx time
    source = Column(String)


class Signal(Base):
    __tablename__ = "signals"
    id = Column(Integer, primary_key=True, autoincrement=True)
    token = Column(String, index=True)
    token_name = Column(String)
    token_ticker = Column(String)
    created_at = Column(DateTime, default=utcnow, index=True)
    price_usd = Column(Float)
    market_cap_usd = Column(Float)
    liquidity_usd = Column(Float)
    curve_progress = Column(Float)
    wallets_involved = Column(Integer)
    tier_a_count = Column(Integer)
    tier_b_count = Column(Integer)
    tier_c_count = Column(Integer)
    combined_buy_usd = Column(Float)
    window_minutes = Column(Integer)
    time_spread_seconds = Column(Integer)
    score = Column(Float)
    purchase_details = Column(JSON, default=list)
    selling_started = Column(Boolean, default=False)
    outcome = Column(String)         # open/win/loss
    paper_trade_id = Column(Integer)
    notes = Column(Text, default="")


class PaperTrade(Base):
    __tablename__ = "paper_trades"
    id = Column(Integer, primary_key=True, autoincrement=True)
    signal_id = Column(Integer, index=True)
    token = Column(String)
    size_usd = Column(Float)
    entry_price = Column(Float)
    entry_ts = Column(DateTime, default=utcnow)
    tokens_bought = Column(Float)
    exit_price = Column(Float)
    exit_ts = Column(DateTime)
    exit_reason = Column(String)
    pnl_usd = Column(Float)
    pnl_pct = Column(Float)
    peak_price = Column(Float)
    open = Column(Boolean, default=True)


class DiscoveryEvent(Base):
    __tablename__ = "discovery_events"
    id = Column(Integer, primary_key=True, autoincrement=True)
    ts = Column(DateTime, default=utcnow, index=True)
    kind = Column(String)            # wallet_found/wallet_qualified/wallet_rejected/token_found/...
    wallet = Column(String)
    token = Column(String)
    parent = Column(String)
    generation = Column(Integer)
    note = Column(Text)


class SocialItem(Base):
    __tablename__ = "social_items"
    id = Column(Integer, primary_key=True, autoincrement=True)
    ts = Column(DateTime, default=utcnow, index=True)
    source = Column(String)
    kind = Column(String)            # trending_token/keyword/narrative/post
    token = Column(String)
    text = Column(Text)
    url = Column(String)
    metrics = Column(JSON, default=dict)
    social_score = Column(Float)
    smart_money_overlap = Column(JSON, default=dict)


class SystemLog(Base):
    __tablename__ = "system_logs"
    id = Column(Integer, primary_key=True, autoincrement=True)
    ts = Column(DateTime, default=utcnow, index=True)
    level = Column(String)           # info/warn/error
    component = Column(String)
    message = Column(Text)


def log(component, message, level="info"):
    with SessionLocal() as session:
        session.add(SystemLog(ts=utcnow(), level=level, component=component, message=str(message)[:2000]))
        session.commit()


def event(kind, wallet=None, token=None, parent=None, generation=None, note=None):
    with SessionLocal() as session:
        session.add(DiscoveryEvent(ts=utcnow(), kind=kind, wallet=wallet, token=token,
                                   parent=parent, generation=generation, note=note))
        session.commit()


def init_db():
    Base.metadata.create_all(engine)


def dump_json(obj):
    if isinstance(obj, datetime):
        return obj.isoformat()
    if isinstance(obj, dict):
        return {k: dump_json(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [dump_json(v) for v in obj]
    return obj
