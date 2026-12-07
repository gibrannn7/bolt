import React, { useEffect, useMemo, useState } from "react";
import { fetchPositionCandles, UnauthorizedError } from "../lib/api";
import {
  formatDateTime,
  formatHoldDuration,
  formatPct,
  formatPrice,
  formatUsd,
  shortEngineTag,
  shortStrategy,
  shortSymbol,
} from "../lib/format";
import { computeLivePositionMetrics } from "../lib/livePnl";
import type {
  ChartInterval,
  LivePriceEntry,
  OpenPositionItem,
  PositionCandlesResponse,
} from "../types/telemetry";

interface PositionChartDrawerProps {
  position: OpenPositionItem;
  token: string;
  livePrices: Record<string, LivePriceEntry>;
  onClose: () => void;
  onUnauthorized: () => void;
}

const INTERVALS: ChartInterval[] = ["5m", "15m", "1h"];

function formatAxisTime(epochMs: number, interval: string): string {
  const d = new Date(epochMs);
  if (Number.isNaN(d.getTime())) return "";
  const hh = String(d.getUTCHours()).padStart(2, "0");
  const mm = String(d.getUTCMinutes()).padStart(2, "0");
  if (interval === "1h") {
    const mon = String(d.getUTCMonth() + 1).padStart(2, "0");
    const day = String(d.getUTCDate()).padStart(2, "0");
    return `${mon}-${day} ${hh}:00`;
  }
  return `${hh}:${mm}`;
}

export const PositionChartDrawer: React.FC<PositionChartDrawerProps> = ({
  position,
  token,
  livePrices,
  onClose,
  onUnauthorized,
}) => {
  const [interval, setInterval] = useState<ChartInterval>("15m");
  const [data, setData] = useState<PositionCandlesResponse | null>(null);
  const [loading, setLoading] = useState<boolean>(true);
  const [error, setError] = useState<string | null>(null);

  // Close on Escape key
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        onClose();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  // On-demand fetch strictly when drawer opens or interval changes (zero background polling)
  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    setError(null);

    void fetchPositionCandles(token, position.order_id, interval, 60)
      .then((res) => {
        if (!cancelled) {
          setData(res);
          setLoading(false);
        }
      })
      .catch((err) => {
        if (cancelled) return;
        if (err instanceof UnauthorizedError) {
          onUnauthorized();
          return;
        }
        setError(
          err instanceof Error ? err.message : "Failed to load position chart"
        );
        setLoading(false);
      });

    return () => {
      cancelled = true;
    };
  }, [token, position.order_id, interval, onUnauthorized]);

  const live = useMemo(
    () => computeLivePositionMetrics(position, livePrices),
    [position, livePrices]
  );

  const isBull =
    position.direction === "LONG" || position.direction === "BUY_YES";
  const activeSl = position.stop_loss_price;
  const entryPx = position.entry_price;
  const tpPx = position.take_profit_price;
  const ratchetStage =
    position.ratchet_stage ??
    data?.ratchet_stage ??
    (position.trailing_be_activated ? 1 : 0);
  const step1Px = data?.ratchet_step1_price ?? null;
  const step2Px = data?.ratchet_step2_price ?? null;
  const step1R = data?.ratchet_step1_trigger_r ?? 1.25;
  const step2R = data?.ratchet_step2_trigger_r ?? 1.6;
  const isRunnerActive = Boolean(position.partial_tp_taken || data?.partial_tp_taken);
  const isPartialEligible = Boolean(
    position.partial_tp_eligible || data?.partial_tp_eligible || isRunnerActive
  );
  const partialLockedPnl =
    position.realized_partial_pnl_usd ?? data?.realized_partial_pnl_usd ?? 0;
  const runnerPeakPx =
    position.runner_peak_price ?? data?.runner_peak_price ?? null;
  const tp1PartialPx = data?.tp1_partial_price ?? (isPartialEligible ? tpPx : null);
  const execOrderType =
    position.execution_order_type ?? data?.execution_order_type ?? "TAKER_FALLBACK";
  const liveMarkPx = live?.markPrice ?? null;

  // SVG chart dimensions (viewBox coordinates)
  const W = 760;
  const H = 370;
  const padLeft = 14;
  const padRight = 96;
  const padTop = 18;
  const padBottom = 28;
  const plotW = W - padLeft - padRight;
  const plotH = H - padTop - padBottom;

  const candles = data?.candles ?? [];
  const isBinaryBracket =
    data?.chart_mode === "BINARY_BRACKET" || position.venue === "POLYMARKET";

  const priceDomain = useMemo(() => {
    const vals: number[] = [entryPx, activeSl];
    if (!isRunnerActive && tpPx > 0) vals.push(tpPx);
    if (tp1PartialPx !== null && tp1PartialPx > 0) vals.push(tp1PartialPx);
    if (runnerPeakPx !== null && runnerPeakPx > 0) vals.push(runnerPeakPx);
    if (step1Px !== null && step1Px > 0) vals.push(step1Px);
    if (step2Px !== null && step2Px > 0) vals.push(step2Px);
    if (liveMarkPx !== null && liveMarkPx > 0) vals.push(liveMarkPx);
    for (const c of candles) {
      vals.push(c.h, c.l);
    }
    const finite = vals.filter((v) => Number.isFinite(v) && v > 0);
    if (finite.length === 0) return { min: 0, max: 1 };
    let lo = Math.min(...finite);
    let hi = Math.max(...finite);
    if (isBinaryBracket) {
      lo = Math.max(0, Math.min(lo - 0.04, 0.05));
      hi = Math.min(1, Math.max(hi + 0.04, 0.95));
    } else {
      const span = Math.max(hi - lo, entryPx * 0.004);
      lo = Math.max(0, lo - span * 0.08);
      hi = hi + span * 0.08;
    }
    if (hi <= lo) hi = lo + 1;
    return { min: lo, max: hi };
  }, [
    candles,
    entryPx,
    activeSl,
    tpPx,
    tp1PartialPx,
    runnerPeakPx,
    isRunnerActive,
    step1Px,
    step2Px,
    liveMarkPx,
    isBinaryBracket,
  ]);

  const yOf = (px: number): number => {
    const frac = (px - priceDomain.min) / (priceDomain.max - priceDomain.min);
    const clamped = Math.max(0, Math.min(1, frac));
    return padTop + (1 - clamped) * plotH;
  };

  const yTicks = useMemo(() => {
    const count = 5;
    const out: number[] = [];
    for (let i = 0; i <= count; i++) {
      out.push(
        priceDomain.min + ((priceDomain.max - priceDomain.min) * i) / count
      );
    }
    return out;
  }, [priceDomain]);

  // Overlay definitions (ordered so pill labels can de-overlap cleanly)
  const overlays = useMemo(() => {
    const raw: Array<{
      key: string;
      label: string;
      price: number;
      color: string;
      dash?: string;
      solidPill?: boolean;
      width?: number;
    }> = [];

    if (isRunnerActive) {
      if (runnerPeakPx !== null && runnerPeakPx > 0) {
        raw.push({
          key: "PEAK",
          label: "PEAK",
          price: runnerPeakPx,
          color: "#10B981",
          dash: "3 2",
          width: 1.2,
        });
      }
    } else if (isPartialEligible && !isBinaryBracket && tp1PartialPx !== null && tp1PartialPx > 0) {
      raw.push({
        key: "TP1",
        label: "TP1 1.8R",
        price: tp1PartialPx,
        color: "#10B981",
        dash: "5 3",
      });
    } else {
      raw.push({
        key: "TP",
        label: "TP",
        price: tpPx,
        color: "#10B981",
        dash: "5 3",
      });
    }

    raw.push(
      {
        key: "ENT",
        label: "ENT",
        price: entryPx,
        color: "#E6EDF3",
        width: 1.25,
      },
      {
        key: "SL",
        label: isRunnerActive
          ? "ATR SL"
          : ratchetStage >= 2
          ? "SL S2"
          : ratchetStage === 1
          ? "SL BE"
          : "SL",
        price: activeSl,
        color: isRunnerActive || ratchetStage >= 2 ? "#10B981" : "#EF4444",
        dash: isRunnerActive ? "4 2" : "5 3",
        width: isRunnerActive ? 1.3 : 1,
      }
    );

    if (!isBinaryBracket && !isRunnerActive && !isPartialEligible && step2Px !== null && step2Px > 0) {
      raw.push({
        key: "R2",
        label: `+${step2R}R`,
        price: step2Px,
        color: "#D97706",
        dash: "2 3",
      });
    }
    if (!isBinaryBracket && !isRunnerActive && step1Px !== null && step1Px > 0) {
      raw.push({
        key: "R1",
        label: isPartialEligible ? "+1.2R" : `+${step1R}R`,
        price: step1Px,
        color: "#D97706",
        dash: "2 3",
      });
    }
    if (liveMarkPx !== null && liveMarkPx > 0) {
      raw.push({
        key: "MARK",
        label: "MARK",
        price: liveMarkPx,
        color:
          live && live.unrealizedPnlUsd > 0
            ? "#10B981"
            : live && live.unrealizedPnlUsd < 0
            ? "#EF4444"
            : "#E6EDF3",
        dash: "2 2",
        solidPill: true,
        width: 1.25,
      });
    }
    return raw.map((item) => ({ ...item, y: yOf(item.price) }));
  }, [
    tpPx,
    tp1PartialPx,
    runnerPeakPx,
    isRunnerActive,
    isPartialEligible,
    entryPx,
    activeSl,
    step1Px,
    step2Px,
    step1R,
    step2R,
    ratchetStage,
    isBinaryBracket,
    liveMarkPx,
    live,
    priceDomain,
  ]);

  const xTicks = useMemo(() => {
    if (candles.length < 2) return [];
    const indices = [
      0,
      Math.floor(candles.length * 0.25),
      Math.floor(candles.length * 0.5),
      Math.floor(candles.length * 0.75),
      candles.length - 1,
    ];
    const unique = Array.from(new Set(indices));
    const stepX = plotW / Math.max(1, candles.length);
    return unique.map((idx) => ({
      x: padLeft + idx * stepX + stepX / 2,
      label: formatAxisTime(candles[idx].t, interval),
    }));
  }, [candles, interval, plotW]);

  const upnlColor = !live
    ? "text-[#848D97]"
    : live.unrealizedPnlUsd > 0
    ? "text-[#10B981]"
    : live.unrealizedPnlUsd < 0
    ? "text-[#EF4444]"
    : "text-[#E6EDF3]";

  return (
    <div
      className="fixed inset-0 z-50 flex justify-end bg-[#0A0C0F]/80"
      onClick={onClose}
      role="dialog"
      aria-modal="true"
      aria-label={`Position chart for ${position.symbol}`}
    >
      <div
        className="relative w-full max-w-2xl h-full bg-[#111419] border-l border-[#222832] flex flex-col overflow-y-auto"
        onClick={(e) => e.stopPropagation()}
      >
        {/* Drawer Header */}
        <div className="px-4 py-3 bg-[#161B22] border-b border-[#222832] flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2 font-mono text-xs flex-wrap">
            <span
              className={`px-1.5 py-0.5 text-[10px] rounded-[2px] border font-semibold ${
                isBull
                  ? "border-[#10B981]/50 bg-[#10B981]/15 text-[#10B981]"
                  : "border-[#EF4444]/50 bg-[#EF4444]/15 text-[#EF4444]"
              }`}
            >
              {position.direction}
            </span>
            <span className="font-semibold text-[#E6EDF3]">
              {shortSymbol(position.symbol, 22)}
            </span>
            <span className="px-1.5 py-0.25 text-[9px] border border-[#30363D] bg-[#0A0C0F] text-[#E6EDF3] rounded-[2px]">
              {shortEngineTag(position.strategy)}
            </span>
            <span className="text-[10px] text-[#848D97]">
              {shortStrategy(position.strategy)}
            </span>
            <span
              className={`px-1.5 py-0.25 text-[9px] border rounded-[2px] ${
                execOrderType === "MAKER"
                  ? "border-[#10B981]/50 bg-[#10B981]/10 text-[#10B981]"
                  : "border-[#222832] bg-[#0A0C0F] text-[#848D97]"
              }`}
            >
              {execOrderType === "MAKER" ? "MAKER" : "TAKER"}
            </span>
            {isRunnerActive ? (
              <span className="px-1.5 py-0.25 text-[9px] border border-[#10B981]/70 bg-[#10B981]/15 text-[#10B981] rounded-[2px] tabular-nums">
                RUNNER ACTIVE (50% LOCKED {formatUsd(partialLockedPnl, true)})
              </span>
            ) : ratchetStage >= 2 ? (
              <span className="px-1.5 py-0.25 text-[9px] border border-[#10B981]/60 bg-[#10B981]/15 text-[#10B981] rounded-[2px]">
                RATCHET S2
              </span>
            ) : ratchetStage === 1 ? (
              <span className="px-1.5 py-0.25 text-[9px] border border-[#D97706]/60 bg-[#D97706]/10 text-[#D97706] rounded-[2px]">
                BE LOCKED
              </span>
            ) : null}
          </div>

          <div className="flex items-center gap-2">
            {!isBinaryBracket && (
              <div className="flex items-center border border-[#222832] rounded-[2px] bg-[#0A0C0F]">
                {INTERVALS.map((iv) => (
                  <button
                    key={iv}
                    type="button"
                    onClick={() => setInterval(iv)}
                    className={`px-2 py-0.5 font-mono text-[10px] uppercase cursor-pointer transition-colors ${
                      interval === iv
                        ? "bg-[#161B22] text-[#10B981] font-semibold"
                        : "text-[#848D97] hover:text-[#E6EDF3]"
                    }`}
                  >
                    {iv}
                  </button>
                ))}
              </div>
            )}
            <button
              type="button"
              onClick={onClose}
              className="px-2 py-0.5 border border-[#30363D] hover:border-[#EF4444]/60 bg-[#0A0C0F] text-[#848D97] hover:text-[#E6EDF3] font-mono text-[10px] uppercase rounded-[2px] cursor-pointer"
            >
              ESC
            </button>
          </div>
        </div>

        {/* Live Telemetry Summary Strip */}
        <div className="px-4 py-2.5 bg-[#0A0C0F] border-b border-[#222832] flex flex-wrap items-center justify-between gap-2 font-mono text-[11px] tabular-nums">
          <div className="flex items-center gap-3 flex-wrap">
            <span>
              <span className="text-[#848D97] text-[10px] mr-1">MARK</span>
              <span className="font-semibold text-[#E6EDF3]">
                {liveMarkPx !== null ? formatPrice(liveMarkPx) : "--"}
              </span>
            </span>
            {live && (
              <>
                <span className={`font-semibold ${upnlColor}`}>
                  {formatUsd(live.unrealizedPnlUsd, true)} (
                  {formatPct(live.unrealizedPnlPct, true)})
                </span>
                {live.rMultiple !== null && (
                  <span className={`text-[10px] font-semibold ${upnlColor}`}>
                    {live.rMultiple >= 0 ? "+" : ""}
                    {live.rMultiple.toFixed(2)}R
                  </span>
                )}
              </>
            )}
          </div>
          <div className="flex items-center gap-2 text-[10px] text-[#848D97]">
            <span>SIZE {formatUsd(position.position_size_usd)}</span>
            <span className="text-[#484F58]">|</span>
            <span>HOLD {formatHoldDuration(position.opened_at_utc)}</span>
            {data && (
              <>
                <span className="text-[#484F58]">|</span>
                <span className="text-[#848D97]">
                  {isBinaryBracket
                    ? "BINARY BRACKET"
                    : data.cached
                    ? "CACHE 30S"
                    : "LIVE SNAPSHOT"}
                </span>
              </>
            )}
          </div>
        </div>

        {/* Main SVG Chart Canvas */}
        <div className="p-4 flex-1 flex flex-col justify-between gap-3">
          <div className="bg-[#0A0C0F] border border-[#222832] rounded-[3px] p-2">
            {loading ? (
              <div className="h-[340px] flex items-center justify-center font-mono text-xs text-[#848D97]">
                LOADING ON-DEMAND {position.symbol} ({interval}) TELEMETRY...
              </div>
            ) : error ? (
              <div className="h-[340px] flex items-center justify-center font-mono text-xs text-[#EF4444] px-4 text-center">
                CHART ERROR: {error}
              </div>
            ) : (
              <svg
                viewBox={`0 0 ${W} ${H}`}
                className="w-full h-auto block select-none"
                role="img"
                aria-label={`${position.symbol} price chart with TP, Ratchet, Entry, SL, and Live Mark overlays`}
              >
                {/* Horizontal Gridlines + Y-axis labels */}
                {yTicks.map((val, idx) => {
                  const y = yOf(val);
                  return (
                    <g key={idx}>
                      <line
                        x1={padLeft}
                        x2={W - padRight}
                        y1={y}
                        y2={y}
                        stroke="#222832"
                        strokeWidth="1"
                      />
                      <text
                        x={W - padRight + 6}
                        y={y + 3}
                        fill="#484F58"
                        fontSize="9"
                        fontFamily="JetBrains Mono, monospace"
                      >
                        {formatPrice(val)}
                      </text>
                    </g>
                  );
                })}

                {/* Plot border */}
                <rect
                  x={padLeft}
                  y={padTop}
                  width={plotW}
                  height={plotH}
                  fill="none"
                  stroke="#222832"
                  strokeWidth="1"
                />

                {/* Candlestick Series (HYPERLIQUID) or Probability Line (POLYMARKET) */}
                {!isBinaryBracket && candles.length > 0 ? (
                  (() => {
                    const stepX = plotW / Math.max(1, candles.length);
                    const bodyW = Math.max(2, Math.min(9, stepX * 0.62));
                    return candles.map((c, idx) => {
                      const cx = padLeft + idx * stepX + stepX / 2;
                      const isUp = c.c >= c.o;
                      const col = isUp ? "#10B981" : "#EF4444";
                      const yHigh = yOf(c.h);
                      const yLow = yOf(c.l);
                      const yOpen = yOf(c.o);
                      const yClose = yOf(c.c);
                      const bodyTop = Math.min(yOpen, yClose);
                      const bodyH = Math.max(1.5, Math.abs(yClose - yOpen));
                      return (
                        <g key={c.t}>
                          <line
                            x1={cx}
                            x2={cx}
                            y1={yHigh}
                            y2={yLow}
                            stroke={col}
                            strokeWidth="1"
                          />
                          <rect
                            x={cx - bodyW / 2}
                            y={bodyTop}
                            width={bodyW}
                            height={bodyH}
                            fill={col}
                            rx="0.5"
                          />
                        </g>
                      );
                    });
                  })()
                ) : isBinaryBracket && candles.length >= 2 ? (
                  (() => {
                    const stepX = plotW / Math.max(1, candles.length - 1);
                    const dPath = candles
                      .map(
                        (c, idx) =>
                          `${idx === 0 ? "M" : "L"} ${(
                            padLeft +
                            idx * stepX
                          ).toFixed(1)} ${yOf(c.c).toFixed(1)}`
                      )
                      .join(" ");
                    return (
                      <path
                        d={dPath}
                        fill="none"
                        stroke="#E6EDF3"
                        strokeWidth="1.5"
                      />
                    );
                  })()
                ) : (
                  <text
                    x={padLeft + plotW / 2}
                    y={padTop + plotH / 2}
                    textAnchor="middle"
                    fill="#848D97"
                    fontSize="11"
                    fontFamily="JetBrains Mono, monospace"
                  >
                    {isBinaryBracket
                      ? "BINARY BRACKET VIEW // OVERLAYS ACTIVE"
                      : "NO CANDLE SNAPSHOT RETURNED // BRACKET OVERLAYS ACTIVE"}
                  </text>
                )}

                {/* Horizontal Bracket, Ratchet, Entry & Live Mark Overlays */}
                {overlays.map((ov) => (
                  <g key={ov.key}>
                    <line
                      x1={padLeft}
                      x2={W - padRight}
                      y1={ov.y}
                      y2={ov.y}
                      stroke={ov.color}
                      strokeWidth={ov.width ?? 1}
                      strokeDasharray={ov.dash}
                      opacity={ov.key === "R1" || ov.key === "R2" ? 0.85 : 1}
                    />
                    <rect
                      x={W - padRight + 2}
                      y={ov.y - 8}
                      width={padRight - 6}
                      height={16}
                      rx="2"
                      fill={ov.solidPill ? ov.color : "#111419"}
                      stroke={ov.color}
                      strokeWidth="1"
                    />
                    <text
                      x={W - padRight + 6}
                      y={ov.y + 3}
                      fill={ov.solidPill ? "#0A0C0F" : ov.color}
                      fontSize="8.5"
                      fontWeight="600"
                      fontFamily="JetBrains Mono, monospace"
                    >
                      {ov.label} {formatPrice(ov.price)}
                    </text>
                  </g>
                ))}

                {/* X-axis UTC timestamps */}
                {xTicks.map((tk, idx) => (
                  <text
                    key={idx}
                    x={tk.x}
                    y={H - 8}
                    textAnchor="middle"
                    fill="#484F58"
                    fontSize="9"
                    fontFamily="JetBrains Mono, monospace"
                  >
                    {tk.label}
                  </text>
                ))}
              </svg>
            )}
          </div>

          {/* Structured Price Level Legend */}
          <div className="grid grid-cols-2 sm:grid-cols-3 gap-2 font-mono text-[11px] tabular-nums">
            <div className="px-2.5 py-2 bg-[#0A0C0F] border border-[#222832] rounded-[2px]">
              <div className="text-[9px] uppercase text-[#848D97]">
                {isRunnerActive
                  ? "RUNNER PEAK (UNCAPPED)"
                  : isPartialEligible
                  ? "TP1 PARTIAL (50% @ +1.8R)"
                  : "TP TARGET"}
              </div>
              <div className="text-[#10B981] font-semibold">
                {isRunnerActive
                  ? formatPrice(runnerPeakPx ?? tpPx)
                  : formatPrice(tp1PartialPx ?? tpPx)}
              </div>
            </div>
            <div className="px-2.5 py-2 bg-[#0A0C0F] border border-[#222832] rounded-[2px]">
              <div className="text-[9px] uppercase text-[#848D97]">ENTRY PRICE</div>
              <div className="text-[#E6EDF3] font-semibold">
                {formatPrice(entryPx)}
              </div>
            </div>
            <div className="px-2.5 py-2 bg-[#0A0C0F] border border-[#222832] rounded-[2px]">
              <div className="text-[9px] uppercase text-[#848D97]">
                {isRunnerActive
                  ? "ATR CHANDELIER TRAIL SL"
                  : `ACTIVE SL ${ratchetStage > 0 ? `(STAGE ${ratchetStage})` : ""}`}
              </div>
              <div
                className={`font-semibold ${
                  isRunnerActive || ratchetStage >= 2
                    ? "text-[#10B981]"
                    : "text-[#EF4444]"
                }`}
              >
                {formatPrice(activeSl)}
              </div>
            </div>
            {!isBinaryBracket && step1Px !== null && (
              <div className="px-2.5 py-2 bg-[#0A0C0F] border border-[#222832] rounded-[2px]">
                <div className="text-[9px] uppercase text-[#848D97]">
                  BE TRIGGER (+{step1R}R)
                </div>
                <div className="text-[#D97706] font-semibold">
                  {formatPrice(step1Px)}
                </div>
              </div>
            )}
            {!isBinaryBracket && step2Px !== null && (
              <div className="px-2.5 py-2 bg-[#0A0C0F] border border-[#222832] rounded-[2px]">
                <div className="text-[9px] uppercase text-[#848D97]">
                  RATCHET LOCK (+{step2R}R)
                </div>
                <div className="text-[#D97706] font-semibold">
                  {formatPrice(step2Px)}
                </div>
              </div>
            )}
            <div className="px-2.5 py-2 bg-[#0A0C0F] border border-[#222832] rounded-[2px]">
              <div className="text-[9px] uppercase text-[#848D97]">OPENED UTC</div>
              <div className="text-[#848D97] text-[10px]">
                {formatDateTime(position.opened_at_utc)}
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>
  );
};
