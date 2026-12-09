import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Dict, List, Optional, Sequence, Tuple
import aiosqlite

from src.domain.dtos import (
    AIVerificationResultDTO,
    AccountLedgerDTO,
    ApprovedOrderDTO,
    BrierTrackingDTO,
    FunnelMetricsDTO,
    HazardBlacklistEntryDTO,
    MacroRadarStateDTO,
    MarketAnomalyDTO,
    OISnapshotDTO,
    PendingApprovalDTO,
    PolymarketSnapshotDTO,
    RiskStateDTO,
    TradeRecordDTO,
)
from src.domain.enums import (
    CLOSED_ORDER_STATUSES,
    ExecutionMode,
    ExecutionOrderType,
    MacroBias,
    OrderStatus,
    RiskRegimeMode,
    SignalDirection,
    StrategyType,
    VenueType,
)
from src.domain.precision import safe_decimal
from src.infrastructure.db.sqlite_client import SQLiteClient

LEDGER_QUANTUM = Decimal("0.000001")


def to_utc_iso(dt: datetime) -> str:
    """
    Normalizes any datetime into a fixed-width UTC ISO-8601 string
    (YYYY-MM-DDTHH:MM:SS.ffffff+00:00) so SQLite lexicographical comparisons are exact.
    """
    if dt.tzinfo is None:
        dt_utc = dt.replace(tzinfo=timezone.utc)
    else:
        dt_utc = dt.astimezone(timezone.utc)
    return dt_utc.strftime("%Y-%m-%dT%H:%M:%S.%f+00:00")


def normalize_iso_cutoff(iso_str: str) -> str:
    """Normalizes an ISO-8601 cutoff string to match `to_utc_iso` ordering."""
    cleaned = iso_str.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
        return to_utc_iso(dt)
    except ValueError:
        return iso_str


def parse_utc_iso(raw: str) -> datetime:
    cleaned = raw.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


class AccountLedgerRepository:
    """
    Repository for dynamic account equity, locked/available margin, cumulative realized PnL,
    and total taker fees paid in SQLite WAL (`account_ledger`) at 6-decimal USDC precision.
    """

    def __init__(self, client: SQLiteClient) -> None:
        self._client = client

    @property
    def client(self) -> SQLiteClient:
        return self._client

    @staticmethod
    def _row_to_dto(row: Any) -> AccountLedgerDTO:
        r = dict(row)
        equity = safe_decimal(r["equity_usd"])
        raw_peak = r.get("peak_equity_usd")
        peak = safe_decimal(raw_peak, equity) if raw_peak is not None else equity
        if peak < equity:
            peak = equity
        return AccountLedgerDTO(
            equity_usd=equity,
            available_margin_usd=safe_decimal(r["available_margin_usd"]),
            locked_margin_usd=safe_decimal(r["locked_margin_usd"]),
            realized_pnl_cumulative_usd=safe_decimal(r["realized_pnl_cumulative_usd"]),
            total_fees_paid_usd=safe_decimal(r["total_fees_paid_usd"]),
            peak_equity_usd=peak,
            updated_at_utc=parse_utc_iso(str(r["updated_at_utc"])),
        )

    async def _fetch_or_seed_on_conn(
        self,
        conn: aiosqlite.Connection,
        default_initial_equity_usd: Decimal,
        ref_now: datetime,
    ) -> AccountLedgerDTO:
        cursor = await conn.execute("SELECT * FROM account_ledger WHERE id = 1")
        row = await cursor.fetchone()
        await cursor.close()
        if row is not None:
            return self._row_to_dto(row)

        eq = default_initial_equity_usd.quantize(LEDGER_QUANTUM, rounding=ROUND_HALF_UP)
        zero = Decimal("0.000000")
        await conn.execute(
            """
            INSERT OR IGNORE INTO account_ledger (
                id,
                equity_usd,
                available_margin_usd,
                locked_margin_usd,
                realized_pnl_cumulative_usd,
                total_fees_paid_usd,
                peak_equity_usd,
                updated_at_utc
            ) VALUES (1, ?, ?, ?, ?, ?, ?, ?)
            """,
            (str(eq), str(eq), str(zero), str(zero), str(zero), str(eq), to_utc_iso(ref_now)),
        )
        cursor2 = await conn.execute("SELECT * FROM account_ledger WHERE id = 1")
        row2 = await cursor2.fetchone()
        await cursor2.close()
        assert row2 is not None
        return self._row_to_dto(row2)

    async def initialize_ledger(
        self,
        initial_equity_usd: Decimal = Decimal("100.00"),
        now_utc: Optional[datetime] = None,
    ) -> AccountLedgerDTO:
        ref_now = now_utc or datetime.now(timezone.utc)
        async with self._client.transaction() as conn:
            return await self._fetch_or_seed_on_conn(
                conn=conn,
                default_initial_equity_usd=initial_equity_usd,
                ref_now=ref_now,
            )

    async def get_ledger(
        self,
        default_initial_equity_usd: Decimal = Decimal("100.00"),
    ) -> AccountLedgerDTO:
        async with self._client.session() as conn:
            cursor = await conn.execute("SELECT * FROM account_ledger WHERE id = 1")
            row = await cursor.fetchone()
            await cursor.close()
            if row is not None:
                return self._row_to_dto(row)

        return await self.initialize_ledger(initial_equity_usd=default_initial_equity_usd)

    async def lock_margin_and_deduct_entry_fee(
        self,
        margin_to_lock_usd: Decimal,
        entry_fee_usd: Decimal,
        now_utc: Optional[datetime] = None,
        conn: Optional[aiosqlite.Connection] = None,
    ) -> AccountLedgerDTO:
        ref_now = now_utc or datetime.now(timezone.utc)

        async def _apply(c: aiosqlite.Connection) -> AccountLedgerDTO:
            current = await self._fetch_or_seed_on_conn(c, Decimal("100.00"), ref_now)
            new_equity = (current.equity_usd - entry_fee_usd).quantize(
                LEDGER_QUANTUM, rounding=ROUND_HALF_UP
            )
            new_locked = (current.locked_margin_usd + margin_to_lock_usd).quantize(
                LEDGER_QUANTUM, rounding=ROUND_HALF_UP
            )
            new_available = max(Decimal("0.000000"), new_equity - new_locked).quantize(
                LEDGER_QUANTUM, rounding=ROUND_HALF_UP
            )
            new_fees = (current.total_fees_paid_usd + entry_fee_usd).quantize(
                LEDGER_QUANTUM, rounding=ROUND_HALF_UP
            )
            cur_peak = (
                current.peak_equity_usd
                if current.peak_equity_usd is not None
                else current.equity_usd
            )
            new_peak = max(cur_peak, new_equity).quantize(
                LEDGER_QUANTUM, rounding=ROUND_HALF_UP
            )
            await c.execute(
                """
                UPDATE account_ledger
                SET equity_usd = ?,
                    available_margin_usd = ?,
                    locked_margin_usd = ?,
                    total_fees_paid_usd = ?,
                    peak_equity_usd = ?,
                    updated_at_utc = ?
                WHERE id = 1
                """,
                (
                    str(new_equity),
                    str(new_available),
                    str(new_locked),
                    str(new_fees),
                    str(new_peak),
                    to_utc_iso(ref_now),
                ),
            )
            return AccountLedgerDTO(
                equity_usd=new_equity,
                available_margin_usd=new_available,
                locked_margin_usd=new_locked,
                realized_pnl_cumulative_usd=current.realized_pnl_cumulative_usd,
                total_fees_paid_usd=new_fees,
                peak_equity_usd=new_peak,
                updated_at_utc=ref_now,
            )

        if conn is not None:
            return await _apply(conn)
        async with self._client.transaction() as tx_conn:
            return await _apply(tx_conn)

    async def release_margin_and_settle_pnl(
        self,
        margin_unlocked_usd: Decimal,
        net_realized_pnl_usd: Decimal,
        exit_fee_usd: Decimal,
        entry_fee_already_deducted_usd: Decimal = Decimal("0.00"),
        now_utc: Optional[datetime] = None,
        conn: Optional[aiosqlite.Connection] = None,
    ) -> AccountLedgerDTO:
        ref_now = now_utc or datetime.now(timezone.utc)

        async def _apply(c: aiosqlite.Connection) -> AccountLedgerDTO:
            current = await self._fetch_or_seed_on_conn(c, Decimal("100.00"), ref_now)
            equity_delta = net_realized_pnl_usd + entry_fee_already_deducted_usd
            new_equity = (current.equity_usd + equity_delta).quantize(
                LEDGER_QUANTUM, rounding=ROUND_HALF_UP
            )
            new_locked = max(
                Decimal("0.000000"), current.locked_margin_usd - margin_unlocked_usd
            ).quantize(LEDGER_QUANTUM, rounding=ROUND_HALF_UP)
            new_available = max(Decimal("0.000000"), new_equity - new_locked).quantize(
                LEDGER_QUANTUM, rounding=ROUND_HALF_UP
            )
            new_cum_pnl = (
                current.realized_pnl_cumulative_usd + net_realized_pnl_usd
            ).quantize(LEDGER_QUANTUM, rounding=ROUND_HALF_UP)
            new_fees = (current.total_fees_paid_usd + exit_fee_usd).quantize(
                LEDGER_QUANTUM, rounding=ROUND_HALF_UP
            )
            cur_peak = (
                current.peak_equity_usd
                if current.peak_equity_usd is not None
                else current.equity_usd
            )
            new_peak = max(cur_peak, new_equity).quantize(
                LEDGER_QUANTUM, rounding=ROUND_HALF_UP
            )
            await c.execute(
                """
                UPDATE account_ledger
                SET equity_usd = ?,
                    available_margin_usd = ?,
                    locked_margin_usd = ?,
                    realized_pnl_cumulative_usd = ?,
                    total_fees_paid_usd = ?,
                    peak_equity_usd = ?,
                    updated_at_utc = ?
                WHERE id = 1
                """,
                (
                    str(new_equity),
                    str(new_available),
                    str(new_locked),
                    str(new_cum_pnl),
                    str(new_fees),
                    str(new_peak),
                    to_utc_iso(ref_now),
                ),
            )
            return AccountLedgerDTO(
                equity_usd=new_equity,
                available_margin_usd=new_available,
                locked_margin_usd=new_locked,
                realized_pnl_cumulative_usd=new_cum_pnl,
                total_fees_paid_usd=new_fees,
                peak_equity_usd=new_peak,
                updated_at_utc=ref_now,
            )

        if conn is not None:
            return await _apply(conn)
        async with self._client.transaction() as tx_conn:
            return await _apply(tx_conn)

    async def credit_partial_realized_pnl(
        self,
        margin_unlocked_usd: Decimal,
        partial_net_pnl_usd: Decimal,
        partial_exit_fee_usd: Decimal,
        partial_entry_fee_already_deducted_usd: Decimal = Decimal("0.00"),
        now_utc: Optional[datetime] = None,
        conn: Optional[aiosqlite.Connection] = None,
    ) -> AccountLedgerDTO:
        """
        Atomically releases the closed leg's locked margin and credits partial TP1 realized PnL
        into `account_ledger` while advancing `peak_equity_usd` if a new equity high is achieved.
        """
        return await self.release_margin_and_settle_pnl(
            margin_unlocked_usd=margin_unlocked_usd,
            net_realized_pnl_usd=partial_net_pnl_usd,
            exit_fee_usd=partial_exit_fee_usd,
            entry_fee_already_deducted_usd=partial_entry_fee_already_deducted_usd,
            now_utc=now_utc,
            conn=conn,
        )

    async def release_all_locked_margin(
        self,
        now_utc: Optional[datetime] = None,
        conn: Optional[aiosqlite.Connection] = None,
    ) -> AccountLedgerDTO:
        """Releases all locked margin back into available_margin_usd on emergency halt/cancel."""
        ref_now = now_utc or datetime.now(timezone.utc)

        async def _apply(c: aiosqlite.Connection) -> AccountLedgerDTO:
            current = await self._fetch_or_seed_on_conn(c, Decimal("100.00"), ref_now)
            zero = Decimal("0.000000")
            new_available = max(zero, current.equity_usd).quantize(
                LEDGER_QUANTUM, rounding=ROUND_HALF_UP
            )
            await c.execute(
                """
                UPDATE account_ledger
                SET available_margin_usd = ?,
                    locked_margin_usd = ?,
                    updated_at_utc = ?
                WHERE id = 1
                """,
                (str(new_available), str(zero), to_utc_iso(ref_now)),
            )
            return AccountLedgerDTO(
                equity_usd=current.equity_usd,
                available_margin_usd=new_available,
                locked_margin_usd=zero,
                realized_pnl_cumulative_usd=current.realized_pnl_cumulative_usd,
                total_fees_paid_usd=current.total_fees_paid_usd,
                peak_equity_usd=current.peak_equity_usd,
                updated_at_utc=ref_now,
            )

        if conn is not None:
            return await _apply(conn)
        async with self._client.transaction() as tx_conn:
            return await _apply(tx_conn)


class RiskStateRepository:
    """Repository for persistent circuit-breaker lockouts and daily UTC equity anchor."""

    def __init__(self, client: SQLiteClient) -> None:
        self._client = client

    @staticmethod
    def _row_to_dto(row: Any) -> RiskStateDTO:
        r = dict(row)
        until_raw = r.get("circuit_breaker_until_utc")
        streak_raw = r.get("last_loss_streak_closed_at_utc")
        weekly_raw = r.get("last_weekly_digest_utc")
        monthly_raw = r.get("last_monthly_digest_utc")
        return RiskStateDTO(
            circuit_breaker_until_utc=parse_utc_iso(str(until_raw)) if until_raw else None,
            circuit_breaker_reason=str(r.get("circuit_breaker_reason") or ""),
            last_loss_streak_closed_at_utc=(
                parse_utc_iso(str(streak_raw)) if streak_raw else None
            ),
            daily_equity_anchor_usd=safe_decimal(
                r.get("daily_equity_anchor_usd"), Decimal("100.000000")
            ),
            daily_equity_anchor_date_utc=str(r.get("daily_equity_anchor_date_utc") or ""),
            last_weekly_digest_utc=(
                parse_utc_iso(str(weekly_raw)) if weekly_raw else None
            ),
            last_monthly_digest_utc=(
                parse_utc_iso(str(monthly_raw)) if monthly_raw else None
            ),
            updated_at_utc=parse_utc_iso(str(r["updated_at_utc"])),
        )

    async def get_or_init_risk_state(
        self,
        default_equity_usd: Decimal = Decimal("100.00"),
        now_utc: Optional[datetime] = None,
    ) -> RiskStateDTO:
        ref_now = now_utc or datetime.now(timezone.utc)
        date_str = ref_now.astimezone(timezone.utc).strftime("%Y-%m-%d")
        eq_q = default_equity_usd.quantize(LEDGER_QUANTUM, rounding=ROUND_HALF_UP)

        async with self._client.transaction() as conn:
            cursor = await conn.execute("SELECT * FROM risk_state WHERE id = 1")
            row = await cursor.fetchone()
            await cursor.close()
            if row is not None:
                return self._row_to_dto(row)

            now_iso = to_utc_iso(ref_now)
            await conn.execute(
                """
                INSERT OR IGNORE INTO risk_state (
                    id,
                    circuit_breaker_until_utc,
                    circuit_breaker_reason,
                    last_loss_streak_closed_at_utc,
                    daily_equity_anchor_usd,
                    daily_equity_anchor_date_utc,
                    last_weekly_digest_utc,
                    last_monthly_digest_utc,
                    updated_at_utc
                ) VALUES (1, NULL, '', NULL, ?, ?, ?, ?, ?)
                """,
                (str(eq_q), date_str, now_iso, now_iso, now_iso),
            )
            cursor2 = await conn.execute("SELECT * FROM risk_state WHERE id = 1")
            row2 = await cursor2.fetchone()
            await cursor2.close()
            assert row2 is not None
            return self._row_to_dto(row2)

    async def save_risk_state(self, state: RiskStateDTO) -> None:
        async with self._client.transaction() as conn:
            await conn.execute(
                """
                INSERT OR REPLACE INTO risk_state (
                    id,
                    circuit_breaker_until_utc,
                    circuit_breaker_reason,
                    last_loss_streak_closed_at_utc,
                    daily_equity_anchor_usd,
                    daily_equity_anchor_date_utc,
                    last_weekly_digest_utc,
                    last_monthly_digest_utc,
                    updated_at_utc
                ) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    to_utc_iso(state.circuit_breaker_until_utc)
                    if state.circuit_breaker_until_utc is not None
                    else None,
                    state.circuit_breaker_reason,
                    to_utc_iso(state.last_loss_streak_closed_at_utc)
                    if state.last_loss_streak_closed_at_utc is not None
                    else None,
                    str(
                        state.daily_equity_anchor_usd.quantize(
                            LEDGER_QUANTUM, rounding=ROUND_HALF_UP
                        )
                    ),
                    state.daily_equity_anchor_date_utc,
                    to_utc_iso(state.last_weekly_digest_utc)
                    if state.last_weekly_digest_utc is not None
                    else None,
                    to_utc_iso(state.last_monthly_digest_utc)
                    if state.last_monthly_digest_utc is not None
                    else None,
                    to_utc_iso(state.updated_at_utc),
                ),
            )


class OISnapshotRepository:
    """Repository for Hyperliquid 5-minute local Open Interest & funding snapshots and delta math."""

    ONE_HOUR_MS: int = 3_600_000
    FIFTEEN_MIN_MS: int = 900_000
    DEFAULT_RETENTION_MS: int = 24 * 3_600_000

    def __init__(self, client: SQLiteClient) -> None:
        self._client = client

    async def insert_snapshot(self, snapshot: OISnapshotDTO) -> int:
        async with self._client.session() as conn:
            cursor = await conn.execute(
                """
                INSERT INTO hl_oi_snapshots (
                    coin, timestamp_epoch_ms, open_interest, mark_px, funding_rate
                )
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    snapshot.coin,
                    snapshot.timestamp_epoch_ms,
                    snapshot.open_interest,
                    snapshot.mark_px,
                    snapshot.funding_rate,
                ),
            )
            await conn.commit()
            row_id = int(cursor.lastrowid or 0)
            await cursor.close()
            return row_id

    async def insert_snapshots_bulk(self, snapshots: List[OISnapshotDTO]) -> None:
        if not snapshots:
            return
        async with self._client.session() as conn:
            await conn.executemany(
                """
                INSERT INTO hl_oi_snapshots (
                    coin, timestamp_epoch_ms, open_interest, mark_px, funding_rate
                )
                VALUES (?, ?, ?, ?, ?)
                """,
                [
                    (
                        s.coin,
                        s.timestamp_epoch_ms,
                        s.open_interest,
                        s.mark_px,
                        s.funding_rate,
                    )
                    for s in snapshots
                ],
            )
            await conn.commit()

    async def get_snapshot_1h_ago(
        self,
        coin: str,
        current_epoch_ms: int,
        tolerance_ms: int = 900_000,
    ) -> Optional[OISnapshotDTO]:
        target_ms = current_epoch_ms - self.ONE_HOUR_MS
        min_ms = target_ms - tolerance_ms
        max_ms = target_ms + tolerance_ms
        async with self._client.session() as conn:
            cursor = await conn.execute(
                """
                SELECT
                    id,
                    coin,
                    timestamp_epoch_ms,
                    open_interest,
                    mark_px,
                    COALESCE(funding_rate, 0.0) AS funding_rate
                FROM hl_oi_snapshots
                WHERE coin = ?
                  AND timestamp_epoch_ms BETWEEN ? AND ?
                ORDER BY ABS(timestamp_epoch_ms - ?) ASC
                LIMIT 1
                """,
                (coin, min_ms, max_ms, target_ms),
            )
            row = await cursor.fetchone()
            await cursor.close()
            if row is None:
                return None
            return OISnapshotDTO(
                id=int(row["id"]),
                coin=str(row["coin"]),
                timestamp_epoch_ms=int(row["timestamp_epoch_ms"]),
                open_interest=float(row["open_interest"]),
                mark_px=float(row["mark_px"]),
                funding_rate=float(row["funding_rate"]),
            )

    async def calculate_oi_delta_1h_pct(
        self,
        coin: str,
        current_oi: float,
        current_epoch_ms: int,
        tolerance_ms: int = 900_000,
    ) -> Optional[float]:
        snapshot_1h = await self.get_snapshot_1h_ago(
            coin=coin,
            current_epoch_ms=current_epoch_ms,
            tolerance_ms=tolerance_ms,
        )
        if snapshot_1h is None or snapshot_1h.open_interest <= 0.0:
            return None
        return (current_oi - snapshot_1h.open_interest) / snapshot_1h.open_interest

    @classmethod
    def _compute_microstructure_deltas_from_rows(
        cls,
        rows: Sequence[Tuple[int, float, float]],
        current_oi: float,
        current_funding_rate: float,
        current_epoch_ms: int,
        tolerance_1h_ms: int = 900_000,
        tolerance_15m_ms: int = 300_000,
    ) -> Dict[str, Optional[float]]:
        target_1h = current_epoch_ms - cls.ONE_HOUR_MS
        min_1h = target_1h - tolerance_1h_ms
        max_1h = min(target_1h + tolerance_1h_ms, current_epoch_ms - 1)

        target_15m = current_epoch_ms - cls.FIFTEEN_MIN_MS
        min_15m = target_15m - tolerance_15m_ms
        max_15m = min(target_15m + tolerance_15m_ms, current_epoch_ms - 1)

        best_1h: Optional[Tuple[int, float, float]] = None
        best_1h_dist: Optional[int] = None
        best_15m: Optional[Tuple[int, float, float]] = None
        best_15m_dist: Optional[int] = None

        for ts_ms, oi_val, funding_val in rows:
            if min_1h <= ts_ms <= max_1h:
                dist_1h = abs(ts_ms - target_1h)
                if best_1h_dist is None or dist_1h < best_1h_dist:
                    best_1h_dist = dist_1h
                    best_1h = (ts_ms, oi_val, funding_val)
            if min_15m <= ts_ms <= max_15m:
                dist_15m = abs(ts_ms - target_15m)
                if best_15m_dist is None or dist_15m < best_15m_dist:
                    best_15m_dist = dist_15m
                    best_15m = (ts_ms, oi_val, funding_val)

        oi_delta_1h_pct: Optional[float] = None
        funding_rate_1h_delta: Optional[float] = None
        if best_1h is not None:
            if best_1h[1] > 0.0:
                oi_delta_1h_pct = (current_oi - best_1h[1]) / best_1h[1]
            funding_rate_1h_delta = current_funding_rate - best_1h[2]

        oi_delta_15m_pct: Optional[float] = None
        if best_15m is not None and best_15m[1] > 0.0:
            oi_delta_15m_pct = (current_oi - best_15m[1]) / best_15m[1]

        return {
            "oi_delta_1h_pct": oi_delta_1h_pct,
            "oi_delta_15m_pct": oi_delta_15m_pct,
            "funding_rate_1h_delta": funding_rate_1h_delta,
        }

    async def get_microstructure_deltas(
        self,
        coin: str,
        current_oi: float,
        current_funding_rate: float,
        current_epoch_ms: int,
        tolerance_1h_ms: int = 900_000,
        tolerance_15m_ms: int = 300_000,
    ) -> Dict[str, Optional[float]]:
        """
        Computes `oi_delta_1h_pct`, `oi_delta_15m_pct`, and `funding_rate_1h_delta`
        in a single indexed SQLite range query.
        """
        min_ts = min(
            current_epoch_ms - self.ONE_HOUR_MS - tolerance_1h_ms,
            current_epoch_ms - self.FIFTEEN_MIN_MS - tolerance_15m_ms,
        )
        max_ts = min(
            max(
                current_epoch_ms - self.ONE_HOUR_MS + tolerance_1h_ms,
                current_epoch_ms - self.FIFTEEN_MIN_MS + tolerance_15m_ms,
            ),
            current_epoch_ms - 1,
        )
        async with self._client.session() as conn:
            cursor = await conn.execute(
                """
                SELECT
                    timestamp_epoch_ms,
                    open_interest,
                    COALESCE(funding_rate, 0.0) AS funding_rate
                FROM hl_oi_snapshots
                WHERE coin = ?
                  AND timestamp_epoch_ms BETWEEN ? AND ?
                """,
                (coin, min_ts, max_ts),
            )
            raw_rows = await cursor.fetchall()
            await cursor.close()

        parsed_rows = [
            (
                int(r["timestamp_epoch_ms"]),
                float(r["open_interest"]),
                float(r["funding_rate"]),
            )
            for r in raw_rows
        ]
        return self._compute_microstructure_deltas_from_rows(
            rows=parsed_rows,
            current_oi=current_oi,
            current_funding_rate=current_funding_rate,
            current_epoch_ms=current_epoch_ms,
            tolerance_1h_ms=tolerance_1h_ms,
            tolerance_15m_ms=tolerance_15m_ms,
        )

    async def get_microstructure_deltas_bulk(
        self,
        current_states: Dict[str, Tuple[float, float]],
        current_epoch_ms: int,
        tolerance_1h_ms: int = 900_000,
        tolerance_15m_ms: int = 300_000,
    ) -> Dict[str, Dict[str, Optional[float]]]:
        """
        Computes `oi_delta_1h_pct`, `oi_delta_15m_pct`, and `funding_rate_1h_delta`
        for all coins in `current_states` ({coin: (open_interest, funding_rate)})
        using a single SQLite query.
        """
        if not current_states:
            return {}
        min_ts = min(
            current_epoch_ms - self.ONE_HOUR_MS - tolerance_1h_ms,
            current_epoch_ms - self.FIFTEEN_MIN_MS - tolerance_15m_ms,
        )
        max_ts = min(
            max(
                current_epoch_ms - self.ONE_HOUR_MS + tolerance_1h_ms,
                current_epoch_ms - self.FIFTEEN_MIN_MS + tolerance_15m_ms,
            ),
            current_epoch_ms - 1,
        )
        async with self._client.session() as conn:
            cursor = await conn.execute(
                """
                SELECT
                    coin,
                    timestamp_epoch_ms,
                    open_interest,
                    COALESCE(funding_rate, 0.0) AS funding_rate
                FROM hl_oi_snapshots
                WHERE timestamp_epoch_ms BETWEEN ? AND ?
                """,
                (min_ts, max_ts),
            )
            raw_rows = await cursor.fetchall()
            await cursor.close()

        rows_by_coin: Dict[str, List[Tuple[int, float, float]]] = {}
        for r in raw_rows:
            coin_key = str(r["coin"])
            if coin_key not in current_states:
                continue
            rows_by_coin.setdefault(coin_key, []).append(
                (
                    int(r["timestamp_epoch_ms"]),
                    float(r["open_interest"]),
                    float(r["funding_rate"]),
                )
            )

        results: Dict[str, Dict[str, Optional[float]]] = {}
        for coin_key, (cur_oi, cur_funding) in current_states.items():
            results[coin_key] = self._compute_microstructure_deltas_from_rows(
                rows=rows_by_coin.get(coin_key, ()),
                current_oi=cur_oi,
                current_funding_rate=cur_funding,
                current_epoch_ms=current_epoch_ms,
                tolerance_1h_ms=tolerance_1h_ms,
                tolerance_15m_ms=tolerance_15m_ms,
            )
        return results

    async def prune_old_snapshots(self, older_than_epoch_ms: int) -> int:
        async with self._client.session() as conn:
            cursor = await conn.execute(
                "DELETE FROM hl_oi_snapshots WHERE timestamp_epoch_ms < ?",
                (older_than_epoch_ms,),
            )
            await conn.commit()
            deleted = int(cursor.rowcount or 0)
            await cursor.close()
            return deleted

    async def retain_recent_window(
        self,
        current_epoch_ms: int,
        retention_ms: int = DEFAULT_RETENTION_MS,
    ) -> int:
        cutoff = current_epoch_ms - retention_ms
        return await self.prune_old_snapshots(cutoff)


class PolymarketSnapshotRepository:
    """Repository for Polymarket 10-minute YES midpoint, 24h & cumulative volume snapshots with 24h pruning."""

    ONE_HOUR_MS: int = 3_600_000
    DEFAULT_RETENTION_MS: int = 24 * 3_600_000

    def __init__(self, client: SQLiteClient) -> None:
        self._client = client

    async def insert_snapshot(self, snapshot: PolymarketSnapshotDTO) -> int:
        async with self._client.session() as conn:
            cursor = await conn.execute(
                """
                INSERT INTO pm_market_snapshots (
                    market_id, timestamp_epoch_ms, yes_midpoint, volume_24h, volume_total
                )
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    snapshot.market_id,
                    snapshot.timestamp_epoch_ms,
                    snapshot.yes_midpoint,
                    snapshot.volume_24h,
                    snapshot.volume_total,
                ),
            )
            await conn.commit()
            row_id = int(cursor.lastrowid or 0)
            await cursor.close()
            return row_id

    async def insert_snapshots_bulk(self, snapshots: List[PolymarketSnapshotDTO]) -> None:
        if not snapshots:
            return
        async with self._client.session() as conn:
            await conn.executemany(
                """
                INSERT INTO pm_market_snapshots (
                    market_id, timestamp_epoch_ms, yes_midpoint, volume_24h, volume_total
                )
                VALUES (?, ?, ?, ?, ?)
                """,
                [
                    (
                        s.market_id,
                        s.timestamp_epoch_ms,
                        s.yes_midpoint,
                        s.volume_24h,
                        s.volume_total,
                    )
                    for s in snapshots
                ],
            )
            await conn.commit()

    async def get_snapshot_1h_ago(
        self,
        market_id: str,
        current_epoch_ms: int,
        tolerance_ms: int = 900_000,
    ) -> Optional[PolymarketSnapshotDTO]:
        target_ms = current_epoch_ms - self.ONE_HOUR_MS
        min_ms = target_ms - tolerance_ms
        max_ms = min(target_ms + tolerance_ms, current_epoch_ms - 1)
        async with self._client.session() as conn:
            cursor = await conn.execute(
                """
                SELECT id, market_id, timestamp_epoch_ms, yes_midpoint, volume_24h, volume_total
                FROM pm_market_snapshots
                WHERE market_id = ?
                  AND timestamp_epoch_ms BETWEEN ? AND ?
                ORDER BY ABS(timestamp_epoch_ms - ?) ASC
                LIMIT 1
                """,
                (market_id, min_ms, max_ms, target_ms),
            )
            row = await cursor.fetchone()
            await cursor.close()
            if row is None:
                return None
            return PolymarketSnapshotDTO(
                id=int(row["id"]),
                market_id=str(row["market_id"]),
                timestamp_epoch_ms=int(row["timestamp_epoch_ms"]),
                yes_midpoint=float(row["yes_midpoint"]),
                volume_24h=float(row["volume_24h"]),
                volume_total=(
                    float(row["volume_total"])
                    if row["volume_total"] is not None
                    else None
                ),
            )

    async def calculate_price_delta_1h(
        self,
        market_id: str,
        current_yes_midpoint: float,
        current_epoch_ms: int,
        tolerance_ms: int = 900_000,
    ) -> Optional[float]:
        snap_1h = await self.get_snapshot_1h_ago(
            market_id=market_id,
            current_epoch_ms=current_epoch_ms,
            tolerance_ms=tolerance_ms,
        )
        if snap_1h is None:
            return None
        return round(current_yes_midpoint - snap_1h.yes_midpoint, 6)

    async def get_activity_metrics_1h(
        self,
        market_id: str,
        current_yes_midpoint: float,
        current_volume_24h: float,
        current_epoch_ms: int,
        tolerance_ms: int = 900_000,
        current_volume_total: Optional[float] = None,
    ) -> Dict[str, Optional[float]]:
        """
        Returns 1h historical snapshot baseline (`yes_midpoint_1h_ago`, `volume_24h_1h_ago`,
        `volume_total_1h_ago`) and fresh 1h deltas (`pm_price_delta_1h`, `pm_volume_delta_1h`)
        in a single query. Prefers monotonic `volume_total` delta when available.
        """
        snap_1h = await self.get_snapshot_1h_ago(
            market_id=market_id,
            current_epoch_ms=current_epoch_ms,
            tolerance_ms=tolerance_ms,
        )
        if snap_1h is None:
            return {
                "yes_midpoint_1h_ago": None,
                "volume_24h_1h_ago": None,
                "volume_total_1h_ago": None,
                "pm_price_delta_1h": None,
                "pm_volume_delta_1h": None,
            }
        if current_volume_total is not None and snap_1h.volume_total is not None:
            vol_delta = round(current_volume_total - snap_1h.volume_total, 6)
        else:
            vol_delta = round(current_volume_24h - snap_1h.volume_24h, 6)
        return {
            "yes_midpoint_1h_ago": snap_1h.yes_midpoint,
            "volume_24h_1h_ago": snap_1h.volume_24h,
            "volume_total_1h_ago": snap_1h.volume_total,
            "pm_price_delta_1h": round(current_yes_midpoint - snap_1h.yes_midpoint, 6),
            "pm_volume_delta_1h": vol_delta,
        }

    async def get_activity_metrics_1h_bulk(
        self,
        market_states: Dict[str, Tuple[float, ...]],
        current_epoch_ms: int,
        tolerance_ms: int = 900_000,
    ) -> Dict[str, Dict[str, Optional[float]]]:
        """
        Returns `yes_midpoint_1h_ago`, `volume_24h_1h_ago`, `volume_total_1h_ago`,
        `pm_price_delta_1h`, and `pm_volume_delta_1h` for all markets in `market_states`
        ({market_id: (current_yes_midpoint, current_volume_24h[, current_volume_total])})
        in a single SQLite query.
        """
        if not market_states:
            return {}
        target_ms = current_epoch_ms - self.ONE_HOUR_MS
        min_ms = target_ms - tolerance_ms
        max_ms = min(target_ms + tolerance_ms, current_epoch_ms - 1)
        async with self._client.session() as conn:
            cursor = await conn.execute(
                """
                SELECT market_id, timestamp_epoch_ms, yes_midpoint, volume_24h, volume_total
                FROM pm_market_snapshots
                WHERE timestamp_epoch_ms BETWEEN ? AND ?
                """,
                (min_ms, max_ms),
            )
            raw_rows = await cursor.fetchall()
            await cursor.close()

        best_by_mkt: Dict[str, Tuple[int, float, float, Optional[float]]] = {}
        for r in raw_rows:
            mkt_id = str(r["market_id"])
            if mkt_id not in market_states:
                continue
            dist = abs(int(r["timestamp_epoch_ms"]) - target_ms)
            prev = best_by_mkt.get(mkt_id)
            if prev is None or dist < prev[0]:
                best_by_mkt[mkt_id] = (
                    dist,
                    float(r["yes_midpoint"]),
                    float(r["volume_24h"]),
                    float(r["volume_total"]) if r["volume_total"] is not None else None,
                )

        metrics: Dict[str, Dict[str, Optional[float]]] = {}
        for mkt_id, state_tuple in market_states.items():
            cur_mid = state_tuple[0]
            cur_vol24 = state_tuple[1] if len(state_tuple) > 1 else 0.0
            cur_vol_total = state_tuple[2] if len(state_tuple) > 2 else None
            matched = best_by_mkt.get(mkt_id)
            if matched is None:
                metrics[mkt_id] = {
                    "yes_midpoint_1h_ago": None,
                    "volume_24h_1h_ago": None,
                    "volume_total_1h_ago": None,
                    "pm_price_delta_1h": None,
                    "pm_volume_delta_1h": None,
                }
            else:
                prev_mid, prev_vol24, prev_vol_total = matched[1], matched[2], matched[3]
                if cur_vol_total is not None and prev_vol_total is not None:
                    vol_delta = round(cur_vol_total - prev_vol_total, 6)
                else:
                    vol_delta = round(cur_vol24 - prev_vol24, 6)
                metrics[mkt_id] = {
                    "yes_midpoint_1h_ago": prev_mid,
                    "volume_24h_1h_ago": prev_vol24,
                    "volume_total_1h_ago": prev_vol_total,
                    "pm_price_delta_1h": round(cur_mid - prev_mid, 6),
                    "pm_volume_delta_1h": vol_delta,
                }
        return metrics

    async def get_price_deltas_1h_bulk(
        self,
        market_midpoints: Dict[str, float],
        current_epoch_ms: int,
        tolerance_ms: int = 900_000,
    ) -> Dict[str, Optional[float]]:
        """Computes 1h YES midpoint shifts for all markets in a single SQLite range query."""
        activity = await self.get_activity_metrics_1h_bulk(
            market_states={mid: (px, 0.0) for mid, px in market_midpoints.items()},
            current_epoch_ms=current_epoch_ms,
            tolerance_ms=tolerance_ms,
        )
        return {mid: activity[mid]["pm_price_delta_1h"] for mid in market_midpoints}

    async def prune_old_snapshots(self, older_than_epoch_ms: int) -> int:
        async with self._client.session() as conn:
            cursor = await conn.execute(
                "DELETE FROM pm_market_snapshots WHERE timestamp_epoch_ms < ?",
                (older_than_epoch_ms,),
            )
            await conn.commit()
            deleted = int(cursor.rowcount or 0)
            await cursor.close()
            return deleted

    async def retain_recent_window(
        self,
        current_epoch_ms: int,
        retention_ms: int = DEFAULT_RETENTION_MS,
    ) -> int:
        cutoff = current_epoch_ms - retention_ms
        return await self.prune_old_snapshots(cutoff)


class AnomalyRepository:
    """Repository for Gate 1 detected MarketAnomalyDTO records."""

    def __init__(self, client: SQLiteClient) -> None:
        self._client = client

    async def save_anomaly(
        self,
        anomaly: MarketAnomalyDTO,
        passed_gate2: bool = False,
    ) -> None:
        async with self._client.session() as conn:
            await conn.execute(
                """
                INSERT OR REPLACE INTO anomalies (
                    anomaly_id,
                    timestamp_utc,
                    venue,
                    symbol_or_market_id,
                    asset_name_or_question,
                    target_token_id,
                    no_token_id,
                    sz_decimals,
                    tick_size,
                    proposed_direction,
                    current_price,
                    rvol_ratio,
                    oi_delta_1h_pct,
                    funding_rate_hourly,
                    vwap_distance_pct,
                    btc_1h_return_pct,
                    atr_14,
                    hours_to_resolution,
                    bid_ask_spread,
                    market_volume_usd,
                    neg_risk,
                    spot_perp_basis_pct,
                    funding_rate_1h_delta,
                    vwap_zscore,
                    clv_ratio,
                    raw_clv_ratio,
                    pm_price_delta_1h,
                    strategy_type,
                    quant_composite_score,
                    trigger_candle_close_ts_ms,
                    daily_vwap_price,
                    best_ask_yes,
                    best_ask_no,
                    arb_top_book_depth_usd,
                    passed_gate2
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    anomaly.anomaly_id,
                    to_utc_iso(anomaly.timestamp_utc),
                    anomaly.venue.value,
                    anomaly.symbol_or_market_id,
                    anomaly.asset_name_or_question,
                    anomaly.target_token_id,
                    anomaly.no_token_id,
                    anomaly.sz_decimals,
                    str(anomaly.tick_size),
                    anomaly.proposed_direction.value,
                    str(anomaly.current_price),
                    float(anomaly.rvol_ratio),
                    anomaly.oi_delta_1h_pct,
                    anomaly.funding_rate_hourly,
                    anomaly.vwap_distance_pct,
                    anomaly.btc_1h_return_pct,
                    str(anomaly.atr_14) if anomaly.atr_14 is not None else None,
                    anomaly.hours_to_resolution,
                    str(anomaly.bid_ask_spread),
                    str(anomaly.market_volume_usd)
                    if anomaly.market_volume_usd is not None
                    else None,
                    1 if anomaly.neg_risk else 0,
                    anomaly.spot_perp_basis_pct,
                    anomaly.funding_rate_1h_delta,
                    anomaly.vwap_zscore,
                    anomaly.clv_ratio,
                    float(anomaly.raw_clv_ratio)
                    if anomaly.raw_clv_ratio is not None
                    else None,
                    anomaly.pm_price_delta_1h,
                    anomaly.strategy_type.value,
                    float(anomaly.quant_composite_score),
                    anomaly.trigger_candle_close_ts_ms,
                    str(anomaly.daily_vwap_price)
                    if anomaly.daily_vwap_price is not None
                    else None,
                    str(anomaly.best_ask_yes)
                    if anomaly.best_ask_yes is not None
                    else None,
                    str(anomaly.best_ask_no)
                    if anomaly.best_ask_no is not None
                    else None,
                    str(anomaly.arb_top_book_depth_usd)
                    if anomaly.arb_top_book_depth_usd is not None
                    else None,
                    1 if passed_gate2 else 0,
                ),
            )
            await conn.commit()

    async def mark_passed_gate2(self, anomaly_id: str, passed: bool = True) -> None:
        async with self._client.session() as conn:
            await conn.execute(
                "UPDATE anomalies SET passed_gate2 = ? WHERE anomaly_id = ?",
                (1 if passed else 0, anomaly_id),
            )
            await conn.commit()

    async def get_anomaly(self, anomaly_id: str) -> Optional[MarketAnomalyDTO]:
        async with self._client.session() as conn:
            cursor = await conn.execute(
                "SELECT * FROM anomalies WHERE anomaly_id = ?",
                (anomaly_id,),
            )
            row = await cursor.fetchone()
            await cursor.close()
            if row is None:
                return None
            return self._row_to_dto(row)

    async def list_recent_anomalies(self, limit: int = 50) -> List[MarketAnomalyDTO]:
        async with self._client.session() as conn:
            cursor = await conn.execute(
                "SELECT * FROM anomalies ORDER BY timestamp_utc DESC LIMIT ?",
                (limit,),
            )
            rows = await cursor.fetchall()
            await cursor.close()
            return [self._row_to_dto(r) for r in rows]


    async def has_recent_gate2_evaluation(
        self,
        symbol_or_market_id: str,
        since_utc_iso: str,
        venue: Optional[VenueType] = None,
    ) -> bool:
        """
        Checks if `symbol_or_market_id` (optionally scoped by `venue`) has already had
        a Gate 2 evaluation attempt (including PENDING/FAILED/COMPLETED) at or after `since_utc_iso`.
        """
        cutoff = normalize_iso_cutoff(since_utc_iso)
        async with self._client.session() as conn:
            if venue is not None:
                cursor = await conn.execute(
                    """
                    SELECT 1
                    FROM anomalies a
                    INNER JOIN ai_verifications v ON a.anomaly_id = v.anomaly_id
                    WHERE a.venue = ?
                      AND a.symbol_or_market_id = ?
                      AND COALESCE(v.evaluated_at_utc, a.timestamp_utc) >= ?
                    LIMIT 1
                    """,
                    (venue.value, symbol_or_market_id, cutoff),
                )
            else:
                cursor = await conn.execute(
                    """
                    SELECT 1
                    FROM anomalies a
                    INNER JOIN ai_verifications v ON a.anomaly_id = v.anomaly_id
                    WHERE a.symbol_or_market_id = ?
                      AND COALESCE(v.evaluated_at_utc, a.timestamp_utc) >= ?
                    LIMIT 1
                    """,
                    (symbol_or_market_id, cutoff),
                )
            row = await cursor.fetchone()
            await cursor.close()
            return row is not None

    async def get_last_gate2_evaluation_meta(
        self,
        symbol_or_market_id: str,
        venue: Optional[VenueType] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        Returns the most recent Gate 2 evaluation timestamp, trigger 15m candle close
        timestamp, and whether the rejection was a Step 2A stale/short-circuit veto
        so Pre-Gate-2 can enforce extreme-breakout locks, same-candle locks, and
        adaptive 240m stale-freshness cooldowns on Polymarket.
        """
        async with self._client.session() as conn:
            if venue is not None:
                cursor = await conn.execute(
                    """
                    SELECT
                        COALESCE(v.evaluated_at_utc, a.timestamp_utc) AS eval_ts,
                        a.trigger_candle_close_ts_ms,
                        v.primary_catalyst_summary,
                        v.raw_json_response,
                        v.red_team_veto
                    FROM anomalies a
                    INNER JOIN ai_verifications v ON a.anomaly_id = v.anomaly_id
                    WHERE a.venue = ?
                      AND a.symbol_or_market_id = ?
                    ORDER BY COALESCE(v.evaluated_at_utc, a.timestamp_utc) DESC
                    LIMIT 1
                    """,
                    (venue.value, symbol_or_market_id),
                )
            else:
                cursor = await conn.execute(
                    """
                    SELECT
                        COALESCE(v.evaluated_at_utc, a.timestamp_utc) AS eval_ts,
                        a.trigger_candle_close_ts_ms,
                        v.primary_catalyst_summary,
                        v.raw_json_response,
                        v.red_team_veto
                    FROM anomalies a
                    INNER JOIN ai_verifications v ON a.anomaly_id = v.anomaly_id
                    WHERE a.symbol_or_market_id = ?
                    ORDER BY COALESCE(v.evaluated_at_utc, a.timestamp_utc) DESC
                    LIMIT 1
                    """,
                    (symbol_or_market_id,),
                )
            row = await cursor.fetchone()
            await cursor.close()
            if row is None or not row["eval_ts"]:
                return None
            raw_json = str(row["raw_json_response"] or "")
            summary_txt = str(row["primary_catalyst_summary"] or "")
            is_short_circuit = (
                '"step2a-short-circuit"' in raw_json
                or "step2a-short-circuit" in raw_json.lower()
                or "step 2a hard-veto short-circuit" in summary_txt.lower()
            )
            return {
                "evaluated_at_utc": parse_utc_iso(str(row["eval_ts"])),
                "trigger_candle_close_ts_ms": (
                    int(row["trigger_candle_close_ts_ms"])
                    if row["trigger_candle_close_ts_ms"] is not None
                    else None
                ),
                "is_step2a_short_circuit": is_short_circuit,
                "red_team_veto": bool(int(row["red_team_veto"] or 0)),
            }

    @staticmethod
    def _row_to_dto(row: object) -> MarketAnomalyDTO:
        r = dict(row)  # type: ignore[call-overload]
        ts = parse_utc_iso(str(r["timestamp_utc"]))
        sz_dec = int(r["sz_decimals"]) if r.get("sz_decimals") is not None else None
        tick = safe_decimal(r.get("tick_size"), Decimal("0.01"))
        sz_step = (
            (Decimal("1") if sz_dec == 0 else Decimal("10") ** (-sz_dec))
            if sz_dec is not None
            else tick
        )
        return MarketAnomalyDTO(
            anomaly_id=str(r["anomaly_id"]),
            timestamp_utc=ts,
            venue=VenueType(str(r["venue"])),
            symbol_or_market_id=str(r["symbol_or_market_id"]),
            asset_name_or_question=str(r["asset_name_or_question"]),
            target_token_id=str(r["target_token_id"]) if r.get("target_token_id") is not None else None,
            no_token_id=str(r["no_token_id"]) if r.get("no_token_id") is not None else None,
            sz_decimals=sz_dec,
            tick_size=tick,
            sz_decimals_or_tick=sz_step,
            current_price=safe_decimal(r["current_price"]),
            rvol_ratio=float(r["rvol_ratio"]),
            oi_delta_1h_pct=float(r["oi_delta_1h_pct"]) if r.get("oi_delta_1h_pct") is not None else None,
            funding_rate_hourly=float(r["funding_rate_hourly"]) if r.get("funding_rate_hourly") is not None else None,
            vwap_distance_pct=float(r["vwap_distance_pct"]) if r.get("vwap_distance_pct") is not None else None,
            btc_1h_return_pct=float(r["btc_1h_return_pct"]) if r.get("btc_1h_return_pct") is not None else None,
            atr_14=safe_decimal(r["atr_14"]) if r.get("atr_14") is not None else None,
            hours_to_resolution=float(r["hours_to_resolution"]) if r.get("hours_to_resolution") is not None else None,
            market_volume_usd=safe_decimal(r["market_volume_usd"]) if r.get("market_volume_usd") is not None else None,
            neg_risk=bool(int(r.get("neg_risk") or 0)),
            bid_ask_spread=safe_decimal(r.get("bid_ask_spread"), Decimal("0.0")),
            proposed_direction=SignalDirection(str(r["proposed_direction"])),
            spot_perp_basis_pct=(
                float(r["spot_perp_basis_pct"])
                if r.get("spot_perp_basis_pct") is not None
                else None
            ),
            funding_rate_1h_delta=(
                float(r["funding_rate_1h_delta"])
                if r.get("funding_rate_1h_delta") is not None
                else None
            ),
            vwap_zscore=(
                float(r["vwap_zscore"])
                if r.get("vwap_zscore") is not None
                else None
            ),
            clv_ratio=(
                float(r["clv_ratio"])
                if r.get("clv_ratio") is not None
                else None
            ),
            raw_clv_ratio=(
                safe_decimal(r["raw_clv_ratio"])
                if r.get("raw_clv_ratio") is not None
                else None
            ),
            pm_price_delta_1h=(
                float(r["pm_price_delta_1h"])
                if r.get("pm_price_delta_1h") is not None
                else None
            ),
            strategy_type=(
                StrategyType(str(r["strategy_type"]))
                if r.get("strategy_type")
                else StrategyType.MOMENTUM_BREAKOUT
            ),
            quant_composite_score=safe_decimal(
                r.get("quant_composite_score"), Decimal("0")
            ),
            trigger_candle_close_ts_ms=(
                int(r["trigger_candle_close_ts_ms"])
                if r.get("trigger_candle_close_ts_ms") is not None
                else None
            ),
            daily_vwap_price=(
                safe_decimal(r["daily_vwap_price"])
                if r.get("daily_vwap_price") is not None
                else None
            ),
            best_ask_yes=(
                safe_decimal(r["best_ask_yes"])
                if r.get("best_ask_yes") is not None
                else None
            ),
            best_ask_no=(
                safe_decimal(r["best_ask_no"])
                if r.get("best_ask_no") is not None
                else None
            ),
            arb_top_book_depth_usd=(
                safe_decimal(r["arb_top_book_depth_usd"])
                if r.get("arb_top_book_depth_usd") is not None
                else None
            ),
        )


class AIVerificationRepository:
    """Repository for Gate 2 AIVerificationResultDTO records and fail-closed attempt tracking."""

    def __init__(self, client: SQLiteClient) -> None:
        self._client = client

    async def record_evaluation_attempt(
        self,
        anomaly_id: str,
        is_paid_call: bool = True,
        evaluated_at_utc: Optional[datetime] = None,
    ) -> None:
        """
        Records a fail-closed PENDING verification attempt BEFORE dispatching any paid LLM call
        so timeouts/errors still enforce the 180m cooldown and 12/24h daily budget cap.
        """
        eval_iso = to_utc_iso(evaluated_at_utc or datetime.now(timezone.utc))
        async with self._client.session() as conn:
            await conn.execute(
                """
                INSERT OR REPLACE INTO ai_verifications (
                    anomaly_id,
                    primary_catalyst_summary,
                    source_timestamps_verified,
                    bull_thesis_score,
                    red_team_veto,
                    red_team_penalty,
                    estimated_win_probability,
                    final_confidence_score,
                    raw_json_response,
                    is_paid_call,
                    status,
                    evaluated_at_utc
                ) VALUES (?, ?, 0, 0, 1, 100, 0.0, 0, ?, ?, 'PENDING', ?)
                """,
                (
                    anomaly_id,
                    "[PENDING] Gate 2 evaluation attempt initiated",
                    json.dumps({"status": "PENDING", "is_paid_call": is_paid_call}),
                    1 if is_paid_call else 0,
                    eval_iso,
                ),
            )
            await conn.commit()

    async def save_verification(
        self,
        verification: AIVerificationResultDTO,
        raw_json_response: str,
        is_paid_call: bool = True,
        status: str = "COMPLETED",
        evaluated_at_utc: Optional[datetime] = None,
        ai_latency_ms: Optional[int] = None,
    ) -> None:
        # Infer non-paid if fallback or structural-arb bypass marker is present
        inferred_paid = is_paid_call and (
            '"FALLBACK_QUANT_ONLY"' not in raw_json_response
            and '"POLY_STRUCTURAL_ARB_BYPASS"' not in raw_json_response
            and not verification.primary_catalyst_summary.startswith("[FALLBACK_QUANT_ONLY]")
            and not verification.primary_catalyst_summary.startswith("[STRUCTURAL_ARB]")
        )
        resolved_latency_ms = (
            ai_latency_ms if ai_latency_ms is not None else verification.ai_latency_ms
        )
        eval_iso = (
            to_utc_iso(evaluated_at_utc)
            if evaluated_at_utc is not None
            else None
        )
        async with self._client.session() as conn:
            if eval_iso is None:
                cur = await conn.execute(
                    "SELECT timestamp_utc FROM anomalies WHERE anomaly_id = ?",
                    (verification.anomaly_id,),
                )
                a_row = await cur.fetchone()
                await cur.close()
                eval_iso = (
                    normalize_iso_cutoff(str(a_row["timestamp_utc"]))
                    if a_row is not None
                    else to_utc_iso(datetime.now(timezone.utc))
                )

            await conn.execute(
                """
                INSERT OR REPLACE INTO ai_verifications (
                    anomaly_id,
                    primary_catalyst_summary,
                    source_timestamps_verified,
                    bull_thesis_score,
                    red_team_veto,
                    red_team_penalty,
                    estimated_win_probability,
                    final_confidence_score,
                    raw_json_response,
                    is_paid_call,
                    status,
                    evaluated_at_utc,
                    ai_latency_ms,
                    ev_r,
                    conviction_tier,
                    risk_multiplier
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    verification.anomaly_id,
                    verification.primary_catalyst_summary,
                    1 if verification.source_timestamps_verified else 0,
                    verification.bull_thesis_score,
                    1 if verification.red_team_veto else 0,
                    verification.red_team_penalty,
                    verification.estimated_win_probability,
                    verification.final_confidence_score,
                    raw_json_response,
                    1 if inferred_paid else 0,
                    status,
                    eval_iso,
                    int(resolved_latency_ms) if resolved_latency_ms is not None else None,
                    verification.ev_r,
                    verification.conviction_tier,
                    str(verification.risk_multiplier),
                ),
            )
            await conn.commit()

    async def get_verification(
        self,
        anomaly_id: str,
    ) -> Optional[AIVerificationResultDTO]:
        async with self._client.session() as conn:
            cursor = await conn.execute(
                "SELECT * FROM ai_verifications WHERE anomaly_id = ?",
                (anomaly_id,),
            )
            row = await cursor.fetchone()
            await cursor.close()
            if row is None:
                return None
            r = dict(row)
            flaws: List[str] = []
            try:
                parsed_raw = json.loads(str(r["raw_json_response"]))
                if isinstance(parsed_raw, dict):
                    if isinstance(parsed_raw.get("red_team_flaws_detected"), list):
                        flaws = [str(item) for item in parsed_raw["red_team_flaws_detected"]]
                    elif isinstance(parsed_raw.get("step2a_catalyst"), dict) and isinstance(
                        parsed_raw["step2a_catalyst"].get("bear_flaws_detected"), list
                    ):
                        flaws = [
                            str(item)
                            for item in parsed_raw["step2a_catalyst"]["bear_flaws_detected"]
                        ]
            except (ValueError, TypeError):
                flaws = []
            return AIVerificationResultDTO(
                anomaly_id=str(r["anomaly_id"]),
                primary_catalyst_summary=str(r["primary_catalyst_summary"]),
                source_timestamps_verified=bool(int(r["source_timestamps_verified"])),
                bull_thesis_score=int(r["bull_thesis_score"]),
                red_team_flaws_detected=flaws,
                red_team_veto=bool(int(r["red_team_veto"])),
                red_team_penalty=int(r["red_team_penalty"]),
                estimated_win_probability=float(r["estimated_win_probability"]),
                final_confidence_score=int(r["final_confidence_score"]),
                ai_latency_ms=(
                    int(r["ai_latency_ms"])
                    if r.get("ai_latency_ms") is not None
                    else None
                ),
                ev_r=(float(r["ev_r"]) if r.get("ev_r") is not None else None),
                conviction_tier=(
                    str(r["conviction_tier"])
                    if r.get("conviction_tier")
                    else ("NONE" if bool(int(r["red_team_veto"])) else "TIER_2_FULL")
                ),
                risk_multiplier=(
                    safe_decimal(r["risk_multiplier"], Decimal("0.00"))
                    if r.get("risk_multiplier") is not None
                    else (Decimal("0.00") if bool(int(r["red_team_veto"])) else Decimal("1.00"))
                ),
            )

    async def count_rolling_24h_ai_calls(
        self,
        since_utc_iso: str,
        exclude_fallback_quant_only: bool = True,
    ) -> int:
        return await self.count_ai_calls_in_window(
            since_utc_iso=since_utc_iso,
            until_utc_iso=None,
            exclude_fallback_quant_only=exclude_fallback_quant_only,
        )

    async def count_rolling_1h_ai_calls(
        self,
        since_utc_iso: str,
        exclude_fallback_quant_only: bool = True,
    ) -> int:
        return await self.count_ai_calls_in_window(
            since_utc_iso=since_utc_iso,
            until_utc_iso=None,
            exclude_fallback_quant_only=exclude_fallback_quant_only,
        )

    async def count_ai_calls_in_window(
        self,
        since_utc_iso: str,
        until_utc_iso: Optional[str] = None,
        exclude_fallback_quant_only: bool = True,
    ) -> int:
        """
        Counts Gate 2 evaluation attempts (COMPLETED, PENDING, or FAILED) recorded
        in `ai_verifications` within `[since_utc_iso, until_utc_iso]`.
        """
        cutoff = normalize_iso_cutoff(since_utc_iso)
        clauses = ["COALESCE(v.evaluated_at_utc, a.timestamp_utc) >= ?"]
        params: List[Any] = [cutoff]
        if until_utc_iso is not None:
            clauses.append("COALESCE(v.evaluated_at_utc, a.timestamp_utc) <= ?")
            params.append(normalize_iso_cutoff(until_utc_iso))
        if exclude_fallback_quant_only:
            clauses.append("v.is_paid_call = 1")
            clauses.append('v.raw_json_response NOT LIKE \'%"FALLBACK_QUANT_ONLY"%\'')
            clauses.append("v.primary_catalyst_summary NOT LIKE '[FALLBACK_QUANT_ONLY]%'")
        where_sql = " AND ".join(clauses)
        async with self._client.session() as conn:
            cursor = await conn.execute(
                f"""
                SELECT COUNT(*) AS cnt
                FROM ai_verifications v
                INNER JOIN anomalies a ON a.anomaly_id = v.anomaly_id
                WHERE {where_sql}
                """,
                tuple(params),
            )
            row = await cursor.fetchone()
            await cursor.close()
            if row is None or row["cnt"] is None:
                return 0
            return int(row["cnt"])


class TradeRepository:
    """Repository for Gate 3 & Execution trades, MFE/MAE tracking, and Circuit Breaker queries."""

    def __init__(self, client: SQLiteClient) -> None:
        self._client = client

    @property
    def client(self) -> SQLiteClient:
        return self._client

    async def create_trade(
        self,
        trade: TradeRecordDTO,
        conn: Optional[aiosqlite.Connection] = None,
    ) -> None:
        params = (
            trade.order_id,
            trade.anomaly_id,
            trade.venue.value,
            trade.symbol_or_market_id,
            trade.execution_mode.value,
            trade.direction.value,
            trade.status.value,
            str(trade.entry_price),
            str(trade.exit_price) if trade.exit_price is not None else None,
            str(trade.stop_loss_price),
            str(trade.take_profit_price),
            str(trade.position_size_usd),
            str(trade.position_size_units),
            str(trade.realized_pnl_usd),
            str(trade.fees_paid_usd),
            str(trade.slippage_est_usd),
            float(trade.max_favorable_excursion_pct),
            float(trade.max_adverse_excursion_pct),
            trade.close_reason,
            to_utc_iso(trade.opened_at_utc),
            to_utc_iso(trade.closed_at_utc) if trade.closed_at_utc is not None else None,
            trade.target_token_id,
            str(trade.initial_atr_14) if trade.initial_atr_14 is not None else None,
            1 if trade.trailing_be_activated else 0,
            str(trade.margin_locked_usd),
            trade.sz_decimals,
            str(trade.tick_size),
            1 if trade.neg_risk else 0,
            trade.exchange_order_id,
            trade.sl_order_id,
            trade.tp_order_id,
            trade.cloid,
            str(trade.filled_units) if trade.filled_units is not None else None,
            trade.strategy_type.value,
            str(trade.initial_stop_loss_price)
            if trade.initial_stop_loss_price is not None
            else str(trade.stop_loss_price),
            int(trade.ratchet_stage),
            trade.macro_theme,
            float(trade.quote_drift_pct) if trade.quote_drift_pct is not None else None,
            int(trade.total_exec_delay_ms) if trade.total_exec_delay_ms is not None else None,
            1 if trade.partial_tp_taken else 0,
            str(trade.initial_position_units)
            if trade.initial_position_units is not None
            else str(trade.position_size_units),
            str(trade.realized_partial_pnl_usd),
            str(trade.runner_peak_price) if trade.runner_peak_price is not None else None,
            str(trade.entry_atr_15m)
            if trade.entry_atr_15m is not None
            else (str(trade.initial_atr_14) if trade.initial_atr_14 is not None else None),
            trade.execution_order_type,
            trade.risk_regime_mode,
        )
        sql = """
            INSERT OR REPLACE INTO trades (
                order_id,
                anomaly_id,
                venue,
                symbol_or_market_id,
                execution_mode,
                direction,
                status,
                entry_price,
                exit_price,
                stop_loss_price,
                take_profit_price,
                position_size_usd,
                position_size_units,
                realized_pnl_usd,
                fees_paid_usd,
                slippage_est_usd,
                max_favorable_excursion_pct,
                max_adverse_excursion_pct,
                close_reason,
                opened_at_utc,
                closed_at_utc,
                target_token_id,
                initial_atr_14,
                trailing_be_activated,
                margin_locked_usd,
                sz_decimals,
                tick_size,
                neg_risk,
                exchange_order_id,
                sl_order_id,
                tp_order_id,
                cloid,
                filled_units,
                strategy_type,
                initial_stop_loss_price,
                ratchet_stage,
                macro_theme,
                quote_drift_pct,
                total_exec_delay_ms,
                partial_tp_taken,
                initial_position_units,
                realized_partial_pnl_usd,
                runner_peak_price,
                entry_atr_15m,
                execution_order_type,
                risk_regime_mode
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """
        if conn is not None:
            await conn.execute(sql, params)
            return
        async with self._client.session() as c:
            await c.execute(sql, params)
            await c.commit()

    async def get_trade(self, order_id: str) -> Optional[TradeRecordDTO]:
        async with self._client.session() as conn:
            cursor = await conn.execute(
                "SELECT * FROM trades WHERE order_id = ?",
                (order_id,),
            )
            row = await cursor.fetchone()
            await cursor.close()
            if row is None:
                return None
            return self._row_to_dto(row)

    async def list_open_trades(
        self,
        venue: Optional[VenueType] = None,
    ) -> List[TradeRecordDTO]:
        async with self._client.session() as conn:
            if venue is not None:
                cursor = await conn.execute(
                    "SELECT * FROM trades WHERE status = ? AND venue = ? ORDER BY opened_at_utc ASC",
                    (OrderStatus.OPEN.value, venue.value),
                )
            else:
                cursor = await conn.execute(
                    "SELECT * FROM trades WHERE status = ? ORDER BY opened_at_utc ASC",
                    (OrderStatus.OPEN.value,),
                )
            rows = await cursor.fetchall()
            await cursor.close()
            return [self._row_to_dto(r) for r in rows]


    async def update_stop_loss(
        self,
        order_id: str,
        new_stop_loss: Decimal,
        trailing_be_activated: Optional[bool] = None,
        sl_order_id: Optional[str] = None,
        ratchet_stage: Optional[int] = None,
    ) -> None:
        async with self._client.session() as conn:
            sets = ["stop_loss_price = ?"]
            params: List[Any] = [str(new_stop_loss)]
            if trailing_be_activated is not None:
                sets.append("trailing_be_activated = ?")
                params.append(1 if trailing_be_activated else 0)
            if sl_order_id is not None:
                sets.append("sl_order_id = ?")
                params.append(sl_order_id)
            if ratchet_stage is not None:
                sets.append("ratchet_stage = ?")
                params.append(int(ratchet_stage))
            params.append(order_id)
            await conn.execute(
                f"UPDATE trades SET {', '.join(sets)} WHERE order_id = ?",
                tuple(params),
            )
            await conn.commit()

    async def update_excursions(
        self,
        order_id: str,
        mfe_pct: float,
        mae_pct: float,
    ) -> None:
        async with self._client.session() as conn:
            await conn.execute(
                """
                UPDATE trades
                SET max_favorable_excursion_pct = ?,
                    max_adverse_excursion_pct = ?
                WHERE order_id = ?
                """,
                (round(float(mfe_pct), 6), round(float(mae_pct), 6), order_id),
            )
            await conn.commit()

    async def update_filled_units(
        self,
        order_id: str,
        filled_units: Decimal,
    ) -> None:
        async with self._client.session() as conn:
            await conn.execute(
                """
                UPDATE trades
                SET filled_units = ?
                WHERE order_id = ?
                """,
                (str(filled_units), order_id),
            )
            await conn.commit()

    async def record_partial_tp_and_activate_runner(
        self,
        order_id: str,
        remaining_units: Decimal,
        remaining_position_usd: Decimal,
        remaining_margin_locked_usd: Decimal,
        realized_partial_pnl_usd: Decimal,
        total_fees_paid_usd: Decimal,
        new_stop_loss: Decimal,
        runner_peak_price: Decimal,
        sl_order_id: Optional[str] = None,
        tp_order_id: Optional[str] = None,
        remaining_slippage_est_usd: Optional[Decimal] = None,
        conn: Optional[aiosqlite.Connection] = None,
    ) -> None:
        """
        Atomically updates an open Hyperliquid trade after harvesting 50% at TP1 (+1.80R),
        converting the remaining 50% into an uncapped ATR trailing runner.
        """
        sets = [
            "partial_tp_taken = 1",
            "position_size_units = ?",
            "filled_units = CASE WHEN filled_units IS NOT NULL THEN ? ELSE NULL END",
            "position_size_usd = ?",
            "margin_locked_usd = ?",
            "realized_partial_pnl_usd = ?",
            "fees_paid_usd = ?",
            "stop_loss_price = ?",
            "runner_peak_price = ?",
            "trailing_be_activated = 1",
            "ratchet_stage = 2",
        ]
        params: List[Any] = [
            str(remaining_units),
            str(remaining_units),
            str(remaining_position_usd),
            str(remaining_margin_locked_usd),
            str(realized_partial_pnl_usd),
            str(total_fees_paid_usd),
            str(new_stop_loss),
            str(runner_peak_price),
        ]
        if sl_order_id is not None:
            sets.append("sl_order_id = ?")
            params.append(sl_order_id)
        if tp_order_id is not None:
            sets.append("tp_order_id = ?")
            params.append(tp_order_id if tp_order_id else None)
        if remaining_slippage_est_usd is not None:
            sets.append("slippage_est_usd = ?")
            params.append(str(remaining_slippage_est_usd))
        params.append(order_id)
        sql = f"UPDATE trades SET {', '.join(sets)} WHERE order_id = ?"
        if conn is not None:
            await conn.execute(sql, tuple(params))
            return
        async with self._client.session() as c:
            await c.execute(sql, tuple(params))
            await c.commit()

    async def update_runner_peak_and_stop(
        self,
        order_id: str,
        runner_peak_price: Decimal,
        new_stop_loss: Optional[Decimal] = None,
        sl_order_id: Optional[str] = None,
    ) -> None:
        """Monotonically updates runner peak excursion price and optional ATR chandelier trailing stop."""
        sets = ["runner_peak_price = ?"]
        params: List[Any] = [str(runner_peak_price)]
        if new_stop_loss is not None:
            sets.append("stop_loss_price = ?")
            params.append(str(new_stop_loss))
        if sl_order_id is not None:
            sets.append("sl_order_id = ?")
            params.append(sl_order_id)
        params.append(order_id)
        async with self._client.session() as conn:
            await conn.execute(
                f"UPDATE trades SET {', '.join(sets)} WHERE order_id = ?",
                tuple(params),
            )
            await conn.commit()

    async def count_trades_opened_since(
        self,
        since_utc_iso: str,
    ) -> int:
        """Counts all trades opened at or after `since_utc_iso` (for MAX_DAILY_NEW_TRADES cap)."""
        norm_since = normalize_iso_cutoff(since_utc_iso)
        async with self._client.session() as conn:
            cursor = await conn.execute(
                """
                SELECT COUNT(*) AS cnt
                FROM trades
                WHERE opened_at_utc >= ?
                  AND status != 'CANCELLED'
                """,
                (norm_since,),
            )
            row = await cursor.fetchone()
            await cursor.close()
        return int(row["cnt"]) if row is not None and row["cnt"] is not None else 0

    async def get_last_stop_loss_closed_at(
        self,
        symbol_or_market_id: str,
        venue: Optional[VenueType] = None,
    ) -> Optional[datetime]:
        """
        BOLT v3.1 Per-Symbol Post-SL Whipsaw Cooldown lookup:
        Returns the most recent UTC close timestamp for `symbol_or_market_id` where
        the trade closed at a full stop-loss (`status = 'CLOSED_SL'` or
        `close_reason = 'STOP_LOSS_HIT'`).
        """
        clauses = [
            "symbol_or_market_id = ?",
            "(status = ? OR close_reason = ?)",
            "closed_at_utc IS NOT NULL",
        ]
        params: List[Any] = [
            symbol_or_market_id,
            OrderStatus.CLOSED_SL.value,
            "STOP_LOSS_HIT",
        ]
        if venue is not None:
            clauses.append("venue = ?")
            params.append(venue.value)
        where_sql = " AND ".join(clauses)
        async with self._client.session() as conn:
            cursor = await conn.execute(
                f"""
                SELECT closed_at_utc
                FROM trades
                WHERE {where_sql}
                ORDER BY closed_at_utc DESC, rowid DESC
                LIMIT 1
                """,
                tuple(params),
            )
            row = await cursor.fetchone()
            await cursor.close()
        if row is None or not row["closed_at_utc"]:
            return None
        return parse_utc_iso(str(row["closed_at_utc"]))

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
        conn: Optional[aiosqlite.Connection] = None,
    ) -> None:
        reason = close_reason or status.value
        norm_closed = normalize_iso_cutoff(closed_at_utc_iso)

        async def _apply(c: aiosqlite.Connection) -> None:
            if fees_paid_usd is not None and slippage_est_usd is not None:
                await c.execute(
                    """
                    UPDATE trades
                    SET status = ?,
                        exit_price = ?,
                        realized_pnl_usd = ?,
                        fees_paid_usd = ?,
                        slippage_est_usd = ?,
                        close_reason = ?,
                        closed_at_utc = ?
                    WHERE order_id = ?
                    """,
                    (
                        status.value,
                        str(exit_price),
                        str(realized_pnl_usd),
                        str(fees_paid_usd),
                        str(slippage_est_usd),
                        reason,
                        norm_closed,
                        order_id,
                    ),
                )
            else:
                await c.execute(
                    """
                    UPDATE trades
                    SET status = ?,
                        exit_price = ?,
                        realized_pnl_usd = ?,
                        close_reason = ?,
                        closed_at_utc = ?
                    WHERE order_id = ?
                    """,
                    (
                        status.value,
                        str(exit_price),
                        str(realized_pnl_usd),
                        reason,
                        norm_closed,
                        order_id,
                    ),
                )

        if conn is not None:
            await _apply(conn)
            return
        async with self._client.session() as c:
            await _apply(c)
            await c.commit()

    async def get_recent_closed_trades(
        self,
        limit: int = 3,
        after_closed_at_utc_iso: Optional[str] = None,
        since_utc_iso: Optional[str] = None,
    ) -> List[TradeRecordDTO]:
        placeholders = ", ".join("?" for _ in CLOSED_ORDER_STATUSES)
        clauses = [f"status IN ({placeholders})"]
        params: List[Any] = [s.value for s in CLOSED_ORDER_STATUSES]
        if after_closed_at_utc_iso is not None:
            clauses.append("closed_at_utc > ?")
            params.append(normalize_iso_cutoff(after_closed_at_utc_iso))
        if since_utc_iso is not None:
            clauses.append("closed_at_utc >= ?")
            params.append(normalize_iso_cutoff(since_utc_iso))
        params.append(limit)
        where_sql = " AND ".join(clauses)
        async with self._client.session() as conn:
            cursor = await conn.execute(
                f"""
                SELECT * FROM trades
                WHERE {where_sql}
                ORDER BY closed_at_utc DESC, rowid DESC
                LIMIT ?
                """,
                tuple(params),
            )
            rows = await cursor.fetchall()
            await cursor.close()
            return [self._row_to_dto(r) for r in rows]

    async def get_recent_closed_trades_summary(
        self,
        limit: int = 5,
    ) -> Dict[str, Any]:
        """
        Returns the last `limit` closed trades joined with Gate 1 entry metrics
        (`rvol_ratio`, `oi_delta_1h_pct`, `funding_rate_hourly`) plus rolling win rate
        and current consecutive loss streak for Step 2A episodic post-mortem memory.
        """
        safe_limit = max(1, int(limit))
        closed_statuses = tuple(s.value for s in CLOSED_ORDER_STATUSES)
        placeholders = ", ".join("?" for _ in closed_statuses)
        async with self._client.session() as conn:
            cursor = await conn.execute(
                f"""
                SELECT
                    t.symbol_or_market_id,
                    t.venue,
                    t.direction AS trade_direction,
                    t.close_reason,
                    t.realized_pnl_usd,
                    t.max_favorable_excursion_pct,
                    t.max_adverse_excursion_pct,
                    a.rvol_ratio,
                    a.oi_delta_1h_pct,
                    a.funding_rate_hourly
                FROM trades t
                LEFT JOIN anomalies a ON a.anomaly_id = t.anomaly_id
                WHERE t.status IN ({placeholders})
                ORDER BY t.closed_at_utc DESC, t.rowid DESC
                LIMIT ?
                """,
                (*closed_statuses, safe_limit),
            )
            recent_rows = await cursor.fetchall()
            await cursor.close()

            stats_cur = await conn.execute(
                f"""
                SELECT status, realized_pnl_usd
                FROM trades
                WHERE status IN ({placeholders})
                ORDER BY closed_at_utc DESC, rowid DESC
                LIMIT 50
                """,
                closed_statuses,
            )
            stats_rows = await stats_cur.fetchall()
            await stats_cur.close()

        recent_trades: List[Dict[str, Any]] = []
        for row in recent_rows:
            r = dict(row)
            pnl_dec = safe_decimal(r.get("realized_pnl_usd"), Decimal("0"))
            recent_trades.append(
                {
                    "symbol_or_market_id": str(r.get("symbol_or_market_id") or ""),
                    "venue": str(r.get("venue") or ""),
                    "trade_direction": str(r.get("trade_direction") or ""),
                    "close_reason": str(r.get("close_reason") or ""),
                    "realized_pnl_usd": float(pnl_dec),
                    "max_favorable_excursion_pct": float(
                        r.get("max_favorable_excursion_pct") or 0.0
                    ),
                    "max_adverse_excursion_pct": float(
                        r.get("max_adverse_excursion_pct") or 0.0
                    ),
                    "rvol_ratio": (
                        float(r["rvol_ratio"]) if r.get("rvol_ratio") is not None else None
                    ),
                    "oi_delta_1h_pct": (
                        float(r["oi_delta_1h_pct"])
                        if r.get("oi_delta_1h_pct") is not None
                        else None
                    ),
                    "funding_rate_hourly": (
                        float(r["funding_rate_hourly"])
                        if r.get("funding_rate_hourly") is not None
                        else None
                    ),
                }
            )

        total_closed = len(stats_rows)
        wins = 0
        breakevens = 0
        consecutive_losses = 0
        streak_open = True
        for srow in stats_rows:
            st_val = str(srow["status"] or "")
            pnl = safe_decimal(srow["realized_pnl_usd"], Decimal("0"))
            if st_val == OrderStatus.CLOSED_BE.value:
                breakevens += 1
                streak_open = False
                continue
            if pnl > Decimal("0"):
                wins += 1
                streak_open = False
            elif pnl < Decimal("0"):
                if streak_open:
                    consecutive_losses += 1
            else:
                streak_open = False

        decisive = max(0, total_closed - breakevens)
        win_rate_pct = (
            round((wins / decisive) * 100.0, 2) if decisive > 0 else None
        )
        return {
            "total_closed": total_closed,
            "wins": wins,
            "breakevens": breakevens,
            "win_rate_pct": win_rate_pct,
            "consecutive_losses": consecutive_losses,
            "recent_trades": recent_trades,
        }

    async def list_closed_trades_in_window(
        self,
        since_utc_iso: str,
        until_utc_iso: Optional[str] = None,
    ) -> List[TradeRecordDTO]:
        closed_vals = [s.value for s in CLOSED_ORDER_STATUSES]
        placeholders = ", ".join("?" for _ in closed_vals)
        clauses = [
            f"status IN ({placeholders})",
            "closed_at_utc IS NOT NULL",
            "closed_at_utc >= ?",
        ]
        params: List[Any] = [
            *closed_vals,
            normalize_iso_cutoff(since_utc_iso),
        ]
        if until_utc_iso is not None:
            clauses.append("closed_at_utc <= ?")
            params.append(normalize_iso_cutoff(until_utc_iso))
        where_sql = " AND ".join(clauses)
        async with self._client.session() as conn:
            cursor = await conn.execute(
                f"""
                SELECT * FROM trades
                WHERE {where_sql}
                ORDER BY closed_at_utc ASC, rowid ASC
                """,
                tuple(params),
            )
            rows = await cursor.fetchall()
            await cursor.close()
            return [self._row_to_dto(r) for r in rows]

    async def count_closed_trades(self, exclude_be: bool = False) -> int:
        statuses = [
            s.value
            for s in CLOSED_ORDER_STATUSES
            if not (exclude_be and s == OrderStatus.CLOSED_BE)
        ]
        placeholders = ", ".join("?" for _ in statuses)
        async with self._client.session() as conn:
            cursor = await conn.execute(
                f"SELECT COUNT(*) AS cnt FROM trades WHERE status IN ({placeholders})",
                tuple(statuses),
            )
            row = await cursor.fetchone()
            await cursor.close()
            return int(row["cnt"]) if row and row["cnt"] is not None else 0

    async def get_rolling_24h_realized_pnl(self, since_utc_iso: str) -> Decimal:
        cutoff = normalize_iso_cutoff(since_utc_iso)
        closed_vals = [s.value for s in CLOSED_ORDER_STATUSES]
        placeholders = ", ".join("?" for _ in closed_vals)
        async with self._client.session() as conn:
            cursor = await conn.execute(
                f"""
                SELECT realized_pnl_usd FROM trades
                WHERE status IN ({placeholders})
                  AND closed_at_utc IS NOT NULL
                  AND closed_at_utc >= ?
                """,
                (*closed_vals, cutoff),
            )
            rows = await cursor.fetchall()
            await cursor.close()
            total = Decimal("0.0")
            for row in rows:
                total += safe_decimal(row["realized_pnl_usd"])
            return total

    async def cancel_all_open_trades(
        self,
        closed_at_utc_iso: str,
        conn: Optional[aiosqlite.Connection] = None,
    ) -> int:
        norm_closed = normalize_iso_cutoff(closed_at_utc_iso)
        sql = """
            UPDATE trades
            SET status = ?,
                close_reason = ?,
                closed_at_utc = ?
            WHERE status = ?
        """
        params = (
            OrderStatus.CANCELLED.value,
            "CIRCUIT_BREAKER_OR_HALT",
            norm_closed,
            OrderStatus.OPEN.value,
        )
        if conn is not None:
            cursor = await conn.execute(sql, params)
            count = int(cursor.rowcount or 0)
            await cursor.close()
            return count
        async with self._client.session() as c:
            cursor = await c.execute(sql, params)
            await c.commit()
            count = int(cursor.rowcount or 0)
            await cursor.close()
            return count

    @staticmethod
    def _row_to_dto(row: object) -> TradeRecordDTO:
        r = dict(row)  # type: ignore[call-overload]
        opened_at = parse_utc_iso(str(r["opened_at_utc"]))
        closed_at: Optional[datetime] = None
        if r.get("closed_at_utc"):
            closed_at = parse_utc_iso(str(r["closed_at_utc"]))
        return TradeRecordDTO(
            order_id=str(r["order_id"]),
            anomaly_id=str(r["anomaly_id"]),
            venue=VenueType(str(r["venue"])),
            symbol_or_market_id=str(r["symbol_or_market_id"]),
            execution_mode=ExecutionMode(str(r["execution_mode"])),
            direction=SignalDirection(str(r["direction"])),
            status=OrderStatus(str(r["status"])),
            entry_price=safe_decimal(r["entry_price"]),
            exit_price=safe_decimal(r["exit_price"]) if r.get("exit_price") is not None else None,
            stop_loss_price=safe_decimal(r["stop_loss_price"]),
            take_profit_price=safe_decimal(r["take_profit_price"]),
            position_size_usd=safe_decimal(r["position_size_usd"]),
            position_size_units=safe_decimal(r["position_size_units"]),
            realized_pnl_usd=safe_decimal(r.get("realized_pnl_usd")),
            fees_paid_usd=safe_decimal(r.get("fees_paid_usd")),
            slippage_est_usd=safe_decimal(r.get("slippage_est_usd")),
            max_favorable_excursion_pct=float(r.get("max_favorable_excursion_pct") or 0.0),
            max_adverse_excursion_pct=float(r.get("max_adverse_excursion_pct") or 0.0),
            close_reason=str(r["close_reason"]) if r.get("close_reason") is not None else None,
            opened_at_utc=opened_at,
            closed_at_utc=closed_at,
            target_token_id=str(r["target_token_id"]) if r.get("target_token_id") is not None else None,
            initial_atr_14=safe_decimal(r["initial_atr_14"]) if r.get("initial_atr_14") is not None else None,
            trailing_be_activated=bool(int(r.get("trailing_be_activated") or 0)),
            margin_locked_usd=safe_decimal(r.get("margin_locked_usd")),
            sz_decimals=int(r["sz_decimals"]) if r.get("sz_decimals") is not None else None,
            tick_size=safe_decimal(r.get("tick_size"), Decimal("0.01")),
            neg_risk=bool(int(r.get("neg_risk") or 0)),
            exchange_order_id=(
                str(r["exchange_order_id"]) if r.get("exchange_order_id") is not None else None
            ),
            sl_order_id=str(r["sl_order_id"]) if r.get("sl_order_id") is not None else None,
            tp_order_id=str(r["tp_order_id"]) if r.get("tp_order_id") is not None else None,
            cloid=str(r["cloid"]) if r.get("cloid") is not None else None,
            filled_units=(
                safe_decimal(r["filled_units"]) if r.get("filled_units") is not None else None
            ),
            strategy_type=(
                StrategyType(str(r["strategy_type"]))
                if r.get("strategy_type")
                else StrategyType.MOMENTUM_BREAKOUT
            ),
            initial_stop_loss_price=(
                safe_decimal(r["initial_stop_loss_price"])
                if r.get("initial_stop_loss_price") is not None
                else None
            ),
            ratchet_stage=int(r.get("ratchet_stage") or 0),
            macro_theme=(
                str(r["macro_theme"]) if r.get("macro_theme") is not None else None
            ),
            quote_drift_pct=(
                float(r["quote_drift_pct"])
                if r.get("quote_drift_pct") is not None
                else None
            ),
            total_exec_delay_ms=(
                int(r["total_exec_delay_ms"])
                if r.get("total_exec_delay_ms") is not None
                else None
            ),
            partial_tp_taken=bool(int(r.get("partial_tp_taken") or 0)),
            initial_position_units=(
                safe_decimal(r["initial_position_units"])
                if r.get("initial_position_units") is not None
                else None
            ),
            realized_partial_pnl_usd=safe_decimal(
                r.get("realized_partial_pnl_usd"), Decimal("0.0")
            ),
            runner_peak_price=(
                safe_decimal(r["runner_peak_price"])
                if r.get("runner_peak_price") is not None
                else None
            ),
            entry_atr_15m=(
                safe_decimal(r["entry_atr_15m"])
                if r.get("entry_atr_15m") is not None
                else None
            ),
            execution_order_type=str(
                r.get("execution_order_type") or ExecutionOrderType.TAKER_FALLBACK.value
            ),
            risk_regime_mode=str(
                r.get("risk_regime_mode") or RiskRegimeMode.BASE.value
            ),
        )


class PendingApprovalRepository:
    """Repository for persistent SEMI_AUTO Telegram approval proposals with 5-minute TTL."""

    def __init__(self, client: SQLiteClient) -> None:
        self._client = client

    @staticmethod
    def _row_to_dto(row: object) -> PendingApprovalDTO:
        r = dict(row)  # type: ignore[call-overload]
        return PendingApprovalDTO(
            order_id=str(r["order_id"]),
            anomaly=MarketAnomalyDTO.model_validate_json(str(r["anomaly_json"])),
            verification=AIVerificationResultDTO.model_validate_json(
                str(r["verification_json"])
            ),
            order=ApprovedOrderDTO.model_validate_json(str(r["order_json"])),
            created_at_utc=parse_utc_iso(str(r["created_at_utc"])),
            expires_at_utc=parse_utc_iso(str(r["expires_at_utc"])),
            status=str(r.get("status") or "PENDING"),
            resolution_reason=(
                str(r["resolution_reason"])
                if r.get("resolution_reason") is not None
                else None
            ),
        )

    async def save_pending(self, approval: PendingApprovalDTO) -> None:
        async with self._client.transaction() as conn:
            await conn.execute(
                """
                INSERT OR REPLACE INTO pending_approvals (
                    order_id,
                    anomaly_id,
                    venue,
                    symbol_or_market_id,
                    anomaly_json,
                    verification_json,
                    order_json,
                    created_at_utc,
                    expires_at_utc,
                    status,
                    resolution_reason
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    approval.order_id,
                    approval.anomaly.anomaly_id,
                    approval.order.venue.value,
                    approval.order.symbol_or_market_id,
                    approval.anomaly.model_dump_json(),
                    approval.verification.model_dump_json(),
                    approval.order.model_dump_json(),
                    to_utc_iso(approval.created_at_utc),
                    to_utc_iso(approval.expires_at_utc),
                    approval.status,
                    approval.resolution_reason,
                ),
            )

    async def get_pending(self, order_id: str) -> Optional[PendingApprovalDTO]:
        async with self._client.session() as conn:
            cursor = await conn.execute(
                "SELECT * FROM pending_approvals WHERE order_id = ?",
                (order_id,),
            )
            row = await cursor.fetchone()
            await cursor.close()
            if row is None:
                return None
            return self._row_to_dto(row)

    async def list_active_pending(
        self,
        now_utc: Optional[datetime] = None,
    ) -> List[PendingApprovalDTO]:
        ref_now = now_utc or datetime.now(timezone.utc)
        now_iso = to_utc_iso(ref_now)
        async with self._client.session() as conn:
            cursor = await conn.execute(
                """
                SELECT * FROM pending_approvals
                WHERE status = 'PENDING' AND expires_at_utc > ?
                ORDER BY created_at_utc ASC
                """,
                (now_iso,),
            )
            rows = await cursor.fetchall()
            await cursor.close()
            return [self._row_to_dto(r) for r in rows]


    async def mark_status(
        self,
        order_id: str,
        status: str,
        reason: Optional[str] = None,
    ) -> None:
        async with self._client.transaction() as conn:
            await conn.execute(
                """
                UPDATE pending_approvals
                SET status = ?,
                    resolution_reason = ?
                WHERE order_id = ?
                """,
                (status, reason, order_id),
            )

    async def expire_stale(self, now_utc: Optional[datetime] = None) -> int:
        ref_now = now_utc or datetime.now(timezone.utc)
        now_iso = to_utc_iso(ref_now)
        async with self._client.transaction() as conn:
            cursor = await conn.execute(
                """
                UPDATE pending_approvals
                SET status = 'EXPIRED',
                    resolution_reason = 'TTL_EXPIRED'
                WHERE status = 'PENDING' AND expires_at_utc <= ?
                """,
                (now_iso,),
            )
            count = int(cursor.rowcount or 0)
            await cursor.close()
            return count

    async def cancel_all_pending(self, reason: str = "EMERGENCY_HALT") -> int:
        async with self._client.transaction() as conn:
            cursor = await conn.execute(
                """
                UPDATE pending_approvals
                SET status = 'CANCELLED',
                    resolution_reason = ?
                WHERE status = 'PENDING'
                """,
                (reason,),
            )
            count = int(cursor.rowcount or 0)
            await cursor.close()
            return count


class BrierRepository:
    """Repository for tracking and computing Brier calibration scores."""

    def __init__(self, client: SQLiteClient) -> None:
        self._client = client

    async def record_prediction(
        self,
        record: BrierTrackingDTO,
        conn: Optional[aiosqlite.Connection] = None,
    ) -> None:
        sql = """
            INSERT OR REPLACE INTO brier_tracking (
                prediction_id,
                anomaly_id,
                predicted_prob,
                actual_outcome,
                brier_score_component,
                recorded_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?)
        """
        params = (
            record.prediction_id,
            record.anomaly_id,
            record.predicted_prob,
            record.actual_outcome,
            record.brier_score_component,
            to_utc_iso(record.recorded_at_utc),
        )
        if conn is not None:
            await conn.execute(sql, params)
            return
        async with self._client.session() as c:
            await c.execute(sql, params)
            await c.commit()

    async def resolve_prediction(
        self,
        prediction_id: str,
        actual_outcome: int,
        conn: Optional[aiosqlite.Connection] = None,
    ) -> Optional[BrierTrackingDTO]:
        if actual_outcome not in (0, 1):
            raise ValueError("actual_outcome must be 0 or 1")

        async def _apply(c: aiosqlite.Connection) -> Optional[BrierTrackingDTO]:
            cursor = await c.execute(
                "SELECT * FROM brier_tracking WHERE prediction_id = ?",
                (prediction_id,),
            )
            row = await cursor.fetchone()
            await cursor.close()
            if row is None:
                return None
            r = dict(row)
            predicted_prob = float(r["predicted_prob"])
            brier_component = (predicted_prob - float(actual_outcome)) ** 2
            await c.execute(
                """
                UPDATE brier_tracking
                SET actual_outcome = ?,
                    brier_score_component = ?
                WHERE prediction_id = ?
                """,
                (actual_outcome, brier_component, prediction_id),
            )
            recorded_at = parse_utc_iso(str(r["recorded_at_utc"]))
            return BrierTrackingDTO(
                prediction_id=str(r["prediction_id"]),
                anomaly_id=str(r["anomaly_id"]),
                predicted_prob=predicted_prob,
                actual_outcome=actual_outcome,
                brier_score_component=brier_component,
                recorded_at_utc=recorded_at,
            )

        if conn is not None:
            return await _apply(conn)
        async with self._client.transaction() as c:
            return await _apply(c)

    async def mark_neutral_breakeven(
        self,
        prediction_id: str,
        conn: Optional[aiosqlite.Connection] = None,
    ) -> None:
        """
        Marks a closed breakeven (`CLOSED_BE`) prediction as neutral (`actual_outcome = NULL`,
        `brier_score_component = NULL`) so breakeven scratches do not penalize Brier calibration.
        """
        sql = """
            UPDATE brier_tracking
            SET actual_outcome = NULL,
                brier_score_component = NULL
            WHERE prediction_id = ?
        """
        if conn is not None:
            await conn.execute(sql, (prediction_id,))
            return
        async with self._client.transaction() as c:
            await c.execute(sql, (prediction_id,))

    async def get_mean_brier_score(self) -> Optional[float]:
        return await self.get_mean_brier_score_in_window()

    async def get_mean_brier_score_in_window(
        self,
        since_utc_iso: Optional[str] = None,
        until_utc_iso: Optional[str] = None,
    ) -> Optional[float]:
        clauses = ["brier_score_component IS NOT NULL"]
        params: List[Any] = []
        if since_utc_iso is not None:
            clauses.append("recorded_at_utc >= ?")
            params.append(normalize_iso_cutoff(since_utc_iso))
        if until_utc_iso is not None:
            clauses.append("recorded_at_utc <= ?")
            params.append(normalize_iso_cutoff(until_utc_iso))
        where_sql = " AND ".join(clauses)
        async with self._client.session() as conn:
            cursor = await conn.execute(
                f"""
                SELECT AVG(brier_score_component) AS mean_brier
                FROM brier_tracking
                WHERE {where_sql}
                """,
                tuple(params),
            )
            row = await cursor.fetchone()
            await cursor.close()
            if row is None or row["mean_brier"] is None:
                return None
            return float(row["mean_brier"])


class FunnelMetricsRepository:
    """Repository for daily atomic funnel bottleneck & conversion telemetry (`funnel_metrics`)."""

    def __init__(self, client: SQLiteClient) -> None:
        self._client = client

    @staticmethod
    def _row_to_dto(row: Any) -> FunnelMetricsDTO:
        r = dict(row)
        return FunnelMetricsDTO(
            metric_date_utc=str(r["metric_date_utc"]),
            hl_scanned=int(r.get("hl_scanned") or 0),
            hl_passed_gate1=int(r.get("hl_passed_gate1") or 0),
            pm_scanned=int(r.get("pm_scanned") or 0),
            pm_passed_gate1=int(r.get("pm_passed_gate1") or 0),
            pre_gate2_shield_blocked=int(r.get("pre_gate2_shield_blocked") or 0),
            gate2_approved=int(r.get("gate2_approved") or 0),
            gate2_vetoed=int(r.get("gate2_vetoed") or 0),
            trades_opened=int(r.get("trades_opened") or 0),
        )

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
    ) -> FunnelMetricsDTO:
        async with self._client.transaction() as conn:
            await conn.execute(
                """
                INSERT INTO funnel_metrics (
                    metric_date_utc,
                    hl_scanned,
                    hl_passed_gate1,
                    pm_scanned,
                    pm_passed_gate1,
                    pre_gate2_shield_blocked,
                    gate2_approved,
                    gate2_vetoed,
                    trades_opened
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(metric_date_utc) DO UPDATE SET
                    hl_scanned = hl_scanned + excluded.hl_scanned,
                    hl_passed_gate1 = hl_passed_gate1 + excluded.hl_passed_gate1,
                    pm_scanned = pm_scanned + excluded.pm_scanned,
                    pm_passed_gate1 = pm_passed_gate1 + excluded.pm_passed_gate1,
                    pre_gate2_shield_blocked = pre_gate2_shield_blocked + excluded.pre_gate2_shield_blocked,
                    gate2_approved = gate2_approved + excluded.gate2_approved,
                    gate2_vetoed = gate2_vetoed + excluded.gate2_vetoed,
                    trades_opened = trades_opened + excluded.trades_opened
                """,
                (
                    metric_date_utc,
                    int(hl_scanned),
                    int(hl_passed_gate1),
                    int(pm_scanned),
                    int(pm_passed_gate1),
                    int(pre_gate2_shield_blocked),
                    int(gate2_approved),
                    int(gate2_vetoed),
                    int(trades_opened),
                ),
            )
            cursor = await conn.execute(
                "SELECT * FROM funnel_metrics WHERE metric_date_utc = ?",
                (metric_date_utc,),
            )
            row = await cursor.fetchone()
            await cursor.close()
            assert row is not None
            return self._row_to_dto(row)

    async def get_metrics_for_date(
        self,
        metric_date_utc: str,
    ) -> Optional[FunnelMetricsDTO]:
        async with self._client.session() as conn:
            cursor = await conn.execute(
                "SELECT * FROM funnel_metrics WHERE metric_date_utc = ?",
                (metric_date_utc,),
            )
            row = await cursor.fetchone()
            await cursor.close()
            if row is None:
                return None
            return self._row_to_dto(row)

    async def get_aggregated_metrics(
        self,
        since_date_utc: str,
        until_date_utc: Optional[str] = None,
    ) -> FunnelMetricsDTO:
        clauses = ["metric_date_utc >= ?"]
        params: List[Any] = [since_date_utc]
        if until_date_utc is not None:
            clauses.append("metric_date_utc <= ?")
            params.append(until_date_utc)
        where_sql = " AND ".join(clauses)
        async with self._client.session() as conn:
            cursor = await conn.execute(
                f"""
                SELECT
                    COALESCE(SUM(hl_scanned), 0) AS hl_scanned,
                    COALESCE(SUM(hl_passed_gate1), 0) AS hl_passed_gate1,
                    COALESCE(SUM(pm_scanned), 0) AS pm_scanned,
                    COALESCE(SUM(pm_passed_gate1), 0) AS pm_passed_gate1,
                    COALESCE(SUM(pre_gate2_shield_blocked), 0) AS pre_gate2_shield_blocked,
                    COALESCE(SUM(gate2_approved), 0) AS gate2_approved,
                    COALESCE(SUM(gate2_vetoed), 0) AS gate2_vetoed,
                    COALESCE(SUM(trades_opened), 0) AS trades_opened
                FROM funnel_metrics
                WHERE {where_sql}
                """,
                tuple(params),
            )
            row = await cursor.fetchone()
            await cursor.close()
            label = (
                f"{since_date_utc}..{until_date_utc}"
                if until_date_utc is not None
                else f"{since_date_utc}..now"
            )
            if row is None:
                return FunnelMetricsDTO(metric_date_utc=label)
            r = dict(row)
            return FunnelMetricsDTO(
                metric_date_utc=label,
                hl_scanned=int(r.get("hl_scanned") or 0),
                hl_passed_gate1=int(r.get("hl_passed_gate1") or 0),
                pm_scanned=int(r.get("pm_scanned") or 0),
                pm_passed_gate1=int(r.get("pm_passed_gate1") or 0),
                pre_gate2_shield_blocked=int(r.get("pre_gate2_shield_blocked") or 0),
                gate2_approved=int(r.get("gate2_approved") or 0),
                gate2_vetoed=int(r.get("gate2_vetoed") or 0),
                trades_opened=int(r.get("trades_opened") or 0),
            )


class HazardBlacklistRepository:
    """Repository for async AI Radar symbol hazard blacklists with automatic TTL expiration."""

    def __init__(self, client: SQLiteClient) -> None:
        self._client = client

    @staticmethod
    def _row_to_dto(row: Any) -> HazardBlacklistEntryDTO:
        r = dict(row)
        return HazardBlacklistEntryDTO(
            symbol=str(r["symbol"]).upper(),
            reason=str(r.get("reason") or ""),
            severity=str(r.get("severity") or "HIGH").upper(),
            created_at_utc=parse_utc_iso(str(r["created_at_utc"])),
            expires_at_utc=parse_utc_iso(str(r["expires_at_utc"])),
        )

    async def upsert_hazards(
        self,
        entries: List[HazardBlacklistEntryDTO],
    ) -> None:
        if not entries:
            return
        async with self._client.transaction() as conn:
            await conn.executemany(
                """
                INSERT OR REPLACE INTO hazard_blacklist (
                    symbol, reason, severity, created_at_utc, expires_at_utc
                ) VALUES (?, ?, ?, ?, ?)
                """,
                [
                    (
                        e.symbol.strip().upper(),
                        e.reason.strip()[:400],
                        e.severity.strip().upper() or "HIGH",
                        to_utc_iso(e.created_at_utc),
                        to_utc_iso(e.expires_at_utc),
                    )
                    for e in entries
                    if e.symbol.strip()
                ],
            )

    async def list_active_hazards(
        self,
        now_utc: Optional[datetime] = None,
    ) -> List[HazardBlacklistEntryDTO]:
        ref_now = now_utc or datetime.now(timezone.utc)
        now_iso = to_utc_iso(ref_now)
        async with self._client.session() as conn:
            cursor = await conn.execute(
                """
                SELECT symbol, reason, severity, created_at_utc, expires_at_utc
                FROM hazard_blacklist
                WHERE expires_at_utc > ?
                ORDER BY expires_at_utc DESC
                """,
                (now_iso,),
            )
            rows = await cursor.fetchall()
            await cursor.close()
            return [self._row_to_dto(r) for r in rows]

    async def prune_expired_hazards(
        self,
        now_utc: Optional[datetime] = None,
    ) -> int:
        ref_now = now_utc or datetime.now(timezone.utc)
        now_iso = to_utc_iso(ref_now)
        async with self._client.transaction() as conn:
            cursor = await conn.execute(
                "DELETE FROM hazard_blacklist WHERE expires_at_utc <= ?",
                (now_iso,),
            )
            deleted = int(cursor.rowcount or 0)
            await cursor.close()
            return deleted


class MacroRadarRepository:
    """Repository for persisting the latest Async AI Macro Radar bias and volatility alert."""

    def __init__(self, client: SQLiteClient) -> None:
        self._client = client

    async def save_state(self, state: MacroRadarStateDTO) -> None:
        ref_now = state.updated_at_utc or datetime.now(timezone.utc)
        async with self._client.transaction() as conn:
            await conn.execute(
                """
                INSERT OR REPLACE INTO macro_radar_state (
                    id,
                    macro_bias,
                    volatility_alert,
                    confidence_0_to_1,
                    summary,
                    source_model,
                    updated_at_utc
                ) VALUES (1, ?, ?, ?, ?, ?, ?)
                """,
                (
                    state.macro_bias.value,
                    1 if state.volatility_alert else 0,
                    float(state.confidence_0_to_1),
                    state.summary[:600],
                    state.source_model[:80],
                    to_utc_iso(ref_now),
                ),
            )

    async def get_latest_state(self) -> Optional[MacroRadarStateDTO]:
        async with self._client.session() as conn:
            cursor = await conn.execute(
                "SELECT * FROM macro_radar_state WHERE id = 1"
            )
            row = await cursor.fetchone()
            await cursor.close()
            if row is None:
                return None
            r = dict(row)
            raw_bias = str(r.get("macro_bias") or "NEUTRAL").upper()
            try:
                bias = MacroBias(raw_bias)
            except ValueError:
                bias = MacroBias.NEUTRAL
            return MacroRadarStateDTO(
                macro_bias=bias,
                volatility_alert=bool(int(r.get("volatility_alert") or 0)),
                confidence_0_to_1=max(0.0, min(1.0, float(r.get("confidence_0_to_1") or 0.5))),
                summary=str(r.get("summary") or ""),
                source_model=str(r.get("source_model") or "DEFAULT"),
                updated_at_utc=(
                    parse_utc_iso(str(r["updated_at_utc"]))
                    if r.get("updated_at_utc")
                    else None
                ),
            )

    async def record_radar_call(
        self,
        called_at_utc: Optional[datetime] = None,
        source_model: str = "deepseek-flash",
        status: str = "COMPLETED",
    ) -> None:
        """Persists one AI Radar invocation timestamp for accurate rolling 24h quota tracking."""
        ref_now = called_at_utc or datetime.now(timezone.utc)
        called_iso = to_utc_iso(ref_now)
        prune_cutoff = to_utc_iso(ref_now - timedelta(days=7))
        async with self._client.transaction() as conn:
            await conn.execute(
                """
                INSERT INTO ai_radar_calls (called_at_utc, source_model, status)
                VALUES (?, ?, ?)
                """,
                (
                    called_iso,
                    (source_model or "deepseek-flash")[:80],
                    (status or "COMPLETED")[:40],
                ),
            )
            await conn.execute(
                "DELETE FROM ai_radar_calls WHERE called_at_utc < ?",
                (prune_cutoff,),
            )

    async def count_radar_calls_24h(self, since_utc_iso: str) -> int:
        """Counts persisted AI Radar calls within the rolling 24h window."""
        cutoff = normalize_iso_cutoff(since_utc_iso)
        async with self._client.session() as conn:
            cursor = await conn.execute(
                "SELECT COUNT(*) AS c FROM ai_radar_calls WHERE called_at_utc >= ?",
                (cutoff,),
            )
            row = await cursor.fetchone()
            await cursor.close()
            return int(row["c"]) if row is not None and row["c"] is not None else 0
