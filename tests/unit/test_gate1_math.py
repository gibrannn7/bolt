import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import List
import aiosqlite
import httpx
import pytest

from src.config.settings import Settings
from src.domain.dtos import (
    CandleDTO,
    HyperliquidAssetContextDTO,
    OISnapshotDTO,
    PolymarketCandidateDTO,
    PolymarketSnapshotDTO,
)
from src.domain.enums import SignalDirection, VenueType
from src.infrastructure.db.repositories import (
    OISnapshotRepository,
    PolymarketSnapshotRepository,
)
from src.infrastructure.db.sqlite_client import SQLiteClient
from src.infrastructure.venues.hyperliquid_client import HyperliquidClient
from src.infrastructure.venues.polymarket_client import PolymarketClient
from src.use_cases.gate1_quant_filter import (
    Gate1QuantFilter,
    calculate_atr_14,
    calculate_daily_vwap,
    calculate_daily_vwap_with_std,
    calculate_directional_clv,
    calculate_rvol,
    calculate_rvol_from_candles,
    calculate_spot_perp_basis_pct,
    calculate_vwap_distance_pct,
    evaluate_btc_macro_regime,
    passes_directional_clv_filter,
)


def _make_candles(
    count: int = 25,
    base_price: Decimal = Decimal("100.0"),
    last_close: Decimal = Decimal("103.0"),
    base_volume: Decimal = Decimal("1000.0"),
    last_volume: Decimal = Decimal("3000.0"),
    high_offset: Decimal = Decimal("0.5"),
    low_offset: Decimal = Decimal("0.5"),
    start_ms: int = 1_760_000_000_000,
    session_swing: Decimal = Decimal("1.5"),
) -> List[CandleDTO]:
    candles: List[CandleDTO] = []
    for i in range(count):
        is_last = i == count - 1
        if is_last:
            open_px = base_price
            close_px = last_close
            vol = last_volume
            high_px = max(open_px, close_px) + high_offset
            low_px = min(open_px, close_px) - low_offset
        else:
            if last_close < base_price:
                offset = session_swing if (i % 2 == 0) else -session_swing
            else:
                offset = -session_swing if (i % 2 == 0) else session_swing
            bar_px = base_price + offset
            open_px = bar_px
            close_px = bar_px
            vol = base_volume
            high_px = bar_px + high_offset
            low_px = bar_px - low_offset
        candles.append(
            CandleDTO(
                timestamp_open_ms=start_ms + i * 900_000,
                timestamp_close_ms=start_ms + (i + 1) * 900_000,
                symbol="SOL",
                interval="15m",
                open=open_px,
                high=high_px,
                low=low_px,
                close=close_px,
                volume=vol,
                num_trades=100,
            )
        )
    return candles


def test_rvol_vwap_and_atr_calculations() -> None:
    volumes = [100.0] * 20 + [250.0]
    rvol = calculate_rvol(volumes, window=20)
    assert rvol == pytest.approx(2.5)

    # NaN / Inf inputs return safe 0.0 instead of propagating NaN
    assert calculate_rvol([100.0] * 20 + [float("nan")], window=20) == 0.0
    assert calculate_rvol([100.0] * 20 + [float("inf")], window=20) == 0.0

    candles = _make_candles(
        count=21,
        base_price=Decimal("100.0"),
        last_close=Decimal("100.0"),
        base_volume=Decimal("500.0"),
        last_volume=Decimal("1500.0"),
        high_offset=Decimal("2.0"),
        low_offset=Decimal("2.0"),
        session_swing=Decimal("0.0"),
    )
    vwap = calculate_daily_vwap(candles)
    assert float(vwap) == pytest.approx(100.0, rel=1e-5)

    vwap_dist = calculate_vwap_distance_pct(Decimal("104.0"), vwap)
    assert vwap_dist == pytest.approx(0.04, rel=1e-5)

    atr = calculate_atr_14(candles, period=14)
    assert float(atr) == pytest.approx(4.0, rel=1e-5)


def test_rvol_unclosed_forming_candle_and_21_closed_bar_requirement() -> None:
    # 21 closed bars (baseline 1000, last closed = 2800 -> RVOL=2.8) + 1 forming bar at minute 1 (tiny vol=100)
    base_start = 1_760_000_000_000
    closed = _make_candles(
        count=21,
        base_volume=Decimal("1000.0"),
        last_volume=Decimal("2800.0"),
        start_ms=base_start,
    )
    forming_open = closed[-1].timestamp_close_ms
    forming_close = forming_open + 900_000
    forming_early = CandleDTO(
        timestamp_open_ms=forming_open,
        timestamp_close_ms=forming_close,
        symbol="SOL",
        interval="15m",
        open=Decimal("103.0"),
        high=Decimal("103.5"),
        low=Decimal("102.5"),
        close=Decimal("103.2"),
        volume=Decimal("100.0"),
        num_trades=10,
    )
    # At 60s into forming bar (< 180s), must ignore forming partial volume and preserve closed RVOL=2.8
    rvol_early, closed_cnt = calculate_rvol_from_candles(
        closed + [forming_early], window=20, now_ms=forming_open + 60_000
    )
    assert closed_cnt == 21
    assert rvol_early == pytest.approx(2.8)

    # At 300s (5 min = 1/3 bar) with volume=1200 -> normalized = 3600 -> RVOL vs SMA(~1090) > 3.2
    forming_mid = forming_early.model_copy(update={"volume": Decimal("1200.0")})
    rvol_mid, _ = calculate_rvol_from_candles(
        closed + [forming_mid], window=20, now_ms=forming_open + 300_000
    )
    assert rvol_mid > 3.2

    # Fewer than 21 closed candles must be rejected by evaluate_hyperliquid_asset
    short_series = _make_candles(count=18)
    gate1 = Gate1QuantFilter()
    asset = HyperliquidAssetContextDTO(
        coin="DOGE",
        asset_index=5,
        sz_decimals=0,
        max_leverage=20,
        day_ntl_vlm=Decimal("15000000"),
        funding_hourly=0.00001,
        open_interest=50000.0,
        mark_px=Decimal("0.20"),
        mid_px=Decimal("0.20"),
        oracle_px=Decimal("0.20"),
        prev_day_px=Decimal("0.19"),
    )
    assert (
        gate1.evaluate_hyperliquid_asset(
            asset=asset,
            candles_15m=short_series,
            oi_delta_1h_pct=0.08,
            btc_1h_return_pct=0.01,
        )
        is None
    )


def test_btc_macro_regime_filter() -> None:
    assert (
        evaluate_btc_macro_regime(
            btc_1h_return_pct=-0.025,
            asset_1h_return_pct=0.010,
            proposed_direction=SignalDirection.LONG,
        )
        is False
    )
    assert (
        evaluate_btc_macro_regime(
            btc_1h_return_pct=-0.025,
            asset_1h_return_pct=0.020,
            proposed_direction=SignalDirection.LONG,
        )
        is True
    )
    assert (
        evaluate_btc_macro_regime(
            btc_1h_return_pct=-0.035,
            asset_1h_return_pct=-0.020,
            proposed_direction=SignalDirection.SHORT,
        )
        is True
    )


def test_gate1_hyperliquid_long_short_and_sz_decimals_zero() -> None:
    gate1 = Gate1QuantFilter()
    candles_long = _make_candles(
        count=21,
        base_price=Decimal("100.0"),
        last_close=Decimal("103.0"),
        base_volume=Decimal("1000.0"),
        last_volume=Decimal("3000.0"),
    )
    asset_long = HyperliquidAssetContextDTO(
        coin="DOGE",
        asset_index=1,
        sz_decimals=0,  # Integer lot coin!
        max_leverage=20,
        day_ntl_vlm=Decimal("15000000"),
        funding_hourly=0.00002,
        open_interest=50000.0,
        mark_px=Decimal("103.0"),
        mid_px=Decimal("103.0"),
        oracle_px=Decimal("103.0"),
        prev_day_px=Decimal("99.0"),
        impact_bid_px=Decimal("102.95"),
        impact_ask_px=Decimal("103.05"),
    )

    anomaly_long = gate1.evaluate_hyperliquid_asset(
        asset=asset_long,
        candles_15m=candles_long,
        oi_delta_1h_pct=0.065,
        btc_1h_return_pct=0.005,
    )
    assert anomaly_long is not None
    assert anomaly_long.venue == VenueType.HYPERLIQUID
    assert anomaly_long.proposed_direction == SignalDirection.LONG
    assert anomaly_long.sz_decimals == 0
    assert anomaly_long.sz_decimals_or_tick == Decimal("1")
    assert anomaly_long.rvol_ratio == pytest.approx(3.0)

    # Reject LONG when overextended (> 2.2 * vwap_std / > +10.0% ceiling)
    asset_overextended = asset_long.model_copy(
        update={
            "mid_px": Decimal("112.0"),
            "mark_px": Decimal("112.0"),
            "oracle_px": Decimal("112.0"),
        }
    )
    assert (
        gate1.evaluate_hyperliquid_asset(
            asset=asset_overextended,
            candles_15m=candles_long,
            oi_delta_1h_pct=0.065,
            btc_1h_return_pct=0.005,
        )
        is None
    )

    # Symmetric SHORT breakdown candidate
    candles_short = _make_candles(
        count=21,
        base_price=Decimal("100.0"),
        last_close=Decimal("97.5"),
        base_volume=Decimal("1000.0"),
        last_volume=Decimal("2800.0"),
    )
    asset_short = asset_long.model_copy(
        update={
            "mid_px": Decimal("97.5"),
            "mark_px": Decimal("97.5"),
            "oracle_px": Decimal("97.5"),
            "funding_hourly": -0.00001,
        }
    )
    anomaly_short = gate1.evaluate_hyperliquid_asset(
        asset=asset_short,
        candles_15m=candles_short,
        oi_delta_1h_pct=0.07,
        btc_1h_return_pct=-0.01,
    )
    assert anomaly_short is not None
    assert anomaly_short.proposed_direction == SignalDirection.SHORT
    assert anomaly_short.clv_ratio is not None and anomaly_short.clv_ratio >= 0.60
    assert anomaly_short.vwap_zscore is not None and anomaly_short.vwap_zscore < 0.0


def test_gate1_polymarket_short_horizon_filter() -> None:
    gate1 = Gate1QuantFilter()
    valid_candidate = PolymarketCandidateDTO(
        market_id="703257",
        question="Will the Fed cut rates by 25bps tomorrow?",
        condition_id="0xabc123",
        yes_token_id="tok-yes-1",
        no_token_id="tok-no-1",
        yes_price=Decimal("0.42"),
        no_price=Decimal("0.58"),
        midpoint_yes=Decimal("0.42"),
        spread_yes=Decimal("0.02"),
        volume_usd=Decimal("85000"),
        volume_24h_usd=Decimal("45000"),
        liquidity_usd=Decimal("25000"),
        hours_to_resolution=18.5,
        minimum_tick_size=Decimal("0.01"),
        neg_risk=True,
    )
    # Warmup (no 1h snapshot) MUST return None (wait for 1h history just like Hyperliquid)
    assert gate1.evaluate_polymarket_market(valid_candidate) is None
    assert (
        gate1.evaluate_polymarket_market(
            valid_candidate, pm_price_delta_1h=0.06, is_warmup=True
        )
        is None
    )

    # Genuine 1h odds movement >= 0.025 paired with >= $5,000 1h volume passes
    anomaly = gate1.evaluate_polymarket_market(
        valid_candidate,
        pm_price_delta_1h=0.025,
        volume_total_1h_ago=80000.0,
    )
    assert anomaly is not None
    assert anomaly.venue == VenueType.POLYMARKET
    assert anomaly.target_token_id == "tok-yes-1"
    assert anomaly.no_token_id == "tok-no-1"
    assert anomaly.tick_size == Decimal("0.01")
    assert anomaly.market_volume_usd == Decimal("85000")
    assert anomaly.neg_risk is True

    # Major 1h odds shift >= 0.050 passes with >= $2,000 1h volume
    major_shift_anom = gate1.evaluate_polymarket_market(
        valid_candidate,
        pm_price_delta_1h=-0.050,
        volume_total_1h_ago=82500.0,
    )
    assert major_shift_anom is not None
    assert major_shift_anom.pm_price_delta_1h == pytest.approx(-0.05)

    # Major 1h odds shift >= 0.050 with thin (< $2,000) 1h volume MUST be rejected
    assert (
        gate1.evaluate_polymarket_market(
            valid_candidate,
            pm_price_delta_1h=-0.055,
            volume_total_1h_ago=84500.0,
        )
        is None
    )

    # Flat odds (+0.005) with huge volume surge (+$15,000) MUST be rejected
    assert (
        gate1.evaluate_polymarket_market(
            valid_candidate,
            pm_price_delta_1h=0.005,
            volume_total_1h_ago=70000.0,
        )
        is None
    )

    # Moderate shift (+0.030) without >= $5,000 1h volume MUST be rejected
    assert (
        gate1.evaluate_polymarket_market(
            valid_candidate,
            pm_price_delta_1h=0.030,
            volume_total_1h_ago=82000.0,
        )
        is None
    )

    # Sub-$50,000 liquidity MUST be rejected even on a major odds shift
    low_liq = valid_candidate.model_copy(update={"volume_usd": Decimal("49999")})
    assert gate1.evaluate_polymarket_market(low_liq, pm_price_delta_1h=0.060) is None

    # Sports & esports noise MUST be filtered out even on major odds shifts
    for sports_q in (
        "Lakers vs. Celtics: Who wins?",
        "Will Team Spirit win CS2 Major?",
        "Dota 2 ESL One Finals winner?",
        "League of Legends Worlds winner?",
        "Valorant Masters match winner?",
        "NBA Eastern Conference winner?",
        "NFL Sunday Night Football winner?",
        "NHL Stanley Cup game winner?",
        "MLB World Series Game 1?",
        "Premier League Arsenal match?",
        "La Liga title match?",
        "Champions League Quarterfinal?",
        "UFC 312 Main Event winner?",
        "Wimbledon Tennis Final winner?",
    ):
        sports_cand = valid_candidate.model_copy(update={"question": sports_q})
        assert (
            gate1.evaluate_polymarket_market(
                sports_cand, pm_price_delta_1h=0.070, volume_total_1h_ago=75000.0
            )
            is None
        ), f"Failed to filter sports question: {sports_q}"

    wide_spread = valid_candidate.model_copy(update={"spread_yes": Decimal("0.05")})
    assert (
        gate1.evaluate_polymarket_market(
            wide_spread, pm_price_delta_1h=0.060, volume_total_1h_ago=75000.0
        )
        is None
    )

    long_horizon = valid_candidate.model_copy(update={"hours_to_resolution": 96.0})
    assert (
        gate1.evaluate_polymarket_market(
            long_horizon, pm_price_delta_1h=0.060, volume_total_1h_ago=75000.0
        )
        is None
    )

    tail_prob = valid_candidate.model_copy(update={"midpoint_yes": Decimal("0.08")})
    assert (
        gate1.evaluate_polymarket_market(
            tail_prob, pm_price_delta_1h=0.060, volume_total_1h_ago=75000.0
        )
        is None
    )


@pytest.mark.asyncio
async def test_venue_clients_parsing_pagination_and_error_isolation() -> None:
    now_utc = datetime(2026, 11, 16, 8, 0, 0, tzinfo=timezone.utc)
    end_date_iso = (now_utc + timedelta(hours=24)).isoformat().replace("+00:00", "Z")
    gamma_requests: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/info"):
            body = json.loads(request.content.decode("utf-8"))
            if body.get("type") == "metaAndAssetCtxs":
                return httpx.Response(
                    200,
                    json=[
                        {
                            "universe": [
                                {"name": "BTC", "szDecimals": 5, "maxLeverage": 50},
                                {"name": "HYPE", "szDecimals": 2, "maxLeverage": 20},
                                {"name": "BADCOIN", "szDecimals": 0, "maxLeverage": 10},
                            ]
                        },
                        [
                            {
                                "dayNtlVlm": "500000000.0",
                                "funding": "0.0000125",
                                "openInterest": "12000.0",
                                "markPx": "90000.0",
                                "midPx": "",  # Empty string must fallback cleanly to markPx!
                                "oraclePx": "90000.0",
                                "prevDayPx": "89000.0",
                                "impactPxs": ["89999.0", "90001.0"],
                            },
                            {
                                "dayNtlVlm": "25000000.0",
                                "funding": "0.0000100",
                                "openInterest": "850000.0",
                                "markPx": "25.40",
                                "midPx": "25.41",
                                "oraclePx": "25.39",
                                "prevDayPx": "24.00",
                                "impactPxs": ["25.40", "25.42"],
                            },
                            {
                                "dayNtlVlm": "10000000.0",
                                "funding": "0.0000100",
                                "openInterest": "100000.0",
                                "markPx": "1.00",
                                "midPx": "1.00",
                                "oraclePx": "1.00",
                                "prevDayPx": "1.00",
                            },
                        ],
                    ],
                )
            if body.get("type") == "candleSnapshot":
                coin = body["req"]["coin"]
                if coin == "BADCOIN":
                    return httpx.Response(500, json={"error": "simulated coin failure"})
                base_ms = 1_760_000_000_000
                candles_json = []
                for i in range(21):
                    if coin == "HYPE":
                        if i == 20:
                            o_px, h_px, l_px, c_px, vol = "24.70", "25.50", "24.60", "25.41", "3000.0"
                        else:
                            bar = "24.40" if (i % 2 == 0) else "25.00"
                            o_px, h_px, l_px, c_px, vol = bar, str(Decimal(bar) + Decimal("0.10")), str(Decimal(bar) - Decimal("0.10")), bar, "1000.0"
                    else:
                        o_px, h_px, l_px, c_px, vol = "90000.0", "90100.0", "89900.0", "90000.0", "1000.0"
                    candles_json.append(
                        {
                            "t": base_ms + i * 900_000,
                            "T": base_ms + (i + 1) * 900_000,
                            "s": coin,
                            "i": "15m",
                            "o": o_px,
                            "h": h_px,
                            "l": l_px,
                            "c": c_px,
                            "v": vol,
                            "n": 100,
                        }
                    )
                return httpx.Response(200, json=candles_json)
        if "/markets/99001" in url:
            return httpx.Response(
                200,
                json={
                    "id": "99001",
                    "closed": True,
                    "outcomes": '["Yes", "No"]',
                    "outcomePrices": '["0.00", "1.00"]',
                },
            )
        if "/markets" in url:
            gamma_requests.append(dict(request.url.params))
            return httpx.Response(
                200,
                json=[
                    {
                        "id": "99001",
                        "question": "Will ETH close above $3500 tomorrow?",
                        "conditionId": "0x99001",
                        "outcomes": '["Yes", "No"]',
                        "outcomePrices": '["0.52", "0.48"]',
                        "clobTokenIds": '["yes-token-99001", "no-token-99001"]',
                        "volume": "120000.50",
                        "endDate": end_date_iso,
                        "orderPriceMinTickSize": "0.01",
                        "closed": False,
                        "active": True,
                        "enableOrderBook": True,
                        "acceptingOrders": True,
                        "negRisk": True,
                    },
                    {
                        "id": "99002-paused",
                        "question": "Paused market should be excluded",
                        "conditionId": "0x99002",
                        "outcomes": '["Yes", "No"]',
                        "outcomePrices": '["0.50", "0.50"]',
                        "clobTokenIds": '["yes-99002", "no-99002"]',
                        "volume": "150000.00",
                        "endDate": end_date_iso,
                        "orderPriceMinTickSize": "0.01",
                        "closed": False,
                        "active": True,
                        "enableOrderBook": True,
                        "acceptingOrders": False,
                    },
                ],
            )
        if url.endswith("/spreads"):
            return httpx.Response(200, json={"yes-token-99001": "0.02"})
        if url.endswith("/midpoints"):
            return httpx.Response(200, json={"yes-token-99001": "0.52"})
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as mock_http:
        settings = Settings(_env_file=None)  # type: ignore[call-arg]
        hl_client = HyperliquidClient(
            settings=settings, http_client=mock_http, max_retries=1, base_backoff_sec=0.01
        )
        ctxs = await hl_client.fetch_meta_and_asset_ctxs()
        assert len(ctxs) == 3
        assert ctxs[0].mid_px == Decimal("90000.0")  # Empty midPx safely fell back to markPx

        # Single coin candle HTTP 500 (BADCOIN) must NOT abort scan for HYPE!
        gate1 = Gate1QuantFilter(hyperliquid_client=hl_client)
        hl_anomalies = await gate1.scan_hyperliquid(
            oi_deltas={"BTC": 0.01, "HYPE": 0.08, "BADCOIN": 0.12}
        )
        assert len(hl_anomalies) == 1
        assert hl_anomalies[0].symbol_or_market_id == "HYPE"

        pm_client = PolymarketClient(settings=settings, http_client=mock_http)
        candidates = await pm_client.discover_short_horizon_markets(now_utc=now_utc)
        assert len(candidates) == 1  # acceptingOrders=False market excluded
        assert candidates[0].yes_token_id == "yes-token-99001"
        assert candidates[0].no_token_id == "no-token-99001"
        assert candidates[0].neg_risk is True
        assert gamma_requests[0]["enableOrderBook"] == "true"
        assert "end_date_min" in gamma_requests[0]
        assert "end_date_max" in gamma_requests[0]

        status = await pm_client.fetch_market_status("99001")
        assert status is not None
        assert status["resolved"] is True
        assert status["winning_outcome"] == "NO"


def _sample_hl_asset(
    price: Decimal = Decimal("103.0"),
    mark_px: Decimal | None = None,
    oracle_px: Decimal | None = None,
    funding_hourly: float = 0.00001,
) -> HyperliquidAssetContextDTO:
    m_px = mark_px if mark_px is not None else price
    o_px = oracle_px if oracle_px is not None else price
    return HyperliquidAssetContextDTO(
        coin="SOL",
        asset_index=2,
        sz_decimals=2,
        max_leverage=20,
        day_ntl_vlm=Decimal("25000000"),
        funding_hourly=funding_hourly,
        open_interest=250000.0,
        mark_px=m_px,
        mid_px=price,
        oracle_px=o_px,
        prev_day_px=Decimal("100.0"),
        impact_bid_px=price - Decimal("0.05"),
        impact_ask_px=price + Decimal("0.05"),
    )


def test_v11_clv_wick_rejection_filter() -> None:
    gate1 = Gate1QuantFilter()
    base_candles = _make_candles(
        count=21,
        base_price=Decimal("100.0"),
        last_close=Decimal("103.0"),
        base_volume=Decimal("1000.0"),
        last_volume=Decimal("3000.0"),
        session_swing=Decimal("1.5"),
    )
    asset_long = _sample_hl_asset(price=Decimal("103.0"))

    # 1. Strong bullish close: open=100, low=99.5, high=103.5, close=103.0 -> CLV = 3.5/4.0 = 0.875 >= 0.60
    good_long = gate1.evaluate_hyperliquid_asset(
        asset=asset_long,
        candles_15m=base_candles,
        oi_delta_1h_pct=0.08,
        btc_1h_return_pct=0.005,
    )
    assert good_long is not None
    assert good_long.proposed_direction == SignalDirection.LONG
    assert good_long.clv_ratio == pytest.approx(0.875, rel=1e-4)

    # 2. Upper-wick shooting star rejection: open=100, low=99.5, high=107.0, close=103.0 -> CLV = 3.5/7.5 = 0.4667 < 0.60
    wick_long_candles = list(base_candles)
    wick_long_candles[-1] = base_candles[-1].model_copy(
        update={"high": Decimal("107.0"), "close": Decimal("103.0")}
    )
    assert (
        gate1.evaluate_hyperliquid_asset(
            asset=asset_long,
            candles_15m=wick_long_candles,
            oi_delta_1h_pct=0.08,
            btc_1h_return_pct=0.005,
        )
        is None
    )

    # 3. Red candle above VWAP (close <= open) must be rejected for LONG even if CLV >= 0.60
    red_above_vwap = list(base_candles)
    red_above_vwap[-1] = base_candles[-1].model_copy(
        update={
            "open": Decimal("103.5"),
            "high": Decimal("103.6"),
            "low": Decimal("100.0"),
            "close": Decimal("103.0"),
        }
    )
    assert calculate_directional_clv(red_above_vwap[-1], SignalDirection.LONG) >= 0.60  # type: ignore[operator]
    assert passes_directional_clv_filter(red_above_vwap[-1], SignalDirection.LONG)[0] is False
    assert (
        gate1.evaluate_hyperliquid_asset(
            asset=asset_long,
            candles_15m=red_above_vwap,
            oi_delta_1h_pct=0.08,
            btc_1h_return_pct=0.005,
        )
        is None
    )

    # 4. SHORT lower-wick rejection hammer (high=100.5, low=93.0, close=97.5 -> CLV = 3.0/7.5 = 0.40 < 0.60)
    short_candles = _make_candles(
        count=21,
        base_price=Decimal("100.0"),
        last_close=Decimal("97.5"),
        base_volume=Decimal("1000.0"),
        last_volume=Decimal("3000.0"),
        session_swing=Decimal("1.5"),
    )
    asset_short = _sample_hl_asset(price=Decimal("97.5"), funding_hourly=-0.00001)
    assert (
        gate1.evaluate_hyperliquid_asset(
            asset=asset_short,
            candles_15m=short_candles,
            oi_delta_1h_pct=0.08,
            btc_1h_return_pct=-0.01,
        )
        is not None
    )
    wick_short_candles = list(short_candles)
    wick_short_candles[-1] = short_candles[-1].model_copy(
        update={"low": Decimal("93.0"), "close": Decimal("97.5")}
    )
    assert (
        gate1.evaluate_hyperliquid_asset(
            asset=asset_short,
            candles_15m=wick_short_candles,
            oi_delta_1h_pct=0.08,
            btc_1h_return_pct=-0.01,
        )
        is None
    )


def test_v11_spot_perp_basis_guard() -> None:
    gate1 = Gate1QuantFilter()
    assert calculate_spot_perp_basis_pct(Decimal("100.50"), Decimal("100.00")) == pytest.approx(0.50)
    assert calculate_spot_perp_basis_pct(Decimal("99.50"), Decimal("100.00")) == pytest.approx(-0.50)
    assert calculate_spot_perp_basis_pct(Decimal("100.00"), Decimal("0")) is None

    long_candles = _make_candles(
        count=21,
        base_price=Decimal("100.0"),
        last_close=Decimal("103.0"),
        session_swing=Decimal("1.5"),
    )
    # +0.40% basis passes LONG
    ok_long_asset = _sample_hl_asset(
        price=Decimal("103.0"),
        mark_px=Decimal("103.412"),
        oracle_px=Decimal("103.000"),
    )
    res_long = gate1.evaluate_hyperliquid_asset(
        asset=ok_long_asset,
        candles_15m=long_candles,
        oi_delta_1h_pct=0.08,
        btc_1h_return_pct=0.005,
    )
    assert res_long is not None
    assert res_long.spot_perp_basis_pct == pytest.approx(0.4, abs=1e-3)

    # +0.55% basis (> +0.45%) rejects LONG
    hot_long_asset = _sample_hl_asset(
        price=Decimal("103.0"),
        mark_px=Decimal("103.5665"),
        oracle_px=Decimal("103.000"),
    )
    assert (
        gate1.evaluate_hyperliquid_asset(
            asset=hot_long_asset,
            candles_15m=long_candles,
            oi_delta_1h_pct=0.08,
            btc_1h_return_pct=0.005,
        )
        is None
    )

    short_candles = _make_candles(
        count=21,
        base_price=Decimal("100.0"),
        last_close=Decimal("97.5"),
        session_swing=Decimal("1.5"),
    )
    # -0.40% basis passes SHORT
    ok_short_asset = _sample_hl_asset(
        price=Decimal("97.5"),
        mark_px=Decimal("97.110"),
        oracle_px=Decimal("97.500"),
        funding_hourly=-0.00001,
    )
    res_short = gate1.evaluate_hyperliquid_asset(
        asset=ok_short_asset,
        candles_15m=short_candles,
        oi_delta_1h_pct=0.08,
        btc_1h_return_pct=-0.01,
    )
    assert res_short is not None
    assert res_short.spot_perp_basis_pct == pytest.approx(-0.4, abs=1e-3)

    # -0.55% basis (< -0.45%) rejects SHORT
    cold_short_asset = _sample_hl_asset(
        price=Decimal("97.5"),
        mark_px=Decimal("96.96375"),
        oracle_px=Decimal("97.500"),
        funding_hourly=-0.00001,
    )
    assert (
        gate1.evaluate_hyperliquid_asset(
            asset=cold_short_asset,
            candles_15m=short_candles,
            oi_delta_1h_pct=0.08,
            btc_1h_return_pct=-0.01,
        )
        is None
    )


def test_v11_dynamic_vwap_stddev_band_and_near_zero_ceiling() -> None:
    gate1 = Gate1QuantFilter()

    # 1. Normal session dispersion (vwap_std ~ 1.55 -> 2.2 * std ~ 3.41)
    candles_normal = _make_candles(
        count=21,
        base_price=Decimal("100.0"),
        last_close=Decimal("103.0"),
        session_swing=Decimal("1.5"),
    )
    vwap, vwap_std = calculate_daily_vwap_with_std(candles_normal)
    assert float(vwap) == pytest.approx(100.26, abs=0.05)
    assert float(vwap_std) == pytest.approx(1.55, abs=0.05)

    # +5.0% above VWAP would have passed legacy +8% static cap, but exceeds 2.2 * vwap_std (~3.4%) -> REJECTED!
    over_z_asset = _sample_hl_asset(price=Decimal("105.0"))
    assert (
        gate1.evaluate_hyperliquid_asset(
            asset=over_z_asset,
            candles_15m=candles_normal,
            oi_delta_1h_pct=0.08,
            btc_1h_return_pct=0.005,
        )
        is None
    )

    # 2. High-volatility regime (session_swing=5.5 -> vwap_std ~ 5.3 -> 2.2 * std ~ 11.6):
    # +9.0% is inside 2.2*std and <= +10.0% safety ceiling -> PASSES!
    # +11.0% exceeds hard +10.0% safety ceiling -> REJECTED!
    candles_high_vol = _make_candles(
        count=21,
        base_price=Decimal("100.0"),
        last_close=Decimal("109.0"),
        session_swing=Decimal("5.5"),
    )
    res_hv_ok = gate1.evaluate_hyperliquid_asset(
        asset=_sample_hl_asset(price=Decimal("109.0")),
        candles_15m=candles_high_vol,
        oi_delta_1h_pct=0.08,
        btc_1h_return_pct=0.005,
    )
    assert res_hv_ok is not None
    assert res_hv_ok.vwap_zscore is not None and 0.0 < res_hv_ok.vwap_zscore <= 2.2

    assert (
        gate1.evaluate_hyperliquid_asset(
            asset=_sample_hl_asset(price=Decimal("112.0")),
            candles_15m=candles_high_vol,
            oi_delta_1h_pct=0.08,
            btc_1h_return_pct=0.005,
        )
        is None
    )

    # 3. Near-zero vwap_std early in UTC session (all bars have identical typical price = 100.0)
    # Falls back safely to <= +10.0% hard ceiling with vwap_zscore=None.
    flat_tp_candles: List[CandleDTO] = []
    start_ms = 1_760_000_000_000
    for i in range(21):
        if i == 20:
            # Typical price = (100.75 + 98.75 + 100.50) / 3 = 100.0 -> vwap_std == 0.0, close > open, CLV = 1.75/2.0 = 0.875
            flat_tp_candles.append(
                CandleDTO(
                    timestamp_open_ms=start_ms + i * 900_000,
                    timestamp_close_ms=start_ms + (i + 1) * 900_000,
                    symbol="SOL",
                    interval="15m",
                    open=Decimal("99.50"),
                    high=Decimal("100.75"),
                    low=Decimal("98.75"),
                    close=Decimal("100.50"),
                    volume=Decimal("3000.0"),
                    num_trades=100,
                )
            )
        else:
            flat_tp_candles.append(
                CandleDTO(
                    timestamp_open_ms=start_ms + i * 900_000,
                    timestamp_close_ms=start_ms + (i + 1) * 900_000,
                    symbol="SOL",
                    interval="15m",
                    open=Decimal("100.00"),
                    high=Decimal("100.50"),
                    low=Decimal("99.50"),
                    close=Decimal("100.00"),
                    volume=Decimal("1000.0"),
                    num_trades=100,
                )
            )
    vwap_flat, std_flat = calculate_daily_vwap_with_std(flat_tp_candles)
    assert float(vwap_flat) == pytest.approx(100.0)
    assert float(std_flat) == pytest.approx(0.0)

    res_early_ok = gate1.evaluate_hyperliquid_asset(
        asset=_sample_hl_asset(price=Decimal("105.0")),
        candles_15m=flat_tp_candles,
        oi_delta_1h_pct=0.08,
        btc_1h_return_pct=0.005,
    )
    assert res_early_ok is not None
    assert res_early_ok.vwap_zscore is None

    assert (
        gate1.evaluate_hyperliquid_asset(
            asset=_sample_hl_asset(price=Decimal("111.0")),
            candles_15m=flat_tp_candles,
            oi_delta_1h_pct=0.08,
            btc_1h_return_pct=0.005,
        )
        is None
    )


@pytest.mark.asyncio
async def test_v11_oi_4quadrant_liquidation_exhaustion_and_funding_migration(
    tmp_path: Path,
) -> None:
    # 1. Verify idempotent ALTER TABLE migration adds `funding_rate` to a legacy hl_oi_snapshots table
    db_path = tmp_path / "legacy_oi.db"
    async with aiosqlite.connect(str(db_path)) as raw_conn:
        await raw_conn.execute(
            """
            CREATE TABLE hl_oi_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                coin TEXT NOT NULL,
                timestamp_epoch_ms INTEGER NOT NULL,
                open_interest REAL NOT NULL,
                mark_px REAL NOT NULL
            )
            """
        )
        await raw_conn.commit()

    db_client = SQLiteClient(str(db_path))
    await db_client.initialize()
    try:
        oi_repo = OISnapshotRepository(db_client)
        now_ms = 1_760_100_000_000
        await oi_repo.insert_snapshots_bulk(
            [
                OISnapshotDTO(
                    coin="SOL",
                    timestamp_epoch_ms=now_ms - 3_600_000,
                    open_interest=100_000.0,
                    mark_px=100.0,
                    funding_rate=0.000010,
                ),
                OISnapshotDTO(
                    coin="SOL",
                    timestamp_epoch_ms=now_ms - 900_000,
                    open_interest=112_000.0,
                    mark_px=104.0,
                    funding_rate=0.000020,
                ),
            ]
        )
        deltas = await oi_repo.get_microstructure_deltas(
            coin="SOL",
            current_oi=108_000.0,
            current_funding_rate=0.000025,
            current_epoch_ms=now_ms,
        )
        assert deltas["oi_delta_1h_pct"] == pytest.approx(0.08)
        assert deltas["oi_delta_15m_pct"] == pytest.approx((108_000.0 - 112_000.0) / 112_000.0)
        assert deltas["funding_rate_1h_delta"] == pytest.approx(0.000015)

        gate1 = Gate1QuantFilter()
        long_candles = _make_candles(
            count=21,
            base_price=Decimal("100.0"),
            last_close=Decimal("103.0"),
            session_swing=Decimal("1.5"),
        )
        asset_long = _sample_hl_asset(price=Decimal("103.0"))

        # 2. Liquidation exhaustion guard: oi_delta_15m_pct <= -0.03 (-3.57%) MUST REJECT
        assert deltas["oi_delta_15m_pct"] is not None and deltas["oi_delta_15m_pct"] <= -0.03
        assert (
            gate1.evaluate_hyperliquid_asset(
                asset=asset_long,
                candles_15m=long_candles,
                oi_delta_1h_pct=deltas["oi_delta_1h_pct"],
                oi_delta_15m_pct=deltas["oi_delta_15m_pct"],
                funding_rate_1h_delta=deltas["funding_rate_1h_delta"],
                btc_1h_return_pct=0.005,
            )
            is None
        )

        # Healthy 15m OI continuation (-0.01 > -0.03) PASSES and records funding_rate_1h_delta
        res_ok = gate1.evaluate_hyperliquid_asset(
            asset=asset_long,
            candles_15m=long_candles,
            oi_delta_1h_pct=deltas["oi_delta_1h_pct"],
            oi_delta_15m_pct=-0.01,
            funding_rate_1h_delta=deltas["funding_rate_1h_delta"],
            btc_1h_return_pct=0.005,
        )
        assert res_ok is not None
        assert res_ok.funding_rate_1h_delta == pytest.approx(0.000015)

        # 3. OI 4-Quadrant alignment:
        # LONG must reject when 1h price return <= 0 (bar -5 had higher close than bar -1)
        long_neg_1h = list(long_candles)
        long_neg_1h[-5] = long_candles[-5].model_copy(update={"close": Decimal("104.5")})
        assert (
            gate1.evaluate_hyperliquid_asset(
                asset=asset_long,
                candles_15m=long_neg_1h,
                oi_delta_1h_pct=0.08,
                oi_delta_15m_pct=0.01,
                btc_1h_return_pct=0.005,
            )
            is None
        )

        # SHORT must reject when 1h price return >= 0 (bar -5 had lower close than bar -1)
        short_candles = _make_candles(
            count=21,
            base_price=Decimal("100.0"),
            last_close=Decimal("97.5"),
            session_swing=Decimal("1.5"),
        )
        short_pos_1h = list(short_candles)
        short_pos_1h[-5] = short_candles[-5].model_copy(update={"close": Decimal("96.0")})
        asset_short = _sample_hl_asset(price=Decimal("97.5"), funding_hourly=-0.00001)
        assert (
            gate1.evaluate_hyperliquid_asset(
                asset=asset_short,
                candles_15m=short_pos_1h,
                oi_delta_1h_pct=0.08,
                oi_delta_15m_pct=0.01,
                btc_1h_return_pct=-0.01,
            )
            is None
        )
    finally:
        await db_client.close()


@pytest.mark.asyncio
async def test_v11_polymarket_1h_price_shift_turnover_and_warmup(tmp_path: Path) -> None:
    db_path = tmp_path / "pm_snaps.db"
    db_client = SQLiteClient(str(db_path))
    await db_client.initialize()
    try:
        pm_repo = PolymarketSnapshotRepository(db_client)
        now_utc = datetime.now(timezone.utc).replace(microsecond=0)
        now_ms = int(now_utc.timestamp() * 1000)
        end_iso = (now_utc + timedelta(hours=24)).isoformat().replace("+00:00", "Z")

        # Insert an expired (>24h) snapshot to verify automatic 24h retention pruning
        await pm_repo.insert_snapshot(
            PolymarketSnapshotDTO(
                market_id="mkt-old",
                timestamp_epoch_ms=now_ms - 26 * 3_600_000,
                yes_midpoint=0.50,
                volume_24h=10000.0,
            )
        )

        # Gamma mock with 5 short-horizon markets:
        # mkt-major-shift:   post-warmup moves +0.052 (>= 0.050) with small 1h vol -> PASS
        # mkt-vol-confirm:   post-warmup moves +0.028 (>= 0.025) AND +$6,000 cumulative 1h vol (while vol24 drops!) -> PASS
        # mkt-flat-vol:      post-warmup flat price (+0.005 < 0.025), +$12,000 1h vol -> REJECT (flat odds noise!)
        # mkt-sports:        "Lakers vs. Celtics NBA game?" moves +0.080 & +$20,000 vol -> REJECT (sports noise!)
        # mkt-low-vol:       volumeNum=40000 (< 50000) moves +0.080 -> REJECT (below $50k liquidity floor!)
        midpoints_state = {
            "tok-major": "0.45",
            "tok-confirm": "0.50",
            "tok-flat": "0.60",
            "tok-sports": "0.48",
            "tok-small": "0.40",
        }
        vol24_state = {
            "mkt-major-shift": "10000",
            "mkt-vol-confirm": "10000",
            "mkt-flat-vol": "60000",
            "mkt-sports": "50000",
            "mkt-low-vol": "20000",
        }
        vol_total_state = {
            "mkt-major-shift": "90000",
            "mkt-vol-confirm": "90000",
            "mkt-flat-vol": "90000",
            "mkt-sports": "120000",
            "mkt-low-vol": "40000",
        }

        def pm_handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if "/markets" in url:
                return httpx.Response(
                    200,
                    json=[
                        {
                            "id": "mkt-major-shift",
                            "question": "Will CPI surprise below consensus tomorrow?",
                            "outcomes": '["Yes", "No"]',
                            "outcomePrices": '["0.45", "0.55"]',
                            "clobTokenIds": '["tok-major", "tok-major-no"]',
                            "volumeNum": vol_total_state["mkt-major-shift"],
                            "volume24hr": vol24_state["mkt-major-shift"],
                            "liquidityNum": "50000",
                            "endDate": end_iso,
                            "orderPriceMinTickSize": "0.01",
                            "closed": False,
                            "active": True,
                            "enableOrderBook": True,
                            "acceptingOrders": True,
                        },
                        {
                            "id": "mkt-vol-confirm",
                            "question": "Will Congress pass the spending bill before Friday?",
                            "outcomes": '["Yes", "No"]',
                            "outcomePrices": '["0.50", "0.50"]',
                            "clobTokenIds": '["tok-confirm", "tok-confirm-no"]',
                            "volumeNum": vol_total_state["mkt-vol-confirm"],
                            "volume24hr": vol24_state["mkt-vol-confirm"],
                            "liquidityNum": "50000",
                            "endDate": end_iso,
                            "orderPriceMinTickSize": "0.01",
                            "closed": False,
                            "active": True,
                            "enableOrderBook": True,
                            "acceptingOrders": True,
                        },
                        {
                            "id": "mkt-flat-vol",
                            "question": "Will Treasury yields close above 4.5% tomorrow?",
                            "outcomes": '["Yes", "No"]',
                            "outcomePrices": '["0.60", "0.40"]',
                            "clobTokenIds": '["tok-flat", "tok-flat-no"]',
                            "volumeNum": vol_total_state["mkt-flat-vol"],
                            "volume24hr": vol24_state["mkt-flat-vol"],
                            "liquidityNum": "30000",
                            "endDate": end_iso,
                            "orderPriceMinTickSize": "0.01",
                            "closed": False,
                            "active": True,
                            "enableOrderBook": True,
                            "acceptingOrders": True,
                        },
                        {
                            "id": "mkt-sports",
                            "question": "Lakers vs. Celtics: NBA Finals Game 1?",
                            "outcomes": '["Yes", "No"]',
                            "outcomePrices": '["0.48", "0.52"]',
                            "clobTokenIds": '["tok-sports", "tok-sports-no"]',
                            "volumeNum": vol_total_state["mkt-sports"],
                            "volume24hr": vol24_state["mkt-sports"],
                            "liquidityNum": "60000",
                            "endDate": end_iso,
                            "orderPriceMinTickSize": "0.01",
                            "closed": False,
                            "active": True,
                            "enableOrderBook": True,
                            "acceptingOrders": True,
                        },
                        {
                            "id": "mkt-low-vol",
                            "question": "Will small protocol launch v2 tomorrow?",
                            "outcomes": '["Yes", "No"]',
                            "outcomePrices": '["0.40", "0.60"]',
                            "clobTokenIds": '["tok-small", "tok-small-no"]',
                            "volumeNum": vol_total_state["mkt-low-vol"],
                            "volume24hr": vol24_state["mkt-low-vol"],
                            "liquidityNum": "25000",
                            "endDate": end_iso,
                            "orderPriceMinTickSize": "0.01",
                            "closed": False,
                            "active": True,
                            "enableOrderBook": True,
                            "acceptingOrders": True,
                        },
                    ],
                )
            if url.endswith("/spreads"):
                return httpx.Response(
                    200,
                    json={
                        "tok-major": "0.01",
                        "tok-confirm": "0.01",
                        "tok-flat": "0.01",
                        "tok-sports": "0.01",
                        "tok-small": "0.01",
                    },
                )
            if url.endswith("/midpoints"):
                return httpx.Response(200, json=midpoints_state)
            return httpx.Response(404)

        async with httpx.AsyncClient(transport=httpx.MockTransport(pm_handler)) as mock_http:
            settings = Settings(_env_file=None)  # type: ignore[call-arg]
            pm_client = PolymarketClient(settings=settings, http_client=mock_http)
            gate1 = Gate1QuantFilter(
                polymarket_client=pm_client,
                pm_snapshot_repo=pm_repo,
            )

            # Warmup scan at T0 (no 1h history yet): emits ZERO anomalies, stores baseline snapshots
            t0_ms = now_ms - 3_600_000
            warmup_anoms = await gate1.scan_polymarket(now_ms=t0_ms)
            assert warmup_anoms == []

            # Advance 1 hour to now_ms:
            # MED-01 + v1.1.6 test: for mkt-vol-confirm, volume24hr DROPS (8500 < 10000 due to roll-off)
            # while cumulative volumeNum increases +$6,000 (90000 -> 96000) AND odds shift +0.028 (>= 0.025) -> PASS!
            midpoints_state["tok-major"] = "0.502"     # +0.052 >= 0.050 AND +$2,500 1h vol -> PASS
            vol_total_state["mkt-major-shift"] = "92500"
            midpoints_state["tok-confirm"] = "0.528"   # +0.028 >= 0.025 AND +$6,000 cumulative 1h vol -> PASS
            vol24_state["mkt-vol-confirm"] = "8500"
            vol_total_state["mkt-vol-confirm"] = "96000"
            midpoints_state["tok-flat"] = "0.605"      # +0.005 < 0.025 even with +$12,000 1h vol -> REJECT!
            vol24_state["mkt-flat-vol"] = "72000"
            vol_total_state["mkt-flat-vol"] = "102000"
            midpoints_state["tok-sports"] = "0.560"    # +0.080 & +$20,000 vol, but NBA / vs. -> REJECT!
            vol_total_state["mkt-sports"] = "140000"
            midpoints_state["tok-small"] = "0.480"     # +0.080, but < $50k total volume -> REJECT!

            # Verify repository returns yes_midpoint_1h_ago, volume_24h_1h_ago, and monotonic volume_total_1h_ago
            act_vol = await pm_repo.get_activity_metrics_1h(
                market_id="mkt-vol-confirm",
                current_yes_midpoint=0.528,
                current_volume_24h=8500.0,
                current_epoch_ms=now_ms,
                current_volume_total=96000.0,
            )
            assert act_vol["yes_midpoint_1h_ago"] == pytest.approx(0.50)
            assert act_vol["volume_24h_1h_ago"] == pytest.approx(10000.0)
            assert act_vol["volume_total_1h_ago"] == pytest.approx(90000.0)
            assert act_vol["pm_volume_delta_1h"] == pytest.approx(6000.0)

            post_warmup_anoms = await gate1.scan_polymarket(now_ms=now_ms)
            passed_by_id = {a.symbol_or_market_id: a for a in post_warmup_anoms}
            assert set(passed_by_id.keys()) == {"mkt-major-shift", "mkt-vol-confirm"}
            assert passed_by_id["mkt-major-shift"].pm_price_delta_1h == pytest.approx(0.052)
            assert passed_by_id["mkt-vol-confirm"].pm_price_delta_1h == pytest.approx(0.028)
            assert "mkt-flat-vol" not in passed_by_id
            assert "mkt-sports" not in passed_by_id
            assert "mkt-low-vol" not in passed_by_id

            # Verify >24h snapshot (`mkt-old`) was automatically pruned
            assert (
                await pm_repo.get_snapshot_1h_ago(
                    "mkt-old", current_epoch_ms=now_ms - 25 * 3_600_000
                )
                is None
            )
    finally:
        await db_client.close()


def test_v111_early_utc_vwap_std_floor_and_calibrated_hl_thresholds() -> None:
    gate1 = Gate1QuantFilter()
    assert gate1.MIN_RVOL_RATIO == pytest.approx(2.2)
    assert gate1.MIN_OI_DELTA_1H_PCT == pytest.approx(0.018)
    assert gate1.MIN_CLV_RATIO == pytest.approx(0.65)
    assert gate1.MIN_MOMENTUM_COMPOSITE_SCORE == Decimal("76")

    # Build 21 closed 15m bars spanning 20:00 UTC (prev day) -> 01:15 UTC (active day):
    # Bars 0..15 are previous UTC day (high ATR ~ 3.0); bars 16..20 are ONLY 5 bars in active UTC session (< 8).
    utc_midnight_ms = int(datetime(2026, 11, 22, 0, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
    start_ms = utc_midnight_ms - 16 * 900_000
    candles: List[CandleDTO] = []
    for i in range(21):
        bar_open_ms = start_ms + i * 900_000
        bar_close_ms = bar_open_ms + 900_000
        if i < 16:
            # Previous UTC day bars with realistic TR = 3.0 (high=101.5, low=98.5)
            candles.append(
                CandleDTO(
                    timestamp_open_ms=bar_open_ms,
                    timestamp_close_ms=bar_close_ms,
                    symbol="SOL",
                    interval="15m",
                    open=Decimal("100.0"),
                    high=Decimal("101.5"),
                    low=Decimal("98.5"),
                    close=Decimal("100.0"),
                    volume=Decimal("1000.0"),
                    num_trades=100,
                )
            )
        elif i < 20:
            # First 4 bars of new UTC session (00:00-01:00 UTC): compressed typical prices (100.00 / 100.10)
            # Raw session vwap_std would be ~0.25 without the 0.5 * ATR_14 dispersion floor!
            px = Decimal("100.0") if (i % 2 == 0) else Decimal("100.1")
            candles.append(
                CandleDTO(
                    timestamp_open_ms=bar_open_ms,
                    timestamp_close_ms=bar_close_ms,
                    symbol="SOL",
                    interval="15m",
                    open=px,
                    high=px + Decimal("1.5"),
                    low=px - Decimal("1.5"),
                    close=px,
                    volume=Decimal("1000.0"),
                    num_trades=100,
                )
            )
        else:
            # 5th bar in active UTC session (01:00-01:15 UTC): clean breakout to 102.5, RVOL = 2.25x, CLV = 0.85
            candles.append(
                CandleDTO(
                    timestamp_open_ms=bar_open_ms,
                    timestamp_close_ms=bar_close_ms,
                    symbol="SOL",
                    interval="15m",
                    open=Decimal("100.1"),
                    high=Decimal("102.9"),
                    low=Decimal("99.9"),
                    close=Decimal("102.5"),
                    volume=Decimal("2250.0"),
                    num_trades=220,
                )
            )

    atr_14 = calculate_atr_14(candles, period=14)
    assert float(atr_14) == pytest.approx(3.0, abs=0.05)

    # Active UTC session has only 5 bars (< 8): raw vwap_std without floor is ~0.59,
    # so price 102.5 (~2.0 above VWAP) would have z = 3.4 > 2.2 and be falsely rejected!
    # With v1.1.1 dispersion floor `max(vwap_std, 0.5 * ATR_14)` = 1.50, 2.2 * 1.50 = 3.30 -> PASSES!
    vwap_no_floor, std_no_floor = calculate_daily_vwap_with_std(
        candles[-5:], atr_14=atr_14, active_session_closed_bars=10
    )
    vwap_floored, std_floored = calculate_daily_vwap_with_std(
        candles[-5:], atr_14=atr_14, active_session_closed_bars=5
    )
    assert vwap_floored == vwap_no_floor
    assert float(std_no_floor) < float(std_floored)
    assert float(std_floored) == pytest.approx(0.5 * float(atr_14), rel=1e-4)
    # Without the early-UTC floor, 102.5 would exceed 2.2 * raw_vwap_std and be falsely rejected
    assert float(Decimal("102.5") - vwap_no_floor) > 2.2 * float(std_no_floor)
    assert float(Decimal("102.5") - vwap_floored) <= 2.2 * float(std_floored)

    asset_breakout = _sample_hl_asset(price=Decimal("102.5"))
    # Passes with calibrated v2.0 thresholds (RVOL=2.25 >= 2.2, OI_1h=0.055, CLV=0.87, score >= 76) and early-UTC floor!
    res = gate1.evaluate_hyperliquid_asset(
        asset=asset_breakout,
        candles_15m=candles,
        oi_delta_1h_pct=0.055,
        btc_1h_return_pct=0.005,
    )
    assert res is not None
    assert res.rvol_ratio == pytest.approx(2.25)
    assert res.vwap_zscore is not None and 0.0 < res.vwap_zscore <= 2.4

    # Rejects when RVOL < 2.2 (Engine A calibrated floor)
    rvol_21_candles = list(candles)
    rvol_21_candles[-1] = candles[-1].model_copy(update={"volume": Decimal("2100.0")})
    assert (
        gate1.evaluate_hyperliquid_asset(
            asset=asset_breakout,
            candles_15m=rvol_21_candles,
            oi_delta_1h_pct=0.055,
            btc_1h_return_pct=0.005,
        )
        is None
    )

    # Rejects when OI_1h < 0.018
    assert (
        gate1.evaluate_hyperliquid_asset(
            asset=asset_breakout,
            candles_15m=candles,
            oi_delta_1h_pct=0.015,
            btc_1h_return_pct=0.005,
        )
        is None
    )

    # Rejects when RVOL < 1.6 (below both Engine A and Engine B)
    low_rvol_candles = list(candles)
    low_rvol_candles[-1] = candles[-1].model_copy(update={"volume": Decimal("1550.0")})
    assert (
        gate1.evaluate_hyperliquid_asset(
            asset=asset_breakout,
            candles_15m=low_rvol_candles,
            oi_delta_1h_pct=0.055,
            btc_1h_return_pct=0.005,
        )
        is None
    )


def test_v112_closed_candle_atr14_excludes_forming_bar() -> None:
    """LOW-03 regression: ATR-14 in evaluate_hyperliquid_asset uses strictly closed candles."""
    gate1 = Gate1QuantFilter()
    base_closed = _make_candles(
        count=21,
        base_price=Decimal("100.0"),
        last_close=Decimal("102.5"),
        session_swing=Decimal("1.5"),
    )
    last_close_ms = base_closed[-1].timestamp_close_ms
    # Append an in-progress forming 15m bar (1 second old, tiny TR = 0.04)
    forming_bar = CandleDTO(
        timestamp_open_ms=last_close_ms,
        timestamp_close_ms=last_close_ms + 900_000,
        symbol="SOL",
        interval="15m",
        open=Decimal("102.50"),
        high=Decimal("102.52"),
        low=Decimal("102.48"),
        close=Decimal("102.51"),
        volume=Decimal("5.0"),
        num_trades=2,
    )
    now_ms = last_close_ms + 1_000
    expected_atr = calculate_atr_14(base_closed, period=14)
    diluted_atr = calculate_atr_14(base_closed + [forming_bar], period=14)
    assert diluted_atr < expected_atr

    asset = _sample_hl_asset(price=Decimal("102.5"))
    res = gate1.evaluate_hyperliquid_asset(
        asset=asset,
        candles_15m=base_closed + [forming_bar],
        oi_delta_1h_pct=0.08,
        btc_1h_return_pct=0.005,
        now_ms=now_ms,
    )
    assert res is not None
    assert res.atr_14 == expected_atr

    # LOW-NEW-02 regression: a 1-second forming bar dipping below the 45m-ago bar close
    # must NOT corrupt 1h closed-candle return (`closed_candles[-1]` vs `closed_candles[-5]`)
    # or daily UTC VWAP selection!
    closed_for_1h = list(base_closed)
    closed_for_1h[-4] = base_closed[-4].model_copy(update={"close": Decimal("104.0")})
    dipping_forming = forming_bar.model_copy(
        update={
            "low": Decimal("98.0"),
            "close": Decimal("98.2"),
        }
    )
    res_closed_1h = gate1.evaluate_hyperliquid_asset(
        asset=asset,
        candles_15m=closed_for_1h + [dipping_forming],
        oi_delta_1h_pct=0.08,
        btc_1h_return_pct=0.005,
        now_ms=now_ms,
    )
    assert res_closed_1h is not None
    assert res_closed_1h.proposed_direction == SignalDirection.LONG
