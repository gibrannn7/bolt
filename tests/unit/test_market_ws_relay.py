import asyncio
import json
import logging
import socket
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, List, Optional

import pytest
import uvicorn
import websockets
from websockets.exceptions import ConnectionClosed

from dashboard.api.auth import (
    DashboardConfig,
    TokenQueryRedactingFilter,
    install_access_log_redaction,
)
from dashboard.api.db_reader import ReadOnlyTelemetryReader
from dashboard.api.main import create_app
from dashboard.api.market_relay import HyperliquidMarketRelay
from src.domain.dtos import MarketAnomalyDTO, TradeRecordDTO
from src.domain.enums import (
    ExecutionMode,
    OrderStatus,
    SignalDirection,
    StrategyType,
    VenueType,
)
from src.infrastructure.db.repositories import AnomalyRepository, TradeRepository
from src.infrastructure.db.sqlite_client import SQLiteClient


class _FakeDownstreamClient:
    def __init__(self) -> None:
        self.sent: List[str] = []
        self.closed: bool = False

    async def send_text(self, text: str) -> None:
        self.sent.append(text)

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed = True

    def parsed_messages(self) -> List[dict]:
        return [json.loads(m) for m in self.sent]


class _FakeUpstreamWS:
    def __init__(self, incoming: "asyncio.Queue[Optional[str]]") -> None:
        self.incoming = incoming
        self.sent: List[str] = []
        self.closed: bool = False

    async def send(self, payload: str) -> None:
        self.sent.append(payload)

    async def close(self) -> None:
        self.closed = True
        await self.incoming.put(None)

    def __aiter__(self) -> "_FakeUpstreamWS":
        return self

    async def __anext__(self) -> str:
        item = await self.incoming.get()
        if item is None:
            raise StopAsyncIteration
        return item


class _FakeUpstreamContext:
    def __init__(self, ws: _FakeUpstreamWS) -> None:
        self._ws = ws

    async def __aenter__(self) -> _FakeUpstreamWS:
        return self._ws

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self._ws.close()


@pytest.mark.asyncio
async def test_relay_on_demand_connect_grace_window_and_idle_shutdown() -> None:
    connect_calls = 0
    active_upstreams: List[_FakeUpstreamWS] = []
    incoming: asyncio.Queue[Optional[str]] = asyncio.Queue()

    def _mock_connect(*args: Any, **kwargs: Any) -> _FakeUpstreamContext:
        nonlocal connect_calls
        connect_calls += 1
        ws = _FakeUpstreamWS(incoming)
        active_upstreams.append(ws)
        return _FakeUpstreamContext(ws)

    relay = HyperliquidMarketRelay(
        ws_url="wss://mock.hyperliquid.local/ws",
        watchlist_symbols=["BTC", "SOL"],
        idle_grace_sec=0.25,
        broadcast_interval_sec=0.05,
        connect_fn=_mock_connect,
    )

    try:
        # Before any client connects: ZERO upstream connection
        assert relay.upstream_active is False
        assert relay.feed_status == "IDLE"
        assert connect_calls == 0

        # Client 1 connects -> upstream connects on-demand and subscribes to allMids
        client1 = _FakeDownstreamClient()
        await relay.register_client(client1)
        await asyncio.sleep(0.08)

        assert connect_calls == 1
        assert relay.upstream_active is True
        assert relay.feed_status == "LIVE"
        assert len(active_upstreams) == 1
        sub = json.loads(active_upstreams[0].sent[0])
        assert sub == {"method": "subscribe", "subscription": {"type": "allMids"}}

        c1_types = [m["type"] for m in client1.parsed_messages()]
        assert "market_snapshot" in c1_types

        # Brief page reload: Client 1 disconnects, Client 2 connects within grace window
        await relay.unregister_client(client1)
        await asyncio.sleep(0.06)
        assert relay.upstream_active is True

        client2 = _FakeDownstreamClient()
        await relay.register_client(client2)
        await asyncio.sleep(0.06)
        # Must reuse existing upstream socket (still only 1 upstream connect call)
        assert connect_calls == 1
        assert relay.upstream_active is True

        # Last client disconnects -> after idle_grace_sec, upstream shuts down cleanly
        await relay.unregister_client(client2)
        await asyncio.sleep(0.38)

        assert relay.upstream_active is False
        assert relay.feed_status == "IDLE"
        assert active_upstreams[0].closed is True
    finally:
        await relay.shutdown()


@pytest.mark.asyncio
async def test_relay_dynamic_symbol_filtering_and_coalesced_changed_only_ticks(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "bolt_relay_symbols.db"
    events_file = tmp_path / "telemetry_events.jsonl"
    now = datetime.now(timezone.utc)

    db_client = SQLiteClient(str(db_file))
    await db_client.initialize()
    try:
        anom_repo = AnomalyRepository(db_client)
        trade_repo = TradeRepository(db_client)

        for aid, sym, status in (
            ("anom-open-avax", "AVAX", OrderStatus.OPEN),
            ("anom-closed-link", "LINK", OrderStatus.CLOSED_TP),
        ):
            await anom_repo.save_anomaly(
                MarketAnomalyDTO(
                    anomaly_id=aid,
                    timestamp_utc=now,
                    venue=VenueType.HYPERLIQUID,
                    symbol_or_market_id=sym,
                    asset_name_or_question=f"{sym} Perp",
                    current_price=Decimal("25.0"),
                    rvol_ratio=2.5,
                    bid_ask_spread=Decimal("0.01"),
                    proposed_direction=SignalDirection.LONG,
                    strategy_type=StrategyType.MOMENTUM_BREAKOUT,
                ),
                passed_gate2=True,
            )
            await trade_repo.create_trade(
                TradeRecordDTO(
                    order_id=f"ord-{sym.lower()}",
                    anomaly_id=aid,
                    venue=VenueType.HYPERLIQUID,
                    symbol_or_market_id=sym,
                    execution_mode=ExecutionMode.PAPER,
                    direction=SignalDirection.LONG,
                    status=status,
                    entry_price=Decimal("25.0"),
                    exit_price=Decimal("28.0") if status != OrderStatus.OPEN else None,
                    stop_loss_price=Decimal("24.0"),
                    take_profit_price=Decimal("27.0"),
                    position_size_usd=Decimal("25.0"),
                    position_size_units=Decimal("1.0"),
                    opened_at_utc=now,
                    closed_at_utc=now if status != OrderStatus.OPEN else None,
                    strategy_type=StrategyType.MOMENTUM_BREAKOUT,
                )
            )
    finally:
        await db_client.close()

    cfg = DashboardConfig(
        sqlite_db_path=str(db_file),
        telemetry_events_path=str(events_file),
        access_token="",
        cors_origins=[],
        watchlist_symbols=["BTC", "SOL"],
    )
    reader = ReadOnlyTelemetryReader(cfg)
    assert reader.get_open_position_symbols() == ["AVAX"]

    incoming: asyncio.Queue[Optional[str]] = asyncio.Queue()

    def _mock_connect(*args: Any, **kwargs: Any) -> _FakeUpstreamContext:
        return _FakeUpstreamContext(_FakeUpstreamWS(incoming))

    relay = HyperliquidMarketRelay(
        ws_url="wss://mock.hyperliquid.local/ws",
        watchlist_symbols=cfg.watchlist_symbols,
        open_symbols_provider=reader.get_open_position_symbols,
        idle_grace_sec=0.5,
        broadcast_interval_sec=0.12,
        connect_fn=_mock_connect,
    )

    try:
        client = _FakeDownstreamClient()
        await relay.register_client(client)
        await asyncio.sleep(0.04)

        # Rapid burst within one coalescing window: BTC moves 95000 -> 95150
        await incoming.put(
            json.dumps(
                {
                    "channel": "allMids",
                    "data": {
                        "mids": {
                            "BTC": "95000.0",
                            "SOL": "180.0",
                            "AVAX": "25.0",
                            "LINK": "15.0",
                            "UNTRACKED_XYZ": "1.23",
                        }
                    },
                }
            )
        )
        await incoming.put(
            json.dumps(
                {
                    "channel": "allMids",
                    "data": {
                        "mids": {
                            "BTC": "95150.0",
                            "SOL": "180.0",
                            "AVAX": "25.0",
                            "UNTRACKED_XYZ": "9.99",
                        }
                    },
                }
            )
        )
        await asyncio.sleep(0.20)

        ticks = [m for m in client.parsed_messages() if m["type"] == "market_tick"]
        assert len(ticks) == 1
        first_prices = ticks[0]["prices"]
        assert set(first_prices.keys()) == {"BTC", "SOL", "AVAX"}
        assert "LINK" not in first_prices
        assert "UNTRACKED_XYZ" not in first_prices
        assert first_prices["BTC"]["mid"] == pytest.approx(95150.0)
        assert first_prices["AVAX"]["mid"] == pytest.approx(25.0)

        # Next update changes ONLY AVAX (+2.0% session move); BTC and SOL stay identical
        await incoming.put(
            json.dumps(
                {
                    "channel": "allMids",
                    "data": {
                        "mids": {
                            "BTC": "95150.0",
                            "SOL": "180.0",
                            "AVAX": "25.5",
                            "UNTRACKED_XYZ": "10.5",
                        }
                    },
                }
            )
        )
        await asyncio.sleep(0.20)

        ticks = [m for m in client.parsed_messages() if m["type"] == "market_tick"]
        assert len(ticks) == 2
        second_prices = ticks[1]["prices"]
        # Unchanged BTC/SOL must be omitted from changed-only tick payload
        assert set(second_prices.keys()) == {"AVAX"}
        assert second_prices["AVAX"]["prev"] == pytest.approx(25.0)
        assert second_prices["AVAX"]["mid"] == pytest.approx(25.5)
        assert second_prices["AVAX"]["session_pct"] == pytest.approx(2.0)
    finally:
        await relay.shutdown()


@pytest.mark.asyncio
async def test_ws_market_endpoint_auth_4401_readonly_and_live_broadcast(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "bolt_ws_e2e.db"
    events_file = tmp_path / "telemetry_events.jsonl"
    db_client = SQLiteClient(str(db_file))
    await db_client.initialize()
    await db_client.close()

    incoming: asyncio.Queue[Optional[str]] = asyncio.Queue()

    def _mock_connect(*args: Any, **kwargs: Any) -> _FakeUpstreamContext:
        return _FakeUpstreamContext(_FakeUpstreamWS(incoming))

    secret_token = "bolt-ws-secret-token-4401"
    cfg = DashboardConfig(
        sqlite_db_path=str(db_file),
        telemetry_events_path=str(events_file),
        access_token=secret_token,
        cors_origins=[],
        watchlist_symbols=["BTC", "kPEPE"],
    )
    app = create_app(
        config=cfg,
        relay_kwargs={
            "idle_grace_sec": 0.2,
            "broadcast_interval_sec": 0.06,
            "connect_fn": _mock_connect,
        },
    )
    relay: HyperliquidMarketRelay = app.state.market_relay

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(8)
    port = sock.getsockname()[1]

    uv_config = uvicorn.Config(
        app=app,
        host="127.0.0.1",
        port=port,
        log_level="warning",
        access_log=False,
    )
    server = uvicorn.Server(uv_config)
    server_task = asyncio.create_task(server.serve(sockets=[sock]))

    for _ in range(50):
        if server.started:
            break
        await asyncio.sleep(0.02)
    assert server.started is True

    try:
        # 1) Missing token -> immediate close code 4401, upstream stays idle
        async with websockets.connect(f"ws://127.0.0.1:{port}/api/v1/ws/market") as ws:
            with pytest.raises(ConnectionClosed) as exc_info:
                await asyncio.wait_for(ws.recv(), timeout=2.0)
            assert exc_info.value.rcvd is not None
            assert exc_info.value.rcvd.code == 4401
        assert relay.upstream_active is False

        # 2) Wrong token -> immediate close code 4401, upstream stays idle
        async with websockets.connect(
            f"ws://127.0.0.1:{port}/api/v1/ws/market?token=wrong-token"
        ) as ws:
            with pytest.raises(ConnectionClosed) as exc_info:
                await asyncio.wait_for(ws.recv(), timeout=2.0)
            assert exc_info.value.rcvd is not None
            assert exc_info.value.rcvd.code == 4401
        assert relay.upstream_active is False

        # 3) Valid token -> receives snapshot, live tick, ping->pong, ignores writes
        async with websockets.connect(
            f"ws://127.0.0.1:{port}/api/v1/ws/market?token={secret_token}"
        ) as ws:
            snap_raw = await asyncio.wait_for(ws.recv(), timeout=2.0)
            snap = json.loads(snap_raw)
            assert snap["type"] == "market_snapshot"
            assert snap["watchlist"] == ["BTC", "kPEPE"]

            await incoming.put(
                json.dumps(
                    {
                        "channel": "allMids",
                        "data": {
                            "mids": {
                                "BTC": "96420.50",
                                "kPEPE": "0.003382",
                                "IGNORED_COIN": "42.0",
                            }
                        },
                    }
                )
            )

            tick_msg = None
            for _ in range(6):
                raw = await asyncio.wait_for(ws.recv(), timeout=2.0)
                parsed = json.loads(raw)
                if parsed.get("type") == "market_tick":
                    tick_msg = parsed
                    break

            assert tick_msg is not None
            assert tick_msg["prices"]["BTC"]["mid"] == pytest.approx(96420.50)
            assert tick_msg["prices"]["kPEPE"]["mid"] == pytest.approx(0.003382)
            assert "IGNORED_COIN" not in tick_msg["prices"]

            # Read-only verification: arbitrary inbound text is ignored; ping gets pong
            await ws.send(json.dumps({"action": "place_order", "symbol": "BTC"}))
            await ws.send("ping")

            got_pong = False
            for _ in range(4):
                reply = await asyncio.wait_for(ws.recv(), timeout=2.0)
                if reply == "pong":
                    got_pong = True
                    break
            assert got_pong is True
    finally:
        server.should_exit = True
        await asyncio.wait_for(server_task, timeout=5.0)
        sock.close()

    assert relay.upstream_active is False
    assert relay.feed_status == "IDLE"


def test_ws_access_log_token_redaction() -> None:
    install_access_log_redaction()
    ws_logger = logging.getLogger("uvicorn.protocols.websockets")
    assert any(isinstance(f, TokenQueryRedactingFilter) for f in ws_logger.filters)

    secret = "super-secret-ws-token-xyz123"
    filt = TokenQueryRedactingFilter()

    # Standard Uvicorn tuple-arg format
    rec1 = logging.LogRecord(
        name="uvicorn.protocols.websockets",
        level=logging.INFO,
        pathname="",
        lineno=0,
        msg='WebSocket %s "%s" [accepted]',
        args=("127.0.0.1:51234", f"/api/v1/ws/market?token={secret}"),
        exc_info=None,
    )
    assert filt.filter(rec1) is True
    msg1 = rec1.getMessage()
    assert secret not in msg1
    assert "token=<REDACTED>" in msg1

    # Inline format string with token=%s
    rec2 = logging.LogRecord(
        name="uvicorn.protocols.websockets",
        level=logging.INFO,
        pathname="",
        lineno=0,
        msg='WebSocket %s "/api/v1/ws/market?token=%s" [accepted]',
        args=("127.0.0.1:51234", secret),
        exc_info=None,
    )
    assert filt.filter(rec2) is True
    msg2 = rec2.getMessage()
    assert secret not in msg2
    assert "token=<REDACTED>" in msg2
