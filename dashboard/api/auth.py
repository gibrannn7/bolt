import hmac
import logging
import os
import re
from dataclasses import dataclass
from typing import List, Optional, Tuple
from fastapi import HTTPException, Request, WebSocket, status

_TOKEN_QUERY_RE = re.compile(r"([?&]token=)[^&\s\"']+", flags=re.IGNORECASE)
DEFAULT_WATCHLIST_SYMBOLS: Tuple[str, ...] = (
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
)
DEFAULT_HL_WS_URL: str = "wss://api.hyperliquid.xyz/ws"
DEFAULT_HL_INFO_URL: str = "https://api.hyperliquid.xyz/info"


class TokenQueryRedactingFilter(logging.Filter):
    """Redacts SSE & WebSocket `?token=...` query parameters from Uvicorn & Python access logs."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            if isinstance(record.msg, str) and "token=" in record.msg.lower():
                if record.args:
                    formatted = record.getMessage()
                    record.msg = _TOKEN_QUERY_RE.sub(r"\1<REDACTED>", formatted)
                    record.args = ()
                    return True
                record.msg = _TOKEN_QUERY_RE.sub(r"\1<REDACTED>", record.msg)
            if record.args:
                if isinstance(record.args, tuple):
                    record.args = tuple(
                        _TOKEN_QUERY_RE.sub(r"\1<REDACTED>", a)
                        if isinstance(a, str) and "token=" in a.lower()
                        else a
                        for a in record.args
                    )
                elif isinstance(record.args, dict):
                    record.args = {
                        k: (
                            _TOKEN_QUERY_RE.sub(r"\1<REDACTED>", v)
                            if isinstance(v, str) and "token=" in v.lower()
                            else v
                        )
                        for k, v in record.args.items()
                    }
        except Exception:
            pass
        return True


def install_access_log_redaction() -> None:
    redactor = TokenQueryRedactingFilter()
    for logger_name in (
        "uvicorn.access",
        "uvicorn",
        "uvicorn.error",
        "uvicorn.protocols.websockets",
        "websockets",
        "websockets.server",
        "websockets.client",
        "",
    ):
        lg = logging.getLogger(logger_name)
        lg.filters = [f for f in lg.filters if not isinstance(f, TokenQueryRedactingFilter)]
        lg.addFilter(redactor)
        for handler in lg.handlers:
            handler.filters = [
                f for f in handler.filters if not isinstance(f, TokenQueryRedactingFilter)
            ]
            handler.addFilter(redactor)


def _parse_watchlist(raw: str) -> Tuple[str, ...]:
    seen: set[str] = set()
    ordered: List[str] = []
    for part in raw.split(","):
        sym = part.strip()
        if sym and sym not in seen:
            seen.add(sym)
            ordered.append(sym)
    return tuple(ordered) if ordered else DEFAULT_WATCHLIST_SYMBOLS


@dataclass(frozen=True)
class DashboardConfig:
    """
    Minimal isolated configuration for the strictly read-only dashboard sidecar.
    Deliberately NEVER reads exchange private keys, LLM API keys, or Telegram secrets.
    """

    sqlite_db_path: str
    telemetry_events_path: str
    access_token: str
    cors_origins: List[str]
    max_daily_ai_calls: int = 30
    max_concurrent_positions: int = 3
    default_initial_equity_usd: float = 100.0
    default_execution_mode: str = "PAPER"
    hl_ws_url: str = DEFAULT_HL_WS_URL
    hl_info_url: str = DEFAULT_HL_INFO_URL
    max_portfolio_open_risk_pct: float = 0.045
    watchlist_symbols: Tuple[str, ...] = DEFAULT_WATCHLIST_SYMBOLS

    @classmethod
    def from_env(
        cls,
        *,
        sqlite_db_path: Optional[str] = None,
        telemetry_events_path: Optional[str] = None,
        access_token: Optional[str] = None,
        cors_origins: Optional[List[str]] = None,
        hl_ws_url: Optional[str] = None,
        hl_info_url: Optional[str] = None,
        max_portfolio_open_risk_pct: Optional[float] = None,
        watchlist_symbols: Optional[Tuple[str, ...]] = None,
    ) -> "DashboardConfig":
        db_path = (
            sqlite_db_path
            if sqlite_db_path is not None
            else os.environ.get("SQLITE_DB_PATH", "data/bolt.db")
        )
        events_path = (
            telemetry_events_path
            if telemetry_events_path is not None
            else os.environ.get("TELEMETRY_EVENTS_PATH", "data/telemetry_events.jsonl")
        )
        token = (
            access_token
            if access_token is not None
            else os.environ.get("DASHBOARD_ACCESS_TOKEN", "")
        ).strip()
        if cors_origins is not None:
            origins = [o.strip() for o in cors_origins if o.strip()]
        else:
            raw_cors = os.environ.get("DASHBOARD_CORS_ORIGINS", "")
            origins = [o.strip() for o in raw_cors.split(",") if o.strip()]

        ws_url = (
            hl_ws_url
            if hl_ws_url is not None
            else os.environ.get("DASHBOARD_HL_WS_URL", DEFAULT_HL_WS_URL)
        ).strip() or DEFAULT_HL_WS_URL

        info_url = (
            hl_info_url
            if hl_info_url is not None
            else (
                os.environ.get("DASHBOARD_HL_INFO_URL")
                or os.environ.get("HYPERLIQUID_INFO_URL")
                or DEFAULT_HL_INFO_URL
            )
        ).strip() or DEFAULT_HL_INFO_URL

        if watchlist_symbols is not None:
            wl = tuple(s.strip() for s in watchlist_symbols if s.strip()) or DEFAULT_WATCHLIST_SYMBOLS
        else:
            raw_wl = os.environ.get("DASHBOARD_WATCHLIST_SYMBOLS", "")
            wl = _parse_watchlist(raw_wl) if raw_wl.strip() else DEFAULT_WATCHLIST_SYMBOLS

        def _safe_int(key: str, fallback: int) -> int:
            try:
                return max(1, int(os.environ.get(key, str(fallback))))
            except ValueError:
                return fallback

        def _safe_float(key: str, fallback: float) -> float:
            try:
                return max(0.001, float(os.environ.get(key, str(fallback))))
            except ValueError:
                return fallback

        resolved_max_risk_pct = (
            float(max_portfolio_open_risk_pct)
            if max_portfolio_open_risk_pct is not None
            else _safe_float("MAX_PORTFOLIO_OPEN_RISK_PCT", 0.045)
        )

        return cls(
            sqlite_db_path=db_path,
            telemetry_events_path=events_path,
            access_token=token,
            cors_origins=origins,
            max_daily_ai_calls=_safe_int("MAX_DAILY_AI_CALLS", 30),
            max_concurrent_positions=_safe_int("MAX_CONCURRENT_OPEN_POSITIONS", 3),
            default_initial_equity_usd=_safe_float("PAPER_INITIAL_EQUITY_USD", 100.0),
            default_execution_mode=os.environ.get("EXECUTION_MODE", "PAPER").strip().upper() or "PAPER",
            hl_ws_url=ws_url,
            hl_info_url=info_url,
            max_portfolio_open_risk_pct=resolved_max_risk_pct,
            watchlist_symbols=wl,
        )


def is_valid_dashboard_token(
    *,
    auth_header: str,
    query_token: str,
    expected_token: str,
) -> bool:
    """Constant-time token check across Bearer header and optional query param."""
    expected = expected_token.strip()
    if not expected:
        return True

    provided = ""
    hdr = auth_header.strip()
    if hdr.lower().startswith("bearer "):
        provided = hdr[7:].strip()
    if not provided:
        provided = query_token.strip()

    if not provided:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


def verify_dashboard_token(request: Request, expected_token: str) -> None:
    """
    Constant-time Bearer token check (plus optional `?token=` query param strictly
    for EventSource SSE compatibility). Allows open access only when `expected_token` is empty.
    """
    if not is_valid_dashboard_token(
        auth_header=request.headers.get("authorization", ""),
        query_token=request.query_params.get("token", ""),
        expected_token=expected_token,
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Unauthorized: valid Bearer access token required",
            headers={"WWW-Authenticate": "Bearer"},
        )


def verify_websocket_token(websocket: WebSocket, expected_token: str) -> bool:
    """Constant-time token verification for read-only WebSocket clients."""
    return is_valid_dashboard_token(
        auth_header=websocket.headers.get("authorization", ""),
        query_token=websocket.query_params.get("token", ""),
        expected_token=expected_token,
    )
