import json
import logging
import math
import os
import sqlite3
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from dashboard.api.auth import DashboardConfig
from dashboard.api.schemas import (
    AiRadarOverview,
    BtcRegimeOverview,
    CandlePoint,
    CircuitBreakerOverview,
    DecisionItem,
    EquityPoint,
    Funnel24hMetrics,
    HealthResponse,
    LeaderboardEntry,
    OpenPositionItem,
    OverviewResponse,
    SnapshotResponse,
    StrategyBreakdownEntry,
    SummaryMetrics,
    TelemetryEventItem,
    TransactionItem,
)

logger = logging.getLogger(__name__)

_ALLOWED_TABLES: Set[str] = {
    "account_ledger",
    "risk_state",
    "trades",
    "anomalies",
    "ai_verifications",
    "brier_tracking",
    "funnel_metrics",
    "pm_market_snapshots",
    "hazard_blacklist",
    "macro_radar_state",
    "ai_radar_calls",
}
_CLOSED_STATUSES: Tuple[str, ...] = (
    "CLOSED_TP",
    "CLOSED_TP_TRAIL",
    "CLOSED_TP_RUNNER",
    "CLOSED_BE",
    "CLOSED_SL",
    "CLOSED_MANUAL",
)


def _safe_float(val: Any, default: float = 0.0) -> float:
    if val is None or val == "":
        return default
    try:
        parsed = float(val)
        return parsed if math.isfinite(parsed) else default
    except (TypeError, ValueError):
        return default


def _safe_opt_float(val: Any) -> Optional[float]:
    if val is None or val == "":
        return None
    try:
        parsed = float(val)
        return parsed if math.isfinite(parsed) else None
    except (TypeError, ValueError):
        return None


def _safe_int(val: Any, default: int = 0) -> int:
    if val is None or val == "":
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _parse_iso_dt(raw: Optional[str]) -> Optional[datetime]:
    if not raw:
        return None
    try:
        cleaned = str(raw).strip()
        if cleaned.endswith("Z"):
            cleaned = cleaned[:-1] + "+00:00"
        dt = datetime.fromisoformat(cleaned)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def _format_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _extract_flaws_from_raw_json(raw_json: Optional[str]) -> List[str]:
    if not raw_json:
        return []
    try:
        parsed = json.loads(raw_json)
        if isinstance(parsed, dict):
            flaws = parsed.get("red_team_flaws_detected")
            if isinstance(flaws, list):
                return [str(x)[:160] for x in flaws[:5] if str(x).strip()]
            err = parsed.get("error_detail")
            if isinstance(err, str) and err.strip():
                return [err.strip()[:160]]
    except Exception:
        pass
    return []


class ReadOnlyTelemetryReader:
    """
    Strictly read-only SQLite + JSONL telemetry reader for the isolated BOLT v2.1 sidecar.
    Enforces SQLite URI `mode=ro`, `PRAGMA query_only = ON`, and `PRAGMA busy_timeout = 3000`.
    Dynamically inspects `PRAGMA table_info(...)` so future schema migrations never break queries.
    """

    def __init__(self, config: DashboardConfig) -> None:
        self._config = config

    @property
    def config(self) -> DashboardConfig:
        return self._config

    @property
    def db_path(self) -> Path:
        return Path(self._config.sqlite_db_path)

    @property
    def events_path(self) -> Path:
        return Path(self._config.telemetry_events_path)

    @property
    def heartbeat_path(self) -> Path:
        return self.db_path.parent / ".bolt_heartbeat"

    def open_readonly_connection(self) -> sqlite3.Connection:
        resolved = self.db_path.resolve()
        if not resolved.exists():
            raise FileNotFoundError(f"SQLite database not found: {resolved}")
        uri = f"{resolved.as_uri()}?mode=ro"
        try:
            conn = sqlite3.connect(uri, uri=True, timeout=3.0, check_same_thread=False)
        except sqlite3.OperationalError:
            # Fallback when mounted :ro and engine is stopped with no -shm file
            conn = sqlite3.connect(
                f"{resolved.as_uri()}?mode=ro&immutable=1",
                uri=True,
                timeout=3.0,
                check_same_thread=False,
            )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON;")
        conn.execute("PRAGMA busy_timeout = 3000;")
        return conn

    @staticmethod
    def _get_table_columns(conn: sqlite3.Connection, table_name: str) -> Set[str]:
        if table_name not in _ALLOWED_TABLES:
            return set()
        rows = conn.execute(f"PRAGMA table_info({table_name});").fetchall()
        return {str(r["name"]) for r in rows}

    @staticmethod
    def _sel(cols: Set[str], col: str, alias: Optional[str] = None, default_sql: str = "NULL", prefix: str = "") -> str:
        out_alias = alias or col
        if col in cols:
            src = f"{prefix}{col}" if prefix else col
            return f"{src} AS {out_alias}"
        return f"{default_sql} AS {out_alias}"

    def read_heartbeat(self, now_epoch: Optional[float] = None) -> Tuple[bool, Optional[int], Optional[str]]:
        hb = self.heartbeat_path
        if not hb.exists():
            return False, None, None
        ref_now = now_epoch if now_epoch is not None else time.time()
        try:
            stat_mtime = hb.stat().st_mtime
            hb_ts = stat_mtime
            try:
                content = hb.read_text(encoding="utf-8").strip()
                if content.isdigit():
                    hb_ts = max(stat_mtime, float(int(content)))
            except Exception:
                pass
            age_sec = max(0, int(ref_now - hb_ts))
            ts_iso = _format_utc(datetime.fromtimestamp(hb_ts, tz=timezone.utc))
            return age_sec < 180, age_sec, ts_iso
        except Exception:
            return False, None, None

    def read_health(self) -> HealthResponse:
        engine_alive, hb_age, hb_iso = self.read_heartbeat()
        db_ok = False
        try:
            conn = self.open_readonly_connection()
            try:
                conn.execute("SELECT 1;").fetchone()
                db_ok = True
            finally:
                conn.close()
        except Exception:
            db_ok = False

        status_str = "OK" if (db_ok and engine_alive) else ("DEGRADED" if db_ok else "WAITING_FOR_DB")
        return HealthResponse(
            status=status_str,
            schema_version="1.0",
            db_connected=db_ok,
            read_only_enforced=True,
            engine_alive=engine_alive,
            heartbeat_age_sec=hb_age,
            heartbeat_ts_utc=hb_iso,
            auth_required=bool(self._config.access_token),
        )

    def read_recent_events(self, limit: int = 60) -> List[TelemetryEventItem]:
        ep = self.events_path
        if not ep.exists():
            return []
        try:
            with ep.open("r", encoding="utf-8", errors="replace") as fh:
                lines = [ln.strip() for ln in fh if ln.strip()]
        except Exception as exc:
            logger.debug("[DEBUG] Failed reading telemetry JSONL: %s", exc)
            return []

        items: List[TelemetryEventItem] = []
        for raw in lines[-max(1, int(limit)) :]:
            try:
                obj = json.loads(raw)
                if not isinstance(obj, dict) or not obj.get("event_id"):
                    continue
                items.append(
                    TelemetryEventItem(
                        schema_version=str(obj.get("schema_version") or "1.0"),
                        event_id=str(obj["event_id"]),
                        ts_utc=str(obj.get("ts_utc") or ""),
                        venue=str(obj.get("venue") or "UNKNOWN"),
                        symbol=str(obj.get("symbol") or "UNKNOWN"),
                        strategy=str(obj.get("strategy") or "UNKNOWN"),
                        stage=str(obj.get("stage") or "UNKNOWN"),
                        outcome=str(obj.get("outcome") or "DROP"),
                        direction=str(obj.get("direction") or "NONE"),
                        reason=str(obj.get("reason") or "")[:140],
                        metrics=obj.get("metrics") if isinstance(obj.get("metrics"), dict) else {},
                    )
                )
            except Exception:
                continue
        return items

    def read_new_events_since(
        self,
        seen_ids: Set[str],
        last_offset: int,
        last_inode: Optional[int],
    ) -> Tuple[List[TelemetryEventItem], int, Optional[int]]:
        """
        Incrementally tails `telemetry_events.jsonl` while cleanly surviving atomic
        ring-buffer compaction (inode replacement or file truncation).
        """
        ep = self.events_path
        if not ep.exists():
            return [], 0, None
        try:
            st = ep.stat()
            inode = getattr(st, "st_ino", None)
            size = st.st_size
            reset = (last_inode is not None and inode != last_inode) or (size < last_offset)
            start_pos = 0 if reset else last_offset

            with ep.open("rb") as fh:
                fh.seek(start_pos)
                chunk = fh.read()
                new_offset = fh.tell()

            if not chunk:
                return [], new_offset, inode

            text = chunk.decode("utf-8", errors="replace")
            # If the last line is incomplete (no trailing newline), roll back offset to line start
            if not text.endswith("\n"):
                last_nl = chunk.rfind(b"\n")
                if last_nl == -1:
                    return [], start_pos, inode
                chunk = chunk[: last_nl + 1]
                new_offset = start_pos + len(chunk)
                text = chunk.decode("utf-8", errors="replace")

            new_events: List[TelemetryEventItem] = []
            for raw in text.splitlines():
                line = raw.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                    if not isinstance(obj, dict):
                        continue
                    eid = str(obj.get("event_id") or "")
                    if not eid or eid in seen_ids:
                        continue
                    seen_ids.add(eid)
                    new_events.append(
                        TelemetryEventItem(
                            schema_version=str(obj.get("schema_version") or "1.0"),
                            event_id=eid,
                            ts_utc=str(obj.get("ts_utc") or ""),
                            venue=str(obj.get("venue") or "UNKNOWN"),
                            symbol=str(obj.get("symbol") or "UNKNOWN"),
                            strategy=str(obj.get("strategy") or "UNKNOWN"),
                            stage=str(obj.get("stage") or "UNKNOWN"),
                            outcome=str(obj.get("outcome") or "DROP"),
                            direction=str(obj.get("direction") or "NONE"),
                            reason=str(obj.get("reason") or "")[:140],
                            metrics=obj.get("metrics") if isinstance(obj.get("metrics"), dict) else {},
                        )
                    )
                except Exception:
                    continue
            return new_events, new_offset, inode
        except Exception as exc:
            logger.debug("[DEBUG] Telemetry tail read skipped: %s", exc)
            return [], last_offset, last_inode

    def get_open_position_symbols(self) -> List[str]:
        """
        Reads distinct Hyperliquid symbols currently in OPEN status from read-only SQLite.
        Used by the on-demand WebSocket market relay to track active positions dynamically.
        """
        try:
            conn = self.open_readonly_connection()
        except Exception:
            return []
        try:
            trade_cols = self._get_table_columns(conn, "trades")
            if "symbol_or_market_id" not in trade_cols or "status" not in trade_cols:
                return []
            if "venue" in trade_cols:
                rows = conn.execute(
                    "SELECT DISTINCT symbol_or_market_id FROM trades "
                    "WHERE status = 'OPEN' AND venue = 'HYPERLIQUID' "
                    "ORDER BY symbol_or_market_id ASC"
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT DISTINCT symbol_or_market_id FROM trades "
                    "WHERE status = 'OPEN' ORDER BY symbol_or_market_id ASC"
                ).fetchall()
            return [str(r["symbol_or_market_id"]) for r in rows if r["symbol_or_market_id"]]
        except Exception as exc:
            logger.debug("[DEBUG] get_open_position_symbols skipped: %s", exc)
            return []
        finally:
            conn.close()

    def compute_state_fingerprint(self) -> str:
        _, hb_age, _ = self.read_heartbeat()
        hb_bucket = (hb_age // 15) if hb_age is not None else -1
        recent = self.read_recent_events(limit=1)
        last_evt = recent[-1].event_id if recent else ""
        try:
            conn = self.open_readonly_connection()
            try:
                ledger_cols = self._get_table_columns(conn, "account_ledger")
                trade_cols = self._get_table_columns(conn, "trades")
                verif_cols = self._get_table_columns(conn, "ai_verifications")
                eq = ""
                if "equity_usd" in ledger_cols:
                    row = conn.execute("SELECT equity_usd, updated_at_utc FROM account_ledger WHERE id = 1").fetchone()
                    if row:
                        eq = f"{row['equity_usd']}:{row['updated_at_utc']}"
                t_cnt = 0
                if "order_id" in trade_cols:
                    row = conn.execute("SELECT COUNT(*) AS c FROM trades").fetchone()
                    t_cnt = int(row["c"]) if row else 0
                v_cnt = 0
                if "anomaly_id" in verif_cols:
                    row = conn.execute("SELECT COUNT(*) AS c FROM ai_verifications").fetchone()
                    v_cnt = int(row["c"]) if row else 0
                rc_cnt = 0
                radar_call_cols = self._get_table_columns(conn, "ai_radar_calls")
                if "called_at_utc" in radar_call_cols:
                    row = conn.execute("SELECT COUNT(*) AS c FROM ai_radar_calls").fetchone()
                    rc_cnt = int(row["c"]) if row else 0
                return f"{eq}|{t_cnt}|{v_cnt}|{rc_cnt}|{last_evt}|{hb_bucket}"
            finally:
                conn.close()
        except Exception:
            return f"nodb|{last_evt}|{hb_bucket}"

    def read_latest_btc_regime(
        self,
        events: Optional[Sequence[TelemetryEventItem]] = None,
    ) -> BtcRegimeOverview:
        source = events if events is not None else self.read_recent_events(limit=200)
        for ev in reversed(source):
            if ev.stage == "REGIME_STATUS":
                m = ev.metrics or {}
                raw_state = str(m.get("state") or ev.outcome or "NEUTRAL").upper()
                if raw_state not in ("SEVERE_BEAR", "NEUTRAL", "SEVERE_BULL"):
                    raw_state = "NEUTRAL"
                return BtcRegimeOverview(
                    state=raw_state,
                    btc_6h_chg_pct=_safe_opt_float(m.get("btc_6h_chg_pct")),
                    btc_24h_chg_pct=_safe_opt_float(m.get("btc_24h_chg_pct")),
                )
        return BtcRegimeOverview(state="NEUTRAL")

    def get_position_for_chart(self, order_id: str) -> Optional[Dict[str, Any]]:
        try:
            conn = self.open_readonly_connection()
        except Exception:
            return None
        try:
            trade_cols = self._get_table_columns(conn, "trades")
            if "order_id" not in trade_cols:
                return None
            t_select = ", ".join(
                [
                    self._sel(trade_cols, "order_id"),
                    self._sel(trade_cols, "venue", default_sql="'HYPERLIQUID'"),
                    self._sel(trade_cols, "symbol_or_market_id", default_sql="'UNKNOWN'"),
                    self._sel(trade_cols, "direction", default_sql="'LONG'"),
                    self._sel(trade_cols, "strategy_type", default_sql="'MOMENTUM_BREAKOUT'"),
                    self._sel(trade_cols, "entry_price", default_sql="0.0"),
                    self._sel(trade_cols, "stop_loss_price", default_sql="0.0"),
                    self._sel(trade_cols, "initial_stop_loss_price"),
                    self._sel(trade_cols, "take_profit_price", default_sql="0.0"),
                    self._sel(trade_cols, "initial_atr_14"),
                    self._sel(trade_cols, "trailing_be_activated", default_sql="0"),
                    self._sel(trade_cols, "ratchet_stage", default_sql="0"),
                    self._sel(trade_cols, "position_size_usd", default_sql="0.0"),
                    self._sel(trade_cols, "partial_tp_taken", default_sql="0"),
                    self._sel(trade_cols, "realized_partial_pnl_usd", default_sql="0.0"),
                    self._sel(trade_cols, "runner_peak_price"),
                    self._sel(trade_cols, "entry_atr_15m"),
                    self._sel(trade_cols, "execution_order_type", default_sql="'TAKER_FALLBACK'"),
                    self._sel(trade_cols, "opened_at_utc", default_sql="''"),
                ]
            )
            row = conn.execute(
                f"SELECT {t_select} FROM trades WHERE order_id = ?",
                (order_id,),
            ).fetchone()
            if row is None:
                return None
            ratchet_stage = _safe_int(row["ratchet_stage"], 0)
            if ratchet_stage == 0 and bool(_safe_int(row["trailing_be_activated"], 0)):
                ratchet_stage = 1
            partial_taken = bool(_safe_int(row["partial_tp_taken"], 0))
            size_usd = _safe_float(row["position_size_usd"], 0.0)
            return {
                "order_id": str(row["order_id"]),
                "venue": str(row["venue"] or "HYPERLIQUID"),
                "symbol": str(row["symbol_or_market_id"] or "UNKNOWN"),
                "direction": str(row["direction"] or "LONG"),
                "strategy": str(row["strategy_type"] or "MOMENTUM_BREAKOUT"),
                "entry_price": _safe_float(row["entry_price"]),
                "stop_loss_price": _safe_float(row["stop_loss_price"]),
                "initial_stop_loss_price": _safe_opt_float(row["initial_stop_loss_price"]),
                "take_profit_price": _safe_float(row["take_profit_price"]),
                "initial_atr_14": _safe_opt_float(row["entry_atr_15m"]) or _safe_opt_float(row["initial_atr_14"]),
                "ratchet_stage": ratchet_stage,
                "partial_tp_taken": partial_taken,
                "partial_tp_eligible": partial_taken or size_usd >= 24.0,
                "realized_partial_pnl_usd": _safe_float(row["realized_partial_pnl_usd"], 0.0),
                "runner_peak_price": _safe_opt_float(row["runner_peak_price"]),
                "execution_order_type": str(row["execution_order_type"] or "TAKER_FALLBACK"),
                "opened_at_utc": str(row["opened_at_utc"] or ""),
            }
        except Exception as exc:
            logger.debug("[DEBUG] get_position_for_chart failed for %s: %s", order_id, exc)
            return None
        finally:
            conn.close()

    def read_pm_price_points(
        self,
        market_id: str,
        direction: str = "BUY_YES",
        limit: int = 60,
    ) -> List[CandlePoint]:
        try:
            conn = self.open_readonly_connection()
        except Exception:
            return []
        try:
            snap_cols = self._get_table_columns(conn, "pm_market_snapshots")
            if not {"market_id", "timestamp_epoch_ms", "yes_midpoint"}.issubset(snap_cols):
                return []
            rows = conn.execute(
                "SELECT timestamp_epoch_ms, yes_midpoint FROM pm_market_snapshots "
                "WHERE market_id = ? ORDER BY timestamp_epoch_ms DESC LIMIT ?",
                (market_id, max(10, min(120, int(limit)))),
            ).fetchall()
            pts: List[CandlePoint] = []
            for r in reversed(rows):
                t_ms = _safe_int(r["timestamp_epoch_ms"], 0)
                yes_px = _safe_float(r["yes_midpoint"], 0.0)
                if t_ms <= 0 or not (0.0 < yes_px < 1.0):
                    continue
                px = round(1.0 - yes_px, 4) if direction.upper() == "BUY_NO" else round(yes_px, 4)
                pts.append(CandlePoint(t=t_ms, o=px, h=px, l=px, c=px, v=0.0))
            return pts
        except Exception:
            return []
        finally:
            conn.close()

    def build_overview(self, now_utc: Optional[datetime] = None) -> OverviewResponse:
        snap = self.build_snapshot(now_utc=now_utc)
        s = snap.summary
        return OverviewResponse(
            schema_version=snap.schema_version,
            generated_at_utc=snap.generated_at_utc,
            db_connected=snap.db_connected,
            circuit_breaker=CircuitBreakerOverview(
                active=s.circuit_breaker_active,
                reason=s.circuit_breaker_reason or None,
                resume_at_utc=s.circuit_breaker_until_utc,
            ),
            btc_regime=s.btc_regime,
            ai_radar=s.ai_radar,
            risk_regime_mode=s.risk_regime_mode,
            risk_regime_base_pct=s.risk_regime_base_pct,
            portfolio_open_risk_usd=s.portfolio_open_risk_usd,
            portfolio_max_risk_usd=s.portfolio_max_risk_usd,
            closed_be_count=s.closed_be_count,
            closed_tp_trail_count=s.closed_tp_trail_count,
            closed_tp_runner_count=s.closed_tp_runner_count,
            active_runners_count=s.active_runners_count,
            wins=s.wins,
            losses=s.losses,
            total_closed_trades=s.total_closed_trades,
            win_rate_pct=s.win_rate_pct,
            equity_usd=s.equity_usd,
            peak_equity_usd=s.peak_equity_usd,
            ai_calls_24h_used=s.ai_calls_24h_used,
            ai_calls_used_24h=s.ai_calls_24h_used,
            ai_calls_24h_cap=s.ai_calls_24h_cap,
        )

    def build_snapshot(self, now_utc: Optional[datetime] = None) -> SnapshotResponse:
        ref_now = now_utc or datetime.now(timezone.utc)
        if ref_now.tzinfo is None:
            ref_now = ref_now.replace(tzinfo=timezone.utc)
        else:
            ref_now = ref_now.astimezone(timezone.utc)

        engine_alive, hb_age, _ = self.read_heartbeat(now_epoch=ref_now.timestamp())
        all_tail_events = self.read_recent_events(limit=200)
        recent_events = all_tail_events[-60:]
        btc_regime = self.read_latest_btc_regime(all_tail_events)

        try:
            conn = self.open_readonly_connection()
        except Exception:
            start_eq = self._config.default_initial_equity_usd
            return SnapshotResponse(
                schema_version="1.0",
                generated_at_utc=_format_utc(ref_now),
                db_connected=False,
                summary=SummaryMetrics(
                    equity_usd=start_eq,
                    starting_equity_usd=start_eq,
                    available_margin_usd=start_eq,
                    locked_margin_usd=0.0,
                    cumulative_net_pnl_usd=0.0,
                    cumulative_net_pnl_pct=0.0,
                    rolling_24h_pnl_usd=0.0,
                    total_fees_paid_usd=0.0,
                    open_positions_count=0,
                    max_concurrent_positions=self._config.max_concurrent_positions,
                    total_closed_trades=0,
                    wins=0,
                    losses=0,
                    closed_be_count=0,
                    closed_tp_trail_count=0,
                    win_rate_pct=0.0,
                    profit_factor=None,
                    mean_brier_score=None,
                    ai_calls_24h_used=0,
                    ai_calls_24h_cap=self._config.max_daily_ai_calls,
                    portfolio_open_risk_usd=0.0,
                    portfolio_max_risk_usd=round(
                        start_eq * self._config.max_portfolio_open_risk_pct, 2
                    ),
                    btc_regime=btc_regime,
                    circuit_breaker_active=False,
                    execution_mode=self._config.default_execution_mode,
                    engine_alive=engine_alive,
                    heartbeat_age_sec=hb_age,
                ),
                equity_curve=[],
                top_winners=[],
                top_losers=[],
                all_symbols=[],
                strategy_breakdown=[],
                funnel_24h=Funnel24hMetrics(),
                open_positions=[],
                recent_transactions=[],
                recent_decisions=[],
                recent_events=recent_events,
            )

        try:
            ledger_cols = self._get_table_columns(conn, "account_ledger")
            risk_cols = self._get_table_columns(conn, "risk_state")
            trade_cols = self._get_table_columns(conn, "trades")
            anom_cols = self._get_table_columns(conn, "anomalies")
            verif_cols = self._get_table_columns(conn, "ai_verifications")
            brier_cols = self._get_table_columns(conn, "brier_tracking")
            funnel_cols = self._get_table_columns(conn, "funnel_metrics")
            hazard_cols = self._get_table_columns(conn, "hazard_blacklist")
            radar_cols = self._get_table_columns(conn, "macro_radar_state")
            radar_call_cols = self._get_table_columns(conn, "ai_radar_calls")

            # 1. Account Ledger
            equity_usd = self._config.default_initial_equity_usd
            peak_equity_usd = equity_usd
            avail_margin = equity_usd
            locked_margin = 0.0
            cum_pnl_ledger: Optional[float] = None
            total_fees = 0.0
            ledger_updated: Optional[str] = None

            if ledger_cols:
                l_row = conn.execute(
                    f"SELECT {self._sel(ledger_cols, 'equity_usd')}, "
                    f"{self._sel(ledger_cols, 'available_margin_usd')}, "
                    f"{self._sel(ledger_cols, 'locked_margin_usd', default_sql='0.0')}, "
                    f"{self._sel(ledger_cols, 'realized_pnl_cumulative_usd', default_sql='0.0')}, "
                    f"{self._sel(ledger_cols, 'total_fees_paid_usd', default_sql='0.0')}, "
                    f"{self._sel(ledger_cols, 'peak_equity_usd')}, "
                    f"{self._sel(ledger_cols, 'updated_at_utc')} "
                    "FROM account_ledger WHERE id = 1"
                ).fetchone()
                if l_row is not None:
                    equity_usd = _safe_float(l_row["equity_usd"], equity_usd)
                    peak_opt = _safe_opt_float(l_row["peak_equity_usd"])
                    peak_equity_usd = max(equity_usd, peak_opt if peak_opt is not None else equity_usd)
                    avail_margin = _safe_float(l_row["available_margin_usd"], equity_usd)
                    locked_margin = _safe_float(l_row["locked_margin_usd"], 0.0)
                    cum_pnl_ledger = _safe_float(l_row["realized_pnl_cumulative_usd"], 0.0)
                    total_fees = _safe_float(l_row["total_fees_paid_usd"], 0.0)
                    ledger_updated = str(l_row["updated_at_utc"]) if l_row["updated_at_utc"] else None

            # 1b. Async AI Radar State & Active Hazard Blacklist (v3.0, schema-resilient)
            radar_bias = "NEUTRAL"
            radar_vol_alert = False
            radar_conf = 0.5
            radar_summary = ""
            radar_updated: Optional[str] = None
            blacklisted_symbols: List[str] = []
            if radar_cols and "macro_bias" in radar_cols:
                try:
                    m_select = ", ".join(
                        [
                            self._sel(radar_cols, "macro_bias", default_sql="'NEUTRAL'"),
                            self._sel(radar_cols, "volatility_alert", default_sql="0"),
                            self._sel(radar_cols, "confidence_0_to_1", default_sql="0.5"),
                            self._sel(radar_cols, "summary", default_sql="''"),
                            self._sel(radar_cols, "updated_at_utc"),
                        ]
                    )
                    m_row = conn.execute(
                        f"SELECT {m_select} FROM macro_radar_state WHERE id = 1"
                    ).fetchone()
                    if m_row is not None:
                        radar_bias = str(m_row["macro_bias"] or "NEUTRAL").upper()
                        radar_vol_alert = bool(_safe_int(m_row["volatility_alert"], 0))
                        radar_conf = _safe_float(m_row["confidence_0_to_1"], 0.5)
                        radar_summary = str(m_row["summary"] or "")[:240]
                        radar_updated = str(m_row["updated_at_utc"]) if m_row["updated_at_utc"] else None
                except Exception:
                    pass
            if hazard_cols and {"symbol", "expires_at_utc"}.issubset(hazard_cols):
                try:
                    now_iso_cmp = ref_now.strftime("%Y-%m-%dT%H:%M:%S.%f+00:00")
                    h_rows = conn.execute(
                        "SELECT symbol, expires_at_utc FROM hazard_blacklist ORDER BY symbol ASC"
                    ).fetchall()
                    for hr in h_rows:
                        exp_dt = _parse_iso_dt(hr["expires_at_utc"])
                        if exp_dt is not None and exp_dt > ref_now:
                            sym_s = str(hr["symbol"] or "").strip().upper()
                            if sym_s:
                                blacklisted_symbols.append(sym_s)
                        elif str(hr["expires_at_utc"] or "") > now_iso_cmp:
                            sym_s = str(hr["symbol"] or "").strip().upper()
                            if sym_s:
                                blacklisted_symbols.append(sym_s)
                except Exception:
                    pass
            ai_radar_overview = AiRadarOverview(
                macro_bias=radar_bias,
                volatility_alert=radar_vol_alert,
                confidence_0_to_1=round(radar_conf, 3),
                blacklist_count=len(blacklisted_symbols),
                blacklisted_symbols=blacklisted_symbols,
                summary=radar_summary,
                updated_at_utc=radar_updated,
            )

            # 2. Risk State / Circuit Breaker
            cb_active = False
            cb_reason = ""
            cb_until: Optional[str] = None
            if risk_cols:
                r_select = ", ".join(
                    [
                        self._sel(risk_cols, "circuit_breaker_until_utc"),
                        self._sel(risk_cols, "circuit_breaker_reason", default_sql="''"),
                    ]
                )
                r_row = conn.execute(
                    f"SELECT {r_select} FROM risk_state WHERE id = 1"
                ).fetchone()
                if r_row is not None:
                    raw_until = r_row["circuit_breaker_until_utc"]
                    dt_until = _parse_iso_dt(raw_until)
                    if dt_until is not None and dt_until > ref_now:
                        cb_active = True
                        cb_until = _format_utc(dt_until)
                        cb_reason = str(r_row["circuit_breaker_reason"] or "")

            # 3. All Trades (schema-resilient join with ai_verifications for conviction tier)
            all_trade_rows: List[sqlite3.Row] = []
            if trade_cols:
                join_verif = "LEFT JOIN ai_verifications av ON t.anomaly_id = av.anomaly_id" if verif_cols else ""
                tier_expr = (
                    self._sel(verif_cols, "conviction_tier", default_sql="'NONE'", prefix="av.")
                    if verif_cols
                    else "'NONE' AS conviction_tier"
                )
                mult_expr = (
                    self._sel(verif_cols, "risk_multiplier", default_sql="'1.0'", prefix="av.")
                    if verif_cols
                    else "'1.0' AS risk_multiplier"
                )
                t_select = ", ".join(
                    [
                        self._sel(trade_cols, "order_id", prefix="t."),
                        self._sel(trade_cols, "anomaly_id", prefix="t."),
                        self._sel(trade_cols, "venue", default_sql="'HYPERLIQUID'", prefix="t."),
                        self._sel(trade_cols, "symbol_or_market_id", default_sql="'UNKNOWN'", prefix="t."),
                        self._sel(trade_cols, "execution_mode", default_sql="'PAPER'", prefix="t."),
                        self._sel(trade_cols, "direction", default_sql="'LONG'", prefix="t."),
                        self._sel(trade_cols, "status", default_sql="'OPEN'", prefix="t."),
                        self._sel(trade_cols, "entry_price", default_sql="0.0", prefix="t."),
                        self._sel(trade_cols, "exit_price", prefix="t."),
                        self._sel(trade_cols, "stop_loss_price", default_sql="0.0", prefix="t."),
                        self._sel(trade_cols, "initial_stop_loss_price", prefix="t."),
                        self._sel(trade_cols, "take_profit_price", default_sql="0.0", prefix="t."),
                        self._sel(trade_cols, "position_size_usd", default_sql="0.0", prefix="t."),
                        self._sel(trade_cols, "position_size_units", default_sql="0.0", prefix="t."),
                        self._sel(trade_cols, "realized_pnl_usd", default_sql="0.0", prefix="t."),
                        self._sel(trade_cols, "fees_paid_usd", default_sql="0.0", prefix="t."),
                        self._sel(trade_cols, "slippage_est_usd", default_sql="0.0", prefix="t."),
                        self._sel(trade_cols, "max_favorable_excursion_pct", default_sql="0.0", prefix="t."),
                        self._sel(trade_cols, "max_adverse_excursion_pct", default_sql="0.0", prefix="t."),
                        self._sel(trade_cols, "close_reason", prefix="t."),
                        self._sel(trade_cols, "opened_at_utc", default_sql="''", prefix="t."),
                        self._sel(trade_cols, "closed_at_utc", prefix="t."),
                        self._sel(trade_cols, "trailing_be_activated", default_sql="0", prefix="t."),
                        self._sel(trade_cols, "ratchet_stage", default_sql="0", prefix="t."),
                        self._sel(trade_cols, "margin_locked_usd", default_sql="0.0", prefix="t."),
                        self._sel(trade_cols, "strategy_type", default_sql="'MOMENTUM_BREAKOUT'", prefix="t."),
                        self._sel(trade_cols, "partial_tp_taken", default_sql="0", prefix="t."),
                        self._sel(trade_cols, "realized_partial_pnl_usd", default_sql="0.0", prefix="t."),
                        self._sel(trade_cols, "runner_peak_price", prefix="t."),
                        self._sel(trade_cols, "execution_order_type", default_sql="'TAKER_FALLBACK'", prefix="t."),
                        self._sel(trade_cols, "risk_regime_mode", default_sql="'BASE'", prefix="t."),
                        tier_expr,
                        mult_expr,
                    ]
                )
                all_trade_rows = conn.execute(
                    f"SELECT {t_select} FROM trades t {join_verif} "
                    "ORDER BY COALESCE(t.closed_at_utc, t.opened_at_utc) ASC"
                ).fetchall()

            open_positions: List[OpenPositionItem] = []
            closed_rows: List[sqlite3.Row] = []
            execution_mode = self._config.default_execution_mode
            since_24h_dt = ref_now - timedelta(hours=24)
            rolling_24h_pnl = 0.0
            open_count_by_strat: Dict[Tuple[str, str], int] = defaultdict(int)

            for row in all_trade_rows:
                st_val = str(row["status"] or "")
                mode_val = str(row["execution_mode"] or "").upper()
                if mode_val:
                    execution_mode = mode_val
                strat_val = str(row["strategy_type"] or "MOMENTUM_BREAKOUT")
                venue_val = str(row["venue"] or "HYPERLIQUID")

                if st_val == "OPEN":
                    open_count_by_strat[(strat_val, venue_val)] += 1
                    size_usd = _safe_float(row["position_size_usd"])
                    margin_usd = _safe_float(row["margin_locked_usd"])
                    if margin_usd <= 0.0 and size_usd > 0.0:
                        margin_usd = size_usd / 2.0 if venue_val == "HYPERLIQUID" else size_usd
                    leverage = round(size_usd / margin_usd, 2) if margin_usd > 0.0 else 1.0
                    trailing_flag = bool(_safe_int(row["trailing_be_activated"]))
                    r_stage = _safe_int(row["ratchet_stage"], 0)
                    if r_stage == 0 and trailing_flag:
                        r_stage = 1
                    partial_taken = bool(_safe_int(row["partial_tp_taken"], 0))
                    open_positions.append(
                        OpenPositionItem(
                            order_id=str(row["order_id"]),
                            anomaly_id=str(row["anomaly_id"]),
                            venue=venue_val,
                            symbol=str(row["symbol_or_market_id"]),
                            direction=str(row["direction"]),
                            strategy=strat_val,
                            execution_mode=mode_val or execution_mode,
                            entry_price=_safe_float(row["entry_price"]),
                            stop_loss_price=_safe_float(row["stop_loss_price"]),
                            initial_stop_loss_price=_safe_opt_float(row["initial_stop_loss_price"]),
                            take_profit_price=_safe_float(row["take_profit_price"]),
                            position_size_usd=round(size_usd, 2),
                            position_size_units=_safe_float(row["position_size_units"]),
                            margin_locked_usd=round(margin_usd, 2),
                            leverage=leverage,
                            mfe_pct=round(_safe_float(row["max_favorable_excursion_pct"]), 2),
                            mae_pct=round(_safe_float(row["max_adverse_excursion_pct"]), 2),
                            trailing_be_activated=trailing_flag,
                            ratchet_stage=r_stage,
                            partial_tp_taken=partial_taken,
                            partial_tp_eligible=partial_taken or (venue_val == "HYPERLIQUID" and size_usd >= 24.0),
                            realized_partial_pnl_usd=round(_safe_float(row["realized_partial_pnl_usd"]), 4),
                            runner_peak_price=_safe_opt_float(row["runner_peak_price"]),
                            execution_order_type=str(row["execution_order_type"] or "TAKER_FALLBACK"),
                            risk_regime_mode=str(row["risk_regime_mode"] or "BASE"),
                            conviction_tier=str(row["conviction_tier"] or "TIER_2_FULL"),
                            risk_multiplier=_safe_float(row["risk_multiplier"], 1.0),
                            opened_at_utc=str(row["opened_at_utc"] or ""),
                        )
                    )
                elif st_val in _CLOSED_STATUSES:
                    closed_rows.append(row)
                    closed_dt = _parse_iso_dt(row["closed_at_utc"])
                    if closed_dt is not None and closed_dt >= since_24h_dt:
                        rolling_24h_pnl += _safe_float(row["realized_pnl_usd"])

            open_positions.sort(key=lambda x: x.opened_at_utc, reverse=True)

            # 4. Performance Metrics, Equity Curve, Leaderboards & Strategy Breakdown
            wins = 0
            losses = 0
            closed_be_count = 0
            closed_tp_trail_count = 0
            closed_tp_runner_count = 0
            gross_profit = 0.0
            gross_loss = 0.0
            sum_closed_pnl = 0.0

            sym_stats: Dict[Tuple[str, str], Dict[str, Any]] = {}
            strat_stats: Dict[Tuple[str, str], Dict[str, Any]] = {}

            for row in closed_rows:
                row_status = str(row["status"] or "")
                pnl = _safe_float(row["realized_pnl_usd"])
                sum_closed_pnl += pnl
                if row_status == "CLOSED_BE":
                    closed_be_count += 1
                    if pnl > 0.0:
                        gross_profit += pnl
                    elif pnl < 0.0:
                        gross_loss += abs(pnl)
                elif row_status == "CLOSED_TP_RUNNER":
                    closed_tp_runner_count += 1
                    wins += 1
                    if pnl > 0.0:
                        gross_profit += pnl
                elif row_status == "CLOSED_TP_TRAIL":
                    closed_tp_trail_count += 1
                    wins += 1
                    if pnl > 0.0:
                        gross_profit += pnl
                elif pnl > 0.0:
                    wins += 1
                    gross_profit += pnl
                elif pnl < 0.0:
                    losses += 1
                    gross_loss += abs(pnl)

                sym = str(row["symbol_or_market_id"])
                venue = str(row["venue"])
                strat = str(row["strategy_type"] or "MOMENTUM_BREAKOUT")
                mfe = _safe_float(row["max_favorable_excursion_pct"])
                mae = _safe_float(row["max_adverse_excursion_pct"])

                entry_px = _safe_float(row["entry_price"])
                sl_px = _safe_float(row["stop_loss_price"])
                units = _safe_float(row["position_size_units"])
                r_dist_usd = abs(entry_px - sl_px) * units
                r_mult = (pnl / r_dist_usd) if r_dist_usd > 1e-9 else None

                sk = (sym, venue)
                if sk not in sym_stats:
                    sym_stats[sk] = {
                        "count": 0,
                        "wins": 0,
                        "pnl": 0.0,
                        "mfe_sum": 0.0,
                        "mae_sum": 0.0,
                        "r_vals": [],
                    }
                sb = sym_stats[sk]
                sb["count"] += 1
                if pnl > 0.0:
                    sb["wins"] += 1
                sb["pnl"] += pnl
                sb["mfe_sum"] += mfe
                sb["mae_sum"] += mae
                if r_mult is not None and math.isfinite(r_mult):
                    sb["r_vals"].append(r_mult)

                stk = (strat, venue)
                if stk not in strat_stats:
                    strat_stats[stk] = {
                        "count": 0,
                        "wins": 0,
                        "gp": 0.0,
                        "gl": 0.0,
                        "pnl": 0.0,
                    }
                stb = strat_stats[stk]
                stb["count"] += 1
                if pnl > 0.0:
                    stb["wins"] += 1
                    stb["gp"] += pnl
                elif pnl < 0.0:
                    stb["gl"] += abs(pnl)
                stb["pnl"] += pnl

            total_closed = len(closed_rows)
            decisive_trades = wins + losses
            win_rate_pct = (
                round((wins / decisive_trades) * 100.0, 2)
                if decisive_trades > 0
                else 0.0
            )
            if gross_loss > 0.0:
                profit_factor: Optional[float] = round(gross_profit / gross_loss, 2)
            elif gross_profit > 0.0:
                profit_factor = 99.99
            else:
                profit_factor = None

            # Open portfolio dollar risk (matches Gate 3 4.5% risk budget; ratcheted BE trades = $0 risk)
            portfolio_open_risk_usd = 0.0
            for pos in open_positions:
                if pos.venue == "HYPERLIQUID":
                    is_long = pos.direction == "LONG"
                    if pos.ratchet_stage >= 1 or pos.trailing_be_activated:
                        if (is_long and pos.stop_loss_price >= pos.entry_price) or (
                            not is_long and pos.stop_loss_price <= pos.entry_price
                        ):
                            continue
                    portfolio_open_risk_usd += (
                        abs(pos.entry_price - pos.stop_loss_price) * pos.position_size_units
                    )
                else:
                    if pos.stop_loss_price > 0.0 and pos.position_size_units > 0.0:
                        portfolio_open_risk_usd += (
                            abs(pos.entry_price - pos.stop_loss_price) * pos.position_size_units
                        )
                    else:
                        portfolio_open_risk_usd += pos.position_size_usd
            portfolio_open_risk_usd = round(portfolio_open_risk_usd, 2)
            cum_net_pnl = cum_pnl_ledger if cum_pnl_ledger is not None else sum_closed_pnl
            starting_equity = equity_usd - cum_net_pnl
            if starting_equity <= 0.0:
                starting_equity = self._config.default_initial_equity_usd
            cum_net_pnl_pct = round((cum_net_pnl / starting_equity) * 100.0, 2) if starting_equity > 0 else 0.0

            # Compute active House-Money Risk Regime Mode from equity, peak equity & trailing losses
            eff_peak_eq = max(peak_equity_usd, starting_equity, equity_usd)
            dd_from_peak = ((eff_peak_eq - equity_usd) / eff_peak_eq) if eff_peak_eq > 0.0 else 0.0
            recent_loss_streak = 0
            for c_row in reversed(closed_rows[-5:]):
                c_st = str(c_row["status"] or "")
                c_pnl = _safe_float(c_row["realized_pnl_usd"])
                if c_st == "CLOSED_BE":
                    break
                if c_pnl < -(0.002 * starting_equity):
                    recent_loss_streak += 1
                else:
                    break

            if (
                equity_usd < starting_equity * 0.95
                or dd_from_peak >= 0.06
                or recent_loss_streak >= 2
            ):
                risk_regime_mode = "DEFENSE"
                risk_regime_base_pct = 1.0
                regime_max_risk_pct = 0.040
            elif (
                equity_usd > starting_equity * 1.15
                and dd_from_peak < 0.03
                and recent_loss_streak == 0
            ):
                risk_regime_mode = "BEAST_2"
                risk_regime_base_pct = 2.5
                regime_max_risk_pct = 0.085
            elif (
                equity_usd > starting_equity * 1.05
                and dd_from_peak < 0.04
                and recent_loss_streak == 0
            ):
                risk_regime_mode = "BEAST_1"
                risk_regime_base_pct = 2.0
                regime_max_risk_pct = 0.075
            else:
                risk_regime_mode = "BASE"
                risk_regime_base_pct = 1.5
                regime_max_risk_pct = max(0.045, self._config.max_portfolio_open_risk_pct)

            portfolio_max_risk_usd = round(equity_usd * regime_max_risk_pct, 2)
            active_runners_count = sum(1 for p in open_positions if p.partial_tp_taken)

            # Equity curve (strictly increasing unix timestamps for lightweight-charts)
            equity_curve: List[EquityPoint] = []
            running_eq = starting_equity
            last_t = 0
            if closed_rows:
                first_dt = _parse_iso_dt(closed_rows[0]["opened_at_utc"]) or _parse_iso_dt(
                    closed_rows[0]["closed_at_utc"]
                ) or ref_now
                t0 = int(first_dt.timestamp()) - 60
                equity_curve.append(
                    EquityPoint(
                        time=t0,
                        ts_utc=_format_utc(datetime.fromtimestamp(t0, tz=timezone.utc)),
                        equity_usd=round(running_eq, 4),
                        pnl_usd=0.0,
                        symbol=None,
                    )
                )
                last_t = t0
                for row in closed_rows:
                    pnl = _safe_float(row["realized_pnl_usd"])
                    running_eq += pnl
                    cdt = _parse_iso_dt(row["closed_at_utc"]) or _parse_iso_dt(row["opened_at_utc"]) or ref_now
                    t_sec = int(cdt.timestamp())
                    if t_sec <= last_t:
                        t_sec = last_t + 1
                    last_t = t_sec
                    equity_curve.append(
                        EquityPoint(
                            time=t_sec,
                            ts_utc=_format_utc(datetime.fromtimestamp(t_sec, tz=timezone.utc)),
                            equity_usd=round(running_eq, 4),
                            pnl_usd=round(pnl, 4),
                            symbol=str(row["symbol_or_market_id"]),
                        )
                    )
            else:
                t0 = int((ref_now - timedelta(hours=1)).timestamp())
                equity_curve.append(
                    EquityPoint(
                        time=t0,
                        ts_utc=_format_utc(datetime.fromtimestamp(t0, tz=timezone.utc)),
                        equity_usd=round(starting_equity, 4),
                        pnl_usd=0.0,
                        symbol=None,
                    )
                )
                last_t = t0

            now_t = max(last_t + 1, int(ref_now.timestamp()))
            equity_curve.append(
                EquityPoint(
                    time=now_t,
                    ts_utc=_format_utc(ref_now),
                    equity_usd=round(equity_usd, 4),
                    pnl_usd=0.0,
                    symbol=None,
                )
            )

            # Leaderboards (Top 10 Winners, Top 10 Losers, All Symbols)
            all_symbol_entries: List[LeaderboardEntry] = []
            for (sym, venue), sb in sym_stats.items():
                cnt = sb["count"]
                avg_r = (
                    round(sum(sb["r_vals"]) / len(sb["r_vals"]), 3)
                    if sb["r_vals"]
                    else None
                )
                all_symbol_entries.append(
                    LeaderboardEntry(
                        symbol=sym,
                        venue=venue,
                        trade_count=cnt,
                        wins=sb["wins"],
                        win_rate_pct=round((sb["wins"] / cnt) * 100.0, 1) if cnt > 0 else 0.0,
                        total_pnl_usd=round(sb["pnl"], 4),
                        avg_r_multiple=avg_r,
                        avg_mfe_pct=round(sb["mfe_sum"] / cnt, 2) if cnt > 0 else 0.0,
                        avg_mae_pct=round(sb["mae_sum"] / cnt, 2) if cnt > 0 else 0.0,
                    )
                )

            all_symbol_entries.sort(key=lambda e: e.total_pnl_usd, reverse=True)
            top_winners = [e for e in all_symbol_entries if e.total_pnl_usd > 0.0][:10]
            top_losers = sorted(
                [e for e in all_symbol_entries if e.total_pnl_usd < 0.0],
                key=lambda e: e.total_pnl_usd,
            )[:10]

            # Strategy Breakdown (include strategies that only have open trades too)
            all_strat_keys = set(strat_stats.keys()) | set(open_count_by_strat.keys())
            strategy_breakdown: List[StrategyBreakdownEntry] = []
            for strat, venue in sorted(all_strat_keys):
                stb = strat_stats.get(
                    (strat, venue),
                    {"count": 0, "wins": 0, "gp": 0.0, "gl": 0.0, "pnl": 0.0},
                )
                cnt = stb["count"]
                s_pf: Optional[float]
                if stb["gl"] > 0.0:
                    s_pf = round(stb["gp"] / stb["gl"], 2)
                elif stb["gp"] > 0.0:
                    s_pf = 99.99
                else:
                    s_pf = None
                strategy_breakdown.append(
                    StrategyBreakdownEntry(
                        strategy=strat,
                        venue=venue,
                        trade_count=cnt,
                        open_count=open_count_by_strat.get((strat, venue), 0),
                        wins=stb["wins"],
                        win_rate_pct=round((stb["wins"] / cnt) * 100.0, 1) if cnt > 0 else 0.0,
                        profit_factor=s_pf,
                        total_pnl_usd=round(stb["pnl"], 4),
                    )
                )
            strategy_breakdown.sort(key=lambda s: s.total_pnl_usd, reverse=True)

            # 5. Mean Brier Score
            mean_brier: Optional[float] = None
            if brier_cols and "brier_score_component" in brier_cols:
                b_row = conn.execute(
                    "SELECT AVG(brier_score_component) AS avg_brier "
                    "FROM brier_tracking WHERE brier_score_component IS NOT NULL"
                ).fetchone()
                if b_row is not None and b_row["avg_brier"] is not None:
                    mean_brier = round(_safe_float(b_row["avg_brier"]), 4)

            # 6. Rolling 24h Paid AI Calls (Gate 2 verifications + Async AI Radar calls)
            since_24h_iso = since_24h_dt.isoformat()
            gate2_calls_24h = 0
            if verif_cols:
                if "is_paid_call" in verif_cols and "evaluated_at_utc" in verif_cols:
                    v_row = conn.execute(
                        "SELECT COUNT(*) AS c FROM ai_verifications "
                        "WHERE is_paid_call = 1 AND evaluated_at_utc >= ?",
                        (since_24h_iso,),
                    ).fetchone()
                    gate2_calls_24h = int(v_row["c"]) if v_row else 0
                elif "anomaly_id" in verif_cols and anom_cols and "timestamp_utc" in anom_cols:
                    v_row = conn.execute(
                        "SELECT COUNT(*) AS c FROM ai_verifications av "
                        "JOIN anomalies a ON av.anomaly_id = a.anomaly_id "
                        "WHERE a.timestamp_utc >= ?",
                        (since_24h_iso,),
                    ).fetchone()
                    gate2_calls_24h = int(v_row["c"]) if v_row else 0
            radar_calls_24h = 0
            if radar_call_cols and "called_at_utc" in radar_call_cols:
                rc_row = conn.execute(
                    "SELECT COUNT(*) AS c FROM ai_radar_calls WHERE called_at_utc >= ?",
                    (since_24h_iso,),
                ).fetchone()
                radar_calls_24h = int(rc_row["c"]) if rc_row else 0
            ai_calls_24h = gate2_calls_24h + radar_calls_24h

            # 7. Funnel 24h Conversion Counts
            funnel_24h = Funnel24hMetrics()
            if funnel_cols:
                today_str = ref_now.strftime("%Y-%m-%d")
                yest_str = (ref_now - timedelta(days=1)).strftime("%Y-%m-%d")
                f_row = conn.execute(
                    "SELECT "
                    "COALESCE(SUM(hl_scanned), 0) AS hl_scanned, "
                    "COALESCE(SUM(hl_passed_gate1), 0) AS hl_passed_gate1, "
                    "COALESCE(SUM(pm_scanned), 0) AS pm_scanned, "
                    "COALESCE(SUM(pm_passed_gate1), 0) AS pm_passed_gate1, "
                    "COALESCE(SUM(pre_gate2_shield_blocked), 0) AS pre_gate2_shield_blocked, "
                    "COALESCE(SUM(gate2_approved), 0) AS gate2_approved, "
                    "COALESCE(SUM(gate2_vetoed), 0) AS gate2_vetoed, "
                    "COALESCE(SUM(trades_opened), 0) AS trades_opened "
                    "FROM funnel_metrics WHERE metric_date_utc IN (?, ?)",
                    (today_str, yest_str),
                ).fetchone()
                if f_row is not None:
                    funnel_24h = Funnel24hMetrics(
                        hl_scanned=_safe_int(f_row["hl_scanned"]),
                        hl_passed_gate1=_safe_int(f_row["hl_passed_gate1"]),
                        pm_scanned=_safe_int(f_row["pm_scanned"]),
                        pm_passed_gate1=_safe_int(f_row["pm_passed_gate1"]),
                        pre_gate2_shield_blocked=_safe_int(f_row["pre_gate2_shield_blocked"]),
                        gate2_approved=_safe_int(f_row["gate2_approved"]),
                        gate2_vetoed=_safe_int(f_row["gate2_vetoed"]),
                        trades_opened=_safe_int(f_row["trades_opened"]),
                    )

            # 8. Recent 30 Transactions (open & closed, newest first)
            recent_transactions: List[TransactionItem] = []
            for row in reversed(all_trade_rows[-30:]):
                recent_transactions.append(
                    TransactionItem(
                        order_id=str(row["order_id"]),
                        anomaly_id=str(row["anomaly_id"]),
                        venue=str(row["venue"]),
                        symbol=str(row["symbol_or_market_id"]),
                        strategy=str(row["strategy_type"] or "MOMENTUM_BREAKOUT"),
                        direction=str(row["direction"]),
                        status=str(row["status"]),
                        execution_mode=str(row["execution_mode"] or execution_mode),
                        entry_price=_safe_float(row["entry_price"]),
                        exit_price=_safe_opt_float(row["exit_price"]),
                        stop_loss_price=_safe_float(row["stop_loss_price"]),
                        take_profit_price=_safe_float(row["take_profit_price"]),
                        position_size_usd=round(_safe_float(row["position_size_usd"]), 2),
                        position_size_units=_safe_float(row["position_size_units"]),
                        realized_pnl_usd=round(_safe_float(row["realized_pnl_usd"]), 4),
                        fees_paid_usd=round(_safe_float(row["fees_paid_usd"]), 4),
                        slippage_est_usd=round(_safe_float(row["slippage_est_usd"]), 4),
                        mfe_pct=round(_safe_float(row["max_favorable_excursion_pct"]), 2),
                        mae_pct=round(_safe_float(row["max_adverse_excursion_pct"]), 2),
                        close_reason=str(row["close_reason"]) if row["close_reason"] else None,
                        conviction_tier=str(row["conviction_tier"] or "NONE"),
                        execution_order_type=str(row["execution_order_type"] or "TAKER_FALLBACK"),
                        partial_tp_taken=bool(_safe_int(row["partial_tp_taken"], 0)),
                        realized_partial_pnl_usd=round(_safe_float(row["realized_partial_pnl_usd"]), 4),
                        risk_regime_mode=str(row["risk_regime_mode"] or "BASE"),
                        opened_at_utc=str(row["opened_at_utc"] or ""),
                        closed_at_utc=str(row["closed_at_utc"]) if row["closed_at_utc"] else None,
                    )
                )

            # 9. Recent 30 Gate 2 AI Decisions
            recent_decisions: List[DecisionItem] = []
            if verif_cols and anom_cols:
                order_expr = (
                    "COALESCE(av.evaluated_at_utc, a.timestamp_utc)"
                    if "evaluated_at_utc" in verif_cols
                    else "a.timestamp_utc"
                )
                d_select = ", ".join(
                    [
                        self._sel(verif_cols, "anomaly_id", prefix="av."),
                        self._sel(verif_cols, "evaluated_at_utc", prefix="av."),
                        self._sel(anom_cols, "timestamp_utc", prefix="a."),
                        self._sel(anom_cols, "venue", default_sql="'HYPERLIQUID'", prefix="a."),
                        self._sel(anom_cols, "symbol_or_market_id", default_sql="'UNKNOWN'", prefix="a."),
                        self._sel(anom_cols, "strategy_type", default_sql="'MOMENTUM_BREAKOUT'", prefix="a."),
                        self._sel(anom_cols, "proposed_direction", default_sql="'NONE'", prefix="a."),
                        self._sel(anom_cols, "passed_gate2", default_sql="0", prefix="a."),
                        self._sel(anom_cols, "rvol_ratio", prefix="a."),
                        self._sel(anom_cols, "vwap_zscore", prefix="a."),
                        self._sel(anom_cols, "clv_ratio", prefix="a."),
                        self._sel(verif_cols, "primary_catalyst_summary", default_sql="''", prefix="av."),
                        self._sel(verif_cols, "red_team_veto", default_sql="0", prefix="av."),
                        self._sel(verif_cols, "estimated_win_probability", default_sql="0.0", prefix="av."),
                        self._sel(verif_cols, "final_confidence_score", default_sql="0", prefix="av."),
                        self._sel(verif_cols, "ai_latency_ms", prefix="av."),
                        self._sel(verif_cols, "ev_r", prefix="av."),
                        self._sel(verif_cols, "conviction_tier", default_sql="'NONE'", prefix="av."),
                        self._sel(verif_cols, "risk_multiplier", default_sql="'0.0'", prefix="av."),
                        self._sel(verif_cols, "raw_json_response", prefix="av."),
                    ]
                )
                d_rows = conn.execute(
                    f"SELECT {d_select} FROM ai_verifications av "
                    "JOIN anomalies a ON av.anomaly_id = a.anomaly_id "
                    f"ORDER BY {order_expr} DESC LIMIT 30"
                ).fetchall()
                for row in d_rows:
                    veto_flag = bool(_safe_int(row["red_team_veto"]))
                    passed_flag = bool(_safe_int(row["passed_gate2"]))
                    tier_str = str(row["conviction_tier"] or ("TIER_2_FULL" if passed_flag else "NONE"))
                    if passed_flag and not veto_flag:
                        outcome_str = "PASS"
                    elif veto_flag:
                        outcome_str = "VETO"
                    else:
                        outcome_str = "DROP"
                    ts_str = str(row["evaluated_at_utc"] or row["timestamp_utc"] or "")
                    recent_decisions.append(
                        DecisionItem(
                            anomaly_id=str(row["anomaly_id"]),
                            ts_utc=ts_str,
                            venue=str(row["venue"]),
                            symbol=str(row["symbol_or_market_id"]),
                            strategy=str(row["strategy_type"] or "MOMENTUM_BREAKOUT"),
                            direction=str(row["proposed_direction"] or "NONE"),
                            outcome=outcome_str,
                            ev_r=_safe_opt_float(row["ev_r"]),
                            conviction_tier=tier_str,
                            risk_multiplier=_safe_float(row["risk_multiplier"], 0.0),
                            final_confidence_score=_safe_int(row["final_confidence_score"]),
                            estimated_win_probability=round(
                                _safe_float(row["estimated_win_probability"]), 4
                            ),
                            red_team_veto=veto_flag,
                            ai_latency_ms=(
                                _safe_int(row["ai_latency_ms"])
                                if row["ai_latency_ms"] is not None
                                else None
                            ),
                            summary=str(row["primary_catalyst_summary"] or "")[:240],
                            flaws=_extract_flaws_from_raw_json(row["raw_json_response"]),
                            rvol_ratio=_safe_opt_float(row["rvol_ratio"]),
                            vwap_zscore=_safe_opt_float(row["vwap_zscore"]),
                            clv_ratio=_safe_opt_float(row["clv_ratio"]),
                        )
                    )

            summary = SummaryMetrics(
                equity_usd=round(equity_usd, 2),
                starting_equity_usd=round(starting_equity, 2),
                available_margin_usd=round(avail_margin, 2),
                locked_margin_usd=round(locked_margin, 2),
                cumulative_net_pnl_usd=round(cum_net_pnl, 2),
                cumulative_net_pnl_pct=cum_net_pnl_pct,
                rolling_24h_pnl_usd=round(rolling_24h_pnl, 2),
                total_fees_paid_usd=round(total_fees, 4),
                open_positions_count=len(open_positions),
                max_concurrent_positions=self._config.max_concurrent_positions,
                total_closed_trades=total_closed,
                wins=wins,
                losses=losses,
                closed_be_count=closed_be_count,
                closed_tp_trail_count=closed_tp_trail_count,
                closed_tp_runner_count=closed_tp_runner_count,
                active_runners_count=active_runners_count,
                win_rate_pct=win_rate_pct,
                profit_factor=profit_factor,
                mean_brier_score=mean_brier,
                ai_calls_24h_used=ai_calls_24h,
                ai_calls_24h_cap=self._config.max_daily_ai_calls,
                portfolio_open_risk_usd=portfolio_open_risk_usd,
                portfolio_max_risk_usd=portfolio_max_risk_usd,
                peak_equity_usd=round(eff_peak_eq, 2),
                risk_regime_mode=risk_regime_mode,
                risk_regime_base_pct=risk_regime_base_pct,
                btc_regime=btc_regime,
                ai_radar=ai_radar_overview,
                circuit_breaker_active=cb_active,
                circuit_breaker_reason=cb_reason,
                circuit_breaker_until_utc=cb_until,
                execution_mode=execution_mode,
                engine_alive=engine_alive,
                heartbeat_age_sec=hb_age,
                updated_at_utc=ledger_updated,
            )

            return SnapshotResponse(
                schema_version="1.0",
                generated_at_utc=_format_utc(ref_now),
                db_connected=True,
                summary=summary,
                equity_curve=equity_curve,
                top_winners=top_winners,
                top_losers=top_losers,
                all_symbols=all_symbol_entries,
                strategy_breakdown=strategy_breakdown,
                funnel_24h=funnel_24h,
                open_positions=open_positions,
                recent_transactions=recent_transactions,
                recent_decisions=recent_decisions,
                recent_events=recent_events,
            )
        finally:
            conn.close()
