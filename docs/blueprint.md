# BOLT: Quantitative Microstructure & Adversarial AI Trading Engine

# Architectural & Execution Blueprint (v2.2)

## 1. SYSTEM OVERVIEW & CORE PHILOSOPHY

BOLT is an automated, capital-efficient quantitative trading and prediction engine designed to operate on lean infrastructure (Single Linux VPS, SQLite WAL, Python 3.12+). It targets two high-velocity liquidity venues:

1. Primary Venue (70% Allocation): Hyperliquid DEX (Crypto Spot & Perpetuals Anomaly/Narrative Sniper).
2. Secondary Venue (30% Allocation): Polymarket CLOB (Short-Horizon Event Mispricing Sniper, resolution under 72 hours).

### Core Engineering Rules

- **Clean Architecture & SOLID Principles:** Strict separation between Domain Entities/DTOs, Use Cases (Quant Filters, Risk Engine), and Infrastructure Adapters (Hyperliquid SDK, Polymarket API, LLM Routers, SQLite, Telegram).
- **Deterministic First, AI Second:** LLMs are strictly forbidden from making raw price predictions from OHLCV arrays or deciding position sizes. Mathematical microstructure filters (Gate 1) must filter out 95%+ of noise before any LLM API call (Gate 2) is triggered.
- **Adversarial AI Validation:** Gate 2 uses a two-step adversarial prompt pipeline (Catalyst Extractor vs. Red-Team Prosecutor) to eliminate LLM sycophancy and confirmation bias.
- **Hard-Coded Risk Guardrails:** Gate 3 enforces mathematical position sizing (ATR-based volatility sizing for Perps/Spot; Fractional Kelly for Prediction Markets) and an automated Daily Circuit Breaker.
- **Code Standards:** Python 3.12+, strict type hints (`typing`), Pydantic v2 DTOs for all boundary data, asynchronous I/O (`asyncio`, `httpx`), and strictly ZERO emojis inside any source code, log messages, or configuration files.

---

## 2. HIGH-LEVEL ARCHITECTURE (THE 3-GATE FUNNEL)

```text
[Market Data Streams: Hyperliquid WS/REST + Polymarket Gamma/CLOB API]
                                  |
                                  v
+-------------------------------------------------------------------+
| GATE 1: MULTI-REGIME QUANT & MICROSTRUCTURE FILTER (Pure Python)  |
| - HL Engine A (MOMENTUM_BREAKOUT): HTF EMA-50/200, Score >= 76/100|
|   Vol>=$2M, RVOL>=2.2x, OI_1h>=+1.8%, CLV>=0.65, |VWAP_z|<=2.4    |
| - HL Engine B (MEAN_REVERSION_SQUEEZE): Vol>=$3M, RVOL>=1.4x,     |
|   |VWAP_z|>=2.0, RSI-14<=24/>=76, CLV>=0.58, funding or OI<=+2.0% |
| - PM Mode 1 (POLY_STRUCTURAL_ARB): ask_yes+ask_no < 0.985, >=$50  |
| - PM Mode 2 (POLY_EVENT_SNIPER): Non-sports/vanity, 6h-72h, >=$50k|
+-------------------------------------------------------------------+
                                  | (Only top 2% multi-regime setups)
                                  v
+-------------------------------------------------------------------+
| 4-LAYER PRE-GATE-2 COST, PACING & ANTI-SPAM SHIELD ($0 Cost)      |
| 1. Margin, Open-Symbol & Circuit Breaker Guard (Avail>=$10, < 3)  |
| 2. 90m Routine + Hard 30m/Same-Candle Anti-Spam Lock on Breakouts |
| 3. Top-K Ranking per Scan (Normalized HL & PM Priority Score, K=2)|
| 4. Adaptive Quota: 3/hr, 30/24h (6 reserve); PM Arb bypasses ($0) |
+-------------------------------------------------------------------+
                                  |
                                  v
+-------------------------------------------------------------------+
| GATE 2: DUAL-TRACK AI + EPISODIC MEMORY + EV CONVICTION TIERS     |
| - POLY_STRUCTURAL_ARB: Deterministic $0-AI bypass (P_win=0.99)    |
| - Episodic Memory: <= 900 chars of last 5 closed trades injected  |
| - Explicit CLV: raw_clv_0_to_1 + directional_close_strength_0_to_1|
| - Step 2A (DeepSeek-V4.1-Flash `deepseek-flash`, <= 2 tools):     |
|   Track A HL Minefield/Hazard Audit; Track B PM <= 180m Catalyst  |
| - Step 2B (Gemini Decision-1 Free Tier $0 / deepseek-flash FB):   |
|   EV tiers (0.5x/1.0x/1.25x), Hard Veto trap>=0.40; NO HL news    |
|   freshness veto when catalyst_found==False                       |
+-------------------------------------------------------------------+
                                  | (Passes Tier 1/2/3 & Veto==False)
                                  v
+-------------------------------------------------------------------+
| GATE 3: DYNAMIC CONVICTION RISK ENGINE, TIME-STOP & CIRCUIT BREAKER|
| - Hyperliquid: 2% base risk * multiplier (0.5x/1.0x/1.25x), 2.4ATR|
| - Engine A TP 2.0R (+1.80R BE); Engine B min(1.6R,VWAP) (+1.25RBE)|
| - 18h Stagnation Time-Stop closes HL trades in [-0.30R, +0.40R]   |
| - Polymarket: Quarter-Kelly (min edge 0.06) + <=5%/leg Arb sizing |
+-------------------------------------------------------------------+
                                  |
                                  v
+-------------------------------------------------------------------+
| EXECUTION, 30-DAY BACKTESTER & TELEMETRY LAYER                    |
| - Modes: PAPER | SEMI_AUTO | FULL_AUTO + scripts/backtest.py      |
| - Persist state to SQLite (WAL mode) & rotating logs (logs/)      |
| - Immediate per-trade Telegram Open/Close alerts & C2 commands    |
| - Automated Weekly/Monthly performance digests + CSV sendDocument |
+-------------------------------------------------------------------+
```

---

## 3. TECH STACK & INFRASTRUCTURE SPECIFICATION

- **Language & Runtime:** Python 3.12+
- **Concurrency:** asyncio, aiohttp / httpx (AsyncClient)
- **Data Validation & DTOs:** pydantic (v2), pydantic-settings
- **Numerical & Quant Processing:** numpy, pandas (vectorized calculations only, no heavy ML frameworks required)
- **Venue SDKs & APIs:**
  - Hyperliquid: hyperliquid-python-sdk, eth-account (for L1 wallet signing)
  - Polymarket: py-clob-client, REST calls to https://gamma-api.polymarket.com
- **AI / LLM Routing Layer (Dual-Track DeepSeek-V4.1-Flash + Google Gemini Decision-1 via `httpx.AsyncClient`):**
  - Step 2A (Primary — Live Search/Fetch & Dual-Track Audit): DeepSeek OpenAI-compatible Chat Completions API (`POST https://api.deepseek.com/v1/chat/completions`) using DeepSeek-V4.1-Flash (API model ID `deepseek-flash` per `/v1/models`) with stateless 2-message prompts per anomaly, `120.0s` read timeout (no retries on timeout/4xx), built-in `web_search` (`/v1/tools/search`) and `web_fetch` (`/v1/tools/fetch`) tool execution strictly capped at `DEEPSEEK_MAX_SEARCH_CALLS=2`, and `reasoning_content` + `<think>...</think>` capture merged into `audit_reasoning_trace` (capped at `2500` chars). Injects a compact `<recent_closed_trades_memory>` block (`<= 900` chars) built from the last 5 closed trades in SQLite. Transparently falls back to legacy xAI Responses API (`grok-4.7`) only if `DEEPSEEK_API_KEY` is unset while `XAI_API_KEY` is configured.
  - Step 2B (Primary — Calibrated Probability & Risk Judge): Google AI Studio Free Tier Decisions API (`POST https://generativelanguage.googleapis.com/v1beta/decisions`) using `gemini-decision-1` (`$0` cost, zero output tokens, single prefill pass) computing calibrated probabilities (`is_fresh_and_verifiable`, `is_bull_trap_or_manipulation`, `win_probability`, and `thesis_quality_rubric`), with automatic fallback to `deepseek-flash` (or legacy `grok-4.7` `XAI_JUDGE_EFFORT=medium`) Red-Team Prosecutor if `GEMINI_API_KEY` is unset.
- **Database:** sqlite3 / aiosqlite configured with PRAGMA journal_mode=WAL; for concurrent read/write without locking
- **Command & Control:** aiogram (v3) or direct async Telegram Bot HTTP API

---

## 4. DIRECTORY STRUCTURE (CLEAN ARCHITECTURE)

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
│   ├── blueprint.md                 # Master architectural & math specification (v1.1.4)
│   ├── gemini_decision_api.md       # Google gemini-decision-1 REST Decisions API spec
│   ├── hyperliquid_api.md           # Hyperliquid Info/Exchange REST & SDK spec
│   ├── polymarket_api.md            # Polymarket Gamma & CLOB batch API spec
│   └── xai_grok_api.md              # Legacy xAI grok-4.7 Responses API & JSON schema spec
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
│   │   ├── __init__.py
│   │   └── settings.py              # Pydantic BaseSettings loading from .env
│   ├── domain/
│   │   ├── __init__.py
│   │   ├── enums.py                 # VenueType, SignalDirection, ExecutionMode, OrderStatus
│   │   ├── dtos.py                  # Strict Pydantic DTOs for all layers
│   │   ├── precision.py             # Hyperliquid 5-sig-fig & Polymarket tick rounding helpers
│   │   └── interfaces.py            # Abstract Base Classes (Protocols) for repositories & adapters
│   ├── use_cases/
│   │   ├── __init__.py
│   │   ├── gate1_quant_filter.py    # Pure math anomaly detection (RVOL, OI, VWAP, Spread)
│   │   ├── gate2_ai_verifier.py     # Adversarial Bull vs. Red-Team Prosecutor orchestration
│   │   ├── gate3_risk_engine.py     # ATR sizing, Fractional Kelly, Circuit Breaker logic
│   │   └── portfolio_manager.py     # Position tracking, trailing stops, PnL reconciliation
│   ├── infrastructure/
│   │   ├── __init__.py
│   │   ├── db/
│   │   │   ├── sqlite_client.py     # Async SQLite connection pool with WAL mode
│   │   │   ├── repositories.py      # Concrete implementations of Trade, Signal & Funnel repositories
│   │   │   └── audit_exporter.py    # Read-only CSV post-mortem exporter (executed + vetoed rows)
│   │   ├── venues/
│   │   │   ├── hyperliquid_client.py# Wrapper for Hyperliquid Info & Exchange endpoints
│   │   │   └── polymarket_client.py # Wrapper for Polymarket Gamma & CLOB endpoints
│   │   ├── llm/
│   │   │   ├── router.py            # Multi-model LLM router with retry, fallback & latency telemetry
│   │   │   └── prompts.py           # Strict system & user prompt templates
│   │   └── notifications/
│   │       └── telegram_bot.py      # Per-trade alerts, sendDocument CSV upload & C2 callbacks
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

## 5. DATA TRANSFER OBJECTS (DTOs) & DOMAIN CONTRACTS

All data moving between modules must be encapsulated in immutable Pydantic models (frozen=True).

```python
# src/domain/enums.py
from enum import Enum

class VenueType(str, Enum):
    HYPERLIQUID = "HYPERLIQUID"
    POLYMARKET = "POLYMARKET"

class SignalDirection(str, Enum):
    LONG = "LONG"
    SHORT = "SHORT"
    BUY_YES = "BUY_YES"
    BUY_NO = "BUY_NO"
    NEUTRAL = "NEUTRAL"

class ExecutionMode(str, Enum):
    PAPER = "PAPER"
    SEMI_AUTO = "SEMI_AUTO"
    FULL_AUTO = "FULL_AUTO"

class OrderStatus(str, Enum):
    OPEN = "OPEN"
    CLOSED_TP = "CLOSED_TP"
    CLOSED_TP_TRAIL = "CLOSED_TP_TRAIL"
    CLOSED_BE = "CLOSED_BE"
    CLOSED_SL = "CLOSED_SL"
    CLOSED_MANUAL = "CLOSED_MANUAL"
    CANCELLED = "CANCELLED"

class BtcRegimeState(str, Enum):
    SEVERE_BEAR = "SEVERE_BEAR"
    NEUTRAL = "NEUTRAL"
    SEVERE_BULL = "SEVERE_BULL"
```

```python
# src/domain/dtos.py
from datetime import datetime
from decimal import Decimal
from typing import List, Optional
from pydantic import BaseModel, Field, ConfigDict
from src.domain.enums import VenueType, SignalDirection

class MarketAnomalyDTO(BaseModel):
    model_config = ConfigDict(frozen=True)

    anomaly_id: str
    timestamp_utc: datetime
    venue: VenueType
    symbol_or_market_id: str
    asset_name_or_question: str = Field(..., description="Coin ticker or full Polymarket question text for Grok search")
    target_token_id: Optional[str] = Field(None, description="Polymarket CLOB token_id for execution")
    sz_decimals_or_tick: Decimal = Field(Decimal("0.01"), description="Size decimals (HL) or minimum_tick_size (Polymarket)")
    current_price: Decimal
    rvol_ratio: float = Field(..., description="Relative volume vs 20-period mean")
    oi_delta_1h_pct: Optional[float] = Field(None, description="1h Open Interest change %")
    funding_rate_hourly: Optional[float] = Field(None, description="Current hourly funding rate")
    vwap_distance_pct: Optional[float] = Field(None, description="Distance from daily VWAP %")
    btc_1h_return_pct: Optional[float] = Field(None, description="BTC 1h return % for regime filtering")
    atr_14: Optional[Decimal] = Field(None, description="14-period Average True Range")
    hours_to_resolution: Optional[float] = Field(None, description="Polymarket hours left")
    bid_ask_spread: Decimal
    proposed_direction: SignalDirection
    spot_perp_basis_pct: Optional[float] = Field(None, description="Spot-perp basis %: ((mark_px - oracle_px) / oracle_px) * 100.0")
    funding_rate_1h_delta: Optional[float] = Field(None, description="1h change in Hyperliquid hourly funding rate")
    vwap_zscore: Optional[float] = Field(None, description="Distance from Daily VWAP in volume-weighted standard deviations")
    clv_ratio: Optional[float] = Field(None, description="Directional Close Location Value ratio on trigger 15m candle")
    pm_price_delta_1h: Optional[float] = Field(None, description="Polymarket 1h YES midpoint price shift")

class AIVerificationResultDTO(BaseModel):
    model_config = ConfigDict(frozen=True)

    anomaly_id: str
    primary_catalyst_summary: str
    source_timestamps_verified: bool
    bull_thesis_score: int = Field(..., ge=0, le=100)
    red_team_flaws_detected: List[str]
    red_team_veto: bool
    red_team_penalty: int = Field(..., ge=0, le=100)
    estimated_win_probability: float = Field(..., ge=0.0, le=1.0)
    final_confidence_score: int = Field(..., ge=0, le=100)

class ApprovedOrderDTO(BaseModel):
    model_config = ConfigDict(frozen=True)

    order_id: str
    anomaly_id: str
    venue: VenueType
    symbol_or_market_id: str
    direction: SignalDirection
    entry_price_limit: Decimal
    stop_loss_price: Decimal
    take_profit_price: Decimal
    position_size_usd: Decimal
    position_size_units: Decimal
    risk_amount_usd: Decimal
    expected_value_ratio: float
```

---

## 6. MATHEMATICAL SPECIFICATIONS (GATE 1 & GATE 3)

### 6.1 Gate 1: Multi-Regime Hyperliquid Quant Filter (BOLT v2.0)

Scan interval: Every 5 minutes on 60-hour (240 closed bars) 15-minute candles (`candleSnapshot`, excluding any unclosed forming bar for EMA-50, EMA-200, Wilder RSI-14, ATR-14, Daily UTC VWAP + StdDev, and 1-hour return) and live ticker state (`metaAndAssetCtxs`). Every Hyperliquid anomaly explicitly carries BOTH `raw_clv_ratio` (`(close - low) / (high - low)` in `[0, 1]`) and `clv_ratio` (directional close strength: `raw_clv` for `LONG`, `1 - raw_clv` for `SHORT`), `trigger_candle_close_ts_ms`, `daily_vwap_price`, `strategy_type`, and `quant_composite_score`.

#### Engine A: `MOMENTUM_BREAKOUT` (HTF EMA-50/EMA-200 Aligned, Composite Quant Score 0-100, Pass >= 76)
- **Higher-Timeframe Trend Alignment:** Computes closed-candle `EMA-50` and `EMA-200` on 15m bars (240-bar live fetch / 220-bar backtest warmup): `LONG` strictly requires `close > ema50 > ema200` with `ema50` rising vs 4 bars ago (`1h`); `SHORT` strictly requires `close < ema50 < ema200` with `ema50` falling vs 4 bars ago.
- **Hard Floors:** 24h USD Volume >= $2,000,000, >= 21 closed 15m bars, $\text{RVOL} \ge 2.2$ (`HL_MIN_RVOL`), $\Delta \text{OI}_{1h} \ge +1.8\%$ (`HL_MIN_OI_DELTA_1H`), $\Delta \text{OI}_{15m} > -3.0\%$, color-aligned directional CLV $\ge 0.65$, $|\text{spot\_perp\_basis\_pct}| \le 0.45\%$, directional VWAP extension $|\text{vwap\_z}| \le 2.4$ (with early-UTC `< 8` bars floor `0.5 * ATR_14` and hard $\pm 10\%$ ceiling), funding anti-crowding ($\le +0.005\%$ LONG / $\ge -0.005\%$ SHORT), 1h price return aligned, and BTC Macro Regime Guard (`BTC 1h <= -2.0%` blocks altcoin LONG unless asset `1h > +1.5%`).
- **Composite Quant Score (0-100):** Weighted sum of RVOL strength (0-35), 1h OI expansion (0-30), directional CLV strength (0-25), early VWAP positioning (0-10), plus a **Squeeze Funding Bonus (0-15)** when funding opposes trade direction (negative funding on LONG, positive funding on SHORT). Emits when `quant_composite_score >= 76`.

#### Engine B: `MEAN_REVERSION_SQUEEZE` (Closed-Candle Wilder `RSI-14` Exhaustion Reversal)
- Evaluates when Engine A does not fire: requires 24h USD Volume >= $3,000,000, >= 21 closed bars, $\text{RVOL} \ge 1.4$, $|\text{vwap\_z}| \ge 2.0$ paired with closed-candle Wilder's `RSI-14` exhaustion (`LONG` requires `vwap_z <= -2.0` AND `rsi_14 <= 24.0`; `SHORT` requires `vwap_z >= +2.0` AND `rsi_14 >= 76.0`), reversal candle closing back toward VWAP (`directional_clv >= 0.58`), BTC macro guard, and EITHER crowded funding in the exhausted direction ($|\text{funding}| \ge 0.003\%/\text{hr}$) OR stalling/declining OI ($\Delta \text{OI}_{1h} \le +2.0\%$).

### 6.2 Gate 1: Polymarket Dual-Mode Filter (BOLT v2.0)

- **Expanded Sports & Vanity Blocklist:** Excludes sports/esports fixtures AND social-media vanity / pop-culture noise markets (`tweet`, `tweets`, `elon musk`, `post \d+`, `followers`, `youtube`, `tiktok`, `views`, `subscribers`, `box office`, `rotten tomatoes`, `oscar`, `grammy`, `emmy`, `mrbeast`).
- **Mode 1 (`POLY_STRUCTURAL_ARB` — $0 AI Cost):** Inspects CLOB YES and NO orderbooks (`POST /books`) for binary markets where $\text{best\_ask}_{YES} + \text{best\_ask}_{NO} < 0.985$ with top-of-book depth $\ge \$50$ on both legs. Emits immediately (even during 1h Event Sniper warmup) and bypasses Gate 2 AI completely (`estimated_win_probability = 0.99`, `$0` AI spend).
- **Mode 2 (`POLY_EVENT_SNIPER`):** Non-noise markets with $6 \le \text{Hours} \le 72$, Total Vol $\ge \$50,000$, Spread $\le \$0.03$, $P_{market} \in [0.15, 0.85]$, 60m cold-start warmup guard, and post-warmup 1h activity confirmation:
  $$(|\Delta P_{1h}| \ge 0.025 \;\land\; \Delta V_{1h} \ge 5000.0) \quad \text{OR} \quad (|\Delta P_{1h}| \ge 0.050 \;\land\; \Delta V_{1h} \ge 2000.0)$$

### 6.3 Gate 2: Anti-Spam Shield, Track A Fix & EV-Driven Conviction Tiers (BOLT v2.0)

#### 4-Layer Pre-Gate-2 Cost, Pacing & Anti-Spam Shield ($0 Cost)
1. **Layer 1 — Margin, Open-Position & Circuit Breaker Guard:** Blocks when Circuit Breaker is active, symbol already open/pending, `open + pending >= 3`, or available/venue margin insufficient.
2. **Layer 2 — Routine 90m Cooldown + Hard 30m/Same-Candle Lock (`EXTREME_BREAKOUT_MIN_COOLDOWN_MINUTES = 30`):** Even extreme HL breakouts (`RVOL >= 3.2` & `|OI_1h| >= 5%`) MUST wait at least `30` minutes AND never re-evaluate the same closed 15m candle (`trigger_candle_close_ts_ms`). Routine setups obey the full `90`-minute per-symbol cooldown.
3. **Layer 3 — Venue-Fair Top-K Ranking (`MAX_GATE2_CALLS_PER_SCAN = 2`).**
4. **Layer 4 — Adaptive Hourly & Daily Paid AI Caps (`MAX_HOURLY_AI_CALLS = 3`, `MAX_DAILY_AI_CALLS = 30`, `DAILY_AI_BREAKOUT_RESERVE = 6`):** Mode 1 `POLY_STRUCTURAL_ARB` costs `$0` AI and bypasses paid-AI Layer 4 caps.

#### Dual-Track Audit, Unambiguous CLV & EV-Driven Conviction Sizing (`Gate2VerdictDTO`)
- **CLV Prompt Convention:** Both Step 2A and Step 2B explicitly pass `raw_clv_0_to_1` and `directional_close_strength_0_to_1` with explicit system instructions clarifying that for `SHORT` signals, `raw_clv_0_to_1` near `0.0` and `directional_close_strength_0_to_1` near `1.0` confirms strong bearish alignment.
- **Track A (`HYPERLIQUID`) No-News-Freshness-Veto Fix:** `gemini-decision-1` evaluates order-flow coherence and hazard cleanliness; Track A NEVER vetoes because `catalyst_found == False` or low breaking-news freshness probability. Strict breaking-news freshness (`<= 180m` + verifiable URLs + `P_fresh >= 0.60`) applies exclusively to Track B (`POLYMARKET` Event Sniper).
- **Expected Value Formula (Net of 0.07R Friction):**
  $$\text{EV}_R = p \cdot (RR - 0.07) - (1 - p) \cdot (1.0 + 0.07)$$
- **Dynamic Conviction Tiers (`conviction_tier` & `risk_multiplier`):**
  - **Hard Veto (`NONE`, `0.00x`):** `is_hazard_or_trap == True`, OR `trap_prob >= 0.40`, OR `is_recycled_or_old_news == True`, OR (Track B Polymarket only) missing/stale news catalyst.
  - **Tier 3 — `TIER_3_HIGH` (`1.25x` = `2.5%` equity risk):** `ev_r >= 0.65`, `trap_prob < 0.15`, `final_confidence_score >= 68`.
  - **Tier 2 — `TIER_2_FULL` (`1.00x` = `2.0%` equity risk):** `ev_r >= 0.45`, `trap_prob < 0.25`, `final_confidence_score >= 62`.
  - **Tier 1 — `TIER_1_HALF` (`0.50x` = `1.0%` equity risk):** `ev_r >= 0.20`, `trap_prob < 0.35`, `final_confidence_score >= 55`.
  - Below Tier 1 -> Rejected (`NONE`, `0.00x`).

### 6.4 Gate 3: Dynamic Sizing, Polymarket 6% Edge, Arb & 18h Time-Stop (BOLT v2.0)

- **Hyperliquid Dynamic Sizing:** Multiplies base `2.0%` equity risk by `verdict.risk_multiplier` (`0.50x`, `1.00x`, `1.25x`) at `2.4x` closed-candle ATR-14 stop distance (`HL_SL_ATR_MULTIPLIER=2.4`), while preserving the hard `2.0x` leverage cap, `35%` max margin/trade, `$10.00` floor (`<= 3.0%` risk cap), and 70/30 venue cap.
  - Engine A (`MOMENTUM_BREAKOUT`): TP at `2.0R` (`TP_SL_RATIO=2.0`, `4.8x` ATR-14), Trailing BE at `+1.80R` (`TRAILING_BE_MULTIPLIER=1.80`).
  - Engine B (`MEAN_REVERSION_SQUEEZE`): TP at the closer of `1.6R` (`TP_SL_RATIO_MEAN_REV=1.6`) or `daily_vwap_price`, Trailing BE at `+1.25R` (`TRAILING_BE_MULTIPLIER_MEAN_REV=1.25`).
  - **18-Hour Stagnation Time-Stop (`HL_MAX_HOLD_HOURS_STAGNANT=18`):** In the 60s position monitor loop, closes any Hyperliquid position held `>= 18` hours whose unrealized PnL sits inside `[-0.30R, +0.40R]` (`close_reason="TIME_STOP_STAGNANT"`).
- **Polymarket Dual-Mode Sizing:**
  - Mode 1 (`POLY_STRUCTURAL_ARB`): Caps each leg at `<= 5%` equity and available top-of-book depth (`>= 5` shares, `>= $1.00`).
  - Mode 2 (`POLY_EVENT_SNIPER`): Quarter-Kelly dual-sided sizing (`BUY_YES` / `BUY_NO`) with realistic `POLYMARKET_MIN_EDGE = 0.06` (`6c`) and strict `5.0%` bankroll cap.

#### For Hyperliquid (Volatility-Adjusted Risk Sizing)

Never use arbitrary leverage. Size is dictated strictly by Stop-Loss distance derived from 14-period ATR:

- **Risk Per Trade ($R_{usd}$):** Base $2.0\%$ of current Total Account Equity ($E$) scaled by Gate 2 `risk_multiplier` (`0.50x`, `1.00x`, `1.25x`):
  $$R_{usd} = 0.02 \times \text{risk\_multiplier} \times E$$

- **Stop-Loss Distance ($\Delta_{SL}$) & 1:2 Take-Profit Target (`HL_SL_ATR_MULTIPLIER = 2.4`, `TP_SL_RATIO = 2.0`):**
  $$\Delta_{SL} = 2.4 \times \text{ATR}_{14}, \quad \Delta_{TP} = 2.0 \times \Delta_{SL} = 4.8 \times \text{ATR}_{14}$$
  $$\text{StopPrice}_{long} = \text{EntryPrice} - \Delta_{SL}, \quad \text{TakeProfit}_{long} = \text{EntryPrice} + 2.0 \times \Delta_{SL}$$
  $$\text{StopPrice}_{short} = \text{EntryPrice} + \Delta_{SL}, \quad \text{TakeProfit}_{short} = \text{EntryPrice} - 2.0 \times \Delta_{SL}$$
- **Expected Value Gate:** Require $\text{EV} = (P_{win} \times 2.0) - ((1 - P_{win}) \times 1.0) > 0$.
- **Exact Position Size in Units ($Q$):**
  $$Q = \frac{R_{usd}}{\Delta_{SL}}$$

- **Hard Leverage & Per-Trade Margin Cap:** Total Notional Position Value ($Q \times \text{EntryPrice}$) must never exceed $2.0 \times E$ (Maximum effective leverage = 2x), and margin locked in any single position must never exceed `MAX_MARGIN_ALLOCATION_PER_TRADE_PCT` ($35\%$ of $E$, i.e. $\$35.00$ margin / $\$70.00$ notional on a $\$100.00$ account), with at most `MAX_CONCURRENT_OPEN_POSITIONS` ($3$) open positions.

- **Take-Profit & Trailing Stop:**
  - Initial Take-Profit target set at $2.0 \times \Delta_{SL}$ ($4.8 \times \text{ATR}_{14}$ using strictly closed 15m candles, 1:2 Risk-to-Reward ratio, configurable via `TP_SL_RATIO`; Engine B caps at closer of `1.6R` or `daily_vwap_price`).
  - Once unrealized profit reaches $+1.80 \times \Delta_{SL}$ (configurable via `TRAILING_BE_MULTIPLIER`; `+1.25R` for Engine B via `TRAILING_BE_MULTIPLIER_MEAN_REV`), automatically move Stop-Loss to Breakeven ($\text{EntryPrice} \pm (\text{roundtrip\_fees} + 4\text{ bps slippage buffer})$).

#### For Polymarket (Quarter-Kelly Sizing)

- **Dual-Sided Edge Calculation (`BUY_YES` vs `BUY_NO`):**
  Let $P_{model}$ be the calibrated probability that the event resolves `YES`, and $P_{yes}$ be the current midpoint price of the `YES` token (with $P_{no} = 1 - P_{yes}$):
  - If $P_{model} - P_{yes} \ge 0.06$: Direction is `BUY_YES`, $\text{Edge} = P_{model} - P_{yes}$, and Effective Cost $C = P_{yes}$.
  - If $(1 - P_{model}) - P_{no} \ge 0.06$: Direction is `BUY_NO` (using `no_token_id`), $\text{Edge} = (1 - P_{model}) - P_{no}$, and Effective Cost $C = P_{no}$.
  - Otherwise, reject trade ($\text{Edge} < 0.06$, configurable via `POLYMARKET_MIN_EDGE`).

- **Quarter-Kelly Fraction ($f$):**
  $$f = 0.25 \times \left( \frac{\text{Edge}}{1 - C} \right)$$

- **Hard Cap & Fair-Value Interim Targets:**
  - Position size is $\min(f \times E, 0.05 \times E)$ (never allocate more than 5% of total bankroll to a single prediction market).
  - Interim Take-Profit aligns with fair-value convergence: $\text{TP} = \min(0.98,\; C + 0.85 \times \text{Edge})$ (rounded to tick).
  - Protective Stop-Loss widens to $\text{SL} = \max(\text{tick},\; 0.25 \times C)$ so normal binary orderbook swings do not prematurely stop out Quarter-Kelly positions prior to resolution.

#### Automated Circuit Breaker Rules

Before any order is emitted by Gate 3, query SQLite for the rolling 24-hour performance:

- **Rule 1 (Consecutive Losses with Scratch Immunity):** If the last 3 closed trades resulted in genuine losses (`realized_pnl_usd < -0.2% * anchor_equity`, excluding tiny breakeven scratches), trigger `CIRCUIT_BREAKER_ACTIVE` for 24 hours.
- **Rule 2 (Daily Drawdown Limit):** If rolling 24-hour realized + unrealized PnL is <= $-5.0\%$ of starting daily equity, cancel all open entry orders and trigger `CIRCUIT_BREAKER_ACTIVE` for 24 hours.

#### Live Execution & Reconciliation Hardening (v1.1.3)

- **Hyperliquid `normalTpsl` Brackets & Empty-Book Orphan Sweep:** Accepts `"waitingForTrigger"` / `"waitingForFill"` status strings, resolves trigger OIDs via `openOrders` matching `cloid`, refreshes live mid/book price immediately before submission, applies bounded IOC entry slippage (`+/-0.35%`) and protective market-trigger SL limit buffers (`+/-3.0%` while keeping `triggerPx` exact), aggregates multi-fill `userFills` exits, looks up per-coin `sz_decimals` during `/halt` orphan sweeps, alerts + re-places protective SL triggers if a live SL disappears from `openOrders`, and periodically checks `fetch_clearinghouse_state()` every 5 empty-book reconcile ticks in live modes to alert via Telegram if any untracked Hyperliquid position exists.
- **Polymarket CLOB Execution & Partial `SELL` Persistence:** Inspects live `/book` best ask on `BUY` (capped to preserve `edge >= 0.12`) and best bid on `SELL` (with `0.95` protective floor), polls `get_order()`, cancels unfilled remainders, re-reads `get_order()` once post-cancel for in-flight partial fills, and persists remaining unsold `filled_units` (`units - sold_units`) in SQLite before raising `RuntimeError` when a live `SELL` only partially fills (or zero-fills) during reconciliation or `/halt` so subsequent retries sell only the remaining shares.
- **Concurrency, Digest Initialization & Migration Safety:** Reconciliation fetches live prices outside `self._funnel_lock` and wraps all state mutations and Rule 2 evaluation inside `self._funnel_lock`. Initial `risk_state` creation seeds `last_weekly_digest_utc` and `last_monthly_digest_utc` with `ref_now` so missed Sunday/month-end windows catch up cleanly without premature first-boot firing. SQLite migrations add missing columns before creating indexes on migrated columns.

---

## 7. AI ORCHESTRATION & PROMPT SPECIFICATIONS (GATE 2 — v1.1.4)

To prevent hallucination and enforce deterministic parsing, all LLM calls enforce strict JSON output matching `CatalystExtractionDTO` (Step 2A) and `AIVerificationResultDTO` (Step 2B).

### Step 2A: DeepSeek-V4.1-Flash Dual-Track Audit & Live Search/Fetch

- **Model & Endpoint:** DeepSeek-V4.1-Flash (`DEEPSEEK_MODEL=deepseek-flash`) via `POST https://api.deepseek.com/v1/chat/completions` with stateless fresh 2-message prompts per anomaly, built-in `web_search` (`/v1/tools/search`) and `web_fetch` (`/v1/tools/fetch`) capped at `DEEPSEEK_MAX_SEARCH_CALLS=2`, `120.0s` read timeout, `reasoning_content` + `<think>` capture merged into `audit_reasoning_trace` (<= 2500 chars), and `<recent_closed_trades_memory>` episodic memory injection (<= 900 chars). Legacy fallback to xAI `grok-4.7` activates only when `DEEPSEEK_API_KEY` is unset.
- **Track A (`HYPERLIQUID` — Order-Flow Breakout + Minefield & Hazard Audit):**

```plaintext
You are an institutional quantitative microstructure and risk intelligence auditor.
This Hyperliquid perpetuals signal already passed deterministic Gate 1 order-flow criteria (RVOL, 1h OI expansion, CLV, VWAP band, funding, and spot-perp basis).
A breaking news catalyst is NOT required for Track A approval. Use at most 2 search/fetch calls to execute a Minefield & Hazard Audit covering:
- Active protocol exploits/hacks, exchange delistings, massive same-day token unlocks, or Lookonchain/Arkham CEX whale dumps.
Set is_hazard_or_trap=true ONLY when an active disqualifying hazard or trap is verified; otherwise evaluate microstructure alignment and return strictly valid JSON.
```

- **Track B (`POLYMARKET` — Short-Horizon Event Catalyst):**

```plaintext
You are an institutional prediction market event intelligence extractor.
Search live news and official sources from the last 180 minutes for a concrete, verifiable real-world catalyst explaining the recent odds move.
Require catalyst_found=true, age_in_minutes <= 180, and verifiable_source_urls for approval; reject recycled news, rumor spam, or sports/noise moves.
Output strictly valid JSON.
```

### Step 2B: Calibrated Probability Judge & Red-Team Prosecutor

- **Model & Endpoint:** Google AI Studio Free Tier `gemini-decision-1` (`$0`) via `POST https://generativelanguage.googleapis.com/v1beta/decisions` (primary, zero output tokens; see `docs/gemini_decision_api.md`), with stateless JSON-mode fallback to `deepseek-flash` (or legacy `grok-4.7` `XAI_JUDGE_EFFORT=medium`) with tools disabled when `GEMINI_API_KEY` is unset.
- **Price-Masking & Anti-Anchoring Contract:**

```plaintext
Current market prices, ATR-14, and bid-ask spreads are intentionally hidden from Step 2B during probability estimation to prevent anchoring bias.
- Track A (HYPERLIQUID): Evaluate microstructure quality, order-flow conviction, absence of active hazards/traps, and P(hits 2R Take-Profit before 1R Stop-Loss).
- Track B (POLYMARKET): Evaluate catalyst freshness (<= 180m), source verifiability, manipulation/trap risk, and calibrated unconditional P(YES).
```

---

## 8. DATABASE SCHEMA (SQLITE WAL)

Initialize on startup in `src/infrastructure/db/sqlite_client.py`:

```sql
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS hl_oi_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    coin TEXT NOT NULL,
    timestamp_epoch_ms INTEGER NOT NULL,
    open_interest REAL NOT NULL,
    mark_px REAL NOT NULL,
    funding_rate REAL DEFAULT 0.0
);

CREATE INDEX IF NOT EXISTS idx_hl_oi_coin_time ON hl_oi_snapshots(coin, timestamp_epoch_ms);

CREATE TABLE IF NOT EXISTS pm_market_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    market_id TEXT NOT NULL,
    timestamp_epoch_ms INTEGER NOT NULL,
    yes_midpoint REAL NOT NULL,
    volume_24h REAL NOT NULL,
    volume_total REAL
);

CREATE INDEX IF NOT EXISTS idx_pm_snap_mkt_time ON pm_market_snapshots(market_id, timestamp_epoch_ms);

CREATE TABLE IF NOT EXISTS anomalies (
    anomaly_id TEXT PRIMARY KEY,
    timestamp_utc TEXT NOT NULL,
    venue TEXT NOT NULL,
    symbol_or_market_id TEXT NOT NULL,
    asset_name_or_question TEXT NOT NULL,
    target_token_id TEXT,
    proposed_direction TEXT NOT NULL,
    current_price TEXT NOT NULL,
    rvol_ratio REAL NOT NULL,
    oi_delta_1h_pct REAL,
    funding_rate_hourly REAL,
    vwap_distance_pct REAL,
    btc_1h_return_pct REAL,
    atr_14 TEXT,
    hours_to_resolution REAL,
    bid_ask_spread TEXT DEFAULT '0.0',
    market_volume_usd TEXT,
    neg_risk INTEGER DEFAULT 0,
    spot_perp_basis_pct REAL,
    funding_rate_1h_delta REAL,
    vwap_zscore REAL,
    clv_ratio REAL,
    raw_clv_ratio REAL,
    pm_price_delta_1h REAL,
    strategy_type TEXT DEFAULT 'MOMENTUM_BREAKOUT',
    quant_composite_score REAL DEFAULT 0.0,
    trigger_candle_close_ts_ms INTEGER,
    daily_vwap_price TEXT,
    best_ask_yes TEXT,
    best_ask_no TEXT,
    arb_top_book_depth_usd TEXT,
    passed_gate2 INTEGER DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_anomalies_sym_ts ON anomalies(symbol_or_market_id, timestamp_utc);
CREATE INDEX IF NOT EXISTS idx_anomalies_venue_sym_ts ON anomalies(venue, symbol_or_market_id, timestamp_utc);
CREATE INDEX IF NOT EXISTS idx_anomalies_ts ON anomalies(timestamp_utc);

CREATE TABLE IF NOT EXISTS ai_verifications (
    anomaly_id TEXT PRIMARY KEY,
    primary_catalyst_summary TEXT NOT NULL,
    source_timestamps_verified INTEGER NOT NULL,
    bull_thesis_score INTEGER NOT NULL,
    red_team_veto INTEGER NOT NULL,
    red_team_penalty INTEGER NOT NULL,
    estimated_win_probability REAL NOT NULL,
    final_confidence_score INTEGER NOT NULL,
    raw_json_response TEXT NOT NULL,
    is_paid_call INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'COMPLETED',
    evaluated_at_utc TEXT,
    ai_latency_ms INTEGER,
    ev_r REAL,
    conviction_tier TEXT DEFAULT 'NONE',
    risk_multiplier TEXT DEFAULT '0.00',
    FOREIGN KEY(anomaly_id) REFERENCES anomalies(anomaly_id)
);

CREATE INDEX IF NOT EXISTS idx_ai_verif_eval_ts ON ai_verifications(evaluated_at_utc, is_paid_call);

CREATE TABLE IF NOT EXISTS account_ledger (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    equity_usd TEXT NOT NULL,
    available_margin_usd TEXT NOT NULL,
    locked_margin_usd TEXT NOT NULL DEFAULT '0.000000',
    realized_pnl_cumulative_usd TEXT NOT NULL DEFAULT '0.000000',
    total_fees_paid_usd TEXT NOT NULL DEFAULT '0.000000',
    updated_at_utc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS risk_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    circuit_breaker_until_utc TEXT,
    circuit_breaker_reason TEXT DEFAULT '',
    last_loss_streak_closed_at_utc TEXT,
    daily_equity_anchor_usd TEXT NOT NULL,
    daily_equity_anchor_date_utc TEXT NOT NULL,
    last_weekly_digest_utc TEXT,
    last_monthly_digest_utc TEXT,
    updated_at_utc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS trades (
    order_id TEXT PRIMARY KEY,
    anomaly_id TEXT NOT NULL,
    venue TEXT NOT NULL,
    symbol_or_market_id TEXT NOT NULL,
    execution_mode TEXT NOT NULL,
    direction TEXT NOT NULL,
    status TEXT NOT NULL, -- OPEN, CLOSED_TP, CLOSED_TP_TRAIL, CLOSED_BE, CLOSED_SL, CLOSED_MANUAL, CANCELLED
    entry_price TEXT NOT NULL,
    exit_price TEXT,
    stop_loss_price TEXT NOT NULL,
    initial_stop_loss_price TEXT,
    take_profit_price TEXT NOT NULL,
    position_size_usd TEXT NOT NULL,
    position_size_units TEXT NOT NULL,
    realized_pnl_usd TEXT DEFAULT '0.0',
    fees_paid_usd TEXT DEFAULT '0.0',
    slippage_est_usd TEXT DEFAULT '0.0',
    max_favorable_excursion_pct REAL DEFAULT 0.0,
    max_adverse_excursion_pct REAL DEFAULT 0.0,
    close_reason TEXT,
    opened_at_utc TEXT NOT NULL,
    closed_at_utc TEXT,
    target_token_id TEXT,
    initial_atr_14 TEXT,
    trailing_be_activated INTEGER DEFAULT 0,
    ratchet_stage INTEGER DEFAULT 0,
    macro_theme TEXT,
    quote_drift_pct REAL,
    total_exec_delay_ms INTEGER,
    margin_locked_usd TEXT DEFAULT '0.0',
    sz_decimals INTEGER,
    tick_size TEXT DEFAULT '0.01',
    neg_risk INTEGER DEFAULT 0,
    exchange_order_id TEXT,
    sl_order_id TEXT,
    tp_order_id TEXT,
    cloid TEXT,
    filled_units TEXT,
    strategy_type TEXT DEFAULT 'MOMENTUM_BREAKOUT',
    FOREIGN KEY(anomaly_id) REFERENCES anomalies(anomaly_id)
);

CREATE INDEX IF NOT EXISTS idx_trades_status_closed ON trades(status, closed_at_utc);

CREATE TABLE IF NOT EXISTS pending_approvals (
    order_id TEXT PRIMARY KEY,
    anomaly_id TEXT NOT NULL,
    venue TEXT NOT NULL,
    symbol_or_market_id TEXT NOT NULL,
    anomaly_json TEXT NOT NULL,
    verification_json TEXT NOT NULL,
    order_json TEXT NOT NULL,
    created_at_utc TEXT NOT NULL,
    expires_at_utc TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'PENDING',
    resolution_reason TEXT
);

CREATE INDEX IF NOT EXISTS idx_pending_approvals_status_exp ON pending_approvals(status, expires_at_utc);

CREATE TABLE IF NOT EXISTS brier_tracking (
    prediction_id TEXT PRIMARY KEY,
    anomaly_id TEXT NOT NULL,
    predicted_prob REAL NOT NULL,
    actual_outcome INTEGER, -- 1 for win/resolved YES, 0 for loss/resolved NO
    brier_score_component REAL,
    recorded_at_utc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS funnel_metrics (
    metric_date_utc TEXT PRIMARY KEY,
    hl_scanned INTEGER NOT NULL DEFAULT 0,
    hl_passed_gate1 INTEGER NOT NULL DEFAULT 0,
    pm_scanned INTEGER NOT NULL DEFAULT 0,
    pm_passed_gate1 INTEGER NOT NULL DEFAULT 0,
    pre_gate2_shield_blocked INTEGER NOT NULL DEFAULT 0,
    gate2_approved INTEGER NOT NULL DEFAULT 0,
    gate2_vetoed INTEGER NOT NULL DEFAULT 0,
    trades_opened INTEGER NOT NULL DEFAULT 0
);
```

---

## 9. PHASED IMPLEMENTATION ROADMAP (FOR AI CODING ASSISTANT)

When generating code for this repository, execute strictly in the following sequential phases. Do not skip ahead until unit tests for the current phase pass.

### Phase 1: Foundation, Config & SQLite WAL Persistence

- Create `pyproject.toml` and `.env.example` containing keys for `EXECUTION_MODE=PAPER`, `HYPERLIQUID_WALLET_ADDRESS`, `HYPERLIQUID_PRIVATE_KEY`, `POLYMARKET_PRIVATE_KEY`, `POLYMARKET_FUNDER_ADDRESS`, `DEEPSEEK_API_KEY`, `DEEPSEEK_MODEL=deepseek-flash`, `DEEPSEEK_MAX_SEARCH_CALLS=2`, `GEMINI_API_KEY`, `GEMINI_DECISION_MODEL=gemini-decision-1`, `TELEGRAM_BOT_TOKEN`, and `TELEGRAM_CHAT_ID`.
- Implement src/config/settings.py, src/domain/enums.py, and src/domain/dtos.py.
- Implement `src/infrastructure/db/sqlite_client.py` and `repositories.py` with full async CRUD operations for `hl_oi_snapshots`, `anomalies`, `ai_verifications`, `trades` (including `get_recent_closed_trades_summary(limit=5)`), and `brier_tracking`.
- Verification: Run pytest tests/unit/test_dtos.py to validate schema serialization and SQLite WAL creation.

### Phase 2: Gate 1 — Market Ingestion & Deterministic Quant Filters

- Implement src/infrastructure/venues/hyperliquid_client.py to fetch all mid-prices, 24h volume, Open Interest history, Funding Rates, and 15m candles from Hyperliquid Info API (https://api.hyperliquid.xyz/info).
- Implement src/infrastructure/venues/polymarket_client.py to fetch active markets from Gamma API and orderbook spreads from CLOB API.
- Implement src/use_cases/gate1_quant_filter.py containing vectorized calculation functions for RVOL, VWAP, ATR-14, and OI Delta.
- Verification: Run pytest tests/unit/test_gate1_math.py with mock candle/OI arrays and run a live read-only scan printing detected anomalies to console.

### Phase 3: Gate 2 — LLM Router & Dual-Track Adversarial Verifier

- Implement src/infrastructure/llm/router.py (`DeepSeekRouter` + Google Decisions API + legacy xAI fallback) using httpx.AsyncClient with capped search/fetch tools, timeout handling, CoT trace capture, and strict JSON schema validation.
- Implement src/infrastructure/llm/prompts.py and src/use_cases/gate2_ai_verifier.py chaining Step 2A (DeepSeek-V4.1-Flash Track A Minefield Audit / Track B Event Catalyst + episodic memory) into Step 2B (`gemini-decision-1` calibrated probability judge / `deepseek-flash` fallback).
- Verification: Run pytest tests/unit/test_gate2_verifier.py to verify Dual-Track scoring, tool capping, CoT capture, episodic memory <= 900 chars, and hard-veto short-circuiting.

### Phase 4: Gate 3 — Risk Engine, Paper Trading & Telegram Command Center

- Implement src/use_cases/gate3_risk_engine.py (ATR sizing, Quarter-Kelly, 2% max risk cap, and SQLite Circuit Breaker checks).
- Implement src/use_cases/portfolio_manager.py to simulate fills, monitor virtual Stop-Loss / Take-Profit hits against live Hyperliquid/Polymarket prices in PAPER mode, and calculate Brier Scores.
- Implement src/infrastructure/notifications/telegram_bot.py with /status, /pnl, /halt, and interactive [Approve Trade] / [Reject Trade] inline buttons for SEMI_AUTO mode.
- Assemble main.py async event loop and deploy to VPS in PAPER mode for a mandatory 7-day forward test before enabling live wallet signing.

---

## 10. REAL-TIME TACTICAL TELEMETRY SIDECAR, ON-DEMAND POSITION CHARTS & BOLT v2.2 GUARDRAILS

BOLT v2.2 preserves the mature 3-gate funnel, SQLite WAL persistence, zero-blocking telemetry ring buffer, read-only FastAPI sidecar, and `HyperliquidMarketRelay` WebSocket relay while adding surgical institutional risk precision, adaptive regime defense, execution realism, and on-demand position chart telemetry:

### 10.1 BOLT v2.2 Surgical Engine Upgrades (`src/` & `main.py`)

1. **Universal Hard Volatility-Adjusted Risk-Cap & Self-Calibrating Conviction Tiers:**
   - Enforces deterministic hard risk caps across BOTH Hyperliquid and Polymarket: `TIER_1_HALF` = `1.00%` equity, `TIER_2_FULL` = `1.50%` equity, `TIER_3_HIGH` = `1.50%` (`1.00x`) locked while `closed_trades < 20` (`TIER3_MIN_TRADES_UNLOCK`) OR `rolling_mean_brier >= 0.22` (`TIER3_BRIER_UNLOCK_THRESHOLD`), automatically unlocking `1.875%` (`1.25x`) ONLY when `closed_trades >= 20` AND `rolling_mean_brier < 0.22`.
   - **Hyperliquid Volatility Cliff Guard (`HL_MAX_SL_DISTANCE_PCT = 0.040`):** Rejects stops wider than `4.0%` both pre-Gate-2 (`$0` AI cost) and at Gate 3 (`WIDE_SL_VOLATILITY_REJECT`).
   - **Portfolio Total Open-Risk Cap (`MAX_PORTFOLIO_OPEN_RISK_PCT = 0.045`):** Sums worst-case open SL risk across all active trades (ratcheted BE positions count as `$0` downside risk). Scales down cleanly when remaining room `>= 0.75%` equity; drops at Gate 3 with `PORTFOLIO_RISK_CAP_REACHED` (`drop_code="RISK_CAP"`) when `< 0.75%`.
2. **Two-Stage Stepped Ratchet SL & `CLOSED_BE` / `CLOSED_TP_TRAIL` Accounting:**
   - **Engine A (`MOMENTUM_BREAKOUT`, TP `2.0R`):** Step 1 at `>= +1.25R` moves SL to `entry +/- 0.10R` (`ratchet_stage=1`); Step 2 at `>= +1.60R` moves SL to `entry +/- 0.80R` (`ratchet_stage=2`).
   - **Engine B (`MEAN_REVERSION_SQUEEZE`):** Step 1 at `>= +1.00R` moves SL to `entry +/- 0.10R` (`ratchet_stage=1`); Step 2 at `>= +1.35R` moves SL to `entry +/- 0.65R` (`ratchet_stage=2`).
   - Strictly monotonic (never widens SL). Closing on Step 1 SL classifies `CLOSED_BE` (`TRAILING_BE_HIT`), excluding it from `actual_outcome=0` Brier penalty (`actual_outcome=NULL`, `brier_score_component=NULL`) and win-rate denominator (`W / L / BE`). Closing on Step 2 profit-locked SL classifies `CLOSED_TP_TRAIL` (`TRAILING_PROFIT_LOCK_HIT`, `actual_outcome=1`).
3. **Polymarket Institutional Guardrails & Cross-Venue Correlation Lock (`CORR_LOCK`):**
   - Rejects `entry_price > 0.58` (`PM_MAX_ENTRY_PRICE`) or implied `(TP - Entry) / (Entry - SL) < 0.45` (`PM_MIN_RR_RATIO`) pre-Gate-2 (`$0` AI cost) and at Gate 3.
   - Keeps wide `-75%` binary SL while sizing stake by dollar risk (`min(kelly, risk_usd / sl_distance_pct, equity * 0.03)`) with small-account 5-share floor strictly bounded `<= 2.0%` risk & `<= 3.0%` stake.
   - Expands sports/eSports/pop-culture blacklist (`counter-strike`, `cs2`, `dota`, `valorant`, `league of legends`, `bo3`, `bo5`, `nba`, `nfl`, `mlb`, `nhl`, `ufc`, `premier league`, `champions league`, `oscars`, `grammy`, `tweet`, `mention`).
   - Enforces `240m` adaptive cooldown (`PM_STALE_COOLDOWN_MINUTES=240`) on Polymarket markets rejected by `step2a-short-circuit`.
   - **Cross-Venue Macro Theme Correlation Lock (`CORR_LOCK`):** Rule A permits max `1` active Polymarket position per normalized macro theme (`BTC`, `ETH`, `SOL`, `MACRO_FED`, etc.); Rule B permits max `2` concurrent same-direction crypto/macro bets across HL + PM combined.
4. **Adaptive BTC Higher-Timeframe Regime Filter (`REGIME_STATUS`):**
   - 1 cached BTC `1h` fetch per 5-minute scan aggregated into UTC-aligned `4h` candles computes `EMA20_4H`, `EMA50_4H`, and `6h`/`24h` `%` changes:
     - `SEVERE_BEAR`: `BTC < EMA20_4H` AND (`6h <= -3.0%` OR `24h <= -5.0%`) -> blocks `MOMENTUM_BREAKOUT LONG` pre-Gate-2 (`REGIME_COUNTER_TREND_BLOCK`), permits `MEAN_REVERSION_SQUEEZE LONG` at `0.5x` risk, leaves `SHORT` unrestricted.
     - `SEVERE_BULL`: `BTC > EMA20_4H` AND (`6h >= +3.0%` OR `24h >= +5.0%`) -> symmetric block on `MOMENTUM_BREAKOUT SHORT`, `0.5x` on `MEAN_REVERSION_SQUEEZE SHORT`, `LONG` unrestricted.
     - `NEUTRAL`: all other conditions -> unrestricted (`1.0x`).
   - Emits `REGIME_STATUS` telemetry event every scan cycle.
5. **Parallel Gate-2 Concurrency & Live Re-Quote Max-Chase Guard:**
   - `process_anomalies_batch()` performs atomic Pre-Gate-2 Cost Shield & quota reservation under `self._quota_lock`, fans out Gate 2 evaluations concurrently via `asyncio.gather` bounded by `asyncio.Semaphore(3)`, and serializes Gate 3 Risk + Correlation Lock + Live Re-Quote + Execution under `self._funnel_lock`.
   - Immediately post-Gate-2, fetches a fresh execution quote (`execution_quote_price`): aborts (`STALE_PRICE_ABORT`, `drop_code="STALE_PRICE"`) if HL adverse drift exceeds `min(0.30 * init_sl_pct, 0.006)` (`MAX_CHASE_DRIFT_R=0.30`, `MAX_CHASE_DRIFT_PCT=0.006`) or PM adverse drift exceeds `$0.03` / breaks max entry or min R:R; otherwise fills realistically at the fresh quote, rebases SL/TP around the actual fill, and persists `quote_drift_pct` and `total_exec_delay_ms`.

### 10.2 Real-Time Tactical Telemetry Sidecar & On-Demand Position Charts (`dashboard/`)

1. **Non-Blocking Versioned Telemetry Emitter (`src/infrastructure/telemetry/event_bus.py`):**
   - Appends single-line `schema_version: "1.0"` JSON events (`GATE1_SCAN`, `GATE1_FILTER`, `REGIME_STATUS`, `SHIELD`, `GATE2_STEP2A`, `GATE2_STEP2B`, `GATE3_RISK`, `EXECUTION`) to `TELEMETRY_EVENTS_PATH` capped atomically at `TELEMETRY_MAX_EVENTS=500`.
2. **Isolated Strictly Read-Only FastAPI Sidecar (`dashboard/api/`):**
   - Opens SQLite via RFC 3986 URI `mode=ro` plus `PRAGMA query_only = ON;` and `PRAGMA busy_timeout = 3000;`, dynamically inspecting `PRAGMA table_info(...)` for schema resilience.
   - Exposes ONLY `GET` routes (`/api/v1/health`, `/api/v1/overview`, `/api/v1/snapshot`, `/api/v1/positions/{order_id}/candles`, `/api/v1/stream`) plus strictly read-only push WebSocket `WS /api/v1/ws/market`.
   - **On-Demand Position Candles (`dashboard/api/position_candles.py`):** Reads position metadata from `?mode=ro` SQLite, fetches up to `60` (`10..120`) Hyperliquid candles (`5m`/`15m`/`1h`) on-demand via stdlib `urllib.request` with an in-memory `30s` TTL LRU cache (max 10 entries, zero disk writes, zero background polling), computes exact `ratchet_step1_price` & `ratchet_step2_price`, and falls back cleanly to `chart_mode: "BINARY_BRACKET"` (plus `pm_market_snapshots` points) for Polymarket positions.
   - **Guardrail Overview (`GET /api/v1/overview`):** Exposes `circuit_breaker` (`active`, `reason`, `resume_at_utc`), `btc_regime` (`state`, `btc_6h_chg_pct`, `btc_24h_chg_pct`), `portfolio_open_risk_usd`, `portfolio_max_risk_usd`, `closed_be_count`, `closed_tp_trail_count`, and BE-excluded `win_rate_pct`.
   - **On-Demand `HyperliquidMarketRelay` (`dashboard/api/market_relay.py`):** Connects at most ONE upstream Hyperliquid WebSocket strictly while `>= 1` authenticated browser client is connected, closing automatically `15s` after the last disconnect.
   - Enforces constant-time `DASHBOARD_ACCESS_TOKEN` verification on all protected endpoints and WS (`401`/`4401`), scrubs `?token=` from access logs, receives ZERO exchange/LLM/Telegram secrets, and stays inside `192m` RAM (`./data:/app/data:ro`, `127.0.0.1:8080`).
3. **Institutional Swiss-Quant Single-Page UI (`dashboard/web/`):**
   - Matte obsidian/graphite execution terminal featuring:
     - Click-to-inspect `PositionChartDrawer.tsx` (pure SVG candlesticks + TP / Ratchet S2 / BE Trigger / Entry / Active SL / 500ms Live Mark tracker overlays, `5m`/`15m`/`1h` switcher, `ESC` close, Polymarket `BINARY_BRACKET` mode).
     - Conditional crimson Circuit Breaker alert banner with live 1-second resume countdown directly below `MarketTickerStrip`.
     - Compact `REGIME: NEUTRAL/BEAR/BULL` and `RISK: $X.XX / $4.50` badges plus `W / L / BE` win-rate breakdown in `HeaderBar.tsx`.
     - Explicit Gate 3 Risk `PASS / DROP` counters and drop codes (`CORR_LOCK`, `WIDE_SL`, `RISK_CAP`, `STALE_PRICE`) on `DecisionPipeline.tsx`.
     - `"Remember this device"` (`localStorage` checked by default, `sessionStorage` when unchecked) in `TokenGate.tsx` with instant `LOCK` clear in `HeaderBar.tsx`.

### 10.3 Clean v2.0-Baseline Archive & BOLT v2.2 VPS Deployment

1. Export the final v2.0 audit report (`docker compose exec bolt python scripts/export_audit_report.py --db data/bolt.db --out reports/bolt_v20_baseline_final.csv`).
2. Stop both containers (`docker compose down`) and archive the baseline ledger (`mkdir -p data/archive_v20 && mv data/bolt.db* data/telemetry_events.jsonl data/archive_v20/`), or leave `data/bolt.db` in place for automatic backward-compatible SQLite column migration.
3. Pull BOLT v2.2 (`git pull`), add the v2.2 guardrail defaults from `.env.example` into `.env`, and rebuild/start both containers (`docker compose up -d --build`).
