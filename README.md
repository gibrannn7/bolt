# BOLT: Quantitative Microstructure & Adversarial AI Trading Engine

BOLT is a capital-efficient, production-grade quantitative trading and prediction engine engineered for Python 3.12+, Clean Architecture, and SQLite WAL persistence. It targets two high-velocity liquidity venues:

1. **Hyperliquid DEX (`100%` Allocation when `ENABLE_POLYMARKET=false`; `70%` when enabled):** Crypto Perpetuals Microstructure & Narrative Anomaly Sniper.
2. **Polymarket CLOB (`ENABLE_POLYMARKET=false` by default; `30%` Allocation when enabled):** Short-Horizon Event Mispricing Sniper (resolution within 6 to 72 hours).

---

## 1. System Architecture (The 3-Gate Funnel -- BOLT v2.1.3)

```text
[Market Data Streams: Hyperliquid Info REST + Optional Polymarket Gamma/CLOB]
                                       |
                                       v
+-------------------------------------------------------------------------------+
| GATE 1: MULTI-REGIME DETERMINISTIC QUANT FILTER + BTC 4H REGIME (Pure Python) |
| - Adaptive BTC 4H Macro Regime: EMA20_4H + 6h/24h returns -> SEVERE_BEAR /    |
|   NEUTRAL / SEVERE_BULL (soft 0.50x counter-trend scaling, zero hard-blocks)  |
| - HL Engine A (MOMENTUM_BREAKOUT, HTF EMA-50/200 Aligned, Score >= 76/100):   |
|   Vol >= $2M, RVOL >= 2.2x, OI_1h >= +1.8%, dir CLV >= 0.65, basis <= 0.45%,  |
|   |VWAP_z| <= 1.5, BTC Macro Guard + Opposing Squeeze Funding Bonus           |
| - HL Engine B (MEAN_REVERSION_SQUEEZE, RSI-14 Exhaustion Reversal):           |
|   Vol >= $3M, RVOL >= 1.4x, |VWAP_z| >= 2.0, RSI-14 <= 24 / >= 76,            |
|   reversal CLV >= 0.58, crowded funding OR stalling/declining OI (<= +2.0%)   |
| - PM (Gated by ENABLE_POLYMARKET=false; 0 scans/0 AI when disabled):          |
|   Expanded entertainment/eSports denylist, Mode 1 Arb ($0 AI), Mode 2 Sniper  |
+-------------------------------------------------------------------------------+
                                       | (Top ~2% multi-regime setups)
                                       v
+-------------------------------------------------------------------------------+
| 4-LAYER PRE-GATE-2 COST, PACING & ANTI-SPAM SHIELD (Pure Python, $0 Cost)     |
| - Circuit Breaker, Open-Symbol, Margin/Pending Reserve (Open < 5, >= $10)     |
| - HL SL Bounds [0.5%, 3.5%] + 4h Post-SL Whipsaw Cooldown (CLOSED_SL only)    |
| - PM (when enabled): Entry<=0.58, R:R>=0.45, Same-Theme Lock, 240m stale CD   |
| - 90m Routine Cooldown; Hard 30m + Same-Candle Lock EVEN on Extreme Breakouts |
| - Top-3 per Scan, Max 4 AI Calls/Hr, Max 40 AI Calls/24h (6 breakout reserve) |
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
|   * TIER_3_HIGH: Self-calibrating (1.50% locked; 1.875% if N>=20 & Brier<0.22)|
|   * TIER_2_FULL: 1.50% equity risk (ev_r >= 0.45, trap < 0.25, score >= 62)   |
|   * TIER_1_HALF: 1.00% equity risk (ev_r >= 0.20, trap < 0.35, score >= 55)   |
+-------------------------------------------------------------------------------+
                                       | (Passes Tier 1/2/3 & Veto == False)
                                       v
+-------------------------------------------------------------------------------+
| GATE 3: RISK ENGINE, 15s STEPPED RATCHET & SMART CIRCUIT BREAKER              |
| - Portfolio Open-Risk Cap: 6.0% equity (BE-ratcheted positions count as $0;   |
|   scales down if room >= 0.75%, drops PORTFOLIO_RISK_CAP_REACHED if < 0.75%)  |
| - Hyperliquid: 2.4x ATR SL in [0.5%, 3.5%], 2.0x max leverage, 25% margin/trd,|
|   BTC 4H Regime 0.50x counter-trend scaling, $10 floor (<= 2.5% risk cap)     |
|   * Engine A: 4.0R TP ceiling; 3-stage ratchet (+1.00R->max(0.15R,20bps),     |
|     +1.45R->+0.70R, +1.85R->+1.35R floor & peak-0.50R trail; Stage 2+ exempt  |
|     from 18h stagnation time-stop); 15s allMids monitor (0 idle calls)        |
|   * Engine B: fixed TP min(1.6R, VWAP); 2-stage ratchet (+0.85R->max(0.15R,   |
|     20bps), +1.25R->+0.65R)                                                   |
| - Polymarket (when enabled): Risk-bounded stake (<=2% risk, <=3% stake),      |
|   post-rebase R:R>=0.45 / Entry<=0.58 guard, +35%/+60% profit-lock ratchet    |
| - Paper Execution: Realistic exchange-trigger SL fill (SL +/- 8 bps, no       |
|   double slippage deduction) + live re-quote loose spike guard                |
| - Smart Circuit Breaker (8h): Rule 1 (3 genuine losses, excl. CLOSED_BE) &    |
|   Rule 2 (-5.0% DD closes losing/unprotected trades, preserves BE+ winners)   |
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
│   ├── blueprint.md                 # Master architectural & math specification (v2.1.3)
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
    │   ├── test_bolt_v213.py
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
| `ENABLE_POLYMARKET` | `false` | Master Polymarket feature flag (`false` skips PM scans/AI & grants HL `100%` capital allocation; `true` restores `70/30`) |
| `PAPER_INITIAL_EQUITY_USD` | `100.00` | Starting dynamic ledger equity in USD |
| `MAX_CONCURRENT_OPEN_POSITIONS` | `5` | 5-slot Beast Capacity concurrent open position limit |
| `MAX_MARGIN_ALLOCATION_PER_TRADE_PCT` | `0.25` | Max margin allocation per trade (`25%` equity, prevents Layer 1 starvation) |
| `TIER1_RISK_PCT` / `TIER2_RISK_PCT` | `0.010` / `0.015` | Deterministic per-trade equity risk fractions for `TIER_1_HALF` (`1.00%`) and `TIER_2_FULL` (`1.50%`) |
| `TIER3_LOCKED_RISK_PCT` / `TIER3_UNLOCKED_RISK_PCT` | `0.015` / `0.01875` | Self-calibrating `TIER_3_HIGH` risk (`1.50%` locked until Brier criteria pass, `1.875%` unlocked) |
| `TIER3_MIN_TRADES_UNLOCK` / `TIER3_BRIER_UNLOCK_THRESHOLD` | `20` / `0.22` | Minimum resolved Brier samples (`20`) and rolling mean Brier ceiling (`< 0.22`) required to unlock Tier 3 |
| `MAX_PORTFOLIO_OPEN_RISK_PCT` | `0.060` | Hard cap on total unprotected open SL downside risk (`6.0%` equity; BE-ratcheted positions count as `$0`) |
| `HL_TAKER_FEE_BPS` | `3.5` | Hyperliquid taker fee in basis points (`0.035%`) |
| `HL_MIN_ORDER_USD` | `10.00` | Hyperliquid minimum exchange order notional (`$10.00`, floor risk capped at `<= 2.5%` equity) |
| `HL_MIN_RVOL` | `2.2` | Gate 1 Hyperliquid Engine A minimum 15m Relative Volume floor |
| `HL_MIN_OI_DELTA_1H` | `0.018` | Gate 1 Hyperliquid Engine A minimum 1h Open Interest expansion (`+1.8%`) |
| `HL_MAX_BREAKOUT_VWAP_ZSCORE` | `1.5` | Engine A (`MOMENTUM_BREAKOUT`) max directional VWAP z-score cap (Engine B untouched at `>= 2.0`) |
| `HL_SL_ATR_MULTIPLIER` | `2.4` | Hyperliquid Stop-Loss ATR-14 distance multiplier (`2.4x ATR-14`) |
| `HL_MIN_SL_DISTANCE_PCT` / `HL_MAX_SL_DISTANCE_PCT` | `0.005` / `0.035` | Pre-Gate-2 (`$0` AI) & Gate 3 Hyperliquid SL distance bounds (`[0.5%, 3.5%]`) |
| `SYMBOL_SL_COOLDOWN_HOURS` | `4` | Per-symbol whipsaw cooldown after a genuine `CLOSED_SL` (`STOP_LOSS_HIT`) only |
| `COUNTER_TREND_RISK_SCALE` | `0.50` | Adaptive BTC 4H Regime soft risk multiplier on counter-trend Engine A breakouts (`SEVERE_BEAR` LONG / `SEVERE_BULL` SHORT) |
| `TP_SL_RATIO` | `2.0` | Engine A baseline R:R anchor for Gate 2/3 EV calibration (`1:2 R:R`) |
| `TP_SL_RATIO_MEAN_REV` | `1.6` | Engine B (`MEAN_REVERSION_SQUEEZE`) max TP ratio (capped at closer of 1.6R or VWAP) |
| `RUNNER_MAX_TP_R` | `4.0` | Engine A protective upper TP ceiling (`4.0R`) for stepped ratchet runners |
| `RATCHET_S1_TRIGGER_R` / `RATCHET_S1_LOCK_R` | `1.00` / `0.15` | Engine A Stage 1 ratchet: at `>= +1.00R`, lock SL to `entry +/- max(0.15R, 20 bps)` |
| `RATCHET_S2_TRIGGER_R` / `RATCHET_S2_LOCK_R` | `1.45` / `0.70` | Engine A Stage 2 ratchet: at `>= +1.45R`, lock SL to `entry +/- 0.70R` |
| `RATCHET_S3_TRIGGER_R` / `RATCHET_S3_FLOOR_R` / `RATCHET_S3_TRAIL_OFFSET_R` | `1.85` / `1.35` / `0.50` | Engine A Stage 3 runner: at `>= +1.85R`, floor `+1.35R` and trail `0.50R` behind peak |
| `MR_RATCHET_S1_TRIGGER_R` / `MR_RATCHET_S1_LOCK_R` | `0.85` / `0.15` | Engine B Stage 1 ratchet: at `>= +0.85R`, lock SL to `entry +/- max(0.15R, 20 bps)` |
| `MR_RATCHET_S2_TRIGGER_R` / `MR_RATCHET_S2_LOCK_R` | `1.25` / `0.65` | Engine B Stage 2 ratchet: at `>= +1.25R`, lock SL to `entry +/- 0.65R` |
| `PAPER_SL_TRIGGER_SLIPPAGE_BPS` | `8.0` | Realistic exchange-trigger paper SL slippage (`8 bps` off `stop_loss_price`, zero double-deduction) |
| `POSITION_MONITOR_INTERVAL_SECONDS` | `15` | Fast open-position `allMids` monitor interval (skips polling completely when 0 positions open) |
| `CIRCUIT_BREAKER_HOURS` | `8` | Smart Circuit Breaker lockout duration (`8h`; Rule 2 preserves protected BE+ winners) |
| `HL_MAX_HOLD_HOURS_STAGNANT` | `18` | Stagnation time-stop closing HL trades in `[-0.30R, +0.40R]` after 18h (Stage 2+ exempt) |
| `ANOMALY_COOLDOWN_MINUTES` | `90` | Routine per-symbol Gate 2 cooldown |
| `EXTREME_BREAKOUT_MIN_COOLDOWN_MINUTES` | `30` | Hard anti-spam minimum lock + same-candle lock even on extreme HL breakouts |
| `MAX_GATE2_CALLS_PER_SCAN` | `3` | Maximum paid Gate 2 AI evaluations per scan cycle (matches parallel `Semaphore(3)`) |
| `MAX_HOURLY_AI_CALLS` | `4` | Rolling 60-minute paid Gate 2 AI call cap |
| `MAX_DAILY_AI_CALLS` | `40` | Rolling 24-hour paid Gate 2 AI call cap |
| `DAILY_AI_BREAKOUT_RESERVE` | `6` | Daily AI quota slots reserved for extreme breakouts |
| `POLYMARKET_MIN_SHARES` | `5.0` | Polymarket minimum order size in outcome shares |
| `POLYMARKET_MIN_EDGE` | `0.06` | Minimum Polymarket Event Sniper edge (`6c`) required for execution |
| `PM_MAX_ENTRY_PRICE` | `0.58` | Pre-Gate-2, Gate 3 & post-rebase Polymarket max binary entry price cap |
| `PM_MIN_RR_RATIO` | `0.45` | Pre-Gate-2, Gate 3 & post-rebase Polymarket minimum implied R:R floor |
| `PM_STALE_COOLDOWN_MINUTES` | `240` | Adaptive 4-hour Polymarket cooldown after a `step2a-short-circuit` rejection |
| `PM_RATCHET_S1_PCT` / `PM_RATCHET_S2_PCT` | `0.35` / `0.60` | Polymarket monotonic profit-lock ratchet (`+35% -> 1.05x entry`, `+60% -> 1.25x entry`) |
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
   - Enforces real exchange minimum order floors (`$10.00` notional on Hyperliquid; `5.0` shares and `$1.00` on Polymarket). If tier risk sizing yields a notional below `$10.00` on Hyperliquid, Gate 3 scales up to the `$10.00` floor **only if** total stop-loss risk remains `<= 2.5%` of current equity and available margin suffices.
   - Deducts entry/exit taker fees (`0.035%` on Hyperliquid), models realistic exchange-trigger SL exit fills (`SL +/- 8 bps` with zero double-deduction of exit slippage), locks/unlocks margin dynamically, and tracks intrabar `max_favorable_excursion_pct` (MFE) and `max_adverse_excursion_pct` (MAE) every `15s` while positions are open.
2. **`SEMI_AUTO` Mode:**
   - Sends formatted trade proposals to Telegram with `[Approve Trade]` and `[Reject Trade]` inline callback buttons before dispatching orders.
3. **`FULL_AUTO` Mode:**
   - Automatically signs and dispatches approved orders to Hyperliquid (`hyperliquid-python-sdk`) and (when `ENABLE_POLYMARKET=true`) Polymarket (`py-clob-client`) while enforcing the 8-hour Smart Circuit Breaker.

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

# Run continuous production event loops (5m Hyperliquid / optional 10m Polymarket / 15s Fast Monitor / 60s Reconciliation)
python main.py
```

---

## 5. Docker, Real-Time Tactical Telemetry Sidecar & Linux VPS Deployment (2vCPU / 2GB RAM)

BOLT v2.1.3 runs two isolated non-root containers (`boltuser`, UID/GID `1000`) within a strict 2GB VPS RAM envelope:

- **`bolt_engine` (`1024m` RAM / `1.5` vCPU):** Core async trading engine with read-write mounts (`./data`, `./reports`, `./logs`), Docker JSON log rotation (`10m x 3`), and rotating application logs (`logs/bolt.log`, `5m x 5`). Emits non-blocking, fail-safe `schema_version: "1.0"` JSONL pipeline events (including per-cycle `REGIME_STATUS`) into `data/telemetry_events.jsonl` (500-event ring buffer).
- **`bolt_dashboard` (`192m` RAM / `256m` memswap / `0.5` vCPU):** Isolated, strictly **READ-ONLY** FastAPI sidecar (`uvicorn --workers 1`, zero Node.js at runtime) serving the pre-built React 19 + Vite Swiss-Quant live telemetry UI at `/`, `GET /api/v1/health`, `GET /api/v1/overview`, `GET /api/v1/snapshot`, `GET /api/v1/stream` (SSE), and `WS /api/v1/ws/market` (on-demand Hyperliquid `allMids` WebSocket relay). Mounts `./data:/app/data:ro`, opens SQLite with `mode=ro` + `PRAGMA query_only = ON`, exposes ZERO write endpoints, and receives ZERO trading/LLM/Telegram secrets.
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

---

## 7. BOLT v2.1.3 Upgrade Summary

BOLT v2.1.3 is a forensic-driven surgical patch built on v2.1.2 (`fe6416a`) while keeping Dual-Track Gate 2 (`DeepSeek-V4.1-Flash` + `gemini-decision-1`), parallel `Semaphore(3)`, Engine A/B core quant filters and stepped ratchets, `5`-slot concurrency, and `dashboard/api/market_relay.py` intact:

1. **Polymarket Feature Flag (`ENABLE_POLYMARKET=false`) & Latent Hardening:**
   - Default `ENABLE_POLYMARKET=false` skips all Polymarket scans, snapshots, and Gate 2 calls (`0` AI / `0` Gamma-CLOB overhead) while automatically granting Hyperliquid **`100%`** effective capital allocation (restoring `70/30` whenever `ENABLE_POLYMARKET=true`). Pre-existing open Polymarket positions continue reconciling cleanly.
   - When enabled, enforces an expanded entertainment/cinema/eSports denylist pre-Gate-2, `240`-minute stale-news cooldown after `step2a-short-circuit`, strict pre-Gate-2 and post-rebase implied R:R (`>= 0.45`) / entry (`<= 0.58`) checks (`PM_RR_POST_REQUOTE_REJECT`), and a 2-stage Polymarket monotonic profit-lock ratchet (`+35% -> 1.05x entry`, `+60% -> 1.25x entry`).
2. **Self-Calibrating Conviction Tiers & Portfolio Open-Risk Cap:**
   - Deterministic tier caps: `TIER_1_HALF = 1.00%`, `TIER_2_FULL = 1.50%`, and self-calibrating `TIER_3_HIGH` locked at `1.50%` until `brier_sample_count >= 20` AND `rolling_mean_brier < 0.22` (automatically unlocking `1.875%`).
   - Enforces `MAX_PORTFOLIO_OPEN_RISK_PCT=0.060` (`6.0%` equity) across open positions: BE-ratcheted positions (`ratchet_stage >= 1` at/beyond entry) count as `$0.00` open risk; partial room `>= 0.75%` scales new trade risk down cleanly; room `< 0.75%` drops cleanly with `PORTFOLIO_RISK_CAP_REACHED`.
3. **Surgical Hyperliquid Entry Hygiene & Adaptive BTC 4H Regime Scaling:**
   - Tightens Engine A VWAP extension cap via `HL_MAX_BREAKOUT_VWAP_ZSCORE=1.5` (Engine B untouched at `>= 2.0`), enforces SL distance bounds `[0.5%, 3.5%]` pre-Gate-2 (`$0` AI) and post-rebase Gate 3, and applies a `4`-hour per-symbol whipsaw cooldown strictly after genuine `CLOSED_SL` (`STOP_LOSS_HIT`) exits (never after `CLOSED_BE`, `CLOSED_TP`, or `CLOSED_TP_TRAIL`).
   - Computes BTC 4H macro regime (`EMA20_4H`, `btc_6h_chg_pct`, `btc_24h_chg_pct` -> `SEVERE_BEAR`, `NEUTRAL`, `SEVERE_BULL`; fail-open to `NEUTRAL` on API errors) once per Hyperliquid scan cycle, applying soft `0.50x` counter-trend risk scaling on Engine A without hard-blocking trades and emitting `REGIME_STATUS` telemetry.
4. **Realistic Paper Stop-Trigger Fills, Fee-Covering BE Floor & 15s Monitor:**
   - Paper SL fills anchor to `stop_loss_price +/- PAPER_SL_TRIGGER_SLIPPAGE_BPS (8.0 bps)` (eliminating stale polling gap-fill misclassifications) with zero double-deduction of exit slippage in `realized_pnl_usd`, while TP fills cleanly at `take_profit_price`.
   - Raises Stage 1 BE lock to `max(0.15R, 20 bps)` so `CLOSED_BE` exits cover round-trip taker fees and stop slippage.
   - Adds a lightweight `15s` open-position `allMids` monitor loop (`POSITION_MONITOR_INTERVAL_SECONDS=15`) that skips polling completely when 0 positions are open.
5. **Smart Circuit Breaker (`8h` Cooldown & Preserve Protected Winners):**
   - Reduces `CIRCUIT_BREAKER_HOURS` from `24` to `8`. On Rule 2 drawdown (`<= -5.0%`), blocks new entries, cancels resting entry orders, and closes only unprotected or losing positions (`ratchet_stage == 0` OR `uPnL < 0`) while preserving risk-free protected winners (`ratchet_stage >= 1` AND `uPnL >= 0`) and keeping their live exchange SL/TP triggers untouched.
6. **Audit Exporter & Read-Only Dashboard Parity:**
   - `audit_exporter.py` backward-compatibly exports all 6 v2.1.2/v2.1.3 forensic `trades` columns (`initial_stop_loss_price`, `ratchet_stage`, `runner_peak_price`, `macro_theme`, `quote_drift_pct`, `total_exec_delay_ms`).
   - Read-only sidecar exposes `GET /api/v1/overview` (`btc_regime`, `circuit_breaker`, `portfolio_open_risk_usd`, `portfolio_max_risk_usd`, `polymarket_enabled`), and the Swiss-Quant UI renders matte `REGIME` and `RISK` badges in `HeaderBar` plus a conditional slim crimson Circuit Breaker countdown banner below `MarketTickerStrip`.
