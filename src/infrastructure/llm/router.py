import asyncio
import json
import logging
import math
import re
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence
from urllib.parse import urlparse
import httpx

from src.config.settings import Settings, redact_secrets
from src.domain.dtos import (
    AIVerificationResultDTO,
    CatalystExtractionDTO,
    GeminiDecisionOutputDTO,
    MarketAnomalyDTO,
)
from src.domain.enums import ExecutionMode
from src.domain.interfaces import LLMRouterAdapter
from src.infrastructure.llm.prompts import (
    STEP2A_JSON_SCHEMA,
    STEP2A_SYSTEM_PROMPT,
    STEP2B_JSON_SCHEMA,
    THESIS_QUALITY_RUBRIC_ANCHORS,
    build_ai_radar_system_prompt,
    build_ai_radar_user_prompt,
    build_gemini_decision_questions,
    build_step2a_system_prompt,
    build_step2a_user_prompt,
    build_step2b_masked_user_payload,
    build_step2b_system_prompt,
)

logger = logging.getLogger(__name__)

_RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
_MAX_RETRY_AFTER_SEC = 30.0
_THINK_BLOCK_RE = re.compile(r"(?is)<think>(.*?)</think>")


class XAIResponsesRouter(LLMRouterAdapter):
    """
    Hybrid AI router supporting:
    - Step 2A: xAI Grok-4.7 Responses API (`POST https://api.x.ai/v1/responses`) with live `x_search` & `web_search`
    - Step 2B (Primary): Google Gemini Decision 1 (`POST https://generativelanguage.googleapis.com/v1beta/decisions`)
    - Step 2B (Fallback): xAI Grok-4.7 Red-Team Prosecutor (`effort="high"` or `"xhigh"`, tools disabled)
    Strictly implements @docs/xai_grok_api.md and @docs/gemini_decision_api.md.
    """

    def __init__(
        self,
        settings: Settings,
        http_client: Optional[httpx.AsyncClient] = None,
        max_retries: int = 3,
        base_backoff_sec: float = 0.5,
    ) -> None:
        self._settings = settings
        self._external_client = http_client is not None
        self._client = http_client or httpx.AsyncClient(
            timeout=httpx.Timeout(180.0, connect=10.0),
        )
        self._max_retries = max_retries
        self._base_backoff_sec = base_backoff_sec
        self.last_step2a_latency_ms: Optional[int] = None
        self.last_step2b_latency_ms: Optional[int] = None

    @property
    def deepseek_api_key(self) -> str:
        return self._settings.get_deepseek_api_key()

    @property
    def xai_api_key(self) -> str:
        return self._settings.get_xai_api_key()

    @property
    def gemini_api_key(self) -> str:
        return self._settings.get_gemini_api_key()

    @property
    def execution_mode(self) -> ExecutionMode:
        return self._settings.execution_mode

    @property
    def active_step2b_fallback_provider(self) -> str:
        return self._settings.xai_model

    async def close(self) -> None:
        if not self._external_client:
            await self._client.aclose()

    def _xai_headers(self) -> Dict[str, str]:
        return {
            "Authorization": f"Bearer {self._settings.get_xai_api_key()}",
            "Content-Type": "application/json",
        }

    def _gemini_headers(self) -> Dict[str, str]:
        return {
            "x-goog-api-key": self._settings.get_gemini_api_key(),
            "Content-Type": "application/json",
        }

    @staticmethod
    def _strip_markdown_fences(raw_text: str) -> str:
        text = raw_text.strip()
        if text.startswith("```"):
            lines = text.splitlines()
            if lines and lines[0].startswith("```"):
                lines = lines[1:]
            if lines and lines[-1].strip() == "```":
                lines = lines[:-1]
            return "\n".join(lines).strip()
        return text

    @classmethod
    def extract_output_text(cls, response_json: Dict[str, Any]) -> str:
        """
        Extracts structured JSON text across `output_text` or all `output[].content`
        blocks from xAI Responses API payloads per Section 4 of @docs/xai_grok_api.md.
        """
        top_level_text = response_json.get("output_text")
        if isinstance(top_level_text, str) and top_level_text.strip():
            return cls._strip_markdown_fences(top_level_text)

        output_items = response_json.get("output")
        if isinstance(output_items, list):
            collected_blocks: list[str] = []
            for item in output_items:
                if not isinstance(item, dict) or item.get("type") != "message":
                    continue
                content_list = item.get("content")
                if not isinstance(content_list, list):
                    continue
                for block in content_list:
                    if not isinstance(block, dict):
                        continue
                    block_type = block.get("type")
                    text_val = block.get("text")
                    if (
                        isinstance(text_val, str)
                        and text_val.strip()
                        and block_type in (None, "output_text", "text")
                    ):
                        cleaned = cls._strip_markdown_fences(text_val)
                        # Prefer the first block that parses as valid JSON object
                        try:
                            parsed = json.loads(cleaned)
                            if isinstance(parsed, dict):
                                return cleaned
                        except ValueError:
                            collected_blocks.append(cleaned)
            if collected_blocks:
                return collected_blocks[-1]

        raise ValueError("[ERROR] Could not extract output text from xAI Responses payload")

    @staticmethod
    def _parse_retry_after(response: httpx.Response, default_wait: float) -> float:
        raw_hdr = response.headers.get("Retry-After")
        if raw_hdr:
            try:
                sec = float(raw_hdr.strip())
                if math.isfinite(sec) and sec > 0.0:
                    return min(_MAX_RETRY_AFTER_SEC, sec)
            except ValueError:
                pass
        return default_wait

    async def _post_json(
        self,
        url: str,
        headers: Dict[str, str],
        payload: Dict[str, Any],
        provider_label: str,
    ) -> Dict[str, Any]:
        last_exc: Optional[Exception] = None
        secrets = self._settings.iter_secret_values()

        for attempt in range(self._max_retries):
            try:
                response = await self._client.post(
                    url,
                    headers=headers,
                    json=payload,
                )
                response.raise_for_status()
                data = response.json()
                if not isinstance(data, dict):
                    raise ValueError(f"[ERROR] {provider_label} response JSON is not an object")
                return data
            except httpx.HTTPStatusError as exc:
                last_exc = exc
                status_code = exc.response.status_code
                body_snippet = (exc.response.text or "")[:500].strip()
                raw_err = (
                    f"HTTPStatusError {status_code}: {exc} | body={body_snippet}"
                    if body_snippet
                    else f"HTTPStatusError {status_code}: {exc}"
                )
                err_detail = redact_secrets(raw_err, extra_secrets=secrets)
                # Never retry deterministic 4xx client/auth/schema errors (except 429)
                if status_code not in _RETRYABLE_STATUS_CODES:
                    logger.warning(
                        "[WARN] %s non-retryable HTTP %d error: %s",
                        provider_label,
                        status_code,
                        err_detail,
                    )
                    raise RuntimeError(
                        f"[ERROR] {provider_label} API failed with non-retryable HTTP {status_code}: {err_detail}"
                    ) from exc

                wait_sec = self._parse_retry_after(
                    exc.response, self._base_backoff_sec * (2**attempt)
                )
                logger.warning(
                    "[WARN] %s API HTTP %d (attempt %d/%d, retry in %.2fs): %s",
                    provider_label,
                    status_code,
                    attempt + 1,
                    self._max_retries,
                    wait_sec,
                    err_detail,
                )
                if attempt + 1 < self._max_retries:
                    await asyncio.sleep(wait_sec)
            except httpx.ReadTimeout as exc:
                # Do NOT retry post-transmit ReadTimeout to avoid double-billing LLM providers
                err_detail = redact_secrets(f"ReadTimeout: {exc}", extra_secrets=secrets)
                logger.warning(
                    "[WARN] %s API read timeout (not retrying to prevent duplicate billing): %s",
                    provider_label,
                    err_detail,
                )
                raise RuntimeError(
                    f"[ERROR] {provider_label} API read timeout: {err_detail}"
                ) from exc
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
                last_exc = exc
                wait_sec = self._base_backoff_sec * (2**attempt)
                err_detail = redact_secrets(
                    f"{type(exc).__name__}: {exc}", extra_secrets=secrets
                )
                logger.warning(
                    "[WARN] %s API transient network error (attempt %d/%d): %s",
                    provider_label,
                    attempt + 1,
                    self._max_retries,
                    err_detail,
                )
                if attempt + 1 < self._max_retries:
                    await asyncio.sleep(wait_sec)
            except (httpx.HTTPError, ValueError) as exc:
                err_detail = redact_secrets(
                    f"{type(exc).__name__}: {exc}", extra_secrets=secrets
                )
                raise RuntimeError(
                    f"[ERROR] {provider_label} API failed: {err_detail}"
                ) from exc

        err_final = redact_secrets(
            f"{type(last_exc).__name__}: {last_exc}"
            if last_exc and str(last_exc)
            else repr(last_exc),
            extra_secrets=secrets,
        )
        raise RuntimeError(
            f"[ERROR] {provider_label} API failed after {self._max_retries} attempts: {err_final}"
        )

    @staticmethod
    def build_step2a_request_payload(
        anomaly: MarketAnomalyDTO,
        model: str = "grok-4.7",
        effort: str = "low",
        recent_trades_memory: Optional[str] = None,
    ) -> Dict[str, Any]:
        return {
            "model": model,
            "reasoning": {"effort": effort},
            "tools": [
                {"type": "x_search"},
                {"type": "web_search"},
            ],
            "input": [
                {"role": "system", "content": STEP2A_SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": build_step2a_user_prompt(
                        anomaly, recent_trades_memory=recent_trades_memory
                    ),
                },
            ],
            "text": {
                "format": {
                    "type": "json_schema",
                    "name": "catalyst_extraction_output",
                    "strict": True,
                    "schema": STEP2A_JSON_SCHEMA,
                }
            },
        }

    @staticmethod
    def build_step2b_request_payload(
        anomaly: MarketAnomalyDTO,
        catalyst: CatalystExtractionDTO,
        model: str = "grok-4.7",
        effort: str = "medium",
    ) -> Dict[str, Any]:
        masked_user_content = build_step2b_masked_user_payload(anomaly, catalyst)
        return {
            "model": model,
            "reasoning": {"effort": effort},
            "input": [
                {"role": "system", "content": build_step2b_system_prompt(anomaly.venue)},
                {"role": "user", "content": masked_user_content},
            ],
            "text": {
                "format": {
                    "type": "json_schema",
                    "name": "ai_verification_result",
                    "strict": True,
                    "schema": STEP2B_JSON_SCHEMA,
                }
            },
        }

    @staticmethod
    def build_gemini_decision_request_payload(
        anomaly: MarketAnomalyDTO,
        catalyst: CatalystExtractionDTO,
        model: str = "gemini-decision-1",
    ) -> Dict[str, Any]:
        """
        Builds the exact Step 2B request payload for Google's `POST /v1beta/decisions`
        endpoint with price-masked Gate 1 metrics, untrusted-data framing, and venue-specific questions.
        """
        combined_dossier = build_step2b_masked_user_payload(anomaly, catalyst)
        return {
            "model": model,
            "input": combined_dossier,
            "questions": build_gemini_decision_questions(anomaly.venue),
        }

    @staticmethod
    def _coerce_finite_float(val: Any) -> Optional[float]:
        if val is None or isinstance(val, bool):
            return None
        if isinstance(val, (int, float)):
            fval = float(val)
            return fval if math.isfinite(fval) else None
        if isinstance(val, str):
            stripped = val.strip()
            if not stripped:
                return None
            try:
                fval = float(stripped)
                return fval if math.isfinite(fval) else None
            except ValueError:
                return None
        return None

    @classmethod
    def _extract_numeric_answer(
        cls,
        container: Dict[str, Any],
        key: str,
        default: Optional[float] = None,
    ) -> float:
        raw = container.get(key)
        if raw is None:
            if default is not None:
                return default
            raise ValueError(f"[ERROR] Missing required gemini-decision-1 answer key: {key}")

        direct = cls._coerce_finite_float(raw)
        if direct is not None:
            return direct

        if isinstance(raw, dict):
            for field_name in (
                "noul",
                "probability",
                "score",
                "expected_score",
                "value",
                "yes_probability",
                "answer",
            ):
                parsed = cls._coerce_finite_float(raw.get(field_name))
                if parsed is not None:
                    return parsed

            dist = raw.get("distribution") or raw.get("probabilities")
            if isinstance(dist, dict) and dist:
                total_w = 0.0
                weighted_sum = 0.0
                for k, p in dist.items():
                    anchor = cls._coerce_finite_float(k)
                    prob = cls._coerce_finite_float(p)
                    if anchor is None or prob is None or prob < 0.0:
                        continue
                    weighted_sum += anchor * prob
                    total_w += prob
                if total_w > 0.0 and math.isfinite(weighted_sum):
                    return weighted_sum / total_w

        if default is not None:
            return default
        raise ValueError(
            f"[ERROR] Invalid or non-finite gemini-decision-1 value for key '{key}': {raw!r}"
        )

    @classmethod
    def _extract_rubric_score_0_to_100(
        cls,
        container: Dict[str, Any],
        key: str = "thesis_quality_rubric",
    ) -> float:
        """
        Extracts and normalizes the `thesis_quality_rubric` answer onto BOLT's [0, 100] scale:
        - Live `/v1beta/decisions` `score` answers return 0-indexed `probabilities` (`"0".."4"`)
          and `score` in `[0.0, 4.0]`; maps level probabilities onto `THESIS_QUALITY_RUBRIC_ANCHORS`
          `(20.0, 40.0, 60.0, 80.0, 95.0)` (or piecewise-linearly interpolates `score` if only
          `score` + `type=="score"`/`legend` is present).
        - Direct 0-100 scalar/dict mocks (`{"score": 88.0}`) pass through unchanged.
        """
        raw = container.get(key)
        if raw is None:
            raise ValueError(f"[ERROR] Missing required gemini-decision-1 answer key: {key}")

        direct = cls._coerce_finite_float(raw)
        if direct is not None:
            return direct

        if isinstance(raw, dict):
            n_levels = len(THESIS_QUALITY_RUBRIC_ANCHORS)
            probs = raw.get("probabilities")
            if isinstance(probs, dict) and probs:
                parsed_idx_probs: list[tuple[int, float]] = []
                all_zero_indexed = True
                for k, p in probs.items():
                    prob = cls._coerce_finite_float(p)
                    if prob is None or prob < 0.0:
                        all_zero_indexed = False
                        break
                    try:
                        idx = int(str(k).strip())
                    except ValueError:
                        all_zero_indexed = False
                        break
                    if 0 <= idx < n_levels:
                        parsed_idx_probs.append((idx, prob))
                    else:
                        all_zero_indexed = False
                        break

                if all_zero_indexed and parsed_idx_probs:
                    total_w = sum(prob for _, prob in parsed_idx_probs)
                    if total_w > 0.0:
                        weighted = sum(
                            THESIS_QUALITY_RUBRIC_ANCHORS[idx] * prob
                            for idx, prob in parsed_idx_probs
                        )
                        if math.isfinite(weighted):
                            return weighted / total_w

            raw_score = cls._coerce_finite_float(raw.get("score"))
            if (
                raw_score is not None
                and (raw.get("type") == "score" or isinstance(raw.get("legend"), dict))
                and 0.0 <= raw_score <= float(n_levels - 1)
            ):
                lo = int(math.floor(raw_score))
                hi = min(n_levels - 1, lo + 1)
                frac = raw_score - float(lo)
                return (
                    THESIS_QUALITY_RUBRIC_ANCHORS[lo] * (1.0 - frac)
                    + THESIS_QUALITY_RUBRIC_ANCHORS[hi] * frac
                )

        return cls._extract_numeric_answer(container, key)

    @classmethod
    def parse_gemini_decision_response(
        cls,
        response_json: Dict[str, Any],
    ) -> GeminiDecisionOutputDTO:
        """
        Strictly parses REST/SDK response structures from `gemini-decision-1`,
        rejecting booleans, NaN/Inf, blocked prompts, and missing required decision keys (fail-closed).
        """
        prompt_feedback = response_json.get("prompt_feedback")
        if isinstance(prompt_feedback, dict) and prompt_feedback.get("block_reason"):
            raise ValueError(
                f"[ERROR] gemini-decision-1 blocked prompt: {prompt_feedback.get('block_reason')}"
            )

        answers_block: Dict[str, Any] = response_json
        for block_key in ("answers", "decisions", "results", "questions", "output"):
            candidate = response_json.get(block_key)
            if isinstance(candidate, dict):
                answers_block = candidate
                break

        if "is_fresh_and_verifiable" in answers_block:
            p_fresh = cls._extract_numeric_answer(answers_block, "is_fresh_and_verifiable")
        elif "is_orderflow_coherent_and_clean" in answers_block:
            p_fresh = cls._extract_numeric_answer(
                answers_block, "is_orderflow_coherent_and_clean"
            )
        else:
            p_fresh = cls._extract_numeric_answer(answers_block, "is_fresh_and_verifiable")
        p_trap = cls._extract_numeric_answer(answers_block, "is_bull_trap_or_manipulation")
        p_win = cls._extract_numeric_answer(answers_block, "win_probability")
        rubric_score = cls._extract_rubric_score_0_to_100(
            answers_block, "thesis_quality_rubric"
        )

        for name, val in (
            ("is_fresh_and_verifiable", p_fresh),
            ("is_bull_trap_or_manipulation", p_trap),
            ("win_probability", p_win),
            ("thesis_quality_rubric", rubric_score),
        ):
            if not math.isfinite(val):
                raise ValueError(f"[ERROR] Non-finite gemini-decision-1 output for {name}")

        return GeminiDecisionOutputDTO(
            is_fresh_and_verifiable_prob=max(0.0, min(1.0, p_fresh)),
            is_bull_trap_or_manipulation_prob=max(0.0, min(1.0, p_trap)),
            win_probability=max(0.0, min(1.0, p_win)),
            thesis_quality_score=max(0.0, min(100.0, rubric_score)),
            raw_response_json=json.dumps(response_json, sort_keys=True),
        )

    async def extract_catalyst_step2a(
        self,
        anomaly: MarketAnomalyDTO,
        recent_trades_memory: Optional[str] = None,
    ) -> CatalystExtractionDTO:
        payload = self.build_step2a_request_payload(
            anomaly=anomaly,
            model=self._settings.xai_model,
            effort=self._settings.xai_search_effort,
            recent_trades_memory=recent_trades_memory,
        )
        t0 = time.perf_counter()
        try:
            response_json = await self._post_json(
                url=self._settings.xai_responses_url,
                headers=self._xai_headers(),
                payload=payload,
                provider_label="xAI Responses Step 2A",
            )
            raw_text = self.extract_output_text(response_json)
            return CatalystExtractionDTO.model_validate_json(raw_text)
        finally:
            self.last_step2a_latency_ms = max(
                0, int(round((time.perf_counter() - t0) * 1000.0))
            )
            logger.info(
                "[INFO] AI Step 2A (%s) latency_ms=%d symbol=%s",
                self._settings.xai_model,
                self.last_step2a_latency_ms,
                anomaly.symbol_or_market_id,
            )

    async def call_gemini_decision_step2b(
        self,
        anomaly: MarketAnomalyDTO,
        catalyst: CatalystExtractionDTO,
    ) -> GeminiDecisionOutputDTO:
        """
        Calls POST https://generativelanguage.googleapis.com/v1beta/decisions
        using `gemini-decision-1` (0 output tokens, single prefill pass).
        """
        payload = self.build_gemini_decision_request_payload(
            anomaly=anomaly,
            catalyst=catalyst,
            model=self._settings.gemini_decision_model,
        )
        t0 = time.perf_counter()
        try:
            response_json = await self._post_json(
                url=self._settings.gemini_decisions_url,
                headers=self._gemini_headers(),
                payload=payload,
                provider_label="Google Gemini Decision-1 Step 2B",
            )
            return self.parse_gemini_decision_response(response_json)
        finally:
            self.last_step2b_latency_ms = max(
                0, int(round((time.perf_counter() - t0) * 1000.0))
            )
            logger.info(
                "[INFO] AI Step 2B (%s) latency_ms=%d symbol=%s",
                self._settings.gemini_decision_model,
                self.last_step2b_latency_ms,
                anomaly.symbol_or_market_id,
            )

    call_gemini_decision = call_gemini_decision_step2b

    async def run_red_team_step2b(
        self,
        anomaly: MarketAnomalyDTO,
        catalyst: CatalystExtractionDTO,
    ) -> tuple[AIVerificationResultDTO, str]:
        payload = self.build_step2b_request_payload(
            anomaly=anomaly,
            catalyst=catalyst,
            model=self._settings.xai_model,
            effort=self._settings.xai_judge_effort,
        )
        t0 = time.perf_counter()
        try:
            response_json = await self._post_json(
                url=self._settings.xai_responses_url,
                headers=self._xai_headers(),
                payload=payload,
                provider_label="xAI Responses Step 2B",
            )
            raw_text = self.extract_output_text(response_json)
            dto = AIVerificationResultDTO.model_validate_json(raw_text)
            return dto, raw_text
        finally:
            self.last_step2b_latency_ms = max(
                0, int(round((time.perf_counter() - t0) * 1000.0))
            )
            logger.info(
                "[INFO] AI Step 2B (%s fallback) latency_ms=%d symbol=%s",
                self._settings.xai_model,
                self.last_step2b_latency_ms,
                anomaly.symbol_or_market_id,
            )


    async def scan_macro_and_hazards_gemini_fallback(
        self,
        top_symbols: List[str],
        now_utc: Optional[datetime] = None,
        context_summary: str = "",
    ) -> Optional[Dict[str, Any]]:
        """
        BOLT v3.0.2 Zero-Output-Token AI Radar Fallback via Google `gemini-decision-1`
        (`POST /v1beta/decisions`) when DeepSeek returns empty content or transient errors.
        Returns `None` when `GEMINI_API_KEY` is unset or `MOCK`.
        """
        gemini_key = self._settings.get_gemini_api_key().strip()
        if not gemini_key or gemini_key.upper() == "MOCK":
            return None

        ref_now = now_utc or datetime.now(timezone.utc)
        clean_syms = [s.strip().upper() for s in top_symbols[:30] if s and s.strip()]
        dossier = json.dumps(
            {
                "timestamp_utc": ref_now.isoformat(),
                "monitored_hyperliquid_perps": clean_syms,
                "context_summary": (context_summary or "Routine hourly macro radar fallback check.")[:600],
            },
            sort_keys=True,
        )
        payload: Dict[str, Any] = {
            "model": self._settings.gemini_decision_model,
            "input": dossier,
            "questions": {
                "is_risk_on": {
                    "type": "noul",
                    "instructions": (
                        "Is the macro and crypto risk environment broadly constructive / RISK_ON "
                        "with no acute systemic stress?"
                    ),
                },
                "is_risk_off_or_panic": {
                    "type": "noul",
                    "instructions": (
                        "Is there an active macro shock, risk-off selloff, or systemic crypto panic "
                        "warranting defensive risk reduction?"
                    ),
                },
                "volatility_alert": {
                    "type": "noul",
                    "instructions": (
                        "Is a major high-impact macro or crypto volatility shock (FOMC, CPI, NFP, "
                        "exchange insolvency, stablecoin depeg) active or imminent within 4 hours?"
                    ),
                },
                "macro_regime_score": {
                    "type": "score",
                    "instructions": "Rate the overall crypto macro risk appetite from PANIC (0) to STRONG RISK_ON (4).",
                    "criteria": [
                        "Acute systemic panic or exchange/stablecoin crisis.",
                        "Risk-off macro headwinds or broad risk selloff.",
                        "Neutral two-way trading without acute macro shock.",
                        "Constructive risk-on crypto environment.",
                        "Strong broad institutional risk-on trend.",
                    ],
                },
            },
        }
        response_json = await self._post_json(
            url=self._settings.gemini_decisions_url,
            headers=self._gemini_headers(),
            payload=payload,
            provider_label="Google Gemini Decision-1 Radar Fallback",
        )
        answers = response_json.get("answers")
        if not isinstance(answers, dict):
            answers = response_json
        p_on = max(0.0, min(1.0, self._extract_numeric_answer(answers, "is_risk_on", default=0.5)))
        p_off = max(0.0, min(1.0, self._extract_numeric_answer(answers, "is_risk_off_or_panic", default=0.2)))
        p_vol = max(0.0, min(1.0, self._extract_numeric_answer(answers, "volatility_alert", default=0.15)))
        rubric_0_100 = self._extract_rubric_score_0_to_100(answers, key="macro_regime_score")

        if p_off >= 0.80 or rubric_0_100 < 30.0:
            macro_bias = "PANIC"
            conf = max(0.55, p_off)
        elif p_off >= 0.58 or rubric_0_100 < 45.0:
            macro_bias = "RISK_OFF"
            conf = max(0.55, p_off)
        elif p_on >= 0.62 and p_off < 0.40 and rubric_0_100 >= 68.0:
            macro_bias = "RISK_ON"
            conf = max(0.55, p_on)
        else:
            macro_bias = "NEUTRAL"
            conf = max(0.5, 1.0 - abs(p_on - p_off))

        return {
            "macro_bias": macro_bias,
            "volatility_alert": bool(p_vol >= 0.60),
            "confidence_0_to_1": round(max(0.0, min(1.0, conf)), 3),
            "summary": (
                f"Gemini Decision-1 radar fallback ({macro_bias}): "
                f"p_on={p_on:.2f}, p_off={p_off:.2f}, p_vol={p_vol:.2f}, rubric={rubric_0_100:.1f}"
            ),
            "hazards": [],
            "source_model": f"{self._settings.gemini_decision_model}-fallback",
        }


DEEPSEEK_STEP2A_TOOLS: List[Dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": (
                "Search live web and crypto/news sources via DeepSeek Search API for "
                "breaking events, exploits, delistings, unlocks, whale dumps, or event news."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Concise search query (1 to 128 characters).",
                    },
                    "count": {
                        "type": "integer",
                        "description": "Maximum search results to return (1 to 5).",
                    },
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_fetch",
            "description": (
                "Fetch a specific HTTP/HTTPS URL and return clean Markdown text via DeepSeek Fetch API."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": "HTTP or HTTPS URL to fetch.",
                    },
                },
                "required": ["url"],
            },
        },
    },
]


class DeepSeekRouter(XAIResponsesRouter):
    """
    Primary BOLT Gate 2 LLM Router using DeepSeek-V4.1-Flash (API model ID `deepseek-flash`):
    - Step 2A (Primary): Stateless `POST {deepseek_base_url}/v1/chat/completions` with capped
      `web_search` / `web_fetch` tool execution loop (`deepseek_max_search_calls` max, read
      timeout 120.0s, no retries on timeout/4xx) and `reasoning_content` / `<think>` capture.
    - Step 2B (Primary): Google AI Studio Free Tier `gemini-decision-1` (`POST /v1beta/decisions`).
    - Step 2B (Fallback): Stateless `deepseek-flash` Red-Team Prosecutor (JSON mode).
    - Legacy Compatibility: Falls back transparently to `XAIResponsesRouter` if `DEEPSEEK_API_KEY`
      is unset while `XAI_API_KEY` is configured.
    """

    MAX_AUDIT_REASONING_TRACE_CHARS: int = 2500
    MAX_TOOL_RESULT_CHARS: int = 3500

    def __init__(
        self,
        settings: Settings,
        http_client: Optional[httpx.AsyncClient] = None,
        max_retries: int = 3,
        base_backoff_sec: float = 0.5,
    ) -> None:
        client = http_client or httpx.AsyncClient(
            timeout=httpx.Timeout(120.0, connect=10.0),
        )
        super().__init__(
            settings=settings,
            http_client=client,
            max_retries=max_retries,
            base_backoff_sec=base_backoff_sec,
        )
        self._external_client = http_client is not None
        self.last_tool_calls_used: int = 0

    def _is_deepseek_active(self) -> bool:
        key = self._settings.get_deepseek_api_key()
        return bool(key) and key.upper() != "MOCK"

    @property
    def active_step2a_model(self) -> str:
        return (
            self._settings.deepseek_model
            if self._is_deepseek_active()
            else self._settings.xai_model
        )

    @property
    def active_step2b_fallback_provider(self) -> str:
        return (
            self._settings.deepseek_model
            if self._is_deepseek_active()
            else self._settings.xai_model
        )

    def _deepseek_headers(self) -> Dict[str, str]:
        return {
            "Authorization": f"Bearer {self._settings.get_deepseek_api_key()}",
            "Content-Type": "application/json",
        }

    def _deepseek_chat_url(self) -> str:
        base = self._settings.deepseek_base_url.rstrip("/")
        if base.endswith("/v1"):
            return f"{base}/chat/completions"
        return f"{base}/v1/chat/completions"

    def _deepseek_tool_url(self, tool_path: str) -> str:
        base = self._settings.deepseek_base_url.rstrip("/")
        cleaned = tool_path.lstrip("/")
        if base.endswith("/v1"):
            return f"{base}/{cleaned}"
        return f"{base}/v1/{cleaned}"

    @classmethod
    def _extract_content_and_reasoning(
        cls,
        message: Dict[str, Any],
    ) -> tuple[str, str]:
        """
        Extracts both OpenAI-compatible `reasoning_content` and inline `<think>...</think>`
        blocks from an assistant message, returning `(clean_content, merged_reasoning)`.
        """
        reasoning_parts: List[str] = []
        raw_rc = message.get("reasoning_content")
        if isinstance(raw_rc, str) and raw_rc.strip():
            reasoning_parts.append(raw_rc.strip())

        raw_content = message.get("content")
        content_str = raw_content if isinstance(raw_content, str) else ""
        if content_str:
            think_matches = _THINK_BLOCK_RE.findall(content_str)
            for blk in think_matches:
                cleaned_blk = blk.strip()
                if cleaned_blk:
                    reasoning_parts.append(cleaned_blk)
            content_str = _THINK_BLOCK_RE.sub("", content_str).strip()

        clean_content = cls._strip_markdown_fences(content_str)
        merged_reasoning = "\n".join(reasoning_parts).strip()
        return clean_content, merged_reasoning

    @classmethod
    def _extract_json_object(cls, raw_text: str) -> str:
        cleaned = cls._strip_markdown_fences(raw_text)
        if not cleaned:
            raise ValueError("[ERROR] Empty content returned by DeepSeek chat completion")
        try:
            parsed = json.loads(cleaned)
            if isinstance(parsed, dict):
                return cleaned
        except ValueError:
            pass

        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start != -1 and end > start:
            candidate = cleaned[start : end + 1]
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                return candidate
        raise ValueError("[ERROR] Could not extract valid JSON object from DeepSeek response")

    @classmethod
    def _merge_reasoning_trace(
        cls,
        existing_trace: str,
        reasoning_chunks: Sequence[str],
        max_chars: int = MAX_AUDIT_REASONING_TRACE_CHARS,
    ) -> str:
        parts: List[str] = []
        base = (existing_trace or "").strip()
        if base:
            parts.append(base)
        for chunk in reasoning_chunks:
            c_clean = (chunk or "").strip()
            if c_clean and c_clean not in parts:
                parts.append(c_clean)
        merged = "\n---\n".join(parts)
        if len(merged) > max_chars:
            return merged[:max_chars]
        return merged

    @staticmethod
    def build_deepseek_step2a_messages(
        anomaly: MarketAnomalyDTO,
        max_search_calls: int = 2,
        recent_trades_memory: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Creates a fresh, stateless 2-message prompt array (zero history compounding)."""
        return [
            {
                "role": "system",
                "content": build_step2a_system_prompt(
                    venue=anomaly.venue,
                    max_search_calls=max_search_calls,
                ),
            },
            {
                "role": "user",
                "content": build_step2a_user_prompt(
                    anomaly,
                    recent_trades_memory=recent_trades_memory,
                ),
            },
        ]

    @staticmethod
    def build_deepseek_step2a_payload(
        messages: List[Dict[str, Any]],
        model: str = "deepseek-flash",
        include_tools: bool = True,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": 0.1,
        }
        if include_tools:
            payload["tools"] = DEEPSEEK_STEP2A_TOOLS
            payload["tool_choice"] = "auto"
        else:
            payload["response_format"] = {"type": "json_object"}
        return payload

    @staticmethod
    def build_deepseek_step2b_payload(
        anomaly: MarketAnomalyDTO,
        catalyst: CatalystExtractionDTO,
        model: str = "deepseek-flash",
    ) -> Dict[str, Any]:
        """Creates a fresh, stateless Step 2B Red-Team Prosecutor fallback payload (no tools)."""
        return {
            "model": model,
            "messages": [
                {"role": "system", "content": build_step2b_system_prompt(anomaly.venue)},
                {
                    "role": "user",
                    "content": build_step2b_masked_user_payload(anomaly, catalyst),
                },
            ],
            "temperature": 0.1,
            "response_format": {"type": "json_object"},
        }

    async def _execute_deepseek_tool(
        self,
        fn_name: str,
        raw_arguments: Any,
    ) -> str:
        """Executes a single DeepSeek `web_search` or `web_fetch` tool call safely."""
        args: Dict[str, Any] = {}
        if isinstance(raw_arguments, dict):
            args = raw_arguments
        elif isinstance(raw_arguments, str) and raw_arguments.strip():
            try:
                parsed = json.loads(raw_arguments)
                if isinstance(parsed, dict):
                    args = parsed
            except ValueError:
                return json.dumps({"error": "Invalid JSON tool arguments"})

        normalized_name = fn_name.strip().lower()
        try:
            if normalized_name in ("web_search", "deepseek_web_search"):
                query = str(args.get("query") or "").strip()[:128]
                if not query:
                    return json.dumps({"error": "Missing required search query"})
                raw_count = args.get("count", 5)
                try:
                    count = min(5, max(1, int(raw_count)))
                except (TypeError, ValueError):
                    count = 5
                data = await self._post_json(
                    url=self._deepseek_tool_url("tools/search"),
                    headers=self._deepseek_headers(),
                    payload={"query": query, "count": count, "need_content": False},
                    provider_label="DeepSeek Search Tool",
                )
                raw_results = data.get("results")
                compact_results: List[Dict[str, Any]] = []
                if isinstance(raw_results, list):
                    for item in raw_results[:5]:
                        if not isinstance(item, dict):
                            continue
                        compact_results.append(
                            {
                                "title": str(item.get("title") or "")[:160],
                                "url": str(item.get("url") or "")[:300],
                                "date": item.get("date"),
                                "snippet": str(
                                    item.get("summary") or item.get("snippet") or ""
                                )[:360],
                            }
                        )
                out = json.dumps({"results": compact_results}, ensure_ascii=True)
                return out[: self.MAX_TOOL_RESULT_CHARS]

            if normalized_name in ("web_fetch", "deepseek_read_url"):
                url = str(args.get("url") or "").strip()[:8192]
                parsed_url = urlparse(url)
                if parsed_url.scheme not in ("http", "https") or not parsed_url.netloc:
                    return json.dumps({"error": "Invalid HTTP/HTTPS URL"})
                if parsed_url.username or parsed_url.password or "@" in parsed_url.netloc:
                    return json.dumps({"error": "URL credentials are not allowed"})
                data = await self._post_json(
                    url=self._deepseek_tool_url("tools/fetch"),
                    headers=self._deepseek_headers(),
                    payload={"url": url},
                    provider_label="DeepSeek Fetch Tool",
                )
                out = json.dumps(
                    {
                        "title": str(data.get("title") or "")[:200],
                        "content": str(data.get("content") or "")[:3000],
                    },
                    ensure_ascii=True,
                )
                return out[: self.MAX_TOOL_RESULT_CHARS]

            return json.dumps({"error": f"Unsupported tool: {fn_name}"})
        except Exception as exc:
            redacted = redact_secrets(
                f"{type(exc).__name__}: {exc}",
                extra_secrets=self._settings.iter_secret_values(),
            )
            logger.warning("[WARN] DeepSeek tool '%s' execution failed: %s", fn_name, redacted)
            return json.dumps({"error": redacted[:400]})

    @classmethod
    def _extract_choice_message(cls, response_json: Dict[str, Any]) -> Dict[str, Any]:
        choices = response_json.get("choices")
        if not isinstance(choices, list) or not choices:
            raise ValueError("[ERROR] DeepSeek chat completion response missing choices")
        first = choices[0]
        if not isinstance(first, dict) or not isinstance(first.get("message"), dict):
            raise ValueError("[ERROR] DeepSeek chat completion choice missing message object")
        return dict(first["message"])

    async def extract_catalyst_step2a(
        self,
        anomaly: MarketAnomalyDTO,
        recent_trades_memory: Optional[str] = None,
    ) -> CatalystExtractionDTO:
        if not self._is_deepseek_active():
            return await super().extract_catalyst_step2a(
                anomaly,
                recent_trades_memory=recent_trades_memory,
            )

        max_tools = max(0, int(self._settings.deepseek_max_search_calls))
        messages = self.build_deepseek_step2a_messages(
            anomaly=anomaly,
            max_search_calls=max_tools,
            recent_trades_memory=recent_trades_memory,
        )
        tool_calls_used = 0
        reasoning_chunks: List[str] = []
        self.last_tool_calls_used = 0
        t0 = time.perf_counter()

        try:
            max_turns = max_tools + 2
            for _ in range(max_turns):
                include_tools = tool_calls_used < max_tools
                payload = self.build_deepseek_step2a_payload(
                    messages=messages,
                    model=self._settings.deepseek_model,
                    include_tools=include_tools,
                )
                response_json = await self._post_json(
                    url=self._deepseek_chat_url(),
                    headers=self._deepseek_headers(),
                    payload=payload,
                    provider_label="DeepSeek Chat Step 2A",
                )
                msg = self._extract_choice_message(response_json)
                clean_content, turn_reasoning = self._extract_content_and_reasoning(msg)
                if turn_reasoning:
                    reasoning_chunks.append(turn_reasoning)

                tool_calls = msg.get("tool_calls")
                if isinstance(tool_calls, list) and tool_calls:
                    assistant_msg: Dict[str, Any] = {
                        "role": "assistant",
                        "content": msg.get("content") or "",
                        "tool_calls": tool_calls,
                    }
                    if isinstance(msg.get("reasoning_content"), str):
                        assistant_msg["reasoning_content"] = msg["reasoning_content"]
                    messages.append(assistant_msg)

                    for idx, tc in enumerate(tool_calls):
                        tc_dict = tc if isinstance(tc, dict) else {}
                        tc_id = str(tc_dict.get("id") or f"call_{tool_calls_used}_{idx}")
                        fn_obj = tc_dict.get("function")
                        fn_name = (
                            str(fn_obj.get("name") or "")
                            if isinstance(fn_obj, dict)
                            else ""
                        )
                        fn_args = (
                            fn_obj.get("arguments")
                            if isinstance(fn_obj, dict)
                            else "{}"
                        )
                        if tool_calls_used < max_tools:
                            tool_calls_used += 1
                            tool_output = await self._execute_deepseek_tool(fn_name, fn_args)
                        else:
                            tool_output = json.dumps(
                                {
                                    "error": (
                                        f"Tool search budget exhausted ({max_tools} calls max). "
                                        "Return the final JSON object immediately."
                                    )
                                }
                            )
                        messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": tc_id,
                                "content": tool_output,
                            }
                        )
                    continue

                raw_json_str = self._extract_json_object(clean_content)
                parsed_obj = json.loads(raw_json_str)
                if not isinstance(parsed_obj, dict):
                    raise ValueError("[ERROR] Step 2A DeepSeek output must be a JSON object")
                parsed_obj.setdefault("bull_arguments", [])
                parsed_obj.setdefault("bear_flaws_detected", [])
                parsed_obj.setdefault("audit_reasoning_trace", "")
                parsed_obj.setdefault("earliest_post_timestamp_utc", "")
                parsed_obj.setdefault("age_in_minutes", 0)
                parsed_obj.setdefault("verifiable_source_urls", [])
                parsed_obj.setdefault("is_recycled_or_old_news", False)
                parsed_obj.setdefault("is_hazard_or_trap", False)

                merged_trace = self._merge_reasoning_trace(
                    existing_trace=str(parsed_obj.get("audit_reasoning_trace") or ""),
                    reasoning_chunks=reasoning_chunks,
                    max_chars=self.MAX_AUDIT_REASONING_TRACE_CHARS,
                )
                parsed_obj["audit_reasoning_trace"] = merged_trace
                self.last_tool_calls_used = tool_calls_used
                return CatalystExtractionDTO.model_validate(parsed_obj)

            raise ValueError(
                "[ERROR] DeepSeek Step 2A exhausted maximum completion turns without final JSON"
            )
        finally:
            self.last_tool_calls_used = tool_calls_used
            self.last_step2a_latency_ms = max(
                0, int(round((time.perf_counter() - t0) * 1000.0))
            )
            logger.info(
                "[INFO] AI Step 2A (%s) latency_ms=%d tool_calls=%d symbol=%s",
                self._settings.deepseek_model,
                self.last_step2a_latency_ms,
                tool_calls_used,
                anomaly.symbol_or_market_id,
            )

    async def run_red_team_step2b(
        self,
        anomaly: MarketAnomalyDTO,
        catalyst: CatalystExtractionDTO,
    ) -> tuple[AIVerificationResultDTO, str]:
        if not self._is_deepseek_active():
            return await super().run_red_team_step2b(anomaly, catalyst)

        payload = self.build_deepseek_step2b_payload(
            anomaly=anomaly,
            catalyst=catalyst,
            model=self._settings.deepseek_model,
        )
        t0 = time.perf_counter()
        try:
            response_json = await self._post_json(
                url=self._deepseek_chat_url(),
                headers=self._deepseek_headers(),
                payload=payload,
                provider_label="DeepSeek Chat Step 2B",
            )
            msg = self._extract_choice_message(response_json)
            clean_content, turn_reasoning = self._extract_content_and_reasoning(msg)
            raw_json_str = self._extract_json_object(clean_content)
            parsed_obj = json.loads(raw_json_str)
            if not isinstance(parsed_obj, dict):
                raise ValueError("[ERROR] Step 2B DeepSeek output must be a JSON object")
            parsed_obj.setdefault("anomaly_id", anomaly.anomaly_id)
            dto = AIVerificationResultDTO.model_validate(parsed_obj)
            if turn_reasoning:
                audit_obj = dict(parsed_obj)
                audit_obj["reasoning_content"] = turn_reasoning[
                    : self.MAX_AUDIT_REASONING_TRACE_CHARS
                ]
                return dto, json.dumps(audit_obj, sort_keys=True)
            return dto, raw_json_str
        finally:
            self.last_step2b_latency_ms = max(
                0, int(round((time.perf_counter() - t0) * 1000.0))
            )
            logger.info(
                "[INFO] AI Step 2B (%s fallback) latency_ms=%d symbol=%s",
                self._settings.deepseek_model,
                self.last_step2b_latency_ms,
                anomaly.symbol_or_market_id,
            )

    async def scan_macro_and_hazards(
        self,
        top_symbols: List[str],
        now_utc: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """
        BOLT v3.0 Async AI Radar scan via DeepSeek-Flash (out of critical execution path).
        Never raises on missing/MOCK API key — returns clean NEUTRAL fallback cleanly.
        """
        ref_now = now_utc or datetime.now(timezone.utc)
        if not self._is_deepseek_active():
            return {
                "macro_bias": "NEUTRAL",
                "volatility_alert": False,
                "confidence_0_to_1": 0.5,
                "summary": "AI Radar inactive (no live DEEPSEEK_API_KEY configured); neutral fallback.",
                "hazards": [],
                "source_model": "MOCK_FALLBACK",
            }

        max_tools = min(2, max(0, int(self._settings.deepseek_max_search_calls)))
        messages: List[Dict[str, Any]] = [
            {
                "role": "system",
                "content": build_ai_radar_system_prompt(max_search_calls=max_tools),
            },
            {
                "role": "user",
                "content": build_ai_radar_user_prompt(
                    top_symbols=top_symbols,
                    now_utc_iso=ref_now.isoformat(),
                ),
            },
        ]
        tool_calls_used = 0
        max_turns = max_tools + 3
        force_no_tools = False
        for _ in range(max_turns):
            include_tools = (not force_no_tools) and (tool_calls_used < max_tools)
            payload = self.build_deepseek_step2a_payload(
                messages=messages,
                model=self._settings.deepseek_model,
                include_tools=include_tools,
            )
            response_json = await self._post_json(
                url=self._deepseek_chat_url(),
                headers=self._deepseek_headers(),
                payload=payload,
                provider_label="DeepSeek AI Radar",
            )
            msg = self._extract_choice_message(response_json)
            clean_content, _ = self._extract_content_and_reasoning(msg)
            tool_calls = msg.get("tool_calls")
            if isinstance(tool_calls, list) and tool_calls:
                assistant_msg: Dict[str, Any] = {
                    "role": "assistant",
                    "content": msg.get("content") or "",
                    "tool_calls": tool_calls,
                }
                if isinstance(msg.get("reasoning_content"), str):
                    assistant_msg["reasoning_content"] = msg["reasoning_content"]
                messages.append(assistant_msg)
                for idx, tc in enumerate(tool_calls):
                    tc_dict = tc if isinstance(tc, dict) else {}
                    tc_id = str(tc_dict.get("id") or f"radar_call_{tool_calls_used}_{idx}")
                    fn_obj = tc_dict.get("function")
                    fn_name = str(fn_obj.get("name") or "") if isinstance(fn_obj, dict) else ""
                    fn_args = fn_obj.get("arguments") if isinstance(fn_obj, dict) else "{}"
                    if tool_calls_used < max_tools:
                        tool_calls_used += 1
                        tool_output = await self._execute_deepseek_tool(fn_name, fn_args)
                    else:
                        tool_output = json.dumps(
                            {"error": "Radar search budget reached. Return final JSON now."}
                        )
                    messages.append(
                        {"role": "tool", "tool_call_id": tc_id, "content": tool_output}
                    )
                continue

            if not clean_content and include_tools:
                # DeepSeek-Flash occasionally returns empty content when tools are attached;
                # request one clean tool-free JSON completion before raising.
                force_no_tools = True
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            "Return ONLY the strict JSON object with macro_bias, volatility_alert, "
                            "confidence_0_to_1, summary, and hazards now."
                        ),
                    }
                )
                continue

            raw_json_str = self._extract_json_object(clean_content)
            parsed = json.loads(raw_json_str)
            if not isinstance(parsed, dict):
                raise ValueError("[ERROR] AI Radar output must be a JSON object")
            parsed.setdefault("macro_bias", "NEUTRAL")
            parsed.setdefault("volatility_alert", False)
            parsed.setdefault("confidence_0_to_1", 0.5)
            parsed.setdefault("summary", "")
            parsed.setdefault("hazards", [])
            parsed["source_model"] = self._settings.deepseek_model
            return parsed

        raise ValueError("[ERROR] DeepSeek AI Radar exhausted turns without final JSON")


LLMRouter = DeepSeekRouter
