import json
from decimal import Decimal
from typing import Any, Dict, List, Optional
import httpx
import pytest

from src.config.settings import Settings
from src.domain.dtos import ApprovedOrderDTO
from src.domain.enums import ExecutionMode, SignalDirection, VenueType
from src.domain.precision import round_hyperliquid_price
from src.infrastructure.venues.hyperliquid_client import (
    HyperliquidClient,
    generate_deterministic_cloid,
    parse_hl_order_status,
)
from src.infrastructure.venues.polymarket_client import PolymarketClient


def _live_settings() -> Settings:
    return Settings(
        _env_file=None,  # type: ignore[call-arg]
        EXECUTION_MODE=ExecutionMode.FULL_AUTO,
        XAI_API_KEY="xai-live-test-key",
        TELEGRAM_BOT_TOKEN="123456:AAGLiveTestToken",
        TELEGRAM_CHAT_ID="555001",
        TELEGRAM_ALLOWED_USER_ID="777001",
        HYPERLIQUID_WALLET_ADDRESS="0x1111111111111111111111111111111111111111",
        HYPERLIQUID_PRIVATE_KEY="0x" + "11" * 32,
        POLYMARKET_FUNDER_ADDRESS="0x2222222222222222222222222222222222222222",
        POLYMARKET_PRIVATE_KEY="0x" + "22" * 32,
        POLYMARKET_SIGNATURE_TYPE=1,
    )


def _sample_hl_order(
    order_id: str = "ord-hl-live-1",
    symbol: str = "SOL",
    direction: SignalDirection = SignalDirection.LONG,
    entry: Decimal = Decimal("100.12"),
    sl: Decimal = Decimal("96.52"),
    tp: Decimal = Decimal("110.92"),
    units: Decimal = Decimal("0.50"),
    sz_decimals: int = 2,
) -> ApprovedOrderDTO:
    return ApprovedOrderDTO(
        order_id=order_id,
        anomaly_id="anom-hl-live-1",
        venue=VenueType.HYPERLIQUID,
        symbol_or_market_id=symbol,
        direction=direction,
        entry_price_limit=entry,
        stop_loss_price=sl,
        take_profit_price=tp,
        position_size_usd=(entry * units).quantize(Decimal("0.01")),
        position_size_units=units,
        risk_amount_usd=Decimal("1.80"),
        expected_value_ratio=1.8,
        sz_decimals=sz_decimals,
        tick_size=Decimal("0.01"),
        sz_decimals_or_tick=Decimal("0.01"),
    )


def _sample_pm_order(
    order_id: str = "ord-pm-live-1",
    neg_risk: bool = True,
    tick: Decimal = Decimal("0.01"),
) -> ApprovedOrderDTO:
    return ApprovedOrderDTO(
        order_id=order_id,
        anomaly_id="anom-pm-live-1",
        venue=VenueType.POLYMARKET,
        symbol_or_market_id="mkt-neg-901",
        direction=SignalDirection.BUY_YES,
        entry_price_limit=Decimal("0.42"),
        stop_loss_price=Decimal("0.21"),
        take_profit_price=Decimal("0.74"),
        position_size_usd=Decimal("4.20"),
        position_size_units=Decimal("10.00"),
        risk_amount_usd=Decimal("2.10"),
        expected_value_ratio=0.45,
        target_token_id="tok-yes-neg-901",
        tick_size=tick,
        sz_decimals_or_tick=tick,
        neg_risk=neg_risk,
    )


class _MockHyperliquidExchange:
    def __init__(
        self,
        bulk_resp: Optional[Dict[str, Any]] = None,
        order_resp: Optional[Dict[str, Any]] = None,
        cancel_resp: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.bulk_resp = bulk_resp
        self.order_resp = order_resp or {
            "status": "ok",
            "response": {
                "type": "order",
                "data": {
                    "statuses": [
                        {"filled": {"totalSz": "0.5", "avgPx": "99.5", "oid": 9991}}
                    ]
                },
            },
        }
        self.cancel_resp = cancel_resp or {
            "status": "ok",
            "response": {"type": "cancel", "data": {"statuses": ["success"]}},
        }
        self.leverage_calls: List[tuple[int, str, bool]] = []
        self.bulk_calls: List[tuple[List[Dict[str, Any]], str]] = []
        self.order_calls: List[tuple[Any, ...]] = []
        self.cancel_calls: List[tuple[str, int]] = []

    def update_leverage(self, leverage: int, name: str, is_cross: bool = True) -> Dict[str, Any]:
        self.leverage_calls.append((leverage, name, is_cross))
        return {"status": "ok", "response": {"type": "default"}}

    def bulk_orders(
        self,
        order_requests: List[Dict[str, Any]],
        grouping: str = "na",
    ) -> Dict[str, Any]:
        self.bulk_calls.append((order_requests, grouping))
        assert self.bulk_resp is not None
        return self.bulk_resp

    def order(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        self.order_calls.append(args)
        return self.order_resp

    def cancel(self, name: str, oid: int) -> Dict[str, Any]:
        self.cancel_calls.append((name, oid))
        return self.cancel_resp


class _MockPolymarketClobClient:
    def __init__(
        self,
        post_resp: Dict[str, Any],
        get_order_responses: Optional[List[Dict[str, Any]]] = None,
    ) -> None:
        self.post_resp = post_resp
        self.get_order_responses = list(get_order_responses or [])
        self.create_order_calls: List[tuple[Any, Any]] = []
        self.post_order_calls: List[tuple[Any, Any]] = []
        self.cancel_calls: List[str] = []
        self.cancel_all_count: int = 0
        self.get_order_calls: List[str] = []

    def create_order(self, order_args: Any, options: Any = None) -> Dict[str, Any]:
        self.create_order_calls.append((order_args, options))
        return {"signed": True, "token_id": order_args.token_id, "side": order_args.side}

    def post_order(self, signed_order: Any, order_type: Any) -> Dict[str, Any]:
        self.post_order_calls.append((signed_order, order_type))
        return self.post_resp

    def get_order(self, order_id: str) -> Dict[str, Any]:
        self.get_order_calls.append(order_id)
        if self.get_order_responses:
            return self.get_order_responses.pop(0)
        return {"id": order_id, "status": "live", "size_matched": "0"}

    def cancel(self, order_id: str) -> Dict[str, Any]:
        self.cancel_calls.append(order_id)
        return {"canceled": [order_id]}

    def cancel_all(self) -> Dict[str, Any]:
        self.cancel_all_count += 1
        return {"canceled": "all"}

    def get_orders(self) -> List[Dict[str, Any]]:
        return []


@pytest.mark.asyncio
async def test_hyperliquid_live_atomic_bracket_success_cloid_and_leverage() -> None:
    """CRIT-01: Hyperliquid LIVE sets isolated 2x leverage, deterministic cloid, and atomic normalTpsl bracket."""
    mock_ex = _MockHyperliquidExchange(
        bulk_resp={
            "status": "ok",
            "response": {
                "type": "order",
                "data": {
                    "statuses": [
                        {"filled": {"totalSz": "0.50", "avgPx": "100.12", "oid": 5001}},
                        {"resting": {"oid": 5002}},
                        {"resting": {"oid": 5003}},
                    ]
                },
            },
        }
    )
    client = HyperliquidClient(settings=_live_settings(), exchange=mock_ex)
    try:
        order = _sample_hl_order()
        res = await client.place_order(order, execution_mode=ExecutionMode.FULL_AUTO)

        assert res["status"] == "ok"
        assert res["mode"] == "LIVE"
        assert res["exchange_order_id"] == "5001"
        assert res["sl_order_id"] == "5002"
        assert res["tp_order_id"] == "5003"
        assert res["cloid"] == generate_deterministic_cloid(order.order_id, "entry")
        assert len(str(res["cloid"])) == 34 and str(res["cloid"]).startswith("0x")
        assert res["filled_size"] == pytest.approx(0.50)
        assert res["avg_px"] == pytest.approx(100.12)

        assert mock_ex.leverage_calls == [(2, "SOL", False)]
        assert len(mock_ex.bulk_calls) == 1
        reqs, grouping = mock_ex.bulk_calls[0]
        assert grouping == "normalTpsl"
        assert len(reqs) == 3
        assert reqs[0]["reduce_only"] is False
        assert reqs[0]["order_type"] == {"limit": {"tif": "Ioc"}}
        assert reqs[1]["reduce_only"] is True
        assert reqs[1]["is_buy"] is False
        assert reqs[1]["order_type"]["trigger"]["tpsl"] == "sl"
        assert reqs[2]["reduce_only"] is True
        assert reqs[2]["order_type"]["trigger"]["tpsl"] == "tp"
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_hyperliquid_live_entry_rejection_and_partial_or_sl_error_immediate_flatten() -> None:
    """CRIT-01: Entry error raises cleanly; partial fill or SL/TP error immediately cancels orphans & flattens."""
    # Case 1: Entry rejected -> raises without attempting flatten
    ex_reject = _MockHyperliquidExchange(
        bulk_resp={
            "status": "ok",
            "response": {
                "type": "order",
                "data": {"statuses": [{"error": "Order must have minimum value of $10."}]},
            },
        }
    )
    client_reject = HyperliquidClient(settings=_live_settings(), exchange=ex_reject)
    try:
        with pytest.raises(RuntimeError, match="minimum value"):
            await client_reject.place_order(_sample_hl_order(), execution_mode=ExecutionMode.FULL_AUTO)
        assert len(ex_reject.order_calls) == 0
    finally:
        await client_reject.close()

    # Case 2: Entry filled 100%, SL trigger REJECTED, TP trigger rested (oid=6003)
    # -> MUST cancel orphan TP 6003 and immediately flatten via reduce-only IOC order!
    ex_sl_fail = _MockHyperliquidExchange(
        bulk_resp={
            "status": "ok",
            "response": {
                "type": "order",
                "data": {
                    "statuses": [
                        {"filled": {"totalSz": "0.50", "avgPx": "100.10", "oid": 6001}},
                        {"error": "Invalid trigger price"},
                        {"resting": {"oid": 6003}},
                    ]
                },
            },
        }
    )
    client_sl_fail = HyperliquidClient(settings=_live_settings(), exchange=ex_sl_fail)
    try:
        with pytest.raises(RuntimeError, match="emergency flatten executed"):
            await client_sl_fail.place_order(_sample_hl_order(), execution_mode=ExecutionMode.FULL_AUTO)
        assert ex_sl_fail.cancel_calls == [("SOL", 6003)]
        assert len(ex_sl_fail.order_calls) == 1
        # args: (symbol, is_buy, sz, limit_px, order_type, reduce_only)
        assert ex_sl_fail.order_calls[0][0] == "SOL"
        assert ex_sl_fail.order_calls[0][1] is False  # closing LONG by selling
        assert ex_sl_fail.order_calls[0][2] == pytest.approx(0.50)
        assert ex_sl_fail.order_calls[0][4] == {"limit": {"tif": "Ioc"}}
        assert ex_sl_fail.order_calls[0][5] is True
    finally:
        await client_sl_fail.close()

    # Case 3: Partial fill (0.25 out of 0.50 requested) -> cancel resting SL/TP and flatten 0.25!
    ex_partial = _MockHyperliquidExchange(
        bulk_resp={
            "status": "ok",
            "response": {
                "type": "order",
                "data": {
                    "statuses": [
                        {"filled": {"totalSz": "0.25", "avgPx": "100.10", "oid": 7001}},
                        {"resting": {"oid": 7002}},
                        {"resting": {"oid": 7003}},
                    ]
                },
            },
        },
        order_resp={
            "status": "ok",
            "response": {
                "type": "order",
                "data": {
                    "statuses": [{"filled": {"totalSz": "0.25", "avgPx": "99.90", "oid": 7004}}]
                },
            },
        },
    )
    client_partial = HyperliquidClient(settings=_live_settings(), exchange=ex_partial)
    try:
        with pytest.raises(RuntimeError, match="partial_fill=True"):
            await client_partial.place_order(_sample_hl_order(), execution_mode=ExecutionMode.FULL_AUTO)
        assert ("SOL", 7002) in ex_partial.cancel_calls
        assert ("SOL", 7003) in ex_partial.cancel_calls
        assert len(ex_partial.order_calls) == 1
        assert ex_partial.order_calls[0][2] == pytest.approx(0.25)
        assert ex_partial.order_calls[0][5] is True
    finally:
        await client_partial.close()


@pytest.mark.asyncio
async def test_hyperliquid_replace_stop_loss_trigger_places_new_before_cancelling_old() -> None:
    """CRIT-01: Live trailing breakeven places new SL FIRST; if new SL fails, old SL stays intact."""
    ex_ok = _MockHyperliquidExchange(
        order_resp={
            "status": "ok",
            "response": {"type": "order", "data": {"statuses": [{"resting": {"oid": 8802}}]}},
        }
    )
    client_ok = HyperliquidClient(settings=_live_settings(), exchange=ex_ok)
    try:
        rep = await client_ok.replace_stop_loss_trigger(
            symbol="SOL",
            is_long=True,
            size=Decimal("0.50"),
            new_stop_price=Decimal("100.19"),
            sz_decimals=2,
            old_sl_order_id="8801",
            order_id="ord-hl-1",
            execution_mode=ExecutionMode.FULL_AUTO,
        )
        assert rep["sl_order_id"] == "8802"
        assert len(ex_ok.order_calls) == 1
        assert ex_ok.order_calls[0][4]["trigger"]["tpsl"] == "sl"
        assert ex_ok.order_calls[0][5] is True
        assert ex_ok.cancel_calls == [("SOL", 8801)]
    finally:
        await client_ok.close()

    # If new SL trigger fails, old SL MUST NOT be cancelled (zero unhedged window!)
    ex_fail = _MockHyperliquidExchange(
        order_resp={
            "status": "ok",
            "response": {"type": "order", "data": {"statuses": [{"error": "Rate limited"}]}},
        }
    )
    client_fail = HyperliquidClient(settings=_live_settings(), exchange=ex_fail)
    try:
        with pytest.raises(RuntimeError, match="replace_stop_loss_trigger failed"):
            await client_fail.replace_stop_loss_trigger(
                symbol="SOL",
                is_long=True,
                size=Decimal("0.50"),
                new_stop_price=Decimal("100.19"),
                sz_decimals=2,
                old_sl_order_id="8801",
                execution_mode=ExecutionMode.FULL_AUTO,
            )
        assert ex_fail.cancel_calls == []
    finally:
        await client_fail.close()


@pytest.mark.asyncio
async def test_polymarket_live_neg_risk_fill_verification_sell_and_cancel() -> None:
    """CRIT-02: Polymarket CLOB passes neg_risk & tick_size options, polls fill status, cancels unfilled, and places SELL."""
    # Case 1: Initial post returns status="live", poll 1 returns "matched" with full size (for both BUY and SELL)
    clob_matched = _MockPolymarketClobClient(
        post_resp={"success": True, "orderID": "pm-oid-100", "status": "live"},
        get_order_responses=[
            {"id": "pm-oid-100", "status": "matched", "size_matched": "10.00"},
            {"id": "pm-oid-100", "status": "matched", "size_matched": "10.00"},
        ],
    )
    pm_client = PolymarketClient(
        settings=_live_settings(),
        clob_client=clob_matched,
        fill_poll_attempts=2,
        fill_poll_interval_sec=0.0,
    )
    try:
        res = await pm_client.place_order(
            _sample_pm_order(neg_risk=True, tick=Decimal("0.01")),
            execution_mode=ExecutionMode.FULL_AUTO,
        )
        assert res["status"] == "ok"
        assert res["exchange_order_id"] == "pm-oid-100"
        assert res["filled_size"] == pytest.approx(10.0)
        assert res["neg_risk"] is True
        order_args, options = clob_matched.create_order_calls[0]
        assert order_args.side == "BUY"
        assert order_args.token_id == "tok-yes-neg-901"
        assert options.neg_risk is True
        assert options.tick_size == "0.01"
        assert clob_matched.get_order_calls == ["pm-oid-100"]

        # Place live SELL exit with neg_risk=True
        sell_res = await pm_client.place_sell_order(
            token_id="tok-yes-neg-901",
            size=Decimal("10.00"),
            price=Decimal("0.74"),
            tick_size=Decimal("0.01"),
            neg_risk=True,
            execution_mode=ExecutionMode.FULL_AUTO,
        )
        assert sell_res["status"] == "ok"
        sell_args, sell_opts = clob_matched.create_order_calls[1]
        assert sell_args.side == "SELL"
        assert sell_opts.neg_risk is True
        assert sell_opts.tick_size == "0.01"

        await pm_client.cancel_order("pm-oid-100", execution_mode=ExecutionMode.FULL_AUTO)
        await pm_client.cancel_all_orders(execution_mode=ExecutionMode.FULL_AUTO)
        assert clob_matched.cancel_calls == ["pm-oid-100"]
        assert clob_matched.cancel_all_count == 1
    finally:
        await pm_client.close()

    # Case 2: Unfilled resting GTC order MUST be cancelled and raise (no phantom OPEN trade!)
    clob_unfilled = _MockPolymarketClobClient(
        post_resp={"success": True, "orderID": "pm-oid-unfilled", "status": "live"},
        get_order_responses=[
            {"id": "pm-oid-unfilled", "status": "live", "size_matched": "0"},
            {"id": "pm-oid-unfilled", "status": "live", "size_matched": "0"},
        ],
    )
    pm_unfilled = PolymarketClient(
        settings=_live_settings(),
        clob_client=clob_unfilled,
        fill_poll_attempts=2,
        fill_poll_interval_sec=0.0,
    )
    try:
        with pytest.raises(RuntimeError, match="did not fill"):
            await pm_unfilled.place_order(
                _sample_pm_order(neg_risk=False),
                execution_mode=ExecutionMode.FULL_AUTO,
            )
        assert clob_unfilled.cancel_calls == ["pm-oid-unfilled"]
    finally:
        await pm_unfilled.close()

    # Case 3: CLOB rejection (`success=False` / `errorMsg`) raises immediately
    clob_err = _MockPolymarketClobClient(
        post_resp={"success": False, "errorMsg": "not enough balance / allowance"}
    )
    pm_err = PolymarketClient(settings=_live_settings(), clob_client=clob_err)
    try:
        with pytest.raises(RuntimeError, match="not enough balance"):
            await pm_err.place_order(
                _sample_pm_order(neg_risk=True),
                execution_mode=ExecutionMode.FULL_AUTO,
            )
    finally:
        await pm_err.close()


@pytest.mark.asyncio
async def test_v112_hyperliquid_waiting_for_trigger_cloid_resolution_and_slippage_buffers() -> None:
    """
    CRIT-01 v1.1.2 regression:
    1. parse_hl_order_status parses "waitingForTrigger", "waitingForFill", and "success" as valid non-error states.
    2. Live place_order refreshes live mid price, applies +0.35% IOC entry buffer and -3.0% SL limit buffer
       (keeping SL triggerPx exact), accepts "waitingForTrigger" SL/TP legs without flattening, and resolves
       the actual trigger OIDs via openOrders matching deterministic cloids.
    3. replace_stop_loss_trigger applies +/-3.0% SL limit buffer and resolves "waitingForTrigger" via cloid.
    """
    assert parse_hl_order_status("waitingForTrigger") == {"state": "waitingForTrigger", "oid": ""}
    assert parse_hl_order_status("waitingForFill") == {"state": "waitingForFill", "oid": ""}
    assert parse_hl_order_status("success") == {"state": "success", "oid": ""}

    order = _sample_hl_order(
        order_id="ord-hl-wft-1",
        symbol="SOL",
        direction=SignalDirection.LONG,
        entry=Decimal("100.12"),
        sl=Decimal("96.52"),
        tp=Decimal("110.92"),
        units=Decimal("0.50"),
        sz_decimals=2,
    )
    sl_cloid = generate_deterministic_cloid(order.order_id, "sl")
    tp_cloid = generate_deterministic_cloid(order.order_id, "tp")
    be_cloid = generate_deterministic_cloid("ord-hl-wft-1", "sl-be-100.11")

    open_orders_ctl: List[Dict[str, Any]] = [
        {"coin": "SOL", "oid": 9102, "cloid": sl_cloid},
        {"coin": "SOL", "oid": 9103, "cloid": tp_cloid},
    ]

    def hl_info_handler(request: httpx.Request) -> httpx.Response:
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
                            "markPx": "101.00",
                            "midPx": "101.00",
                            "oraclePx": "101.00",
                            "prevDayPx": "100.00",
                        }
                    ],
                ],
            )
        if req_type == "openOrders":
            return httpx.Response(200, json=open_orders_ctl)
        return httpx.Response(404)

    mock_ex = _MockHyperliquidExchange(
        bulk_resp={
            "status": "ok",
            "response": {
                "type": "order",
                "data": {
                    "statuses": [
                        {"filled": {"totalSz": "0.50", "avgPx": "101.10", "oid": 9101}},
                        "waitingForTrigger",
                        "waitingForTrigger",
                    ]
                },
            },
        },
        order_resp={
            "status": "ok",
            "response": {
                "type": "order",
                "data": {"statuses": ["waitingForTrigger"]},
            },
        },
    )

    async with httpx.AsyncClient(transport=httpx.MockTransport(hl_info_handler)) as mock_http:
        client = HyperliquidClient(
            settings=_live_settings(),
            http_client=mock_http,
            exchange=mock_ex,
        )
        res = await client.place_order(order, execution_mode=ExecutionMode.FULL_AUTO)
        assert res["status"] == "ok"
        assert res["exchange_order_id"] == "9101"
        assert res["sl_order_id"] == "9102"
        assert res["tp_order_id"] == "9103"
        assert len(mock_ex.order_calls) == 0  # NO emergency flatten!

        reqs, grouping = mock_ex.bulk_calls[0]
        assert grouping == "normalTpsl"
        # Refreshed midPx 101.00 * 1.0035 -> 101.35
        expected_ioc = float(round_hyperliquid_price(Decimal("101.00") * Decimal("1.0035"), sz_decimals=2))
        assert reqs[0]["limit_px"] == pytest.approx(expected_ioc)
        # SL triggerPx exact 96.52, SL limit_px buffered -3.0% -> 93.62
        expected_sl_limit = float(round_hyperliquid_price(Decimal("96.52") * Decimal("0.97"), sz_decimals=2))
        assert reqs[1]["order_type"]["trigger"]["triggerPx"] == pytest.approx(96.52)
        assert reqs[1]["limit_px"] == pytest.approx(expected_sl_limit)

        # replace_stop_loss_trigger with "waitingForTrigger" resolves new OID via openOrders cloid
        open_orders_ctl.append({"coin": "SOL", "oid": 9205, "cloid": be_cloid})
        rep = await client.replace_stop_loss_trigger(
            symbol="SOL",
            is_long=True,
            size=Decimal("0.50"),
            new_stop_price=Decimal("100.11"),
            sz_decimals=2,
            old_sl_order_id="9102",
            order_id="ord-hl-wft-1",
            execution_mode=ExecutionMode.FULL_AUTO,
        )
        assert rep["sl_order_id"] == "9205"
        assert ("SOL", 9102) in mock_ex.cancel_calls
        # Verify replace_stop_loss_trigger applied -3.0% SL limit_px buffer while keeping triggerPx exact
        expected_be_limit = float(round_hyperliquid_price(Decimal("100.11") * Decimal("0.97"), sz_decimals=2))
        assert mock_ex.order_calls[0][3] == pytest.approx(expected_be_limit)
        assert mock_ex.order_calls[0][4]["trigger"]["triggerPx"] == pytest.approx(100.11)


@pytest.mark.asyncio
async def test_v112_polymarket_book_crossing_post_cancel_partial_fill_and_sell_rejection() -> None:
    """
    CRIT-02 v1.1.2 regression:
    1. Live BUY inspects /book best_ask and crosses up to max price preserving net edge >= 0.12.
    2. Post-cancel get_order() re-read captures in-flight partial fills instead of dropping them.
    3. Live SELL inspects /book best_bid (bounded by 0.95 protective floor), polls fills, and
       raises RuntimeError if an unfilled resting SELL has filled_size == 0.
    """
    book_ctl: Dict[str, Any] = {
        "asks": [{"price": "0.44", "size": "50"}],
        "bids": [{"price": "0.72", "size": "50"}],
    }

    def pm_book_handler(request: httpx.Request) -> httpx.Response:
        if "/book" in str(request.url):
            return httpx.Response(200, json=book_ctl)
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(pm_book_handler)) as mock_http:
        # 1a. BUY crosses best_ask=0.44 (within max_cross_px=0.48 preserving edge >= 0.12)
        clob_buy = _MockPolymarketClobClient(
            post_resp={"success": True, "orderID": "pm-buy-1", "status": "matched", "size_matched": "10.00"},
        )
        pm_buy = PolymarketClient(
            settings=_live_settings(),
            http_client=mock_http,
            clob_client=clob_buy,
            fill_poll_attempts=2,
            fill_poll_interval_sec=0.0,
        )
        buy_res = await pm_buy.place_order(_sample_pm_order(), execution_mode=ExecutionMode.FULL_AUTO)
        assert buy_res["price"] == pytest.approx(0.44)
        assert clob_buy.create_order_calls[0][0].price == pytest.approx(0.44)

        # 1b. BUY caps ask at 0.54 when book best_ask=0.55 would violate POLYMARKET_MIN_EDGE >= 0.06
        book_ctl["asks"] = [{"price": "0.55", "size": "50"}]
        clob_cap = _MockPolymarketClobClient(
            post_resp={"success": True, "orderID": "pm-buy-cap", "status": "matched", "size_matched": "10.00"},
        )
        pm_cap = PolymarketClient(
            settings=_live_settings(),
            http_client=mock_http,
            clob_client=clob_cap,
            fill_poll_attempts=1,
            fill_poll_interval_sec=0.0,
        )
        cap_res = await pm_cap.place_order(_sample_pm_order(), execution_mode=ExecutionMode.FULL_AUTO)
        assert cap_res["price"] == pytest.approx(0.54)

        # 2. In-flight partial fill captured by post-cancel get_order() re-read!
        # Poll 1 & 2 see 0 matched -> cancel() called -> post-cancel get_order() sees 6.00 filled!
        clob_inflight = _MockPolymarketClobClient(
            post_resp={"success": True, "orderID": "pm-inflight-1", "status": "live"},
            get_order_responses=[
                {"id": "pm-inflight-1", "status": "live", "size_matched": "0"},
                {"id": "pm-inflight-1", "status": "live", "size_matched": "0"},
                {"id": "pm-inflight-1", "status": "cancelled", "size_matched": "6.00"},
            ],
        )
        pm_inflight = PolymarketClient(
            settings=_live_settings(),
            http_client=mock_http,
            clob_client=clob_inflight,
            fill_poll_attempts=2,
            fill_poll_interval_sec=0.0,
        )
        inflight_res = await pm_inflight.place_order(
            _sample_pm_order(), execution_mode=ExecutionMode.FULL_AUTO
        )
        assert clob_inflight.cancel_calls == ["pm-inflight-1"]
        assert len(clob_inflight.get_order_calls) == 3
        assert inflight_res["filled_size"] == pytest.approx(6.0)

        # 3a. SELL crosses live best_bid=0.72 (above protective floor 0.74 * 0.95 = 0.70)
        clob_sell_ok = _MockPolymarketClobClient(
            post_resp={"success": True, "orderID": "pm-sell-1", "status": "matched", "size_matched": "10.00"},
        )
        pm_sell_ok = PolymarketClient(
            settings=_live_settings(),
            http_client=mock_http,
            clob_client=clob_sell_ok,
            fill_poll_attempts=2,
            fill_poll_interval_sec=0.0,
        )
        sell_ok = await pm_sell_ok.place_sell_order(
            token_id="tok-yes-neg-901",
            size=Decimal("10.00"),
            price=Decimal("0.74"),
            tick_size=Decimal("0.01"),
            neg_risk=True,
            execution_mode=ExecutionMode.FULL_AUTO,
        )
        assert sell_ok["price"] == pytest.approx(0.72)
        assert sell_ok["filled_size"] == pytest.approx(10.0)
        assert sell_ok["fully_filled"] is True

        # 3b. SELL respects 0.95 protective floor (0.70) when book best_bid crashes to 0.20
        book_ctl["bids"] = [{"price": "0.20", "size": "50"}]
        clob_sell_floor = _MockPolymarketClobClient(
            post_resp={"success": True, "orderID": "pm-sell-floor", "status": "matched", "size_matched": "10.00"},
        )
        pm_sell_floor = PolymarketClient(
            settings=_live_settings(),
            http_client=mock_http,
            clob_client=clob_sell_floor,
            fill_poll_attempts=1,
            fill_poll_interval_sec=0.0,
        )
        sell_floor = await pm_sell_floor.place_sell_order(
            token_id="tok-yes-neg-901",
            size=Decimal("10.00"),
            price=Decimal("0.74"),
            tick_size=Decimal("0.01"),
            neg_risk=True,
            execution_mode=ExecutionMode.FULL_AUTO,
        )
        assert sell_floor["price"] == pytest.approx(0.70)

        # 3c. Unfilled resting SELL MUST cancel and raise RuntimeError (never fabricate fill!)
        clob_sell_unfilled = _MockPolymarketClobClient(
            post_resp={"success": True, "orderID": "pm-sell-unfilled", "status": "live"},
            get_order_responses=[
                {"id": "pm-sell-unfilled", "status": "live", "size_matched": "0"},
                {"id": "pm-sell-unfilled", "status": "live", "size_matched": "0"},
                {"id": "pm-sell-unfilled", "status": "cancelled", "size_matched": "0"},
            ],
        )
        pm_sell_unfilled = PolymarketClient(
            settings=_live_settings(),
            http_client=mock_http,
            clob_client=clob_sell_unfilled,
            fill_poll_attempts=2,
            fill_poll_interval_sec=0.0,
        )
        with pytest.raises(RuntimeError, match="SELL order.*did not fill"):
            await pm_sell_unfilled.place_sell_order(
                token_id="tok-yes-neg-901",
                size=Decimal("10.00"),
                price=Decimal("0.74"),
                tick_size=Decimal("0.01"),
                neg_risk=True,
                execution_mode=ExecutionMode.FULL_AUTO,
            )
        assert clob_sell_unfilled.cancel_calls == ["pm-sell-unfilled"]
