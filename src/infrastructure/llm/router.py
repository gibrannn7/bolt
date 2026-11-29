import asyncio
import json
import logging
import math
import time
from typing import Any, Dict, Optional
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
    build_gemini_decision_questions,
    build_step2a_user_prompt,
    build_step2b_masked_user_payload,
    build_step2b_system_prompt,
)

logger = logging.getLogger(__name__)

_RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
_MAX_RETRY_AFTER_SEC = 30.0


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
    def xai_api_key(self) -> str:
        return self._settings.get_xai_api_key()

    @property
    def gemini_api_key(self) -> str:
        return self._settings.get_gemini_api_key()

    @property
    def execution_mode(self) -> ExecutionMode:
        return self._settings.execution_mode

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
                {"role": "user", "content": build_step2a_user_prompt(anomaly)},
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
    ) -> CatalystExtractionDTO:
        payload = self.build_step2a_request_payload(
            anomaly=anomaly,
            model=self._settings.xai_model,
            effort=self._settings.xai_search_effort,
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


LLMRouter = XAIResponsesRouter
