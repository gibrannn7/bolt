import hmac
import logging
import os
import re
from dataclasses import dataclass
from typing import List, Optional
from fastapi import HTTPException, Request, status

_TOKEN_QUERY_RE = re.compile(r"([?&]token=)[^&\s\"']+", flags=re.IGNORECASE)


class TokenQueryRedactingFilter(logging.Filter):
    """Redacts SSE `?token=...` query parameters from Uvicorn & Python access logs."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            if isinstance(record.msg, str) and "token=" in record.msg.lower():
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
    for logger_name in ("uvicorn.access", "uvicorn", "uvicorn.error", ""):
        lg = logging.getLogger(logger_name)
        lg.filters = [f for f in lg.filters if not isinstance(f, TokenQueryRedactingFilter)]
        lg.addFilter(redactor)
        for handler in lg.handlers:
            handler.filters = [
                f for f in handler.filters if not isinstance(f, TokenQueryRedactingFilter)
            ]
            handler.addFilter(redactor)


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

    @classmethod
    def from_env(
        cls,
        *,
        sqlite_db_path: Optional[str] = None,
        telemetry_events_path: Optional[str] = None,
        access_token: Optional[str] = None,
        cors_origins: Optional[List[str]] = None,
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

        def _safe_int(key: str, fallback: int) -> int:
            try:
                return max(1, int(os.environ.get(key, str(fallback))))
            except ValueError:
                return fallback

        def _safe_float(key: str, fallback: float) -> float:
            try:
                return max(0.01, float(os.environ.get(key, str(fallback))))
            except ValueError:
                return fallback

        return cls(
            sqlite_db_path=db_path,
            telemetry_events_path=events_path,
            access_token=token,
            cors_origins=origins,
            max_daily_ai_calls=_safe_int("MAX_DAILY_AI_CALLS", 30),
            max_concurrent_positions=_safe_int("MAX_CONCURRENT_OPEN_POSITIONS", 3),
            default_initial_equity_usd=_safe_float("PAPER_INITIAL_EQUITY_USD", 100.0),
            default_execution_mode=os.environ.get("EXECUTION_MODE", "PAPER").strip().upper() or "PAPER",
        )


def verify_dashboard_token(request: Request, expected_token: str) -> None:
    """
    Constant-time Bearer token check (plus optional `?token=` query param strictly
    for EventSource SSE compatibility). Allows open access only when `expected_token` is empty.
    """
    expected = expected_token.strip()
    if not expected:
        return

    provided = ""
    auth_header = request.headers.get("authorization", "").strip()
    if auth_header.lower().startswith("bearer "):
        provided = auth_header[7:].strip()
    if not provided:
        provided = request.query_params.get("token", "").strip()

    if not provided or not hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Unauthorized: valid Bearer access token required",
            headers={"WWW-Authenticate": "Bearer"},
        )
