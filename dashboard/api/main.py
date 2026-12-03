import asyncio
import json
import logging
import time
from collections import deque
from pathlib import Path
from typing import AsyncGenerator, Deque, Optional, Set
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse

from dashboard.api.auth import (
    DashboardConfig,
    install_access_log_redaction,
    verify_dashboard_token,
)
from dashboard.api.db_reader import ReadOnlyTelemetryReader
from dashboard.api.schemas import HealthResponse, SnapshotResponse

logger = logging.getLogger("bolt.dashboard.api")

_DEFAULT_WEB_DIST = Path(__file__).resolve().parents[1] / "web" / "dist"


def create_app(
    config: Optional[DashboardConfig] = None,
    web_dist_dir: Optional[Path] = None,
    sse_poll_interval_sec: float = 1.0,
    sse_pulse_interval_sec: float = 15.0,
) -> FastAPI:
    """
    Creates the strictly READ-ONLY FastAPI telemetry sidecar application.
    - Exposes ONLY GET routes (zero write/trade/halt capabilities).
    - Protects `/api/v1/snapshot` and `/api/v1/stream` with Bearer / query token when
      `DASHBOARD_ACCESS_TOKEN` is configured.
    - Serves pre-built static React production bundle from `dashboard/web/dist` at `/`.
    """
    install_access_log_redaction()
    cfg = config or DashboardConfig.from_env()
    reader = ReadOnlyTelemetryReader(cfg)
    dist_dir = (web_dist_dir or _DEFAULT_WEB_DIST).resolve()

    app = FastAPI(
        title="BOLT v2.1 Tactical Telemetry API (Read-Only)",
        version="2.1.0",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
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

    @app.get("/api/v1/health", response_model=HealthResponse)
    async def get_health() -> HealthResponse:
        return await asyncio.to_thread(reader.read_health)

    @app.get("/api/v1/snapshot", response_model=SnapshotResponse)
    async def get_snapshot(request: Request) -> SnapshotResponse:
        verify_dashboard_token(request, cfg.access_token)
        return await asyncio.to_thread(reader.build_snapshot)

    @app.get("/api/v1/stream")
    async def stream_telemetry(request: Request) -> StreamingResponse:
        verify_dashboard_token(request, cfg.access_token)

        async def _event_generator() -> AsyncGenerator[str, None]:
            seen_order: Deque[str] = deque(maxlen=1200)
            seen_ids: Set[str] = set()

            # Initialize tail cursor at current end of file so only live events stream
            # (client fetches initial history from GET /api/v1/snapshot)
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
