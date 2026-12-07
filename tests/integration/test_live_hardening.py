import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List
import httpx
import pytest

from main import BoltEngineOrchestrator
from src.config.settings import Settings
from src.domain.dtos import AIVerificationResultDTO, MarketAnomalyDTO
from src.domain.enums import ExecutionMode, OrderStatus, SignalDirection, VenueType


def _make_live_settings(db_path: Path, mode: ExecutionMode) -> Settings:
    return Settings(
        _env_file=None,  # type: ignore[call-arg]
        EXECUTION_MODE=mode,
        PAPER_INITIAL_EQUITY_USD=Decimal("100.00"),
        SQLITE_DB_PATH=str(db_path),
        XAI_API_KEY="xai-live-test-key",
        GEMINI_API_KEY="gemini-live-test-key",
        TELEGRAM_BOT_TOKEN="123456789:AAGLiveSecretTestToken",
        TELEGRAM_CHAT_ID="555001",
        TELEGRAM_ALLOWED_USER_ID="777001",
        HYPERLIQUID_WALLET_ADDRESS="0x1111111111111111111111111111111111111111",
        HYPERLIQUID_PRIVATE_KEY="0x" + "11" * 32,
        POLYMARKET_FUNDER_ADDRESS="0x2222222222222222222222222222222222222222",
        POLYMARKET_PRIVATE_KEY="0x" + "22" * 32,
        POLYMARKET_SIGNATURE_TYPE=1,
        ENABLE_POLYMARKET=True,
        PARTIAL_TP_MIN_NOTIONAL_USD=Decimal("999.00"),
    )


def _sample_hl_anomaly(
    anomaly_id: str,
    symbol: str = "SOL",
    price: Decimal = Decimal("100.0"),
    atr: Decimal = Decimal("1.5"),
    now: datetime | None = None,
) -> MarketAnomalyDTO:
    return MarketAnomalyDTO(
        anomaly_id=anomaly_id,
        timestamp_utc=now or datetime(2026, 11, 19, 10, 0, 0, tzinfo=timezone.utc),
        venue=VenueType.HYPERLIQUID,
        symbol_or_market_id=symbol,
        asset_name_or_question=f"{symbol} Hyperliquid Perpetuals",
        sz_decimals=2,
        tick_size=Decimal("0.01"),
        sz_decimals_or_tick=Decimal("0.01"),
        current_price=price,
        rvol_ratio=3.5,
        oi_delta_1h_pct=0.09,
        funding_rate_hourly=0.00001,
        vwap_distance_pct=0.02,
        btc_1h_return_pct=0.01,
        atr_14=atr,
        bid_ask_spread=Decimal("0.01"),
        proposed_direction=SignalDirection.LONG,
    )


def _sample_pm_anomaly(
    anomaly_id: str,
    market_id: str = "mkt-live-500",
    yes_tok: str = "yes-tok-500",
    no_tok: str = "no-tok-500",
    neg_risk: bool = True,
    now: datetime | None = None,
    question: str = "Will US CPI print under 2.5% tomorrow?",
) -> MarketAnomalyDTO:
    return MarketAnomalyDTO(
        anomaly_id=anomaly_id,
        timestamp_utc=now or datetime(2026, 11, 19, 10, 0, 0, tzinfo=timezone.utc),
        venue=VenueType.POLYMARKET,
        symbol_or_market_id=market_id,
        asset_name_or_question=question,
        target_token_id=yes_tok,
        no_token_id=no_tok,
        tick_size=Decimal("0.01"),
        sz_decimals_or_tick=Decimal("0.01"),
        current_price=Decimal("0.40"),
        rvol_ratio=2.5,
        hours_to_resolution=18.0,
        market_volume_usd=Decimal("120000"),
        neg_risk=neg_risk,
        bid_ask_spread=Decimal("0.01"),
        proposed_direction=SignalDirection.BUY_YES,
    )


def _sample_verification(anomaly_id: str, prob: float = 0.72) -> AIVerificationResultDTO:
    return AIVerificationResultDTO(
        anomaly_id=anomaly_id,
        primary_catalyst_summary="Verified institutional catalyst",
        source_timestamps_verified=True,
        bull_thesis_score=90,
        red_team_flaws_detected=[],
        red_team_veto=False,
        red_team_penalty=4,
        estimated_win_probability=prob,
        final_confidence_score=86,
    )


class _IntegrationMockExchange:
    def __init__(self, fail_close: bool = False) -> None:
        self.fail_close = fail_close
        self.next_oid = 4000
        self.leverage_calls: List[tuple[int, str, bool]] = []
        self.bulk_calls: List[tuple[List[Dict[str, Any]], str]] = []
        self.order_calls: List[tuple[Any, ...]] = []
        self.cancel_calls: List[tuple[str, int]] = []

    def update_leverage(self, leverage: int, name: str, is_cross: bool = True) -> Dict[str, Any]:
        self.leverage_calls.append((leverage, name, is_cross))
        return {"status": "ok"}

    def bulk_orders(
        self,
        order_requests: List[Dict[str, Any]],
        grouping: str = "na",
    ) -> Dict[str, Any]:
        self.bulk_calls.append((order_requests, grouping))
        entry = order_requests[0]
        e_oid = self.next_oid + 1
        sl_oid = self.next_oid + 2
        tp_oid = self.next_oid + 3
        self.next_oid += 10
        return {
            "status": "ok",
            "response": {
                "type": "order",
                "data": {
                    "statuses": [
                        {
                            "filled": {
                                "totalSz": str(entry["sz"]),
                                "avgPx": str(entry["limit_px"]),
                                "oid": e_oid,
                            }
                        },
                        {"resting": {"oid": sl_oid}},
                        {"resting": {"oid": tp_oid}},
                    ]
                },
            },
        }

    def order(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        self.order_calls.append(args)
        order_type = args[4]
        self.next_oid += 1
        if "trigger" in order_type:
            return {
                "status": "ok",
                "response": {
                    "type": "order",
                    "data": {"statuses": [{"resting": {"oid": self.next_oid}}]},
                },
            }
        if self.fail_close:
            return {
                "status": "ok",
                "response": {
                    "type": "order",
                    "data": {"statuses": [{"error": "Simulated exchange close failure"}]},
                },
            }
        return {
            "status": "ok",
            "response": {
                "type": "order",
                "data": {
                    "statuses": [
                        {
                            "filled": {
                                "totalSz": str(args[2]),
                                "avgPx": str(args[3]),
                                "oid": self.next_oid,
                            }
                        }
                    ]
                },
            },
        }

    def cancel(self, name: str, oid: int) -> Dict[str, Any]:
        self.cancel_calls.append((name, oid))
        return {"status": "ok", "response": {"type": "cancel", "data": {"statuses": ["success"]}}}


class _IntegrationMockClob:
    def __init__(self) -> None:
        self.next_oid = 1
        self.created: List[tuple[Any, Any]] = []
        self.cancelled: List[str] = []
        self.cancel_all_calls: int = 0

    def create_order(self, order_args: Any, options: Any = None) -> Dict[str, Any]:
        self.created.append((order_args, options))
        return {"args": order_args, "options": options}

    def post_order(self, signed_order: Any, order_type: Any) -> Dict[str, Any]:
        oid = f"clob-oid-{self.next_oid}"
        self.next_oid += 1
        return {
            "success": True,
            "orderID": oid,
            "status": "matched",
            "size_matched": str(signed_order["args"].size),
        }

    def get_order(self, order_id: str) -> Dict[str, Any]:
        return {"id": order_id, "status": "matched", "size_matched": "10.00"}

    def cancel(self, order_id: str) -> Dict[str, Any]:
        self.cancelled.append(order_id)
        return {"canceled": [order_id]}

    def cancel_all(self) -> Dict[str, Any]:
        self.cancel_all_calls += 1
        return {"canceled": "all"}

    def get_orders(self) -> List[Dict[str, Any]]:
        return []


@pytest.mark.asyncio
async def test_semi_auto_persistence_ttl_expiry_and_price_drift_revalidation(
    tmp_path: Path,
) -> None:
    """
    HIGH-02 & CRIT-01 integration test:
    1. SEMI_AUTO proposals persist in SQLite `pending_approvals` across container restart.
    2. Approvals past 5-minute TTL are rejected as EXPIRED.
    3. Approvals with >1.5% live price drift are rejected as REJECTED.
    4. Valid approval within TTL and <=1.5% drift executes atomic HL bracket & persists exchange OIDs.
    """
    db_path = tmp_path / "semi_auto_persist.db"
    settings = _make_live_settings(db_path, ExecutionMode.SEMI_AUTO)
    now_utc = datetime.now(timezone.utc)

    current_sol_px = {"mid": "100.0"}

    def hl_info_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=[
                {"universe": [{"name": "SOL", "szDecimals": 2, "maxLeverage": 20}]},
                [
                    {
                        "dayNtlVlm": "50000000",
                        "funding": "0.00001",
                        "openInterest": "100000",
                        "markPx": current_sol_px["mid"],
                        "midPx": current_sol_px["mid"],
                        "oraclePx": current_sol_px["mid"],
                        "prevDayPx": "100.0",
                    }
                ],
            ],
        )

    def tg_ok_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True})

    # Container session 1: queue proposals in SQLite
    orch1 = BoltEngineOrchestrator(settings=settings)
    await orch1.initialize()
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(tg_ok_handler)) as tg_http:
            orch1.telegram_c2._client = tg_http
            orch1.telegram_c2._external_client = True

            anom1 = _sample_hl_anomaly("anom-semi-ttl", now=now_utc)
            verif1 = _sample_verification("anom-semi-ttl")
            await orch1.anomaly_repo.save_anomaly(anom1, passed_gate2=True)
            ord1 = await orch1.gate3.evaluate_and_size(anom1, verif1, now_utc=now_utc)
            assert ord1 is not None
            await orch1.telegram_c2.queue_semi_auto_order(anom1, verif1, ord1, now_utc=now_utc)

            anom2 = _sample_hl_anomaly("anom-semi-drift", now=now_utc)
            verif2 = _sample_verification("anom-semi-drift")
            await orch1.anomaly_repo.save_anomaly(anom2, passed_gate2=True)
            ord2 = await orch1.gate3.evaluate_and_size(anom2, verif2, now_utc=now_utc)
            assert ord2 is not None
            await orch1.telegram_c2.queue_semi_auto_order(anom2, verif2, ord2, now_utc=now_utc)

            anom3 = _sample_hl_anomaly("anom-semi-good", now=now_utc)
            verif3 = _sample_verification("anom-semi-good")
            await orch1.anomaly_repo.save_anomaly(anom3, passed_gate2=True)
            ord3 = await orch1.gate3.evaluate_and_size(anom3, verif3, now_utc=now_utc)
            assert ord3 is not None
            await orch1.telegram_c2.queue_semi_auto_order(anom3, verif3, ord3, now_utc=now_utc)
    finally:
        await orch1.shutdown()

    # Container session 2 (fresh restart, empty in-memory dicts, loading from SQLite!)
    mock_ex = _IntegrationMockExchange()
    orch2 = BoltEngineOrchestrator(settings=settings)
    await orch2.initialize()
    try:
        async with (
            httpx.AsyncClient(transport=httpx.MockTransport(tg_ok_handler)) as tg_http,
            httpx.AsyncClient(transport=httpx.MockTransport(hl_info_handler)) as hl_http,
        ):
            orch2.telegram_c2._client = tg_http
            orch2.telegram_c2._external_client = True
            orch2.hl_client._client = hl_http
            orch2.hl_client._external_client = True
            orch2.hl_client._exchange = mock_ex
            orch2.hl_client._external_exchange = True

            # 1. Approve ord1 after 6 minutes (> 5m TTL) -> MUST REJECT AS EXPIRED
            res_exp = await orch2.telegram_c2.handle_callback_query(
                f"APPROVE:{ord1.order_id}",
                chat_id="555001",
                user_id="777001",
                now_utc=now_utc + timedelta(minutes=6),
            )
            assert "Expired SEMI_AUTO order" in res_exp
            assert len(mock_ex.bulk_calls) == 0
            p1 = await orch2.pending_approval_repo.get_pending(ord1.order_id)
            assert p1 is not None and p1.status == "EXPIRED"

            # 2. Approve ord2 within TTL, but SOL drifted to $103.50 (+3.5% > 1.5%) -> MUST REJECT
            current_sol_px["mid"] = "103.50"
            res_drift = await orch2.telegram_c2.handle_callback_query(
                f"APPROVE:{ord2.order_id}",
                chat_id="555001",
                user_id="777001",
                now_utc=now_utc + timedelta(minutes=2),
            )
            assert "Live price drift" in res_drift
            assert len(mock_ex.bulk_calls) == 0
            p2 = await orch2.pending_approval_repo.get_pending(ord2.order_id)
            assert p2 is not None and p2.status == "REJECTED"

            # 3. Approve ord3 within TTL and within 1.5% drift ($100.80 = +0.8%) -> EXECUTES LIVE BRACKET
            current_sol_px["mid"] = "100.80"
            res_ok = await orch2.telegram_c2.handle_callback_query(
                f"APPROVE:{ord3.order_id}",
                chat_id="555001",
                user_id="777001",
                now_utc=now_utc + timedelta(minutes=3),
            )
            assert "Approved and executed" in res_ok
            assert len(mock_ex.bulk_calls) == 1
            persisted = await orch2.trade_repo.get_trade(ord3.order_id)
            assert persisted is not None
            assert persisted.status == OrderStatus.OPEN
            assert persisted.exchange_order_id == "4001"
            assert persisted.sl_order_id == "4002"
            assert persisted.tp_order_id == "4003"
            assert persisted.cloid is not None and persisted.cloid.startswith("0x")
            assert persisted.filled_units == ord3.position_size_units
            p3 = await orch2.pending_approval_repo.get_pending(ord3.order_id)
            assert p3 is not None and p3.status == "APPROVED"
    finally:
        await orch2.shutdown()


@pytest.mark.asyncio
async def test_live_hyperliquid_trailing_reconcile_and_polymarket_sell_and_resolution(
    tmp_path: Path,
) -> None:
    """
    CRIT-01 & CRIT-02 integration test:
    - Live HL trade upgrades on-exchange SL trigger at +1.25R breakeven and updates `sl_order_id`.
    - Live HL trade reconciles exchange flat state (`clearinghouseState` + `userFills`), cancels orphan trigger, and settles ledger.
    - Live Polymarket `neg_risk=True` trade executes `SELL` on TP hit, and a second trade settles on Gamma `closed=True`.
    """
    db_path = tmp_path / "live_reconcile.db"
    settings = _make_live_settings(db_path, ExecutionMode.FULL_AUTO)
    now_utc = datetime(2026, 11, 19, 11, 0, 0, tzinfo=timezone.utc)

    hl_state_ctl: Dict[str, Any] = {
        "mid": "100.0",
        "positions": [{"position": {"coin": "SOL", "szi": "0.55", "entryPx": "100.0"}}],
        "open_orders": [{"coin": "SOL", "oid": 4002}, {"coin": "SOL", "oid": 4003}],
        "fills": [],
    }
    pm_state_ctl: Dict[str, Any] = {
        "midpoints": {"yes-tok-500": "0.80", "yes-tok-501": "0.50"},
        "resolved": {},
        "positions": [
            {"asset": "yes-tok-500", "size": "12.50"},
            {"asset": "yes-tok-501", "size": "12.50"},
        ],
    }

    def hl_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        req_type = body.get("type")
        if req_type == "metaAndAssetCtxs":
            return httpx.Response(
                200,
                json=[
                    {"universe": [{"name": "SOL", "szDecimals": 2, "maxLeverage": 20}]},
                    [
                        {
                            "dayNtlVlm": "50000000",
                            "funding": "0.00001",
                            "openInterest": "100000",
                            "markPx": hl_state_ctl["mid"],
                            "midPx": hl_state_ctl["mid"],
                            "oraclePx": hl_state_ctl["mid"],
                            "prevDayPx": "100.0",
                        }
                    ],
                ],
            )
        if req_type == "clearinghouseState":
            return httpx.Response(200, json={"assetPositions": hl_state_ctl["positions"]})
        if req_type == "openOrders":
            return httpx.Response(200, json=hl_state_ctl["open_orders"])
        if req_type in ("userFills", "userFillsByTime"):
            return httpx.Response(200, json=hl_state_ctl["fills"])
        return httpx.Response(404)

    def pm_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/book" in url:
            return httpx.Response(
                200,
                json={
                    "bids": [{"price": "0.79", "size": "50"}],
                    "asks": [{"price": "0.40", "size": "50"}],
                },
            )
        if url.endswith("/midpoints"):
            return httpx.Response(200, json=pm_state_ctl["midpoints"])
        if "/positions" in url:
            return httpx.Response(200, json=pm_state_ctl["positions"])
        for mid, payload in pm_state_ctl["resolved"].items():
            if f"/markets/{mid}" in url:
                return httpx.Response(200, json=payload)
        if "/markets/" in url:
            return httpx.Response(200, json={"closed": False, "outcomes": '["Yes","No"]', "outcomePrices": '["0.50","0.50"]'})
        return httpx.Response(404)

    def tg_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True})

    mock_ex = _IntegrationMockExchange()
    mock_clob = _IntegrationMockClob()
    orch = BoltEngineOrchestrator(settings=settings)
    await orch.initialize()
    try:
        async with (
            httpx.AsyncClient(transport=httpx.MockTransport(hl_handler)) as hl_http,
            httpx.AsyncClient(transport=httpx.MockTransport(pm_handler)) as pm_http,
            httpx.AsyncClient(transport=httpx.MockTransport(tg_handler)) as tg_http,
        ):
            orch.hl_client._client = hl_http
            orch.hl_client._external_client = True
            orch.hl_client._exchange = mock_ex
            orch.hl_client._external_exchange = True

            orch.pm_client._client = pm_http
            orch.pm_client._external_client = True
            orch.pm_client._clob_client = mock_clob
            orch.pm_client._external_clob_client = True

            orch.telegram_c2._client = tg_http
            orch.telegram_c2._external_client = True

            # Open live HL trade
            hl_anom = _sample_hl_anomaly("anom-hl-rec-1", now=now_utc)
            hl_verif = _sample_verification("anom-hl-rec-1", prob=0.72)
            await orch.anomaly_repo.save_anomaly(hl_anom, passed_gate2=True)
            hl_ord = await orch.gate3.evaluate_and_size(hl_anom, hl_verif, now_utc=now_utc)
            assert hl_ord is not None
            hl_trade = await orch.portfolio.execute_approved_order(hl_ord, hl_verif, now_utc=now_utc)
            assert hl_trade.sl_order_id == "4002"
            assert hl_trade.tp_order_id == "4003"

            # Open live PM trade 1 (neg_risk=True, prob=0.62 -> edge=0.22 -> TP=0.58, R:R=0.60; midpoint 0.80 triggers live SELL)
            pm_anom1 = _sample_pm_anomaly("anom-pm-rec-1", market_id="mkt-live-500", yes_tok="yes-tok-500", no_tok="no-tok-500", neg_risk=True, now=now_utc)
            pm_verif1 = _sample_verification("anom-pm-rec-1", prob=0.62)
            await orch.anomaly_repo.save_anomaly(pm_anom1, passed_gate2=True)
            pm_ord1 = await orch.gate3.evaluate_and_size(pm_anom1, pm_verif1, now_utc=now_utc)
            assert pm_ord1 is not None
            pm_trade1 = await orch.portfolio.execute_approved_order(pm_ord1, pm_verif1, now_utc=now_utc)
            assert pm_trade1.neg_risk is True

            # Open live PM trade 2 (distinct theme so Rule A theme lock allows concurrent PM positions)
            pm_anom2 = _sample_pm_anomaly(
                "anom-pm-rec-2",
                market_id="mkt-live-501",
                yes_tok="yes-tok-501",
                no_tok="no-tok-501",
                neg_risk=False,
                now=now_utc,
                question="Will Senate pass the energy bill before Friday?",
            ).model_copy(update={"current_price": Decimal("0.30")})
            pm_verif2 = _sample_verification("anom-pm-rec-2", prob=0.75)
            await orch.anomaly_repo.save_anomaly(pm_anom2, passed_gate2=True)
            pm_ord2 = await orch.gate3.evaluate_and_size(pm_anom2, pm_verif2, now_utc=now_utc)
            assert pm_ord2 is not None
            pm_trade2 = await orch.portfolio.execute_approved_order(pm_ord2, pm_verif2, now_utc=now_utc)

            # Reconcile tick 1:
            # - Move SOL to $105.5 (+5.15 from 100.35 avg_px >= +1.25 * 3.6 = +4.50, below TP $107.2) -> live replace_stop_loss_trigger!
            # - PM trade 1 midpoint 0.80 >= TP -> live SELL order with neg_risk=True!
            # - PM trade 2 resolves YES on Gamma -> settles at $1.00!
            hl_state_ctl["mid"] = "105.5"
            pm_state_ctl["resolved"]["mkt-live-501"] = {
                "id": "mkt-live-501",
                "closed": True,
                "outcomes": '["Yes","No"]',
                "outcomePrices": '["1.00","0.00"]',
            }
            await orch.reconcile_positions_once()

            hl_after_be = await orch.trade_repo.get_trade(hl_trade.order_id)
            assert hl_after_be is not None
            assert hl_after_be.trailing_be_activated is True
            assert hl_after_be.stop_loss_price > Decimal("100.0")
            assert hl_after_be.sl_order_id != "4002"
            assert ("SOL", 4002) in mock_ex.cancel_calls

            pm1_closed = await orch.trade_repo.get_trade(pm_trade1.order_id)
            assert pm1_closed is not None and pm1_closed.status == OrderStatus.CLOSED_TP
            sell_calls = [c for c in mock_clob.created if c[0].side == "SELL"]
            assert len(sell_calls) == 1
            assert sell_calls[0][0].token_id == "yes-tok-500"
            assert sell_calls[0][1].neg_risk is True

            pm2_closed = await orch.trade_repo.get_trade(pm_trade2.order_id)
            assert pm2_closed is not None
            assert pm2_closed.status == OrderStatus.CLOSED_TP
            assert pm2_closed.close_reason == "MARKET_RESOLVED_YES"
            assert pm2_closed.exit_price == Decimal("1.00")

            # Reconcile tick 2: Hyperliquid TP fills on-exchange -> clearinghouseState is flat,
            # userFills reports closing fill, and orphan BE SL trigger is still in openOrders!
            new_sl_oid = int(hl_after_be.sl_order_id or "0")
            hl_state_ctl["positions"] = []
            hl_state_ctl["open_orders"] = [{"coin": "SOL", "oid": new_sl_oid}]
            hl_state_ctl["fills"] = [
                {
                    "coin": "SOL",
                    "px": "109.6",
                    "sz": str(hl_after_be.position_size_units),
                    "side": "A",
                    "time": int((now_utc + timedelta(minutes=20)).timestamp() * 1000),
                    "closedPnl": "3.96",
                    "fee": "0.021",
                }
            ]
            await orch.reconcile_positions_once()

            hl_final = await orch.trade_repo.get_trade(hl_trade.order_id)
            assert hl_final is not None
            assert hl_final.status == OrderStatus.CLOSED_TP
            assert hl_final.exit_price == Decimal("109.6")
            assert ("SOL", new_sl_oid) in mock_ex.cancel_calls
            assert (await orch.ledger_repo.get_ledger()).locked_margin_usd == Decimal("0.000000")
    finally:
        await orch.shutdown()


@pytest.mark.asyncio
async def test_live_halt_and_rule2_drawdown_cancel_orders_and_flatten_exposure(
    tmp_path: Path,
) -> None:
    """
    CRIT-12 live integration test:
    1. Authorized `/halt` cancels all resting HL/PM orders, flattens live HL & PM positions,
       and unlocks margin cleanly.
    2. Circuit Breaker Rule 2 (-5% unrealized drawdown) actively cancels resting orders and
       flattens live HL exposure.
    3. Safety invariant: if live flatten fails on exchange, trade stays OPEN in SQLite.
    """
    db_path = tmp_path / "live_halt.db"
    settings = _make_live_settings(db_path, ExecutionMode.FULL_AUTO)
    now_utc = datetime(2026, 11, 19, 12, 0, 0, tzinfo=timezone.utc)

    hl_mid = {"SOL": "98.0", "ETH": "2800.0"}

    def hl_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        req_type = body.get("type")
        if req_type == "metaAndAssetCtxs":
            return httpx.Response(
                200,
                json=[
                    {
                        "universe": [
                            {"name": "SOL", "szDecimals": 2, "maxLeverage": 20},
                            {"name": "ETH", "szDecimals": 4, "maxLeverage": 20},
                        ]
                    },
                    [
                        {
                            "dayNtlVlm": "50000000",
                            "funding": "0.00001",
                            "openInterest": "100000",
                            "markPx": hl_mid["SOL"],
                            "midPx": hl_mid["SOL"],
                            "oraclePx": hl_mid["SOL"],
                            "prevDayPx": "100.0",
                        },
                        {
                            "dayNtlVlm": "80000000",
                            "funding": "0.00001",
                            "openInterest": "100000",
                            "markPx": hl_mid["ETH"],
                            "midPx": hl_mid["ETH"],
                            "oraclePx": hl_mid["ETH"],
                            "prevDayPx": "3000.0",
                        },
                    ],
                ],
            )
        if req_type == "openOrders":
            return httpx.Response(200, json=[{"coin": "SOL", "oid": 4002}, {"coin": "SOL", "oid": 4003}])
        if req_type == "clearinghouseState":
            return httpx.Response(200, json={"assetPositions": []})
        if req_type in ("userFills", "userFillsByTime"):
            return httpx.Response(200, json=[])
        return httpx.Response(404)

    def pm_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/book" in url:
            return httpx.Response(
                200,
                json={
                    "bids": [{"price": "0.38", "size": "50"}],
                    "asks": [{"price": "0.40", "size": "50"}],
                },
            )
        if url.endswith("/midpoints"):
            return httpx.Response(200, json={"yes-tok-500": "0.38"})
        return httpx.Response(200, json=[])

    def tg_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True})

    mock_ex = _IntegrationMockExchange()
    mock_clob = _IntegrationMockClob()
    orch = BoltEngineOrchestrator(settings=settings)
    await orch.initialize()
    try:
        async with (
            httpx.AsyncClient(transport=httpx.MockTransport(hl_handler)) as hl_http,
            httpx.AsyncClient(transport=httpx.MockTransport(pm_handler)) as pm_http,
            httpx.AsyncClient(transport=httpx.MockTransport(tg_handler)) as tg_http,
        ):
            orch.hl_client._client = hl_http
            orch.hl_client._external_client = True
            orch.hl_client._exchange = mock_ex
            orch.hl_client._external_exchange = True

            orch.pm_client._client = pm_http
            orch.pm_client._external_client = True
            orch.pm_client._clob_client = mock_clob
            orch.pm_client._external_clob_client = True

            orch.telegram_c2._client = tg_http
            orch.telegram_c2._external_client = True

            # Open live HL + live PM trades
            hl_anom = _sample_hl_anomaly("anom-halt-hl", symbol="SOL", now=now_utc)
            hl_verif = _sample_verification("anom-halt-hl")
            await orch.anomaly_repo.save_anomaly(hl_anom, passed_gate2=True)
            hl_ord = await orch.gate3.evaluate_and_size(hl_anom, hl_verif, now_utc=now_utc)
            assert hl_ord is not None
            await orch.portfolio.execute_approved_order(hl_ord, hl_verif, now_utc=now_utc)

            pm_anom = _sample_pm_anomaly("anom-halt-pm", now=now_utc)
            pm_verif = _sample_verification("anom-halt-pm", prob=0.75)
            await orch.anomaly_repo.save_anomaly(pm_anom, passed_gate2=True)
            pm_ord = await orch.gate3.evaluate_and_size(pm_anom, pm_verif, now_utc=now_utc)
            assert pm_ord is not None
            await orch.portfolio.execute_approved_order(pm_ord, pm_verif, now_utc=now_utc)

            # 1. Trigger authorized Telegram /halt -> cancels all orders & flattens BOTH venues!
            halt_msg = await orch.telegram_c2.handle_command(
                "/halt",
                now_utc=now_utc + timedelta(minutes=5),
                chat_id="555001",
                user_id="777001",
            )
            assert "EMERGENCY HALT ACTIVATED" in halt_msg
            assert ("SOL", 4002) in mock_ex.cancel_calls
            assert ("SOL", 4003) in mock_ex.cancel_calls
            assert mock_clob.cancel_all_calls == 1
            # HL reduce-only IOC market close dispatched + PM SELL dispatched
            assert any(call[0] == "SOL" and call[5] is True for call in mock_ex.order_calls)
            assert any(c[0].side == "SELL" and c[0].token_id == "yes-tok-500" for c in mock_clob.created)
            assert len(await orch.trade_repo.list_open_trades()) == 0
            assert (await orch.ledger_repo.get_ledger()).locked_margin_usd == Decimal("0.000000")

            # 2. Reset circuit breaker for Rule 2 test + verify unflattened safety invariant
            rs = await orch.risk_state_repo.get_or_init_risk_state(now_utc=now_utc)
            await orch.risk_state_repo.save_risk_state(
                rs.model_copy(update={"circuit_breaker_until_utc": None, "circuit_breaker_reason": ""})
            )

            # Open live ETH trade and override to wide SL ($3000 -> SL $2640) so $2800 tests unrealized drawdown before SL
            eth_anom = _sample_hl_anomaly(
                "anom-rule2-eth",
                symbol="ETH",
                price=Decimal("3000.0"),
                atr=Decimal("45.0"),
                now=now_utc + timedelta(minutes=10),
            ).model_copy(update={"sz_decimals": 4})
            eth_verif = _sample_verification("anom-rule2-eth")
            await orch.anomaly_repo.save_anomaly(eth_anom, passed_gate2=True)
            eth_ord = (
                await orch.gate3.evaluate_and_size(
                    eth_anom, eth_verif, now_utc=now_utc + timedelta(minutes=10)
                )
            )
            assert eth_ord is not None
            # Size up to $70 notional (0.0250 ETH) with SL $2640 so -$200 drop = -$5.00 unrealized <= -5%!
            big_eth = eth_ord.model_copy(
                update={
                    "position_size_usd": Decimal("70.00"),
                    "position_size_units": Decimal("0.0250"),
                    "stop_loss_price": Decimal("2640.0"),
                }
            )
            await orch.portfolio.execute_approved_order(
                big_eth, eth_verif, now_utc=now_utc + timedelta(minutes=10)
            )

            # Safety invariant: if live exchange close fails during emergency halt, trade STAYS OPEN!
            mock_ex.fail_close = True
            closed_cnt = await orch.portfolio.emergency_halt_and_cancel(
                now_utc=now_utc + timedelta(minutes=12),
                reason="TEST_FAILED_FLATTEN",
                live_prices={"ETH": Decimal("2800.0")},
            )
            assert closed_cnt == 0
            still_open = await orch.trade_repo.list_open_trades()
            assert len(still_open) == 1
            assert still_open[0].symbol_or_market_id == "ETH"

            # Now allow close to succeed and trip Rule 2 drawdown (<= -8.0%) via check_circuit_breaker!
            mock_ex.fail_close = False
            orch._latest_live_prices = {"ETH": Decimal("2760.0")}
            cb2 = await orch.gate3.check_circuit_breaker(
                unrealized_pnl_usd=Decimal("-8.00"),
                now_utc=now_utc + timedelta(minutes=15),
            )
            assert cb2.is_active is True
            assert "Daily drawdown" in cb2.reason
            assert any(call[0] == "ETH" and call[5] is True for call in mock_ex.order_calls)
            assert len(await orch.trade_repo.list_open_trades()) == 0
    finally:
        await orch.shutdown()


@pytest.mark.asyncio
async def test_v112_live_hl_multifill_orphan_sz_decimals_missing_sl_rehedge_and_pm_unfilled_sell(
    tmp_path: Path,
) -> None:
    """
    HIGH-03 & CRIT-02 v1.1.2 integration regression:
    1. Missing live SL trigger in openOrders triggers urgent Telegram alert AND immediately re-hedges
       a protective SL trigger, persisting the restored sl_order_id in SQLite.
    2. Multi-fill HL closing aggregation sums closedPnl, sums fee, and computes size-weighted avg exit_px.
    3. Unfilled live Polymarket SELL exit keeps the trade OPEN in SQLite (never marks closed).
    4. Live /halt orphan HL sweep looks up real per-coin sz_decimals (BTC=5, DOGE=0) from metaAndAssetCtxs.
    """
    db_path = tmp_path / "v112_live_hardening.db"
    settings = _make_live_settings(db_path, ExecutionMode.FULL_AUTO)
    now_utc = datetime.now(timezone.utc) - timedelta(minutes=15)

    hl_ctl: Dict[str, Any] = {
        "mid": "100.0",
        "positions": [{"position": {"coin": "SOL", "szi": "0.55", "entryPx": "100.35"}}],
        "open_orders": [{"coin": "SOL", "oid": 4003}],  # SL oid 4002 MISSING!
        "fills": [],
    }
    pm_ctl: Dict[str, Any] = {
        "midpoints": {"yes-tok-500": "0.80"},
        "positions": [{"asset": "yes-tok-500", "size": "12.50"}],
    }
    tg_messages: List[str] = []

    def hl_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        req_type = body.get("type")
        if req_type == "metaAndAssetCtxs":
            return httpx.Response(
                200,
                json=[
                    {
                        "universe": [
                            {"name": "SOL", "szDecimals": 2, "maxLeverage": 20},
                            {"name": "BTC", "szDecimals": 5, "maxLeverage": 50},
                            {"name": "DOGE", "szDecimals": 0, "maxLeverage": 20},
                        ]
                    },
                    [
                        {
                            "dayNtlVlm": "50000000",
                            "funding": "0.00001",
                            "openInterest": "100000",
                            "markPx": hl_ctl["mid"],
                            "midPx": hl_ctl["mid"],
                            "oraclePx": hl_ctl["mid"],
                            "prevDayPx": "100.0",
                        },
                        {
                            "dayNtlVlm": "500000000",
                            "funding": "0.00001",
                            "openInterest": "50000",
                            "markPx": "90000.0",
                            "midPx": "90000.0",
                            "oraclePx": "90000.0",
                            "prevDayPx": "89000.0",
                        },
                        {
                            "dayNtlVlm": "100000000",
                            "funding": "0.00001",
                            "openInterest": "5000000",
                            "markPx": "0.25",
                            "midPx": "0.25",
                            "oraclePx": "0.25",
                            "prevDayPx": "0.24",
                        },
                    ],
                ],
            )
        if req_type == "clearinghouseState":
            return httpx.Response(200, json={"assetPositions": hl_ctl["positions"]})
        if req_type == "openOrders":
            return httpx.Response(200, json=hl_ctl["open_orders"])
        if req_type in ("userFills", "userFillsByTime"):
            return httpx.Response(200, json=hl_ctl["fills"])
        return httpx.Response(404)

    def pm_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/book" in url:
            return httpx.Response(
                200,
                json={
                    "bids": [{"price": "0.79", "size": "50"}],
                    "asks": [{"price": "0.40", "size": "50"}],
                },
            )
        if url.endswith("/midpoints"):
            return httpx.Response(200, json=pm_ctl["midpoints"])
        if "/positions" in url:
            return httpx.Response(200, json=pm_ctl["positions"])
        if "/markets/" in url:
            return httpx.Response(
                200,
                json={"closed": False, "outcomes": '["Yes","No"]', "outcomePrices": '["0.80","0.20"]'},
            )
        return httpx.Response(404)

    def tg_handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        if "text" in payload:
            tg_messages.append(str(payload["text"]))
        return httpx.Response(200, json={"ok": True})

    class _SellFailMockClob(_IntegrationMockClob):
        def __init__(self) -> None:
            super().__init__()
            self.fail_sell = False

        def post_order(self, signed_order: Any, order_type: Any) -> Dict[str, Any]:
            if self.fail_sell and signed_order["args"].side == "SELL":
                oid = f"clob-sell-unfilled-{self.next_oid}"
                self.next_oid += 1
                return {"success": True, "orderID": oid, "status": "live", "size_matched": "0"}
            return super().post_order(signed_order, order_type)

        def get_order(self, order_id: str) -> Dict[str, Any]:
            if order_id.startswith("clob-sell-unfilled-"):
                return {"id": order_id, "status": "live", "size_matched": "0"}
            return super().get_order(order_id)

    mock_ex = _IntegrationMockExchange()
    mock_clob = _SellFailMockClob()
    orch = BoltEngineOrchestrator(settings=settings)
    await orch.initialize()
    try:
        async with (
            httpx.AsyncClient(transport=httpx.MockTransport(hl_handler)) as hl_http,
            httpx.AsyncClient(transport=httpx.MockTransport(pm_handler)) as pm_http,
            httpx.AsyncClient(transport=httpx.MockTransport(tg_handler)) as tg_http,
        ):
            orch.hl_client._client = hl_http
            orch.hl_client._external_client = True
            orch.hl_client._exchange = mock_ex
            orch.hl_client._external_exchange = True

            orch.pm_client._client = pm_http
            orch.pm_client._external_client = True
            orch.pm_client._clob_client = mock_clob
            orch.pm_client._external_clob_client = True
            orch.pm_client._fill_poll_attempts = 1
            orch.pm_client._fill_poll_interval_sec = 0.0

            orch.telegram_c2._client = tg_http
            orch.telegram_c2._external_client = True

            # Open live HL SOL trade and live PM trade
            hl_anom = _sample_hl_anomaly("anom-v112-hl", symbol="SOL", now=now_utc)
            hl_verif = _sample_verification("anom-v112-hl", prob=0.72)
            await orch.anomaly_repo.save_anomaly(hl_anom, passed_gate2=True)
            hl_ord = await orch.gate3.evaluate_and_size(hl_anom, hl_verif, now_utc=now_utc)
            assert hl_ord is not None
            hl_trade = await orch.portfolio.execute_approved_order(hl_ord, hl_verif, now_utc=now_utc)
            assert hl_trade.sl_order_id == "4002"

            pm_anom = _sample_pm_anomaly("anom-v112-pm", now=now_utc)
            pm_verif = _sample_verification("anom-v112-pm", prob=0.62)
            await orch.anomaly_repo.save_anomaly(pm_anom, passed_gate2=True)
            pm_ord = await orch.gate3.evaluate_and_size(pm_anom, pm_verif, now_utc=now_utc)
            assert pm_ord is not None
            pm_trade = await orch.portfolio.execute_approved_order(pm_ord, pm_verif, now_utc=now_utc)

            # 1 & 3. Reconcile while HL SL oid 4002 is missing from openOrders AND PM SELL fails to fill
            mock_clob.fail_sell = True
            await orch.reconcile_positions_once()

            # Urgent Telegram alert sent + protective SL re-hedged & persisted!
            assert any("URGENT LIVE SL MISSING" in msg for msg in tg_messages)
            hl_rehedged = await orch.trade_repo.get_trade(hl_trade.order_id)
            assert hl_rehedged is not None
            assert hl_rehedged.status == OrderStatus.OPEN
            assert hl_rehedged.sl_order_id is not None and hl_rehedged.sl_order_id != "4002"

            # Unfilled PM SELL kept PM trade strictly OPEN in SQLite!
            pm_still_open = await orch.trade_repo.get_trade(pm_trade.order_id)
            assert pm_still_open is not None and pm_still_open.status == OrderStatus.OPEN

            # 2. Multi-fill HL close aggregation across 3 fills (0.20 @ 106.5, 0.20 @ 107.0, 0.15 @ 107.5)
            hl_ctl["positions"] = []
            hl_ctl["open_orders"] = []
            fill_base_ms = int((now_utc + timedelta(minutes=15)).timestamp() * 1000)
            hl_ctl["fills"] = [
                {
                    "coin": "SOL",
                    "px": "106.5",
                    "sz": "0.20",
                    "side": "A",
                    "time": fill_base_ms,
                    "closedPnl": "1.30",
                    "fee": "0.007455",
                },
                {
                    "coin": "SOL",
                    "px": "107.0",
                    "sz": "0.20",
                    "side": "A",
                    "time": fill_base_ms + 1000,
                    "closedPnl": "1.40",
                    "fee": "0.007490",
                },
                {
                    "coin": "SOL",
                    "px": "107.5",
                    "sz": "0.15",
                    "side": "A",
                    "time": fill_base_ms + 2000,
                    "closedPnl": "1.125",
                    "fee": "0.005644",
                },
            ]
            await orch.reconcile_positions_once()
            hl_closed = await orch.trade_repo.get_trade(hl_trade.order_id)
            assert hl_closed is not None
            assert hl_closed.status == OrderStatus.CLOSED_TP
            expected_avg_px = (
                Decimal("0.20") * Decimal("106.5")
                + Decimal("0.20") * Decimal("107.0")
                + Decimal("0.15") * Decimal("107.5")
            ) / Decimal("0.55")
            assert hl_closed.exit_price is not None
            assert float(hl_closed.exit_price) == pytest.approx(float(expected_avg_px), abs=1e-5)
            expected_exit_fee = Decimal("0.007455") + Decimal("0.007490") + Decimal("0.005644")
            expected_net_pnl = Decimal("3.825") - expected_exit_fee - hl_trade.fees_paid_usd
            assert float(hl_closed.realized_pnl_usd) == pytest.approx(float(expected_net_pnl), abs=1e-5)

            # 4. Live orphan HL sweep during /halt looks up real sz_decimals (BTC=5 -> 0.00118, DOGE=0 -> 142)
            mock_clob.fail_sell = False
            hl_ctl["positions"] = [
                {"position": {"coin": "BTC", "szi": "0.00118", "entryPx": "90000.0"}},
                {"position": {"coin": "DOGE", "szi": "-142", "entryPx": "0.25"}},
            ]
            before_orders = len(mock_ex.order_calls)
            await orch.portfolio.emergency_halt_and_cancel(
                now_utc=now_utc + timedelta(minutes=25),
                reason="TEST_ORPHAN_SZ_DECIMALS",
                live_prices={"BTC": Decimal("90000.0"), "DOGE": Decimal("0.25")},
            )
            orphan_calls = mock_ex.order_calls[before_orders:]
            btc_calls = [c for c in orphan_calls if c[0] == "BTC" and c[5] is True]
            doge_calls = [c for c in orphan_calls if c[0] == "DOGE" and c[5] is True]
            assert len(btc_calls) == 1
            assert btc_calls[0][1] is False  # closing LONG BTC by selling
            assert btc_calls[0][2] == pytest.approx(0.00118)
            assert len(doge_calls) == 1
            assert doge_calls[0][1] is True   # closing SHORT DOGE by buying
            assert doge_calls[0][2] == pytest.approx(142.0)
    finally:
        await orch.shutdown()


@pytest.mark.asyncio
async def test_v113_polymarket_partial_sell_decrement_and_empty_book_hl_orphan_alert(
    tmp_path: Path,
) -> None:
    """
    MED-NEW-01 regression:
    1. Partial live Polymarket SELL exit during reconcile persists remaining `filled_units`
       (`units - sold_units`) in SQLite before retrying, so the next cycle sells ONLY the unsold remainder.
    2. Partial live Polymarket SELL during `/halt` (`emergency_halt_and_cancel`) likewise persists
       remaining `filled_units` in SQLite so the retry sells only the remaining shares.
    3. When `open_trades` is empty in live mode, `reconcile_positions_once()` checks Hyperliquid
       `clearinghouseState` every 5 reconcile ticks and sends an urgent Telegram alert if an
       untracked orphan position exists.
    """
    db_path = tmp_path / "v113_partial_and_orphan.db"
    settings = _make_live_settings(db_path, ExecutionMode.FULL_AUTO)
    now_utc = datetime(2026, 11, 23, 12, 0, 0, tzinfo=timezone.utc)

    ch_calls = 0
    hl_orphan_positions: List[Dict[str, Any]] = []
    tg_messages: List[str] = []

    def hl_handler(request: httpx.Request) -> httpx.Response:
        nonlocal ch_calls
        body = json.loads(request.content.decode("utf-8"))
        req_type = body.get("type")
        if req_type == "clearinghouseState":
            ch_calls += 1
            return httpx.Response(200, json={"assetPositions": hl_orphan_positions})
        if req_type == "openOrders":
            return httpx.Response(200, json=[])
        if req_type == "metaAndAssetCtxs":
            return httpx.Response(
                200,
                json=[
                    {"universe": [{"name": "SOL", "szDecimals": 2, "maxLeverage": 20}]},
                    [
                        {
                            "dayNtlVlm": "50000000",
                            "funding": "0.00001",
                            "openInterest": "100000",
                            "markPx": "100.0",
                            "midPx": "100.0",
                            "oraclePx": "100.0",
                            "prevDayPx": "100.0",
                        }
                    ],
                ],
            )
        return httpx.Response(404)

    pm_midpoints: Dict[str, str] = {"yes-tok-500": "0.80", "yes-tok-502": "0.45"}
    pm_positions_state: List[Dict[str, Any]] = [
        {"asset": "yes-tok-500", "size": "12.50"},
        {"asset": "yes-tok-502", "size": "10.00"},
    ]

    def pm_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/book" in url:
            return httpx.Response(
                200,
                json={
                    "bids": [{"price": "0.78", "size": "50"}],
                    "asks": [{"price": "0.40", "size": "50"}],
                },
            )
        if url.endswith("/midpoints"):
            return httpx.Response(200, json=pm_midpoints)
        if "/positions" in url:
            return httpx.Response(200, json=pm_positions_state)
        if "/markets/" in url:
            return httpx.Response(
                200,
                json={"closed": False, "outcomes": '["Yes","No"]', "outcomePrices": '["0.50","0.50"]'},
            )
        return httpx.Response(404)

    def tg_handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        if "text" in payload:
            tg_messages.append(str(payload["text"]))
        return httpx.Response(200, json={"ok": True})

    class _PartialSellClob(_IntegrationMockClob):
        def __init__(self) -> None:
            super().__init__()
            self.sell_sizes_requested: List[float] = []
            self.next_sell_matched_override: float | None = None

        def post_order(self, signed_order: Any, order_type: Any) -> Dict[str, Any]:
            if signed_order["args"].side == "SELL":
                req_sz = float(signed_order["args"].size)
                self.sell_sizes_requested.append(req_sz)
                if self.next_sell_matched_override is not None:
                    matched = self.next_sell_matched_override
                    self.next_sell_matched_override = None
                    oid = f"clob-partial-sell-{self.next_oid}"
                    self.next_oid += 1
                    return {
                        "success": True,
                        "orderID": oid,
                        "status": "cancelled",
                        "size_matched": f"{matched:.2f}",
                    }
            return super().post_order(signed_order, order_type)

        def get_order(self, order_id: str) -> Dict[str, Any]:
            if order_id.startswith("clob-partial-sell-"):
                return {"id": order_id, "status": "cancelled", "size_matched": "0"}
            return super().get_order(order_id)

    mock_ex = _IntegrationMockExchange()
    mock_clob = _PartialSellClob()
    orch = BoltEngineOrchestrator(settings=settings)
    await orch.initialize()
    try:
        async with (
            httpx.AsyncClient(transport=httpx.MockTransport(hl_handler)) as hl_http,
            httpx.AsyncClient(transport=httpx.MockTransport(pm_handler)) as pm_http,
            httpx.AsyncClient(transport=httpx.MockTransport(tg_handler)) as tg_http,
        ):
            orch.hl_client._client = hl_http
            orch.hl_client._external_client = True
            orch.hl_client._exchange = mock_ex
            orch.hl_client._external_exchange = True

            orch.pm_client._client = pm_http
            orch.pm_client._external_client = True
            orch.pm_client._clob_client = mock_clob
            orch.pm_client._external_clob_client = True
            orch.pm_client._fill_poll_attempts = 1
            orch.pm_client._fill_poll_interval_sec = 0.0

            orch.telegram_c2._client = tg_http
            orch.telegram_c2._external_client = True

            # 1. Reconcile partial SELL: open 12.50 shares -> partial sell 7.50 -> persists filled_units=5.00
            await orch.ledger_repo.initialize_ledger(Decimal("300.00"), now_utc=now_utc)
            pm_anom1 = _sample_pm_anomaly("anom-v113-pm1", now=now_utc)
            pm_verif1 = _sample_verification("anom-v113-pm1", prob=0.62)
            await orch.anomaly_repo.save_anomaly(pm_anom1, passed_gate2=True)
            pm_ord1 = await orch.gate3.evaluate_and_size(
                pm_anom1, pm_verif1, account_equity_usd=Decimal("250.00"), now_utc=now_utc
            )
            assert pm_ord1 is not None
            pm_ord1_exact = pm_ord1.model_copy(
                update={"position_size_units": Decimal("12.50"), "position_size_usd": Decimal("5.00")}
            )
            pm_trade1 = await orch.portfolio.execute_approved_order(pm_ord1_exact, pm_verif1, now_utc=now_utc)
            assert pm_trade1.filled_units == Decimal("12.50")

            mock_clob.next_sell_matched_override = 7.50
            await orch.reconcile_positions_once()

            after_partial = await orch.trade_repo.get_trade(pm_trade1.order_id)
            assert after_partial is not None
            assert after_partial.status == OrderStatus.OPEN
            assert after_partial.filled_units == Decimal("5.00")
            assert mock_clob.sell_sizes_requested[-1] == pytest.approx(12.50)

            # Next reconcile cycle MUST request only the remaining 5.00 shares and close cleanly!
            pm_positions_state[0]["size"] = "5.00"
            await orch.reconcile_positions_once()
            after_retry = await orch.trade_repo.get_trade(pm_trade1.order_id)
            assert after_retry is not None
            assert after_retry.status == OrderStatus.CLOSED_TP
            assert mock_clob.sell_sizes_requested[-1] == pytest.approx(5.00)

            # 2. Emergency halt partial SELL: open 10.00 shares -> partial sell 6.00 -> persists filled_units=4.00
            pm_anom2 = _sample_pm_anomaly(
                "anom-v113-pm2",
                market_id="mkt-live-502",
                yes_tok="yes-tok-502",
                no_tok="no-tok-502",
                now=now_utc + timedelta(minutes=5),
            )
            pm_verif2 = _sample_verification("anom-v113-pm2", prob=0.72)
            await orch.anomaly_repo.save_anomaly(pm_anom2, passed_gate2=True)
            pm_ord2 = await orch.gate3.evaluate_and_size(
                pm_anom2, pm_verif2, now_utc=now_utc + timedelta(minutes=5)
            )
            assert pm_ord2 is not None
            pm_ord2_10 = pm_ord2.model_copy(
                update={"position_size_units": Decimal("10.00"), "position_size_usd": Decimal("4.00")}
            )
            pm_trade2 = await orch.portfolio.execute_approved_order(
                pm_ord2_10, pm_verif2, now_utc=now_utc + timedelta(minutes=5)
            )
            assert pm_trade2.filled_units == Decimal("10.00")

            mock_clob.next_sell_matched_override = 6.00
            closed_halt_1 = await orch.portfolio.emergency_halt_and_cancel(
                now_utc=now_utc + timedelta(minutes=6),
                reason="TEST_PARTIAL_HALT",
                live_token_prices={"yes-tok-502": Decimal("0.45")},
            )
            assert closed_halt_1 == 0
            pm2_after_halt1 = await orch.trade_repo.get_trade(pm_trade2.order_id)
            assert pm2_after_halt1 is not None
            assert pm2_after_halt1.status == OrderStatus.OPEN
            assert pm2_after_halt1.filled_units == Decimal("4.00")

            # Second halt sells ONLY the remaining 4.00 shares and closes cleanly!
            closed_halt_2 = await orch.portfolio.emergency_halt_and_cancel(
                now_utc=now_utc + timedelta(minutes=7),
                reason="TEST_PARTIAL_HALT_RETRY",
                live_token_prices={"yes-tok-502": Decimal("0.45")},
            )
            assert closed_halt_2 == 1
            assert mock_clob.sell_sizes_requested[-1] == pytest.approx(4.00)
            assert len(await orch.trade_repo.list_open_trades()) == 0

            # 3. Empty-book live orphan check every 5 reconcile ticks
            ch_calls = 0
            hl_orphan_positions.append(
                {"position": {"coin": "SOL", "szi": "0.42", "entryPx": "101.5"}}
            )
            msg_before_orphan = len(tg_messages)
            for tick in range(1, 5):
                await orch.reconcile_positions_once()
                assert ch_calls == 0, f"Should not query clearinghouseState on tick {tick}"

            # 5th empty-book reconcile tick queries clearinghouseState and dispatches urgent Telegram alert!
            await orch.reconcile_positions_once()
            assert ch_calls == 1
            new_alerts = tg_messages[msg_before_orphan:]
            assert any(
                "URGENT UNTRACKED LIVE HYPERLIQUID POSITION DETECTED" in m and "SOL" in m
                for m in new_alerts
            )
    finally:
        await orch.shutdown()
