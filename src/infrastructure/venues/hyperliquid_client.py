import asyncio
import hashlib
import logging
import time
from decimal import Decimal, ROUND_DOWN
from typing import Any, Callable, Dict, List, Optional
import httpx

from src.config.settings import Settings
from src.domain.dtos import (
    ApprovedOrderDTO,
    CandleDTO,
    HyperliquidAssetContextDTO,
    OISnapshotDTO,
)
from src.domain.enums import ExecutionMode, ExecutionOrderType, SignalDirection
from src.domain.interfaces import (
    HyperliquidVenueAdapter,
    OISnapshotRepositoryProtocol,
)
from src.domain.precision import (
    hyperliquid_size_quantum,
    infer_sz_decimals_from_step,
    round_hyperliquid_price,
    safe_decimal,
)

logger = logging.getLogger(__name__)

_ZERO_ADDRESS = "0x0000000000000000000000000000000000000000"


def generate_deterministic_cloid(order_id: str, leg: str = "entry") -> str:
    """
    Generates a deterministic 128-bit hex client order ID (`0x` + 32 hex chars)
    per @docs/hyperliquid_api.md (`cloid`).
    """
    digest = hashlib.sha256(f"bolt:{order_id}:{leg}".encode("utf-8")).hexdigest()[:32]
    return f"0x{digest}"


def parse_hl_order_status(status_item: Any) -> Dict[str, Any]:
    """
    Strictly parses a single Hyperliquid exchange `statuses[i]` entry per
    @docs/hyperliquid_api.md (`error`, `resting`, `filled`, `success`,
    `waitingForTrigger`, or `waitingForFill`).
    """
    if status_item in ("success", "waitingForTrigger", "waitingForFill"):
        return {"state": str(status_item), "oid": ""}
    if not isinstance(status_item, dict):
        return {"state": "error", "error": f"Unexpected status payload: {status_item!r}"}
    if "error" in status_item:
        return {"state": "error", "error": str(status_item["error"])}
    if "filled" in status_item and isinstance(status_item["filled"], dict):
        filled = status_item["filled"]
        return {
            "state": "filled",
            "total_sz": safe_decimal(filled.get("totalSz"), Decimal("0")),
            "avg_px": safe_decimal(filled.get("avgPx"), Decimal("0")),
            "oid": str(filled.get("oid") or ""),
        }
    if "resting" in status_item and isinstance(status_item["resting"], dict):
        resting = status_item["resting"]
        return {
            "state": "resting",
            "oid": str(resting.get("oid") or ""),
        }
    return {"state": "error", "error": f"Unrecognized status payload: {status_item!r}"}


class HyperliquidClient(HyperliquidVenueAdapter):
    """
    Production async client for Hyperliquid Info & Exchange endpoints.
    Strictly implements @docs/hyperliquid_api.md including:
    - Isolated leverage configuration (`update_leverage(2, coin, is_cross=False)`)
    - API/Agent wallet support (`account_address=settings.hyperliquid_wallet_address`)
    - Deterministic 128-bit `cloid` idempotency
    - Atomic bracket orders (`bulk_orders(..., grouping="normalTpsl")`) with reduce-only SL & TP
    - Strict `statuses` verification and immediate IOC reduce-only flattening on partial/unprotected fills
    - Live cancel, market flatten, trailing breakeven SL replacement, and clearinghouse/openOrders/userFills queries
    """

    LIVE_IOC_ENTRY_SLIPPAGE_PCT: Decimal = Decimal("0.0035")
    LIVE_SL_MARKET_SLIPPAGE_PCT: Decimal = Decimal("0.03")

    def __init__(
        self,
        settings: Settings,
        oi_repository: Optional[OISnapshotRepositoryProtocol] = None,
        http_client: Optional[httpx.AsyncClient] = None,
        exchange: Optional[Any] = None,
        exchange_factory: Optional[Callable[[], Any]] = None,
        max_retries: int = 3,
        base_backoff_sec: float = 0.5,
    ) -> None:
        self._settings = settings
        self._oi_repo = oi_repository
        self._external_client = http_client is not None
        self._client = http_client or httpx.AsyncClient(
            timeout=httpx.Timeout(15.0, connect=5.0),
            headers={"Content-Type": "application/json"},
        )
        self._exchange: Optional[Any] = exchange
        self._external_exchange: bool = exchange is not None or exchange_factory is not None
        self._exchange_factory = exchange_factory
        self._max_retries = max_retries
        self._base_backoff_sec = base_backoff_sec
        self._candle_semaphore = asyncio.Semaphore(3)

    async def close(self) -> None:
        if not self._external_client:
            await self._client.aclose()

    def _resolve_sdk_base_url(self) -> str:
        url = self._settings.hyperliquid_exchange_url.strip().rstrip("/")
        if url.endswith("/exchange"):
            return url[: -len("/exchange")]
        return url or "https://api.hyperliquid.xyz"

    def _to_sdk_cloid(self, cloid_hex: str) -> Any:
        try:
            from hyperliquid.utils.types import Cloid  # type: ignore[import-untyped]

            return Cloid.from_str(cloid_hex)
        except Exception:
            return cloid_hex

    def _get_or_create_exchange(self) -> Any:
        if self._exchange is not None:
            return self._exchange
        if self._exchange_factory is not None:
            self._exchange = self._exchange_factory()
            return self._exchange

        private_key = self._settings.get_hyperliquid_private_key()
        if not private_key:
            raise RuntimeError(
                "[ERROR] HYPERLIQUID_PRIVATE_KEY is required for live Hyperliquid execution"
            )
        account_address = self._settings.hyperliquid_wallet_address.strip()
        if not account_address or account_address.lower() == _ZERO_ADDRESS:
            raise RuntimeError(
                "[ERROR] Non-zero HYPERLIQUID_WALLET_ADDRESS is required for live Hyperliquid execution"
            )

        from eth_account import Account
        from hyperliquid.exchange import Exchange  # type: ignore[import-untyped]

        account = Account.from_key(private_key)
        base_url = self._resolve_sdk_base_url()
        self._exchange = Exchange(
            account,
            base_url,
            account_address=account_address,
        )
        return self._exchange

    async def _post_info(self, payload: Dict[str, Any]) -> Any:
        last_exc: Optional[Exception] = None
        for attempt in range(self._max_retries):
            try:
                response = await self._client.post(
                    self._settings.hyperliquid_info_url,
                    json=payload,
                )
                response.raise_for_status()
                return response.json()
            except (httpx.HTTPError, ValueError) as exc:
                last_exc = exc
                wait_sec = self._base_backoff_sec * (2**attempt)
                err_detail = f"{type(exc).__name__}: {exc}" if str(exc) else repr(exc)
                logger.warning(
                    "[WARN] Hyperliquid Info API call failed (attempt %d/%d): %s",
                    attempt + 1,
                    self._max_retries,
                    err_detail,
                )
                if attempt + 1 < self._max_retries:
                    await asyncio.sleep(wait_sec)
        err_final = (
            f"{type(last_exc).__name__}: {last_exc}"
            if last_exc and str(last_exc)
            else repr(last_exc)
        )
        raise RuntimeError(
            f"[ERROR] Hyperliquid Info API failed after {self._max_retries} attempts: {err_final}"
        )

    async def fetch_meta_and_asset_ctxs(
        self,
        dex: str = "",
    ) -> List[HyperliquidAssetContextDTO]:
        """
        Calls POST https://api.hyperliquid.xyz/info with {"type": "metaAndAssetCtxs"}.
        Parses universe metadata and live asset contexts into HyperliquidAssetContextDTOs.
        """
        payload: Dict[str, Any] = {"type": "metaAndAssetCtxs"}
        if dex:
            payload["dex"] = dex

        data = await self._post_info(payload)
        if not isinstance(data, list) or len(data) < 2:
            raise ValueError("[ERROR] Unexpected metaAndAssetCtxs response structure")

        meta_block = data[0]
        ctxs_block = data[1]
        universe = meta_block.get("universe", []) if isinstance(meta_block, dict) else []
        if not isinstance(ctxs_block, list):
            raise ValueError("[ERROR] assetCtxs block is not a list")

        results: List[HyperliquidAssetContextDTO] = []
        for idx, (u_item, ctx_item) in enumerate(zip(universe, ctxs_block)):
            if not isinstance(u_item, dict) or not isinstance(ctx_item, dict):
                continue
            if u_item.get("isDelisted", False):
                continue

            coin = str(u_item.get("name", "")).strip()
            if not coin:
                continue

            sz_decimals = max(0, int(u_item.get("szDecimals", 2)))
            max_leverage = max(1, int(u_item.get("maxLeverage", 1)))

            day_ntl_vlm = safe_decimal(ctx_item.get("dayNtlVlm"), Decimal("0"))
            funding_hourly = float(safe_decimal(ctx_item.get("funding"), Decimal("0")))
            open_interest = float(safe_decimal(ctx_item.get("openInterest"), Decimal("0")))
            mark_px = safe_decimal(ctx_item.get("markPx"), Decimal("0"))
            mid_px = safe_decimal(ctx_item.get("midPx"), mark_px)
            if mid_px <= Decimal("0"):
                mid_px = mark_px
            oracle_px = safe_decimal(ctx_item.get("oraclePx"), mark_px)
            prev_day_px = safe_decimal(ctx_item.get("prevDayPx"), mark_px)

            impact_pxs = ctx_item.get("impactPxs")
            impact_bid: Optional[Decimal] = None
            impact_ask: Optional[Decimal] = None
            if isinstance(impact_pxs, list) and len(impact_pxs) >= 2:
                bid_dec = safe_decimal(impact_pxs[0], Decimal("-1"))
                ask_dec = safe_decimal(impact_pxs[1], Decimal("-1"))
                if bid_dec > Decimal("0"):
                    impact_bid = bid_dec
                if ask_dec > Decimal("0"):
                    impact_ask = ask_dec

            results.append(
                HyperliquidAssetContextDTO(
                    coin=coin,
                    asset_index=idx,
                    sz_decimals=sz_decimals,
                    max_leverage=max_leverage,
                    day_ntl_vlm=day_ntl_vlm,
                    funding_hourly=funding_hourly,
                    open_interest=open_interest,
                    mark_px=mark_px,
                    mid_px=mid_px,
                    oracle_px=oracle_px,
                    prev_day_px=prev_day_px,
                    impact_bid_px=impact_bid,
                    impact_ask_px=impact_ask,
                )
            )
        return results

    async def fetch_l2_top_of_book(
        self,
        coin: str,
    ) -> Optional[Dict[str, Decimal]]:
        """
        Fetches Hyperliquid L2 orderbook top-of-book (`{"type": "l2Book", "coin": coin}`).
        Returns `{"best_bid", "best_ask", "bid_sz", "ask_sz", "spread"}` or `None` on failure.
        Performs a single fast non-retrying POST so transient L2 errors never block execution.
        """
        if self._external_exchange and not self._external_client:
            return None
        try:
            response = await self._client.post(
                self._settings.hyperliquid_info_url,
                json={"type": "l2Book", "coin": coin},
                timeout=2.0,
            )
            if response.status_code != 200:
                return None
            data = response.json()
            if not isinstance(data, dict):
                return None
            levels = data.get("levels")
            if not isinstance(levels, list) or len(levels) < 2:
                return None
            bids = levels[0] if isinstance(levels[0], list) else []
            asks = levels[1] if isinstance(levels[1], list) else []
            if not bids or not asks:
                return None
            top_bid = bids[0] if isinstance(bids[0], dict) else {}
            top_ask = asks[0] if isinstance(asks[0], dict) else {}
            best_bid = safe_decimal(top_bid.get("px"), Decimal("-1"))
            best_ask = safe_decimal(top_ask.get("px"), Decimal("-1"))
            bid_sz = safe_decimal(top_bid.get("sz"), Decimal("0"))
            ask_sz = safe_decimal(top_ask.get("sz"), Decimal("0"))
            if best_bid <= Decimal("0") or best_ask <= Decimal("0") or best_ask < best_bid:
                return None
            return {
                "best_bid": best_bid,
                "best_ask": best_ask,
                "bid_sz": bid_sz,
                "ask_sz": ask_sz,
                "spread": best_ask - best_bid,
            }
        except Exception as exc:
            logger.debug("[WARN] Hyperliquid l2Book fetch failed for %s: %s", coin, exc)
            return None

    async def fetch_candles(
        self,
        coin: str,
        interval: str,
        start_time_ms: int,
        end_time_ms: int,
    ) -> List[CandleDTO]:
        """
        Calls POST https://api.hyperliquid.xyz/info with {"type": "candleSnapshot", ...}.
        Strictly throttled via asyncio.Semaphore(3) to prevent HTTP 429 rate limits.
        """
        payload = {
            "type": "candleSnapshot",
            "req": {
                "coin": coin,
                "interval": interval,
                "startTime": start_time_ms,
                "endTime": end_time_ms,
            },
        }
        async with self._candle_semaphore:
            raw_candles = await self._post_info(payload)
        if not isinstance(raw_candles, list):
            return []

        candles: List[CandleDTO] = []
        for item in raw_candles:
            if not isinstance(item, dict):
                continue
            open_px = safe_decimal(item.get("o"), Decimal("0"))
            high_px = safe_decimal(item.get("h"), Decimal("0"))
            low_px = safe_decimal(item.get("l"), Decimal("0"))
            close_px = safe_decimal(item.get("c"), Decimal("0"))
            vol = safe_decimal(item.get("v"), Decimal("0"))
            if close_px <= Decimal("0") or high_px < low_px:
                continue
            candles.append(
                CandleDTO(
                    timestamp_open_ms=int(item.get("t", 0)),
                    timestamp_close_ms=int(item.get("T", 0)),
                    symbol=str(item.get("s", coin)),
                    interval=str(item.get("i", interval)),
                    open=open_px,
                    high=high_px,
                    low=low_px,
                    close=close_px,
                    volume=max(Decimal("0"), vol),
                    num_trades=int(item.get("n", 0)),
                )
            )
        candles.sort(key=lambda c: c.timestamp_open_ms)
        return candles

    async def fetch_clearinghouse_state(self, user_address: Optional[str] = None) -> Dict[str, Any]:
        """
        Calls POST https://api.hyperliquid.xyz/info with {"type": "clearinghouseState", "user": ...}.
        """
        address = (user_address or self._settings.hyperliquid_wallet_address).strip()
        payload = {
            "type": "clearinghouseState",
            "user": address,
        }
        data = await self._post_info(payload)
        return dict(data) if isinstance(data, dict) else {}

    async def fetch_open_orders(self, user_address: Optional[str] = None) -> List[Dict[str, Any]]:
        """
        Calls POST https://api.hyperliquid.xyz/info with {"type": "openOrders", "user": ...}.
        """
        address = (user_address or self._settings.hyperliquid_wallet_address).strip()
        payload = {
            "type": "openOrders",
            "user": address,
        }
        data = await self._post_info(payload)
        return [dict(item) for item in data if isinstance(item, dict)] if isinstance(data, list) else []

    async def fetch_user_fills(
        self,
        user_address: Optional[str] = None,
        start_time_ms: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """
        Calls POST https://api.hyperliquid.xyz/info with {"type": "userFills"|"userFillsByTime", ...}.
        """
        address = (user_address or self._settings.hyperliquid_wallet_address).strip()
        if start_time_ms is not None:
            payload: Dict[str, Any] = {
                "type": "userFillsByTime",
                "user": address,
                "startTime": int(start_time_ms),
            }
        else:
            payload = {
                "type": "userFills",
                "user": address,
            }
        data = await self._post_info(payload)
        return [dict(item) for item in data if isinstance(item, dict)] if isinstance(data, list) else []

    async def record_oi_snapshots_and_get_metrics(
        self,
        assets: List[HyperliquidAssetContextDTO],
        current_epoch_ms: Optional[int] = None,
    ) -> Dict[str, Dict[str, Optional[float]]]:
        """
        Stores 5-minute Open Interest & funding snapshots into SQLite WAL `hl_oi_snapshots`,
        prunes snapshots older than 24h, and computes `oi_delta_1h_pct`, `oi_delta_15m_pct`,
        and `funding_rate_1h_delta` for each coin.
        """
        empty = {
            asset.coin: {
                "oi_delta_1h_pct": None,
                "oi_delta_15m_pct": None,
                "funding_rate_1h_delta": None,
            }
            for asset in assets
        }
        if self._oi_repo is None or not assets:
            return empty

        now_ms = current_epoch_ms if current_epoch_ms is not None else int(time.time() * 1000)
        snapshots = [
            OISnapshotDTO(
                coin=asset.coin,
                timestamp_epoch_ms=now_ms,
                open_interest=asset.open_interest,
                mark_px=float(asset.mark_px),
                funding_rate=asset.funding_hourly,
            )
            for asset in assets
        ]
        await self._oi_repo.insert_snapshots_bulk(snapshots)
        await self._oi_repo.retain_recent_window(now_ms)

        if hasattr(self._oi_repo, "get_microstructure_deltas_bulk"):
            current_states = {
                asset.coin: (asset.open_interest, asset.funding_hourly)
                for asset in assets
            }
            return await self._oi_repo.get_microstructure_deltas_bulk(  # type: ignore[attr-defined]
                current_states=current_states,
                current_epoch_ms=now_ms,
            )

        metrics: Dict[str, Dict[str, Optional[float]]] = {}
        for asset in assets:
            metrics[asset.coin] = await self._oi_repo.get_microstructure_deltas(
                coin=asset.coin,
                current_oi=asset.open_interest,
                current_funding_rate=asset.funding_hourly,
                current_epoch_ms=now_ms,
            )
        return metrics

    async def record_oi_snapshots_and_get_deltas(
        self,
        assets: List[HyperliquidAssetContextDTO],
        current_epoch_ms: Optional[int] = None,
    ) -> Dict[str, Optional[float]]:
        """
        Stores 5-minute Open Interest & funding snapshots into SQLite WAL `hl_oi_snapshots`,
        prunes snapshots older than 24h, and returns 1h OI delta % for each coin.
        """
        metrics = await self.record_oi_snapshots_and_get_metrics(
            assets, current_epoch_ms=current_epoch_ms
        )
        return {
            asset.coin: metrics.get(asset.coin, {}).get("oi_delta_1h_pct")
            for asset in assets
        }

    @staticmethod
    def quantize_size(
        size: Decimal,
        sz_decimals_or_tick: Decimal = Decimal("0.01"),
        sz_decimals: Optional[int] = None,
    ) -> float:
        quantum = hyperliquid_size_quantum(
            sz_decimals=sz_decimals,
            fallback_step=sz_decimals_or_tick,
        )
        rounded = size.quantize(quantum, rounding=ROUND_DOWN)
        return float(rounded)

    @staticmethod
    def _extract_statuses(sdk_response: Any) -> List[Dict[str, Any]]:
        if not isinstance(sdk_response, dict):
            raise RuntimeError(f"[ERROR] Unexpected Hyperliquid SDK response: {sdk_response!r}")
        if sdk_response.get("status") != "ok":
            raise RuntimeError(f"[ERROR] Hyperliquid exchange returned error status: {sdk_response!r}")
        raw_statuses = (
            sdk_response.get("response", {})
            .get("data", {})
            .get("statuses", [])
        )
        if not isinstance(raw_statuses, list):
            raise RuntimeError(f"[ERROR] Hyperliquid statuses missing or invalid: {sdk_response!r}")
        return [parse_hl_order_status(item) for item in raw_statuses]

    @classmethod
    def _compute_sl_limit_price(
        cls,
        sl_trigger_px: Decimal,
        is_long: bool,
        sz_decimals: int,
    ) -> Decimal:
        """
        Applies a protective +/-3.0% worst-price slippage buffer on Hyperliquid `isMarket: True`
        stop-loss triggers while preserving exact `triggerPx`:
        - Closing a LONG (sell SL): limit_px = triggerPx * (1 - 0.03)
        - Closing a SHORT (buy SL): limit_px = triggerPx * (1 + 0.03)
        """
        if is_long:
            raw = max(
                Decimal("0.000001"),
                sl_trigger_px * (Decimal("1") - cls.LIVE_SL_MARKET_SLIPPAGE_PCT),
            )
        else:
            raw = sl_trigger_px * (Decimal("1") + cls.LIVE_SL_MARKET_SLIPPAGE_PCT)
        return round_hyperliquid_price(raw, sz_decimals=sz_decimals)

    async def _refresh_live_entry_price(
        self,
        symbol: str,
        fallback_px: Decimal,
    ) -> Decimal:
        if self._external_exchange and not self._external_client:
            return fallback_px
        try:
            ctxs = await self.fetch_meta_and_asset_ctxs()
            for ctx in ctxs:
                if ctx.coin == symbol:
                    live_px = ctx.mid_px if ctx.mid_px > Decimal("0") else ctx.mark_px
                    if live_px.is_finite() and live_px > Decimal("0"):
                        return live_px
        except Exception as exc:
            logger.warning(
                "[WARN] Hyperliquid live entry price refresh failed for %s (using order limit %s): %s",
                symbol,
                fallback_px,
                exc,
            )
        return fallback_px

    async def _resolve_trigger_oids_by_cloid(
        self,
        symbol: str,
        cloids: List[str],
    ) -> Dict[str, str]:
        if not cloids or (self._external_exchange and not self._external_client):
            return {}
        target_set = {c.lower() for c in cloids if c}
        if not target_set:
            return {}
        resolved: Dict[str, str] = {}
        try:
            open_orders = await self.fetch_open_orders()
            for item in open_orders:
                if str(item.get("coin") or "") != symbol:
                    continue
                item_cloid = str(item.get("cloid") or "").strip().lower()
                item_oid = item.get("oid")
                if item_cloid in target_set and item_oid is not None:
                    resolved[item_cloid] = str(item_oid)
        except Exception as exc:
            logger.warning(
                "[WARN] Hyperliquid openOrders cloid lookup failed for %s: %s",
                symbol,
                exc,
            )
        return resolved

    async def place_order(
        self,
        order: ApprovedOrderDTO,
        execution_mode: Optional[ExecutionMode] = None,
    ) -> Dict[str, object]:
        """
        Executes an ApprovedOrderDTO on Hyperliquid:
        - PAPER mode: deterministic simulated fill (never touches keys or live Exchange SDK).
        - SEMI_AUTO / FULL_AUTO: configures isolated 2x leverage, refreshes live price with
          bounded +/-0.35% IOC entry buffer, attaches deterministic 128-bit cloids, submits
          atomic IOC entry + reduce-only SL (+/-3.0% market trigger limit_px buffer) + reduce-only TP
          via `bulk_orders(..., grouping="normalTpsl")`, accepts `"waitingForTrigger"` / `"waitingForFill"`
          trigger legs (resolving OIDs via `openOrders` by `cloid`), and immediately flattens any
          partial or errored bracket via reduce-only IOC order.
        """
        effective_mode = execution_mode or self._settings.execution_mode
        resolved_sz_decimals = infer_sz_decimals_from_step(
            sz_decimals=order.sz_decimals,
            sz_decimals_or_tick=order.sz_decimals_or_tick,
        )
        quantum = hyperliquid_size_quantum(
            sz_decimals=resolved_sz_decimals,
            fallback_step=order.sz_decimals_or_tick,
        )
        is_buy = order.direction == SignalDirection.LONG
        rounded_sz_dec = order.position_size_units.quantize(quantum, rounding=ROUND_DOWN)
        rounded_sz = float(rounded_sz_dec)
        entry_px_dec = round_hyperliquid_price(
            order.entry_price_limit,
            sz_decimals=resolved_sz_decimals,
        )
        sl_px_dec = round_hyperliquid_price(
            order.stop_loss_price,
            sz_decimals=resolved_sz_decimals,
        )
        tp_px_dec = round_hyperliquid_price(
            order.take_profit_price,
            sz_decimals=resolved_sz_decimals,
        )
        limit_px = float(entry_px_dec)

        if effective_mode == ExecutionMode.PAPER:
            logger.info(
                "[ORDER] PAPER fill on HYPERLIQUID: %s %s sz=%s px=%s",
                order.direction.value,
                order.symbol_or_market_id,
                rounded_sz,
                limit_px,
            )
            return {
                "status": "ok",
                "mode": "PAPER",
                "order_id": order.order_id,
                "symbol": order.symbol_or_market_id,
                "is_buy": is_buy,
                "size": rounded_sz,
                "filled_size": rounded_sz,
                "limit_px": limit_px,
                "avg_px": limit_px,
            }

        if rounded_sz_dec <= Decimal("0"):
            raise RuntimeError(
                f"[ERROR] Hyperliquid quantized size <= 0 for {order.symbol_or_market_id}"
            )

        exchange = self._get_or_create_exchange()

        # 1. Enforce isolated leverage before entry (bounded [2, 4] from dynamic House-Money regime)
        target_leverage = max(2, min(4, int(order.max_leverage_applied)))
        lev_resp = await asyncio.to_thread(
            exchange.update_leverage,
            target_leverage,
            order.symbol_or_market_id,
            False,
        )
        if isinstance(lev_resp, dict) and lev_resp.get("status") not in (None, "ok"):
            raise RuntimeError(
                f"[ERROR] Hyperliquid update_leverage({target_leverage}x isolated) failed for {order.symbol_or_market_id}: {lev_resp}"
            )

        sl_limit_px_dec = self._compute_sl_limit_price(
            sl_trigger_px=sl_px_dec,
            is_long=is_buy,
            sz_decimals=resolved_sz_decimals,
        )

        # 1b. BOLT v3.0 Maker-First Post-Only (Alo) Attempt on L2 Top-of-Book (LIVE only)
        if self._settings.maker_first_enabled and hasattr(exchange, "order"):
            top_book = await self.fetch_l2_top_of_book(order.symbol_or_market_id)
            if top_book is not None:
                maker_px_raw = top_book["best_bid"] if is_buy else top_book["best_ask"]
                maker_px_dec = round_hyperliquid_price(
                    maker_px_raw, sz_decimals=resolved_sz_decimals
                )
                valid_maker_bracket = (
                    (sl_px_dec < maker_px_dec < tp_px_dec)
                    if is_buy
                    else (tp_px_dec < maker_px_dec < sl_px_dec)
                ) and (
                    entry_px_dec > Decimal("0")
                    and abs(maker_px_dec - entry_px_dec) / entry_px_dec <= Decimal("0.005")
                )
                if valid_maker_bracket:
                    maker_cloid = generate_deterministic_cloid(order.order_id, "maker")
                    try:
                        maker_resp = await asyncio.to_thread(
                            exchange.order,
                            order.symbol_or_market_id,
                            is_buy,
                            rounded_sz,
                            float(maker_px_dec),
                            {"limit": {"tif": "Alo"}},
                            False,
                            self._to_sdk_cloid(maker_cloid),
                        )
                        maker_parsed = self._extract_statuses(maker_resp)
                        m_st = maker_parsed[0] if maker_parsed else {"state": "error"}
                        maker_filled_sz = Decimal("0")
                        maker_avg_px = maker_px_dec
                        maker_oid = str(m_st.get("oid") or "")

                        if m_st["state"] == "filled":
                            maker_filled_sz = m_st.get("total_sz", Decimal("0"))
                            maker_avg_px = m_st.get("avg_px", maker_px_dec)
                        elif m_st["state"] == "resting" and maker_oid:
                            deadline = time.monotonic() + float(
                                self._settings.maker_timeout_seconds
                            )
                            while time.monotonic() < deadline:
                                await asyncio.sleep(0.5)
                                open_orders = await self.fetch_open_orders()
                                still_resting = any(
                                    str(o.get("oid") or "") == maker_oid
                                    for o in open_orders
                                )
                                if not still_resting:
                                    break
                            ch_after = await self.fetch_clearinghouse_state()
                            for item in ch_after.get("assetPositions", []) or []:
                                pos = item.get("position", {}) if isinstance(item, dict) else {}
                                if str(pos.get("coin") or "") == order.symbol_or_market_id:
                                    szi = safe_decimal(pos.get("szi"), Decimal("0"))
                                    if (is_buy and szi > Decimal("0")) or (
                                        not is_buy and szi < Decimal("0")
                                    ):
                                        maker_filled_sz = abs(szi)
                                        epx = safe_decimal(pos.get("entryPx"), maker_px_dec)
                                        if epx > Decimal("0"):
                                            maker_avg_px = epx
                                        break
                            if maker_filled_sz < (rounded_sz_dec - quantum / Decimal("2")):
                                try:
                                    await self.cancel_order(
                                        order.symbol_or_market_id,
                                        maker_oid,
                                        execution_mode=effective_mode,
                                    )
                                except Exception:
                                    pass

                        if maker_filled_sz >= (rounded_sz_dec - quantum / Decimal("2")):
                            # Attach protective reduce-only SL & TP trigger legs immediately
                            sl_cloid_m = generate_deterministic_cloid(order.order_id, "sl")
                            tp_cloid_m = generate_deterministic_cloid(order.order_id, "tp")
                            sl_res = await self.replace_stop_loss_trigger(
                                symbol=order.symbol_or_market_id,
                                is_long=is_buy,
                                size=maker_filled_sz,
                                new_stop_price=sl_px_dec,
                                sz_decimals=resolved_sz_decimals,
                                old_sl_order_id=None,
                                order_id=order.order_id,
                                execution_mode=effective_mode,
                            )
                            tp_oid_m: Optional[str] = None
                            try:
                                tp_sdk_resp = await asyncio.to_thread(
                                    exchange.order,
                                    order.symbol_or_market_id,
                                    not is_buy,
                                    float(maker_filled_sz),
                                    float(tp_px_dec),
                                    {
                                        "trigger": {
                                            "triggerPx": float(tp_px_dec),
                                            "isMarket": True,
                                            "tpsl": "tp",
                                        }
                                    },
                                    True,
                                    self._to_sdk_cloid(tp_cloid_m),
                                )
                                tp_p = self._extract_statuses(tp_sdk_resp)
                                if tp_p and tp_p[0]["state"] != "error":
                                    tp_oid_m = str(tp_p[0].get("oid") or "") or None
                            except Exception as tp_exc:
                                logger.warning(
                                    "[WARN] Maker fill TP trigger attach failed for %s: %s",
                                    order.symbol_or_market_id,
                                    tp_exc,
                                )
                            logger.info(
                                "[ORDER] LIVE MAKER (Alo) filled on HYPERLIQUID: %s %s filled=%s avg_px=%s oid=%s sl_oid=%s tp_oid=%s",
                                order.direction.value,
                                order.symbol_or_market_id,
                                maker_filled_sz,
                                maker_avg_px,
                                maker_oid,
                                sl_res.get("sl_order_id"),
                                tp_oid_m,
                            )
                            return {
                                "status": "ok",
                                "mode": "LIVE",
                                "execution_order_type": ExecutionOrderType.MAKER.value,
                                "order_id": order.order_id,
                                "exchange_order_id": maker_oid,
                                "sl_order_id": sl_res.get("sl_order_id"),
                                "tp_order_id": tp_oid_m,
                                "cloid": maker_cloid,
                                "symbol": order.symbol_or_market_id,
                                "is_buy": is_buy,
                                "size": float(maker_filled_sz),
                                "filled_size": float(maker_filled_sz),
                                "limit_px": float(maker_px_dec),
                                "avg_px": float(maker_avg_px),
                                "sdk_response": maker_resp,
                            }
                        elif maker_filled_sz > Decimal("0"):
                            # Partial maker fill -> flatten before IOC fallback so size stays exact
                            await self.close_position_market(
                                symbol=order.symbol_or_market_id,
                                is_long=is_buy,
                                size=maker_filled_sz,
                                reference_price=maker_avg_px,
                                sz_decimals=resolved_sz_decimals,
                                execution_mode=effective_mode,
                            )
                    except Exception as maker_exc:
                        logger.warning(
                            "[WARN] Maker-First Alo attempt on %s fell back to IOC: %s",
                            order.symbol_or_market_id,
                            maker_exc,
                        )

        # 2. Refresh live reference price & apply bounded IOC entry (+0.35%/-0.35%) & SL (-3%/+3%) buffers
        ref_entry_px = await self._refresh_live_entry_price(
            order.symbol_or_market_id,
            entry_px_dec,
        )
        if is_buy:
            raw_ioc_entry_px = ref_entry_px * (
                Decimal("1") + self.LIVE_IOC_ENTRY_SLIPPAGE_PCT
            )
        else:
            raw_ioc_entry_px = max(
                Decimal("0.000001"),
                ref_entry_px * (Decimal("1") - self.LIVE_IOC_ENTRY_SLIPPAGE_PCT),
            )
        ioc_entry_px_dec = round_hyperliquid_price(
            raw_ioc_entry_px,
            sz_decimals=resolved_sz_decimals,
        )
        if (is_buy and not (sl_px_dec < ioc_entry_px_dec < tp_px_dec)) or (
            not is_buy and not (tp_px_dec < ioc_entry_px_dec < sl_px_dec)
        ):
            raise RuntimeError(
                f"[ERROR] Hyperliquid live IOC entry price {ioc_entry_px_dec} for {order.symbol_or_market_id} "
                f"drifted outside bracket (SL={sl_px_dec}, TP={tp_px_dec}); aborting order"
            )

        # 3. Build deterministic 128-bit cloids & atomic 3-leg normalTpsl bracket
        entry_cloid_hex = generate_deterministic_cloid(order.order_id, "entry")
        sl_cloid_hex = generate_deterministic_cloid(order.order_id, "sl")
        tp_cloid_hex = generate_deterministic_cloid(order.order_id, "tp")

        order_requests = [
            {
                "coin": order.symbol_or_market_id,
                "is_buy": is_buy,
                "sz": rounded_sz,
                "limit_px": float(ioc_entry_px_dec),
                "order_type": {"limit": {"tif": "Ioc"}},
                "reduce_only": False,
                "cloid": self._to_sdk_cloid(entry_cloid_hex),
            },
            {
                "coin": order.symbol_or_market_id,
                "is_buy": not is_buy,
                "sz": rounded_sz,
                "limit_px": float(sl_limit_px_dec),
                "order_type": {
                    "trigger": {
                        "triggerPx": float(sl_px_dec),
                        "isMarket": True,
                        "tpsl": "sl",
                    }
                },
                "reduce_only": True,
                "cloid": self._to_sdk_cloid(sl_cloid_hex),
            },
            {
                "coin": order.symbol_or_market_id,
                "is_buy": not is_buy,
                "sz": rounded_sz,
                "limit_px": float(tp_px_dec),
                "order_type": {
                    "trigger": {
                        "triggerPx": float(tp_px_dec),
                        "isMarket": True,
                        "tpsl": "tp",
                    }
                },
                "reduce_only": True,
                "cloid": self._to_sdk_cloid(tp_cloid_hex),
            },
        ]

        sdk_response = await asyncio.to_thread(
            exchange.bulk_orders,
            order_requests,
            grouping="normalTpsl",
        )
        parsed = self._extract_statuses(sdk_response)
        if not parsed:
            raise RuntimeError(
                f"[ERROR] Hyperliquid bulk_orders returned empty statuses for {order.symbol_or_market_id}"
            )

        entry_st = parsed[0]
        if entry_st["state"] == "error":
            raise RuntimeError(
                f"[ERROR] Hyperliquid entry order rejected for {order.symbol_or_market_id}: {entry_st['error']}"
            )

        if entry_st["state"] == "resting":
            # Defensive: IOC order should never rest; cancel immediately so no phantom position exists
            resting_oid = entry_st.get("oid")
            if resting_oid:
                try:
                    await self.cancel_order(
                        order.symbol_or_market_id,
                        resting_oid,
                        execution_mode=effective_mode,
                    )
                except Exception as exc:
                    logger.warning("[WARN] Failed to cancel unexpected resting IOC oid=%s: %s", resting_oid, exc)
            raise RuntimeError(
                f"[ERROR] Hyperliquid IOC entry rested unfilled for {order.symbol_or_market_id} (oid={resting_oid})"
            )

        filled_sz: Decimal = entry_st.get("total_sz", Decimal("0"))
        avg_px: Decimal = entry_st.get("avg_px", ioc_entry_px_dec)
        entry_oid: str = str(entry_st.get("oid") or "")

        sl_st = parsed[1] if len(parsed) > 1 else {"state": "error", "error": "Missing SL status"}
        tp_st = parsed[2] if len(parsed) > 2 else {"state": "error", "error": "Missing TP status"}

        is_partial_fill = filled_sz <= Decimal("0") or (rounded_sz_dec - filled_sz) > (
            quantum / Decimal("2")
        )
        sl_failed = sl_st["state"] == "error"
        tp_failed = tp_st["state"] == "error"

        sl_oid = str(sl_st.get("oid") or "") or None
        tp_oid = str(tp_st.get("oid") or "") or None

        # Resolve trigger OIDs from openOrders when Hyperliquid returns "waitingForTrigger"/"waitingForFill"
        missing_cloids: List[str] = []
        if not sl_failed and sl_oid is None and sl_st["state"] in ("waitingForTrigger", "waitingForFill"):
            missing_cloids.append(sl_cloid_hex)
        if not tp_failed and tp_oid is None and tp_st["state"] in ("waitingForTrigger", "waitingForFill"):
            missing_cloids.append(tp_cloid_hex)
        if missing_cloids:
            resolved_oids = await self._resolve_trigger_oids_by_cloid(
                order.symbol_or_market_id,
                missing_cloids,
            )
            if sl_oid is None:
                sl_oid = resolved_oids.get(sl_cloid_hex.lower())
            if tp_oid is None:
                tp_oid = resolved_oids.get(tp_cloid_hex.lower())

        if is_partial_fill or sl_failed or tp_failed:
            logger.error(
                "[ERROR] Unsafe Hyperliquid bracket for %s (partial_fill=%s filled=%s/%s sl=%s tp=%s) -> initiating immediate emergency flatten",
                order.symbol_or_market_id,
                is_partial_fill,
                filled_sz,
                rounded_sz_dec,
                sl_st,
                tp_st,
            )
            # Cancel any surviving SL/TP trigger legs first
            for leg_oid in (sl_oid, tp_oid):
                if leg_oid:
                    try:
                        await self.cancel_order(
                            order.symbol_or_market_id,
                            leg_oid,
                            execution_mode=effective_mode,
                        )
                    except Exception as cancel_exc:
                        logger.warning(
                            "[WARN] Failed cancelling orphan bracket leg oid=%s: %s",
                            leg_oid,
                            cancel_exc,
                        )

            flatten_result: Optional[Dict[str, Any]] = None
            if filled_sz > Decimal("0"):
                flatten_result = await self.close_position_market(
                    symbol=order.symbol_or_market_id,
                    is_long=is_buy,
                    size=filled_sz,
                    reference_price=avg_px if avg_px > Decimal("0") else ioc_entry_px_dec,
                    sz_decimals=resolved_sz_decimals,
                    execution_mode=effective_mode,
                )

            raise RuntimeError(
                f"[ERROR] Hyperliquid atomic bracket failed for {order.symbol_or_market_id} "
                f"(partial_fill={is_partial_fill}, sl_failed={sl_failed}, tp_failed={tp_failed}); "
                f"emergency flatten executed: {flatten_result}"
            )

        logger.info(
            "[ORDER] LIVE atomic bracket filled on HYPERLIQUID: %s %s filled=%s avg_px=%s ioc_limit=%s oid=%s sl_oid=%s tp_oid=%s cloid=%s",
            order.direction.value,
            order.symbol_or_market_id,
            filled_sz,
            avg_px,
            ioc_entry_px_dec,
            entry_oid,
            sl_oid,
            tp_oid,
            entry_cloid_hex,
        )
        return {
            "status": "ok",
            "mode": "LIVE",
            "execution_order_type": ExecutionOrderType.TAKER_FALLBACK.value,
            "order_id": order.order_id,
            "exchange_order_id": entry_oid,
            "sl_order_id": sl_oid,
            "tp_order_id": tp_oid,
            "cloid": entry_cloid_hex,
            "symbol": order.symbol_or_market_id,
            "is_buy": is_buy,
            "size": rounded_sz,
            "filled_size": float(filled_sz),
            "limit_px": float(ioc_entry_px_dec),
            "avg_px": float(avg_px),
            "sdk_response": sdk_response,
        }

    async def cancel_order(
        self,
        symbol: str,
        oid: int | str,
        execution_mode: Optional[ExecutionMode] = None,
    ) -> Dict[str, Any]:
        effective_mode = execution_mode or self._settings.execution_mode
        if effective_mode == ExecutionMode.PAPER:
            return {"status": "ok", "mode": "PAPER", "symbol": symbol, "oid": str(oid)}

        exchange = self._get_or_create_exchange()
        resp = await asyncio.to_thread(exchange.cancel, symbol, int(oid))
        parsed = self._extract_statuses(resp)
        if parsed and parsed[0]["state"] == "error":
            logger.warning(
                "[WARN] Hyperliquid cancel_order(%s, %s) returned error: %s",
                symbol,
                oid,
                parsed[0]["error"],
            )
            return {
                "status": "error",
                "mode": "LIVE",
                "symbol": symbol,
                "oid": str(oid),
                "error": parsed[0]["error"],
                "sdk_response": resp,
            }
        logger.info("[ORDER] LIVE cancel_order on HYPERLIQUID: %s oid=%s", symbol, oid)
        return {
            "status": "ok",
            "mode": "LIVE",
            "symbol": symbol,
            "oid": str(oid),
            "sdk_response": resp,
        }

    async def cancel_all_open_orders(
        self,
        user_address: Optional[str] = None,
        execution_mode: Optional[ExecutionMode] = None,
    ) -> int:
        effective_mode = execution_mode or self._settings.execution_mode
        if effective_mode == ExecutionMode.PAPER:
            return 0
        open_orders = await self.fetch_open_orders(user_address=user_address)
        cancelled = 0
        for item in open_orders:
            coin = str(item.get("coin") or "").strip()
            oid = item.get("oid")
            if not coin or oid is None:
                continue
            res = await self.cancel_order(coin, oid, execution_mode=effective_mode)
            if res.get("status") == "ok":
                cancelled += 1
        return cancelled

    async def close_position_market(
        self,
        symbol: str,
        is_long: bool,
        size: Decimal,
        reference_price: Decimal,
        sz_decimals: int = 2,
        slippage_pct: Decimal = Decimal("0.02"),
        execution_mode: Optional[ExecutionMode] = None,
    ) -> Dict[str, Any]:
        """
        Immediately flattens an open Hyperliquid perpetual position via reduce-only IOC
        marketable limit order with bounded slippage protection.
        """
        effective_mode = execution_mode or self._settings.execution_mode
        quantum = hyperliquid_size_quantum(sz_decimals=sz_decimals)
        rounded_sz_dec = abs(size).quantize(quantum, rounding=ROUND_DOWN)
        if rounded_sz_dec <= Decimal("0"):
            return {"status": "ok", "mode": effective_mode.value, "symbol": symbol, "filled_size": 0.0}

        close_is_buy = not is_long
        if close_is_buy:
            raw_limit = reference_price * (Decimal("1") + slippage_pct)
        else:
            raw_limit = max(Decimal("0.000001"), reference_price * (Decimal("1") - slippage_pct))
        agg_px = round_hyperliquid_price(raw_limit, sz_decimals=sz_decimals)

        if effective_mode == ExecutionMode.PAPER:
            return {
                "status": "ok",
                "mode": "PAPER",
                "symbol": symbol,
                "filled_size": float(rounded_sz_dec),
                "avg_px": float(reference_price),
            }

        exchange = self._get_or_create_exchange()
        sdk_resp = await asyncio.to_thread(
            exchange.order,
            symbol,
            close_is_buy,
            float(rounded_sz_dec),
            float(agg_px),
            {"limit": {"tif": "Ioc"}},
            True,
        )
        parsed = self._extract_statuses(sdk_resp)
        if not parsed or parsed[0]["state"] == "error":
            raise RuntimeError(
                f"[ERROR] Hyperliquid close_position_market failed for {symbol}: {parsed}"
            )
        st = parsed[0]
        if st["state"] != "filled":
            raise RuntimeError(
                f"[ERROR] Hyperliquid reduce-only IOC close did not fill for {symbol}: {st}"
            )
        logger.info(
            "[ORDER] LIVE close_position_market filled on HYPERLIQUID: %s sz=%s avg_px=%s oid=%s",
            symbol,
            st["total_sz"],
            st["avg_px"],
            st["oid"],
        )
        return {
            "status": "ok",
            "mode": "LIVE",
            "symbol": symbol,
            "exchange_order_id": st["oid"],
            "filled_size": float(st["total_sz"]),
            "avg_px": float(st["avg_px"]),
            "sdk_response": sdk_resp,
        }

    async def replace_stop_loss_trigger(
        self,
        symbol: str,
        is_long: bool,
        size: Decimal,
        new_stop_price: Decimal,
        sz_decimals: int = 2,
        old_sl_order_id: Optional[str] = None,
        order_id: Optional[str] = None,
        execution_mode: Optional[ExecutionMode] = None,
    ) -> Dict[str, Any]:
        """
        Atomically upgrades a live Hyperliquid Stop-Loss trigger (e.g. +1.25R breakeven or re-hedge).
        Places the new reduce-only SL trigger FIRST (with +/-3.0% worst-price market trigger buffer),
        verifies acceptance (including `"waitingForTrigger"`), and ONLY THEN cancels the old SL trigger
        so the position is never left unhedged.
        """
        effective_mode = execution_mode or self._settings.execution_mode
        quantum = hyperliquid_size_quantum(sz_decimals=sz_decimals)
        rounded_sz_dec = abs(size).quantize(quantum, rounding=ROUND_DOWN)
        sl_px_dec = round_hyperliquid_price(new_stop_price, sz_decimals=sz_decimals)
        sl_limit_px_dec = self._compute_sl_limit_price(
            sl_trigger_px=sl_px_dec,
            is_long=is_long,
            sz_decimals=sz_decimals,
        )

        if effective_mode == ExecutionMode.PAPER:
            return {
                "status": "ok",
                "mode": "PAPER",
                "symbol": symbol,
                "sl_order_id": old_sl_order_id,
                "trigger_px": float(sl_px_dec),
            }

        exchange = self._get_or_create_exchange()
        cloid_hex = generate_deterministic_cloid(
            order_id or f"{symbol}-{int(time.time())}",
            f"sl-be-{sl_px_dec}",
        )
        sdk_resp = await asyncio.to_thread(
            exchange.order,
            symbol,
            not is_long,
            float(rounded_sz_dec),
            float(sl_limit_px_dec),
            {
                "trigger": {
                    "triggerPx": float(sl_px_dec),
                    "isMarket": True,
                    "tpsl": "sl",
                }
            },
            True,
            self._to_sdk_cloid(cloid_hex),
        )
        parsed = self._extract_statuses(sdk_resp)
        if not parsed or parsed[0]["state"] == "error":
            raise RuntimeError(
                f"[ERROR] Hyperliquid replace_stop_loss_trigger failed for {symbol}: {parsed}"
            )
        new_sl_oid = str(parsed[0].get("oid") or "") or None
        if new_sl_oid is None and parsed[0]["state"] in ("waitingForTrigger", "waitingForFill"):
            resolved = await self._resolve_trigger_oids_by_cloid(symbol, [cloid_hex])
            new_sl_oid = resolved.get(cloid_hex.lower())

        if old_sl_order_id:
            try:
                await self.cancel_order(
                    symbol,
                    old_sl_order_id,
                    execution_mode=effective_mode,
                )
            except Exception as exc:
                logger.warning(
                    "[WARN] Old SL order %s cancel failed after placing new SL %s on %s: %s",
                    old_sl_order_id,
                    new_sl_oid,
                    symbol,
                    exc,
                )

        logger.info(
            "[ORDER] LIVE trailing SL replaced on HYPERLIQUID: %s new_sl=%s new_oid=%s old_oid=%s",
            symbol,
            sl_px_dec,
            new_sl_oid,
            old_sl_order_id,
        )
        return {
            "status": "ok",
            "mode": "LIVE",
            "symbol": symbol,
            "sl_order_id": new_sl_oid,
            "trigger_px": float(sl_px_dec),
            "cloid": cloid_hex,
            "sdk_response": sdk_resp,
        }
