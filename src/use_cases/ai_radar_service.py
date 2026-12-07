import asyncio
import logging
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Deque, Dict, List, Optional, Sequence

from src.domain.dtos import HazardBlacklistEntryDTO, MacroRadarStateDTO
from src.domain.enums import MacroBias, VenueType
from src.domain.interfaces import (
    HazardBlacklistRepositoryProtocol,
    LLMRouterAdapter,
    MacroRadarRepositoryProtocol,
    TelemetryEventBusProtocol,
)

logger = logging.getLogger(__name__)


class AiRadarService:
    """
    BOLT v3.0 Asynchronous AI Hazard & Macro Radar Service.

    Runs completely out of the critical trading path (on startup + every
    `AI_RADAR_INTERVAL_MINUTES`, default 60m) using the existing DeepSeek-Flash
    client (with 1 fast 1.5s retry and `gemini-decision-1` fallback on empty
    completions or transient errors) while respecting a strict rolling 24h
    Cost Shield budget cap.

    Maintains:
    1. `hazard_blacklist` in SQLite + O(1) `<1ms` in-memory lookup cache (`6h-24h` TTL).
    2. `macro_radar_state` in SQLite + in-memory cache (`RISK_ON | NEUTRAL | RISK_OFF | PANIC`).

    Zero-Blocking Fallback Guarantee:
    If the LLM API fails, times out, lacks an API key, or exceeds its daily budget,
    the service retains the last valid cached state (or defaults cleanly to `NEUTRAL`
    with an empty expired blacklist) and NEVER slows or blocks trade execution.
    """

    DEFAULT_TTL_HOURS: int = 12
    MIN_TTL_HOURS: int = 6
    MAX_TTL_HOURS: int = 24
    DEFAULT_MAX_DAILY_RADAR_CALLS: int = 48
    DEFAULT_RETRY_BACKOFF_SEC: float = 1.5
    STALE_MACRO_HOURS: float = 6.0

    def __init__(
        self,
        llm_router: Optional[LLMRouterAdapter] = None,
        hazard_repo: Optional[HazardBlacklistRepositoryProtocol] = None,
        macro_repo: Optional[MacroRadarRepositoryProtocol] = None,
        telemetry_bus: Optional[TelemetryEventBusProtocol] = None,
        interval_minutes: int = 60,
        max_daily_radar_calls: int = DEFAULT_MAX_DAILY_RADAR_CALLS,
        retry_backoff_sec: float = DEFAULT_RETRY_BACKOFF_SEC,
    ) -> None:
        self._llm_router = llm_router
        self._hazard_repo = hazard_repo
        self._macro_repo = macro_repo
        self._telemetry_bus = telemetry_bus
        self._interval_minutes = max(5, int(interval_minutes))
        self._max_daily_radar_calls = max(1, int(max_daily_radar_calls))
        self._retry_backoff_sec = max(0.0, float(retry_backoff_sec))

        self._blacklist_cache: Dict[str, HazardBlacklistEntryDTO] = {}
        self._macro_state: MacroRadarStateDTO = MacroRadarStateDTO(
            macro_bias=MacroBias.NEUTRAL,
            volatility_alert=False,
            confidence_0_to_1=0.5,
            summary="Initialized neutral macro radar state.",
            source_model="DEFAULT",
            updated_at_utc=None,
        )
        self._call_timestamps: Deque[datetime] = deque(maxlen=256)

    @property
    def interval_seconds(self) -> int:
        return self._interval_minutes * 60

    async def load_from_storage(self, now_utc: Optional[datetime] = None) -> None:
        """Hydrates the `<1ms` in-memory caches from SQLite WAL on startup."""
        ref_now = now_utc or datetime.now(timezone.utc)
        if self._hazard_repo is not None:
            try:
                await self._hazard_repo.prune_expired_hazards(now_utc=ref_now)
                active = await self._hazard_repo.list_active_hazards(now_utc=ref_now)
                self._blacklist_cache = {entry.symbol.upper(): entry for entry in active}
            except Exception as exc:
                logger.warning("[WARN] AiRadarService failed loading hazard_blacklist: %s", exc)
        if self._macro_repo is not None:
            try:
                stored = await self._macro_repo.get_latest_state()
                if stored is not None:
                    self._macro_state = stored
            except Exception as exc:
                logger.warning("[WARN] AiRadarService failed loading macro_radar_state: %s", exc)

    def _prune_memory_cache(self, ref_now: datetime) -> None:
        expired = [
            sym for sym, entry in self._blacklist_cache.items() if entry.expires_at_utc <= ref_now
        ]
        for sym in expired:
            self._blacklist_cache.pop(sym, None)

    def is_symbol_blacklisted(
        self,
        symbol: str,
        now_utc: Optional[datetime] = None,
    ) -> tuple[bool, Optional[str]]:
        """
        O(1) `<1ms` non-blocking Hazard Blacklist lookup used in the critical execution path.
        Automatically ignores expired entries so stale blacklists never stall trading.
        """
        key = (symbol or "").strip().upper()
        if not key:
            return False, None
        entry = self._blacklist_cache.get(key)
        if entry is None:
            return False, None
        ref_now = now_utc or datetime.now(timezone.utc)
        if entry.expires_at_utc <= ref_now:
            self._blacklist_cache.pop(key, None)
            return False, None
        return True, entry.reason

    def get_active_blacklist(
        self,
        now_utc: Optional[datetime] = None,
    ) -> List[HazardBlacklistEntryDTO]:
        ref_now = now_utc or datetime.now(timezone.utc)
        self._prune_memory_cache(ref_now)
        return sorted(self._blacklist_cache.values(), key=lambda e: e.symbol)

    def get_macro_state(self, now_utc: Optional[datetime] = None) -> MacroRadarStateDTO:
        """
        Returns the cached macro bias state. If the stored state is older than
        `STALE_MACRO_HOURS` (6h), degrades safely to `NEUTRAL` with `volatility_alert=False`.
        """
        state = self._macro_state
        if state.updated_at_utc is None:
            return state
        ref_now = now_utc or datetime.now(timezone.utc)
        age_hours = (ref_now - state.updated_at_utc).total_seconds() / 3600.0
        if age_hours > self.STALE_MACRO_HOURS:
            return MacroRadarStateDTO(
                macro_bias=MacroBias.NEUTRAL,
                volatility_alert=False,
                confidence_0_to_1=0.5,
                summary="Last AI Radar update exceeded 6h freshness window; neutral fallback active.",
                source_model="STALE_FALLBACK",
                updated_at_utc=state.updated_at_utc,
            )
        return state

    def add_manual_hazard(
        self,
        symbol: str,
        reason: str,
        ttl_hours: int = DEFAULT_TTL_HOURS,
        severity: str = "HIGH",
        now_utc: Optional[datetime] = None,
    ) -> HazardBlacklistEntryDTO:
        """Synchronously inserts a hazard entry into the in-memory cache (for tests or alerts)."""
        ref_now = now_utc or datetime.now(timezone.utc)
        clamped_ttl = max(self.MIN_TTL_HOURS, min(self.MAX_TTL_HOURS, int(ttl_hours)))
        entry = HazardBlacklistEntryDTO(
            symbol=symbol.strip().upper(),
            reason=reason.strip()[:400],
            severity=severity.strip().upper() or "HIGH",
            created_at_utc=ref_now,
            expires_at_utc=ref_now + timedelta(hours=clamped_ttl),
        )
        self._blacklist_cache[entry.symbol] = entry
        return entry

    def _count_calls_24h(self, ref_now: datetime) -> int:
        cutoff = ref_now - timedelta(hours=24)
        while self._call_timestamps and self._call_timestamps[0] < cutoff:
            self._call_timestamps.popleft()
        return len(self._call_timestamps)

    async def _count_calls_24h_effective(self, ref_now: datetime) -> int:
        mem_cnt = self._count_calls_24h(ref_now)
        if self._macro_repo is not None and hasattr(self._macro_repo, "count_radar_calls_24h"):
            try:
                cutoff_iso = (ref_now - timedelta(hours=24)).isoformat()
                db_cnt = await self._macro_repo.count_radar_calls_24h(cutoff_iso)
                return max(mem_cnt, int(db_cnt))
            except Exception as exc:
                logger.debug("[DEBUG] Failed reading persisted ai_radar_calls count: %s", exc)
        return mem_cnt

    async def _record_call_usage(
        self,
        ref_now: datetime,
        source_model: str,
        status: str,
    ) -> None:
        self._call_timestamps.append(ref_now)
        if self._macro_repo is not None and hasattr(self._macro_repo, "record_radar_call"):
            try:
                await self._macro_repo.record_radar_call(
                    called_at_utc=ref_now,
                    source_model=source_model,
                    status=status,
                )
            except Exception as exc:
                logger.warning("[WARN] Failed recording ai_radar_calls usage row: %s", exc)

    async def refresh_once(
        self,
        top_symbols: Sequence[str],
        now_utc: Optional[datetime] = None,
    ) -> MacroRadarStateDTO:
        """
        Executes one background AI Radar scan with 1 fast retry (1.5s backoff) and
        `gemini-decision-1` fallback on DeepSeek empty content or transient errors,
        persists 24h call usage for Dashboard quota sync, updates SQLite + memory cache,
        and emits an `AI_RADAR_UPDATE` telemetry event. Never raises.
        """
        ref_now = now_utc or datetime.now(timezone.utc)
        self._prune_memory_cache(ref_now)
        if self._hazard_repo is not None:
            try:
                await self._hazard_repo.prune_expired_hazards(now_utc=ref_now)
            except Exception as exc:
                logger.warning("[WARN] Failed pruning expired hazard_blacklist rows: %s", exc)

        if self._llm_router is None:
            return self.get_macro_state(now_utc=ref_now)

        calls_24h = await self._count_calls_24h_effective(ref_now)
        if calls_24h >= self._max_daily_radar_calls:
            logger.warning(
                "[WARN] AiRadarService daily Cost Shield cap reached (%d/%d); retaining cached state.",
                calls_24h,
                self._max_daily_radar_calls,
            )
            return self.get_macro_state(now_utc=ref_now)

        monitored = [s.strip().upper() for s in top_symbols[:30] if s and s.strip()]
        raw: Optional[Dict[str, object]] = None
        last_exc: Optional[Exception] = None
        call_status = "COMPLETED"

        # Primary DeepSeek call + 1 fast retry (1.5s backoff) on empty/transient failure
        for attempt in range(2):
            try:
                candidate = await self._llm_router.scan_macro_and_hazards(
                    top_symbols=monitored,
                    now_utc=ref_now,
                )
                if isinstance(candidate, dict):
                    raw = candidate
                    break
                last_exc = ValueError("AI Radar returned non-dict payload")
            except Exception as exc:
                last_exc = exc
            if attempt == 0:
                logger.warning(
                    "[WARN] AiRadarService primary scan failed (retrying once in %.1fs): %s",
                    self._retry_backoff_sec,
                    last_exc,
                )
                if self._retry_backoff_sec > 0.0:
                    await asyncio.sleep(self._retry_backoff_sec)

        # Secondary fallback to gemini-decision-1 if primary DeepSeek failed both attempts
        if raw is None and hasattr(self._llm_router, "scan_macro_and_hazards_gemini_fallback"):
            try:
                fb = await self._llm_router.scan_macro_and_hazards_gemini_fallback(
                    top_symbols=monitored,
                    now_utc=ref_now,
                    context_summary=self._macro_state.summary,
                )
                if isinstance(fb, dict):
                    raw = fb
                    call_status = "FALLBACK_GEMINI"
                    logger.info(
                        "[INFO] AiRadarService recovered via gemini-decision-1 fallback (bias=%s).",
                        fb.get("macro_bias"),
                    )
            except Exception as fb_exc:
                logger.warning(
                    "[WARN] AiRadarService gemini-decision-1 fallback failed: %s",
                    fb_exc,
                )

        if raw is None:
            await self._record_call_usage(ref_now, source_model="deepseek-flash", status="FAILED")
            logger.warning(
                "[WARN] AiRadarService refresh failed after retry + fallback (retaining last valid state): %s",
                last_exc,
            )
            return self.get_macro_state(now_utc=ref_now)

        source_model = str(raw.get("source_model") or "deepseek-flash").strip()[:80]
        if source_model.upper() != "MOCK_FALLBACK":
            await self._record_call_usage(ref_now, source_model=source_model, status=call_status)

        raw_bias = str(raw.get("macro_bias") or "NEUTRAL").strip().upper()
        try:
            macro_bias = MacroBias(raw_bias)
        except ValueError:
            macro_bias = MacroBias.NEUTRAL

        vol_alert = bool(raw.get("volatility_alert", False))
        try:
            conf = max(0.0, min(1.0, float(raw.get("confidence_0_to_1", 0.5))))
        except (TypeError, ValueError):
            conf = 0.5
        summary = str(raw.get("summary") or "").strip()[:600]

        new_state = MacroRadarStateDTO(
            macro_bias=macro_bias,
            volatility_alert=vol_alert,
            confidence_0_to_1=conf,
            summary=summary,
            source_model=source_model,
            updated_at_utc=ref_now,
        )
        self._macro_state = new_state

        new_entries: List[HazardBlacklistEntryDTO] = []
        raw_hazards = raw.get("hazards")
        if isinstance(raw_hazards, list):
            for item in raw_hazards:
                if not isinstance(item, dict):
                    continue
                sym = str(item.get("symbol") or "").strip().upper()
                reason = str(item.get("reason") or "").strip()[:400]
                if not sym or not reason:
                    continue
                severity = str(item.get("severity") or "HIGH").strip().upper() or "HIGH"
                try:
                    ttl_h = int(item.get("ttl_hours", self.DEFAULT_TTL_HOURS))
                except (TypeError, ValueError):
                    ttl_h = self.DEFAULT_TTL_HOURS
                ttl_h = max(self.MIN_TTL_HOURS, min(self.MAX_TTL_HOURS, ttl_h))
                entry = HazardBlacklistEntryDTO(
                    symbol=sym,
                    reason=reason,
                    severity=severity,
                    created_at_utc=ref_now,
                    expires_at_utc=ref_now + timedelta(hours=ttl_h),
                )
                self._blacklist_cache[sym] = entry
                new_entries.append(entry)

        if self._hazard_repo is not None and new_entries:
            try:
                await self._hazard_repo.upsert_hazards(new_entries)
            except Exception as exc:
                logger.warning("[WARN] Failed persisting hazard_blacklist entries: %s", exc)
        if self._macro_repo is not None:
            try:
                await self._macro_repo.save_state(new_state)
            except Exception as exc:
                logger.warning("[WARN] Failed persisting macro_radar_state: %s", exc)

        active_bl = self.get_active_blacklist(now_utc=ref_now)
        logger.info(
            "[INFO] AI Radar updated: macro_bias=%s volatility_alert=%s blacklist=%d model=%s",
            new_state.macro_bias.value,
            new_state.volatility_alert,
            len(active_bl),
            new_state.source_model,
        )
        if self._telemetry_bus is not None:
            self._telemetry_bus.emit(
                venue=VenueType.HYPERLIQUID.value,
                symbol="MACRO",
                strategy="AI_RADAR",
                stage="AI_RADAR_UPDATE",
                outcome="PASS",
                direction="NONE",
                reason=(
                    f"RADAR: {new_state.macro_bias.value} | "
                    f"VOL_ALERT={str(new_state.volatility_alert).upper()} | "
                    f"BLACKLIST={len(active_bl)}"
                ),
                metrics={
                    "macro_bias": new_state.macro_bias.value,
                    "volatility_alert": new_state.volatility_alert,
                    "confidence_0_to_1": new_state.confidence_0_to_1,
                    "blacklist_count": len(active_bl),
                    "blacklisted_symbols": [e.symbol for e in active_bl],
                    "source_model": new_state.source_model,
                },
                ts_utc=ref_now,
            )
        return new_state

    refresh_radar = refresh_once

    async def run_forever(
        self,
        get_top_symbols,
        stop_event: asyncio.Event,
    ) -> None:
        """Runs initial refresh on startup and repeats every `interval_seconds` until stopped."""
        await self.load_from_storage()
        while not stop_event.is_set():
            try:
                symbols = await get_top_symbols()
                await self.refresh_once(top_symbols=symbols)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.error("[ERROR] AiRadarService background loop error: %s", exc)
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=self.interval_seconds)
            except asyncio.TimeoutError:
                pass
