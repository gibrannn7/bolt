import inspect
import json
import logging
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from pydantic import SecretStr

from src.domain.dtos import (
    AIVerificationResultDTO,
    CatalystExtractionDTO,
    GeminiDecisionOutputDTO,
    MarketAnomalyDTO,
)
from src.domain.enums import ExecutionMode, VenueType
from src.domain.interfaces import (
    AIVerificationRepositoryProtocol,
    AnomalyRepositoryProtocol,
    LLMRouterAdapter,
    TradeRepositoryProtocol,
)
from src.infrastructure.llm.prompts import (
    RECENT_CLOSED_TRADES_MEMORY_MAX_CHARS,
    format_recent_closed_trades_memory,
)

logger = logging.getLogger(__name__)


class Gate2AIVerifier:
    """
    Gate 2 Dual-Track Hybrid Adversarial AI Engine:
    - Step 2A (Primary): DeepSeek-V4.1-Flash (API model `deepseek-flash`, legacy xAI fallback)
      - Track A (HYPERLIQUID): Minefield & Hazard Audit + microstructure alignment
      - Track B (POLYMARKET): Strict fresh Event Catalyst extraction (<= 180m + verifiable URLs)
    - Step 2B (Primary): Google `gemini-decision-1` calibrated zero-output-token probability judge ($0)
    - Step 2B (Fallback a): DeepSeek V4.1 Flash (or legacy Grok-4.7) Red-Team Prosecutor
    - Step 2B (Fallback b): Deterministic `FALLBACK_QUANT_ONLY` mode when keys are empty/MOCK in PAPER mode
    """

    MIN_CONFIDENCE_SCORE: int = 78
    MAX_CATALYST_AGE_MINUTES: int = 120
    MAX_POLYMARKET_CATALYST_AGE_MINUTES: int = 180
    MIN_FRESH_PROBABILITY: float = 0.60
    MAX_BULL_TRAP_PROBABILITY: float = 0.45

    def __init__(
        self,
        llm_router: Optional[LLMRouterAdapter] = None,
        anomaly_repo: Optional[AnomalyRepositoryProtocol] = None,
        verification_repo: Optional[AIVerificationRepositoryProtocol] = None,
        trade_repo: Optional[TradeRepositoryProtocol] = None,
        execution_mode: Optional[ExecutionMode] = None,
        deepseek_api_key: Optional[str | SecretStr] = None,
        xai_api_key: Optional[str | SecretStr] = None,
        gemini_api_key: Optional[str | SecretStr] = None,
    ) -> None:
        self._router = llm_router
        self._anomaly_repo = anomaly_repo
        self._verification_repo = verification_repo
        self._trade_repo = trade_repo
        self._explicit_execution_mode = execution_mode
        self._deepseek_api_key = self._unwrap_secret(deepseek_api_key)
        self._xai_api_key = self._unwrap_secret(xai_api_key)
        self._gemini_api_key = self._unwrap_secret(gemini_api_key)

    @staticmethod
    def _unwrap_secret(val: Optional[str | SecretStr]) -> Optional[str]:
        if val is None:
            return None
        if isinstance(val, SecretStr):
            return val.get_secret_value()
        return str(val)

    def _resolve_keys_and_mode(self) -> tuple[ExecutionMode, str, str, str]:
        mode = self._explicit_execution_mode
        ds_key = self._deepseek_api_key
        xai_key = self._xai_api_key
        gem_key = self._gemini_api_key

        if self._router is not None:
            if ds_key is None and hasattr(self._router, "deepseek_api_key"):
                ds_key = self._unwrap_secret(getattr(self._router, "deepseek_api_key"))
            if xai_key is None and hasattr(self._router, "xai_api_key"):
                xai_key = self._unwrap_secret(getattr(self._router, "xai_api_key"))
            if gem_key is None and hasattr(self._router, "gemini_api_key"):
                gem_key = self._unwrap_secret(getattr(self._router, "gemini_api_key"))
            if mode is None and hasattr(self._router, "execution_mode"):
                mode = getattr(self._router, "execution_mode")

        resolved_mode = mode if mode is not None else ExecutionMode.PAPER
        ds_norm = (ds_key or "").strip()
        xai_norm = (xai_key or "").strip()
        gem_norm = (gem_key or "").strip()
        return resolved_mode, ds_norm, xai_norm, gem_norm

    @staticmethod
    def _is_key_active(key: str) -> bool:
        return bool(key) and key.upper() != "MOCK"

    def is_fallback_quant_only_mode(self) -> bool:
        """
        Returns True in PAPER mode when no live LLM router is configured,
        or no active Step 2A search key (`DEEPSEEK_API_KEY` or `XAI_API_KEY`) is set
        and keys are empty or explicitly `'MOCK'`.
        """
        if self._router is None:
            return True
        mode, ds_key, xai_key, gem_key = self._resolve_keys_and_mode()
        if mode != ExecutionMode.PAPER:
            return False
        if self._is_key_active(ds_key) or self._is_key_active(xai_key):
            return False
        if ds_key.upper() == "MOCK" or xai_key.upper() == "MOCK":
            return True
        return not self._is_key_active(gem_key)

    def should_use_gemini_decision(self) -> bool:
        """
        Returns True when GEMINI_API_KEY is configured (and not 'MOCK') and router supports
        `call_gemini_decision_step2b`.
        """
        if self._router is None or not hasattr(
            self._router, "call_gemini_decision_step2b"
        ):
            return False
        _, _, _, gem_key = self._resolve_keys_and_mode()
        return self._is_key_active(gem_key)

    @classmethod
    def score_gemini_decision(
        cls,
        anomaly: MarketAnomalyDTO,
        catalyst: CatalystExtractionDTO,
        decision: GeminiDecisionOutputDTO,
    ) -> AIVerificationResultDTO:
        """
        Dual-Track Gate 2 scoring for `gemini-decision-1`:
        - Track A (HYPERLIQUID): Quantitative Order-Flow Breakout + Minefield & Hazard Audit.
          Does NOT require `catalyst_found == True`; if a catalyst IS cited, verifies freshness
          (<= 120m) and verifiable URLs. Hard-vetoes if `is_hazard_or_trap`, `is_recycled_or_old_news`,
          `P(is_fresh_and_verifiable) < 0.60`, or `P(is_bull_trap_or_manipulation) >= 0.45`.
        - Track B (POLYMARKET): Strict Event Catalyst verification requiring `catalyst_found == True`,
          `0 <= age_in_minutes <= 180`, `len(verifiable_source_urls) >= 1`, `not is_recycled_or_old_news`,
          `not is_hazard_or_trap`, and `P(is_fresh_and_verifiable) >= 0.60`.
        - `red_team_penalty = round(P(is_bull_trap_or_manipulation) * 35)`
        - `final_confidence_score = max(0, bull_thesis_score - red_team_penalty)`
        """
        valid_urls = [u.strip() for u in catalyst.verifiable_source_urls if str(u).strip()]
        is_pm = anomaly.venue == VenueType.POLYMARKET
        max_age = (
            cls.MAX_POLYMARKET_CATALYST_AGE_MINUTES
            if is_pm
            else cls.MAX_CATALYST_AGE_MINUTES
        )

        flaws: List[str] = list(catalyst.bear_flaws_detected)
        if catalyst.is_hazard_or_trap:
            flaws.append(
                "Active hazard, exploit, delisting, unlock, or trap detected in Step 2A audit"
            )
        if catalyst.is_recycled_or_old_news:
            flaws.append("Catalyst flagged as recycled or old news")

        if is_pm:
            timestamps_verified = (
                decision.is_fresh_and_verifiable_prob >= cls.MIN_FRESH_PROBABILITY
                and catalyst.catalyst_found
                and (0 <= catalyst.age_in_minutes <= max_age)
                and (not catalyst.is_recycled_or_old_news)
                and (not catalyst.is_hazard_or_trap)
                and len(valid_urls) > 0
            )
            if not catalyst.catalyst_found:
                flaws.append("No verifiable catalyst found in last 180 minutes")
            if catalyst.age_in_minutes < 0:
                flaws.append("Invalid negative catalyst age_in_minutes")
            if catalyst.age_in_minutes > max_age:
                flaws.append(f"Catalyst age exceeds {max_age} minutes limit")
            if not valid_urls:
                flaws.append("No verifiable source URLs provided")
        else:
            # Track A (HYPERLIQUID): pure order-flow breakouts pass without news if minefield is clear
            if catalyst.catalyst_found:
                catalyst_meta_ok = (
                    (0 <= catalyst.age_in_minutes <= max_age)
                    and len(valid_urls) > 0
                )
                if catalyst.age_in_minutes < 0:
                    flaws.append("Invalid negative catalyst age_in_minutes")
                if catalyst.age_in_minutes > max_age:
                    flaws.append(f"Catalyst age exceeds {max_age} minutes limit")
                if not valid_urls:
                    flaws.append("No verifiable source URLs provided")
            else:
                catalyst_meta_ok = True

            timestamps_verified = (
                decision.is_fresh_and_verifiable_prob >= cls.MIN_FRESH_PROBABILITY
                and catalyst_meta_ok
                and (not catalyst.is_recycled_or_old_news)
                and (not catalyst.is_hazard_or_trap)
            )

        if decision.is_fresh_and_verifiable_prob < cls.MIN_FRESH_PROBABILITY:
            flaws.append(
                f"Gemini Decision freshness probability too low ({decision.is_fresh_and_verifiable_prob:.2f} < 0.60)"
            )
        if decision.is_bull_trap_or_manipulation_prob >= cls.MAX_BULL_TRAP_PROBABILITY:
            flaws.append(
                f"Gemini Decision bull-trap/manipulation risk triggered ({decision.is_bull_trap_or_manipulation_prob:.2f} >= 0.45)"
            )

        red_team_veto = (
            (not timestamps_verified)
            or (decision.is_bull_trap_or_manipulation_prob >= cls.MAX_BULL_TRAP_PROBABILITY)
            or catalyst.is_recycled_or_old_news
            or catalyst.is_hazard_or_trap
        )

        bull_score = min(100, max(0, round(decision.thesis_quality_score)))
        penalty = min(
            100, max(0, round(decision.is_bull_trap_or_manipulation_prob * 35.0))
        )
        final_score = max(0, bull_score - penalty)
        win_prob = min(1.0, max(0.0, round(decision.win_probability, 4)))

        return AIVerificationResultDTO(
            anomaly_id=anomaly.anomaly_id,
            primary_catalyst_summary=catalyst.primary_catalyst_summary,
            source_timestamps_verified=timestamps_verified,
            bull_thesis_score=bull_score,
            red_team_flaws_detected=flaws,
            red_team_veto=red_team_veto,
            red_team_penalty=penalty,
            estimated_win_probability=win_prob,
            final_confidence_score=final_score,
        )

    @staticmethod
    def build_fallback_quant_only_verification(
        anomaly: MarketAnomalyDTO,
    ) -> AIVerificationResultDTO:
        """
        Deterministically constructs an AIVerificationResultDTO from Gate 1
        microstructure metrics in FALLBACK_QUANT_ONLY mode ($0 LLM API spend).
        """
        bull_score = min(96, max(84, int(76 + anomaly.rvol_ratio * 3.0)))
        penalty = 4
        final_score = max(0, bull_score - penalty)

        if anomaly.venue == VenueType.POLYMARKET:
            p_yes = float(anomaly.current_price)
            if p_yes <= 0.50:
                win_prob = min(0.92, round(p_yes + 0.16, 4))
            else:
                win_prob = max(0.08, round(p_yes - 0.16, 4))
        else:
            win_prob = 0.68

        return AIVerificationResultDTO(
            anomaly_id=anomaly.anomaly_id,
            primary_catalyst_summary=(
                f"[FALLBACK_QUANT_ONLY] Deterministic Gate 1 microstructure pass for "
                f"{anomaly.symbol_or_market_id} (RVOL={anomaly.rvol_ratio:.2f}x, $0 API spend)"
            ),
            source_timestamps_verified=True,
            bull_thesis_score=bull_score,
            red_team_flaws_detected=[
                "FALLBACK_QUANT_ONLY mode active (API keys unset or MOCK in PAPER mode)"
            ],
            red_team_veto=False,
            red_team_penalty=penalty,
            estimated_win_probability=win_prob,
            final_confidence_score=final_score,
        )

    @classmethod
    def evaluate_step2a_hard_veto(
        cls,
        anomaly: MarketAnomalyDTO,
        catalyst: CatalystExtractionDTO,
        ai_latency_ms: Optional[int] = None,
    ) -> Optional[AIVerificationResultDTO]:
        """
        Dual-Track deterministic mandatory veto triggers immediately after Step 2A extraction:
        - Track A (HYPERLIQUID — Quantitative Order-Flow Breakout):
          Does NOT require `catalyst_found == True`. Short-circuits ONLY when an active
          hazard/manipulation is detected (`is_hazard_or_trap == True`) or stale/recycled news
          is actively trapping the breakout (`is_recycled_or_old_news == True`).
        - Track B (POLYMARKET — Event Catalyst):
          Strictly requires `catalyst_found == True`, `not is_recycled_or_old_news`,
          `not is_hazard_or_trap`, `0 <= age_in_minutes <= 180`, and `len(valid_urls) >= 1`.
        """
        valid_urls = [
            u.strip() for u in catalyst.verifiable_source_urls if str(u).strip()
        ]
        veto_reasons: List[str] = []

        if anomaly.venue == VenueType.POLYMARKET:
            if not catalyst.catalyst_found:
                veto_reasons.append("No verifiable catalyst found in last 180 minutes")
            if catalyst.is_recycled_or_old_news:
                veto_reasons.append("Catalyst flagged as recycled or old news")
            if catalyst.is_hazard_or_trap:
                veto_reasons.append(
                    "Active hazard or manipulation trap detected in Step 2A audit"
                )
            if catalyst.age_in_minutes < 0:
                veto_reasons.append("Invalid negative catalyst age_in_minutes")
            elif catalyst.age_in_minutes > cls.MAX_POLYMARKET_CATALYST_AGE_MINUTES:
                veto_reasons.append(
                    f"Catalyst age exceeds {cls.MAX_POLYMARKET_CATALYST_AGE_MINUTES} minutes limit"
                )
            if len(valid_urls) == 0:
                veto_reasons.append("No verifiable source URLs provided")
        else:
            # Track A (HYPERLIQUID): Minefield & Hazard Audit — allow catalyst-free breakouts!
            if catalyst.is_hazard_or_trap:
                veto_reasons.append(
                    "Active hazard, exploit, delisting, unlock, or manipulation trap detected in Step 2A minefield audit"
                )
            if catalyst.is_recycled_or_old_news:
                veto_reasons.append("Catalyst flagged as recycled or old news")
            if catalyst.catalyst_found and catalyst.age_in_minutes < 0:
                veto_reasons.append("Invalid negative catalyst age_in_minutes")

        if not veto_reasons:
            return None

        flaws: List[str] = list(catalyst.bear_flaws_detected)
        for reason in veto_reasons:
            if reason not in flaws:
                flaws.append(reason)

        summary = (
            catalyst.primary_catalyst_summary.strip()
            if catalyst.primary_catalyst_summary
            and catalyst.primary_catalyst_summary.strip()
            else f"[VETO] Step 2A hard-veto short-circuit: {veto_reasons[0]}"
        )
        return AIVerificationResultDTO(
            anomaly_id=anomaly.anomaly_id,
            primary_catalyst_summary=summary,
            source_timestamps_verified=False,
            bull_thesis_score=0,
            red_team_flaws_detected=flaws,
            red_team_veto=True,
            red_team_penalty=100,
            estimated_win_probability=0.0,
            final_confidence_score=0,
            ai_latency_ms=ai_latency_ms,
        )

    @staticmethod
    def build_fail_closed_veto(
        anomaly: MarketAnomalyDTO,
        reason: str,
    ) -> AIVerificationResultDTO:
        return AIVerificationResultDTO(
            anomaly_id=anomaly.anomaly_id,
            primary_catalyst_summary=f"[VETO] Gate 2 fail-closed: {reason}",
            source_timestamps_verified=False,
            bull_thesis_score=0,
            red_team_flaws_detected=[reason],
            red_team_veto=True,
            red_team_penalty=100,
            estimated_win_probability=0.0,
            final_confidence_score=0,
        )

    @staticmethod
    def enforce_adversarial_scoring_rules(
        anomaly: MarketAnomalyDTO,
        catalyst: CatalystExtractionDTO,
        raw_result: AIVerificationResultDTO,
    ) -> AIVerificationResultDTO:
        """
        Enforces Dual-Track Gate 2 rules when using Step 2B Prosecutor fallback
        (DeepSeek V4.1 Flash or legacy Grok-4.7):
        - Track A (HYPERLIQUID): Clean order-flow breakouts with no active hazard/trap do not
          require `catalyst_found == True`.
        - Track B (POLYMARKET): Strictly requires fresh verifiable catalyst (<= 180m + URLs).
        """
        valid_urls = [u.strip() for u in catalyst.verifiable_source_urls if str(u).strip()]
        is_pm = anomaly.venue == VenueType.POLYMARKET
        max_age = (
            Gate2AIVerifier.MAX_POLYMARKET_CATALYST_AGE_MINUTES
            if is_pm
            else Gate2AIVerifier.MAX_CATALYST_AGE_MINUTES
        )

        flaws = list(raw_result.red_team_flaws_detected)
        for bear_flaw in catalyst.bear_flaws_detected:
            if bear_flaw not in flaws:
                flaws.append(bear_flaw)
        veto = raw_result.red_team_veto

        if catalyst.is_hazard_or_trap:
            veto = True
            msg = "Active hazard, exploit, delisting, unlock, or trap detected in Step 2A audit"
            if msg not in flaws:
                flaws.append(msg)

        if catalyst.is_recycled_or_old_news:
            veto = True
            if "Catalyst flagged as recycled or old news" not in flaws:
                flaws.append("Catalyst flagged as recycled or old news")

        if is_pm:
            timestamps_verified = (
                raw_result.source_timestamps_verified
                and catalyst.catalyst_found
                and (0 <= catalyst.age_in_minutes <= max_age)
                and (not catalyst.is_recycled_or_old_news)
                and (not catalyst.is_hazard_or_trap)
                and len(valid_urls) > 0
            )
            if not catalyst.catalyst_found:
                veto = True
                if "No verifiable catalyst found in last 180 minutes" not in flaws:
                    flaws.append("No verifiable catalyst found in last 180 minutes")
            if catalyst.age_in_minutes < 0:
                veto = True
                if "Invalid negative catalyst age_in_minutes" not in flaws:
                    flaws.append("Invalid negative catalyst age_in_minutes")
            if catalyst.age_in_minutes > max_age:
                veto = True
                msg = f"Catalyst age exceeds {max_age} minutes limit"
                if msg not in flaws:
                    flaws.append(msg)
            if not valid_urls:
                veto = True
                if "No verifiable source URLs provided" not in flaws:
                    flaws.append("No verifiable source URLs provided")
        else:
            if catalyst.catalyst_found:
                catalyst_meta_ok = (
                    (0 <= catalyst.age_in_minutes <= max_age)
                    and len(valid_urls) > 0
                )
                if catalyst.age_in_minutes < 0:
                    veto = True
                    if "Invalid negative catalyst age_in_minutes" not in flaws:
                        flaws.append("Invalid negative catalyst age_in_minutes")
                if catalyst.age_in_minutes > max_age:
                    veto = True
                    msg = f"Catalyst age exceeds {max_age} minutes limit"
                    if msg not in flaws:
                        flaws.append(msg)
                if not valid_urls:
                    veto = True
                    if "No verifiable source URLs provided" not in flaws:
                        flaws.append("No verifiable source URLs provided")
            else:
                catalyst_meta_ok = True

            timestamps_verified = (
                raw_result.source_timestamps_verified
                and catalyst_meta_ok
                and (not catalyst.is_recycled_or_old_news)
                and (not catalyst.is_hazard_or_trap)
            )

        if not timestamps_verified:
            veto = True

        computed_final_score = max(
            0, raw_result.bull_thesis_score - raw_result.red_team_penalty
        )

        return AIVerificationResultDTO(
            anomaly_id=anomaly.anomaly_id,
            primary_catalyst_summary=raw_result.primary_catalyst_summary
            or catalyst.primary_catalyst_summary,
            source_timestamps_verified=timestamps_verified,
            bull_thesis_score=raw_result.bull_thesis_score,
            red_team_flaws_detected=flaws,
            red_team_veto=veto,
            red_team_penalty=raw_result.red_team_penalty,
            estimated_win_probability=raw_result.estimated_win_probability,
            final_confidence_score=computed_final_score,
        )

    @classmethod
    def passes_gate2(cls, verification: AIVerificationResultDTO) -> bool:
        """
        Pass Criteria (Section 6.3):
        red_team_veto == False AND S_final >= 78.
        """
        return (
            not verification.red_team_veto
            and verification.final_confidence_score >= cls.MIN_CONFIDENCE_SCORE
        )

    @staticmethod
    def _build_audit_envelope_json(
        provider: str,
        verification: AIVerificationResultDTO,
        catalyst: Optional[CatalystExtractionDTO] = None,
        gemini_decision: Optional[GeminiDecisionOutputDTO] = None,
        error_detail: Optional[str] = None,
        ai_latency_ms: Optional[int] = None,
        step2a_latency_ms: Optional[int] = None,
        step2b_latency_ms: Optional[int] = None,
    ) -> str:
        envelope: Dict[str, Any] = verification.model_dump(mode="json")
        envelope["step2b_provider"] = provider
        if ai_latency_ms is not None:
            envelope["ai_latency_ms"] = int(ai_latency_ms)
        if step2a_latency_ms is not None:
            envelope["step2a_latency_ms"] = int(step2a_latency_ms)
        if step2b_latency_ms is not None:
            envelope["step2b_latency_ms"] = int(step2b_latency_ms)
        if catalyst is not None:
            envelope["step2a_catalyst"] = catalyst.model_dump(mode="json")
        if gemini_decision is not None:
            envelope["gemini_decision_1"] = gemini_decision.model_dump(mode="json")
        if error_detail is not None:
            envelope["error_detail"] = error_detail
        return json.dumps(envelope, sort_keys=True)

    async def verify_anomaly(
        self,
        anomaly: MarketAnomalyDTO,
    ) -> tuple[AIVerificationResultDTO, bool]:
        """
        Executes Step 2A and Step 2B sequentially with fail-closed attempt recording:
        - Fallback (b): FALLBACK_QUANT_ONLY if both keys are empty or XAI_API_KEY=='MOCK' in PAPER mode.
        - Primary: Step 2A (grok-4.7) -> Step 2B (gemini-decision-1) if GEMINI_API_KEY is set,
          with automatic runtime fallback to grok-4.7 Step 2B if Gemini fails.
        - Fallback (a): Step 2A (grok-4.7) -> Step 2B (grok-4.7) if GEMINI_API_KEY is empty/MOCK.
        - Fail-closed: Never fabricates synthetic catalysts when XAI_API_KEY is missing.
        """
        eval_now = anomaly.timestamp_utc or datetime.now(timezone.utc)
        if self._anomaly_repo is not None:
            await self._anomaly_repo.save_anomaly(anomaly, passed_gate2=False)

        if self.is_fallback_quant_only_mode():
            validated = self.build_fallback_quant_only_verification(anomaly).model_copy(
                update={"ai_latency_ms": 0}
            )
            synthetic_catalyst = CatalystExtractionDTO(
                catalyst_found=True,
                primary_catalyst_summary=validated.primary_catalyst_summary,
                bull_arguments=[
                    f"Gate 1 RVOL={anomaly.rvol_ratio:.2f}x microstructure confirmation"
                ],
                bear_flaws_detected=list(validated.red_team_flaws_detected),
                audit_reasoning_trace=(
                    "FALLBACK_QUANT_ONLY mode active in PAPER trading ($0 API spend)."
                ),
                earliest_post_timestamp_utc=anomaly.timestamp_utc.isoformat(),
                age_in_minutes=5,
                verifiable_source_urls=["https://bolt.local/fallback-quant-only"],
                is_recycled_or_old_news=False,
            )
            raw_json = self._build_audit_envelope_json(
                provider="FALLBACK_QUANT_ONLY",
                verification=validated,
                catalyst=synthetic_catalyst,
                ai_latency_ms=0,
            )
            passed = self.passes_gate2(validated)
            if self._verification_repo is not None:
                await self._verification_repo.save_verification(
                    verification=validated,
                    raw_json_response=raw_json,
                    is_paid_call=False,
                    status="COMPLETED",
                    evaluated_at_utc=eval_now,
                    ai_latency_ms=0,
                )
            if self._anomaly_repo is not None and passed:
                await self._anomaly_repo.mark_passed_gate2(
                    anomaly.anomaly_id, passed=True
                )
            logger.info(
                "[INFO] Gate 2 FALLBACK_QUANT_ONLY for %s (%s): score=%d prob=%.2f",
                anomaly.symbol_or_market_id,
                anomaly.anomaly_id,
                validated.final_confidence_score,
                validated.estimated_win_probability,
            )
            return validated, passed

        assert self._router is not None
        _, ds_key, xai_key, _ = self._resolve_keys_and_mode()

        # Never fabricate a synthetic catalyst when neither DEEPSEEK_API_KEY nor XAI_API_KEY is active
        if not (self._is_key_active(ds_key) or self._is_key_active(xai_key)):
            reason = (
                "DEEPSEEK_API_KEY and XAI_API_KEY missing or inactive; "
                "refusing synthetic catalyst fabrication"
            )
            vetoed = self.build_fail_closed_veto(anomaly, reason).model_copy(
                update={"ai_latency_ms": 0}
            )
            raw_json = self._build_audit_envelope_json(
                provider="FAIL_CLOSED_CONFIG",
                verification=vetoed,
                error_detail=reason,
                ai_latency_ms=0,
            )
            if self._verification_repo is not None:
                await self._verification_repo.save_verification(
                    verification=vetoed,
                    raw_json_response=raw_json,
                    is_paid_call=False,
                    status="FAILED_CONFIG",
                    evaluated_at_utc=eval_now,
                    ai_latency_ms=0,
                )
            logger.warning(
                "[VETO] Gate 2 fail-closed for %s (%s): %s",
                anomaly.symbol_or_market_id,
                anomaly.anomaly_id,
                reason,
            )
            return vetoed, False

        # Record paid attempt BEFORE dispatching any HTTP call so failures count toward cooldown & 24h cap
        if self._verification_repo is not None:
            await self._verification_repo.record_evaluation_attempt(
                anomaly_id=anomaly.anomaly_id,
                is_paid_call=True,
                evaluated_at_utc=eval_now,
            )

        recent_trades_memory: Optional[str] = None
        if self._trade_repo is not None and hasattr(
            self._trade_repo, "get_recent_closed_trades_summary"
        ):
            try:
                summary = await self._trade_repo.get_recent_closed_trades_summary(limit=5)
                formatted_mem = format_recent_closed_trades_memory(
                    summary, max_chars=RECENT_CLOSED_TRADES_MEMORY_MAX_CHARS
                )
                if formatted_mem:
                    recent_trades_memory = formatted_mem
            except Exception as mem_exc:
                logger.warning(
                    "[WARN] Failed to load episodic closed-trades memory (continuing): %s",
                    mem_exc,
                )

        t_total_start = time.perf_counter()
        t_2a_start = time.perf_counter()
        step2a_latency_ms: int = 0
        step2b_latency_ms: int = 0

        try:
            extract_fn = self._router.extract_catalyst_step2a
            try:
                sig = inspect.signature(extract_fn)
                accepts_memory = "recent_trades_memory" in sig.parameters or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD
                    for p in sig.parameters.values()
                )
            except (TypeError, ValueError):
                accepts_memory = False

            if accepts_memory:
                catalyst = await extract_fn(
                    anomaly, recent_trades_memory=recent_trades_memory
                )
            else:
                catalyst = await extract_fn(anomaly)
            router_2a_ms = getattr(self._router, "last_step2a_latency_ms", None)
            step2a_latency_ms = (
                int(router_2a_ms)
                if isinstance(router_2a_ms, int)
                else max(0, int(round((time.perf_counter() - t_2a_start) * 1000.0)))
            )
        except Exception as exc:
            total_latency_ms = max(
                0, int(round((time.perf_counter() - t_total_start) * 1000.0))
            )
            step2a_label = getattr(self._router, "active_step2a_model", "step2a")
            err_msg = f"Step 2A ({step2a_label}) extraction failed: {type(exc).__name__}: {exc}"
            vetoed = self.build_fail_closed_veto(anomaly, err_msg).model_copy(
                update={"ai_latency_ms": total_latency_ms}
            )
            raw_json = self._build_audit_envelope_json(
                provider=f"{step2a_label}-step2a-error",
                verification=vetoed,
                error_detail=err_msg,
                ai_latency_ms=total_latency_ms,
                step2a_latency_ms=total_latency_ms,
            )
            if self._verification_repo is not None:
                await self._verification_repo.save_verification(
                    verification=vetoed,
                    raw_json_response=raw_json,
                    is_paid_call=True,
                    status="FAILED_STEP2A",
                    evaluated_at_utc=eval_now,
                    ai_latency_ms=total_latency_ms,
                )
            logger.warning(
                "[VETO] Gate 2 Step 2A failed for %s (%s) latency_ms=%d: %s",
                anomaly.symbol_or_market_id,
                anomaly.anomaly_id,
                total_latency_ms,
                err_msg,
            )
            return vetoed, False

        short_circuit_veto = self.evaluate_step2a_hard_veto(
            anomaly=anomaly,
            catalyst=catalyst,
            ai_latency_ms=max(
                step2a_latency_ms,
                int(round((time.perf_counter() - t_total_start) * 1000.0)),
            ),
        )
        if short_circuit_veto is not None:
            sc_latency_ms = (
                short_circuit_veto.ai_latency_ms
                if short_circuit_veto.ai_latency_ms is not None
                else step2a_latency_ms
            )
            raw_json = self._build_audit_envelope_json(
                provider="step2a-short-circuit",
                verification=short_circuit_veto,
                catalyst=catalyst,
                ai_latency_ms=sc_latency_ms,
                step2a_latency_ms=step2a_latency_ms,
                step2b_latency_ms=0,
            )
            if self._verification_repo is not None:
                await self._verification_repo.save_verification(
                    verification=short_circuit_veto,
                    raw_json_response=raw_json,
                    is_paid_call=True,
                    status="COMPLETED",
                    evaluated_at_utc=eval_now,
                    ai_latency_ms=sc_latency_ms,
                )
            logger.info(
                "[VETO] Gate 2 Step 2A short-circuit for %s (%s): latency_ms=%d flaws=%s",
                anomaly.symbol_or_market_id,
                anomaly.anomaly_id,
                sc_latency_ms,
                short_circuit_veto.red_team_flaws_detected,
            )
            return short_circuit_veto, False

        validated: Optional[AIVerificationResultDTO] = None
        raw_json = ""
        t_2b_start = time.perf_counter()

        if self.should_use_gemini_decision():
            try:
                gemini_decision = await self._router.call_gemini_decision_step2b(
                    anomaly=anomaly,
                    catalyst=catalyst,
                )
                router_2b_ms = getattr(self._router, "last_step2b_latency_ms", None)
                step2b_latency_ms = (
                    int(router_2b_ms)
                    if isinstance(router_2b_ms, int)
                    else max(0, int(round((time.perf_counter() - t_2b_start) * 1000.0)))
                )
                total_latency_ms = max(
                    step2a_latency_ms + step2b_latency_ms,
                    int(round((time.perf_counter() - t_total_start) * 1000.0)),
                )
                validated = self.score_gemini_decision(
                    anomaly=anomaly,
                    catalyst=catalyst,
                    decision=gemini_decision,
                ).model_copy(update={"ai_latency_ms": total_latency_ms})
                raw_json = self._build_audit_envelope_json(
                    provider="gemini-decision-1",
                    verification=validated,
                    catalyst=catalyst,
                    gemini_decision=gemini_decision,
                    ai_latency_ms=total_latency_ms,
                    step2a_latency_ms=step2a_latency_ms,
                    step2b_latency_ms=step2b_latency_ms,
                )
            except Exception as gem_exc:
                fb_provider = getattr(
                    self._router, "active_step2b_fallback_provider", "deepseek-flash"
                )
                logger.warning(
                    "[WARN] Gate 2 Step 2B gemini-decision-1 failed for %s (%s); "
                    "falling back to %s Prosecutor: %s",
                    anomaly.symbol_or_market_id,
                    anomaly.anomaly_id,
                    fb_provider,
                    gem_exc,
                )

        if validated is None:
            try:
                raw_verification, _ = await self._router.run_red_team_step2b(
                    anomaly=anomaly,
                    catalyst=catalyst,
                )
                router_2b_ms = getattr(self._router, "last_step2b_latency_ms", None)
                step2b_latency_ms = (
                    int(router_2b_ms)
                    if isinstance(router_2b_ms, int)
                    else max(0, int(round((time.perf_counter() - t_2b_start) * 1000.0)))
                )
                total_latency_ms = max(
                    step2a_latency_ms + step2b_latency_ms,
                    int(round((time.perf_counter() - t_total_start) * 1000.0)),
                )
                validated = self.enforce_adversarial_scoring_rules(
                    anomaly=anomaly,
                    catalyst=catalyst,
                    raw_result=raw_verification,
                ).model_copy(update={"ai_latency_ms": total_latency_ms})
                fb_provider = getattr(
                    self._router, "active_step2b_fallback_provider", "deepseek-flash"
                )
                raw_json = self._build_audit_envelope_json(
                    provider=fb_provider,
                    verification=validated,
                    catalyst=catalyst,
                    ai_latency_ms=total_latency_ms,
                    step2a_latency_ms=step2a_latency_ms,
                    step2b_latency_ms=step2b_latency_ms,
                )
            except Exception as exc:
                total_latency_ms = max(
                    0, int(round((time.perf_counter() - t_total_start) * 1000.0))
                )
                err_msg = f"Step 2B verification failed: {type(exc).__name__}: {exc}"
                vetoed = self.build_fail_closed_veto(anomaly, err_msg).model_copy(
                    update={"ai_latency_ms": total_latency_ms}
                )
                raw_json = self._build_audit_envelope_json(
                    provider="step2b-error",
                    verification=vetoed,
                    catalyst=catalyst,
                    error_detail=err_msg,
                    ai_latency_ms=total_latency_ms,
                    step2a_latency_ms=step2a_latency_ms,
                    step2b_latency_ms=max(0, total_latency_ms - step2a_latency_ms),
                )
                if self._verification_repo is not None:
                    await self._verification_repo.save_verification(
                        verification=vetoed,
                        raw_json_response=raw_json,
                        is_paid_call=True,
                        status="FAILED_STEP2B",
                        evaluated_at_utc=eval_now,
                        ai_latency_ms=total_latency_ms,
                    )
                logger.warning(
                    "[VETO] Gate 2 Step 2B failed for %s (%s) latency_ms=%d: %s",
                    anomaly.symbol_or_market_id,
                    anomaly.anomaly_id,
                    total_latency_ms,
                    err_msg,
                )
                return vetoed, False

        passed = self.passes_gate2(validated)

        if self._verification_repo is not None:
            await self._verification_repo.save_verification(
                verification=validated,
                raw_json_response=raw_json,
                is_paid_call=True,
                status="COMPLETED",
                evaluated_at_utc=eval_now,
                ai_latency_ms=validated.ai_latency_ms,
            )
        if self._anomaly_repo is not None and passed:
            await self._anomaly_repo.mark_passed_gate2(anomaly.anomaly_id, passed=True)

        if passed:
            logger.info(
                "[INFO] Gate 2 PASSED for %s (%s): score=%d prob=%.2f latency_ms=%s",
                anomaly.symbol_or_market_id,
                anomaly.anomaly_id,
                validated.final_confidence_score,
                validated.estimated_win_probability,
                validated.ai_latency_ms,
            )
        else:
            logger.info(
                "[VETO] Gate 2 REJECTED %s (%s): veto=%s score=%d latency_ms=%s flaws=%s",
                anomaly.symbol_or_market_id,
                anomaly.anomaly_id,
                validated.red_team_veto,
                validated.final_confidence_score,
                validated.ai_latency_ms,
                validated.red_team_flaws_detected,
            )

        return validated, passed
