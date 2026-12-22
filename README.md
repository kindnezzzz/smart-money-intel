# Smart Money Intelligence System (Pump.fun / Solana)

An automated, recursive smart-money wallet discovery and tracking system for
Pump.fun tokens on Solana. The system discovers profitable traders on its own,
scores them, recursively discovers more through the coins they traded
successfully, and alerts when several independent qualified wallets accumulate
the same token. Optional Twitter/X social intelligence runs as a secondary
discovery and confirmation channel.

## Core concept

```
discover profitable wallets -> find their profitable coins -> identify that
coin's earliest buyers -> verify the new wallets -> expand the database ->
monitor live purchases -> detect multi-wallet accumulation -> signal
```

## Architecture

| Module | Where |
|---|---|
| Solana data collector (public RPC, optional Helius fast path) | `app/sources/solana_rpc.py`, `app/sources/helius.py` |
| Token discovery (new pools / prices / liquidity / logos) | `app/sources/gecko.py`, `app/sources/dexscreener.py` |
| Wallet transaction history collector | `app/sources/provider.py` |
| Wallet profitability analysis + scoring engine | `app/engines/scoring.py` |
| Qualification, tiers, decay | `app/engines/scoring.py` (`classify`) |
| Recursive wallet discovery engine | `app/engines/discovery.py` |
| Wallet relationship detection (funding clusters) | `app/engines/relationships.py` |
| Multi-wallet accumulation detector + signal generator | `app/engines/accumulation.py` |
| Paper trading engine | `app/engines/paper.py` |
| Historical backtesting engine | `app/engines/backtest.py` |
| Twitter/X social intelligence | `app/engines/social.py` |
| Background scanners + health heartbeats | `app/scanners.py` |
| Dashboard (FastAPI + Jinja2, dark trading UI) | `app/main.py`, `templates/`, `static/` |
| Database (SQLite default / Postgres via `DATABASE_URL`) | `app/db.py` |

## Wallet profitability criteria (initial defaults)

All criteria live in one central, editable module: `app/config.py`, and are
overridable at runtime through `data/scoring_config.json` (created on first
boot with the defaults below). After editing, hit `POST /admin/recalculate` to
re-score every evaluated wallet without touching code.

**Score weights:** realised profitability 20% · win rate 15% · profit factor
15% · consistency 15% · early-entry ability 15% · exit quality 10% · drawdown
control 10%. Scored separately over 7d / 14d / 30d windows; blended
50/30/20 (30d/14d/7d).

**Tiers (defaults):**
- **Tier A:** ≥8 completed 30d trades, profit factor ≥1.5, win rate ≥40%,
  realised PnL ≥ $100, max drawdown ≤50%, blended score ≥60.
- **Tier B:** ≥4 trades, PF ≥1.2, win rate ≥35%, PnL ≥ $25, drawdown ≤65%.
- **Tier C (observation):** 3+ trades recorded, not yet qualifying.
- **Rejected:** does not meet Tier B (history preserved for analysis).
- **Decay:** negative 7d AND 14d PnL downgrades a qualified wallet; repeated
  losses add flags; re-evaluation runs hourly on rotation.

PnL is measured on **realised** round trips (FIFO cost basis in SOL, converted
to USD), never on unrealised holdings. Minimum trade counts prevent
one-big-trade wallets from ranking.

**Accumulation alert (defaults):** ≥3 independent qualified wallets buying the
same token inside a 30-minute window, including ≥1 Tier A, combined volume
≥ $100, score ≥2.5 (Tier A = 1.0, Tier B = 0.5, Tier C = 0.25), 4h cooldown
per token. Independence = wallets sharing a funding source are counted once.

**Paper trading (defaults):** $50 per signal, +50% take profit, −30% stop,
20% trailing stop after +25%, or exit when 2+ tracked wallets start selling.
Fees + slippage 1% + 2% per side.

## Setup (local)

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --port 8000
```

Dashboard: http://localhost:8000 · Health: http://localhost:8000/health

## Environment variables

| Variable | Required | Purpose |
|---|---|---|
| `DATABASE_URL` | no | Postgres URL for persistent storage (Neon/Supabase free tier). Falls back to SQLite at `$DATA_DIR/smartmoney.db`. |
| `DATA_DIR` | no | Working dir for the SQLite DB + `scoring_config.json`. Default `data` (use `/data` on Render with a disk). |
| `HELIUS_API_KEY` | no | Free-tier key from [helius.dev](https://helius.dev). Wallet history runs on the public Solana RPC without it (slower, rate limited); Helius makes it ~50x faster and unlocks larger wallets. |
| `X_BEARER_TOKEN` | no | X API bearer token. Enables the Twitter/X trending-token module. Without it the module stays dormant and the dashboard says so. |
| `SIGNAL_WEBHOOK_URL` | no | JSON POST target (Discord/Telegram bridge) for live signal alerts. |

No secret values are committed to this repository.

## Deploying on Render

1. Push this repository to GitHub (already done if you are reading this there).
2. In Render: **New + → Blueprint**, select this repository. Render reads
   `render.yaml` and creates the web service (`smart-money-intel`).
3. Add the optional env vars on the service's Environment page
   (`DATABASE_URL`, `HELIUS_API_KEY`, `X_BEARER_TOKEN`, `SIGNAL_WEBHOOK_URL`).
4. Deploy. The health check endpoint is `/health`.
5. Data persistence: on the free plan there is no persistent disk. Set
   `DATABASE_URL` to a free Postgres (Neon) so all discovered wallets,
   transactions, signals and paper trades survive restarts and redeploys.
   SQLite-on-disk (`DATA_DIR=/data` + a Render disk) also works on paid plans.

## UptimeRobot

1. Create a free monitor: **Add New Monitor → HTTP(s)**.
2. URL: `https://<your-render-app>.onrender.com/health` (interval 5 min or 10 min).
3. The endpoint returns `{"status":"ok", ...}` when every background loop is
   fresh; anything else means a loop is stalled and worth checking on `/logs`.
4. Note: pinging keeps the free service warm but does not override Render's
   free-plan limits (spin-down after inactivity, cold starts ~50s).

## API endpoints for integration

- `GET /health` — service + loop heartbeats
- `GET /api/stats` — live system statistics (wallet tiers, paper, discovery)
- `POST /admin/recalculate` — re-score all wallets against current config

## Known limitations / integrations needing credentials

- **Helius (optional):** the public RPC is rate limited; large-scale crawling
  is far better with a free Helius key.
- **Twitter/X (optional):** needs an X API bearer token; the free tier of the
  X API is heavily restricted, so a Basic key is the realistic minimum for
  continuous monitoring. The system's primary intelligence does not depend on it.
- **Pump.fun's own API** is Cloudflare-protected from server IPs; token and
  trade discovery use GeckoTerminal + DexScreener + direct Solana RPC
  parsing instead, which cover the same data without a key.
- Backtesting v1 replays stored signals against 15-minute OHLCV with fees,
  slippage and take-profit/stop rules; finer-grained candles and multi-strategy
  sweeps are the next iteration.
