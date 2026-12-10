# BOLT: Quantitative Microstructure & Adversarial AI Trading Engine

BOLT is a capital-efficient, production-grade quantitative trading and prediction engine engineered for Python 3.12+, Clean Architecture, and SQLite WAL persistence. It targets two high-velocity liquidity venues:

1. **Hyperliquid DEX (70% Allocation):** Crypto Perpetuals Microstructure & Narrative Anomaly Sniper.
2. **Polymarket CLOB (30% Allocation):** Short-Horizon Event Mispricing Sniper (resolution within 6 to 72 hours).

---

## 1. System Architecture (The 3-Gate Funnel -- BOLT v2.1.2)

```text
[Market Data Streams: Hyperliquid Info REST + Polymarket Gamma & CLOB Batch APIs]
                                       |
                                       v
+-------------------------------------------------------------------------------+
| GATE 1: MULTI-REGIME DETERMINISTIC QUANT FILTER (Vectorized Python/NumPy)     |
| - HL Engine A (MOMENTUM_BREAKOUT, HTF EMA-50/200 Aligned, Score >= 76/100):   |
|   Vol >= $2M, RVOL >= 2.2x, OI_1h >= +1.8%, dir CLV >= 0.65, basis <= 0.45%,  |
|   |VWAP_z| <= 2.4, BTC Macro Guard + Opposing Squeeze Funding Bonus           |
| - HL Engine B (MEAN_REVERSION_SQUEEZE, RSI-14 Exhaustion Reversal):           |
|   Vol >= $3M, RVOL >= 1.4x, |VWAP_z| >= 2.0, RSI-14 <= 24 / >= 76,            |
|   reversal CLV >= 0.58, crowded funding OR stalling/declining OI (<= +2.0%)   |
| - PM Mode 1 (POLY_STRUCTURAL_ARB, $0 AI): ask_yes + ask_no < 0.985, >= $50    |
| - PM Mode 2 (POLY_EVENT_SNIPER): Non-sports/non-vanity, 6h-72h, Vol >= $50k,  |
|   Spread <= $0.03, 1h Warmup Guard, (|1h| >= 2.5c & $5k) OR (|1h| >= 5c & $2k)|
+-------------------------------------------------------------------------------+
                                       | (Top ~2% multi-regime setups)
                                       v
+-------------------------------------------------------------------------------+
| 4-LAYER PRE-GATE-2 COST, PACING & ANTI-SPAM SHIELD (Pure Python, $0 Cost)     |
| - Circuit Breaker, Open-Symbol & Margin/Pending Reserve (Open < 5, >= $10)    |
| - PM Entry/R:R Floor (<= 0.65, R:R >= 0.40) + Same-Theme Polymarket Lock      |
| - 90m Routine Cooldown; Hard 30m + Same-Candle Lock EVEN on Extreme Breakouts |
| - Top-3 per Scan, Max 4 AI Calls/Hr, Max 40 AI Calls/24h (6 breakout reserve) |
| - POLY_STRUCTURAL_ARB bypasses paid-AI Layer 4 caps ($0 AI spend)             |
+-------------------------------------------------------------------------------+
                                       |
                                       v
+-------------------------------------------------------------------------------+
| GATE 2: PARALLEL DUAL-TRACK ADVERSARIAL AI + EPISODIC MEMORY + EV TIERS       |
| - Parallel Scan Evaluation: asyncio.gather bounded by Semaphore(3) + QuotaLock|
| - POLY_STRUCTURAL_ARB: Deterministic $0-AI bypass (P_win=0.99, 0 LLM calls)   |
| - Episodic Memory: <= 900 chars of last 5 closed trades injected into Step 2A |
| - Unambiguous CLV: raw_clv_0_to_1 + directional_close_strength_0_to_1         |
| - Step 2A (DeepSeek-V4.1-Flash `deepseek-flash`, <= 2 search/fetch, 120s):    |
|   * Track A (HL): Minefield/Hazard Audit; NEVER vetoes missing breaking news  |
|   * Track B (PM): Strict <= 180m Event Catalyst + verifiable URLs short-cut   |
| - Step 2B (Google gemini-decision-1 Free Tier $0 / deepseek-flash fallback):  |
|   EV strictly anchored to TP_SL_RATIO=2.0; Hard Veto trap >= 0.40             |
|   * TIER_3_HIGH (1.25x = 2.5% eq): ev_r >= 0.65, trap < 0.15, score >= 68     |
|   * TIER_2_FULL (1.00x = 2.0% eq): ev_r >= 0.45, trap < 0.25, score >= 62     |
|   * TIER_1_HALF (0.50x = 1.0% eq): ev_r >= 0.20, trap < 0.35, score >= 55     |
+-------------------------------------------------------------------------------+
                                       | (Passes Tier 1/2/3 & Veto == False)
                                       v
+-------------------------------------------------------------------------------+
| GATE 3: RISK ENGINE, 3-STAGE STEPPED RATCHET & HONEST LIVE RE-QUOTE           |
| - Hyperliquid: 2.0% base risk * multiplier (0.5x/1.0x/1.25x), 2.4x ATR SL,    |
|   2.0x max leverage, 25% max margin/trade (5-slot Beast Capacity), $10 floor  |
|   * Engine A: 4.0R TP ceiling; 3-stage monotonic ratchet (+1.00R->+0.10R,     |
|     +1.45R->+0.70R, +1.85R->+1.35R floor & peak-0.50R trail; Stage 2+ exempt  |
|     from 18h stagnation time-stop); CLOSED_BE excluded from Brier & CB streak |
|   * Engine B: fixed TP min(1.6R, VWAP); 2-stage ratchet (+0.85R->+0.10R,      |
|     +1.25R->+0.65R)                                                           |
| - Polymarket: Wide -75% SL with risk-bounded stake (<= 2% risk, <= 3% stake), |
|   Same-Theme Lock (max 1 active PM position per macro_theme), Arb <= 5%/leg   |
| - Live Re-Quote + Loose Spike Guard (STALE_PRICE_ABORT) & Honest Paper Fill   |
| - Circuit Breaker: 24h lock on 3 losses (excl. CLOSED_BE) or <= -5.0% 24h DD  |
+-------------------------------------------------------------------------------+
                                       |
                                       v
+-------------------------------------------------------------------------------+
| EXECUTION, DYNAMIC ACCOUNT LEDGER, BACKTESTER & TELEMETRY LAYER               |
| - Modes: PAPER | SEMI_AUTO | FULL_AUTO + 30-Day Historical Backtester         |
| - Dynamic SQLite WAL account_ledger, funnel_metrics & rotating logs/bolt.log  |
| - Telegram C2 (/status, /pnl, /export CSV upload, /halt), per-trade alerts    |
|   & automated Weekly/Monthly performance digests with CSV attachments         |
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
│   └── .gitkeep                     # SQLite WAL database, heartbeat & telemetry_events.jsonl
├── dashboard/
│   ├── Dockerfile                   # Multi-stage Node 22 build -> Python 3.12-slim read-only runtime
│   ├── api/                         # Isolated read-only FastAPI sidecar (GET + WS market relay, mode=ro)
│   └── web/                         # React 19 + TS + Vite + Tailwind v4 Swiss-Quant live telemetry UI
├── docs/
│   ├── blueprint.md                 # Master architectural & math specification (v2.1.2)
│   ├── gemini_decision_api.md       # Google gemini-decision-1 REST Decisions API spec
│   ├── hyperliquid_api.md           # Hyperliquid Info/Exchange REST & SDK spec
│   ├── polymarket_api.md            # Polymarket Gamma & CLOB batch API spec
│   └── xai_grok_api.md              # Legacy xAI grok-4.7 Responses API & JSON schema spec
├── logs/
│   └── .gitkeep                     # Persistent rotating runtime logs (logs/bolt.log, 5MB x 5)
├── reports/
│   └── .gitkeep                     # Exported post-mortem, digest & optional backtest CSVs
├── scripts/
│   ├── backtest.py                  # Built-in 30-day Hyperliquid historical backtester ($0)
│   ├── live_smoke_test.py           # Mainnet read-only + $0 paper smoke test
│   └── export_audit_report.py       # Post-mortem CSV/Excel audit report exporter
├── main.py                          # Application entrypoint & async task orchestrator
├── src/
│   ├── config/
│   │   └── settings.py              # Pydantic BaseSettings loading from .env
│   ├── domain/
│   │   ├── enums.py                 # VenueType, SignalDirection, StrategyType, ExecutionMode, OrderStatus
│   │   ├── dtos.py                  # Immutable Pydantic v2 DTOs (frozen=True, Gate2VerdictDTO)
│   │   ├── precision.py             # Hyperliquid 5-sig-fig & Polymarket tick rounding helpers
│   │   └── interfaces.py            # Protocols and Abstract Base Classes
│   ├── use_cases/
│   │   ├── gate1_quant_filter.py    # Multi-regime Engine A/B HL + PM Structural Arb / Event Sniper
│   │   ├── gate2_ai_verifier.py     # Dual-Track DeepSeek-V4.1-Flash + Gemini EV conviction verifier
│   │   ├── gate3_risk_engine.py     # Dynamic conviction ATR sizing, 6% Quarter-Kelly, Arb & Circuit Breaker
│   │   └── portfolio_manager.py     # Dynamic ledger, 30m anti-spam lock, 18h time-stop, MFE/MAE, Brier
│   └── infrastructure/
│       ├── db/
│       │   ├── sqlite_client.py     # Async SQLite connection manager (PRAGMA journal_mode=WAL)
│       │   ├── repositories.py      # CRUD for ledger, snapshots, anomalies, trades & post-mortem memory
│       │   └── audit_exporter.py    # CSV post-mortem exporter with formula-injection hardening
│       ├── venues/
│       │   ├── hyperliquid_client.py# Hyperliquid Info/Exchange client with Semaphore(3) throttling
│       │   └── polymarket_client.py # Polymarket Gamma/CLOB batch client with /books arb enrichment
│       ├── llm/
│       │   ├── router.py            # DeepSeek-V4.1-Flash + Google Decisions API (+ legacy xAI) router
│       │   └── prompts.py           # Dual-Track JSON schemas, CLV conventions, memory & rubrics
│       ├── notifications/
│       │   └── telegram_bot.py      # ASCII-prefixed Telegram C2 (/status, /pnl, /export, /halt)
│       └── telemetry/
│           └── event_bus.py         # Fail-safe ring-buffered JSONL emitter (schema v1.0, max 500)
└── tests/
    ├── unit/
    │   ├── test_bolt_v2.py
    │   ├── test_bolt_v212.py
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
| `MAX_CONCURRENT_OPEN_POSITIONS` | `5` | 5-slot Beast Capacity concurrent open position limit (3 HL + 2 PM) |
| `MAX_MARGIN_ALLOCATION_PER_TRADE_PCT` | `0.25` | Max margin allocation per trade (`25%` equity, prevents Layer 1 starvation) |
| `HL_TAKER_FEE_BPS` | `3.5` | Hyperliquid taker fee in basis points (`0.035%`) |
| `HL_MIN_ORDER_USD` | `10.00` | Hyperliquid minimum exchange order notional (`$10.00`) |
| `HL_MIN_RVOL` | `2.2` | Gate 1 Hyperliquid Engine A minimum 15m Relative Volume floor |
| `HL_MIN_OI_DELTA_1H` | `0.018` | Gate 1 Hyperliquid Engine A minimum 1h Open Interest expansion (`+1.8%`) |
| `HL_SL_ATR_MULTIPLIER` | `2.4` | Hyperliquid Stop-Loss ATR-14 distance multiplier (`2.4x ATR-14`) |
| `TP_SL_RATIO` | `2.0` | Engine A baseline R:R anchor for Gate 2/3 EV calibration (`1:2 R:R`) |
| `TP_SL_RATIO_MEAN_REV` | `1.6` | Engine B (`MEAN_REVERSION_SQUEEZE`) max TP ratio (capped at closer of 1.6R or VWAP) |
| `RUNNER_MAX_TP_R` | `4.0` | Engine A protective upper TP ceiling (`4.0R`) for stepped ratchet runners |
| `RATCHET_S1_TRIGGER_R` / `RATCHET_S1_LOCK_R` | `1.00` / `0.10` | Engine A Stage 1 ratchet: at `>= +1.00R`, lock SL to `entry +/- 0.10R` |
| `RATCHET_S2_TRIGGER_R` / `RATCHET_S2_LOCK_R` | `1.45` / `0.70` | Engine A Stage 2 ratchet: at `>= +1.45R`, lock SL to `entry +/- 0.70R` |
| `RATCHET_S3_TRIGGER_R` / `RATCHET_S3_FLOOR_R` / `RATCHET_S3_TRAIL_OFFSET_R` | `1.85` / `1.35` / `0.50` | Engine A Stage 3 runner: at `>= +1.85R`, floor `+1.35R` and trail `0.50R` behind peak |
| `MR_RATCHET_S1_TRIGGER_R` / `MR_RATCHET_S1_LOCK_R` | `0.85` / `0.10` | Engine B Stage 1 ratchet: at `>= +0.85R`, lock SL to `entry +/- 0.10R` |
| `MR_RATCHET_S2_TRIGGER_R` / `MR_RATCHET_S2_LOCK_R` | `1.25` / `0.65` | Engine B Stage 2 ratchet: at `>= +1.25R`, lock SL to `entry +/- 0.65R` |
| `HL_MAX_HOLD_HOURS_STAGNANT` | `18` | Stagnation time-stop closing HL trades in `[-0.30R, +0.40R]` after 18h (Stage 2+ exempt) |
| `ANOMALY_COOLDOWN_MINUTES` | `90` | Routine per-symbol Gate 2 cooldown |
| `EXTREME_BREAKOUT_MIN_COOLDOWN_MINUTES` | `30` | Hard anti-spam minimum lock + same-candle lock even on extreme HL breakouts |
| `MAX_GATE2_CALLS_PER_SCAN` | `3` | Maximum paid Gate 2 AI evaluations per scan cycle (matches parallel `Semaphore(3)`) |
| `MAX_HOURLY_AI_CALLS` | `4` | Rolling 60-minute paid Gate 2 AI call cap |
| `MAX_DAILY_AI_CALLS` | `40` | Rolling 24-hour paid Gate 2 AI call cap |
| `DAILY_AI_BREAKOUT_RESERVE` | `6` | Daily AI quota slots reserved for extreme breakouts |
| `POLYMARKET_MIN_SHARES` | `5.0` | Polymarket minimum order size in outcome shares |
| `POLYMARKET_MIN_EDGE` | `0.06` | Minimum Polymarket Event Sniper edge (`6c`) required for execution |
| `PM_MAX_ENTRY_PRICE` | `0.65` | Pre-Gate-2 & Gate 3 Polymarket max binary entry price sanity cap |
| `PM_MIN_RR_RATIO` | `0.40` | Pre-Gate-2 & Gate 3 Polymarket minimum implied R:R sanity floor |
| `PM_MAX_CHASE_DRIFT` | `0.05` | Post-Gate-2 Polymarket adverse live re-quote abort limit (`5 cents`) |
| `MAX_CHASE_DRIFT_R` / `MAX_CHASE_DRIFT_PCT` | `0.75` / `0.015` | Post-Gate-2 Hyperliquid loose flash-spike guard (`max(0.75 * sl_pct, 1.5%)`) |
| `CUSTOM_DNS_DOH_URL` | `https://cloudflare-dns.com/dns-query` | DNS-over-HTTPS resolver for sinkholed networks |
| `DEEPSEEK_API_KEY` | `""` | Primary Step 2A DeepSeek API key (`MOCK` for `$0` smoke mode) |
| `DEEPSEEK_BASE_URL` | `https://api.deepseek.com` | DeepSeek OpenAI-compatible API base URL |
| `DEEPSEEK_MODEL` | `deepseek-flash` | DeepSeek-V4.1-Flash API model ID (`deepseek-flash` per `/v1/models`) |
| `DEEPSEEK_MAX_SEARCH_CALLS` | `2` | Max built-in `web_search` / `web_fetch` calls per Step 2A evaluation |
| `GEMINI_API_KEY` | `""` | Google AI Studio Free Tier key (`$0`) for Step 2B `gemini-decision-1` |
| `GEMINI_DECISION_MODEL` | `gemini-decision-1` | Google Decisions API model identifier |
| `XAI_API_KEY` | `""` | Optional legacy fallback xAI API key (`grok-4.7`, used only if `DEEPSEEK_API_KEY` is empty) |
| `XAI_MODEL` | `grok-4.7` | Legacy xAI Responses API model identifier |
| `XAI_SEARCH_EFFORT` | `low` | Legacy xAI Step 2A reasoning effort |
| `XAI_JUDGE_EFFORT` | `medium` | Legacy xAI Step 2B fallback reasoning effort |
| `TELEGRAM_BOT_TOKEN` | `""` | Telegram Bot token for Command & Control notifications |
| `TELEGRAM_CHAT_ID` | `""` | Authorized Telegram chat ID |
| `TELEGRAM_ALLOWED_USER_ID` | `""` | Authorized Telegram sender user ID (required for live modes and group chats) |
| `SQLITE_DB_PATH` | `data/bolt.db` | SQLite WAL database path (co-locates `.bolt_heartbeat`) |
| `REPORTS_DIR` | `reports` | Output directory for `/export` and weekly/monthly CSV digests |
| `LOGS_DIR` | `logs` | Output directory for secret-redacted rotating `bolt.log` files |
| `TELEMETRY_EVENTS_PATH` | `data/telemetry_events.jsonl` | Ring-buffered schema v1.0 JSONL decision pipeline event stream |
| `TELEMETRY_MAX_EVENTS` | `500` | Maximum events retained in memory and on disk in `telemetry_events.jsonl` |
| `DASHBOARD_ACCESS_TOKEN` | `""` | Bearer / SSE / WS token protecting `/api/v1/*` on the read-only telemetry sidecar |
| `DASHBOARD_CORS_ORIGINS` | `""` | Optional comma-separated origins for standalone frontend deploys (e.g. Vercel) |
| `DASHBOARD_BIND_PORT` | `8080` | Localhost host port (`127.0.0.1:8080`) bound by the `bolt_dashboard` container |
| `DASHBOARD_HL_WS_URL` | `wss://api.hyperliquid.xyz/ws` | Upstream Hyperliquid WebSocket URL used by the on-demand dashboard market relay |
| `DASHBOARD_WATCHLIST_SYMBOLS` | `BTC,ETH,SOL,HYPE,NEAR,kPEPE,kBONK,XRP,SUI,DOGE` | Core ticker strip symbols tracked by the on-demand market relay (unioned with open positions) |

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

### Run the 30-Day Historical Hyperliquid Backtester ($0 Cost)

To replay real 15-minute Hyperliquid `candleSnapshot` (with 220-bar EMA-200 warmup) and hourly `fundingHistory` data through BOLT v2.0 Engine A (`MOMENTUM_BREAKOUT`) & Engine B (`MEAN_REVERSION_SQUEEZE`), Gate 3 `2.4x` ATR-14 SL / `2.0R` (`1.6R` MR) TP, `+1.80R` (`+1.25R` MR) Trailing BE, 4-hour per-symbol cooldown, 18h Stagnation Time-Stop, `3.5 bps` taker fees, and `4 bps` slippage on `$100.00` initial equity:

```bash
# 30-day default 10-coin basket
python scripts/backtest.py --days 30

# Include universal parameter sensitivity diagnostic sweep
python scripts/backtest.py --days 30 --sensitivity

# Custom basket with optional CSV export
python scripts/backtest.py --days 30 --coins BTC,ETH,SOL,HYPE,NEAR,kPEPE,kBONK,XRP,SUI,DOGE --csv reports/backtest_v2_results.csv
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

## 5. Docker, Real-Time Tactical Telemetry Sidecar & Linux VPS Deployment (2vCPU / 2GB RAM)

BOLT v2.1.2 runs two isolated non-root containers (`boltuser`, UID/GID `1000`) within a strict 2GB VPS RAM envelope:

- **`bolt_engine` (`1024m` RAM / `1.5` vCPU):** Core async trading engine with read-write mounts (`./data`, `./reports`, `./logs`), Docker JSON log rotation (`10m x 3`), and rotating application logs (`logs/bolt.log`, `5m x 5`). Emits non-blocking, fail-safe `schema_version: "1.0"` JSONL pipeline events into `data/telemetry_events.jsonl` (500-event ring buffer).
- **`bolt_dashboard` (`192m` RAM / `256m` memswap / `0.5` vCPU):** Isolated, strictly **READ-ONLY** FastAPI sidecar (`uvicorn --workers 1`, zero Node.js at runtime) serving the pre-built React 19 + Vite Swiss-Quant live telemetry UI at `/`, `GET /api/v1/health`, `GET /api/v1/snapshot`, `GET /api/v1/stream` (SSE), and `WS /api/v1/ws/market` (on-demand Hyperliquid `allMids` WebSocket relay). Mounts `./data:/app/data:ro`, opens SQLite with `mode=ro` + `PRAGMA query_only = ON`, exposes ZERO write endpoints, and receives ZERO trading/LLM/Telegram secrets.
  - **On-Demand WebSocket Market Relay (`dashboard/api/market_relay.py`):** Opens at most ONE shared upstream Hyperliquid WebSocket (`wss://api.hyperliquid.xyz/ws`, `allMids`) strictly while `>= 1` authenticated browser client is connected, and automatically closes upstream `15s` after the last client disconnects (0 idle CPU/RAM/bandwidth). Filters strictly to `DASHBOARD_WATCHLIST_SYMBOLS` union open SQLite position symbols, coalesces changed prices every `500ms`, and drives the live Watchlist Ticker Strip, Floating Equity (`uPnL`), per-position Mark Price / R-multiple / TP-SL distances / Live Mark Cursor, and Gate 1 `NEXT SCAN` countdown without modifying `bolt_engine`.

### Generate a Dashboard Access Token

```bash
# Generate a 256-bit random read-only access token and place it in .env as DASHBOARD_ACCESS_TOKEN
openssl rand -hex 32
```

### Safe Remote Access (Never Expose Port 8080 Publicly Without TLS)

The `dashboard` service binds exclusively to `127.0.0.1:8080` on the host. Use one of these secure access paths:

- **Cloudflare Tunnel (Recommended):** Point a Cloudflare Zero Trust / `cloudflared` ingress rule to `http://127.0.0.1:8080` with TLS + `DASHBOARD_ACCESS_TOKEN` enabled. SSE keepalives and WebSocket `ping`/`pong` keep streams alive across Cloudflare proxies.
- **SSH Local Port Forward:** `ssh -N -L 8080:127.0.0.1:8080 user@your-tokyo-vps` and browse `http://127.0.0.1:8080`.
- **Nginx / Caddy Reverse Proxy:** Terminate HTTPS on port 443, forward `/api/v1/stream` with `proxy_buffering off;` and `proxy_read_timeout 3600s;`, and forward `/api/v1/ws/market` with `Upgrade`/`Connection` WebSocket headers.

### Local Development & VPS Commands

```bash
# 1. Prepare host directories with non-root boltuser (UID/GID 1000) ownership
mkdir -p data reports logs && sudo chown -R 1000:1000 data reports logs

# 2. Build and start both bolt_engine and bolt_dashboard in the background
docker compose up -d --build

# 3. Zero-downtime dashboard-only rebuild/redeploy (leaves bolt_engine completely untouched)
docker compose up -d --build --no-deps dashboard

# 4. Monitor live container logs (tokens in SSE and WS URLs are automatically redacted)
docker compose logs -f --tail=100 bolt dashboard

# 5. Run the $0 Live Market Smoke Test inside the engine container
docker compose run --rm bolt python scripts/live_smoke_test.py

# 6. Export the Post-Mortem Audit CSV from the running engine container
docker compose exec bolt python scripts/export_audit_report.py

# 7. Local standalone dashboard build & test
cd dashboard/web && npm ci && npm run build
cd ../.. && uvicorn dashboard.api.main:app --host 127.0.0.1 --port 8080

# 8. Pull latest updates from GitHub on the VPS and redeploy
git pull && docker compose up -d --build
```

---

## 6. BOLT v2.1.2 Upgrade Summary

BOLT v2.1.2 is a surgical patch over v2.1.1 preserving Gate 1 quant math, Gate 2 Dual-Track AI verification and `2.0R` EV calibration, and the read-only SQLite/WS dashboard sidecar:

1. **Dynamic 3-Stage Monotonic Stepped Ratchet & Runner (Zero Partial Closes):**
   - Persists invariant `initial_stop_loss_price` alongside `ratchet_stage` and `runner_peak_price` on `trades` via backward-compatible SQLite `ALTER TABLE` migrations (`1R = abs(entry_price - initial_stop_loss_price)`).
   - **Engine A (`MOMENTUM_BREAKOUT`):** Keeps Gate 2/3 EV anchored strictly to `TP_SL_RATIO=2.0`, places protective upper TP ceiling at `RUNNER_MAX_TP_R=4.0`, and ratchets SL monotonically (`>= +1.00R -> +0.10R`, `>= +1.45R -> +0.70R`, `>= +1.85R -> +1.35R` floor + `peak - 0.50R` trail). Active Stage 2/3 runners are exempt from the 18-hour stagnation time-stop.
   - **Engine B (`MEAN_REVERSION_SQUEEZE`):** Preserves fixed TP at the closer of `1.6R` or `daily_vwap_price` with a 2-stage ratchet (`>= +0.85R -> +0.10R`, `>= +1.25R -> +0.65R`).
   - **Clean Exit Accounting:** Stage 1 stop-outs settle as `CLOSED_BE` (`TRAILING_BE_HIT`), excluded from `brier_tracking` failure penalties, Gate 3 Rule 1 consecutive-loss Circuit Breaker streaks, and Win Rate denominators (`W / L / BE`). Stage 2/3 profitable stop-outs settle as `CLOSED_TP_TRAIL` (`TRAILING_PROFIT_LOCK_HIT`, counted as Wins).
2. **5-Slot Concurrency ("Beast Capacity") Without Margin Starvation:**
   - Default limits upgraded to `MAX_CONCURRENT_OPEN_POSITIONS=5`, `MAX_MARGIN_ALLOCATION_PER_TRADE_PCT=0.25`, `MAX_GATE2_CALLS_PER_SCAN=3`, `MAX_HOURLY_AI_CALLS=4`, and `MAX_DAILY_AI_CALLS=40` so Hyperliquid (`70%`) holds up to 3 concurrent trades and Polymarket (`30%`) holds up to 2 concurrent trades simultaneously.
3. **Surgical Polymarket Risk Hygiene:**
   - Keeps the wide `-75%` binary SL while capping dollar risk (`stake_usd = min(quarter_kelly_usd, 2% equity / sl_distance_pct, 3% equity)`).
   - Pre-Gate-2 (`$0` AI) and Gate 3 entry/R:R sanity floor rejects extreme asymmetric traps (`entry_price > 0.65` or implied R:R `< 0.40`).
   - Same-Theme Polymarket Lock restricts concurrent Polymarket exposure to at most 1 active trade per normalized `macro_theme` (`BTC`, `ETH`, `SOL`, `MACRO_FED`, etc.) without restricting Hyperliquid positions.
4. **Parallel Gate 2 & Honest Paper Fill:**
   - Multiple shielded scan candidates evaluate concurrently through Gate 2 via `asyncio.gather` bounded by `asyncio.Semaphore(3)` with atomic Cost Shield quota reservation and serialized Gate 3/execution under `_funnel_lock`.
   - Post-Gate-2 live re-quote enforces a loose flash-spike guard (`STALE_PRICE_ABORT` on HL adverse drift `> max(0.75 * sl_pct, 1.5%)` or PM move `> 0.05` / `> 0.65`), fills PAPER orders at the fresh execution quote with rebased SL/TP, and persists `quote_drift_pct` and `total_exec_delay_ms`.
5. **Read-Only Dashboard Compatibility:**
   - Updated `dashboard/api/` and `dashboard/web/` for clean `W / L / BE` metrics, `CLOSED_TP_TRAIL` win attribution, active `ratchet_stage` badges (`S1 BE LOCK`, `S2 LOCK`, `S3 RUNNER`), and invariant `initial_stop_loss_price` range-bar rendering without modifying `dashboard/api/market_relay.py`.
