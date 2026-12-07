import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator, Optional, Sequence, Tuple
import aiosqlite

logger = logging.getLogger(__name__)


SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
PRAGMA foreign_keys=ON;
PRAGMA busy_timeout=5000;

CREATE TABLE IF NOT EXISTS hl_oi_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    coin TEXT NOT NULL,
    timestamp_epoch_ms INTEGER NOT NULL,
    open_interest REAL NOT NULL,
    mark_px REAL NOT NULL,
    funding_rate REAL DEFAULT 0.0
);

CREATE INDEX IF NOT EXISTS idx_hl_oi_coin_time ON hl_oi_snapshots(coin, timestamp_epoch_ms);

CREATE TABLE IF NOT EXISTS pm_market_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    market_id TEXT NOT NULL,
    timestamp_epoch_ms INTEGER NOT NULL,
    yes_midpoint REAL NOT NULL,
    volume_24h REAL NOT NULL,
    volume_total REAL
);

CREATE INDEX IF NOT EXISTS idx_pm_snap_mkt_time ON pm_market_snapshots(market_id, timestamp_epoch_ms);

CREATE TABLE IF NOT EXISTS anomalies (
    anomaly_id TEXT PRIMARY KEY,
    timestamp_utc TEXT NOT NULL,
    venue TEXT NOT NULL,
    symbol_or_market_id TEXT NOT NULL,
    asset_name_or_question TEXT NOT NULL,
    target_token_id TEXT,
    no_token_id TEXT,
    sz_decimals INTEGER,
    tick_size TEXT DEFAULT '0.01',
    proposed_direction TEXT NOT NULL,
    current_price TEXT NOT NULL,
    rvol_ratio REAL NOT NULL,
    oi_delta_1h_pct REAL,
    funding_rate_hourly REAL,
    vwap_distance_pct REAL,
    btc_1h_return_pct REAL,
    atr_14 TEXT,
    hours_to_resolution REAL,
    bid_ask_spread TEXT DEFAULT '0.0',
    market_volume_usd TEXT,
    neg_risk INTEGER DEFAULT 0,
    spot_perp_basis_pct REAL,
    funding_rate_1h_delta REAL,
    vwap_zscore REAL,
    clv_ratio REAL,
    raw_clv_ratio REAL,
    pm_price_delta_1h REAL,
    strategy_type TEXT DEFAULT 'MOMENTUM_BREAKOUT',
    quant_composite_score REAL DEFAULT 0.0,
    trigger_candle_close_ts_ms INTEGER,
    daily_vwap_price TEXT,
    best_ask_yes TEXT,
    best_ask_no TEXT,
    arb_top_book_depth_usd TEXT,
    passed_gate2 INTEGER DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_anomalies_sym_ts ON anomalies(symbol_or_market_id, timestamp_utc);
CREATE INDEX IF NOT EXISTS idx_anomalies_venue_sym_ts ON anomalies(venue, symbol_or_market_id, timestamp_utc);
CREATE INDEX IF NOT EXISTS idx_anomalies_ts ON anomalies(timestamp_utc);

CREATE TABLE IF NOT EXISTS ai_verifications (
    anomaly_id TEXT PRIMARY KEY,
    primary_catalyst_summary TEXT NOT NULL,
    source_timestamps_verified INTEGER NOT NULL,
    bull_thesis_score INTEGER NOT NULL,
    red_team_veto INTEGER NOT NULL,
    red_team_penalty INTEGER NOT NULL,
    estimated_win_probability REAL NOT NULL,
    final_confidence_score INTEGER NOT NULL,
    raw_json_response TEXT NOT NULL,
    is_paid_call INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'COMPLETED',
    evaluated_at_utc TEXT,
    ai_latency_ms INTEGER,
    ev_r REAL,
    conviction_tier TEXT DEFAULT 'NONE',
    risk_multiplier TEXT DEFAULT '0.00',
    FOREIGN KEY(anomaly_id) REFERENCES anomalies(anomaly_id)
);

CREATE TABLE IF NOT EXISTS account_ledger (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    equity_usd TEXT NOT NULL,
    available_margin_usd TEXT NOT NULL,
    locked_margin_usd TEXT NOT NULL DEFAULT '0.000000',
    realized_pnl_cumulative_usd TEXT NOT NULL DEFAULT '0.000000',
    total_fees_paid_usd TEXT NOT NULL DEFAULT '0.000000',
    peak_equity_usd TEXT,
    updated_at_utc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS risk_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    circuit_breaker_until_utc TEXT,
    circuit_breaker_reason TEXT DEFAULT '',
    last_loss_streak_closed_at_utc TEXT,
    daily_equity_anchor_usd TEXT NOT NULL,
    daily_equity_anchor_date_utc TEXT NOT NULL,
    last_weekly_digest_utc TEXT,
    last_monthly_digest_utc TEXT,
    updated_at_utc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS trades (
    order_id TEXT PRIMARY KEY,
    anomaly_id TEXT NOT NULL,
    venue TEXT NOT NULL,
    symbol_or_market_id TEXT NOT NULL,
    execution_mode TEXT NOT NULL,
    direction TEXT NOT NULL,
    status TEXT NOT NULL,
    entry_price TEXT NOT NULL,
    exit_price TEXT,
    stop_loss_price TEXT NOT NULL,
    take_profit_price TEXT NOT NULL,
    position_size_usd TEXT NOT NULL,
    position_size_units TEXT NOT NULL,
    realized_pnl_usd TEXT DEFAULT '0.0',
    fees_paid_usd TEXT DEFAULT '0.0',
    slippage_est_usd TEXT DEFAULT '0.0',
    max_favorable_excursion_pct REAL DEFAULT 0.0,
    max_adverse_excursion_pct REAL DEFAULT 0.0,
    close_reason TEXT,
    opened_at_utc TEXT NOT NULL,
    closed_at_utc TEXT,
    target_token_id TEXT,
    initial_atr_14 TEXT,
    trailing_be_activated INTEGER DEFAULT 0,
    margin_locked_usd TEXT DEFAULT '0.0',
    sz_decimals INTEGER,
    tick_size TEXT DEFAULT '0.01',
    neg_risk INTEGER DEFAULT 0,
    exchange_order_id TEXT,
    sl_order_id TEXT,
    tp_order_id TEXT,
    cloid TEXT,
    filled_units TEXT,
    strategy_type TEXT DEFAULT 'MOMENTUM_BREAKOUT',
    initial_stop_loss_price TEXT,
    ratchet_stage INTEGER DEFAULT 0,
    macro_theme TEXT,
    quote_drift_pct REAL,
    total_exec_delay_ms INTEGER,
    partial_tp_taken INTEGER DEFAULT 0,
    initial_position_units TEXT,
    realized_partial_pnl_usd TEXT DEFAULT '0.0',
    runner_peak_price TEXT,
    entry_atr_15m TEXT,
    execution_order_type TEXT DEFAULT 'TAKER_FALLBACK',
    risk_regime_mode TEXT DEFAULT 'BASE',
    FOREIGN KEY(anomaly_id) REFERENCES anomalies(anomaly_id)
);

CREATE INDEX IF NOT EXISTS idx_trades_status_closed ON trades(status, closed_at_utc);

CREATE TABLE IF NOT EXISTS pending_approvals (
    order_id TEXT PRIMARY KEY,
    anomaly_id TEXT NOT NULL,
    venue TEXT NOT NULL,
    symbol_or_market_id TEXT NOT NULL,
    anomaly_json TEXT NOT NULL,
    verification_json TEXT NOT NULL,
    order_json TEXT NOT NULL,
    created_at_utc TEXT NOT NULL,
    expires_at_utc TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'PENDING',
    resolution_reason TEXT
);

CREATE INDEX IF NOT EXISTS idx_pending_approvals_status_exp ON pending_approvals(status, expires_at_utc);

CREATE TABLE IF NOT EXISTS brier_tracking (
    prediction_id TEXT PRIMARY KEY,
    anomaly_id TEXT NOT NULL,
    predicted_prob REAL NOT NULL,
    actual_outcome INTEGER,
    brier_score_component REAL,
    recorded_at_utc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS funnel_metrics (
    metric_date_utc TEXT PRIMARY KEY,
    hl_scanned INTEGER NOT NULL DEFAULT 0,
    hl_passed_gate1 INTEGER NOT NULL DEFAULT 0,
    pm_scanned INTEGER NOT NULL DEFAULT 0,
    pm_passed_gate1 INTEGER NOT NULL DEFAULT 0,
    pre_gate2_shield_blocked INTEGER NOT NULL DEFAULT 0,
    gate2_approved INTEGER NOT NULL DEFAULT 0,
    gate2_vetoed INTEGER NOT NULL DEFAULT 0,
    trades_opened INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS hazard_blacklist (
    symbol TEXT PRIMARY KEY,
    reason TEXT NOT NULL,
    severity TEXT NOT NULL DEFAULT 'HIGH',
    created_at_utc TEXT NOT NULL,
    expires_at_utc TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_hazard_blacklist_exp ON hazard_blacklist(expires_at_utc);

CREATE TABLE IF NOT EXISTS macro_radar_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    macro_bias TEXT NOT NULL DEFAULT 'NEUTRAL',
    volatility_alert INTEGER NOT NULL DEFAULT 0,
    confidence_0_to_1 REAL NOT NULL DEFAULT 0.5,
    summary TEXT NOT NULL DEFAULT '',
    source_model TEXT NOT NULL DEFAULT 'DEFAULT',
    updated_at_utc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ai_radar_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    called_at_utc TEXT NOT NULL,
    source_model TEXT NOT NULL DEFAULT 'deepseek-flash',
    status TEXT NOT NULL DEFAULT 'COMPLETED'
);

CREATE INDEX IF NOT EXISTS idx_ai_radar_calls_ts ON ai_radar_calls(called_at_utc);
"""


class SQLiteClient:
    """Async SQLite connection manager enforcing WAL journal mode, busy_timeout, and atomic transactions."""

    def __init__(self, db_path: str) -> None:
        self._db_path = db_path
        self._conn: Optional[aiosqlite.Connection] = None
        self._lock = asyncio.Lock()

    @property
    def db_path(self) -> str:
        return self._db_path

    async def initialize(self) -> None:
        async with self._lock:
            if self._conn is None:
                if self._db_path and self._db_path != ":memory:":
                    Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)
                self._conn = await aiosqlite.connect(self._db_path, timeout=5.0)
                self._conn.row_factory = aiosqlite.Row
            await self._conn.execute("PRAGMA busy_timeout=5000;")
            await self._conn.execute("PRAGMA journal_mode=WAL;")
            await self._conn.execute("PRAGMA synchronous=NORMAL;")
            await self._conn.execute("PRAGMA foreign_keys=ON;")
            await self._conn.executescript(SCHEMA_SQL)
            await self._ensure_table_columns(
                self._conn,
                "hl_oi_snapshots",
                [
                    ("funding_rate", "REAL DEFAULT 0.0"),
                ],
            )
            await self._ensure_table_columns(
                self._conn,
                "pm_market_snapshots",
                [
                    ("volume_total", "REAL"),
                ],
            )
            await self._ensure_table_columns(
                self._conn,
                "anomalies",
                [
                    ("no_token_id", "TEXT"),
                    ("sz_decimals", "INTEGER"),
                    ("tick_size", "TEXT DEFAULT '0.01'"),
                    ("vwap_distance_pct", "REAL"),
                    ("btc_1h_return_pct", "REAL"),
                    ("atr_14", "TEXT"),
                    ("hours_to_resolution", "REAL"),
                    ("bid_ask_spread", "TEXT DEFAULT '0.0'"),
                    ("market_volume_usd", "TEXT"),
                    ("neg_risk", "INTEGER DEFAULT 0"),
                    ("spot_perp_basis_pct", "REAL"),
                    ("funding_rate_1h_delta", "REAL"),
                    ("vwap_zscore", "REAL"),
                    ("clv_ratio", "REAL"),
                    ("raw_clv_ratio", "REAL"),
                    ("pm_price_delta_1h", "REAL"),
                    ("strategy_type", "TEXT DEFAULT 'MOMENTUM_BREAKOUT'"),
                    ("quant_composite_score", "REAL DEFAULT 0.0"),
                    ("trigger_candle_close_ts_ms", "INTEGER"),
                    ("daily_vwap_price", "TEXT"),
                    ("best_ask_yes", "TEXT"),
                    ("best_ask_no", "TEXT"),
                    ("arb_top_book_depth_usd", "TEXT"),
                ],
            )
            await self._ensure_table_columns(
                self._conn,
                "ai_verifications",
                [
                    ("is_paid_call", "INTEGER NOT NULL DEFAULT 1"),
                    ("status", "TEXT NOT NULL DEFAULT 'COMPLETED'"),
                    ("evaluated_at_utc", "TEXT"),
                    ("ai_latency_ms", "INTEGER"),
                    ("ev_r", "REAL"),
                    ("conviction_tier", "TEXT"),
                    ("risk_multiplier", "TEXT"),
                ],
            )
            await self._ensure_table_columns(
                self._conn,
                "account_ledger",
                [
                    ("peak_equity_usd", "TEXT"),
                ],
            )
            await self._ensure_table_columns(
                self._conn,
                "risk_state",
                [
                    ("last_weekly_digest_utc", "TEXT"),
                    ("last_monthly_digest_utc", "TEXT"),
                ],
            )
            await self._ensure_table_columns(
                self._conn,
                "trades",
                [
                    ("fees_paid_usd", "TEXT DEFAULT '0.0'"),
                    ("slippage_est_usd", "TEXT DEFAULT '0.0'"),
                    ("max_favorable_excursion_pct", "REAL DEFAULT 0.0"),
                    ("max_adverse_excursion_pct", "REAL DEFAULT 0.0"),
                    ("close_reason", "TEXT"),
                    ("target_token_id", "TEXT"),
                    ("initial_atr_14", "TEXT"),
                    ("trailing_be_activated", "INTEGER DEFAULT 0"),
                    ("margin_locked_usd", "TEXT DEFAULT '0.0'"),
                    ("sz_decimals", "INTEGER"),
                    ("tick_size", "TEXT DEFAULT '0.01'"),
                    ("neg_risk", "INTEGER DEFAULT 0"),
                    ("exchange_order_id", "TEXT"),
                    ("sl_order_id", "TEXT"),
                    ("tp_order_id", "TEXT"),
                    ("cloid", "TEXT"),
                    ("filled_units", "TEXT"),
                    ("strategy_type", "TEXT DEFAULT 'MOMENTUM_BREAKOUT'"),
                    ("initial_stop_loss_price", "TEXT"),
                    ("ratchet_stage", "INTEGER DEFAULT 0"),
                    ("macro_theme", "TEXT"),
                    ("quote_drift_pct", "REAL"),
                    ("total_exec_delay_ms", "INTEGER"),
                    ("partial_tp_taken", "INTEGER DEFAULT 0"),
                    ("initial_position_units", "TEXT"),
                    ("realized_partial_pnl_usd", "TEXT DEFAULT '0.0'"),
                    ("runner_peak_price", "TEXT"),
                    ("entry_atr_15m", "TEXT"),
                    ("execution_order_type", "TEXT DEFAULT 'TAKER_FALLBACK'"),
                    ("risk_regime_mode", "TEXT DEFAULT 'BASE'"),
                ],
            )
            await self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_ai_verif_eval_ts "
                "ON ai_verifications(evaluated_at_utc, is_paid_call);"
            )
            await self._conn.execute("PRAGMA busy_timeout=5000;")
            await self._conn.execute("PRAGMA journal_mode=WAL;")
            await self._conn.execute("PRAGMA synchronous=NORMAL;")
            await self._conn.execute("PRAGMA foreign_keys=ON;")
            await self._conn.commit()

    @staticmethod
    async def _ensure_table_columns(
        conn: aiosqlite.Connection,
        table_name: str,
        migrations: Sequence[Tuple[str, str]],
    ) -> None:
        if table_name not in (
            "hl_oi_snapshots",
            "pm_market_snapshots",
            "anomalies",
            "ai_verifications",
            "account_ledger",
            "risk_state",
            "trades",
        ):
            raise ValueError(f"Unsupported migration table: {table_name}")
        cursor = await conn.execute(f"PRAGMA table_info({table_name});")
        rows = await cursor.fetchall()
        await cursor.close()
        existing = {str(r["name"]) for r in rows}

        for col_name, col_def in migrations:
            if col_name not in existing:
                await conn.execute(
                    f"ALTER TABLE {table_name} ADD COLUMN {col_name} {col_def};"
                )

    async def get_connection(self) -> aiosqlite.Connection:
        if self._conn is None:
            await self.initialize()
        assert self._conn is not None
        return self._conn

    @asynccontextmanager
    async def session(self) -> AsyncIterator[aiosqlite.Connection]:
        conn = await self.get_connection()
        async with self._lock:
            yield conn

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[aiosqlite.Connection]:
        """
        Acquires the connection lock and runs an atomic BEGIN IMMEDIATE SQLite transaction,
        committing on success or rolling back on any exception.
        """
        conn = await self.get_connection()
        async with self._lock:
            if conn.in_transaction:
                yield conn
                return
            await conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                await conn.commit()
            except Exception:
                try:
                    await conn.rollback()
                except Exception:
                    pass
                raise

    async def get_journal_mode(self) -> str:
        async with self.session() as conn:
            cursor = await conn.execute("PRAGMA journal_mode;")
            row = await cursor.fetchone()
            await cursor.close()
            if row is None:
                return ""
            return str(row[0]).lower()

    async def close(self) -> None:
        async with self._lock:
            if self._conn is not None:
                try:
                    if self._db_path and self._db_path != ":memory:":
                        await self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
                except Exception as exc:
                    logger.warning("[WARN] SQLite WAL checkpoint on close failed: %s", exc)
                await self._conn.close()
                self._conn = None
