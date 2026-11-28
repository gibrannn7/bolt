# BOLT: Quantitative Microstructure & Adversarial AI Trading Engine

BOLT is a capital-efficient, production-grade quantitative trading and prediction engine engineered for Python 3.12+, Clean Architecture, and SQLite WAL persistence. It targets two high-velocity liquidity venues:

1. **Hyperliquid DEX (70% Allocation):** Crypto Perpetuals Microstructure & Narrative Anomaly Sniper.
2. **Polymarket CLOB (30% Allocation):** Short-Horizon Event Mispricing Sniper (resolution within 6 to 72 hours).

---

## 1. System Architecture (The 3-Gate Funnel)

```text
[Market Data Streams: Hyperliquid Info REST + Polymarket Gamma & CLOB Batch APIs]
                                       |
                                       v
+-------------------------------------------------------------------------------+
| GATE 1: DETERMINISTIC QUANT & MICROSTRUCTURE FILTER (Vectorized Python/NumPy) |
| - Hyperliquid (5m scan): 24h Vol >= $2M, RVOL >= 2.2x, 1h OI Delta >= +3.0%,  |
|   15m Liq Guard, CLV >= 0.60, Basis +/-0.45%, 2.2-Sigma VWAP, BTC Macro Guard |
| - Polymarket (10m scan): 6h <= Resolution <= 72h, Vol >= $25k, Spread <= $0.03|
|   Implied Prob in [$0.15, $0.85], 1h Shift >= 3c or 1h Cumul Vol >= $5k       |
+-------------------------------------------------------------------------------+
                                       | (Top ~2% microstructure anomalies)
                                       v
+-------------------------------------------------------------------------------+
| 4-LAYER PRE-GATE-2 COST & MARGIN SHIELD (Pure Python, $0 Cost)                |
| - Circuit Breaker & Margin/Pending-Reserve Guard (Open < 3, Avail >= $10)     |
| - 180m Per-Symbol Cooldown, Top-2 per Scan Ranking, Max 12 Paid AI Calls/24h  |
+-------------------------------------------------------------------------------+
                                       |
                                       v
+-------------------------------------------------------------------------------+
| GATE 2: HYBRID ADVERSARIAL AI CATALYST & CALIBRATED PROBABILITY ENGINE        |
| - Step 2A (xAI grok-4.7 via /v1/responses): Live x_search + web_search        |
|   extracting <180m catalysts, bull arguments, bear flaws, and audit trace     |
| - Step 2B (Google gemini-decision-1 via /v1beta/decisions): Zero-output-token |
|   calibrated probabilities (freshness, bull-trap risk, win probability, and   |
|   thesis rubric score; 35x trap penalty, hard veto >= 0.45) with price masked |
| - Fallback Hierarchy: gemini-decision-1 -> grok-4.7 Prosecutor -> $0 Quant    |
+-------------------------------------------------------------------------------+
                                       | (Passes if Veto == False & Score >= 78)
                                       v
+-------------------------------------------------------------------------------+
| GATE 3: MATHEMATICAL RISK ENGINE, EXCHANGE FLOORS & 24H CIRCUIT BREAKER       |
| - Hyperliquid: 2.0% equity risk at 1.8x closed-candle ATR-14 SL, 2.0x TP      |
|   (1:2 R:R), 2.0x hard leverage cap, 35% max margin/trade, $10.00 min floor   |
|   (<= 3.0% risk cap), trailing BE stop at +1.25x SL (+ fees & 4 bps slippage) |
| - Polymarket: Symmetric BUY_YES / BUY_NO Quarter-Kelly sizing (edge >= 0.12,  |
|   5.0% max bankroll cap, fair-value TP 0.85x edge, 0.25x SL, >= 5 shares/$1)  |
| - Circuit Breaker: 24h lock on 3 losses (< -0.2% eq) or <= -5.0% 24h drawdown |
+-------------------------------------------------------------------------------+
                                       |
                                       v
+-------------------------------------------------------------------------------+
| EXECUTION, DYNAMIC ACCOUNT LEDGER & TELEMETRY LAYER                           |
| - Modes: PAPER | SEMI_AUTO | FULL_AUTO                                        |
| - Dynamic SQLite WAL account_ledger, funnel_metrics & rotating logs/bolt.log  |
| - Telegram C2 (/status, /pnl, /export CSV upload, /halt), per-trade Open/Close|
|   alerts & automated Weekly/Monthly performance digests with CSV attachments  |
+-------------------------------------------------------------------------------+
```

### Clean Architecture Directory Layout

```plaintext
bolt/
├── .dockerignore
├── .gitignore
├── .env.example
├── Dockerfile
├── docker-compose.yml
├── pyproject.toml
├── README.md
├── data/
│   └── .gitkeep                     # SQLite WAL database & runtime heartbeat (data/bolt.db)
├── docs/
│   ├── blueprint.md                 # Master architectural & math specification (v1.1.3)
│   ├── gemini_decision_api.md       # Google gemini-decision-1 REST Decisions API spec
│   ├── hyperliquid_api.md           # Hyperliquid Info/Exchange REST & SDK spec
│   ├── polymarket_api.md            # Polymarket Gamma & CLOB batch API spec
│   └── xai_grok_api.md              # xAI grok-4.7 Responses API & JSON schema spec
├── logs/
│   └── .gitkeep                     # Persistent rotating runtime logs (logs/bolt.log, 5MB x 5)
├── reports/
│   └── .gitkeep                     # Exported post-mortem & weekly/monthly digest CSVs
├── scripts/
│   ├── live_smoke_test.py           # Mainnet read-only + $0 paper smoke test
│   └── export_audit_report.py       # Post-mortem CSV/Excel audit report exporter
├── main.py                          # Application entrypoint & async task orchestrator
├── src/
│   ├── config/
│   │   └── settings.py              # Pydantic BaseSettings loading from .env
│   ├── domain/
│   │   ├── enums.py                 # VenueType, SignalDirection, ExecutionMode, OrderStatus
│   │   ├── dtos.py                  # Immutable Pydantic v2 DTOs (frozen=True)
│   │   ├── precision.py             # Hyperliquid 5-sig-fig & Polymarket tick rounding helpers
│   │   └── interfaces.py            # Protocols and Abstract Base Classes
│   ├── use_cases/
│   │   ├── gate1_quant_filter.py    # Vectorized RVOL, OI delta, VWAP, ATR-14, Spread filters
│   │   ├── gate2_ai_verifier.py     # Hybrid Grok-4.7 + Gemini Decision-1 verifier
│   │   ├── gate3_risk_engine.py     # ATR sizing, Quarter-Kelly, exchange floors, Circuit Breaker
│   │   └── portfolio_manager.py     # Dynamic ledger, fee/slippage deduction, MFE/MAE, Brier score
│   └── infrastructure/
│       ├── db/
│       │   ├── sqlite_client.py     # Async SQLite connection manager (PRAGMA journal_mode=WAL)
│       │   ├── repositories.py      # CRUD for account_ledger, hl_oi_snapshots, anomalies, trades
│       │   └── audit_exporter.py    # CSV post-mortem exporter with formula-injection hardening
│       ├── venues/
│       │   ├── hyperliquid_client.py# Hyperliquid Info/Exchange client with Semaphore(3) throttling
│       │   └── polymarket_client.py # Polymarket Gamma/CLOB batch client with DoH fallback
│       ├── llm/
│       │   ├── router.py            # Hybrid xAI Responses + Google Decisions API router
│       │   └── prompts.py           # Strict JSON schemas & decision rubric definitions
│       └── notifications/
│           └── telegram_bot.py      # ASCII-prefixed Telegram C2 (/status, /pnl, /export, /halt)
└── tests/
    ├── unit/
    │   ├── test_dtos.py
    │   ├── test_gate1_math.py
    │   ├── test_gate2_verifier.py
    │   ├── test_gate3_risk.py
    │   └── test_live_execution.py
    └── integration/
        ├── test_paper_execution.py
        ├── test_live_hardening.py
        └── test_observability_and_digests.py
```

---

## 2. Quickstart & Installation

### Prerequisites
- Python 3.12+
- SQLite 3 (with WAL support enabled automatically at startup)

### Installation

```bash
# Install core dependencies and test tooling
pip install -e ".[dev]"

# Optional: install live venue execution SDKs (hyperliquid-python-sdk, py-clob-client, aiogram)
pip install -e ".[venues,dev]"
```

### Environment Configuration

Copy `.env.example` to `.env` and configure your keys and capital parameters:

```bash
cp .env.example .env
```

Key configuration variables in `.env`:

| Variable | Default | Description |
| :--- | :--- | :--- |
| `EXECUTION_MODE` | `PAPER` | `PAPER`, `SEMI_AUTO`, or `FULL_AUTO` |
| `PAPER_INITIAL_EQUITY_USD` | `100.00` | Starting dynamic ledger equity in USD |
| `HL_TAKER_FEE_BPS` | `3.5` | Hyperliquid taker fee in basis points (`0.035%`) |
| `HL_MIN_ORDER_USD` | `10.00` | Hyperliquid minimum exchange order notional (`$10.00`) |
| `HL_MIN_RVOL` | `2.2` | Gate 1 Hyperliquid minimum 15m Relative Volume multiple |
| `HL_MIN_OI_DELTA_1H` | `0.03` | Gate 1 Hyperliquid minimum 1h Open Interest expansion (`+3.0%`) |
| `TP_SL_RATIO` | `2.0` | Gate 3 Hyperliquid Take-Profit to Stop-Loss ratio (`1:2 R:R`) |
| `TRAILING_BE_MULTIPLIER` | `1.25` | Trailing breakeven activation threshold (`+1.25x SL + 4 bps slippage`) |
| `POLYMARKET_MIN_SHARES` | `5.0` | Polymarket minimum order size in outcome shares |
| `CUSTOM_DNS_DOH_URL` | `https://cloudflare-dns.com/dns-query` | DNS-over-HTTPS resolver for sinkholed networks |
| `XAI_API_KEY` | `""` | xAI API key for Step 2A `grok-4.7` live search (`MOCK` for $0 smoke mode) |
| `XAI_MODEL` | `grok-4.7` | xAI Responses API model identifier |
| `XAI_SEARCH_EFFORT` | `low` | Reasoning effort for Step 2A search extraction |
| `GEMINI_API_KEY` | `""` | Google API key for Step 2B `gemini-decision-1` calibrated probability judge |
| `GEMINI_DECISION_MODEL` | `gemini-decision-1` | Google Decisions API model identifier |
| `TELEGRAM_BOT_TOKEN` | `""` | Telegram Bot token for Command & Control notifications |
| `TELEGRAM_CHAT_ID` | `""` | Authorized Telegram chat ID |
| `TELEGRAM_ALLOWED_USER_ID` | `""` | Authorized Telegram sender user ID (required for live modes and group chats) |
| `SQLITE_DB_PATH` | `data/bolt.db` | SQLite WAL database path (co-locates `.bolt_heartbeat`) |
| `REPORTS_DIR` | `reports` | Output directory for `/export` and weekly/monthly CSV digests |
| `LOGS_DIR` | `logs` | Output directory for secret-redacted rotating `bolt.log` files |

---

## 3. Operating Modes & Realistic Account Ledger

1. **`PAPER` Mode (Default):**
   - Initializes the SQLite `account_ledger` table with `PAPER_INITIAL_EQUITY_USD` (default `$100.00`).
   - Enforces real exchange minimum order floors (`$10.00` notional on Hyperliquid; `5.0` shares and `$1.00` on Polymarket). If `2.0%` risk sizing yields a notional below `$10.00` on Hyperliquid, Gate 3 scales up to the `$10.00` floor **only if** total stop-loss risk remains `<= 3.0%` of current equity and available margin suffices.
   - Deducts entry/exit taker fees (`0.035%` on Hyperliquid) and estimated half-spread slippage from `realized_pnl_usd`, locks/unlocks margin dynamically, and tracks intrabar `max_favorable_excursion_pct` (MFE) and `max_adverse_excursion_pct` (MAE) on every price update.
2. **`SEMI_AUTO` Mode:**
   - Sends formatted trade proposals to Telegram with `[Approve Trade]` and `[Reject Trade]` inline callback buttons before dispatching orders.
3. **`FULL_AUTO` Mode:**
   - Automatically signs and dispatches approved orders to Hyperliquid (`hyperliquid-python-sdk`) and Polymarket (`py-clob-client`) while enforcing the 24-hour Circuit Breaker.

---

## 4. Verification, Live Smoke Test & Audit Reporting

### Run the Test Suite

```bash
pytest -v
```

### Run the $0 Live Market Smoke Test

To test live mainnet ingestion (`https://api.hyperliquid.xyz/info` and Polymarket Gamma/CLOB), `asyncio.Semaphore(3)` candle throttling, cold-start OI snapshot warmup, `$100.00` dynamic paper ledger sizing, fee/MFE/MAE accounting, and CSV audit export with **$0 API spend**:

```bash
python scripts/live_smoke_test.py
```

### Export Post-Mortem Audit Report & Automated Telegram Digests

To join evaluated `anomalies` (`INNER JOIN ai_verifications`, `LEFT JOIN trades`, `brier_tracking`, and `account_ledger`—capturing both executed trades and Gate 2 vetoed signals along with `ai_latency_ms`) into `reports/bolt_audit_report.csv`:

```bash
python scripts/export_audit_report.py --db data/bolt.db --out reports/bolt_audit_report.csv
```

When Telegram C2 is configured:
- **On-Demand `/export`:** Generates `reports/bolt_audit_report.csv` and uploads the `.csv` file directly into the authorized Telegram chat via `sendDocument`.
- **Per-Trade Open/Close Alerts:** Immediately posts structured trade summaries (entry/SL/TP, Gate 1 metrics, Step 2A catalyst, Step 2B scores + `ai_latency_ms`, net PnL, fees, slippage, MFE/MAE, updated equity, and rolling Mean Brier Score).
- **Automated Weekly Digest (Sunday >= 23:55 UTC):** Exports the trailing 7-day CSV (`reports/bolt_weekly_YYYYMMDD.csv`), posts Win Rate %, Profit Factor, Net PnL, Total Fees, Mean Brier Score, Paid AI Calls, and 7-day `funnel_metrics` conversion counts, and attaches the CSV via `sendDocument`.
- **Automated Monthly Digest (1st of month >= 00:05 UTC):** Exports the prior calendar month CSV (`reports/bolt_monthly_YYYYMM.csv`), posts the full monthly summary, and attaches the CSV via `sendDocument` (idempotently tracked via `risk_state` across container restarts).

### Run the Main Engine

```bash
# Execute a single scan cycle across both venues and exit
python main.py --once

# Run continuous production event loops (5m Hyperliquid / 10m Polymarket / 60s Reconciliation)
python main.py
```

---

## 5. Docker & Linux VPS 24/7 Deployment (2vCPU / 2GB RAM)

BOLT ships with a multi-stage `Dockerfile` (`python:3.12-slim`, non-root `boltuser`) and `docker-compose.yml` capped at `1024m` RAM with Docker JSON log rotation (`max-size: 10m`, `max-file: 3`) plus persistent secret-redacted application logs (`logs/bolt.log`, 5 MB x 5 backups). SQLite WAL files, CSV reports, and rotating logs are bind-mounted at the directory level (`./data:/app/data`, `./reports:/app/reports`, `./logs:/app/logs`).

```bash
# 1. Prepare host directories with non-root boltuser (UID/GID 1000) ownership
mkdir -p data reports logs && sudo chown -R 1000:1000 data reports logs

# 2. Build and start the 24/7 background container
docker compose up -d --build

# 3. Monitor live container logs (or inspect persistent logs/bolt.log on host)
docker compose logs -f --tail=100 bolt

# 4. Run the $0 Live Market Smoke Test inside the container
docker compose run --rm bolt python scripts/live_smoke_test.py

# 5. Export the Post-Mortem Audit CSV from the running container
docker compose exec bolt python scripts/export_audit_report.py

# 6. Pull latest updates from GitHub on the VPS and redeploy
git pull && docker compose up -d --build
```
