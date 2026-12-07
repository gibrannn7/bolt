import asyncio
import json
import logging
import time
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncGenerator, Callable, Deque, Dict, List, Optional, Set
from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse

from dashboard.api.auth import (
    DashboardConfig,
    install_access_log_redaction,
    verify_dashboard_token,
    verify_websocket_token,
)
from dashboard.api.db_reader import ReadOnlyTelemetryReader
from dashboard.api.market_relay import HyperliquidMarketRelay
from dashboard.api.position_candles import ALLOWED_INTERVAL_MS, PositionCandleCache
from dashboard.api.schemas import (
    HealthResponse,
    OverviewResponse,
    PositionCandlesResponse,
    SnapshotResponse,
)

logger = logging.getLogger("bolt.dashboard.api")

_DEFAULT_WEB_DIST = Path(__file__).resolve().parents[1] / "web" / "dist"


def create_app(
    config: Optional[DashboardConfig] = None,
    web_dist_dir: Optional[Path] = None,
    sse_poll_interval_sec: float = 1.0,
    sse_pulse_interval_sec: float = 15.0,
    market_relay: Optional[HyperliquidMarketRelay] = None,
    relay_kwargs: Optional[Dict[str, Any]] = None,
    candle_fetcher: Optional[Callable[[str, str, int, int], List[Dict[str, Any]]]] = None,
) -> FastAPI:
    """
    Creates the strictly READ-ONLY FastAPI telemetry sidecar application (BOLT v2.2).
    - Exposes ONLY GET routes plus read-only push WebSocket `/api/v1/ws/market`.
    - Protects `/api/v1/snapshot`, `/api/v1/overview`, `/api/v1/positions/{order_id}/candles`,
      `/api/v1/stream`, and `/api/v1/ws/market` with constant-time Bearer / query token check
      when `DASHBOARD_ACCESS_TOKEN` is set.
    - Serves pre-built static React production bundle from `dashboard/web/dist` at `/`.
    """
    install_access_log_redaction()
    cfg = config or DashboardConfig.from_env()
    reader = ReadOnlyTelemetryReader(cfg)
    candle_cache = PositionCandleCache(
        hl_info_url=cfg.hl_info_url,
        ttl_sec=30.0,
        max_entries=10,
        fetch_fn=candle_fetcher,
    )
    dist_dir = (web_dist_dir or _DEFAULT_WEB_DIST).resolve()

    if market_relay is not None:
        relay = market_relay
    else:
        rk = dict(relay_kwargs or {})
        relay = HyperliquidMarketRelay(
            ws_url=cfg.hl_ws_url,
            watchlist_symbols=cfg.watchlist_symbols,
            open_symbols_provider=reader.get_open_position_symbols,
            **rk,
        )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncGenerator[None, None]:
        try:
            yield
        finally:
            await relay.shutdown()

    app = FastAPI(
        title="BOLT v3.0 Tactical Telemetry API (Read-Only)",
        version="3.0.0",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )

    if cfg.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=cfg.cors_origins,
            allow_credentials=False,
            allow_methods=["GET", "OPTIONS"],
            allow_headers=["Authorization", "Content-Type", "Cache-Control", "Last-Event-ID"],
        )

    app.state.config = cfg
    app.state.reader = reader
    app.state.market_relay = relay
    app.state.candle_cache = candle_cache

    @app.get("/api/v1/health", response_model=HealthResponse)
    async def get_health() -> HealthResponse:
        return await asyncio.to_thread(reader.read_health)

    @app.get("/api/v1/overview", response_model=OverviewResponse)
    async def get_overview(request: Request) -> OverviewResponse:
        verify_dashboard_token(request, cfg.access_token)
        return await asyncio.to_thread(reader.build_overview)

    @app.get("/api/v1/snapshot", response_model=SnapshotResponse)
    async def get_snapshot(request: Request) -> SnapshotResponse:
        verify_dashboard_token(request, cfg.access_token)
        return await asyncio.to_thread(reader.build_snapshot)

    @app.get(
        "/api/v1/positions/{order_id}/candles",
        response_model=PositionCandlesResponse,
    )
    async def get_position_candles(
        order_id: str,
        request: Request,
        interval: str = Query(default="15m"),
        limit: int = Query(default=60, ge=10, le=120),
    ) -> PositionCandlesResponse:
        verify_dashboard_token(request, cfg.access_token)
        if interval not in ALLOWED_INTERVAL_MS:
            raise HTTPException(
                status_code=400,
                detail="Invalid interval. Supported intervals: 5m, 15m, 1h",
            )
        pos = await asyncio.to_thread(reader.get_position_for_chart, order_id)
        if pos is None:
            raise HTTPException(
                status_code=404,
                detail=f"Position not found for order_id={order_id}",
            )
        pm_points = (
            await asyncio.to_thread(
                reader.read_pm_price_points,
                str(pos["symbol"]),
                str(pos["direction"]),
                limit,
            )
            if pos["venue"] != "HYPERLIQUID"
            else []
        )
        return await asyncio.to_thread(
            candle_cache.build_position_candles,
            pos,
            pm_points,
            interval=interval,
            limit=limit,
        )

    @app.get("/api/v1/stream")
    async def stream_telemetry(request: Request) -> StreamingResponse:
        verify_dashboard_token(request, cfg.access_token)

        async def _event_generator() -> AsyncGenerator[str, None]:
            seen_order: Deque[str] = deque(maxlen=1200)
            seen_ids: Set[str] = set()

            last_offset = 0
            last_inode: Optional[int] = None
            ep = reader.events_path
            if ep.exists():
                try:
                    st = ep.stat()
                    last_offset = st.st_size
                    last_inode = getattr(st, "st_ino", None)
                    for existing in await asyncio.to_thread(reader.read_recent_events, 200):
                        seen_order.append(existing.event_id)
                        seen_ids.add(existing.event_id)
                except Exception:
                    last_offset = 0
                    last_inode = None

            last_fingerprint = await asyncio.to_thread(reader.compute_state_fingerprint)
            last_pulse_ts = time.monotonic()

            yield ": connected\n\n"

            while True:
                if await request.is_disconnected():
                    break

                new_events, last_offset, last_inode = await asyncio.to_thread(
                    reader.read_new_events_since,
                    seen_ids,
                    last_offset,
                    last_inode,
                )
                for ev in new_events:
                    seen_order.append(ev.event_id)
                    if len(seen_ids) > 1500:
                        seen_ids = set(seen_order)
                    payload = ev.model_dump_json()
                    yield f"event: telemetry\nid: {ev.event_id}\ndata: {payload}\n\n"

                now_mono = time.monotonic()
                if (now_mono - last_pulse_ts) >= sse_pulse_interval_sec:
                    last_pulse_ts = now_mono
                    current_fp = await asyncio.to_thread(reader.compute_state_fingerprint)
                    if current_fp != last_fingerprint:
                        last_fingerprint = current_fp
                        pulse_data = json.dumps(
                            {"fingerprint": current_fp, "ts_epoch": int(time.time())}
                        )
                        yield f"event: snapshot_pulse\ndata: {pulse_data}\n\n"
                    else:
                        yield ": keepalive\n\n"

                await asyncio.sleep(sse_poll_interval_sec)

        return StreamingResponse(
            _event_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-transform",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @app.websocket("/api/v1/ws/market")
    async def ws_market_relay(websocket: WebSocket) -> None:
        if not verify_websocket_token(websocket, cfg.access_token):
            await websocket.accept()
            await websocket.close(code=4401, reason="Unauthorized")
            return

        await websocket.accept()
        await relay.register_client(websocket)
        try:
            while True:
                raw = await websocket.receive_text()
                if raw.strip().lower() == "ping":
                    await websocket.send_text("pong")
                # Strictly read-only push channel: silently ignore all other client text
        except WebSocketDisconnect:
            pass
        except Exception:
            pass
        finally:
            await relay.unregister_client(websocket)

    @app.get("/{full_path:path}", include_in_schema=False)
    async def serve_spa(full_path: str) -> FileResponse:
        if full_path.startswith("api/"):
            raise HTTPException(status_code=404, detail="API endpoint not found")
        index_html = dist_dir / "index.html"
        if not index_html.exists():
            raise HTTPException(
                status_code=503,
                detail="Dashboard UI bundle not built (missing dashboard/web/dist/index.html)",
            )
        cleaned = full_path.lstrip("/")
        if cleaned:
            candidate = (dist_dir / cleaned).resolve()
            if candidate.is_relative_to(dist_dir) and candidate.is_file():
                return FileResponse(candidate)
        return FileResponse(index_html)

    return app


app = create_app()
