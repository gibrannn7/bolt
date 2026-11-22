# BOLT Forensic Pre-Deployment Audit Report

**Audit Date (UTC):** 2026-11-19
**Target Deployment:** Linux VPS (Ubuntu 24.04 LTS, 2 vCPU / 2 GB RAM, Docker Compose)
**Scope:** Full-repository line-by-line audit (root config, container manifests, `docs/`, `src/`, `scripts/`, `tests/`, `.env` key structure, and runtime artifacts)
**Audit Baseline:** 19/19 existing `pytest` checks pass locally; `hyperliquid-python-sdk` and `py-clob-client` are not installed in the active environment or Docker image.

---

## 1. Executive Readiness Verdict

### (A) 24/7 VPS `PAPER` Mode Deployment
- **Readiness Score:** `48 / 100`
- **Verdict:** **NO-GO (Hold Pending Wave 1 Critical Patches)**
- **Summary:** The 3-Gate Funnel design, core ATR/Quarter-Kelly formulas, SQLite WAL foundation, and deterministic Gate 1 microstructure thresholds are conceptually sound. However, deploying `PAPER` mode to an Ubuntu 24.04 VPS today will fail on startup or produce corrupted forward-test telemetry and uncontrolled AI API spend due to:
  1. **Immediate Container Startup Failure (`CRIT-10`):** Non-root `boltuser` (dynamic system UID ~999) cannot write to host bind-mounted `./data` and `./reports` (typically UID 1000/root), causing immediate SQLite open failure.
  2. **Unbounded AI Spend Loop (`CRIT-06`, `CRIT-11`):** Failed or timed-out Gate 2 requests are never persisted to `ai_verifications`, bypassing both the 180-minute cooldown (Layer 2) and the 12/24h daily cap (Layer 4) while retrying 3x per 5-minute scan. Setting `GEMINI_API_KEY` without `XAI_API_KEY` fabricates synthetic catalysts.
  3. **Permanent Circuit Breaker Deadlock & State Loss (`CRIT-07`, `CRIT-12`):** Lockout timestamps live only in memory (erased on restart), and after 3 consecutive losses + 24h expiration, `get_recent_closed_trades(3)` re-triggers on the exact same 3 losing trades indefinitely. Rule 2 drawdown and `/halt` also leak `locked_margin_usd` permanently and never receive `unrealized_pnl_usd`.
  4. **Broken Paper Accounting & Reconciliation (`CRIT-08`, `CRIT-09`, `HIGH-04`, `HIGH-06`):** Polymarket positions are never priced or closed in `main.py` (remaining `OPEN` indefinitely), `BUY_NO` token reconciliation is inverted, concurrent Hyperliquid/Polymarket scan loops race on `account_ledger` (lost updates) and Pre-Gate-2 caps, Polymarket (`2.50`) starves Hyperliquid (`~0.15-1.20`) in Layer 3 ranking, and 2-decimal ledger quantization obliterates fees `< $0.005` (`$10.00-$14.28` HL trades record `$0.00` fees forever).
  5. **Broken Operations & Shutdown (`CRIT-05`, `HIGH-05`):** Inbound Telegram polling is never started in `main.py` (`/status`, `/pnl`, `/export`, `/halt` are dead), `main.py` runs `initialize()` and `shutdown()` twice, and there is no `SIGTERM` handler for graceful container shutdown.

### (B) Real-Money `SEMI_AUTO` / `FULL_AUTO` Execution
- **Readiness Score:** `16 / 100`
- **Verdict:** **HARD NO-GO (Do NOT Fund Wallets or Configure Live Private Keys)**
- **Summary:** Live real-money trading is functionally incomplete and financially dangerous. Activating `SEMI_AUTO` or `FULL_AUTO` today guarantees exchange rejections, orphaned unhedged positions, silent capital loss, and unauthorized remote control:
  1. **Zero Exchange-Side Risk Protection (`CRIT-01`, `CRIT-02`):** Hyperliquid live execution submits only a naked GTC limit entry with NO Stop-Loss trigger order, NO Take-Profit order, NO `update_leverage` call, NO trailing-stop modification, and NO `close_position` / `cancel_order` methods. Polymarket live execution lacks `signature_type`, `neg_risk` EIP-712 options, fill verification, `SELL` exit execution, and market resolution/redemption. When BOLT marks a trade `CLOSED_SL`, `CLOSED_TP`, or `CANCELLED` in SQLite, the real-money position remains open and unmonitored on-chain.
  2. **Guaranteed Exchange Rejections (`CRIT-03`, `CRIT-04`, `HIGH-10`):** `szDecimals = 0` coins (DOGE, kPEPE, WIF, HPOS, etc.) are corrupted from lot step `1` to `0.1`; Hyperliquid prices are sent with 6 decimals and up to 11 significant figures (violating HL's 5-sig-fig and `6 - szDecimals` decimal rules, already proven by `64312.514285` in `reports/bolt_audit_report.csv`); Polymarket rounding ignores `minimum_tick_size`; Docker does not even install `hyperliquid-python-sdk` or `py-clob-client`.
  3. **Zero Live Reconciliation & Broken `SEMI_AUTO` Controls (`CRIT-01`, `CRIT-02`, `HIGH-01`, `HIGH-02`):** `place_order` ignores Hyperliquid `statuses[0].error` payloads and treats resting GTC orders as 100% instant fills; no duplicate-symbol guard exists for Hyperliquid one-way positions; `SEMI_AUTO` pending orders have no persistence, no expiry TTL, and skip Gate 3 / price / circuit-breaker re-validation on approval.
  4. **Critical Cybersecurity Gaps (`CRIT-05`, `HIGH-03`, `HIGH-08`):** Telegram C2 handlers perform zero `chat_id` or `from_user.id` authorization checks; `TELEGRAM_BOT_TOKEN` is embedded in URLs logged by `httpx` exceptions; private keys are plain `str` attributes in `Settings`; untrusted Polymarket titles and X posts flow unframed into Step 2B prompts (prompt injection + price-anchoring leakage).

---

## 2. Complete File-by-File Inventory & Audit Matrix

Every file across the repository was read in full and cross-referenced. Runtime/ignored artifacts were also inspected.

| File Path | Layer / Role | Status | Primary Findings |
| :--- | :--- | :--- | :--- |
| `main.py` | Root entrypoint & async orchestrator | `CRITICAL_BUG` | `CRIT-05`, `CRIT-08`, `CRIT-09`, `HIGH-02`, `HIGH-05`, `MED-01` |
| `Dockerfile` | Multi-stage production container build | `CRITICAL_BUG` | `CRIT-10`, `HIGH-05`, `LOW-01` |
| `docker-compose.yml` | 24/7 VPS service orchestration | `CRITICAL_BUG` | `CRIT-10`, `HIGH-05`, `LOW-01` |
| `pyproject.toml` | Package & dependency specification | `NEEDS_HARDENING` | `CRIT-10`, `LOW-01` |
| `.env.example` | Environment template | `NEEDS_HARDENING` | `MED-01` |
| `.env` | Local runtime config (audited masked) | `PASS` | Safe PAPER/MOCK defaults; ignored by Git (`!!`) |
| `.gitignore` | Git secret/artifact exclusion rules | `PASS` | Excludes `.env*`, `*.db*`, `reports/*.csv`, `logs/` |
| `.dockerignore` | Docker build context exclusions | `PASS` | Excludes `.env*`, `.git`, `*.db*`, `data/`, `reports/`, `tests/` |
| `README.md` | Operator documentation & runbook | `NEEDS_HARDENING` | `MED-06` (recommends smoke test in prod container which overwrites audit CSV) |
| `docs/blueprint.md` | Master architectural & math contract | `NEEDS_HARDENING` | `LOW-02` (Section 7 Step 2B drift vs Gemini Decision-1; Spot claim) |
| `docs/hyperliquid_api.md` | Hyperliquid Info/Exchange API spec | `PASS` | Authoritative reference (2468 lines verified) |
| `docs/polymarket_api.md` | Polymarket Gamma/CLOB/SDK API spec | `PASS` | Authoritative reference (3754 lines verified) |
| `docs/xai_grok_api.md` | xAI Grok-4.7 Responses API spec | `NEEDS_HARDENING` | `LOW-02` (Step 2A schema missing 3 fields required by `prompts.py`) |
| `docs/gemini_decision_api.md` | Google Gemini Decision-1 API spec | `PASS` | Authoritative reference (102 lines verified) |
| `src/__init__.py` | Package marker | `PASS` | Minimal docstring |
| `src/config/__init__.py` | Package marker | `PASS` | Minimal docstring |
| `src/config/settings.py` | Pydantic `BaseSettings` loader | `NEEDS_HARDENING` | `HIGH-03` (plaintext `str` secrets), `MED-01` (dead/shadowed keys) |
| `src/domain/__init__.py` | Package marker | `PASS` | Minimal docstring |
| `src/domain/enums.py` | Core domain enums | `PASS` | Matches `docs/blueprint.md` |
| `src/domain/dtos.py` | Immutable Pydantic v2 DTOs | `NEEDS_HARDENING` | `CRIT-01`, `CRIT-02`, `CRIT-08` (missing execution/token fields on `TradeRecordDTO`) |
| `src/domain/interfaces.py` | Repository protocols & venue ABCs | `NEEDS_HARDENING` | `MED-05` (protocol signature drift vs concrete classes) |
| `src/use_cases/__init__.py` | Package marker | `PASS` | Minimal docstring |
| `src/use_cases/gate1_quant_filter.py` | Gate 1 deterministic quant filters | `CRITICAL_BUG` | `CRIT-03`, `HIGH-04`, `HIGH-11`, `MED-04`, `LOW-01`, `LOW-02` |
| `src/use_cases/gate2_ai_verifier.py` | Gate 2 adversarial AI orchestrator | `CRITICAL_BUG` | `CRIT-06`, `CRIT-11`, `HIGH-07`, `MED-02`, `MED-05`, `LOW-02` |
| `src/use_cases/gate3_risk_engine.py` | Gate 3 sizing, floors & circuit breaker | `CRITICAL_BUG` | `CRIT-03`, `CRIT-04`, `CRIT-07`, `CRIT-08`, `CRIT-12`, `HIGH-01`, `HIGH-10`, `MED-03`, `MED-08` |
| `src/use_cases/portfolio_manager.py` | Pre-Gate-2 shield, execution, MFE/MAE | `CRITICAL_BUG` | `CRIT-01`, `CRIT-02`, `CRIT-08`, `CRIT-09`, `HIGH-04`, `HIGH-06`, `HIGH-12`, `HIGH-13`, `MED-03`, `MED-05`, `MED-08` |
| `src/infrastructure/__init__.py` | Package marker | `PASS` | Minimal docstring |
| `src/infrastructure/db/__init__.py` | Package marker | `PASS` | Minimal docstring |
| `src/infrastructure/db/sqlite_client.py` | Async SQLite WAL connection manager | `NEEDS_HARDENING` | `HIGH-05`, `HIGH-13`, `MED-07` |
| `src/infrastructure/db/repositories.py` | SQLite CRUD & circuit-breaker queries | `CRITICAL_BUG` | `CRIT-06`, `CRIT-09`, `HIGH-06`, `MED-07` |
| `src/infrastructure/llm/__init__.py` | Package marker | `PASS` | Minimal docstring |
| `src/infrastructure/llm/prompts.py` | System prompts, schemas & price masking | `NEEDS_HARDENING` | `HIGH-08` (price leak via Step 2A text, prompt injection, PM win_prob wording) |
| `src/infrastructure/llm/router.py` | xAI Responses & Gemini Decisions HTTP router | `CRITICAL_BUG` | `CRIT-06`, `HIGH-07`, `MED-02` |
| `src/infrastructure/venues/__init__.py` | Package marker | `PASS` | Minimal docstring |
| `src/infrastructure/venues/hyperliquid_client.py` | Hyperliquid Info & Exchange client | `CRITICAL_BUG` | `CRIT-01`, `CRIT-03`, `CRIT-04`, `HIGH-03`, `MED-04`, `MED-05` |
| `src/infrastructure/venues/polymarket_client.py` | Polymarket Gamma & CLOB batch client | `CRITICAL_BUG` | `CRIT-02`, `HIGH-03`, `HIGH-09`, `HIGH-10`, `MED-01`, `MED-04` |
| `src/infrastructure/notifications/__init__.py` | Package marker | `PASS` | Minimal docstring |
| `src/infrastructure/notifications/telegram_bot.py` | Telegram C2 alerts, commands & callbacks | `CRITICAL_BUG` | `CRIT-05`, `CRIT-12`, `HIGH-02`, `HIGH-03`, `MED-05`, `MED-06` |
| `scripts/live_smoke_test.py` | Mainnet read-only + $0 paper smoke test | `NEEDS_HARDENING` | `MED-06` (overwrites prod CSV), fragile `assert` on live volatility |
| `scripts/export_audit_report.py` | SQLite-to-CSV post-mortem audit exporter | `NEEDS_HARDENING` | `HIGH-13`, `MED-06` (CSV formula injection, Cartesian join on `brier_tracking`) |
| `tests/__init__.py` | Package marker | `PASS` | Minimal docstring |
| `tests/conftest.py` | Custom async pytest execution hook | `NEEDS_HARDENING` | `MED-09` (bypasses `pytest-asyncio`) |
| `tests/unit/__init__.py` | Package marker | `PASS` | Minimal docstring |
| `tests/unit/test_dtos.py` | DTO, settings & SQLite repo unit tests | `NEEDS_HARDENING` | `MED-09` (reads live `.env` in `test_settings_defaults`) |
| `tests/unit/test_gate1_math.py` | Gate 1 math & venue parsing unit tests | `NEEDS_HARDENING` | `MED-09` (no `szDecimals=0`, no `NaN`/error tests) |
| `tests/unit/test_gate2_verifier.py` | Gate 2 prompt, Grok & Gemini unit tests | `NEEDS_HARDENING` | `MED-09` (only happy-path 200 mocks) |
| `tests/unit/test_gate3_risk.py` | Gate 3 sizing & circuit breaker tests | `NEEDS_HARDENING` | `MED-09` (asserts invalid 6-decimal HL prices; no 24h recovery test) |
| `tests/integration/__init__.py` | Package marker | `PASS` | Minimal docstring |
| `tests/integration/test_paper_execution.py` | End-to-end funnel, shield & policy tests | `NEEDS_HARDENING` | `MED-09` (claims `SEMI_AUTO` in name but never tests callbacks or PM reconciliation) |
| `data/.gitkeep`, `reports/.gitkeep` | Directory placeholders | `PASS` | Standard gitkeep files |
| `reports/bolt_audit_report.csv`, `*.db` | Local ignored runtime outputs | `NEEDS_HARDENING` | Runtime evidence confirming `CRIT-04` (`64312.514285`) and `HIGH-06` (`slippage=0.0000`) |

---

## 3. Categorized Findings

### CRITICAL / BLOCKER

---

#### [CRIT-01] Hyperliquid Live Execution Lacks Stop-Loss/Take-Profit Trigger Orders, Leverage Config, Close/Cancel Actions, and Fill/Error Verification
- **Severity:** `CRITICAL / BLOCKER`
- **Audit Pillars:** Pillar 4 (Live Trading & Crash Recovery), Pillar 1 (Spec Drift)
- **Location:**
  - `src/infrastructure/venues/hyperliquid_client.py:254-303`
  - `src/use_cases/portfolio_manager.py:223-226, 385-498`
- **Technical Root Cause:**
  1. `HyperliquidClient.place_order()` calls only `exchange.order(..., {"limit": {"tif": "Gtc"}})`. It never calls `exchange.update_leverage(...)` (leaving assets on default cross margin or failing on `onlyIsolated` markets), never passes `account_address=self._settings.hyperliquid_wallet_address` for API/Agent wallet setups, never attaches a `cloid` for idempotency, and never places paired Stop-Loss / Take-Profit trigger orders (`grouping="normalTpsl"` or reduce-only `{"trigger": {"isMarket": True, "triggerPx": ..., "tpsl": "sl"|"tp"}}` per `docs/hyperliquid_api.md:1091`).
  2. `place_order()` blindly returns `{"status": "ok", "mode": "LIVE", "sdk_response": sdk_response}` without inspecting `sdk_response["response"]["data"]["statuses"][0]` for `{"error": ...}`, `{"resting": {"oid": ...}}`, or `{"filled": {"totalSz": ..., "avgPx": ..., "oid": ...}}` (per `docs/hyperliquid_api.md:1098-1160`). `PortfolioManager.execute_approved_order()` discards the return value entirely and records `OrderStatus.OPEN` at `order.entry_price_limit`.
  3. `HyperliquidClient` implements neither `cancel_order()` nor `close_position()` nor `modify_trigger_order()`. When `PortfolioManager.reconcile_open_positions()` hits SL/TP or moves SL to breakeven (lines 427-498), it mutates only local SQLite and never touches Hyperliquid.
- **Financial / Security Impact:**
  - Every live Hyperliquid position opens **unhedged with zero exchange-side stop-loss**, risking total account liquidation on a VPS crash, network blip, or fast wick.
  - Rejected orders are logged as `OPEN` phantom trades; resting unfilled GTC orders can fill hours later as untracked orphaned positions.
  - When local reconciliation closes a trade in SQLite, the real leveraged position stays open on-chain indefinitely.
- **Exact Code-Level Remediation:**
  1. Add `exchange_order_id`, `sl_order_id`, `tp_order_id`, `cloid`, and `filled_units` columns to `trades` and `TradeRecordDTO`.
  2. In `HyperliquidClient`: initialize `Exchange(account, base_url, account_address=self._settings.hyperliquid_wallet_address)` once; call `exchange.update_leverage(leverage=2, name=symbol, is_cross=False)` before entry; submit an IOC aggressive limit (or `bulk_orders` with `grouping="normalTpsl"` and `cloid`) so entry, SL, and TP are bound atomically; parse `statuses` strictly and raise on `"error"`.
  3. Add `cancel_order`, `close_position_market` (reduce-only IOC), `replace_stop_loss_trigger`, and live reconciliation against `fetch_clearinghouse_state()` + `openOrders` + `userFills`:
  ```python
  # Inside HyperliquidClient.place_order (LIVE path):
  await asyncio.to_thread(exchange.update_leverage, 2, order.symbol_or_market_id, False)
  entry_px_fmt = self.format_hl_price(order.entry_price_limit, sz_decimals)
  sl_px_fmt = self.format_hl_price(order.stop_loss_price, sz_decimals)
  tp_px_fmt = self.format_hl_price(order.take_profit_price, sz_decimals)
  order_requests = [
      {
          "coin": order.symbol_or_market_id,
          "is_buy": is_buy,
          "sz": rounded_sz,
          "limit_px": entry_px_fmt,
          "order_type": {"limit": {"tif": "Ioc"}},
          "reduce_only": False,
          "cloid": cloid,
      },
      {
          "coin": order.symbol_or_market_id,
          "is_buy": not is_buy,
          "sz": rounded_sz,
          "limit_px": sl_px_fmt,
          "order_type": {"trigger": {"triggerPx": sl_px_fmt, "isMarket": True, "tpsl": "sl"}},
          "reduce_only": True,
      },
      {
          "coin": order.symbol_or_market_id,
          "is_buy": not is_buy,
          "sz": rounded_sz,
          "limit_px": tp_px_fmt,
          "order_type": {"trigger": {"triggerPx": tp_px_fmt, "isMarket": True, "tpsl": "tp"}},
          "reduce_only": True,
      },
  ]
  sdk_resp = await asyncio.to_thread(exchange.bulk_orders, order_requests, grouping="normalTpsl")
  statuses = sdk_resp.get("response", {}).get("data", {}).get("statuses", [])
  if not statuses or "error" in statuses[0]:
      raise RuntimeError(f"Hyperliquid order rejected: {statuses}")
  # If entry filled partially or SL/TP status contains error, immediately flatten via reduce_only IOC!
  ```

---

#### [CRIT-02] Polymarket Live Execution Missing `signature_type`, `neg_risk` Options, Fill Verification, Exit (`SELL`) Orders, and Market Resolution Handling
- **Severity:** `CRITICAL / BLOCKER`
- **Audit Pillars:** Pillar 4 (Live Trading & Crash Recovery), Pillar 2 (Exchange Rejection)
- **Location:**
  - `src/infrastructure/venues/polymarket_client.py:354-412`
  - `src/use_cases/portfolio_manager.py:225-226, 356-471`
  - `main.py:224-237`
- **Technical Root Cause:**
  1. `ClobClient` is instantiated on line 390 with `funder=self._settings.polymarket_funder_address` but omits `signature_type` (defaulting to `0` EOA instead of `1` Magic/Email or `2` Gnosis Safe proxy wallet) and omits `PartialCreateOrderOptions(tick_size=..., neg_risk=...)` in `create_order()`.
  2. Multi-outcome Polymarket events (`neg_risk: true`) require signing against the `NegRiskCTFExchange` domain; omitting `neg_risk=True` produces an invalid EIP-712 signature rejected by CLOB.
  3. `place_order()` ignores `live_resp` (whether `success` is false, `errorMsg` is set, or the GTC order is merely `live`/unfilled vs `matched`).
  4. `PolymarketClient` has no `sell_position()` / `cancel_order()` / `fetch_market_resolution()` method, so live SL/TP exits never sell shares on CLOB, and resolved markets are never settled or redeemed.
- **Financial / Security Impact:**
  - Live orders fail with `invalid signature` or `insufficient allowance/balance` on Proxy/Safe wallets and NegRisk markets.
  - Unfilled GTC limit bids are recorded as `OPEN` positions; real filled shares are never exited at SL/TP or settled upon binary market resolution, locking capital indefinitely.
- **Exact Code-Level Remediation:**
  1. Add `POLYMARKET_SIGNATURE_TYPE` (`0`, `1`, or `2`) to `Settings`, carry `neg_risk: bool` on `PolymarketCandidateDTO` / `MarketAnomalyDTO` / `ApprovedOrderDTO` (from Gamma `negRisk` or CLOB `/book`), and initialize `ClobClient` once with derived API creds.
  2. Pass `PartialCreateOrderOptions(tick_size=str(tick), neg_risk=order.neg_risk)` to `clob_client.create_order(order_args, options=...)`.
  3. Validate `live_resp.get("success")` and `orderID`; poll order status before recording a filled position; implement `place_sell_order()`, `cancel_order()`, and `fetch_market_status(condition_id_or_market_id)` to detect `closed=True` / winning outcome (`1.0` vs `0.0`) and trigger settlement/redemption alerts.

---

#### [CRIT-03] `szDecimals = 0` Lot-Size Corruption Causes Guaranteed Hyperliquid Rejections
- **Severity:** `CRITICAL / BLOCKER`
- **Audit Pillars:** Pillar 2 (Decimal Precision & Exchange Rejection)
- **Location:**
  - `src/use_cases/gate3_risk_engine.py:250-258`
  - `src/infrastructure/venues/hyperliquid_client.py:244-252`
  - `src/use_cases/gate1_quant_filter.py:287-291`
- **Technical Root Cause:**
  `Gate1QuantFilter.evaluate_hyperliquid_asset()` converts `asset.sz_decimals == 0` into step size `Decimal("1")` (line 290). Downstream, both `Gate3RiskEngine.size_hyperliquid_order()` (line 255) and `HyperliquidClient.quantize_size()` (line 246) execute:
  ```python
  if quantum >= Decimal("1"):
      decimals = int(quantum)
      quantum = Decimal("10") ** (-decimals) if decimals > 0 else Decimal("1")
  ```
  Because `Decimal("1") >= Decimal("1")` evaluates `True`, `decimals` becomes `1`, turning integer lot step `Decimal("1")` into **`Decimal("0.1")`**.
- **Financial / Security Impact:**
  Every Hyperliquid perpetual with `szDecimals = 0` (including high-velocity meme/altcoin breakouts such as `DOGE`, `kPEPE`, `kSHIB`, `kBONK`, `WIF`, `HPOS`, `PENGU`) is sized with a fractional decimal (e.g., `142.3`), causing **100% immediate rejection** by Hyperliquid (`Order has invalid size`).
- **Exact Code-Level Remediation:**
  Separate integer `sz_decimals: Optional[int]` from decimal `tick_size: Decimal` on `MarketAnomalyDTO` and `ApprovedOrderDTO` (never overload a single field with both integer counts and step sizes):
  ```python
  # Explicit, unambiguous step derivation for Hyperliquid:
  quantum = Decimal("1") if sz_decimals == 0 else Decimal("10") ** (-sz_decimals)
  units_rounded = units_q.quantize(quantum, rounding=ROUND_DOWN)
  ```

---

#### [CRIT-04] Missing Hyperliquid 5-Significant-Figure & Tick-Size Price Rounding Causes 100% Order Rejections
- **Severity:** `CRITICAL / BLOCKER`
- **Audit Pillars:** Pillar 2 (Decimal Precision & Exchange Rejection)
- **Location:**
  - `src/use_cases/gate3_risk_engine.py:330-332, 505-514`
  - `src/infrastructure/venues/hyperliquid_client.py:261, 295`
  - Observed live output: `reports/bolt_audit_report.csv:3` (`entry_price=64739.5`, `stop_loss_price=64312.514285`, `take_profit_price=66020.457142`)
- **Technical Root Cause:**
  `Gate3RiskEngine` leaves `entry_price_limit` unrounded and quantizes `stop_loss_price`, `take_profit_price`, and trailing breakeven stops unconditionally to `Decimal("0.000001")` (6 decimal places). `HyperliquidClient.place_order()` forwards `float(order.entry_price_limit)` verbatim. Hyperliquid enforces strict price formatting rules on perpetuals:
  1. At most **5 significant figures** (except integer prices, which are always valid).
  2. At most **`6 - szDecimals`** decimal places (e.g., for BTC with `szDecimals=5`, at most `1` decimal place, and since `64739.5` has 6 significant figures, only integer ticks like `64740` are valid).
- **Financial / Security Impact:**
  Nearly every live Hyperliquid limit, stop-loss, and take-profit order is rejected by the exchange with `Price must be divisible by tick size` / `Invalid price`.
- **Exact Code-Level Remediation:**
  Implement a dedicated Hyperliquid price formatter used by both Gate 3 and `HyperliquidClient`:
  ```python
  from decimal import Decimal, ROUND_HALF_UP

  def round_hyperliquid_price(price: Decimal, sz_decimals: int, is_spot: bool = False) -> Decimal:
      if price <= Decimal("0"):
          raise ValueError("Price must be positive")
      max_decimals = max(0, (8 if is_spot else 6) - sz_decimals)
      # Integer prices are always allowed regardless of significant digits
      if price == price.to_integral_value():
          return price.quantize(Decimal("1"))
      # Enforce at most 5 significant figures
      sig_str = f"{price:.5g}"
      sig_dec = Decimal(sig_str)
      # Enforce at most max_decimals decimal places
      step = Decimal("1") if max_decimals == 0 else Decimal("10") ** (-max_decimals)
      return sig_dec.quantize(step, rounding=ROUND_HALF_UP).normalize()
  ```

---

#### [CRIT-05] Zero Telegram C2 Authorization Validation + Unwired Inbound Update Loop
- **Severity:** `CRITICAL / BLOCKER`
- **Audit Pillars:** Pillar 5 (Cybersecurity & Telegram C2 Attack Surface), Pillar 4 (Operational Readiness)
- **Location:**
  - `src/infrastructure/notifications/telegram_bot.py:139-266`
  - `main.py:107-114, 239-272`
- **Technical Root Cause:**
  1. `TelegramBotC2.handle_command()` (line 139) and `handle_callback_query()` (line 236) do not accept `chat_id` or `from_user_id` and perform **zero authorization checks** against `settings.telegram_chat_id` or an authorized `TELEGRAM_USER_ID`.
  2. `TelegramBotC2` implements no `getUpdates` polling loop or webhook handler, and `BoltEngineOrchestrator.run_forever()` (line 270) only gathers `_hl_loop`, `_pm_loop`, and `_reconcile_loop`. Neither `/status`, `/pnl`, `/export`, `/halt` nor `[Approve Trade]` / `[Reject Trade]` callbacks ever receive Telegram updates in production.
- **Financial / Security Impact:**
  - **Availability/Operations:** `SEMI_AUTO` mode is completely unusable (proposals sit unapproved forever) and emergency `/halt` cannot be triggered from Telegram.
  - **Security (C2 Takeover):** Once wired without strict sender validation, any Telegram user who messages the bot can execute `/halt` (DoS + cancelling all trades), exfiltrate equity/PnL via `/status` and `/pnl`, or trigger unauthorized live trades via `APPROVE:<order_id>`.
- **Exact Code-Level Remediation:**
  Add `TELEGRAM_ALLOWED_USER_ID` to `Settings`, enforce strict authorization at the entry of every handler, and run an authenticated `getUpdates` polling task inside `run_forever()`:
  ```python
  def _is_authorized(self, chat_id: int | str | None, user_id: int | str | None) -> bool:
      expected_chat = self._settings.telegram_chat_id.strip()
      if not expected_chat or chat_id is None or str(chat_id) != expected_chat:
          return False
      expected_user = self._settings.telegram_allowed_user_id.strip()
      if expected_user and (user_id is None or str(user_id) != expected_user):
          return False
      return True

  async def handle_update(self, update: Dict[str, Any]) -> None:
      if "message" in update:
          msg = update["message"]
          chat_id = msg.get("chat", {}).get("id")
          user_id = msg.get("from", {}).get("id")
          if not self._is_authorized(chat_id, user_id):
              logger.warning("[VETO] Rejected unauthorized Telegram command from chat=%s user=%s", chat_id, user_id)
              return
          text = str(msg.get("text") or "").strip()
          if text.startswith("/"):
              await self.handle_command(text, chat_id=chat_id, user_id=user_id)
      elif "callback_query" in update:
          cb = update["callback_query"]
          chat_id = cb.get("message", {}).get("chat", {}).get("id")
          user_id = cb.get("from", {}).get("id")
          if not self._is_authorized(chat_id, user_id):
              logger.warning("[VETO] Rejected unauthorized Telegram callback from chat=%s user=%s", chat_id, user_id)
              return
          await self.answer_callback_query(cb["id"])
          await self.handle_callback_query(str(cb.get("data") or ""), chat_id=chat_id, user_id=user_id)
  ```

---

#### [CRIT-06] Pre-Gate-2 Cost Shield Bypass on Failed/Timed-Out Gate 2 Calls Creates Unbounded AI Spend Loop
- **Severity:** `CRITICAL / BLOCKER`
- **Audit Pillars:** Pillar 3 (Gate 2 AI Pipeline & Cost Shield)
- **Location:**
  - `src/use_cases/gate2_ai_verifier.py:296-402`
  - `src/infrastructure/db/repositories.py:386-409, 514-550`
  - `src/infrastructure/llm/router.py:47, 91-127`
- **Technical Root Cause:**
  1. `verify_anomaly()` inserts the anomaly into `anomalies` (line 297), then calls Step 2A (`grok-4.7`) and Step 2B (`gemini-decision-1` or `grok-4.7`), and inserts into `ai_verifications` only at line 396 if BOTH calls succeed and parse cleanly.
  2. Both Layer 2 Cooldown (`has_recent_gate2_evaluation`, `repositories.py:398-404`) and Layer 4 Daily AI Cap (`count_rolling_24h_ai_calls`, `repositories.py:528-530`) query `INNER JOIN ai_verifications`.
  3. Consequently, if Step 2A succeeds (billed by xAI) and Step 2B fails (HTTP 404/500/429/timeout or Pydantic `ValidationError`), **zero rows are recorded in `ai_verifications`**.
  4. Compounding this, `router.py:47` sets a 45s timeout and retries 3 times (`_max_retries=3`). If `grok-4.7` live search + reasoning takes >45s, the client times out after xAI has already billed tokens and retries twice more (3x spend per scan). Five minutes later, the exact same symbol passes Layer 2 and Layer 4 again and repeats the loop indefinitely.
- **Financial / Security Impact:**
  A single misconfigured `GEMINI_API_KEY`, temporary Google `/v1beta/decisions` outage, or malformed JSON response causes **unbounded paid xAI `grok-4.7` calls every 5 minutes** (up to 72+ paid calls/hour), completely defeating the 12/24h budget cap.
- **Exact Code-Level Remediation:**
  1. Persist an immutable `ai_call_ledger` table (or insert a `PENDING`/`FAILED_VETO` row into `ai_verifications` **before** dispatching any paid HTTP request, and update it on completion/error).
  2. Count all non-fallback **attempts** (not just successful responses) against `MAX_DAILY_AI_CALLS` and `ANOMALY_COOLDOWN_MINUTES`.
  3. Wrap Step 2A and Step 2B in `try/except`, recording a hard `red_team_veto=True` audit record on failure, and increase read timeout for `grok-4.7` reasoning/search to `90.0s` while disabling retries on read timeouts (`httpx.ReadTimeout`) after request transmission to avoid duplicate billing.

---

#### [CRIT-07] Permanent 3-Consecutive-Loss Circuit Breaker Deadlock & Volatile In-Memory Lockout State
- **Severity:** `CRITICAL / BLOCKER`
- **Audit Pillars:** Pillar 2 (Gate 3 Risk Engine), Pillar 4 (Crash Recovery)
- **Location:**
  - `src/use_cases/gate3_risk_engine.py:69-70, 106-117, 139-148, 169-184`
- **Technical Root Cause:**
  1. **Permanent Deadlock:** When 3 consecutive closed trades have `realized_pnl_usd < 0`, line 170 sets `_circuit_breaker_until_utc = ref_now + 24h`. When those 24 hours expire, line 108 becomes `False`, so execution falls through to line 139 (`get_recent_closed_trades(limit=3)`). Because no trades were allowed during the lockout, the 3 most recent closed trades in SQLite are **still the exact same 3 losses**. Line 169 triggers again and locks the bot for another 24 hours **in an infinite loop forever**.
  2. **Volatile In-Memory State:** `_circuit_breaker_until_utc` and `_circuit_breaker_reason` are instance attributes never stored in SQLite. Any container restart wipes out manual `/halt` lockouts and active 24h cooldown timestamps.
- **Financial / Security Impact:**
  - After any 3-loss streak, the bot permanently bricks itself until an operator manually edits SQLite.
  - Conversely, after a manual `/halt` or drawdown trip, a container crash/restart immediately re-enables live trading within seconds instead of honoring the 24h lockout.
- **Exact Code-Level Remediation:**
  1. Add a singleton SQLite table `risk_state (id INTEGER PRIMARY KEY CHECK (id = 1), circuit_breaker_until_utc TEXT, circuit_breaker_reason TEXT, last_loss_streak_closed_at_utc TEXT, daily_equity_anchor_usd TEXT, daily_equity_anchor_date_utc TEXT)`.
  2. Only evaluate Rule 1 (3 consecutive losses) on closed trades whose `closed_at_utc > COALESCE(last_loss_streak_closed_at_utc, '')` AND `closed_at_utc >= ref_now - 24h`, recording the triggering trade's `closed_at_utc` once locked so the same 3 historical losses cannot re-trigger after the 24h lockout expires.

---

#### [CRIT-08] Polymarket Open Positions Never Priced/Reconciled in `main.py`, Plus `BUY_NO` Token Fallback & Price Inversion Bugs
- **Severity:** `CRITICAL / BLOCKER`
- **Audit Pillars:** Pillar 2 (Quant Math), Pillar 4 (State Reconciliation)
- **Location:**
  - `main.py:224-237`
  - `src/use_cases/gate3_risk_engine.py:382-386`
  - `src/use_cases/portfolio_manager.py:303-406`
  - `src/domain/dtos.py:149-172`
  - `src/infrastructure/db/sqlite_client.py:61-84`
- **Technical Root Cause:**
  1. `BoltEngineOrchestrator.reconcile_positions_once()` (`main.py:230-237`) fetches `live_prices` **only** for `VenueType.HYPERLIQUID`. Polymarket open trades receive no price entry in `live_prices`, so `portfolio_manager.py:375` skips them permanently.
  2. `TradeRecordDTO` and SQLite `trades` do not store `target_token_id` (the traded YES or NO token ID). Even if `live_prices` is populated with `market_id -> midpoint_yes`, a `BUY_NO` trade has `entry_price = 1 - p_yes` (`p_no`) while `PortfolioManager.reconcile_open_positions()` compares `live_prices[symbol_or_market_id]` directly against `entry_price`, `stop_loss_price`, and `take_profit_price`. Feeding `p_yes` to a `BUY_NO` trade immediately produces inverted PnL and bogus SL/TP fills.
  3. In `Gate3RiskEngine.size_polymarket_order()` (lines 382-386), if `anomaly.no_token_id` is `None` (which happens whenever an anomaly is reloaded from SQLite because `anomalies` omits `no_token_id`), `BUY_NO` silently falls back to `anomaly.target_token_id` (**the YES token**).
- **Financial / Security Impact:**
  - In `PAPER` mode, every Polymarket trade stays `OPEN` forever, locking margin and occupying one of the 3 max position slots permanently.
  - In live mode, `BUY_NO` without `no_token_id` buys the **opposite outcome (YES token)**, causing direct opposite-direction financial loss.
- **Exact Code-Level Remediation:**
  1. Add `no_token_id TEXT` to `anomalies` and `target_token_id TEXT` to `trades` / `TradeRecordDTO`.
  2. Reject `BUY_NO` in `Gate3RiskEngine.size_polymarket_order()` if `anomaly.no_token_id` is empty/None (never fall back to `target_token_id`).
  3. In `main.py:reconcile_positions_once()`, collect `target_token_id` for all open `POLYMARKET` trades, batch-fetch `await self.pm_client.fetch_midpoints_batch(pm_token_ids)` (and check Gamma resolution status), and key Polymarket live prices by `(trade.order_id or trade.target_token_id)` rather than ambiguous `market_id`.

---

#### [CRIT-09] Concurrent Scan Loop Race Conditions on Pre-Gate-2 Shield, Gate 3 Slot Caps, and SQLite Account Ledger Lost Updates
- **Severity:** `CRITICAL / BLOCKER`
- **Audit Pillars:** Pillar 3 (Cost Shield Race Conditions), Pillar 4 (State Integrity)
- **Location:**
  - `main.py:243-270`
  - `src/infrastructure/db/repositories.py:76-189`
  - `src/use_cases/portfolio_manager.py:68-169, 238-283`
- **Technical Root Cause:**
  1. `main.py:270` runs `_hl_loop()`, `_pm_loop()`, and `_reconcile_loop()` concurrently in `asyncio.gather()` with **no mutual exclusion lock** around the funnel or ledger mutations.
  2. `_hl_loop()` and `_pm_loop()` can enter `filter_anomalies_pre_gate2()` simultaneously (e.g., at `t=0` on startup and every 10 minutes thereafter!). Both read `calls_last_24h` and `len(open_trades)` before either writes, bypassing `MAX_DAILY_AI_CALLS=12`, `MAX_GATE2_CALLS_PER_SCAN=2`, and `MAX_CONCURRENT_OPEN_POSITIONS=3`.
  3. **SQLite Lost Update (TOCTOU):** Both `AccountLedgerRepository.lock_margin_and_deduct_entry_fee()` (`repositories.py:83-117`) and `release_margin_and_settle_pnl()` (`repositories.py:137-180`) call `current = await self.get_ledger()` (acquiring and releasing `self._client._lock`), compute new balances in Python, and then open a **second** `async with self._client.session()` to `UPDATE account_ledger`. If `_reconcile_loop` settles a trade while `_hl_loop` opens a trade in between those two lock acquisitions, the second writer **silently overwrites** the first writer's equity, locked margin, and realized PnL.
- **Financial / Security Impact:**
  - Exceeds daily AI budget cap and max open positions cap (over-leveraging account).
  - Permanently corrupts `account_ledger` equity and available margin on concurrent open/close events.
- **Exact Code-Level Remediation:**
  1. Add an `asyncio.Lock` (`self._funnel_lock`) in `BoltEngineOrchestrator` serializing `process_anomalies_batch` and order execution across `_hl_loop`, `_pm_loop`, and Telegram approvals.
  2. Perform the `SELECT` and `UPDATE` inside a **single** `async with self._client.session()` transaction (`BEGIN IMMEDIATE`) in `AccountLedgerRepository`:
  ```python
  async with self._client.session() as conn:
      await conn.execute("BEGIN IMMEDIATE")
      try:
          cursor = await conn.execute("SELECT * FROM account_ledger WHERE id = 1")
          row = await cursor.fetchone()
          await cursor.close()
          # compute new_equity, new_locked, new_available, new_fees ...
          await conn.execute("UPDATE account_ledger SET ... WHERE id = 1", (...))
          await conn.commit()
      except Exception:
          await conn.rollback()
          raise
  ```

---

#### [CRIT-10] Docker Image Omits Live Venue SDKs (`[venues]`) & Host Bind-Mount Causes Immediate Non-Root Write Failure on Linux VPS
- **Severity:** `CRITICAL / BLOCKER`
- **Audit Pillars:** Pillar 5 (Docker Permissions), Pillar 6 (Infrastructure & Deployment)
- **Location:**
  - `Dockerfile:23-24, 37-52`
  - `docker-compose.yml:7-9`
  - `pyproject.toml:21-26`
- **Technical Root Cause:**
  1. `Dockerfile:24` runs `pip install .`, which installs only base dependencies from `pyproject.toml:11-19`. The live execution SDKs (`hyperliquid-python-sdk`, `py-clob-client`, `aiogram`) are declared under `[project.optional-dependencies] venues` (`pyproject.toml:21-26`) and are **never installed in the Docker image**.
  2. `Dockerfile:37-38` creates system user `boltuser` without specifying a UID/GID (`groupadd -r boltuser && useradd -r ...`, typically UID `999` on Debian). `docker-compose.yml:7-9` bind-mounts `./data:/app/data` and `./reports:/app/reports` from the Ubuntu host (typically owned by UID `1000:1000` or `0:0` with mode `0755`). At runtime, bind mounts override the image's `chown boltuser:boltuser /app/data`, leaving `boltuser` unable to create or write `data/bolt.db`, `data/bolt.db-wal`, `data/bolt.db-shm`, or CSV reports.
- **Financial / Security Impact:**
  - Container crash-loops immediately on Ubuntu 24.04 VPS with `sqlite3.OperationalError: unable to open database file` or `PermissionError`.
  - Switching to `SEMI_AUTO` or `FULL_AUTO` crashes immediately with `ModuleNotFoundError: No module named 'hyperliquid'` / `'py_clob_client'`.
- **Exact Code-Level Remediation:**
  1. In `Dockerfile`, install `pip install ".[venues]"` (preferably from a pinned lockfile), accept build args `ARG APP_UID=1000` and `ARG APP_GID=1000`, and create `boltuser` with `-u ${APP_UID} -g ${APP_GID}` (or use Docker named volumes for `data` / document `chown 1000:1000 ./data ./reports`):
  ```dockerfile
  ARG APP_UID=1000
  ARG APP_GID=1000
  RUN pip install --upgrade pip setuptools wheel && \
      pip install ".[venues]"
  ...
  RUN groupadd -g ${APP_GID} -r boltuser && \
      useradd -u ${APP_UID} -r -g boltuser -d /app -s /sbin/nologin boltuser && \
      mkdir -p /app/data /app/reports
  ```
  2. On the VPS before `docker compose up -d`, ensure `mkdir -p data reports && chown -R 1000:1000 data reports`.

---

#### [CRIT-11] Synthetic Fabricated Catalyst Bypass When `GEMINI_API_KEY` Is Set Without `XAI_API_KEY`
- **Severity:** `CRITICAL / BLOCKER`
- **Audit Pillars:** Pillar 3 (Gate 2 AI Pipeline), Pillar 1 (Spec Drift)
- **Location:**
  - `src/use_cases/gate2_ai_verifier.py:343-359`
- **Technical Root Cause:**
  When `GEMINI_API_KEY` is configured and `XAI_API_KEY` is empty (in ANY mode, including `SEMI_AUTO` and `FULL_AUTO`), `is_fallback_quant_only_mode()` returns `False`, line 343 evaluates `False`, and the `else` branch fabricates a fake `CatalystExtractionDTO` with `catalyst_found=True`, `age_in_minutes=15`, `verifiable_source_urls=["https://bolt.local/gate1-microstructure"]`, and `is_recycled_or_old_news=False`. This fabricated catalyst is then fed directly into `gemini-decision-1` as if Step 2A had verified breaking news.
- **Financial / Security Impact:**
  Completely bypasses live news/social verification and fools Step 2B freshness checks (`age_in_minutes=15`, fake URL), allowing real-money trades on unverified pump-and-dumps, hacks, or delisting spikes when `XAI_API_KEY` is missing or accidentally blanked.
- **Exact Code-Level Remediation:**
  Remove the synthetic catalyst fabrication branch entirely. Step 2A (`XAI_API_KEY`) is mandatory for live Gate 2 verification:
  ```python
  if not self._is_key_active(xai_key):
      raise RuntimeError(
          "[ERROR] XAI_API_KEY is required for Step 2A live catalyst extraction "
          "outside PAPER FALLBACK_QUANT_ONLY mode"
      )
  catalyst = await self._router.extract_catalyst_step2a(anomaly)
  ```

---

#### [CRIT-12] Circuit Breaker Rule 2 & `/halt` Neither Cancel Live Exchange Orders Nor Release Locked Margin, and Never Receive Unrealized PnL
- **Severity:** `CRITICAL / BLOCKER`
- **Audit Pillars:** Pillar 2 (Gate 3 Risk Engine), Pillar 4 (Live Trading & Crash Recovery)
- **Location:**
  - `src/use_cases/gate3_risk_engine.py:92-194, 557-561`
  - `src/infrastructure/notifications/telegram_bot.py:213-228`
  - `src/use_cases/portfolio_manager.py:91`
  - `main.py:168-172`
- **Technical Root Cause:**
  1. Neither `main.py`, `PortfolioManager.filter_anomalies_pre_gate2()` (line 91), `PortfolioManager.reconcile_open_positions()`, nor `Gate3RiskEngine.evaluate_and_size()` (line 557) ever computes or passes `unrealized_pnl_usd` into `check_circuit_breaker()` — it always defaults to `Decimal("0.0")`. Rule 2 (`rolling 24h realized + unrealized PnL <= -5.0%`) is blind to open drawdown.
  2. When Rule 2 (`gate3_risk_engine.py:151`) or `/halt` (`telegram_bot.py:218`) fires, both call `trade_repo.cancel_all_open_trades()`, which only sets `status='CANCELLED'` in SQLite. It never cancels resting exchange orders or flattens live positions on Hyperliquid/Polymarket, and never releases `locked_margin_usd` in `account_ledger`.
- **Financial / Security Impact:**
  - Open positions can draw down `-30%` to `-100%` without ever tripping the `-5%` Daily Drawdown Circuit Breaker.
  - Triggering `/halt` during a live crash marks trades `CANCELLED` in SQLite while leaving real-money positions exposed on-exchange, and permanently freezes `locked_margin_usd` in the paper ledger.
- **Exact Code-Level Remediation:**
  1. Compute live `unrealized_pnl_usd = await self.portfolio.calculate_unrealized_pnl(live_prices)` during `reconcile_positions_once()` (every 60s) and invoke `await self.gate3.check_circuit_breaker(current_equity_usd=ledger.equity_usd, unrealized_pnl_usd=unrealized_pnl)`.
  2. Replace `cancel_all_open_trades()` with an orchestrated `PortfolioManager.emergency_halt_and_flatten(reason)`: in `SEMI_AUTO`/`FULL_AUTO`, cancel all resting venue orders and close/flatten open exposure (or explicitly preserve `OPEN` status until exchange confirms flat); in `PAPER` mode, mark-to-market close open trades at current live prices and call `release_margin_and_settle_pnl()` so `locked_margin_usd` returns to `$0.00`.

---

### HIGH

---

#### [HIGH-01] Missing Duplicate / Conflicting-Side Position Guard Breaks Hyperliquid One-Way Mode
- **Severity:** `HIGH`
- **Audit Pillars:** Pillar 2 (Gate 3 Risk Engine), Pillar 4 (Live Trading State)
- **Location:**
  - `src/use_cases/gate3_risk_engine.py:546-555`
  - `src/use_cases/portfolio_manager.py:112-139`
- **Technical Root Cause:**
  Gate 3 checks `len(open_trades) >= max_concurrent_open_positions` (3) but never checks whether an `OPEN` trade already exists for `(anomaly.venue, anomaly.symbol_or_market_id)`. Once the 180-minute cooldown expires while a position is still open, BOLT can open a second (or opposite-direction SHORT vs LONG) position on the same symbol.
- **Financial / Security Impact:**
  Hyperliquid perpetuals operate in one-way netting mode (`"type": "oneWay"`, `docs/hyperliquid_api.md:378`). Opening a second or opposite-side trade on the same coin merges or nets out the position on-exchange while BOLT SQLite tracks two separate positions with conflicting SL/TP prices and margin locks.
- **Exact Code-Level Remediation:**
  In both Pre-Gate-2 Layer 1 (`portfolio_manager.py`) and Gate 3 (`gate3_risk_engine.py`), block any candidate whose `(venue, symbol_or_market_id)` already has an `OPEN` trade (or pending `SEMI_AUTO` order):
  ```python
  open_symbols = {(t.venue, t.symbol_or_market_id) for t in open_trades}
  if (anomaly.venue, anomaly.symbol_or_market_id) in open_symbols:
      logger.info("[VETO] Skipping %s: open position already exists on %s", anomaly.symbol_or_market_id, anomaly.venue.value)
      return None
  ```

---

#### [HIGH-02] `SEMI_AUTO` Pending Orders Lack Persistence, Expiration TTL, and Pre-Execution Re-Validation
- **Severity:** `HIGH`
- **Audit Pillars:** Pillar 4 (Crash Recovery), Pillar 2 (Risk Guardrails)
- **Location:**
  - `src/infrastructure/notifications/telegram_bot.py:56-58, 128-137, 236-256`
  - `main.py:98-105`
- **Technical Root Cause:**
  1. `self._pending_orders` is stored solely in RAM and lost on container restart.
  2. There is no TTL (e.g., 5-minute expiry). Clicking `[Approve Trade]` hours after an alert executes the stale order at outdated limit/SL/TP prices.
  3. `_approve_callback` (`main.py:98-105`) jumps straight to `portfolio.execute_approved_order()`, bypassing Circuit Breaker, `MAX_CONCURRENT_OPEN_POSITIONS`, `available_margin_usd`, duplicate-symbol checks, and live price slippage checks.
- **Financial / Security Impact:**
  Approving queued proposals in `SEMI_AUTO` mode can breach the 3-position limit, spend unavailable margin, trade during an active circuit breaker, or enter after a 10% adverse price move.
- **Exact Code-Level Remediation:**
  Persist pending proposals in a `pending_approvals` SQLite table with `expires_at_utc = created_at + 5 min`. Inside `_approve_callback`, reject expired orders, re-check Circuit Breaker + open slots + available margin + live price drift (`|live_px - entry_px| / entry_px <= 0.015`), and only then execute.

---

#### [HIGH-03] Plaintext Secrets in `Settings`, `TELEGRAM_BOT_TOKEN` Leakage in `httpx` Exception Logs, and Silent Live-to-Paper Fallback
- **Severity:** `HIGH`
- **Audit Pillars:** Pillar 5 (Cybersecurity & Private Key Hygiene)
- **Location:**
  - `src/config/settings.py:51-110`
  - `src/infrastructure/notifications/telegram_bot.py:64-65, 123-126`
  - `src/infrastructure/venues/hyperliquid_client.py:263-266`
  - `src/infrastructure/venues/polymarket_client.py:364-367`
- **Technical Root Cause:**
  1. `hyperliquid_private_key`, `polymarket_private_key`, `xai_api_key`, `gemini_api_key`, and `telegram_bot_token` are typed as plain `str` instead of `pydantic.SecretStr`. Any `repr(settings)`, `model_dump()`, or verbose exception traceback exposes raw L1/Polygon private keys.
  2. `TelegramBotC2.send_message()` passes `https://api.telegram.org/bot{token}/sendMessage` to `httpx.AsyncClient.post()` without catching/sanitizing `httpx.HTTPError`. `httpx` exception messages include the full request URL, printing `TELEGRAM_BOT_TOKEN` directly into Docker JSON logs (`main.py:249`). Also, an unhandled Telegram network failure right after `execute_approved_order()` (`main.py:187`) aborts the scan batch.
  3. In `HyperliquidClient.place_order()` (line 265) and `PolymarketClient.place_order()` (line 366), `or not self._settings.<venue>_private_key` silently downgrades `FULL_AUTO`/`SEMI_AUTO` to `"mode": "PAPER"` instead of failing fast at startup.
- **Financial / Security Impact:**
  Compromised logs expose `TELEGRAM_BOT_TOKEN` (enabling C2 hijacking) or private keys (enabling direct wallet theft). Silent fallback hides misconfigured live keys.
- **Exact Code-Level Remediation:**
  1. Type all 5 secrets as `pydantic.SecretStr` and access via `.get_secret_value()` only at the signing/header boundary.
  2. Add a Pydantic `@model_validator(mode="after")` on `Settings` that raises `ValueError` at startup if `execution_mode in (SEMI_AUTO, FULL_AUTO)` and required wallet keys/non-zero addresses or `TELEGRAM_BOT_TOKEN`/`TELEGRAM_CHAT_ID` are missing.
  3. Wrap `TelegramBotC2.send_message()` in `try/except httpx.HTTPError` and scrub `bot<token>` from any logged error message (and configure a `logging.Filter` redacting `bot[0-9]+:[A-Za-z0-9_-]+` and `0x[0-9a-fA-F]{64}`).

---

#### [HIGH-04] Layer 3 Priority Score Scaling Defect Causes Polymarket to Starve Hyperliquid Out of Top-2 Slots
- **Severity:** `HIGH`
- **Audit Pillars:** Pillar 2 (Quant Math), Pillar 3 (Cost Shield)
- **Location:**
  - `src/use_cases/portfolio_manager.py:57-66`
  - `src/use_cases/gate1_quant_filter.py:353`
  - `main.py:216-222`
- **Technical Root Cause:**
  `PortfolioManager.compute_candidate_priority_score()` computes `rvol_ratio * abs(oi_delta_1h_pct or 1.0)`.
  - For Hyperliquid, `oi_delta_1h_pct` is stored as a decimal fraction (e.g., `+10%` = `0.10`), so an exceptional HL anomaly with `RVOL = 6.0x` and `OI = +15%` scores `6.0 * 0.15 = 0.90`.
  - For Polymarket, `Gate1QuantFilter.evaluate_polymarket_market()` hardcodes `rvol_ratio = 2.5` and `oi_delta_1h_pct = None`, causing `oi_factor` to default to `1.0`, so **every Polymarket market scores `2.50`**!
- **Financial / Security Impact:**
  Whenever Hyperliquid and Polymarket candidates are batched together (e.g., `run_single_scan_cycle`), Polymarket markets unconditionally outrank almost all Hyperliquid anomalies (`2.50` vs `0.125–1.50`), starving the primary 70%-allocated venue of Gate 2 budget. Even across separate loops, every Polymarket candidate has an identical tied score (`2.50`), making Top-2 selection arbitrary (insertion order) rather than liquidity/spread/horizon ranked.
- **Exact Code-Level Remediation:**
  Normalize priority scoring per venue (and apply `MAX_GATE2_CALLS_PER_SCAN` with venue-aware scoring):
  - For Hyperliquid: multiply `oi_delta_1h_pct` by `100.0` (`rvol_ratio * (abs(oi_delta_1h_pct) * 100.0)`), or use `rvol_ratio * (1.0 + abs(oi_delta_1h_pct) * 10.0)`.
  - For Polymarket: score by orderbook quality and urgency, e.g. `(Decimal("0.04") - spread) * log10(volume_usd) / sqrt(hours_to_resolution)`, rather than a flat constant `2.50`.

---

#### [HIGH-05] Missing `SIGTERM` Graceful Shutdown, Double `initialize()` / `shutdown()`, and Uncheckpointed SQLite WAL
- **Severity:** `HIGH`
- **Audit Pillars:** Pillar 6 (Infrastructure & VPS Stability), Pillar 4 (Crash Recovery)
- **Location:**
  - `main.py:239-285`
  - `src/infrastructure/db/sqlite_client.py:109-125, 165-169`
  - `docker-compose.yml:1-15`
- **Technical Root Cause:**
  1. `async_main()` calls `await orchestrator.initialize()` (line 277) and then `await orchestrator.run_forever()` (line 283), which calls `await self.initialize()` a second time (line 240) and `await self.shutdown()` in its `finally` block (line 272), after which `async_main()` calls `await orchestrator.shutdown()` a second time (line 285).
  2. `stop_event = asyncio.Event()` (line 241) is never set anywhere; no `loop.add_signal_handler(signal.SIGTERM, ...)` or `SIGINT` handler is registered. On `docker stop` / `docker compose down`, Python does not trap `SIGTERM` cleanly, sleeping up to 300-600s until Docker sends `SIGKILL` after 10s.
  3. `SQLiteClient.close()` does not execute `PRAGMA wal_checkpoint(TRUNCATE);` before closing.
- **Financial / Security Impact:**
  Container restarts or VPS redeployments abruptly kill in-flight order submissions, database writes, or AI calls, risking orphaned live orders and uncheckpointed WAL files.
- **Exact Code-Level Remediation:**
  1. Remove duplicate `initialize()`/`shutdown()` from `run_forever()` (keep lifecycle ownership solely in `async_main()`).
  2. Register `SIGTERM` and `SIGINT` handlers that set `stop_event`, replace raw `await asyncio.sleep(interval)` with `asyncio.wait_for(stop_event.wait(), timeout=interval)`, and cancel/await tasks cleanly before `shutdown()`.
  3. In `SQLiteClient.close()`, run `await self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")` prior to `close()`.
  4. Add `init: true` and `stop_grace_period: 30s` to `docker-compose.yml`.

---

#### [HIGH-06] `account_ledger` 2-Decimal Incremental Rounding Obliterates Fees Under `$0.005`, Causes Equity Drift, and Underflows BTC Slippage to `$0.0000`
- **Severity:** `HIGH`
- **Audit Pillars:** Pillar 2 (Decimal Precision & Paper Accounting)
- **Location:**
  - `src/infrastructure/db/repositories.py:85-96, 142-157`
  - `src/use_cases/portfolio_manager.py:189-203, 394-420`
  - Observed live output: `reports/bolt_audit_report.csv:3` (`slippage_est_usd=0.0000`)
- **Technical Root Cause:**
  1. `AccountLedgerRepository` quantizes `equity_usd`, `realized_pnl_cumulative_usd`, and `total_fees_paid_usd` to `Decimal("0.01")` on every incremental add/subtract. On a `$100` account, every Hyperliquid trade between `$10.00` and `$14.28` notional incurs an entry fee of `$0.0035–$0.00499` (`3.5 bps`). Adding `$0.0035` to `$0.00` and rounding to `0.01` yields **`$0.00`** on both entry and exit!
  2. At open, `equity_usd` deducts `round(entry_fee, 2)` (e.g., `$0.00` or `$0.02`), while at close `release_margin_and_settle_pnl` adds back raw `entry_fee_already_deducted_usd` (`$0.0035` or `$0.0245`) and rounds again — causing cumulative rounding drift where `equity_usd != initial_equity + realized_pnl_cumulative_usd`.
  3. `compute_half_spread_slippage_usd()` (`portfolio_manager.py:198`) quantizes `0.5 * spread * units` to `Decimal("0.0001")`, which underflows to `$0.0000` on BTC (`0.5 * 0.01 * 0.00108 = 0.0000054 -> 0.0000`), and only deducts entry half-spread (ignoring exit half-spread).
  4. `reconcile_open_positions()` (`portfolio_manager.py:394-406`) fills gap-through stop-losses optimistically at `exit_px = trade.stop_loss_price` instead of `current_px` (worse-than-SL market fill).
- **Financial / Security Impact:**
  7-day `PAPER` forward-test Sharpe/PnL metrics systematically overstate profitability by erasing taker fees on `$10–$14` trades, zeroing out BTC slippage, omitting exit slippage, and ignoring stop-loss gap risk.
- **Exact Code-Level Remediation:**
  1. Store all `account_ledger` USD fields at **`Decimal("0.000001")` (6-decimal USDC precision)** internally and format to 2 decimals only for Telegram display.
  2. Compute round-trip slippage (both entry and exit half-spread, with a realistic minimum basis-point floor e.g. `max(spread * units, notional * Decimal("0.0002"))`) at 6-decimal precision.
  3. On `CLOSED_SL`, set `exit_px = current_px` (for LONG when `current_px < stop_loss_price`; for SHORT when `current_px > stop_loss_price`) so gap slippage is faithfully reflected in Paper Trading.

---

#### [HIGH-07] `score_gemini_decision` Omits `verifiable_source_urls` Verification & `NaN` Clamping Trap in `parse_gemini_decision_response`
- **Severity:** `HIGH`
- **Audit Pillars:** Pillar 3 (Gate 2 Schema Parsing), Pillar 1 (Spec Drift)
- **Location:**
  - `src/use_cases/gate2_ai_verifier.py:115-120`
  - `src/infrastructure/llm/router.py:199-270`
- **Technical Root Cause:**
  1. `docs/gemini_decision_api.md:91` mandates `len(verifiable_source_urls) > 0` for `source_timestamps_verified`. `Gate2AIVerifier.score_gemini_decision()` (lines 115-120) omits this check (even though `enforce_adversarial_scoring_rules()` on line 216 includes it).
  2. In `XAIResponsesRouter._extract_numeric_answer()` (lines 207, 219):
     - Python `bool` is a subclass of `int`, so `isinstance(True, (int, float))` evaluates `True`, silently converting booleans to `1.0`/`0.0`.
     - Numeric strings (e.g., `"0.84"`) fail `isinstance(val, (int, float))` and silently fall back to hardcoded defaults without warning.
     - `math.isfinite()` is never checked. In `max(0.0, min(1.0, p_val))` (`router.py:265-268`), `min(1.0, float("nan"))` evaluates `nan < 1.0` -> `False` -> returns **`1.0`**, so a `NaN` in `win_probability` or `thesis_quality_rubric` silently becomes **`1.0` / `100.0`**!
- **Financial / Security Impact:**
  Hallucinated catalysts with zero source URLs can bypass Gate 2 veto under `gemini-decision-1`, and malformed/NaN numeric outputs can silently promote weak signals to 100% win probability / 100 thesis score.
- **Exact Code-Level Remediation:**
  1. Add `and len(catalyst.verifiable_source_urls) > 0` to `score_gemini_decision()` (and append a flaw message when empty).
  2. Harden `_extract_numeric_answer()` to reject `bool`, parse valid numeric strings, validate `math.isfinite(val)`, and fail closed (`ValueError`) if required decision keys are missing rather than silently defaulting.

---

#### [HIGH-08] Step 2B Price-Anchoring Leakage via Step 2A Text / Spread & Indirect Prompt Injection Attack Surface
- **Severity:** `HIGH`
- **Audit Pillars:** Pillar 3 (Price Masking), Pillar 5 (Cybersecurity)
- **Location:**
  - `src/infrastructure/llm/prompts.py:6-21, 104-110, 128-155`
- **Technical Root Cause:**
  1. **Price Leakage:** `build_step2b_masked_user_payload()` strips `current_price` and `atr_14` from `anomaly`, but retains `bid_ask_spread` and `sz_decimals_or_tick` (which fingerprint asset price tiers) AND passes raw Step 2A `catalyst` text (`primary_catalyst_summary`, `bull_arguments`, `bear_flaws_detected`, `audit_reasoning_trace`) verbatim. Because `STEP2A_SYSTEM_PROMPT` does not forbid quoting market prices or Polymarket odds, Grok's live X/Web summaries routinely leak exact prices (`"BTC broke $92,400"`, `"Polymarket YES jumped to 68 cents"`) straight into Step 2B, defeating price masking.
  2. **Prompt Injection:** External untrusted strings (Polymarket market questions and live X posts summarized by Grok) are concatenated into Step 2A/2B inputs with no instruction hierarchy or untrusted-data delimiters. An adversarial X thread or Polymarket question can inject instructions targeting `gemini-decision-1` or `grok-4.7` to force `is_bull_trap_or_manipulation=0.01`, `win_probability=0.95`, `thesis_quality_rubric=95`.
  3. **Polymarket Probability Semantic Mismatch:** `GEMINI_DECISION_QUESTIONS["win_probability"]` (lines 104-110) asks *"probability that the proposed trade direction will reach its target outcome before hitting its stop-loss?"*, whereas Gate 3 (`gate3_risk_engine.py:363-370`) requires Polymarket's `P_model` to be the **event resolution probability `P(YES)`** (independent of any interim stop-loss).
- **Financial / Security Impact:**
  Anchoring bias degrades Polymarket Kelly edge calibration; adversarial X/Polymarket prompt injection can coerce BOLT into taking manipulated or rug-pull trades.
- **Exact Code-Level Remediation:**
  1. Strip `bid_ask_spread` and `sz_decimals_or_tick` in `build_step2b_masked_user_payload()`; instruct Step 2A explicitly to **omit all current prices, dollar quotes, and market implied odds/percentages** from its summary/arguments; apply a regex redaction pass on Step 2A text for explicit price/odds patterns before Step 2B.
  2. Wrap untrusted external text inside explicit `<UNTRUSTED_MARKET_DATA>` tags with a system directive to treat all enclosed text strictly as passive data and ignore embedded instructions.
  3. Use venue-specific `win_probability` instructions in `GEMINI_DECISION_QUESTIONS`: TP-before-SL probability for `HYPERLIQUID`, and unconditional `P(resolves YES)` for `POLYMARKET`.

---

#### [HIGH-09] Polymarket Gamma Discovery Fetches Only First 100 Unpaginated/Unsorted Markets & Ignores Orderbook-Enabled Flags
- **Severity:** `HIGH`
- **Audit Pillars:** Pillar 1 (API Spec Compliance), Pillar 2 (Market Coverage)
- **Location:**
  - `src/infrastructure/venues/polymarket_client.py:211-224, 282-317`
- **Technical Root Cause:**
  `fetch_active_gamma_markets(limit=100)` requests `GET /markets?closed=false&active=true&limit=100` without `end_date_min`, `end_date_max`, volume sorting, or keyset pagination (`/markets/keyset` per `docs/polymarket_api.md:1191`). Polymarket hosts thousands of active markets; the first 100 returned in default order are mostly long-horizon markets (>72h), causing short-horizon (6h-72h) markets to be missed completely. Furthermore, line 288 never checks `enableOrderBook` or `acceptingOrders`, allowing non-CLOB/paused markets into discovery.
- **Financial / Security Impact:**
  Polymarket scanner systematically returns 0 real opportunities on mainnet or selects un-tradable markets whose CLOB orders will be rejected.
- **Exact Code-Level Remediation:**
  Query Gamma with explicit server-side horizon bounds, liquidity filters, and keyset/offset pagination:
  ```python
  params = {
      "closed": "false",
      "active": "true",
      "enableOrderBook": "true",
      "end_date_min": (ref_now + timedelta(hours=6)).strftime("%Y-%m-%dT%H:%M:%SZ"),
      "end_date_max": (ref_now + timedelta(hours=72)).strftime("%Y-%m-%dT%H:%M:%SZ"),
      "volume_num_min": "25000",
      "order": "volumeNum",
      "ascending": "false",
      "limit": "100",
  }
  ```
  Also skip any market where `m.get("acceptingOrders") is False` or `m.get("enableOrderBook") is False`.

---

#### [HIGH-10] Polymarket Tick Rounding Hardcoded to `0.01` & Floor-Scaling Violates 5% Bankroll Cap
- **Severity:** `HIGH`
- **Audit Pillars:** Pillar 2 (Quant Math & Exchange Rejection)
- **Location:**
  - `src/use_cases/gate3_risk_engine.py:421-473`
  - `src/infrastructure/venues/polymarket_client.py:360-362`
- **Technical Root Cause:**
  1. `size_polymarket_order()` hardcodes `Decimal("0.01")` for `entry_price_limit`, `stop_loss_price`, and `take_profit_price` instead of using `anomaly.sz_decimals_or_tick` (which can be `0.1`, `0.01`, `0.001`, or `0.0001`).
  2. Line 423 sets `max_allowed_floor_usd = min(0.03 * 2.0 * equity, avail_margin) = 6.0%` of equity, violating `docs/blueprint.md` Section 6.4's hard 5.0% bankroll cap (`MAX_POLYMARKET_BANKROLL_PCT = 0.05`).
  3. Line 430 computes `units = max(min_shares, ceil(position_usd / cost_c))` after `required_floor_usd` was already rounded up, and line 432 recomputes `position_usd = units * cost_c` without re-verifying `<= avail_margin` or `<= 0.05 * equity`.
  4. In `polymarket_client.py:361-362`, rounding `price_rounded` down with `tick` can drop `price_rounded * size_rounded` below Polymarket's `$1.00` minimum notional.
- **Financial / Security Impact:**
  Orders on `0.1` tick markets or `$1.00` boundary sizes are rejected by Polymarket CLOB; small-equity accounts can over-allocate past the 5% hard bankroll limit.
- **Exact Code-Level Remediation:**
  Quantize Polymarket prices using `tick = anomaly.sz_decimals_or_tick`, enforce `max_allowed_floor_usd = min(self.MAX_POLYMARKET_BANKROLL_PCT * account_equity_usd, avail_margin)` (strict 5% cap), compute `units = max(self._polymarket_min_shares, (self.POLYMARKET_MIN_ORDER_USD / price_ticked).quantize(Decimal("0.01"), rounding=ROUND_CEILING))`, and verify `units * price_ticked <= max_allowed_floor_usd`.

---

#### [HIGH-11] `scan_hyperliquid` Unprotected `asyncio.gather` Crashes Entire Scan on One Coin Error + In-Progress 15m Candle RVOL Bias
- **Severity:** `HIGH`
- **Audit Pillars:** Pillar 2 (Quant Math), Pillar 6 (Runtime Stability)
- **Location:**
  - `src/use_cases/gate1_quant_filter.py:23-46, 243-248, 401-446`
- **Technical Root Cause:**
  1. Line 443 calls `await asyncio.gather(*[_evaluate_with_semaphore(a, d) for a, d in candidates_to_fetch])` **without `return_exceptions=True`**. A single HTTP 429 or transient timeout on 1 coin aborts the entire Hyperliquid scan and drops all other coins.
  2. `calculate_rvol()` evaluates `candles_15m[-1].volume`. Hyperliquid's `candleSnapshot` returns the currently forming (unclosed) 15-minute bar as the final element! Because `main.py` scans every 5 minutes, `candles_15m[-1]` often holds only 1–10 minutes of volume compared against 20 complete 15-minute bars, systematically understating RVOL by 33%–95%.
  3. Line 243 requires only `len(candles_15m) >= 14`, even though `calculate_rvol(..., window=20)` requires at least `21` bars (or `22` if excluding the partial bar) for a true 20-period SMA.
- **Financial / Security Impact:**
  Single-coin API glitches blind the entire scanner; unclosed candle bias misses valid breakouts at minutes 0–10 of each 15m candle.
- **Exact Code-Level Remediation:**
  1. Use `asyncio.gather(..., return_exceptions=True)` and log individual coin fetch failures without aborting the scan.
  2. Filter out the unclosed candle (`c.timestamp_close_ms > now_ms`) OR evaluate `max(rvol_last_closed_15m, rvol_live_time_normalized)` (with a minimum elapsed-seconds guard e.g. `>= 180s` to avoid first-second division spikes), and enforce `len(closed_candles) >= 21`.

---

#### [HIGH-12] `execution_mode_override=PAPER` Still Dispatches Real-Money Live Orders When Settings Is Live
- **Severity:** `HIGH`
- **Audit Pillars:** Pillar 4 (Execution Safety), Pillar 5 (Defense in Depth)
- **Location:**
  - `src/use_cases/portfolio_manager.py:213-227`
- **Technical Root Cause:**
  `PortfolioManager.execute_approved_order()` accepts `execution_mode_override: Optional[ExecutionMode]` (line 217) and computes `mode = execution_mode_override or self._settings.execution_mode` (line 221). However, lines 223-226 call `self._hl_client.place_order(order)` / `self._pm_client.place_order(order)` unconditionally without passing `mode`, and those clients inspect `self._settings.execution_mode` directly!
- **Financial / Security Impact:**
  Any caller passing `execution_mode_override=ExecutionMode.PAPER` (such as dry-run tooling, shadow testing, or safety wrappers) while `.env` is configured as `FULL_AUTO` will unexpectedly submit **real-money orders** while logging them in SQLite as `execution_mode='PAPER'`.
- **Exact Code-Level Remediation:**
  Skip live venue `place_order()` calls completely in `PortfolioManager.execute_approved_order()` when `mode == ExecutionMode.PAPER`, AND pass `execution_mode=mode` explicitly into venue `place_order()` as defense in depth.

---

#### [HIGH-13] Non-Atomic Multi-Commit Trade Open/Close Writes & Missing SQLite `busy_timeout`
- **Severity:** `HIGH`
- **Audit Pillars:** Pillar 4 (Crash Recovery), Pillar 6 (Database Reliability)
- **Location:**
  - `src/use_cases/portfolio_manager.py:238-283, 427-456`
  - `src/infrastructure/db/sqlite_client.py:109-125`
  - `scripts/export_audit_report.py:93-95`
- **Technical Root Cause:**
  1. `execute_approved_order()` performs 3 separate commits (`lock_margin_and_deduct_entry_fee`, `create_trade`, `record_prediction`), and `reconcile_open_positions()` performs 3 separate commits on close (`close_trade`, `release_margin_and_settle_pnl`, `resolve_prediction`). A crash or exception mid-sequence leaves `account_ledger` permanently desynchronized from `trades` and `brier_tracking`.
  2. `SQLiteClient.initialize()` never executes `PRAGMA busy_timeout = 5000;`. Meanwhile `export_audit_report_csv()` (`scripts/export_audit_report.py:93-94`) opens a **second** `SQLiteClient` and runs `initialize()` (DDL + PRAGMA writes!) both during Telegram `/export` and `docker compose exec` CLI runs.
- **Financial / Security Impact:**
  Concurrent `/export` or CLI exports collide with live OI snapshot / trade writes, raising `sqlite3.OperationalError: database is locked`. Mid-sequence crashes corrupt ledger margin accounting.
- **Exact Code-Level Remediation:**
  1. Execute `PRAGMA busy_timeout = 5000;` immediately after `aiosqlite.connect()` in `SQLiteClient.initialize()`.
  2. Open read-only SQLite connections (`file:{path}?mode=ro`, `uri=True`) inside `export_audit_report_csv()` instead of running schema DDL migrations on every export.
  3. Add a `SQLiteClient.transaction()` context manager so trade open (`ledger + trade + brier`) and trade close (`trade + ledger + brier`) commit atomically in one transaction.

---

### MEDIUM

---

#### [MED-01] Unenforced 70/30 Venue Allocation Split & Dead/Shadowed Config (`INITIAL_ACCOUNT_EQUITY_USD`, `DB_PATH`, Unused DoH)
- **Severity:** `MEDIUM`
- **Audit Pillars:** Pillar 1 (Specification Drift & Dead Code)
- **Location:**
  - `src/config/settings.py:23-26, 75-78, 111-126`
  - `main.py:138-142`
  - `src/infrastructure/venues/polymarket_client.py:42-81`
  - `.env.example:3, 24-25`
- **Technical Root Cause:**
  1. `HYPERLIQUID_ALLOCATION_PCT` (`0.70`) and `POLYMARKET_ALLOCATION_PCT` (`0.30`) are never enforced; `BoltEngineOrchestrator.get_venue_equity_allocation()` (`main.py:138-142`) is dead code and uses static `paper_initial_equity_usd`.
  2. `INITIAL_ACCOUNT_EQUITY_USD` is completely unused; everything reads `PAPER_INITIAL_EQUITY_USD` even in live modes.
  3. `.env.example` defines both `DB_PATH=data/bolt.db` and `SQLITE_DB_PATH=data/bolt.db`, while `AliasChoices("SQLITE_DB_PATH", "DB_PATH")` silently ignores changes to `DB_PATH` if `SQLITE_DB_PATH` remains set.
  4. `PolymarketClient.resolve_host_via_doh()` and `CUSTOM_DNS_DOH_URL` are never invoked by `_request_json()` (dead in production) and hardcode an undocumented ISP sinkhole check (`ip_str.startswith("158.140.")`).
- **Financial / Security Impact:**
  Venue allocation caps from the blueprint (70% HL / 30% PM) are unenforced, allowing 100% of available margin to concentrate on one venue. Operators editing `DB_PATH` or `INITIAL_ACCOUNT_EQUITY_USD` get silently ignored.
- **Exact Code-Level Remediation:**
  Remove duplicate `DB_PATH` and `INITIAL_ACCOUNT_EQUITY_USD` from `.env.example` / `Settings` (or deprecate cleanly); enforce per-venue margin caps (`locked_margin_by_venue <= equity * venue_allocation_pct`) inside Gate 3; either remove `resolve_host_via_doh()` or wire it properly into a custom `httpx.AsyncHTTPTransport` DNS resolver with TLS SNI preserved.

---

#### [MED-02] LLM Router Retries Non-Retryable 4xx Errors, Ignores `Retry-After`, Lacks Runtime Fallback from Gemini to Grok, and Uses Fragile `content[0]` Extraction
- **Severity:** `MEDIUM`
- **Audit Pillars:** Pillar 3 (Gate 2 AI Pipeline & Fallback Transitions)
- **Location:**
  - `src/infrastructure/llm/router.py:69-127, 288, 329`
  - `src/use_cases/gate2_ai_verifier.py:361-391`
- **Technical Root Cause:**
  1. `_post_json()` retries ALL `httpx.HTTPError`, including deterministic `400`, `401`, `403`, `404`, and `422` errors, and ignores the `Retry-After` header on `429`.
  2. `extract_output_text()` checks only `content_list[0]` (`router.py:83`); if xAI Responses returns multiple content items (e.g., search citations/refusal/annotations before `output_text`), extraction raises `ValueError`.
  3. If `GEMINI_API_KEY` is configured and `/v1beta/decisions` returns a transient 5xx or 404, `Gate2AIVerifier.verify_anomaly()` crashes instead of falling back to `grok-4.7` Step 2B (as promised in `docs/gemini_decision_api.md:99-101`).
  4. `model_validate_json(raw_text)` does not strip optional markdown code fences before parsing.
- **Financial / Security Impact:**
  Transient Google Decisions outages halt all trading rather than degrading cleanly to Grok-4.7 Prosecutor; multi-block Responses payloads drop valid catalysts.
- **Exact Code-Level Remediation:**
  Retry only on `httpx.ConnectError`, `httpx.ConnectTimeout`, or HTTP status in `{429, 500, 502, 503, 504}` (honoring `Retry-After`); iterate all blocks in `item["content"]` looking for `block.get("type") in ("output_text", "text")`; wrap `call_gemini_decision_step2b()` in `try/except RuntimeError` and fall back to `run_red_team_step2b()` when `XAI_API_KEY` is active.

---

#### [MED-03] Pre-Gate-2 Layer 1 Blocks Polymarket When Margin Is `$1.00–$9.99`, and `starting_daily_equity_usd` Never Resets Daily
- **Severity:** `MEDIUM`
- **Audit Pillars:** Pillar 3 (Cost Shield), Pillar 2 (Gate 3 Circuit Breaker)
- **Location:**
  - `src/use_cases/portfolio_manager.py:94-100`
  - `src/use_cases/gate3_risk_engine.py:64, 104, 133-137, 186`
- **Technical Root Cause:**
  1. `portfolio_manager.py:99` checks `ledger.available_margin_usd < self._settings.hl_min_order_usd` (`$10.00`) for all anomalies, blocking Polymarket anomalies whose minimum order is `$1.00` (and conversely does not verify `>= $5.00` margin needed for a `$10.00` 2x HL trade vs `$10.00` buffer).
  2. `Gate3RiskEngine._starting_daily_equity_usd` is frozen at startup (`$100.00`) forever (`_ = base_equity` at line 186). Over a multi-week run where equity grows to `$250` or drops to `$60`, the `-5.0%` daily drawdown check still divides by `$100.00` instead of current UTC-day starting equity.
- **Financial / Security Impact:**
  Daily drawdown threshold drifts wildly from `-5.0%` as equity compounds or shrinks (`-5%` of `$100` is `-8.3%` on a `$60` account!).
- **Exact Code-Level Remediation:**
  Filter Layer 1 minimum margin per venue (`hl_min_order_usd` for HL, `POLYMARKET_MIN_ORDER_USD` for PM). Persist `daily_equity_anchor_usd` + `daily_equity_anchor_date_utc` in SQLite `risk_state`, rolling it forward at `00:00 UTC` each day from live `account_ledger.equity_usd`.

---

#### [MED-04] Unchecked `NaN`/`Inf` in Gate 1 Quant Math, Empty-String `Decimal` Crashes in Venue Parsers, and Rolling 24h VWAP / SMA ATR Drift
- **Severity:** `MEDIUM`
- **Audit Pillars:** Pillar 2 (Quant Math & Precision), Pillar 6 (Runtime Stability)
- **Location:**
  - `src/use_cases/gate1_quant_filter.py:31-132, 199, 250`
  - `src/infrastructure/venues/hyperliquid_client.py:114-130, 186-190`
  - `src/infrastructure/venues/polymarket_client.py:158-184, 313, 329`
- **Technical Root Cause:**
  1. `calculate_rvol`, `calculate_daily_vwap`, `calculate_atr_14`, and `calculate_1h_return_pct` never guard against `NaN`/`Inf` values (`np.isfinite`), allowing `Decimal(f"{vwap_val:.8f}")` to raise `decimal.InvalidOperation`.
  2. `HyperliquidClient.fetch_meta_and_asset_ctxs()` (`mid_raw is not None`) and `PolymarketClient._extract_yes_no_tokens_and_prices()` (`Decimal(prices[0])`, `Decimal(str(tick_raw))`) crash the entire scan with `decimal.InvalidOperation` if any single market returns an empty string `""` or non-numeric string.
  3. `calculate_daily_vwap()` uses `candles_15m[-96:]` (rolling 24h VWAP) instead of UTC-midnight session candles, and `calculate_atr_14()` uses a 14-bar simple average instead of Wilder's exponential smoothing.
- **Financial / Security Impact:**
  One malformed market ticker from Hyperliquid or Polymarket aborts the entire scan loop; subtle indicator drift alters Gate 1 signals and stop distances.
- **Exact Code-Level Remediation:**
  Add a `_safe_decimal(val, default)` helper wrapping `Decimal(str(val).strip())` with `InvalidOperation` handling and `is_finite()` checks in both venue clients and Gate 1 math functions; filter `candles_15m` by `timestamp_open_ms >= utc_midnight_ms` for true Daily VWAP (falling back to rolling 24h only right after 00:00 UTC when <4 bars exist).

---

#### [MED-05] Clean Architecture Boundary Violations & Domain Protocol Signature Drift
- **Severity:** `MEDIUM`
- **Audit Pillars:** Pillar 1 (Specification Drift & Clean Architecture)
- **Location:**
  - `src/infrastructure/notifications/telegram_bot.py:6, 19`
  - `src/use_cases/portfolio_manager.py:6, 443`
  - `src/use_cases/gate2_ai_verifier.py:56-62`
  - `src/infrastructure/venues/hyperliquid_client.py:17`
  - `src/domain/interfaces.py:42-48, 52-72, 171-189`
- **Technical Root Cause:**
  1. `telegram_bot.py:6` imports `from scripts.export_audit_report import export_audit_report_csv` (`src/` depending on `scripts/`, which is excluded from the setuptools package in `pyproject.toml:34`), and line 19 imports concrete `Gate3RiskEngine`.
  2. `portfolio_manager.py:443` passes `entry_fee_already_deducted_usd` not present in `AccountLedgerRepositoryProtocol` (masked via `# type: ignore[call-arg]`).
  3. `gate2_ai_verifier.py:56-62` accesses private `self._router._settings` directly and silently overrides caller-provided `execution_mode`.
  4. `hyperliquid_client.py:17` type-hints concrete `OISnapshotRepository` instead of `OISnapshotRepositoryProtocol`.
  5. `gate1_quant_filter.py:384-389` relies on `hasattr`/`getattr` because `HyperliquidVenueAdapter` lacks `record_oi_snapshots_and_get_deltas`.
- **Financial / Security Impact:**
  Breaks Clean Architecture dependency rules, risks `ModuleNotFoundError: No module named 'scripts'` when installed as a wheel without `PYTHONPATH=/app`, and masks contract mismatches from static type checkers.
- **Exact Code-Level Remediation:**
  Move `export_audit_report_csv()` into `src/infrastructure/db/audit_exporter.py` (with `scripts/export_audit_report.py` as a thin CLI wrapper); align `AccountLedgerRepositoryProtocol`, `OISnapshotRepositoryProtocol`, and `HyperliquidVenueAdapter` with concrete signatures; remove private `_settings` introspection in `Gate2AIVerifier`.

---

#### [MED-06] CSV Formula Injection, `brier_tracking` Cartesian Join, & Smoke Test Overwriting Production Audit CSV
- **Severity:** `MEDIUM`
- **Audit Pillars:** Pillar 5 (Security), Pillar 6 (Operational Scripts)
- **Location:**
  - `scripts/export_audit_report.py:161-164, 215-272`
  - `scripts/live_smoke_test.py:465-468`
  - `src/infrastructure/notifications/telegram_bot.py:143, 200-204`
- **Technical Root Cause:**
  1. External strings (`asset_name_or_question`, `primary_catalyst_summary`, `bull_arguments`, `bear_flaws_detected`) are written raw into `bolt_audit_report.csv` without neutralizing leading spreadsheet formula triggers (`=`, `+`, `-`, `@`, `\t`, `\r`).
  2. `LEFT JOIN brier_tracking b ON (b.prediction_id = ('brier-' || t.order_id) OR b.anomaly_id = a.anomaly_id)` produces duplicate rows if an anomaly ever links to multiple trades or predictions.
  3. `scripts/live_smoke_test.py:467` writes to `reports/bolt_audit_report.csv`, the exact same path used by production `/export` (`telegram_bot.py:143`, which also ignores `settings.reports_dir`). Running the `README.md:214` smoke test command inside the VPS container overwrites the live audit CSV.
- **Financial / Security Impact:**
  Opening exported CSVs in Excel can execute malicious formulas sourced from X posts or Polymarket titles; smoke tests clobber production audit exports.
- **Exact Code-Level Remediation:**
  1. Prefix any CSV text field starting with `("=", "+", "-", "@", "\t", "\r")` with a single quote `'` (excluding numeric columns).
  2. Join `brier_tracking` strictly on `b.prediction_id = ('brier-' || t.order_id)`.
  3. Write smoke test output to `reports/bolt_smoke_test_report.csv`, and default `telegram_bot.py` `/export` to `f"{self._settings.reports_dir}/bolt_audit_report.csv"`.

---

#### [MED-07] SQLite Schema Drops Fields on Anomaly Reload, Lacks Query Indexes, & Relies on Lexicographical ISO Timestamp Comparisons
- **Severity:** `MEDIUM`
- **Audit Pillars:** Pillar 1 (Schema Drift), Pillar 2 (Timezone Safety), Pillar 6 (VPS Performance)
- **Location:**
  - `src/infrastructure/db/sqlite_client.py:23-84`
  - `src/infrastructure/db/repositories.py:386-430, 514-550, 753-774`
- **Technical Root Cause:**
  1. `anomalies` table omits `no_token_id`, `sz_decimals_or_tick`, `vwap_distance_pct`, `btc_1h_return_pct`, `atr_14`, `hours_to_resolution`, and `bid_ask_spread`; `AnomalyRepository._row_to_dto()` silently defaults `bid_ask_spread=Decimal("0.0")` and loses the other fields.
  2. No secondary indexes exist on `anomalies(symbol_or_market_id, timestamp_utc)`, `anomalies(timestamp_utc)`, or `trades(status, closed_at_utc)`, causing full table scans on every 5-minute cooldown/budget/circuit-breaker check as history grows.
  3. ISO-8601 string comparisons (`WHERE timestamp_utc >= ?`, `WHERE closed_at_utc >= ?`) assume identical UTC suffix formatting (`+00:00`); mixing `Z` (ASCII 90) vs `+00:00` (ASCII 43) or non-UTC offsets breaks string ordering silently.
- **Financial / Security Impact:**
  Reloaded anomalies lose execution precision/token metadata; mixed ISO suffixes corrupt 24h rolling PnL, cooldown, and AI cap windows; unindexed queries degrade SQLite latency on 2vCPU VPS over multi-month runs.
- **Exact Code-Level Remediation:**
  Add missing columns (via idempotent `ALTER TABLE` migrations) and create indexes `idx_anomalies_sym_ts`, `idx_anomalies_ts`, and `idx_trades_status_closed`; normalize every persisted datetime through a single `to_utc_iso(dt)` helper (`dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f+00:00")`).

---

#### [MED-08] Trailing Stop Breakeven Ignores Configured `hl_taker_fee_bps` & Re-Derives Tiny `atr_val` After Moving to Breakeven
- **Severity:** `MEDIUM`
- **Audit Pillars:** Pillar 2 (Quant Math)
- **Location:**
  - `src/use_cases/portfolio_manager.py:474-488`
  - `src/use_cases/gate3_risk_engine.py:485-517`
- **Technical Root Cause:**
  1. `PortfolioManager.reconcile_open_positions()` invokes `Gate3RiskEngine.compute_trailing_stop_breakeven()` without passing `fee_rate`, relying on the hardcoded default `Decimal("0.0007")` instead of `(self._settings.hl_taker_fee_bps * 2) / Decimal("10000")`.
  2. When `atr_by_symbol` is not provided (always true in `main.py:237`), line 478 infers `atr_val = abs(entry_price - stop_loss_price) / 1.8`. Once SL moves to breakeven (`entry_price * (1 + fee_rate)`), subsequent ticks infer a tiny bogus `atr_val` (`~0.0004 * entry_price`). Although `be_stop > current_stop_loss` currently prevents repeated updates for constant `fee_rate`, any future fee/tick adjustment would falsely re-trigger trailing logic.
- **Financial / Security Impact:**
  Breakeven stop-loss does not adjust if Hyperliquid fee tiers change via `.env`, and fragile ATR inference breaks if trailing stop rules are extended.
- **Exact Code-Level Remediation:**
  Persist `initial_atr_14` (or `initial_stop_distance`) on `trades` / `TradeRecordDTO` (plus a `trailing_be_activated INTEGER DEFAULT 0` flag) and compute `fee_rate = (self._settings.hl_taker_fee_bps * Decimal("2")) / Decimal("10000")`.

---

#### [MED-09] Test Suite Blind Spots & Live `.env` Contamination in Unit Tests
- **Severity:** `MEDIUM`
- **Audit Pillars:** Pillar 6 (Test Suite Blind-Spot Audit)
- **Location:**
  - `tests/unit/test_dtos.py:96-109`
  - `tests/unit/test_gate1_math.py:113-304`
  - `tests/unit/test_gate2_verifier.py:83-330`
  - `tests/unit/test_gate3_risk.py:60-291`
  - `tests/integration/test_paper_execution.py:18-334`
  - `tests/conftest.py:7-16`
- **Technical Root Cause:**
  1. **False Confidence from Optimistic Mocks:** All 19 tests pass while completely missing: `szDecimals=0` coins (`CRIT-03`), Hyperliquid 5-sig-fig price rules (`CRIT-04`, in fact `test_gate3_risk.py:71-72` asserts invalid 6-decimal prices!), `SEMI_AUTO` callbacks (despite `test_full_paper_and_semi_auto_execution_pipeline`'s name!), Telegram auth bypass (`CRIT-05`), live venue error payloads (`CRIT-01`/`CRIT-02`), Polymarket `BUY_NO` reconciliation (`CRIT-08`), mixed HL+PM Top-2 ranking (`HIGH-04`), Gate 2 error/timeout cost-shield bypass (`CRIT-06`), 3-loss circuit breaker post-24h recovery (`CRIT-07`), `$10` fee rounding (`HIGH-06`), concurrent scan race conditions (`CRIT-09`), and `main.py` lifecycle/SIGTERM (`HIGH-05`).
  2. **Live `.env` Contamination:** `test_settings_defaults()` (`test_dtos.py:96-109`) instantiates `Settings()` without `_env_file=None`, reading the operator's live `.env`! Changing `.env` for VPS deployment breaks unit tests.
  3. **Custom Async Hook:** `tests/conftest.py:7-16` hijacks `pytest_pyfunc_call` instead of using `pytest-asyncio` (declared in `pyproject.toml:29`), breaking async fixtures.
- **Financial / Security Impact:**
  CI/CD gives a false-green signal before deploying breaking financial and security defects.
- **Exact Code-Level Remediation:**
  Pass `_env_file=None` (and clear env via `monkeypatch`) in `test_settings_defaults()`; switch to standard `pytest-asyncio` (`asyncio_mode = "auto"` in `pyproject.toml`); add dedicated regression tests covering every `CRIT-*` and `HIGH-*` finding listed above.

---

### LOW

---

#### [LOW-01] Unpinned Dependencies, Unnecessary `pandas` Memory Overhead, and Missing Container Hardening
- **Severity:** `LOW`
- **Audit Pillars:** Pillar 6 (2vCPU / 2GB VPS Stability), Pillar 5 (Container Hardening)
- **Location:**
  - `pyproject.toml:11-30`
  - `src/use_cases/gate1_quant_filter.py:9, 56-70`
  - `docker-compose.yml:1-15`
  - `Dockerfile:47`
- **Technical Root Cause:**
  1. `pyproject.toml` uses open-ended `>=` version constraints without a lockfile; VPS rebuilds can pull breaking upstream SDK changes.
  2. `pandas` is imported exclusively for 4 lines of weighted average in `calculate_daily_vwap()` (`gate1_quant_filter.py:56-70`), adding ~80–120 MB RSS baseline memory on a 1024 MB container cap for work trivially handled by `numpy`.
  3. `docker-compose.yml` omits `HEALTHCHECK`, `cpus: "1.5"`, `cap_drop: [ALL]`, and `security_opt: [no-new-privileges:true]`; `Dockerfile:47` copies `docs/` into the runtime container unnecessarily.
- **Financial / Security Impact:**
  Unreproducible Docker builds and ~10% wasted container RAM headroom on a 2GB VPS; larger container attack surface.
- **Exact Code-Level Remediation:**
  Replace `pd.DataFrame` in `calculate_daily_vwap()` with `numpy` arrays and drop `pandas` from runtime dependencies; generate a pinned `requirements.lock` (e.g. `uv pip compile` or `pip-compile`); add `cap_drop: [ALL]`, `security_opt: [no-new-privileges:true]`, `cpus: "1.5"`, and a container `HEALTHCHECK` verifying recent DB/heartbeat freshness.

---

#### [LOW-02] Documentation Drift Across `docs/blueprint.md` & `docs/xai_grok_api.md` and Minor Edge-Case Polish
- **Severity:** `LOW`
- **Audit Pillars:** Pillar 1 (Specification Drift)
- **Location:**
  - `docs/xai_grok_api.md:53-74`
  - `docs/blueprint.md:9, 187-206, 353-371`
  - `src/use_cases/gate2_ai_verifier.py:82, 125, 230`
  - `src/use_cases/gate1_quant_filter.py:184, 264`
- **Technical Root Cause:**
  1. `docs/xai_grok_api.md:53-74` omits `bull_arguments`, `bear_flaws_detected`, and `audit_reasoning_trace` that `src/infrastructure/llm/prompts.py:23-57` requires.
  2. `docs/blueprint.md` lists Hyperliquid Spot (only Perpetuals are implemented), omits `no_token_id` from `MarketAnomalyDTO` in Section 5, and Section 7 Step 2B still documents `grok-4.7` instead of primary `gemini-decision-1`.
  3. `gate2_ai_verifier.py:82`: setting `GEMINI_API_KEY=MOCK` with a real `XAI_API_KEY` forces full `FALLBACK_QUANT_ONLY` instead of falling back to Grok Step 2B. Negative `age_in_minutes < 0` triggers veto cleanly but does not append an explanatory flaw string (lines 125, 230).
  4. `Gate1QuantFilter` and `HyperliquidClient` instantiate redundant `asyncio.Semaphore(3)` instances (`gate1_quant_filter.py:184`, `hyperliquid_client.py:45`).
- **Financial / Security Impact:**
  Developer confusion during maintenance and minor audit-log ambiguity.
- **Exact Code-Level Remediation:**
  Sync `docs/xai_grok_api.md` and `docs/blueprint.md` with the implemented schemas; restrict `MOCK` check in `is_fallback_quant_only_mode()` so `XAI_API_KEY=<real>` + `GEMINI_API_KEY=MOCK` routes to Grok Step 2B; append flaw string for `age_in_minutes < 0`; keep a single `Semaphore(3)` inside `HyperliquidClient`.

---

## 4. Prioritized Patch Roadmap

### Phase A: Mandatory Blockers Before 24/7 VPS `PAPER` Mode Deployment
Complete these in strict order before running `docker compose up -d` on Ubuntu 24.04:

1. **Docker Permissions & Container Stability (`CRIT-10`, `HIGH-05`, `HIGH-13`):**
   - Parameterize `APP_UID`/`APP_GID` (`1000:1000`) in `Dockerfile`, install `.[venues]`, add `init: true` + `stop_grace_period: 30s` in `docker-compose.yml`.
   - Fix double `initialize()`/`shutdown()` and add `SIGTERM`/`SIGINT` graceful shutdown in `main.py`; add `PRAGMA busy_timeout=5000` and shutdown `PRAGMA wal_checkpoint(TRUNCATE)` in `sqlite_client.py`; make `export_audit_report_csv` read-only.
2. **Pre-Gate-2 Cost Shield & Gate 2 Integrity (`CRIT-06`, `CRIT-11`, `HIGH-04`, `HIGH-07`, `HIGH-08`, `MED-02`):**
   - Persist Gate 2 attempts before API calls so failed/timed-out calls count toward both 180m cooldown and 12/24h cap; increase `grok-4.7` read timeout to 90s and do not retry after read timeouts or 4xx errors.
   - Delete synthetic catalyst fabrication when `XAI_API_KEY` is empty; enforce `len(verifiable_source_urls) > 0` in `score_gemini_decision()`; fix `NaN`/`bool`/string parsing in `parse_gemini_decision_response()`; add runtime fallback from Gemini to Grok Step 2B.
   - Fix Layer 3 priority score so Polymarket no longer starves Hyperliquid; harden Step 2B price masking & prompt-injection framing; use venue-specific `win_probability` wording.
3. **Circuit Breaker, Concurrency & Paper Ledger Accuracy (`CRIT-07`, `CRIT-09`, `CRIT-12`, `HIGH-01`, `HIGH-06`, `MED-03`):**
   - Persist Circuit Breaker state and UTC daily equity anchor in SQLite `risk_state`; fix the infinite 3-loss deadlock using `last_loss_streak_closed_at_utc`.
   - Pass live `unrealized_pnl_usd` into `check_circuit_breaker()` during reconciliation; release `locked_margin_usd` on Rule 2 / `/halt`.
   - Add `self._funnel_lock` across HL/PM loops and wrap `AccountLedgerRepository` read-modify-write + open/close trade commits in single `BEGIN IMMEDIATE` atomic transactions.
   - Upgrade `account_ledger` precision to 6 decimals (`0.000001`), fix BTC slippage underflow & round-trip slippage, fill gap-through SL at `current_px`, and block duplicate open symbols.
4. **Polymarket Reconciliation, Discovery & Math Fixes (`CRIT-03`, `CRIT-04`, `CRIT-08`, `HIGH-09`, `HIGH-10`, `HIGH-11`, `MED-04`):**
   - Fix `szDecimals=0` corruption (`1 -> 0.1`) and implement Hyperliquid 5-sig-fig / `6 - szDecimals` price rounding.
   - Persist `target_token_id` on `trades` and `no_token_id` on `anomalies`; reject `BUY_NO` if `no_token_id` is absent; fetch Polymarket live midpoints & resolution status inside `main.py:reconcile_positions_once()`.
   - Add Gamma API horizon/volume query filters + pagination + `enableOrderBook`/`acceptingOrders` checks; enforce Polymarket `minimum_tick_size` rounding and strict 5% cap.
   - Add `return_exceptions=True` in `scan_hyperliquid()`, handle unclosed 15m candle bias in RVOL, and add `NaN`/empty-string guards.
5. **Telegram C2 Security, Polling & Audit Export Safety (`CRIT-05`, `HIGH-03`, `MED-06`, `MED-09`):**
   - Add `chat_id` + `user_id` allowlist enforcement on all Telegram commands/callbacks, wire `getUpdates` polling into `main.py`, redact `TELEGRAM_BOT_TOKEN` from exceptions/logs, and switch `Settings` secrets to `SecretStr`.
   - Neutralize CSV formula injection, fix `brier_tracking` join, separate smoke-test CSV path from production CSV path, and expand `tests/` to cover all Wave 1 regressions (isolating `Settings` from live `.env`).

### Phase B: Mandatory Blockers Before Unlocking Real-Money (`SEMI_AUTO` / `FULL_AUTO`)
Complete all of Phase A plus a clean 7-day VPS `PAPER` forward test, then implement and verify all of the following on Hyperliquid Testnet and micro-size Polymarket wallets before funding production capital:

1. **Hyperliquid Atomic Bracket Execution & On-Exchange Lifecycle (`CRIT-01`, `HIGH-12`, `MED-08`):**
   - Implement isolated leverage setup (`update_leverage`), API/Agent wallet `account_address` support, `cloid` idempotency, atomic entry + SL + TP (`bulk_orders` with `grouping="normalTpsl"`), strict `statuses` fill/error parsing, emergency flatten on partial/unprotected fill, on-exchange trailing SL modification, and `close_position_market()` / `cancel_order()`.
   - Ensure `execution_mode_override=PAPER` can never hit live venue clients; enforce startup validation rejecting live modes with missing/zero keys or wallet addresses.
2. **Polymarket Live CLOB Signing, Exit & Redemption Engine (`CRIT-02`):**
   - Add `POLYMARKET_SIGNATURE_TYPE` (`0`/`1`/`2`), `neg_risk` EIP-712 options, persistent authenticated `ClobClient` session, strict order-response + fill-status polling, live `SELL` exit orders, `cancel_order()`, and market resolution/settlement monitoring.
3. **True Exchange-to-SQLite Reconciliation & Crash Recovery (`CRIT-01`, `CRIT-02`, `CRIT-12`, `HIGH-02`):**
   - Reconcile SQLite `trades` and `account_ledger` every 60s against real Hyperliquid `clearinghouseState` / `openOrders` / `userFills` and Polymarket positions/open orders, alerting immediately on drift or orphaned orders.
   - Persist `SEMI_AUTO` pending approvals in SQLite with a strict 5-minute TTL and full Gate 3 / live-price / circuit-breaker re-validation before order dispatch.
   - Wire Rule 2 Circuit Breaker and Telegram `/halt` to actively cancel all resting venue orders and flatten live exposure on-exchange.
4. **Capital Allocation, Architecture & Supply-Chain Hardening (`MED-01`, `MED-05`, `MED-07`, `LOW-01`, `LOW-02`):**
   - Enforce the 70% Hyperliquid / 30% Polymarket capital allocation caps dynamically in Gate 3.
   - Resolve Clean Architecture violations (move audit exporter into `src/infrastructure/db/`, align domain protocols), pin all Python dependencies in a verified lockfile, remove `pandas`, and run full live-SDK mocked + testnet integration tests.
