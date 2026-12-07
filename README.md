# BOLT: Quant-First All-Weather Hyperliquid Trading Engine (v3.0.2)

BOLT v3.0.2 is a walk-forward validated, capital-efficient quantitative perpetuals trading engine engineered for Python 3.12+, Clean Architecture, strict `Decimal` / Pydantic v2 immutability, and SQLite WAL persistence. Active capital and execution run **100% on Hyperliquid DEX Perpetuals** (`ENABLE_POLYMARKET=false` by default, while keeping all mature Polymarket modules intact behind the feature flag).

---

## 1. System Architecture (BOLT v3.0.2 — Calibrated Quant-First Engine)

```text
[Market Data Streams: Hyperliquid Info REST (100h 15m/1h Candles, L2 Book, OI, Funding)]
                                       |
      +--------------------------------+--------------------------------+
      |                                                                 |
      v                                                                 v
+---------------------------------------------------+   +-------------------------------+
| MULTI-STRATEGY QUANT SUITE (Pure Python, <500ms)  |   | ASYNC AI HAZARD & MACRO RADAR |
| - Pre-Filter: Top-30 liquid HL perps by 24h vol   |   | (Out-of-Band, Every 60m)      |
|   (`HL_PREFILTER_TOP_LIQUID_COINS=30`) + OI/MR    |   | - DeepSeek-Flash web_search + |
| - Engine A (MOMENTUM_BREAKOUT, 5m scan — ACTIVE): |   |   1 fast retry (1.5s) +       |
|   100h lookback (15m EMA50/200 + 1H EMA20/50 +    |   |   gemini-decision-1 fallback  |
|   full 4H EMA20 slope), ADX-14 >= 25.0, 20-bar    |   | - Writes SQLite + <1ms O(1)   |
|   Donchian, RVOL >= 2.2x, CLV >= 0.65, Score >=76 |   |   hazard_blacklist (6h-24h)   |
|   (OI_1h >= -1.5% collapse guard + 15m liq guard  |   | - Persists `ai_radar_calls`   |
|   > -3.0%, extra score bonus when OI_1h >= +1.8%) |   |   synced to Dashboard 24h cap |
| - Engine B (MEAN_REVERSION_SQUEEZE, 5m — ACTIVE): |   | - Zero-blocking fallback on   |
|   Vol >= $3M, RVOL >= 1.4x, |VWAP_z| >= 2.0,      |   |   API error or 6h staleness   |
|   RSI-14 <= 24 / >= 76, CLV >= 0.65, Hyperliquid  |   +---------------+---------------+
|   crowded funding (>= 0.10 bps/hr) or stalling OI |                   |
| - Engine C (CROSS_SECTIONAL_ROTATION — OPT-IN):   |                   | (<1ms O(1) lookup)
|   Preserved behind `ENABLE_ENGINE_C=false`        |                   |
+-------------------------+-------------------------+                   |
                          |                                             |
                          +----------------------+----------------------+
                                                 v
+-------------------------------------------------------------------------------+
| PRE-EXECUTION SHIELD & QUANT-FIRST FAST PATH ($0 Sync AI Latency, <500ms)     |
| - <1ms Hazard Blacklist veto (`HAZARD_BLACKLIST`), BTC counter-trend block    |
| - Volatility Bounds Guard: SL < 0.5% (`TIGHT_SL_NOISE_REJECT`) or > 4.0%      |
|   (`WIDE_SL_VOLATILITY_REJECT`) dropped at $0 cost                            |
| - Daily Over-Trading Ceiling: `MAX_DAILY_NEW_TRADES=6` (`DAILY_TRADE_CAP`)    |
| - Legacy Synchronous Gate 2 preserved behind `LEGACY_SYNC_GATE2_ENABLED=false`|
| - Legacy Polymarket suite preserved behind `ENABLE_POLYMARKET=false`          |
+-------------------------------------------------------------------------------+
                                                 |
                                                 v
+-------------------------------------------------------------------------------+
| GATE 3: ANTI-MARTINGALE HOUSE-MONEY RISK ENGINE & ASYMMETRIC RUNNER           |
| - Dynamic Regimes: DEFENSE (1.0% / 2.0x) | BASE (1.5% / 2.5x) |               |
|   BEAST_1 (2.0% / 3.0x) | BEAST_2 (2.5% / 3.5x), hard clamp <= 2.75%/trade    |
| - Portfolio Cap: 5 concurrent trades, Net Directional Cap <= 3 same direction |
|   (paired opposite Engine C legs allowed), 8h CB cooldown / -8.0% daily DD    |
| - Asymmetric Partial-TP1 + ATR Chandelier Runner (notional >= $24):           |
|   * Stage 1 (+1.20R): SL -> +0.12R                                            |
|   * Stage 2 (+1.80R): Harvest 50% (`PARTIAL_TP1_FILLED`), SL -> +0.25R        |
|   * Stage 3 (Uncapped Runner): Trail `1.5*ATR_15m` (tightens to `1.1*ATR`     |
|     past +4.0R), monotonic, exits as `CLOSED_TP_RUNNER`                       |
|   * Fallback (< $24 notional): v2.2 2-stage stepped ratchet SL + fixed 2.2R   |
+-------------------------------------------------------------------------------+
                                                 |
                                                 v
+-------------------------------------------------------------------------------+
| MAKER-FIRST EXECUTION, LEDGER, DASHBOARD v3.0 & TELEGRAM C2                   |
| - LIVE: Post-Only (`Alo`) on L2 top-of-book (1.5 bps maker), 3.0s timeout ->  |
|   cancel + IOC fallback (4.5 bps taker) with atomic SL/TP brackets            |
| - PAPER: L2 passive maker simulation (1.5 bps, $0 slippage) vs taker fallback |
| - Read-Only Dashboard Sidecar (`192m` RAM, `./data:/app/data:ro`): Live WS    |
|   Relay, SVG Position Chart Drawer (TP1 / Runner Peak), AI Radar & Regime     |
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
│   ├── api/                         # Isolated read-only FastAPI sidecar (GET + WS relay + 30s candle cache)
│   └── web/                         # React 19 + TS + Vite + Tailwind v4 Swiss-Quant live telemetry UI
├── docs/
│   ├── blueprint.md                 # Master architectural & math specification (v3.0.1)
│   ├── gemini_decision_api.md       # Google gemini-decision-1 REST Decisions API spec (legacy sync Gate 2)
│   ├── hyperliquid_api.md           # Hyperliquid Info/Exchange REST & SDK spec
│   ├── polymarket_api.md            # Polymarket Gamma & CLOB batch API spec (behind ENABLE_POLYMARKET)
│   └── xai_grok_api.md              # Legacy xAI grok-4.7 Responses API & JSON schema spec
├── logs/
│   └── .gitkeep                     # Persistent rotating runtime logs (logs/bolt.log, 5MB x 5)
├── reports/
│   └── .gitkeep                     # Exported post-mortem, digest & optional backtest reports
├── scripts/
│   ├── backtest_v3.py               # Multi-regime Hyperliquid v2.0 vs v3.0.1 Taker/Maker + Attribution + Walk-Forward
│   ├── backtest.py                  # Legacy v2.0 30-day Hyperliquid backtester
│   ├── live_smoke_test.py           # Mainnet read-only + $0 paper smoke test
│   └── export_audit_report.py       # Post-mortem CSV/Excel audit report exporter
├── main.py                          # Application entrypoint & async task orchestrator
├── src/
│   ├── config/
│   │   └── settings.py              # Pydantic BaseSettings loading from .env
│   ├── domain/
│   │   ├── enums.py                 # VenueType, StrategyType, RiskRegimeMode, MacroBias, OrderStatus
│   │   ├── dtos.py                  # Immutable Pydantic v2 DTOs (frozen=True)
│   │   ├── precision.py             # Hyperliquid 5-sig-fig & Polymarket tick rounding helpers
│   │   └── interfaces.py            # Protocols and Abstract Base Classes
│   ├── use_cases/
│   │   ├── ai_radar_service.py      # Async AI Hazard Blacklist & Macro Radar (<1ms O(1) cache)
│   │   ├── engine_c_cross_sectional.py # 4H Cross-Sectional Factor Rotation sleeve (60/25/15)
│   │   ├── gate1_quant_filter.py    # Engine A/B HL filters + BTC HTF regime (+ legacy PM filters)
│   │   ├── gate2_ai_verifier.py     # Legacy synchronous Dual-Track AI verifier (LEGACY_SYNC_GATE2_ENABLED)
│   │   ├── gate3_risk_engine.py     # House-money regimes, Net Directional Cap, Chandelier & CB
│   │   └── portfolio_manager.py     # Dynamic ledger, Partial-TP1 + Runner, Maker-First, MFE/MAE, Brier
│   └── infrastructure/
│       ├── db/
│       │   ├── sqlite_client.py     # Async SQLite connection manager (PRAGMA journal_mode=WAL)
│       │   ├── repositories.py      # CRUD for ledger, trades, hazards, macro_radar_state, metrics
│       │   └── audit_exporter.py    # CSV post-mortem exporter with formula-injection hardening
│       ├── venues/
│       │   ├── hyperliquid_client.py# Hyperliquid Info/Exchange + L2 book + Maker-First Alo/IOC
│       │   └── polymarket_client.py # Legacy Polymarket Gamma/CLOB client (behind ENABLE_POLYMARKET)
│       ├── llm/
│       │   ├── router.py            # DeepSeek-V4.1-Flash AI Radar + legacy Step 2A/2B router
│       │   └── prompts.py           # AI Radar hazard/macro schemas + legacy Dual-Track prompts
│       ├── notifications/
│       │   └── telegram_bot.py      # ASCII-prefixed Telegram C2 (/status, /pnl, /export, /halt)
│       └── telemetry/
│           └── event_bus.py         # Fail-safe ring-buffered JSONL emitter (schema v1.0, max 500)
└── tests/
    ├── unit/
    │   ├── test_bolt_v2.py
    │   ├── test_bolt_v22.py
    │   ├── test_bolt_v3.py
    │   ├── test_dtos.py
    │   ├── test_gate1_math.py
    │   ├── test_gate2_verifier.py
    │   ├── test_gate3_risk.py
    │   ├── test_live_execution.py
    │   ├── test_market_ws_relay.py
    │   └── test_telemetry_and_dashboard_api.py
    └── integration/
        ├── test_paper_execution.py
        ├── test_live_hardening.py
        └── test_observability_and_digests.py
```

---

## 2. Quickstart & Configuration (BOLT v3.0.2)

### Prerequisites & Installation

```bash
# Python 3.12+ with SQLite 3 (WAL mode enabled automatically)
pip install -e ".[dev]"

# Optional: live venue execution SDKs (hyperliquid-python-sdk, py-clob-client, aiogram)
pip install -e ".[venues,dev]"

cp .env.example .env
```

### Key Configuration Variables (`.env`)

| Variable | Default | Description |
| :--- | :--- | :--- |
| `EXECUTION_MODE` | `PAPER` | `PAPER`, `SEMI_AUTO`, or `FULL_AUTO` |
| `PAPER_INITIAL_EQUITY_USD` | `100.00` | Starting dynamic ledger equity in USD |
| `ENABLE_POLYMARKET` | `false` | Shifts 100% active capital to Hyperliquid when `false`; preserves Polymarket modules when `true` |
| `LEGACY_SYNC_GATE2_ENABLED` | `false` | Quant-First `<500ms` execution when `false`; restores legacy sync Gate 2 when `true` |
| `AI_RADAR_INTERVAL_MINUTES` | `60` | Background DeepSeek-Flash (with retry + `gemini-decision-1` fallback) radar cadence (`24/day`) |
| `HL_PREFILTER_TOP_LIQUID_COINS` | `30` | Always evaluate top N liquid Hyperliquid perpetuals by 24h volume every 5m cycle |
| `HL_MIN_ADX_15M` | `25.0` | Closed-candle 15m Wilder ADX-14 trend-strength floor for Engine A (`0` disables) |
| `HL_REQUIRE_1H_EMA_TREND` | `true` | Requires 1H `EMA20 > EMA50` (`<` for SHORT) + full 4H `EMA20` slope guard (`100h` fetch) |
| `HL_DONCHIAN_BREAKOUT_BARS` | `20` | Structure breakout lookback requiring closed bar above prior 20-bar high (or below low) |
| `MAX_DAILY_NEW_TRADES` | `6` | Hard UTC-day ceiling on newly opened trades (`DAILY_TRADE_CAP` in Gate 3) |
| `ENABLE_ENGINE_C` | `false` | Opt-in Cross-Sectional Rotation sleeve (disabled by default after OOS PF `< 1.0` validation) |
| `ENGINE_C_INTERVAL_HOURS` | `12` | Rebalance check cadence when `ENABLE_ENGINE_C=true` |
| `ENGINE_C_MIN_HOLD_HOURS` | `24` | Minimum hold duration before rank-drop rotation exits (hazards still exit immediately) |
| `ENGINE_C_HOLD_TOP_K` | `5` | Hysteresis hold band (enter Top-2/Bottom-2, hold until rank drops past Top-5/Bottom-5) |
| `ENGINE_C_MIN_ZSCORE_SPREAD` | `1.0` | Minimum Top-vs-Bottom cross-sectional z-score spread required for Engine C entry |
| `MAKER_FIRST_ENABLED` | `true` | Enables Post-Only (`Alo`) maker entry on L2 top-of-book with IOC fallback |
| `MAKER_TIMEOUT_SECONDS` | `3.0` | Seconds to rest live `Alo` maker entry before cancelling and falling back to IOC |
| `HL_MAKER_FEE_BPS` | `1.5` | Hyperliquid maker fee in basis points (`0.015%`) |
| `HL_TAKER_FEE_BPS` | `4.5` | Hyperliquid Tier-0 taker fee in basis points (`0.045%`) |
| `HL_SL_ATR_MULTIPLIER` | `2.4` | Hyperliquid Stop-Loss ATR-14 multiplier (`2.4x ATR-14`) |
| `HL_MIN_SL_DISTANCE_PCT` | `0.005` | Noise-stop floor rejecting stops tighter than `0.5%` (`TIGHT_SL_NOISE_REJECT`) |
| `HL_MAX_SL_DISTANCE_PCT` | `0.040` | Volatility cliff ceiling rejecting stops wider than `4.0%` (`WIDE_SL_VOLATILITY_REJECT`) |
| `PARTIAL_TP_MIN_NOTIONAL_USD` | `24.00` | Minimum notional required for 50% Partial-TP1 + Uncapped ATR Runner (below falls back to 2.2R ratchet) |
| `RUNNER_ATR_MULTIPLIER` | `1.5` | Stage 3 ATR Chandelier trailing distance (`1.5 * ATR_15m`, tightening to `1.1 * ATR` past `+4.0R`) |
| `MAX_CONCURRENT_OPEN_POSITIONS` | `5` | Maximum concurrent open positions across Engines A, B, and C |
| `MAX_SAME_DIRECTION_POSITIONS` | `3` | Net Directional Cap (`DIR_CAP`): max 3 concurrent LONGs or 3 SHORTs (paired opposite legs allowed) |
| `MAX_PORTFOLIO_OPEN_RISK_PCT` | `0.060` | Base max open portfolio SL risk (`6.0%` equity; dynamically scaled by risk regime) |
| `CIRCUIT_BREAKER_HOURS` | `8` | Circuit Breaker cooldown duration (8h; auto-resumes into `DEFENSE` regime) |
| `MAX_DAILY_DRAWDOWN_PCT` | `0.080` | Rule 2 rolling 24h realized + unrealized drawdown halt limit (`-8.0%`) |
| `DEEPSEEK_API_KEY` | `""` | DeepSeek API key powering out-of-band AI Radar (`MOCK` for `$0` smoke mode) |
| `DEEPSEEK_MODEL` | `deepseek-flash` | DeepSeek-V4.1-Flash API model ID |
| `TELEGRAM_BOT_TOKEN` | `""` | Telegram Bot token for Command & Control notifications |
| `DASHBOARD_ACCESS_TOKEN` | `""` | Bearer / SSE / WS token protecting `/api/v1/*` on the read-only telemetry sidecar |

---

## 3. BOLT v3.0 Institutional Risk, Runner & Execution Reference

### Anti-Martingale House-Money Risk Regimes

| Regime | Trigger Condition | Base Risk / Trade | Max Portfolio Open Risk | Max Leverage | Notes |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `DEFENSE` | Equity `< 95%` start, DD from peak `>= 6%`, loss streak `>= 2`, or post-CB recovery | `1.00%` | `4.0%` | `2.0x` | Automatic protective downshift after Circuit Breaker |
| `BASE` | Default normal operating band | `1.50%` | `6.0%` | `2.5x` | Quant score fine-multiplier (`0.85x` / `1.00x` / `1.15x`) |
| `BEAST_1` | Equity `> +5%` above start, DD `< 4%`, loss streak `0` | `2.00%` | `7.5%` | `3.0x` | House-money compounding tier 1 |
| `BEAST_2` | Equity `> +15%` above start, DD `< 3%`, loss streak `0` | `2.50%` | `8.5%` | `3.5x` | Hard single-trade clamp strictly `<= 2.75%` equity |

### Asymmetric Partial-TP1 + ATR Chandelier Runner Lifecycle

- **Runner-Eligible Trades (`position_size_usd >= $24.00`, non-Mean-Reversion):**
  1. **Stage 1 (`>= +1.20R`):** Ratchets Stop-Loss to `entry +/- 0.12R` (`ratchet_stage=1`). Stopping out closes as `CLOSED_BE` (Brier-neutral).
  2. **Stage 2 (`>= +1.80R`):** Harvests `50%` of units (`PARTIAL_TP1_FILLED`), credits realized partial PnL directly to `account_ledger`, unlocks `50%` of `margin_locked_usd`, ratchets SL to `entry +/- 0.25R` (`ratchet_stage=2`), and activates the uncapped Runner (`partial_tp_taken=true`).
  3. **Stage 3 (Uncapped Runner):** Tracks live `runner_peak_price` and trails SL monotonically behind peak by `1.5 * ATR_15m` (tightening to `1.1 * ATR_15m` once unrealized profit exceeds `+4.0R`), floored at `entry +/- 0.25R`. Stopping out closes as `OrderStatus.CLOSED_TP_RUNNER` (`TRAILING_RUNNER_HIT`, `actual_outcome=1`) with exact zero-double-count PnL reconciliation.
- **Small-Notional Fallback (`position_size_usd < $24.00`):** Automatically falls back to the v2.2 2-stage stepped ratchet SL (`+1.25R -> +0.10R`, `+1.60R -> +0.80R`) with fixed `2.2R` TP so Hyperliquid's `$10` minimum notional floor is never violated on partial closes.

---

## 4. Verification, Multi-Regime Backtester & Audit Reporting

### Run the Test Suite

```bash
python -X faulthandler -m pytest -v -p no:cacheprovider -o faulthandler_timeout=30
```

### Run the 90-Day Multi-Regime Hyperliquid Backtester (`scripts/backtest_v3.py`)

Compares `v2.0 Fixed-2R Baseline`, `v3.0.1 Calibrated (Taker-Only)`, and `v3.0.1 Calibrated (Maker-First)` side by side with Per-Engine Attribution (`ENGINE_A_BREAKOUT`, `ENGINE_B_SQUEEZE`, `ENGINE_C_ROTATION`, plus standalone `ENGINE_C_DIAG(OFF)`) and chronological 60% In-Sample / 40% Out-of-Sample Walk-Forward Validation across live Hyperliquid candles and funding history (rate-limit-polite chunked loader with zero HTTP 429s):

```bash
# Live Hyperliquid historical comparison + Attribution + Walk-Forward Split
python scripts/backtest_v3.py --days 90

# Deterministic offline multi-regime fixture (zero network calls)
python scripts/backtest_v3.py --days 30 --offline-fixture

# Export JSON report
python scripts/backtest_v3.py --days 90 --out reports/backtest_v3.json
```

#### Live Hyperliquid Walk-Forward Validation Summary (12-Coin Universe, 49.9 Days)

| Window / Mode | Net Return | Profit Factor | Payoff Ratio | Expectancy | Max DD | Trades |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| `v2.0 Fixed-2R Baseline` (Full) | `-13.49%` | `0.843` | `1.151x` | `-0.083R` | `27.94%` | `196` |
| `v3.0.1 Taker-Only` (Full) | `+17.08%` | `1.282` | `1.496x` | `+0.145R` | `15.60%` | `126` |
| `v3.0.1 Maker-First` (Full) | `+18.75%` | `1.304` | `1.522x` | `+0.161R` | `15.27%` | `126` |
| `v3.0.1 Maker-First` (In-Sample 60% / 30d) | `+8.84%` | `1.252` | `1.333x` | `+0.178R` | `15.27%` | `75` |
| `v3.0.1 Maker-First` (Out-of-Sample 40% / 20d) | `+10.25%` | `1.416` | `1.916x` | `+0.136R` | `10.86%` | `51` |

### Run the Engine & Audit Exporter

```bash
# Single scan cycle
python main.py --once

# Continuous production loops (5m HL / 4h Engine C / 35m AI Radar / 60s Reconcile)
python main.py

# Export post-mortem CSV (includes partial_tp_taken, realized_partial_pnl_usd, runner_peak_price, execution_order_type, risk_regime_mode)
python scripts/export_audit_report.py --db data/bolt.db --out reports/bolt_audit_report.csv
```

---

## 5. Docker, Dashboard v3.0 Sidecar & Tokyo VPS Upgrade (v2.2 -> v3.0)

BOLT v3.0 preserves the exact two-container, non-root (`boltuser`, UID/GID `1000`) 2GB RAM envelope:

- **`bolt_engine` (`1024m` RAM / `1.5` vCPU):** Runs Engines A/B/C, Async AI Radar, Maker-First execution, SQLite WAL with backward-compatible `ALTER TABLE` migrations, and the fail-safe JSONL telemetry bus (`data/telemetry_events.jsonl`, max 500 events).
- **`bolt_dashboard` (`192m` RAM / `256m` memswap / `0.5` vCPU, `./data:/app/data:ro`, `127.0.0.1:8080`):** Strictly **READ-ONLY** FastAPI sidecar (`mode=ro`, `PRAGMA query_only = ON`) serving the React 19 + Vite Swiss-Quant UI:
  - **HeaderBar v3.0:** Displays active House-Money Risk Regime badge (`DEFENSE` / `BASE` / `BEAST_1` / `BEAST_2`), AI Macro Radar bias + active Hazard Blacklist count badge, BTC HTF Regime badge, Open Risk gauge, and `W / L / BE` breakdown.
  - **Positions & SVG PositionChartDrawer v3.0:** Shows `RUNNER ACTIVE` pill, `MAKER` / `TAKER` execution badge, locked partial PnL, and overlays `TP1 (+1.8R)` + `RUNNER PEAK` directly on the on-demand 30s-cached SVG candlestick chart.
  - **DecisionPipeline v3.0:** Tracks `AI_RADAR_UPDATE`, `HAZARD_BLACKLIST`, `PARTIAL_TP1_FILLED`, and Gate 3 drop codes (`DIR_CAP`, `CORR_LOCK`, `WIDE_SL`, `TIGHT_SL`, `RISK_CAP`, `STALE_PRICE`).
  - **On-Demand WebSocket Market Relay (`WS /api/v1/ws/market`):** Connects at most ONE upstream Hyperliquid WS strictly while `>= 1` authenticated client is connected, closing `15s` after the last disconnect.

### Safe v2.2 -> v3.0 VPS Upgrade Procedure

```bash
# 1. Export final v2.2 post-mortem CSV before upgrading
docker compose exec bolt python scripts/export_audit_report.py --db data/bolt.db --out reports/bolt_v22_final.csv

# 2. Stop running containers
docker compose down

# 3. Optional: archive v2.2 ledger to start a clean v3.0 paper baseline
#    (Skip this line to migrate your existing data/bolt.db in place — all v3.0 SQLite migrations are backward-compatible!)
mkdir -p data/archive_v22 && mv data/bolt.db* data/telemetry_events.jsonl data/archive_v22/ 2>/dev/null || true

# 4. Pull BOLT v3.0.2 and sync new v3.0.2 keys from .env.example into .env
#    (ENABLE_POLYMARKET=false, LEGACY_SYNC_GATE2_ENABLED=false, ENABLE_ENGINE_C=false,
#     AI_RADAR_INTERVAL_MINUTES=60, HL_PREFILTER_TOP_LIQUID_COINS=30,
#     HL_MIN_ADX_15M=25.0, HL_REQUIRE_1H_EMA_TREND=true, HL_DONCHIAN_BREAKOUT_BARS=20,
#     MAX_DAILY_NEW_TRADES=6, MAKER_FIRST_ENABLED=true, HL_MAKER_FEE_BPS=1.5,
#     HL_TAKER_FEE_BPS=4.5, PARTIAL_TP_MIN_NOTIONAL_USD=24.00, RUNNER_ATR_MULTIPLIER=1.5,
#     CIRCUIT_BREAKER_HOURS=8)
git pull

# 5. Rebuild and launch both containers
docker compose up -d --build
docker compose logs -f --tail=100 bolt dashboard
```
