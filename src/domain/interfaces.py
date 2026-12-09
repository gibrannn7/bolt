from abc import ABC, abstractmethod
from datetime import datetime
from decimal import Decimal
from typing import Any, Dict, List, Optional, Protocol, runtime_checkable
from src.domain.dtos import (
    AIVerificationResultDTO,
    AccountLedgerDTO,
    ApprovedOrderDTO,
    BrierTrackingDTO,
    CandleDTO,
    CatalystExtractionDTO,
    CircuitBreakerStateDTO,
    FunnelMetricsDTO,
    GeminiDecisionOutputDTO,
    HazardBlacklistEntryDTO,
    HyperliquidAssetContextDTO,
    MacroRadarStateDTO,
    MarketAnomalyDTO,
    OISnapshotDTO,
    PendingApprovalDTO,
    PolymarketCandidateDTO,
    PolymarketSnapshotDTO,
    RiskStateDTO,
    TradeRecordDTO,
)
from src.domain.enums import ExecutionMode, OrderStatus, VenueType


@runtime_checkable
class AccountLedgerRepositoryProtocol(Protocol):
    async def initialize_ledger(
        self,
        initial_equity_usd: Decimal = Decimal("100.00"),
        now_utc: Optional[datetime] = None,
    ) -> AccountLedgerDTO: ...

    async def get_ledger(
        self,
        default_initial_equity_usd: Decimal = Decimal("100.00"),
    ) -> AccountLedgerDTO: ...

    async def lock_margin_and_deduct_entry_fee(
        self,
        margin_to_lock_usd: Decimal,
        entry_fee_usd: Decimal,
        now_utc: Optional[datetime] = None,
        conn: Optional[Any] = None,
    ) -> AccountLedgerDTO: ...

    async def release_margin_and_settle_pnl(
        self,
        margin_unlocked_usd: Decimal,
        net_realized_pnl_usd: Decimal,
        exit_fee_usd: Decimal,
        entry_fee_already_deducted_usd: Decimal = Decimal("0.00"),
        now_utc: Optional[datetime] = None,
        conn: Optional[Any] = None,
    ) -> AccountLedgerDTO: ...

    async def release_all_locked_margin(
        self,
        now_utc: Optional[datetime] = None,
        conn: Optional[Any] = None,
    ) -> AccountLedgerDTO: ...


@runtime_checkable
class RiskStateRepositoryProtocol(Protocol):
    async def get_or_init_risk_state(
        self,
        default_equity_usd: Decimal = Decimal("100.00"),
        now_utc: Optional[datetime] = None,
    ) -> RiskStateDTO: ...

    async def save_risk_state(self, state: RiskStateDTO) -> None: ...


@runtime_checkable
class RiskEngineProtocol(Protocol):
    async def trigger_manual_halt(
        self,
        now_utc: Optional[datetime] = None,
        reason: str = "MANUAL_HALT_COMMAND",
    ) -> CircuitBreakerStateDTO: ...

    async def check_circuit_breaker(
        self,
        current_equity_usd: Optional[Decimal] = None,
        unrealized_pnl_usd: Decimal = Decimal("0.0"),
        now_utc: Optional[datetime] = None,
    ) -> CircuitBreakerStateDTO: ...


@runtime_checkable
class OISnapshotRepositoryProtocol(Protocol):
    async def insert_snapshot(self, snapshot: OISnapshotDTO) -> int: ...

    async def insert_snapshots_bulk(self, snapshots: List[OISnapshotDTO]) -> None: ...

    async def get_snapshot_1h_ago(
        self,
        coin: str,
        current_epoch_ms: int,
        tolerance_ms: int = 900_000,
    ) -> Optional[OISnapshotDTO]: ...

    async def calculate_oi_delta_1h_pct(
        self,
        coin: str,
        current_oi: float,
        current_epoch_ms: int,
        tolerance_ms: int = 900_000,
    ) -> Optional[float]: ...

    async def get_microstructure_deltas(
        self,
        coin: str,
        current_oi: float,
        current_funding_rate: float,
        current_epoch_ms: int,
        tolerance_1h_ms: int = 900_000,
        tolerance_15m_ms: int = 300_000,
    ) -> Dict[str, Optional[float]]: ...

    async def prune_old_snapshots(self, older_than_epoch_ms: int) -> int: ...

    async def retain_recent_window(
        self,
        current_epoch_ms: int,
        retention_ms: int = 24 * 3_600_000,
    ) -> int: ...


@runtime_checkable
class PolymarketSnapshotRepositoryProtocol(Protocol):
    async def insert_snapshot(self, snapshot: PolymarketSnapshotDTO) -> int: ...

    async def insert_snapshots_bulk(self, snapshots: List[PolymarketSnapshotDTO]) -> None: ...

    async def get_snapshot_1h_ago(
        self,
        market_id: str,
        current_epoch_ms: int,
        tolerance_ms: int = 900_000,
    ) -> Optional[PolymarketSnapshotDTO]: ...

    async def calculate_price_delta_1h(
        self,
        market_id: str,
        current_yes_midpoint: float,
        current_epoch_ms: int,
        tolerance_ms: int = 900_000,
    ) -> Optional[float]: ...

    async def get_activity_metrics_1h(
        self,
        market_id: str,
        current_yes_midpoint: float,
        current_volume_24h: float,
        current_epoch_ms: int,
        tolerance_ms: int = 900_000,
        current_volume_total: Optional[float] = None,
    ) -> Dict[str, Optional[float]]: ...

    async def prune_old_snapshots(self, older_than_epoch_ms: int) -> int: ...

    async def retain_recent_window(
        self,
        current_epoch_ms: int,
        retention_ms: int = 24 * 3_600_000,
    ) -> int: ...


@runtime_checkable
class AnomalyRepositoryProtocol(Protocol):
    async def save_anomaly(
        self,
        anomaly: MarketAnomalyDTO,
        passed_gate2: bool = False,
    ) -> None: ...

    async def mark_passed_gate2(self, anomaly_id: str, passed: bool = True) -> None: ...

    async def get_anomaly(self, anomaly_id: str) -> Optional[MarketAnomalyDTO]: ...

    async def list_recent_anomalies(self, limit: int = 50) -> List[MarketAnomalyDTO]: ...

    async def has_recent_gate2_evaluation(
        self,
        symbol_or_market_id: str,
        since_utc_iso: str,
        venue: Optional[VenueType] = None,
    ) -> bool: ...

    async def get_last_gate2_evaluation_meta(
        self,
        symbol_or_market_id: str,
        venue: Optional[VenueType] = None,
    ) -> Optional[Dict[str, Any]]: ...


@runtime_checkable
class AIVerificationRepositoryProtocol(Protocol):
    async def record_evaluation_attempt(
        self,
        anomaly_id: str,
        is_paid_call: bool = True,
        evaluated_at_utc: Optional[datetime] = None,
    ) -> None: ...

    async def save_verification(
        self,
        verification: AIVerificationResultDTO,
        raw_json_response: str,
        is_paid_call: bool = True,
        status: str = "COMPLETED",
        evaluated_at_utc: Optional[datetime] = None,
        ai_latency_ms: Optional[int] = None,
    ) -> None: ...

    async def get_verification(
        self,
        anomaly_id: str,
    ) -> Optional[AIVerificationResultDTO]: ...

    async def count_rolling_24h_ai_calls(
        self,
        since_utc_iso: str,
        exclude_fallback_quant_only: bool = True,
    ) -> int: ...

    async def count_rolling_1h_ai_calls(
        self,
        since_utc_iso: str,
        exclude_fallback_quant_only: bool = True,
    ) -> int: ...

    async def count_ai_calls_in_window(
        self,
        since_utc_iso: str,
        until_utc_iso: Optional[str] = None,
        exclude_fallback_quant_only: bool = True,
    ) -> int: ...


@runtime_checkable
class TradeRepositoryProtocol(Protocol):
    async def create_trade(
        self,
        trade: TradeRecordDTO,
        conn: Optional[Any] = None,
    ) -> None: ...

    async def get_trade(self, order_id: str) -> Optional[TradeRecordDTO]: ...

    async def list_open_trades(
        self,
        venue: Optional[VenueType] = None,
    ) -> List[TradeRecordDTO]: ...

    async def get_last_stop_loss_closed_at(
        self,
        symbol_or_market_id: str,
        venue: Optional[VenueType] = None,
    ) -> Optional[datetime]: ...

    async def update_stop_loss(
        self,
        order_id: str,
        new_stop_loss: Decimal,
        trailing_be_activated: Optional[bool] = None,
        sl_order_id: Optional[str] = None,
        ratchet_stage: Optional[int] = None,
    ) -> None: ...

    async def update_excursions(
        self,
        order_id: str,
        mfe_pct: float,
        mae_pct: float,
    ) -> None: ...

    async def update_filled_units(
        self,
        order_id: str,
        filled_units: Decimal,
    ) -> None: ...

    async def close_trade(
        self,
        order_id: str,
        status: OrderStatus,
        exit_price: Decimal,
        realized_pnl_usd: Decimal,
        closed_at_utc_iso: str,
        fees_paid_usd: Optional[Decimal] = None,
        slippage_est_usd: Optional[Decimal] = None,
        close_reason: Optional[str] = None,
        conn: Optional[Any] = None,
    ) -> None: ...

    async def get_recent_closed_trades(
        self,
        limit: int = 3,
        after_closed_at_utc_iso: Optional[str] = None,
        since_utc_iso: Optional[str] = None,
    ) -> List[TradeRecordDTO]: ...

    async def get_recent_closed_trades_summary(
        self,
        limit: int = 5,
    ) -> Dict[str, Any]: ...

    async def list_closed_trades_in_window(
        self,
        since_utc_iso: str,
        until_utc_iso: Optional[str] = None,
    ) -> List[TradeRecordDTO]: ...

    async def get_rolling_24h_realized_pnl(self, since_utc_iso: str) -> Decimal: ...

    async def count_closed_trades(self, exclude_be: bool = False) -> int: ...

    async def count_trades_opened_since(self, since_utc_iso: str) -> int: ...

    async def cancel_all_open_trades(
        self,
        closed_at_utc_iso: str,
        conn: Optional[Any] = None,
    ) -> int: ...


@runtime_checkable
class BrierRepositoryProtocol(Protocol):
    async def record_prediction(
        self,
        record: BrierTrackingDTO,
        conn: Optional[Any] = None,
    ) -> None: ...

    async def resolve_prediction(
        self,
        prediction_id: str,
        actual_outcome: int,
        conn: Optional[Any] = None,
    ) -> Optional[BrierTrackingDTO]: ...

    async def mark_neutral_breakeven(
        self,
        prediction_id: str,
        conn: Optional[Any] = None,
    ) -> None: ...

    async def get_mean_brier_score(self) -> Optional[float]: ...

    async def get_mean_brier_score_in_window(
        self,
        since_utc_iso: Optional[str] = None,
        until_utc_iso: Optional[str] = None,
    ) -> Optional[float]: ...


@runtime_checkable
class FunnelMetricsRepositoryProtocol(Protocol):
    async def increment_metrics(
        self,
        metric_date_utc: str,
        *,
        hl_scanned: int = 0,
        hl_passed_gate1: int = 0,
        pm_scanned: int = 0,
        pm_passed_gate1: int = 0,
        pre_gate2_shield_blocked: int = 0,
        gate2_approved: int = 0,
        gate2_vetoed: int = 0,
        trades_opened: int = 0,
    ) -> FunnelMetricsDTO: ...

    async def get_metrics_for_date(
        self,
        metric_date_utc: str,
    ) -> Optional[FunnelMetricsDTO]: ...

    async def get_aggregated_metrics(
        self,
        since_date_utc: str,
        until_date_utc: Optional[str] = None,
    ) -> FunnelMetricsDTO: ...


@runtime_checkable
class PendingApprovalRepositoryProtocol(Protocol):
    async def save_pending(self, approval: PendingApprovalDTO) -> None: ...

    async def get_pending(self, order_id: str) -> Optional[PendingApprovalDTO]: ...

    async def list_active_pending(
        self,
        now_utc: Optional[datetime] = None,
    ) -> List[PendingApprovalDTO]: ...

    async def mark_status(
        self,
        order_id: str,
        status: str,
        reason: Optional[str] = None,
    ) -> None: ...

    async def expire_stale(self, now_utc: Optional[datetime] = None) -> int: ...

    async def cancel_all_pending(self, reason: str = "EMERGENCY_HALT") -> int: ...


class HyperliquidVenueAdapter(ABC):
    @abstractmethod
    async def fetch_meta_and_asset_ctxs(self) -> List[HyperliquidAssetContextDTO]:
        raise NotImplementedError

    @abstractmethod
    async def fetch_candles(
        self,
        coin: str,
        interval: str,
        start_time_ms: int,
        end_time_ms: int,
    ) -> List[CandleDTO]:
        raise NotImplementedError

    async def record_oi_snapshots_and_get_deltas(
        self,
        assets: List[HyperliquidAssetContextDTO],
        current_epoch_ms: Optional[int] = None,
    ) -> Dict[str, Optional[float]]:
        return {asset.coin: None for asset in assets}

    async def record_oi_snapshots_and_get_metrics(
        self,
        assets: List[HyperliquidAssetContextDTO],
        current_epoch_ms: Optional[int] = None,
    ) -> Dict[str, Dict[str, Optional[float]]]:
        deltas = await self.record_oi_snapshots_and_get_deltas(
            assets, current_epoch_ms=current_epoch_ms
        )
        return {
            asset.coin: {
                "oi_delta_1h_pct": deltas.get(asset.coin),
                "oi_delta_15m_pct": None,
                "funding_rate_1h_delta": None,
            }
            for asset in assets
        }

    async def fetch_clearinghouse_state(
        self,
        user_address: Optional[str] = None,
    ) -> Dict[str, Any]:
        return {}

    async def fetch_open_orders(
        self,
        user_address: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        return []

    async def fetch_user_fills(
        self,
        user_address: Optional[str] = None,
        start_time_ms: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        return []

    async def fetch_l2_top_of_book(
        self,
        coin: str,
    ) -> Optional[Dict[str, Decimal]]:
        return None

    @abstractmethod
    async def place_order(
        self,
        order: ApprovedOrderDTO,
        execution_mode: Optional[ExecutionMode] = None,
    ) -> Dict[str, object]:
        raise NotImplementedError

    async def cancel_order(
        self,
        symbol: str,
        oid: int | str,
        execution_mode: Optional[ExecutionMode] = None,
    ) -> Dict[str, Any]:
        return {"status": "ok", "mode": "PAPER", "symbol": symbol, "oid": str(oid)}

    async def cancel_all_open_orders(
        self,
        user_address: Optional[str] = None,
        execution_mode: Optional[ExecutionMode] = None,
    ) -> int:
        return 0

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
        return {
            "status": "ok",
            "mode": "PAPER",
            "symbol": symbol,
            "filled_size": float(size),
            "avg_px": float(reference_price),
        }

    async def close_partial_position_market(
        self,
        symbol: str,
        is_long: bool,
        size: Decimal,
        reference_price: Decimal,
        sz_decimals: int = 2,
        slippage_pct: Decimal = Decimal("0.02"),
        execution_mode: Optional[ExecutionMode] = None,
    ) -> Dict[str, Any]:
        return await self.close_position_market(
            symbol=symbol,
            is_long=is_long,
            size=size,
            reference_price=reference_price,
            sz_decimals=sz_decimals,
            slippage_pct=slippage_pct,
            execution_mode=execution_mode,
        )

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
        return {
            "status": "ok",
            "mode": "PAPER",
            "symbol": symbol,
            "sl_order_id": old_sl_order_id,
            "trigger_px": float(new_stop_price),
        }


class PolymarketVenueAdapter(ABC):
    @abstractmethod
    async def discover_short_horizon_markets(self) -> List[PolymarketCandidateDTO]:
        raise NotImplementedError

    @abstractmethod
    async def fetch_spreads_batch(self, token_ids: List[str]) -> Dict[str, Decimal]:
        raise NotImplementedError

    @abstractmethod
    async def fetch_midpoints_batch(self, token_ids: List[str]) -> Dict[str, Decimal]:
        raise NotImplementedError

    async def fetch_market_status(self, market_id: str) -> Optional[Dict[str, Any]]:
        return None

    async def fetch_open_orders(
        self,
        execution_mode: Optional[ExecutionMode] = None,
    ) -> List[Dict[str, Any]]:
        return []

    async def fetch_positions(
        self,
        user_address: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        return []

    @abstractmethod
    async def place_order(
        self,
        order: ApprovedOrderDTO,
        execution_mode: Optional[ExecutionMode] = None,
    ) -> Dict[str, object]:
        raise NotImplementedError

    async def place_sell_order(
        self,
        token_id: str,
        size: Decimal,
        price: Decimal,
        tick_size: Decimal = Decimal("0.01"),
        neg_risk: bool = False,
        execution_mode: Optional[ExecutionMode] = None,
    ) -> Dict[str, Any]:
        return {
            "status": "ok",
            "mode": "PAPER",
            "token_id": token_id,
            "filled_size": float(size),
            "price": float(price),
        }

    async def cancel_order(
        self,
        exchange_order_id: str,
        execution_mode: Optional[ExecutionMode] = None,
    ) -> Dict[str, Any]:
        return {"status": "ok", "mode": "PAPER", "exchange_order_id": exchange_order_id}

    async def cancel_all_orders(
        self,
        execution_mode: Optional[ExecutionMode] = None,
    ) -> Dict[str, Any]:
        return {"status": "ok", "mode": "PAPER"}


class LLMRouterAdapter(ABC):
    @abstractmethod
    async def extract_catalyst_step2a(
        self,
        anomaly: MarketAnomalyDTO,
        recent_trades_memory: Optional[str] = None,
    ) -> CatalystExtractionDTO:
        raise NotImplementedError

    @abstractmethod
    async def call_gemini_decision_step2b(
        self,
        anomaly: MarketAnomalyDTO,
        catalyst: CatalystExtractionDTO,
    ) -> GeminiDecisionOutputDTO:
        raise NotImplementedError

    @abstractmethod
    async def run_red_team_step2b(
        self,
        anomaly: MarketAnomalyDTO,
        catalyst: CatalystExtractionDTO,
    ) -> tuple[AIVerificationResultDTO, str]:
        raise NotImplementedError

    async def scan_macro_and_hazards(
        self,
        top_symbols: List[str],
        now_utc: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        return {
            "macro_bias": "NEUTRAL",
            "volatility_alert": False,
            "confidence_0_to_1": 0.5,
            "summary": "Default neutral radar fallback",
            "hazards": [],
            "source_model": "DEFAULT",
        }

    async def scan_macro_and_hazards_gemini_fallback(
        self,
        top_symbols: List[str],
        now_utc: Optional[datetime] = None,
        context_summary: str = "",
    ) -> Optional[Dict[str, Any]]:
        return None


LLMRouterPort = LLMRouterAdapter


@runtime_checkable
class HazardBlacklistRepositoryProtocol(Protocol):
    async def upsert_hazards(
        self,
        entries: List[HazardBlacklistEntryDTO],
    ) -> None: ...

    async def list_active_hazards(
        self,
        now_utc: Optional[datetime] = None,
    ) -> List[HazardBlacklistEntryDTO]: ...

    async def prune_expired_hazards(
        self,
        now_utc: Optional[datetime] = None,
    ) -> int: ...


@runtime_checkable
class MacroRadarRepositoryProtocol(Protocol):
    async def save_state(self, state: MacroRadarStateDTO) -> None: ...

    async def get_latest_state(self) -> Optional[MacroRadarStateDTO]: ...

    async def record_radar_call(
        self,
        called_at_utc: Optional[datetime] = None,
        source_model: str = "deepseek-flash",
        status: str = "COMPLETED",
    ) -> None: ...

    async def count_radar_calls_24h(self, since_utc_iso: str) -> int: ...


@runtime_checkable
class AiRadarServiceProtocol(Protocol):
    def is_symbol_blacklisted(
        self,
        symbol: str,
        now_utc: Optional[datetime] = None,
    ) -> tuple[bool, Optional[str]]: ...

    def get_macro_state(self) -> MacroRadarStateDTO: ...

    def get_active_blacklist(
        self,
        now_utc: Optional[datetime] = None,
    ) -> List[HazardBlacklistEntryDTO]: ...


@runtime_checkable
class TelemetryEventBusProtocol(Protocol):
    def emit(
        self,
        *,
        venue: str,
        symbol: str,
        strategy: str,
        stage: str,
        outcome: str,
        direction: str = "NONE",
        reason: str = "",
        metrics: Optional[Dict[str, Any]] = None,
        ts_utc: Optional[datetime] = None,
    ) -> Optional[Dict[str, Any]]: ...
