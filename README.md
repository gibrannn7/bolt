# BOLT: Quantitative Microstructure & Adversarial AI Trading Engine

BOLT is a capital-efficient, production-grade quantitative trading and prediction engine engineered for Python 3.12+, Clean Architecture, and SQLite WAL persistence. It targets two high-velocity liquidity venues:

1. **Hyperliquid DEX (70% Allocation):** Crypto Perpetuals Microstructure & Narrative Anomaly Sniper.
2. **Polymarket CLOB (30% Allocation):** Short-Horizon Event Mispricing Sniper (resolution within 6 to 72 hours).

---

## 1. System Architecture (The 3-Gate Funnel — BOLT v2.2)

```text
[Market Data Streams: Hyperliquid Info REST + Polymarket Gamma & CLOB Batch APIs]
                                       |
                                       v
+-------------------------------------------------------------------------------+
| GATE 1: MULTI-REGIME QUANT FILTER & ADAPTIVE BTC HTF REGIME (Pure Python)     |
| - Cached BTC Macro Regime (1 call/scan: EMA20_4H/EMA50_4H + 6h/24h % chg):    |
|   SEVERE_BEAR | NEUTRAL | SEVERE_BULL (emits REGIME_STATUS telemetry event)   |
| - HL Engine A (MOMENTUM_BREAKOUT, HTF EMA-50/200 Aligned, Score >= 76/100):   |
|   Vol >= $2M, RVOL >= 2.2x, OI_1h >= +1.8%, dir CLV >= 0.65, basis <= 0.45%,  |
|   |VWAP_z| <= 2.4, BTC Macro Guard + Opposing Squeeze Funding Bonus           |
| - HL Engine B (MEAN_REVERSION_SQUEEZE, RSI-14 Exhaustion Reversal):           |
|   Vol >= $3M, RVOL >= 1.4x, |VWAP_z| >= 2.0, RSI-14 <= 24 / >= 76,            |
|   reversal CLV >= 0.58, crowded funding OR stalling/declining OI (<= +2.0%)   |
| - PM Mode 1 (POLY_STRUCTURAL_ARB, $0 AI): ask_yes + ask_no < 0.985, >= $50    |
| - PM Mode 2 (POLY_EVENT_SNIPER): Non-sports/eSports/vanity denylist, 6h-72h,  |
|   Vol >= $50k, Spread <= $0.03, 1h Warmup + 1h odds/volume shift confirmation |
+-------------------------------------------------------------------------------+
                                       | (Top ~2% multi-regime setups)
                                       v
+-------------------------------------------------------------------------------+
| 4-LAYER PRE-GATE-2 COST, REGIME & VOLATILITY SHIELD (Pure Python, $0 Cost)    |
| - Circuit Breaker, Open-Symbol/Pending Reserve, BTC Counter-Trend Block       |
| - HL Volatility Cliff Guard (SL > 4.0% -> WIDE_SL_VOLATILITY_REJECT, $0 AI)   |
| - PM Entry Ceiling (> 0.58) & Min R:R Ceiling (< 0.45) pre-check ($0 AI)      |
| - 90m Routine Cooldown; 240m Adaptive Cooldown after PM step2a-short-circuit; |
|   Hard 30m + Same-Candle Lock EVEN on Extreme Breakouts                       |
| - Atomic Quota Lock: Top-2/scan, 3/hr, 30/24h (6 reserve); PM Arb $0 bypass   |
+-------------------------------------------------------------------------------+
                                       |
                                       v
+-------------------------------------------------------------------------------+
| GATE 2: PARALLEL DUAL-TRACK ADVERSARIAL AI + EPISODIC MEMORY (Semaphore(3))   |
| - Concurrent asyncio.gather evaluation (3 signals in ~18s vs ~53s sequential) |
| - POLY_STRUCTURAL_ARB: Deterministic $0-AI bypass (P_win=0.99, 0 LLM calls)   |
| - Episodic Memory: <= 900 chars of last 5 closed trades injected into Step 2A |
| - Step 2A (DeepSeek-V4.1-Flash `deepseek-flash`, <= 2 search/fetch, 120s):    |
|   * Track A (HL): Minefield/Hazard Audit; NEVER vetoes missing breaking news  |
|   * Track B (PM): Strict <= 180m Event Catalyst + verifiable URLs short-cut   |
| - Step 2B (Google gemini-decision-1 Free Tier $0 / deepseek-flash fallback):  |
|   EV-driven tiers (`ev_r = p*(RR-0.07) - (1-p)*1.07`), Hard Veto trap >= 0.40 |
+-------------------------------------------------------------------------------+
                                       | (Passes Tier 1/2/3 & Veto == False)
                                       v
+-------------------------------------------------------------------------------+
| GATE 3: INSTITUTIONAL RISK ENGINE, CORR LOCK, CHASE GUARD & STEPPED RATCHET   |
| - Universal Hard Risk Cap: TIER_1=1.00%, TIER_2=1.50%, TIER_3=1.50% locked -> |
|   auto-unlocks 1.875% (1.25x) ONLY when closed_trades >= 20 & Brier < 0.22    |
| - Portfolio Open-Risk Cap: 4.5% equity across all open trades (scales down    |
|   when >= 0.75% room remains; else drops with PORTFOLIO_RISK_CAP_REACHED)     |
| - Cross-Venue Macro Correlation Lock (CORR_LOCK): max 1 PM per theme; max 2   |
|   concurrent same-direction crypto/macro bets across HL + PM                  |
| - Post-Gate-2 Live Re-Quote + Max-Chase Guard (STALE_PRICE_ABORT if HL drift  |
|   > min(0.30R, 0.60%) or PM drift > 3c; realistic PAPER fill + rebased SL/TP) |
| - Stepped Ratchet SL (strictly monotonic) + CLOSED_BE / CLOSED_TP_TRAIL       |
| - 18h Stagnation Time-Stop & 24h Circuit Breaker (3 losses or <= -5.0% 24h)   |
+-------------------------------------------------------------------------------+
                                       |
                                       v
+-------------------------------------------------------------------------------+
| EXECUTION, DYNAMIC LEDGER, ON-DEMAND CHART TELEMETRY & TELEGRAM C2 LAYER      |
| - Modes: PAPER | SEMI_AUTO | FULL_AUTO + 30-Day Historical Backtester         |
| - SQLite WAL (schema-resilient migrations), rotating logs/bolt.log            |
| - Read-Only Dashboard Sidecar: Live WS Relay, On-Demand SVG Position Charts,  |
|   /api/v1/overview Guardrail Strip, Circuit Breaker Banner, Gate 3 Counters   |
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
│   ├── blueprint.md                 # Master architectural & math specification (v2.2)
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
    │   ├── test_bolt_v22.py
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
| `HL_MIN_RVOL` | `2.2` | Gate 1 Hyperliquid Engine A minimum 15m Relative Volume floor |
| `HL_MIN_OI_DELTA_1H` | `0.018` | Gate 1 Hyperliquid Engine A minimum 1h Open Interest expansion (`+1.8%`) |
| `HL_SL_ATR_MULTIPLIER` | `2.4` | Hyperliquid Stop-Loss ATR-14 distance multiplier (`2.4x ATR-14`) |
| `HL_MAX_SL_DISTANCE_PCT` | `0.040` | Hard volatility cliff guard rejecting HL stops wider than `4.0%` (`WIDE_SL_VOLATILITY_REJECT`) |
| `MAX_PORTFOLIO_OPEN_RISK_PCT` | `0.045` | Max combined open dollar SL risk (`4.5%` equity; scales down if `>= 0.75%` room remains) |
| `TP_SL_RATIO` | `2.0` | Engine A (`MOMENTUM_BREAKOUT`) Take-Profit to Stop-Loss ratio (`1:2 R:R`) |
| `TP_SL_RATIO_MEAN_REV` | `1.6` | Engine B (`MEAN_REVERSION_SQUEEZE`) max TP ratio (capped at closer of 1.6R or VWAP) |
| `TRAILING_BE_MULTIPLIER` | `1.25` | Engine A Stepped Ratchet Step 1 trigger (`>= +1.25R` locks `entry +/- 0.10R`; Step 2 at `>= +1.60R` locks `+/- 0.80R`) |
| `TRAILING_BE_MULTIPLIER_MEAN_REV` | `1.00` | Engine B Stepped Ratchet Step 1 trigger (`>= +1.00R` locks `+/- 0.10R`; Step 2 at `>= +1.35R` locks `+/- 0.65R`) |
| `HL_MAX_HOLD_HOURS_STAGNANT` | `18` | Stagnation time-stop closing HL positions in `[-0.30R, +0.40R]` after 18h |
| `MAX_CHASE_DRIFT_R` | `0.30` | Post-Gate-2 Max-Chase Guard cap in R-multiples (`0.30R`) before `STALE_PRICE_ABORT` |
| `MAX_CHASE_DRIFT_PCT` | `0.006` | Post-Gate-2 Max-Chase Guard absolute cap (`0.60%`) before `STALE_PRICE_ABORT` |
| `TIER3_BRIER_UNLOCK_THRESHOLD` | `0.22` | Rolling Mean Brier ceiling required to unlock `TIER_3_HIGH` `1.875%` (`1.25x`) sizing |
| `TIER3_MIN_TRADES_UNLOCK` | `20` | Minimum closed trades required before `TIER_3_HIGH` unlocks above `1.50%` (`1.00x`) |
| `ANOMALY_COOLDOWN_MINUTES` | `90` | Routine per-symbol Gate 2 cooldown |
| `PM_STALE_COOLDOWN_MINUTES` | `240` | Adaptive 4-hour cooldown applied to Polymarket markets rejected by `step2a-short-circuit` |
| `EXTREME_BREAKOUT_MIN_COOLDOWN_MINUTES` | `30` | Hard anti-spam minimum lock + same-candle lock even on extreme HL breakouts |
| `MAX_GATE2_CALLS_PER_SCAN` | `2` | Maximum paid Gate 2 AI evaluations per scan cycle (executed concurrently via `Semaphore(3)`) |
| `MAX_HOURLY_AI_CALLS` | `3` | Rolling 60-minute paid Gate 2 AI call cap |
| `MAX_DAILY_AI_CALLS` | `30` | Rolling 24-hour paid Gate 2 AI call cap |
| `DAILY_AI_BREAKOUT_RESERVE` | `6` | Daily AI quota slots reserved for extreme breakouts |
| `POLYMARKET_MIN_SHARES` | `5.0` | Polymarket minimum order size in outcome shares |
| `POLYMARKET_MIN_EDGE` | `0.06` | Minimum Polymarket Event Sniper edge (`6c`) required for execution |
| `PM_MAX_ENTRY_PRICE` | `0.58` | Maximum Polymarket Event Sniper entry price (rejects low-asymmetry high-priced contracts pre-Gate-2) |
| `PM_MIN_RR_RATIO` | `0.45` | Minimum Polymarket implied Reward-to-Risk ratio `(TP - Entry) / (Entry - SL)` |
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
| `DASHBOARD_HL_INFO_URL` | `https://api.hyperliquid.xyz/info` | Upstream Hyperliquid Info REST URL for on-demand 30s-cached position candlestick snapshots |
| `DASHBOARD_WATCHLIST_SYMBOLS` | `BTC,ETH,SOL,HYPE,NEAR,kPEPE,kBONK,XRP,SUI,DOGE` | Core ticker strip symbols tracked by the on-demand market relay (unioned with open positions) |

### BOLT v2.2 Institutional Risk & Regime Reference

#### Stepped Ratchet Stop-Loss Schedule (Strict Monotonicity)

| Engine | Step 1 Trigger (BE + Fee Buffer) | Step 1 Locked SL | Step 2 Trigger (Profit Lock) | Step 2 Locked SL | Exit Accounting |
| :--- | :--- | :--- | :--- | :--- | :--- |
| Engine A (`MOMENTUM_BREAKOUT`) | `>= +1.25R` | `entry +/- 0.10R` (`ratchet_stage=1`) | `>= +1.60R` | `entry +/- 0.80R` (`ratchet_stage=2`) | Step 1 SL -> `CLOSED_BE` (Brier-neutral); Step 2 SL -> `CLOSED_TP_TRAIL` (win) |
| Engine B (`MEAN_REVERSION_SQUEEZE`) | `>= +1.00R` | `entry +/- 0.10R` (`ratchet_stage=1`) | `>= +1.35R` | `entry +/- 0.65R` (`ratchet_stage=2`) | Step 1 SL -> `CLOSED_BE` (Brier-neutral); Step 2 SL -> `CLOSED_TP_TRAIL` (win) |

#### Adaptive BTC Higher-Timeframe Regime Matrix (1 Cached API Call / Scan)

| BTC Macro Regime | Deterministic Condition | Engine A (`MOMENTUM_BREAKOUT`) | Engine B (`MEAN_REVERSION_SQUEEZE`) |
| :--- | :--- | :--- | :--- |
| `SEVERE_BEAR` | `BTC < EMA20_4H` AND (`6h <= -3.0%` OR `24h <= -5.0%`) | `LONG` blocked pre-Gate-2 (`REGIME_COUNTER_TREND_BLOCK`); `SHORT` unrestricted | `LONG` permitted at `0.5x` risk; `SHORT` unrestricted |
| `NEUTRAL` | All other conditions | `LONG` & `SHORT` unrestricted (`1.0x`) | `LONG` & `SHORT` unrestricted (`1.0x`) |
| `SEVERE_BULL` | `BTC > EMA20_4H` AND (`6h >= +3.0%` OR `24h >= +5.0%`) | `SHORT` blocked pre-Gate-2 (`REGIME_COUNTER_TREND_BLOCK`); `LONG` unrestricted | `SHORT` permitted at `0.5x` risk; `LONG` unrestricted |

#### Polymarket Institutional Guardrails & Cross-Venue Correlation Lock

- **Max Entry & Min R:R Floor:** Rejects `entry_price > 0.58` (`PM_MAX_ENTRY_PRICE`) or implied `(TP - Entry) / (Entry - SL) < 0.45` (`PM_MIN_RR_RATIO`) pre-Gate-2 (`$0` AI cost) and at Gate 3.
- **Risk-Based Sizing with Wide Binary SL:** Preserves the `-75%` binary swing SL while capping stake at `min(kelly, risk_usd / sl_distance_pct, equity * 0.03)` so worst-case SL loss stays strictly `<= $1.50 - $2.00` (`1.5% - 2.0%` equity).
- **eSports/Sports/Pop-Culture Denylist & Adaptive Cooldown:** Filters `Counter-Strike`, `CS2`, `Dota`, `Valorant`, `BO3`, `BO5`, `NBA`, `NFL`, `UFC`, `Premier League`, `Oscars`, `tweet`, `mention` at Gate 1; enforces a `240m` cooldown (`PM_STALE_COOLDOWN_MINUTES`) on markets rejected by `step2a-short-circuit`.
- **Cross-Venue Macro Theme Correlation Lock (`CORR_LOCK`):** Max `1` active Polymarket position per normalized macro theme (`BTC`, `ETH`, `SOL`, `MACRO_FED`, etc.) and max `2` concurrent same-direction crypto/macro bets across Hyperliquid + Polymarket combined.

---

## 3. Operating Modes & Realistic Account Ledger

1. **`PAPER` Mode (Default):**
   - Initializes the SQLite `account_ledger` table with `PAPER_INITIAL_EQUITY_USD` (default `$100.00`).
   - Enforces universal volatility-adjusted hard risk caps (`TIER_1_HALF=1.00%`, `TIER_2_FULL=1.50%`, `TIER_3_HIGH=1.50%` unlocking `1.875%` only when `closed_trades >= 20` AND `rolling_mean_brier < 0.22`), `HL_MAX_SL_DISTANCE_PCT=4.0%`, `MAX_PORTFOLIO_OPEN_RISK_PCT=4.5%`, and exchange minimum floors (`$10.00` notional on Hyperliquid; `5.0` shares and `$1.00` on Polymarket).
   - Fetches a fresh post-Gate-2 execution quote (`execution_quote_price`), aborts stale breakouts (`STALE_PRICE_ABORT` when HL adverse drift `> min(0.30R, 0.60%)` or PM adverse drift `> 3c`), simulates fills at the **fresh live quote** with recalculated SL/TP brackets, logs `quote_drift_pct` and `total_exec_delay_ms`, deducts taker fees (`0.035%`) and half-spread slippage, and tracks MFE/MAE excursions plus Stepped Ratchet SL (`ratchet_stage` `0 | 1 | 2`).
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

BOLT v2.2 runs two isolated non-root containers (`boltuser`, UID/GID `1000`) within a strict 2GB VPS RAM envelope:

- **`bolt_engine` (`1024m` RAM / `1.5` vCPU):** Core async trading engine with read-write mounts (`./data`, `./reports`, `./logs`), Docker JSON log rotation (`10m x 3`), and rotating application logs (`logs/bolt.log`, `5m x 5`). Emits non-blocking, fail-safe `schema_version: "1.0"` JSONL pipeline events (including `REGIME_STATUS` and structured `GATE3_RISK` drop codes) into `data/telemetry_events.jsonl` (500-event ring buffer).
- **`bolt_dashboard` (`192m` RAM / `256m` memswap / `0.5` vCPU):** Isolated, strictly **READ-ONLY** FastAPI sidecar (`uvicorn --workers 1`, zero Node.js at runtime) serving the pre-built React 19 + Vite Swiss-Quant live telemetry UI at `/`, `GET /api/v1/health`, `GET /api/v1/overview`, `GET /api/v1/snapshot`, `GET /api/v1/positions/{order_id}/candles`, `GET /api/v1/stream` (SSE), and `WS /api/v1/ws/market` (on-demand Hyperliquid `allMids` WebSocket relay). Mounts `./data:/app/data:ro`, opens SQLite with `mode=ro` + `PRAGMA query_only = ON`, exposes ZERO write endpoints, and receives ZERO trading/LLM/Telegram secrets.
  - **On-Demand Click-to-Inspect Position Chart Drawer (`dashboard/api/position_candles.py` + `PositionChartDrawer.tsx`):** Clicking any `OPEN` position card opens a right-side Swiss-Quant pure SVG candlestick drawer (`5m` / `15m` / `1h` switcher, `ESC` close) backed by a `30s` in-memory LRU cache (max 10 entries, zero disk writes, zero idle polling) overlaying TP Target, Ratchet Lock (`+1.6R` / `+1.35R`), BE Trigger (`+1.25R` / `+1.0R`), Entry Price, Active SL, and a `500ms` live Mark Price tracker pill (with `BINARY_BRACKET` mode for Polymarket positions).
  - **Guardrail & Regime Status Strip (`HeaderBar.tsx` + `/api/v1/overview` + `DecisionPipeline.tsx`):** Displays live `REGIME: NEUTRAL/BEAR/BULL` and `RISK: $X.XX / $4.50` badges, clean `W / L / BE` win-rate breakdown (excluding neutral `CLOSED_BE` scratches), conditional crimson Circuit Breaker countdown banner below `MarketTickerStrip`, explicit Gate 3 Risk `PASS / DROP` counters + drop codes (`CORR_LOCK`, `WIDE_SL`, `RISK_CAP`, `STALE_PRICE`), and `"Remember this device"` (`localStorage` / `sessionStorage`) token persistence with instant `LOCK`.
  - **On-Demand WebSocket Market Relay (`dashboard/api/market_relay.py`):** Opens at most ONE shared upstream Hyperliquid WebSocket (`wss://api.hyperliquid.xyz/ws`, `allMids`) strictly while `>= 1` authenticated browser client is connected, and automatically closes upstream `15s` after the last client disconnects (0 idle CPU/RAM/bandwidth). Filters strictly to `DASHBOARD_WATCHLIST_SYMBOLS` union open SQLite position symbols and coalesces changed prices every `500ms`.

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

# 8. Clean v2.0-Baseline Archive + BOLT v2.2 VPS Upgrade Procedure
# (Run on the Tokyo VPS to archive the v2.0 paper baseline before launching a fresh v2.2 ledger,
#  or skip step 8b to keep migrating the existing bolt.db in place — SQLite migrations are backward-compatible!)
docker compose exec bolt python scripts/export_audit_report.py --db data/bolt.db --out reports/bolt_v20_baseline_final.csv
docker compose down
mkdir -p data/archive_v20 && mv data/bolt.db* data/telemetry_events.jsonl data/archive_v20/ 2>/dev/null || true
git pull
# Verify new BOLT v2.2 keys in .env (compare against .env.example: HL_MAX_SL_DISTANCE_PCT=0.040, MAX_PORTFOLIO_OPEN_RISK_PCT=0.045, TRAILING_BE_MULTIPLIER=1.25, etc.)
docker compose up -d --build
docker compose logs -f --tail=100 bolt dashboard
```
