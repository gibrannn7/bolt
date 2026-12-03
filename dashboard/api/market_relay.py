import asyncio
import json
import logging
import math
import random
import time
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence, Set

import websockets

logger = logging.getLogger("bolt.dashboard.market_relay")


def _utc_now_ms_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


class HyperliquidMarketRelay:
    """
    On-demand, read-only Hyperliquid `allMids` WebSocket relay for BOLT v2.1.1.
    - Opens at most ONE shared upstream WS connection ONLY while >= 1 authenticated
      browser client is connected.
    - Closes upstream WS automatically after `idle_grace_sec` (default 15s) once the
      last client disconnects (zero idle CPU, RAM, or bandwidth).
    - Filters strictly to `watchlist_symbols | open_position_symbols` (refreshed every 10s).
    - Coalesces and broadcasts changed prices every `500ms` so mobile clients and a 2GB VPS
      stay lean and responsive.
    """

    def __init__(
        self,
        *,
        ws_url: str = "wss://api.hyperliquid.xyz/ws",
        watchlist_symbols: Sequence[str] = (
            "BTC",
            "ETH",
            "SOL",
            "HYPE",
            "NEAR",
            "kPEPE",
            "kBONK",
            "XRP",
            "SUI",
            "DOGE",
        ),
        open_symbols_provider: Optional[Callable[[], List[str]]] = None,
        idle_grace_sec: float = 15.0,
        broadcast_interval_sec: float = 0.5,
        open_symbols_refresh_sec: float = 10.0,
        ping_interval_sec: float = 20.0,
        ping_timeout_sec: float = 10.0,
        reconnect_base_sec: float = 1.0,
        reconnect_max_sec: float = 30.0,
        connect_fn: Optional[Callable[..., Any]] = None,
    ) -> None:
        self._ws_url = ws_url
        self._watchlist: List[str] = list(dict.fromkeys(s.strip() for s in watchlist_symbols if s.strip()))
        self._open_symbols_provider = open_symbols_provider
        self._idle_grace_sec = max(0.05, float(idle_grace_sec))
        self._broadcast_interval_sec = max(0.05, float(broadcast_interval_sec))
        self._open_symbols_refresh_sec = max(0.2, float(open_symbols_refresh_sec))
        self._ping_interval_sec = float(ping_interval_sec)
        self._ping_timeout_sec = float(ping_timeout_sec)
        self._reconnect_base_sec = max(0.05, float(reconnect_base_sec))
        self._reconnect_max_sec = max(self._reconnect_base_sec, float(reconnect_max_sec))
        self._connect_fn = connect_fn or websockets.connect

        self._lock = asyncio.Lock()
        self._clients: Set[Any] = set()
        self._shutting_down: bool = False

        self._upstream_task: Optional[asyncio.Task[None]] = None
        self._broadcast_task: Optional[asyncio.Task[None]] = None
        self._idle_close_task: Optional[asyncio.Task[None]] = None
        self._upstream_ws: Optional[Any] = None

        self._feed_status: str = "IDLE"
        self._open_symbols: List[str] = []
        self._last_open_refresh_mono: float = 0.0

        self._latest_mids: Dict[str, float] = {}
        self._last_broadcast_mids: Dict[str, float] = {}
        self._prev_mids: Dict[str, float] = {}
        self._session_open_mids: Dict[str, float] = {}

    @property
    def active_client_count(self) -> int:
        return len(self._clients)

    @property
    def feed_status(self) -> str:
        return self._feed_status

    @property
    def upstream_active(self) -> bool:
        return self._upstream_task is not None and not self._upstream_task.done()

    @property
    def tracked_symbols(self) -> Set[str]:
        return set(self._watchlist) | set(self._open_symbols)

    def _build_price_entry(self, sym: str, mid: float, prev: float) -> Dict[str, float]:
        ref_open = self._session_open_mids.get(sym, mid)
        session_pct = (
            round(((mid - ref_open) / ref_open) * 100.0, 2)
            if ref_open > 0.0
            else 0.0
        )
        return {
            "mid": mid,
            "prev": prev,
            "session_pct": session_pct,
        }

    def _build_snapshot_payload(self) -> str:
        tracked = self.tracked_symbols
        prices_map: Dict[str, Dict[str, float]] = {}
        for sym in self._open_symbols + self._watchlist:
            if sym in tracked and sym in self._latest_mids and sym not in prices_map:
                mid = self._latest_mids[sym]
                prev = self._prev_mids.get(sym, mid)
                prices_map[sym] = self._build_price_entry(sym, mid, prev)
        return json.dumps(
            {
                "type": "market_snapshot",
                "ts_utc": _utc_now_ms_iso(),
                "feed_status": self._feed_status,
                "watchlist": self._watchlist,
                "open_symbols": self._open_symbols,
                "prices": prices_map,
            },
            separators=(",", ":"),
        )

    async def _refresh_open_symbols(self, force: bool = False) -> None:
        if self._open_symbols_provider is None:
            return
        now_mono = time.monotonic()
        if not force and (now_mono - self._last_open_refresh_mono) < self._open_symbols_refresh_sec:
            return
        self._last_open_refresh_mono = now_mono
        try:
            fresh = await asyncio.to_thread(self._open_symbols_provider)
            self._open_symbols = list(dict.fromkeys(s.strip() for s in fresh if s and s.strip()))
        except Exception as exc:
            logger.debug("[DEBUG] Relay open symbol refresh skipped: %s", exc)

    async def register_client(self, ws: Any) -> None:
        async with self._lock:
            if self._shutting_down:
                return
            self._clients.add(ws)
            if self._idle_close_task is not None and not self._idle_close_task.done():
                self._idle_close_task.cancel()
                self._idle_close_task = None

            await self._refresh_open_symbols(force=(len(self._clients) == 1))

            if self._upstream_task is None or self._upstream_task.done():
                self._feed_status = "CONNECTING"
                self._upstream_task = asyncio.create_task(self._run_upstream_loop())
            if self._broadcast_task is None or self._broadcast_task.done():
                self._broadcast_task = asyncio.create_task(self._run_broadcast_loop())

            snapshot_payload = self._build_snapshot_payload()

        try:
            await asyncio.wait_for(ws.send_text(snapshot_payload), timeout=2.0)
        except Exception:
            await self.unregister_client(ws)

    async def unregister_client(self, ws: Any) -> None:
        async with self._lock:
            self._clients.discard(ws)
            if len(self._clients) == 0 and not self._shutting_down:
                if self._idle_close_task is None or self._idle_close_task.done():
                    self._idle_close_task = asyncio.create_task(self._idle_grace_shutdown())

    async def _idle_grace_shutdown(self) -> None:
        try:
            await asyncio.sleep(self._idle_grace_sec)
        except asyncio.CancelledError:
            return

        async with self._lock:
            if len(self._clients) > 0:
                return
            await self._stop_upstream_locked()

    async def _stop_upstream_locked(self) -> None:
        tasks_to_cancel: List[asyncio.Task[None]] = []
        if self._broadcast_task is not None and not self._broadcast_task.done():
            self._broadcast_task.cancel()
            tasks_to_cancel.append(self._broadcast_task)
        self._broadcast_task = None

        if self._upstream_task is not None and not self._upstream_task.done():
            self._upstream_task.cancel()
            tasks_to_cancel.append(self._upstream_task)
        self._upstream_task = None

        ws_handle = self._upstream_ws
        self._upstream_ws = None
        if ws_handle is not None:
            try:
                await asyncio.wait_for(ws_handle.close(), timeout=2.0)
            except Exception:
                pass

        for task in tasks_to_cancel:
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

        self._feed_status = "IDLE"
        self._last_broadcast_mids.clear()

    async def shutdown(self) -> None:
        async with self._lock:
            self._shutting_down = True
            if self._idle_close_task is not None and not self._idle_close_task.done():
                self._idle_close_task.cancel()
                try:
                    await self._idle_close_task
                except (asyncio.CancelledError, Exception):
                    pass
                self._idle_close_task = None

            clients_copy = list(self._clients)
            self._clients.clear()
            await self._stop_upstream_locked()

        for client in clients_copy:
            try:
                await asyncio.wait_for(client.close(code=1001, reason="Server shutdown"), timeout=1.0)
            except Exception:
                pass

    async def _broadcast_text(self, payload: str) -> None:
        clients_snapshot = list(self._clients)
        if not clients_snapshot:
            return

        async def _send_one(client: Any) -> Optional[Any]:
            try:
                await asyncio.wait_for(client.send_text(payload), timeout=2.0)
                return None
            except Exception:
                return client

        results = await asyncio.gather(*(_send_one(c) for c in clients_snapshot))
        dead = [c for c in results if c is not None]
        for client in dead:
            await self.unregister_client(client)

    async def _set_and_broadcast_status(self, new_status: str) -> None:
        if self._feed_status == new_status:
            return
        self._feed_status = new_status
        payload = json.dumps(
            {
                "type": "feed_status",
                "ts_utc": _utc_now_ms_iso(),
                "feed_status": new_status,
            },
            separators=(",", ":"),
        )
        await self._broadcast_text(payload)

    def _ingest_raw_message(self, raw_msg: Any) -> None:
        if isinstance(raw_msg, bytes):
            raw_msg = raw_msg.decode("utf-8", errors="ignore")
        if not isinstance(raw_msg, str) or not raw_msg:
            return
        try:
            obj = json.loads(raw_msg)
        except Exception:
            return
        if not isinstance(obj, dict):
            return

        mids_dict: Optional[Dict[str, Any]] = None
        if obj.get("channel") == "allMids":
            data = obj.get("data")
            if isinstance(data, dict) and isinstance(data.get("mids"), dict):
                mids_dict = data["mids"]
        elif isinstance(obj.get("mids"), dict):
            mids_dict = obj["mids"]

        if not mids_dict:
            return

        tracked = self.tracked_symbols
        for sym in tracked:
            raw_px = mids_dict.get(sym)
            if raw_px is None:
                continue
            try:
                val = float(raw_px)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(val) or val <= 0.0:
                continue
            self._latest_mids[sym] = val
            if sym not in self._session_open_mids:
                self._session_open_mids[sym] = val

    async def _run_upstream_loop(self) -> None:
        attempt = 0
        try:
            while not self._shutting_down:
                if len(self._clients) == 0 and attempt > 0:
                    break
                status_label = "CONNECTING" if attempt == 0 else "RECONNECTING"
                await self._set_and_broadcast_status(status_label)
                try:
                    async with self._connect_fn(
                        self._ws_url,
                        ping_interval=self._ping_interval_sec,
                        ping_timeout=self._ping_timeout_sec,
                        max_size=2_000_000,
                        close_timeout=5,
                    ) as ws:
                        self._upstream_ws = ws
                        sub_msg = json.dumps(
                            {
                                "method": "subscribe",
                                "subscription": {"type": "allMids"},
                            },
                            separators=(",", ":"),
                        )
                        await ws.send(sub_msg)
                        attempt = 0
                        await self._set_and_broadcast_status("LIVE")

                        async for raw_msg in ws:
                            if self._shutting_down:
                                break
                            self._ingest_raw_message(raw_msg)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning(
                        "[WARN] Hyperliquid upstream WS disconnected (attempt=%d): %s",
                        attempt + 1,
                        exc,
                    )
                finally:
                    self._upstream_ws = None

                if self._shutting_down or len(self._clients) == 0:
                    break

                await self._set_and_broadcast_status("RECONNECTING")
                base_delay = min(
                    self._reconnect_max_sec,
                    self._reconnect_base_sec * (2 ** min(attempt, 8)),
                )
                jittered = base_delay * random.uniform(0.85, 1.15)
                attempt += 1
                await asyncio.sleep(jittered)
        except asyncio.CancelledError:
            return
        finally:
            self._upstream_ws = None

    async def _run_broadcast_loop(self) -> None:
        try:
            while not self._shutting_down:
                await asyncio.sleep(self._broadcast_interval_sec)
                if self._shutting_down:
                    break
                if len(self._clients) == 0:
                    continue

                await self._refresh_open_symbols(force=False)
                tracked = self.tracked_symbols

                changed: Dict[str, Dict[str, float]] = {}
                for sym in tracked:
                    mid = self._latest_mids.get(sym)
                    if mid is None:
                        continue
                    last_sent = self._last_broadcast_mids.get(sym)
                    if last_sent is not None and mid == last_sent:
                        continue
                    prev = last_sent if last_sent is not None else mid
                    self._prev_mids[sym] = prev
                    self._last_broadcast_mids[sym] = mid
                    changed[sym] = self._build_price_entry(sym, mid, prev)

                if changed:
                    payload = json.dumps(
                        {
                            "type": "market_tick",
                            "ts_utc": _utc_now_ms_iso(),
                            "feed_status": self._feed_status,
                            "prices": changed,
                        },
                        separators=(",", ":"),
                    )
                    await self._broadcast_text(payload)
        except asyncio.CancelledError:
            return
