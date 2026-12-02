import asyncio
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_DOWN
from typing import Any, Callable, Dict, List, Optional
import httpx

from src.config.settings import Settings
from src.domain.dtos import ApprovedOrderDTO, PolymarketCandidateDTO
from src.domain.enums import ExecutionMode
from src.domain.interfaces import PolymarketVenueAdapter
from src.domain.precision import round_polymarket_price, safe_decimal

logger = logging.getLogger(__name__)

_ZERO_ADDRESS = "0x0000000000000000000000000000000000000000"


@dataclass(frozen=True)
class _FallbackOrderArgs:
    price: float
    size: float
    side: str
    token_id: str


@dataclass(frozen=True)
class _FallbackCreateOrderOptions:
    tick_size: str
    neg_risk: bool


def _format_tick_size_str(tick: Decimal) -> str:
    """Formats Polymarket tick size without scientific notation (e.g. '0.01', '0.0001')."""
    normalized = tick.normalize()
    text = format(normalized, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0.01"


class PolymarketClient(PolymarketVenueAdapter):
    """
    Production async client for Polymarket Gamma API, Data API, & CLOB execution.
    Strictly implements @docs/polymarket_api.md including:
    - Paginated short-horizon Gamma discovery with orderbook/volume filters
    - Cached authenticated `ClobClient` with `signature_type` & `funder`
    - `PartialCreateOrderOptions(tick_size=..., neg_risk=...)` EIP-712 signing
    - Strict CLOB order acceptance & fill-status verification polling
    - Live `SELL` exits, `cancel_order` / `cancel_all_orders`, open orders, positions, & market resolution checks
    """

    BATCH_LIMIT: int = 500
    DEFAULT_MAX_PAGES: int = 5
    MIN_NET_EDGE: Decimal = Decimal("0.06")
    SELL_PROTECTIVE_FLOOR_PCT: Decimal = Decimal("0.95")

    def __init__(
        self,
        settings: Settings,
        http_client: Optional[httpx.AsyncClient] = None,
        clob_client: Optional[Any] = None,
        clob_client_factory: Optional[Callable[[], Any]] = None,
        max_retries: int = 3,
        base_backoff_sec: float = 0.5,
        fill_poll_attempts: int = 3,
        fill_poll_interval_sec: float = 0.5,
    ) -> None:
        self._settings = settings
        self._external_client = http_client is not None
        self._client = http_client or httpx.AsyncClient(
            timeout=httpx.Timeout(15.0, connect=5.0),
            headers={"Content-Type": "application/json"},
        )
        self._clob_client: Optional[Any] = clob_client
        self._external_clob_client: bool = (
            clob_client is not None or clob_client_factory is not None
        )
        self._clob_client_factory = clob_client_factory
        self._max_retries = max_retries
        self._base_backoff_sec = base_backoff_sec
        self._fill_poll_attempts = max(1, fill_poll_attempts)
        self._fill_poll_interval_sec = max(0.0, fill_poll_interval_sec)
        self._doh_cache: Dict[str, str] = {}

    def _get_or_create_clob_client(self) -> Any:
        if self._clob_client is not None:
            return self._clob_client
        if self._clob_client_factory is not None:
            self._clob_client = self._clob_client_factory()
            return self._clob_client

        private_key = self._settings.get_polymarket_private_key()
        if not private_key:
            raise RuntimeError(
                "[ERROR] POLYMARKET_PRIVATE_KEY is required for live Polymarket execution"
            )
        funder = self._settings.polymarket_funder_address.strip()
        if not funder or funder.lower() == _ZERO_ADDRESS:
            raise RuntimeError(
                "[ERROR] Non-zero POLYMARKET_FUNDER_ADDRESS is required for live Polymarket execution"
            )

        from py_clob_client.client import ClobClient  # type: ignore[import-untyped]

        client = ClobClient(
            host=self._settings.polymarket_clob_url,
            key=private_key,
            chain_id=137,
            signature_type=self._settings.polymarket_signature_type,
            funder=funder,
        )
        client.set_api_creds(client.create_or_derive_api_creds())
        self._clob_client = client
        return self._clob_client

    def _build_clob_order_types(
        self,
        price: float,
        size: float,
        side_name: str,
        token_id: str,
        tick_size: Decimal,
        neg_risk: bool,
    ) -> tuple[Any, Any, Any]:
        tick_str = _format_tick_size_str(tick_size)
        try:
            from py_clob_client.clob_types import (  # type: ignore[import-untyped]
                OrderArgs,
                OrderType,
                PartialCreateOrderOptions,
            )
            from py_clob_client.order_builder.constants import (  # type: ignore[import-untyped]
                BUY,
                SELL,
            )

            side_const = BUY if side_name.upper() == "BUY" else SELL
            order_args = OrderArgs(
                price=price,
                size=size,
                side=side_const,
                token_id=token_id,
            )
            options = PartialCreateOrderOptions(
                tick_size=tick_str,
                neg_risk=bool(neg_risk),
            )
            return order_args, options, OrderType.GTC
        except ImportError:
            if not self._external_clob_client:
                raise
            order_args = _FallbackOrderArgs(
                price=price,
                size=size,
                side=side_name.upper(),
                token_id=token_id,
            )
            options = _FallbackCreateOrderOptions(
                tick_size=tick_str,
                neg_risk=bool(neg_risk),
            )
            return order_args, options, "GTC"

    async def resolve_host_via_doh(self, hostname: str) -> Optional[str]:
        """
        Resolves a hostname via configured DNS-over-HTTPS (DoH) endpoint
        (e.g. https://cloudflare-dns.com/dns-query) when local DNS is sinkholed.
        """
        if hostname in self._doh_cache:
            return self._doh_cache[hostname]

        doh_url = self._settings.custom_dns_doh_url
        if not doh_url:
            return None
        try:
            response = await self._client.get(
                doh_url,
                params={"name": hostname, "type": "A"},
                headers={"Accept": "application/dns-json"},
            )
            response.raise_for_status()
            payload = response.json()
            answers = payload.get("Answer", []) if isinstance(payload, dict) else []
            for ans in answers:
                if isinstance(ans, dict) and ans.get("type") == 1 and ans.get("data"):
                    ip_str = str(ans["data"]).strip()
                    if ip_str and not ip_str.startswith("158.140."):
                        self._doh_cache[hostname] = ip_str
                        logger.info(
                            "[INFO] Resolved %s via DoH (%s) -> %s",
                            hostname,
                            doh_url,
                            ip_str,
                        )
                        return ip_str
        except Exception as exc:
            logger.warning(
                "[WARN] DoH resolution for %s via %s failed: %s",
                hostname,
                doh_url,
                str(exc) or repr(exc),
            )
        return None

    async def close(self) -> None:
        if not self._external_client:
            await self._client.aclose()

    async def _request_json(
        self,
        method: str,
        url: str,
        params: Optional[Dict[str, Any]] = None,
        json_body: Optional[Any] = None,
    ) -> Any:
        last_exc: Optional[Exception] = None
        for attempt in range(self._max_retries):
            try:
                response = await self._client.request(
                    method=method,
                    url=url,
                    params=params,
                    json=json_body,
                )
                response.raise_for_status()
                return response.json()
            except (httpx.HTTPError, ValueError) as exc:
                last_exc = exc
                wait_sec = self._base_backoff_sec * (2**attempt)
                err_detail = f"{type(exc).__name__}: {exc}" if str(exc) else repr(exc)
                logger.warning(
                    "[WARN] Polymarket API %s %s failed (attempt %d/%d): %s",
                    method,
                    url,
                    attempt + 1,
                    self._max_retries,
                    err_detail,
                )
                if attempt + 1 < self._max_retries:
                    await asyncio.sleep(wait_sec)
        err_final = (
            f"{type(last_exc).__name__}: {last_exc}"
            if last_exc and str(last_exc)
            else repr(last_exc)
        )
        raise RuntimeError(
            f"[ERROR] Polymarket API {method} {url} failed after {self._max_retries} attempts: {err_final}"
        )

    @staticmethod
    def parse_json_string_list(raw_field: Any) -> List[str]:
        """
        Safely parses Gamma API JSON-encoded array strings such as:
        outcomes='["Yes", "No"]', outcomePrices='["0.45", "0.55"]',
        clobTokenIds='["107505...", "730563..."]'.
        """
        if raw_field is None:
            return []
        if isinstance(raw_field, list):
            return [str(x) for x in raw_field]
        if isinstance(raw_field, str):
            stripped = raw_field.strip()
            if not stripped:
                return []
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, list):
                    return [str(x) for x in parsed]
            except json.JSONDecodeError:
                return []
        return []

    @staticmethod
    def _extract_yes_no_tokens_and_prices(
        market: Dict[str, Any],
    ) -> Optional[tuple[str, str, Decimal, Decimal]]:
        outcomes_raw = market.get("outcomes")
        if isinstance(outcomes_raw, dict):
            yes_obj = outcomes_raw.get("yes") or {}
            no_obj = outcomes_raw.get("no") or {}
            yes_token = str(
                yes_obj.get("tokenId")
                or yes_obj.get("token_id")
                or yes_obj.get("positionId")
                or yes_obj.get("position_id")
                or ""
            ).strip()
            no_token = str(
                no_obj.get("tokenId")
                or no_obj.get("token_id")
                or no_obj.get("positionId")
                or no_obj.get("position_id")
                or ""
            ).strip()
            prices = PolymarketClient.parse_json_string_list(market.get("outcomePrices"))
            yes_px = safe_decimal(prices[0], Decimal("0.50")) if len(prices) >= 1 else Decimal("0.50")
            no_px = (
                safe_decimal(prices[1], Decimal("1.00") - yes_px)
                if len(prices) >= 2
                else Decimal("1.00") - yes_px
            )
            if yes_token and no_token:
                return yes_token, no_token, yes_px, no_px

        outcomes = PolymarketClient.parse_json_string_list(outcomes_raw)
        token_ids = PolymarketClient.parse_json_string_list(market.get("clobTokenIds"))
        if not token_ids and isinstance(market.get("positionIds"), list):
            token_ids = [str(x) for x in market["positionIds"]]
        prices = PolymarketClient.parse_json_string_list(market.get("outcomePrices"))

        if len(token_ids) < 2:
            return None

        yes_idx = 0
        no_idx = 1
        if len(outcomes) >= 2:
            lowered = [o.strip().lower() for o in outcomes]
            if "yes" in lowered and "no" in lowered:
                yes_idx = lowered.index("yes")
                no_idx = lowered.index("no")

        yes_token = token_ids[yes_idx].strip()
        no_token = token_ids[no_idx].strip()
        if not yes_token or not no_token:
            return None

        yes_px = (
            safe_decimal(prices[yes_idx], Decimal("0.50"))
            if len(prices) > yes_idx
            else Decimal("0.50")
        )
        no_px = (
            safe_decimal(prices[no_idx], Decimal("1.00") - yes_px)
            if len(prices) > no_idx
            else (Decimal("1.00") - yes_px)
        )
        return yes_token, no_token, yes_px, no_px

    @staticmethod
    def _compute_hours_to_resolution(
        market: Dict[str, Any],
        now_utc: datetime,
    ) -> Optional[float]:
        end_str = (
            market.get("endDate")
            or market.get("endDateIso")
            or market.get("end_date_iso")
        )
        if not end_str or not isinstance(end_str, str):
            return None
        normalized = end_str.strip()
        if normalized.endswith("Z"):
            normalized = normalized[:-1] + "+00:00"
        try:
            end_dt = datetime.fromisoformat(normalized)
            if end_dt.tzinfo is None:
                end_dt = end_dt.replace(tzinfo=timezone.utc)
            delta_hours = (end_dt - now_utc).total_seconds() / 3600.0
            return delta_hours
        except ValueError:
            return None

    async def fetch_active_gamma_markets(
        self,
        limit: int = 100,
        now_utc: Optional[datetime] = None,
        max_pages: int = DEFAULT_MAX_PAGES,
        min_hours: float = 6.0,
        max_hours: float = 72.0,
        min_volume_usd: Decimal = Decimal("50000"),
    ) -> List[Dict[str, Any]]:
        """
        Paginates active orderbook-enabled Polymarket Gamma markets filtered to the
        short-horizon resolution window (6h-72h) and volume floor (>= $50k).
        """
        ref_now = now_utc or datetime.now(timezone.utc)
        end_min_iso = (ref_now + timedelta(hours=min_hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
        end_max_iso = (ref_now + timedelta(hours=max_hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
        url = f"{self._settings.polymarket_gamma_url.rstrip('/')}/markets"

        collected: List[Dict[str, Any]] = []
        seen_ids: set[str] = set()

        for page_idx in range(max(1, max_pages)):
            params = {
                "closed": "false",
                "active": "true",
                "enableOrderBook": "true",
                "end_date_min": end_min_iso,
                "end_date_max": end_max_iso,
                "volume_num_min": str(int(min_volume_usd)),
                "order": "volumeNum",
                "ascending": "false",
                "limit": str(limit),
                "offset": str(page_idx * limit),
            }
            data = await self._request_json("GET", url, params=params)
            if isinstance(data, list):
                page_items = [m for m in data if isinstance(m, dict)]
            elif isinstance(data, dict) and isinstance(data.get("markets"), list):
                page_items = [m for m in data["markets"] if isinstance(m, dict)]
            elif isinstance(data, dict) and isinstance(data.get("items"), list):
                page_items = [m for m in data["items"] if isinstance(m, dict)]
            else:
                page_items = []

            if not page_items:
                break

            added_this_page = 0
            for item in page_items:
                mid = str(item.get("id") or item.get("conditionId") or "")
                if mid and mid in seen_ids:
                    continue
                if mid:
                    seen_ids.add(mid)
                collected.append(item)
                added_this_page += 1

            if len(page_items) < limit or added_this_page == 0:
                break

        return collected

    async def fetch_market_status(self, market_id: str) -> Optional[Dict[str, Any]]:
        """
        Fetches a single market from Gamma API (`GET /markets/{market_id}`) to detect
        closed/resolved status and settlement outcome (`YES` / `NO`).
        """
        url = f"{self._settings.polymarket_gamma_url.rstrip('/')}/markets/{market_id}"
        try:
            data = await self._request_json("GET", url)
        except Exception as exc:
            logger.warning("[WARN] Failed to fetch Polymarket market status for %s: %s", market_id, exc)
            return None
        if not isinstance(data, dict):
            return None

        closed = bool(data.get("closed"))
        outcomes = self.parse_json_string_list(data.get("outcomes"))
        prices = self.parse_json_string_list(data.get("outcomePrices"))

        winning_outcome: Optional[str] = None
        if closed and len(prices) >= 2:
            yes_idx, no_idx = 0, 1
            if len(outcomes) >= 2:
                lowered = [o.strip().lower() for o in outcomes]
                if "yes" in lowered and "no" in lowered:
                    yes_idx = lowered.index("yes")
                    no_idx = lowered.index("no")
            p_yes = safe_decimal(prices[yes_idx], Decimal("-1"))
            p_no = safe_decimal(prices[no_idx], Decimal("-1"))
            if p_yes >= Decimal("0.99") and p_no <= Decimal("0.01"):
                winning_outcome = "YES"
            elif p_no >= Decimal("0.99") and p_yes <= Decimal("0.01"):
                winning_outcome = "NO"

        return {
            "market_id": market_id,
            "closed": closed,
            "resolved": closed and winning_outcome is not None,
            "winning_outcome": winning_outcome,
            "raw": data,
        }

    async def fetch_spreads_batch(self, token_ids: List[str]) -> Dict[str, Decimal]:
        if not token_ids:
            return {}
        url = f"{self._settings.polymarket_clob_url.rstrip('/')}/spreads"
        result: Dict[str, Decimal] = {}
        for i in range(0, len(token_ids), self.BATCH_LIMIT):
            chunk = token_ids[i : i + self.BATCH_LIMIT]
            payload = [{"token_id": tid} for tid in chunk]
            resp = await self._request_json("POST", url, json_body=payload)
            if isinstance(resp, dict):
                for tid, val in resp.items():
                    dec = safe_decimal(val, Decimal("-1"))
                    if dec >= Decimal("0"):
                        result[str(tid)] = dec
        return result

    async def fetch_midpoints_batch(self, token_ids: List[str]) -> Dict[str, Decimal]:
        if not token_ids:
            return {}
        url = f"{self._settings.polymarket_clob_url.rstrip('/')}/midpoints"
        result: Dict[str, Decimal] = {}
        for i in range(0, len(token_ids), self.BATCH_LIMIT):
            chunk = token_ids[i : i + self.BATCH_LIMIT]
            payload = [{"token_id": tid} for tid in chunk]
            resp = await self._request_json("POST", url, json_body=payload)
            if isinstance(resp, dict):
                for tid, val in resp.items():
                    dec = safe_decimal(val, Decimal("-1"))
                    if Decimal("0") <= dec <= Decimal("1"):
                        result[str(tid)] = dec
        return result

    async def fetch_order_book(self, token_id: str) -> Dict[str, Any]:
        url = f"{self._settings.polymarket_clob_url.rstrip('/')}/book"
        resp = await self._request_json("GET", url, params={"token_id": token_id})
        return dict(resp) if isinstance(resp, dict) else {}

    async def fetch_order_books_batch(
        self,
        token_ids: List[str],
    ) -> Dict[str, Dict[str, Any]]:
        """
        Batch-fetches Polymarket CLOB order books (`POST /books`) for YES/NO token IDs
        used by Mode 1 (`POLY_STRUCTURAL_ARB`) detection. Returns `{token_id: book_dict}`.
        """
        if not token_ids:
            return {}
        url = f"{self._settings.polymarket_clob_url.rstrip('/')}/books"
        books: Dict[str, Dict[str, Any]] = {}
        for i in range(0, len(token_ids), self.BATCH_LIMIT):
            chunk = token_ids[i : i + self.BATCH_LIMIT]
            payload = [{"token_id": tid} for tid in chunk]
            resp = await self._request_json("POST", url, json_body=payload)
            if isinstance(resp, list):
                for idx, item in enumerate(resp):
                    if not isinstance(item, dict):
                        continue
                    tid = str(
                        item.get("asset_id")
                        or item.get("token_id")
                        or (chunk[idx] if idx < len(chunk) else "")
                    ).strip()
                    if tid:
                        books[tid] = item
            elif isinstance(resp, dict):
                for tid, item in resp.items():
                    if isinstance(item, dict):
                        books[str(tid)] = item
        return books

    async def enrich_candidates_with_arb_books(
        self,
        candidates: List[PolymarketCandidateDTO],
    ) -> List[PolymarketCandidateDTO]:
        """
        Populates `best_ask_yes`, `best_ask_no`, `ask_depth_yes_usd`, and `ask_depth_no_usd`
        from CLOB orderbooks for candidates that do not already carry top-of-book ask data.
        Fails softly if `/books` is unavailable so Event Sniper scanning is never disrupted.
        """
        to_fetch: List[PolymarketCandidateDTO] = [
            c
            for c in candidates
            if (c.best_ask_yes is None or c.best_ask_no is None)
            and c.yes_token_id
            and c.no_token_id
            and (c.yes_price + c.no_price) <= Decimal("1.02")
        ]
        if not to_fetch:
            return list(candidates)

        token_ids: List[str] = []
        seen: set[str] = set()
        for c in to_fetch:
            for tid in (c.yes_token_id, c.no_token_id):
                if tid not in seen:
                    seen.add(tid)
                    token_ids.append(tid)

        try:
            books = await self.fetch_order_books_batch(token_ids)
        except Exception as exc:
            logger.debug(
                "[INFO] Polymarket /books structural-arb enrichment skipped: %s", exc
            )
            return list(candidates)

        enriched: List[PolymarketCandidateDTO] = []
        for c in candidates:
            if c.best_ask_yes is not None and c.best_ask_no is not None:
                enriched.append(c)
                continue
            yes_book = books.get(c.yes_token_id)
            no_book = books.get(c.no_token_id)
            if yes_book is None or no_book is None:
                enriched.append(c)
                continue
            ask_yes, _, depth_yes = self._extract_best_ask_bid_with_depth(yes_book)
            ask_no, _, depth_no = self._extract_best_ask_bid_with_depth(no_book)
            enriched.append(
                c.model_copy(
                    update={
                        "best_ask_yes": ask_yes,
                        "best_ask_no": ask_no,
                        "ask_depth_yes_usd": depth_yes,
                        "ask_depth_no_usd": depth_no,
                    }
                )
            )
        return enriched

    async def fetch_positions(
        self,
        user_address: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """
        Fetches held Polymarket outcome-token positions from Polymarket Data API
        (`GET /positions?user=<funder>`).
        """
        addr = (user_address or self._settings.polymarket_funder_address).strip()
        if not addr or addr.lower() == _ZERO_ADDRESS:
            return []
        url = f"{self._settings.polymarket_data_url.rstrip('/')}/positions"
        try:
            data = await self._request_json(
                "GET",
                url,
                params={"user": addr, "sizeThreshold": "0.01"},
            )
        except Exception as exc:
            logger.warning("[WARN] Failed to fetch Polymarket positions for %s: %s", addr, exc)
            return []
        if isinstance(data, list):
            return [dict(item) for item in data if isinstance(item, dict)]
        if isinstance(data, dict) and isinstance(data.get("positions"), list):
            return [dict(item) for item in data["positions"] if isinstance(item, dict)]
        return []

    async def fetch_open_orders(
        self,
        execution_mode: Optional[ExecutionMode] = None,
    ) -> List[Dict[str, Any]]:
        effective_mode = execution_mode or self._settings.execution_mode
        if effective_mode == ExecutionMode.PAPER:
            return []
        clob_client = self._get_or_create_clob_client()
        raw = await asyncio.to_thread(clob_client.get_orders)
        if isinstance(raw, list):
            return [dict(item) for item in raw if isinstance(item, dict)]
        if isinstance(raw, dict) and isinstance(raw.get("data"), list):
            return [dict(item) for item in raw["data"] if isinstance(item, dict)]
        return []

    async def discover_short_horizon_markets(
        self,
        now_utc: Optional[datetime] = None,
        limit: int = 100,
    ) -> List[PolymarketCandidateDTO]:
        ref_now = now_utc or datetime.now(timezone.utc)
        raw_markets = await self.fetch_active_gamma_markets(
            limit=limit,
            now_utc=ref_now,
        )

        preliminary: List[
            tuple[
                Dict[str, Any],
                str,
                str,
                Decimal,
                Decimal,
                float,
                Decimal,
                Decimal,
                Decimal,
                Decimal,
                bool,
            ]
        ] = []
        yes_tokens: List[str] = []

        for m in raw_markets:
            if (
                m.get("closed") is True
                or m.get("active") is False
                or m.get("acceptingOrders") is False
                or m.get("enableOrderBook") is False
            ):
                continue
            hours_left = self._compute_hours_to_resolution(m, ref_now)
            if hours_left is None or not (6.0 <= hours_left <= 72.0):
                continue

            vol_raw = (
                m.get("volumeNum") if m.get("volumeNum") is not None else m.get("volume", "0")
            )
            volume_usd = safe_decimal(vol_raw, Decimal("-1"))
            if volume_usd < Decimal("50000"):
                continue

            vol_24h_raw = (
                m.get("volume24hr")
                if m.get("volume24hr") is not None
                else (
                    m.get("volume24hrClob")
                    if m.get("volume24hrClob") is not None
                    else m.get("volume24h")
                )
            )
            volume_24h_usd = max(Decimal("0"), safe_decimal(vol_24h_raw, Decimal("0")))

            liq_raw = (
                m.get("liquidityNum")
                if m.get("liquidityNum") is not None
                else (
                    m.get("liquidity")
                    if m.get("liquidity") is not None
                    else m.get("liquidityClob")
                )
            )
            liquidity_usd = max(Decimal("0"), safe_decimal(liq_raw, Decimal("0")))

            extracted = self._extract_yes_no_tokens_and_prices(m)
            if extracted is None:
                continue
            yes_tid, no_tid, yes_px, no_px = extracted

            tick_raw = (
                m.get("orderPriceMinTickSize")
                or m.get("minimum_tick_size")
                or m.get("tickSize")
                or "0.01"
            )
            tick_size = safe_decimal(tick_raw, Decimal("0.01"))
            if not (Decimal("0") < tick_size < Decimal("1")):
                tick_size = Decimal("0.01")

            neg_risk = bool(m.get("negRisk") or m.get("neg_risk") or False)

            preliminary.append(
                (
                    m,
                    yes_tid,
                    no_tid,
                    yes_px,
                    no_px,
                    hours_left,
                    volume_usd,
                    volume_24h_usd,
                    liquidity_usd,
                    tick_size,
                    neg_risk,
                )
            )
            yes_tokens.append(yes_tid)

        if not preliminary:
            return []

        spreads_map = await self.fetch_spreads_batch(yes_tokens)
        midpoints_map = await self.fetch_midpoints_batch(yes_tokens)

        candidates: List[PolymarketCandidateDTO] = []
        for (
            m,
            yes_tid,
            no_tid,
            yes_px,
            no_px,
            hours_left,
            volume_usd,
            volume_24h_usd,
            liquidity_usd,
            tick_size,
            neg_risk,
        ) in preliminary:
            spread_yes = spreads_map.get(yes_tid)
            if spread_yes is None:
                spread_raw = m.get("spread")
                spread_yes = safe_decimal(spread_raw, Decimal("1.00"))

            midpoint_yes = midpoints_map.get(yes_tid, yes_px)
            market_id = str(m.get("id") or m.get("conditionId") or yes_tid)
            question = str(m.get("question") or m.get("title") or market_id)
            condition_id = str(m["conditionId"]) if m.get("conditionId") else None

            candidates.append(
                PolymarketCandidateDTO(
                    market_id=market_id,
                    question=question,
                    condition_id=condition_id,
                    yes_token_id=yes_tid,
                    no_token_id=no_tid,
                    yes_price=yes_px,
                    no_price=no_px,
                    midpoint_yes=midpoint_yes,
                    spread_yes=spread_yes,
                    volume_usd=volume_usd,
                    volume_24h_usd=volume_24h_usd,
                    liquidity_usd=liquidity_usd,
                    hours_to_resolution=hours_left,
                    minimum_tick_size=tick_size,
                    neg_risk=neg_risk,
                )
            )
        return candidates

    @staticmethod
    def _validate_clob_post_response(live_resp: Any, action_label: str) -> tuple[str, str]:
        if not isinstance(live_resp, dict):
            raise RuntimeError(
                f"[ERROR] Polymarket CLOB {action_label} returned non-dict response: {live_resp!r}"
            )
        if live_resp.get("success") is False or live_resp.get("errorMsg"):
            raise RuntimeError(
                f"[ERROR] Polymarket CLOB {action_label} rejected: {live_resp}"
            )
        exchange_order_id = str(
            live_resp.get("orderID") or live_resp.get("id") or ""
        ).strip()
        if not exchange_order_id:
            raise RuntimeError(
                f"[ERROR] Polymarket CLOB {action_label} missing orderID: {live_resp}"
            )
        status = str(live_resp.get("status") or "").strip().lower()
        return exchange_order_id, status

    @staticmethod
    def _extract_best_ask_bid_with_depth(
        book: Dict[str, Any],
    ) -> tuple[Optional[Decimal], Optional[Decimal], Decimal]:
        """
        Extracts `(best_ask, best_bid, best_ask_depth_usd)` from a Polymarket CLOB `/book`
        payload, summing USD depth (`price * size`) across orders at the top ask price.
        """
        asks_raw = book.get("asks") if isinstance(book, dict) else None
        bids_raw = book.get("bids") if isinstance(book, dict) else None

        parsed_asks: List[tuple[Decimal, Decimal]] = []
        if isinstance(asks_raw, list):
            for level in asks_raw:
                if isinstance(level, dict):
                    px_val = level.get("price")
                    sz_val = level.get("size")
                elif isinstance(level, (list, tuple)) and len(level) >= 2:
                    px_val, sz_val = level[0], level[1]
                elif isinstance(level, (list, tuple)) and level:
                    px_val, sz_val = level[0], "0"
                else:
                    continue
                px_dec = safe_decimal(px_val, Decimal("-1"))
                sz_dec = max(Decimal("0"), safe_decimal(sz_val, Decimal("0")))
                if Decimal("0") < px_dec < Decimal("1"):
                    parsed_asks.append((px_dec, sz_dec))

        bid_prices: List[Decimal] = []
        if isinstance(bids_raw, list):
            for level in bids_raw:
                px_val = (
                    level.get("price")
                    if isinstance(level, dict)
                    else (level[0] if isinstance(level, (list, tuple)) and level else None)
                )
                dec = safe_decimal(px_val, Decimal("-1"))
                if Decimal("0") < dec < Decimal("1"):
                    bid_prices.append(dec)

        best_ask = min((px for px, _ in parsed_asks), default=None)
        best_bid = max(bid_prices) if bid_prices else None
        best_ask_depth_usd = Decimal("0")
        if best_ask is not None:
            for px, sz in parsed_asks:
                if px <= best_ask + Decimal("0.0001") and sz > Decimal("0"):
                    best_ask_depth_usd += px * sz
        return best_ask, best_bid, best_ask_depth_usd

    @staticmethod
    def _extract_best_ask_bid(
        book: Dict[str, Any],
    ) -> tuple[Optional[Decimal], Optional[Decimal]]:
        """Extracts best (lowest) ask and best (highest) bid from a Polymarket CLOB `/book` payload."""
        best_ask, best_bid, _ = PolymarketClient._extract_best_ask_bid_with_depth(book)
        return best_ask, best_bid

    async def _poll_and_finalize_clob_order(
        self,
        clob_client: Any,
        exchange_order_id: str,
        initial_status: str,
        initial_filled_size: Decimal,
        target_size: Decimal,
        effective_mode: ExecutionMode,
    ) -> tuple[Decimal, str]:
        """
        Polls `get_order` until matched/filled or terminal. If not fully matched, cancels any
        unfilled resting remainder and re-reads `get_order` once to capture in-flight partial fills.
        """
        status = initial_status
        filled_size = initial_filled_size
        if status in ("matched", "filled") and filled_size <= Decimal("0"):
            filled_size = target_size

        if status not in ("matched", "filled") and hasattr(clob_client, "get_order"):
            for attempt in range(self._fill_poll_attempts):
                if attempt > 0 and self._fill_poll_interval_sec > 0:
                    await asyncio.sleep(self._fill_poll_interval_sec)
                info = await asyncio.to_thread(clob_client.get_order, exchange_order_id)
                if isinstance(info, dict):
                    ord_status = str(info.get("status") or "").strip().lower()
                    matched_val = safe_decimal(
                        info.get("size_matched") or info.get("sizeMatched"),
                        Decimal("0"),
                    )
                    if matched_val > Decimal("0"):
                        filled_size = matched_val
                    if ord_status:
                        status = ord_status
                    if status in ("matched", "filled"):
                        if filled_size <= Decimal("0"):
                            filled_size = target_size
                        break
                    if status in ("canceled", "cancelled", "rejected", "expired"):
                        break

        if status not in ("matched", "filled"):
            try:
                await self.cancel_order(exchange_order_id, execution_mode=effective_mode)
            except Exception as exc:
                logger.warning(
                    "[WARN] Failed cancelling unfilled Polymarket order %s: %s",
                    exchange_order_id,
                    exc,
                )
            # Re-read order once after cancel to capture any in-flight partial fills
            if hasattr(clob_client, "get_order"):
                try:
                    post_cancel = await asyncio.to_thread(
                        clob_client.get_order, exchange_order_id
                    )
                    if isinstance(post_cancel, dict):
                        post_matched = safe_decimal(
                            post_cancel.get("size_matched")
                            or post_cancel.get("sizeMatched"),
                            Decimal("0"),
                        )
                        if post_matched > filled_size:
                            filled_size = post_matched
                        post_status = str(post_cancel.get("status") or "").strip().lower()
                        if post_status:
                            status = post_status
                except Exception as exc:
                    logger.warning(
                        "[WARN] Post-cancel get_order check failed for Polymarket %s: %s",
                        exchange_order_id,
                        exc,
                    )

        return filled_size, status

    async def place_order(
        self,
        order: ApprovedOrderDTO,
        execution_mode: Optional[ExecutionMode] = None,
    ) -> Dict[str, object]:
        """
        Executes an ApprovedOrderDTO on Polymarket CLOB:
        - PAPER mode: deterministic simulated fill (never touches keys or ClobClient).
        - SEMI_AUTO / FULL_AUTO: inspects live `/book` best ask (preserving net edge >= 0.12),
          signs with `signature_type` + `funder` and `PartialCreateOrderOptions(tick_size, neg_risk)`,
          validates CLOB acceptance, polls fill status, cancels unfilled remainder, and re-reads
          `get_order()` post-cancel to capture in-flight partial fills.
        """
        effective_mode = execution_mode or self._settings.execution_mode
        token_id = order.target_token_id or order.symbol_or_market_id
        tick = (
            order.tick_size
            if Decimal("0") < order.tick_size < Decimal("1")
            else order.sz_decimals_or_tick
        )
        price_dec = round_polymarket_price(
            order.entry_price_limit, tick_size=tick, rounding=ROUND_DOWN
        )
        size_dec = order.position_size_units.quantize(Decimal("0.01"), rounding=ROUND_DOWN)

        if effective_mode == ExecutionMode.PAPER:
            price_rounded = float(price_dec)
            size_rounded = float(size_dec)
            logger.info(
                "[ORDER] PAPER fill on POLYMARKET: %s token=%s sz=%s px=%s",
                order.direction.value,
                token_id,
                size_rounded,
                price_rounded,
            )
            return {
                "status": "ok",
                "mode": "PAPER",
                "order_id": order.order_id,
                "token_id": token_id,
                "direction": order.direction.value,
                "size": size_rounded,
                "filled_size": size_rounded,
                "price": price_rounded,
                "neg_risk": bool(order.neg_risk),
            }

        # Inspect live /book best ask so live BUY crosses spread while keeping net edge >= 0.12
        if self._external_client or not self._external_clob_client:
            try:
                book = await self.fetch_order_book(token_id)
                best_ask, _ = self._extract_best_ask_bid(book)
                if best_ask is not None and best_ask > price_dec:
                    orig_edge = (
                        Decimal(str(max(0.0, float(order.expected_value_ratio))))
                        * order.entry_price_limit
                    )
                    min_net_edge = getattr(
                        self._settings, "polymarket_min_edge", self.MIN_NET_EDGE
                    )
                    max_cross_px = order.entry_price_limit + max(
                        Decimal("0"), orig_edge - min_net_edge
                    )
                    capped_ask = min(best_ask, max_cross_px)
                    if capped_ask > price_dec:
                        price_dec = round_polymarket_price(
                            capped_ask, tick_size=tick, rounding=ROUND_DOWN
                        )
            except Exception as exc:
                logger.warning(
                    "[WARN] Polymarket /book best-ask check failed for %s (using limit %s): %s",
                    token_id,
                    price_dec,
                    exc,
                )

        price_rounded = float(price_dec)
        size_rounded = float(size_dec)

        if size_dec <= Decimal("0") or (price_dec * size_dec) < Decimal("1.00"):
            raise RuntimeError(
                f"[ERROR] Polymarket live order notional < $1.00 after rounding "
                f"(px={price_dec}, sz={size_dec})"
            )

        clob_client = self._get_or_create_clob_client()
        order_args, options, order_type = self._build_clob_order_types(
            price=price_rounded,
            size=size_rounded,
            side_name="BUY",
            token_id=token_id,
            tick_size=tick,
            neg_risk=bool(order.neg_risk),
        )

        def _submit_sync() -> Any:
            signed_order = clob_client.create_order(order_args, options=options)
            return clob_client.post_order(signed_order, order_type)

        live_resp = await asyncio.to_thread(_submit_sync)
        exchange_order_id, status = self._validate_clob_post_response(live_resp, "BUY")

        initial_filled = safe_decimal(
            live_resp.get("size_matched")
            or live_resp.get("sizeMatched")
            or live_resp.get("takingAmount"),
            Decimal("0"),
        )
        filled_size, status = await self._poll_and_finalize_clob_order(
            clob_client=clob_client,
            exchange_order_id=exchange_order_id,
            initial_status=status,
            initial_filled_size=initial_filled,
            target_size=size_dec,
            effective_mode=effective_mode,
        )

        if filled_size <= Decimal("0"):
            raise RuntimeError(
                f"[ERROR] Polymarket CLOB order {exchange_order_id} did not fill "
                f"(status={status}); cancelled resting order"
            )

        logger.info(
            "[ORDER] LIVE order filled on POLYMARKET: token=%s oid=%s filled=%s px=%s neg_risk=%s",
            token_id,
            exchange_order_id,
            filled_size,
            price_rounded,
            order.neg_risk,
        )
        return {
            "status": "ok",
            "mode": "LIVE",
            "order_id": order.order_id,
            "exchange_order_id": exchange_order_id,
            "token_id": token_id,
            "direction": order.direction.value,
            "size": size_rounded,
            "filled_size": float(filled_size),
            "price": price_rounded,
            "neg_risk": bool(order.neg_risk),
            "clob_response": live_resp,
        }

    async def place_sell_order(
        self,
        token_id: str,
        size: Decimal,
        price: Decimal,
        tick_size: Decimal = Decimal("0.01"),
        neg_risk: bool = False,
        execution_mode: Optional[ExecutionMode] = None,
    ) -> Dict[str, Any]:
        """
        Places a live Polymarket CLOB `SELL` exit order (used for SL/TP exits and `/halt` flattening)
        with live `/book` best-bid inspection (bounded by protective floor), explicit
        `PartialCreateOrderOptions(tick_size, neg_risk)`, strict `get_order()` fill verification,
        and fail-closed rejection when `filled_size <= 0`.
        """
        effective_mode = execution_mode or self._settings.execution_mode
        tick = tick_size if Decimal("0") < tick_size < Decimal("1") else Decimal("0.01")
        price_dec = round_polymarket_price(price, tick_size=tick, rounding=ROUND_DOWN)
        size_dec = abs(size).quantize(Decimal("0.01"), rounding=ROUND_DOWN)

        if effective_mode == ExecutionMode.PAPER:
            return {
                "status": "ok",
                "mode": "PAPER",
                "token_id": token_id,
                "filled_size": float(size_dec),
                "price": float(price_dec),
                "neg_risk": bool(neg_risk),
                "fully_filled": True,
            }

        if size_dec <= Decimal("0"):
            return {
                "status": "ok",
                "mode": "LIVE",
                "token_id": token_id,
                "filled_size": 0.0,
                "price": float(price_dec),
                "fully_filled": True,
            }

        # Inspect live /book best bid with protective floor so SELL crosses reliably without flash-crash dumping
        if self._external_client or not self._external_clob_client:
            try:
                book = await self.fetch_order_book(token_id)
                _, best_bid = self._extract_best_ask_bid(book)
                if best_bid is not None:
                    floor_px = round_polymarket_price(
                        max(tick, price_dec * self.SELL_PROTECTIVE_FLOOR_PCT),
                        tick_size=tick,
                        rounding=ROUND_DOWN,
                    )
                    target_sell = best_bid if best_bid >= floor_px else floor_px
                    price_dec = round_polymarket_price(
                        target_sell, tick_size=tick, rounding=ROUND_DOWN
                    )
            except Exception as exc:
                logger.warning(
                    "[WARN] Polymarket /book best-bid check failed for SELL %s (using limit %s): %s",
                    token_id,
                    price_dec,
                    exc,
                )

        clob_client = self._get_or_create_clob_client()
        order_args, options, order_type = self._build_clob_order_types(
            price=float(price_dec),
            size=float(size_dec),
            side_name="SELL",
            token_id=token_id,
            tick_size=tick,
            neg_risk=bool(neg_risk),
        )

        def _submit_sell_sync() -> Any:
            signed_order = clob_client.create_order(order_args, options=options)
            return clob_client.post_order(signed_order, order_type)

        live_resp = await asyncio.to_thread(_submit_sell_sync)
        exchange_order_id, status = self._validate_clob_post_response(live_resp, "SELL")
        initial_filled = safe_decimal(
            live_resp.get("size_matched")
            or live_resp.get("sizeMatched")
            or live_resp.get("makingAmount"),
            Decimal("0"),
        )
        filled_size, status = await self._poll_and_finalize_clob_order(
            clob_client=clob_client,
            exchange_order_id=exchange_order_id,
            initial_status=status,
            initial_filled_size=initial_filled,
            target_size=size_dec,
            effective_mode=effective_mode,
        )

        if filled_size <= Decimal("0"):
            raise RuntimeError(
                f"[ERROR] Polymarket CLOB SELL order {exchange_order_id} did not fill "
                f"(status={status}); cancelled resting order"
            )

        fully_filled = (size_dec - filled_size) <= Decimal("0.01")
        logger.info(
            "[ORDER] LIVE SELL exit verified on POLYMARKET: token=%s oid=%s filled=%s/%s px=%s status=%s neg_risk=%s",
            token_id,
            exchange_order_id,
            filled_size,
            size_dec,
            price_dec,
            status,
            neg_risk,
        )
        return {
            "status": "ok",
            "mode": "LIVE",
            "exchange_order_id": exchange_order_id,
            "token_id": token_id,
            "size": float(size_dec),
            "filled_size": float(filled_size),
            "fully_filled": fully_filled,
            "price": float(price_dec),
            "neg_risk": bool(neg_risk),
            "clob_response": live_resp,
        }

    async def cancel_order(
        self,
        exchange_order_id: str,
        execution_mode: Optional[ExecutionMode] = None,
    ) -> Dict[str, Any]:
        effective_mode = execution_mode or self._settings.execution_mode
        if effective_mode == ExecutionMode.PAPER:
            return {"status": "ok", "mode": "PAPER", "exchange_order_id": exchange_order_id}

        clob_client = self._get_or_create_clob_client()
        resp = await asyncio.to_thread(clob_client.cancel, exchange_order_id)
        logger.info("[ORDER] LIVE cancel_order on POLYMARKET: oid=%s resp=%s", exchange_order_id, resp)
        return {
            "status": "ok",
            "mode": "LIVE",
            "exchange_order_id": exchange_order_id,
            "clob_response": resp,
        }

    async def cancel_all_orders(
        self,
        execution_mode: Optional[ExecutionMode] = None,
    ) -> Dict[str, Any]:
        effective_mode = execution_mode or self._settings.execution_mode
        if effective_mode == ExecutionMode.PAPER:
            return {"status": "ok", "mode": "PAPER"}

        clob_client = self._get_or_create_clob_client()
        resp = await asyncio.to_thread(clob_client.cancel_all)
        logger.info("[ORDER] LIVE cancel_all_orders on POLYMARKET: %s", resp)
        return {"status": "ok", "mode": "LIVE", "clob_response": resp}
