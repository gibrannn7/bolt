import csv
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Union
from urllib.parse import quote
import aiosqlite

from src.config.settings import get_settings
from src.infrastructure.db.repositories import normalize_iso_cutoff, to_utc_iso

ROOT_DIR = Path(__file__).resolve().parents[3]

_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")

AUDIT_CSV_COLUMNS: List[str] = [
    "anomaly_id",
    "timestamp_utc",
    "venue",
    "symbol_or_market_id",
    "asset_name_or_question",
    "target_token_id",
    "proposed_direction",
    "anomaly_price",
    "rvol_ratio",
    "oi_delta_1h_pct",
    "funding_rate_hourly",
    "spot_perp_basis_pct",
    "funding_rate_1h_delta",
    "vwap_zscore",
    "clv_ratio",
    "raw_clv_ratio",
    "strategy_type",
    "quant_composite_score",
    "pm_price_delta_1h",
    "passed_gate2",
    "step2b_provider",
    "primary_catalyst_summary",
    "bull_arguments",
    "bear_flaws_detected",
    "audit_reasoning_trace",
    "source_timestamps_verified",
    "is_fresh_and_verifiable_prob",
    "is_bull_trap_or_manipulation_prob",
    "gemini_win_probability",
    "thesis_quality_score",
    "bull_thesis_score",
    "red_team_penalty",
    "red_team_veto",
    "final_confidence_score",
    "estimated_win_probability",
    "ev_r",
    "conviction_tier",
    "risk_multiplier",
    "ai_latency_ms",
    "order_id",
    "execution_mode",
    "trade_direction",
    "trade_status",
    "entry_price",
    "exit_price",
    "stop_loss_price",
    "take_profit_price",
    "position_size_usd",
    "position_size_units",
    "fees_paid_usd",
    "slippage_est_usd",
    "max_favorable_excursion_pct",
    "max_adverse_excursion_pct",
    "realized_pnl_usd",
    "close_reason",
    "ratchet_stage",
    "macro_theme",
    "quote_drift_pct",
    "total_exec_delay_ms",
    "partial_tp_taken",
    "realized_partial_pnl_usd",
    "runner_peak_price",
    "execution_order_type",
    "risk_regime_mode",
    "opened_at_utc",
    "closed_at_utc",
    "predicted_prob",
    "actual_outcome",
    "brier_score_component",
    "rolling_mean_brier_score",
    "ledger_equity_usd",
    "ledger_available_margin_usd",
    "ledger_locked_margin_usd",
    "ledger_realized_pnl_cumulative_usd",
    "ledger_total_fees_paid_usd",
]


def sanitize_csv_text(value: Any) -> str:
    """Neutralizes spreadsheet formula injection (CSV/Excel DDE) on untrusted text columns."""
    if value is None:
        return ""
    text = str(value)
    stripped = text.lstrip()
    if (text and text[0] in _CSV_FORMULA_PREFIXES) or (
        stripped and stripped[0] in _CSV_FORMULA_PREFIXES
    ):
        return "'" + text
    return text


def _build_readonly_sqlite_uri(db_path: Path) -> str:
    posix = db_path.resolve().as_posix()
    encoded = quote(posix, safe="/:")
    if not encoded.startswith("/"):
        encoded = "/" + encoded
    return f"file:{encoded}?mode=ro"


def _normalize_window_bound(value: Optional[Union[datetime, str]]) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return to_utc_iso(value.replace(tzinfo=timezone.utc))
        return to_utc_iso(value)
    return normalize_iso_cutoff(str(value))


async def export_audit_report_csv(
    db_path: Optional[str] = None,
    output_csv_path: Optional[str] = None,
    since_utc: Optional[Union[datetime, str]] = None,
    until_utc: Optional[Union[datetime, str]] = None,
) -> tuple[Path, int]:
    """
    Joins evaluated anomalies (`INNER JOIN ai_verifications`) with `LEFT JOIN trades`,
    `brier_tracking`, and `account_ledger` from SQLite WAL via a read-only URI connection
    into a CSV/Excel-safe post-mortem audit report covering BOTH executed trades AND Gate 2
    vetoed signals, with optional UTC date-window filtering (`since_utc`, `until_utc`).
    """
    settings = get_settings()
    resolved_db = db_path or settings.sqlite_db_path
    resolved_csv = output_csv_path or f"{settings.reports_dir}/bolt_audit_report.csv"

    out_path = Path(resolved_csv)
    if not out_path.is_absolute():
        out_path = ROOT_DIR / out_path
    out_path.parent.mkdir(parents=True, exist_ok=True)

    db_file = Path(resolved_db)
    if not db_file.is_absolute() and resolved_db != ":memory:":
        db_file = ROOT_DIR / db_file

    if resolved_db != ":memory:" and not db_file.exists():
        with out_path.open("w", newline="", encoding="utf-8") as csv_file:
            writer = csv.DictWriter(csv_file, fieldnames=AUDIT_CSV_COLUMNS)
            writer.writeheader()
        return out_path, 0

    if resolved_db == ":memory:":
        conn = await aiosqlite.connect(":memory:", timeout=5.0)
    else:
        uri = _build_readonly_sqlite_uri(db_file)
        conn = await aiosqlite.connect(uri, uri=True, timeout=5.0)

    conn.row_factory = aiosqlite.Row
    try:
        await conn.execute("PRAGMA busy_timeout=5000;")

        ledger_dict: Dict[str, Any] = {}
        try:
            ledger_cur = await conn.execute("SELECT * FROM account_ledger WHERE id = 1")
            ledger_row = await ledger_cur.fetchone()
            await ledger_cur.close()
            if ledger_row is not None:
                ledger_dict = dict(ledger_row)
        except aiosqlite.OperationalError:
            ledger_dict = {}

        rolling_brier = ""
        try:
            brier_cur = await conn.execute(
                "SELECT AVG(brier_score_component) AS mean_brier FROM brier_tracking WHERE brier_score_component IS NOT NULL"
            )
            brier_row = await brier_cur.fetchone()
            await brier_cur.close()
            if brier_row and brier_row["mean_brier"] is not None:
                rolling_brier = f"{float(brier_row['mean_brier']):.6f}"
        except aiosqlite.OperationalError:
            rolling_brier = ""

        rows: List[Any] = []
        since_iso = _normalize_window_bound(since_utc)
        until_iso = _normalize_window_bound(until_utc)
        try:
            col_cur = await conn.execute("PRAGMA table_info(anomalies)")
            anom_cols = {str(r["name"]) for r in await col_cur.fetchall()}
            await col_cur.close()
            v_col_cur = await conn.execute("PRAGMA table_info(ai_verifications)")
            verif_cols = {str(r["name"]) for r in await v_col_cur.fetchall()}
            await v_col_cur.close()
            t_col_cur = await conn.execute("PRAGMA table_info(trades)")
            trade_cols = {str(r["name"]) for r in await t_col_cur.fetchall()}
            await t_col_cur.close()
            v22_trade_selects = ",\n                ".join(
                f"t.{col}" if col in trade_cols else f"NULL AS {col}"
                for col in (
                    "ratchet_stage",
                    "macro_theme",
                    "quote_drift_pct",
                    "total_exec_delay_ms",
                    "partial_tp_taken",
                    "realized_partial_pnl_usd",
                    "runner_peak_price",
                    "execution_order_type",
                    "risk_regime_mode",
                )
            )
            v11_selects = ",\n                ".join(
                f"a.{col}" if col in anom_cols else f"NULL AS {col}"
                for col in (
                    "spot_perp_basis_pct",
                    "funding_rate_1h_delta",
                    "vwap_zscore",
                    "clv_ratio",
                    "raw_clv_ratio",
                    "strategy_type",
                    "quant_composite_score",
                    "pm_price_delta_1h",
                )
            )
            v20_verif_selects = ",\n                ".join(
                f"v.{col}" if col in verif_cols else f"NULL AS {col}"
                for col in (
                    "ai_latency_ms",
                    "ev_r",
                    "conviction_tier",
                    "risk_multiplier",
                )
            )
            ts_expr = (
                "COALESCE(v.evaluated_at_utc, a.timestamp_utc)"
                if "evaluated_at_utc" in verif_cols
                else "a.timestamp_utc"
            )
            where_clauses: List[str] = []
            query_params: List[Any] = []
            if since_iso is not None:
                where_clauses.append(f"{ts_expr} >= ?")
                query_params.append(since_iso)
            if until_iso is not None:
                where_clauses.append(f"{ts_expr} <= ?")
                query_params.append(until_iso)
            where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""

            query = f"""
            SELECT
                a.anomaly_id,
                a.timestamp_utc,
                a.venue,
                a.symbol_or_market_id,
                a.asset_name_or_question,
                COALESCE(t.target_token_id, a.target_token_id) AS target_token_id,
                a.proposed_direction,
                a.current_price AS anomaly_price,
                a.rvol_ratio,
                a.oi_delta_1h_pct,
                a.funding_rate_hourly,
                {v11_selects},
                a.passed_gate2,
                v.primary_catalyst_summary,
                v.source_timestamps_verified,
                v.bull_thesis_score,
                v.red_team_veto,
                v.red_team_penalty,
                v.estimated_win_probability,
                v.final_confidence_score,
                {v20_verif_selects},
                v.raw_json_response,
                t.order_id,
                t.execution_mode,
                t.direction AS trade_direction,
                t.status AS trade_status,
                t.entry_price,
                t.exit_price,
                t.stop_loss_price,
                t.take_profit_price,
                t.position_size_usd,
                t.position_size_units,
                t.realized_pnl_usd,
                t.fees_paid_usd,
                t.slippage_est_usd,
                t.max_favorable_excursion_pct,
                t.max_adverse_excursion_pct,
                t.close_reason,
                {v22_trade_selects},
                t.opened_at_utc,
                t.closed_at_utc,
                b.predicted_prob,
                b.actual_outcome,
                b.brier_score_component
            FROM anomalies a
            INNER JOIN ai_verifications v ON a.anomaly_id = v.anomaly_id
            LEFT JOIN trades t ON a.anomaly_id = t.anomaly_id
            LEFT JOIN brier_tracking b ON b.prediction_id = ('brier-' || t.order_id)
            {where_sql}
            ORDER BY a.timestamp_utc DESC, t.opened_at_utc DESC
            """
            cursor = await conn.execute(query, tuple(query_params))
            rows = list(await cursor.fetchall())
            await cursor.close()
        except aiosqlite.OperationalError:
            rows = []

        row_count = 0
        with out_path.open("w", newline="", encoding="utf-8") as csv_file:
            writer = csv.DictWriter(csv_file, fieldnames=AUDIT_CSV_COLUMNS)
            writer.writeheader()

            for row in rows:
                r = dict(row)
                raw_json_str = str(r.get("raw_json_response") or "")
                step2b_provider = ""
                bull_args_str = ""
                bear_flaws_str = ""
                reasoning_trace = ""
                p_fresh = ""
                p_trap = ""
                p_gem_win = ""
                rubric_score = ""
                ai_latency_val: Any = r.get("ai_latency_ms")

                if raw_json_str:
                    try:
                        parsed = json.loads(raw_json_str)
                        if isinstance(parsed, dict):
                            step2b_provider = str(parsed.get("step2b_provider") or "")
                            if ai_latency_val is None and parsed.get("ai_latency_ms") is not None:
                                ai_latency_val = parsed.get("ai_latency_ms")
                            cat = parsed.get("step2a_catalyst")
                            if isinstance(cat, dict):
                                bull_args = cat.get("bull_arguments") or []
                                bear_flaws = cat.get("bear_flaws_detected") or []
                                bull_args_str = " | ".join(str(x) for x in bull_args)
                                bear_flaws_str = " | ".join(str(x) for x in bear_flaws)
                                reasoning_trace = str(cat.get("audit_reasoning_trace") or "")
                            if not bear_flaws_str and isinstance(
                                parsed.get("red_team_flaws_detected"), list
                            ):
                                bear_flaws_str = " | ".join(
                                    str(x) for x in parsed["red_team_flaws_detected"]
                                )
                            gem = parsed.get("gemini_decision_1")
                            if isinstance(gem, dict):
                                p_fresh = str(gem.get("is_fresh_and_verifiable_prob", ""))
                                p_trap = str(gem.get("is_bull_trap_or_manipulation_prob", ""))
                                p_gem_win = str(gem.get("win_probability", ""))
                                rubric_score = str(gem.get("thesis_quality_score", ""))
                    except (ValueError, TypeError):
                        pass

                writer.writerow(
                    {
                        "anomaly_id": sanitize_csv_text(r.get("anomaly_id")),
                        "timestamp_utc": r.get("timestamp_utc") or "",
                        "venue": sanitize_csv_text(r.get("venue")),
                        "symbol_or_market_id": sanitize_csv_text(r.get("symbol_or_market_id")),
                        "asset_name_or_question": sanitize_csv_text(r.get("asset_name_or_question")),
                        "target_token_id": sanitize_csv_text(r.get("target_token_id")),
                        "proposed_direction": sanitize_csv_text(r.get("proposed_direction")),
                        "anomaly_price": r.get("anomaly_price") or "",
                        "rvol_ratio": r.get("rvol_ratio") if r.get("rvol_ratio") is not None else "",
                        "oi_delta_1h_pct": r.get("oi_delta_1h_pct") if r.get("oi_delta_1h_pct") is not None else "",
                        "funding_rate_hourly": r.get("funding_rate_hourly") if r.get("funding_rate_hourly") is not None else "",
                        "spot_perp_basis_pct": r.get("spot_perp_basis_pct") if r.get("spot_perp_basis_pct") is not None else "",
                        "funding_rate_1h_delta": r.get("funding_rate_1h_delta") if r.get("funding_rate_1h_delta") is not None else "",
                        "vwap_zscore": r.get("vwap_zscore") if r.get("vwap_zscore") is not None else "",
                        "clv_ratio": r.get("clv_ratio") if r.get("clv_ratio") is not None else "",
                        "raw_clv_ratio": r.get("raw_clv_ratio") if r.get("raw_clv_ratio") is not None else "",
                        "strategy_type": sanitize_csv_text(r.get("strategy_type") or ""),
                        "quant_composite_score": r.get("quant_composite_score") if r.get("quant_composite_score") is not None else "",
                        "pm_price_delta_1h": r.get("pm_price_delta_1h") if r.get("pm_price_delta_1h") is not None else "",
                        "passed_gate2": r.get("passed_gate2") if r.get("passed_gate2") is not None else "",
                        "step2b_provider": sanitize_csv_text(step2b_provider),
                        "primary_catalyst_summary": sanitize_csv_text(r.get("primary_catalyst_summary")),
                        "bull_arguments": sanitize_csv_text(bull_args_str),
                        "bear_flaws_detected": sanitize_csv_text(bear_flaws_str),
                        "audit_reasoning_trace": sanitize_csv_text(reasoning_trace),
                        "source_timestamps_verified": r.get("source_timestamps_verified") if r.get("source_timestamps_verified") is not None else "",
                        "is_fresh_and_verifiable_prob": p_fresh,
                        "is_bull_trap_or_manipulation_prob": p_trap,
                        "gemini_win_probability": p_gem_win,
                        "thesis_quality_score": rubric_score,
                        "bull_thesis_score": r.get("bull_thesis_score") if r.get("bull_thesis_score") is not None else "",
                        "red_team_penalty": r.get("red_team_penalty") if r.get("red_team_penalty") is not None else "",
                        "red_team_veto": r.get("red_team_veto") if r.get("red_team_veto") is not None else "",
                        "final_confidence_score": r.get("final_confidence_score") if r.get("final_confidence_score") is not None else "",
                        "estimated_win_probability": r.get("estimated_win_probability") if r.get("estimated_win_probability") is not None else "",
                        "ev_r": r.get("ev_r") if r.get("ev_r") is not None else "",
                        "conviction_tier": sanitize_csv_text(r.get("conviction_tier") or ""),
                        "risk_multiplier": r.get("risk_multiplier") if r.get("risk_multiplier") is not None else "",
                        "ai_latency_ms": ai_latency_val if ai_latency_val is not None else "",
                        "order_id": sanitize_csv_text(r.get("order_id")),
                        "execution_mode": sanitize_csv_text(r.get("execution_mode")),
                        "trade_direction": sanitize_csv_text(r.get("trade_direction")),
                        "trade_status": sanitize_csv_text(r.get("trade_status")),
                        "entry_price": r.get("entry_price") or "",
                        "exit_price": r.get("exit_price") or "",
                        "stop_loss_price": r.get("stop_loss_price") or "",
                        "take_profit_price": r.get("take_profit_price") or "",
                        "position_size_usd": r.get("position_size_usd") or "",
                        "position_size_units": r.get("position_size_units") or "",
                        "fees_paid_usd": r.get("fees_paid_usd") or "",
                        "slippage_est_usd": r.get("slippage_est_usd") or "",
                        "max_favorable_excursion_pct": r.get("max_favorable_excursion_pct") if r.get("max_favorable_excursion_pct") is not None else "",
                        "max_adverse_excursion_pct": r.get("max_adverse_excursion_pct") if r.get("max_adverse_excursion_pct") is not None else "",
                        "realized_pnl_usd": r.get("realized_pnl_usd") or "",
                        "close_reason": sanitize_csv_text(r.get("close_reason")),
                        "ratchet_stage": r.get("ratchet_stage") if r.get("ratchet_stage") is not None else "",
                        "macro_theme": sanitize_csv_text(r.get("macro_theme")),
                        "quote_drift_pct": r.get("quote_drift_pct") if r.get("quote_drift_pct") is not None else "",
                        "total_exec_delay_ms": r.get("total_exec_delay_ms") if r.get("total_exec_delay_ms") is not None else "",
                        "partial_tp_taken": r.get("partial_tp_taken") if r.get("partial_tp_taken") is not None else "",
                        "realized_partial_pnl_usd": r.get("realized_partial_pnl_usd") or "",
                        "runner_peak_price": r.get("runner_peak_price") or "",
                        "execution_order_type": sanitize_csv_text(r.get("execution_order_type")),
                        "risk_regime_mode": sanitize_csv_text(r.get("risk_regime_mode")),
                        "opened_at_utc": r.get("opened_at_utc") or "",
                        "closed_at_utc": r.get("closed_at_utc") or "",
                        "predicted_prob": r.get("predicted_prob") if r.get("predicted_prob") is not None else "",
                        "actual_outcome": r.get("actual_outcome") if r.get("actual_outcome") is not None else "",
                        "brier_score_component": r.get("brier_score_component") if r.get("brier_score_component") is not None else "",
                        "rolling_mean_brier_score": rolling_brier,
                        "ledger_equity_usd": ledger_dict.get("equity_usd", ""),
                        "ledger_available_margin_usd": ledger_dict.get("available_margin_usd", ""),
                        "ledger_locked_margin_usd": ledger_dict.get("locked_margin_usd", ""),
                        "ledger_realized_pnl_cumulative_usd": ledger_dict.get("realized_pnl_cumulative_usd", ""),
                        "ledger_total_fees_paid_usd": ledger_dict.get("total_fees_paid_usd", ""),
                    }
                )
                row_count += 1
        return out_path, row_count
    finally:
        await conn.close()
