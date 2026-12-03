import React, { useEffect, useRef } from "react";
import {
  BaselineSeries,
  ColorType,
  CrosshairMode,
  createChart,
  type IChartApi,
  type UTCTimestamp,
} from "lightweight-charts";
import type {
  EquityPoint,
  StrategyBreakdownEntry,
} from "../types/telemetry";
import { formatUsd, shortStrategy } from "../lib/format";

interface EquityAndStrategyPanelProps {
  equityCurve: EquityPoint[];
  startingEquityUsd: number;
  currentEquityUsd: number;
  strategyBreakdown: StrategyBreakdownEntry[];
}

export const EquityAndStrategyPanel: React.FC<EquityAndStrategyPanelProps> = ({
  equityCurve,
  startingEquityUsd,
  currentEquityUsd,
  strategyBreakdown,
}) => {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const chartRef = useRef<IChartApi | null>(null);

  useEffect(() => {
    const el = containerRef.current;
    if (!el) return;

    const chart = createChart(el, {
      width: el.clientWidth,
      height: 248,
      layout: {
        background: { type: ColorType.Solid, color: "#111419" },
        textColor: "#848D97",
        fontFamily: "JetBrains Mono, ui-monospace, monospace",
        fontSize: 10,
        attributionLogo: false,
      },
      grid: {
        vertLines: { color: "#1A2029" },
        horzLines: { color: "#1A2029" },
      },
      rightPriceScale: {
        borderColor: "#222832",
        scaleMargins: { top: 0.12, bottom: 0.12 },
      },
      timeScale: {
        borderColor: "#222832",
        timeVisible: true,
        secondsVisible: false,
      },
      crosshair: {
        mode: CrosshairMode.Magnet,
        vertLine: { color: "#30363D", labelBackgroundColor: "#161B22" },
        horzLine: { color: "#30363D", labelBackgroundColor: "#161B22" },
      },
      handleScroll: { mouseWheel: true, pressedMouseMove: true },
      handleScale: { mouseWheel: true, pinch: true },
    });
    chartRef.current = chart;

    const series = chart.addSeries(BaselineSeries, {
      baseValue: { type: "price", price: startingEquityUsd },
      topLineColor: "#10B981",
      topFillColor1: "rgba(16, 185, 129, 0.22)",
      topFillColor2: "rgba(16, 185, 129, 0.02)",
      bottomLineColor: "#EF4444",
      bottomFillColor1: "rgba(239, 68, 68, 0.02)",
      bottomFillColor2: "rgba(239, 68, 68, 0.22)",
      lineWidth: 2,
      priceFormat: { type: "price", precision: 2, minMove: 0.01 },
    });

    const dataPoints = equityCurve
      .filter((pt) => Number.isFinite(pt.time) && Number.isFinite(pt.equity_usd))
      .map((pt) => ({
        time: pt.time as UTCTimestamp,
        value: pt.equity_usd,
      }));

    if (dataPoints.length > 0) {
      series.setData(dataPoints);
      chart.timeScale().fitContent();
    }

    const observer = new ResizeObserver((entries) => {
      const rect = entries[0]?.contentRect;
      if (rect && rect.width > 0) {
        chart.applyOptions({ width: Math.floor(rect.width) });
      }
    });
    observer.observe(el);

    return () => {
      observer.disconnect();
      chart.remove();
      chartRef.current = null;
    };
  }, [equityCurve, startingEquityUsd]);

  const deltaUsd = currentEquityUsd - startingEquityUsd;

  return (
    <section className="bg-[#111419] border border-[#222832] rounded-[3px] flex flex-col">
      <div className="px-4 py-2.5 bg-[#161B22] border-b border-[#222832] flex flex-wrap items-center justify-between gap-2">
        <h2 className="text-[11px] font-semibold uppercase tracking-wider text-[#E6EDF3]">
          EQUITY CURVE & STRATEGY ATTRIBUTION
        </h2>
        <div className="font-mono text-[11px] tabular-nums flex items-center gap-2">
          <span className="text-[#848D97]">
            BASE {formatUsd(startingEquityUsd)}
          </span>
          <span className="text-[#484F58]">|</span>
          <span
            className={
              deltaUsd >= 0 ? "text-[#10B981]" : "text-[#EF4444]"
            }
          >
            MARK {formatUsd(currentEquityUsd)} ({formatUsd(deltaUsd, true)})
          </span>
        </div>
      </div>

      {/* lightweight-charts Canvas */}
      <div className="px-2 pt-2 pb-1">
        <div ref={containerRef} className="w-full h-[248px]" />
      </div>

      {/* Strategy Attribution Strip */}
      <div className="border-t border-[#222832] bg-[#0A0C0F]/60">
        <div className="px-4 py-1.5 border-b border-[#222832] flex items-center justify-between">
          <span className="text-[10px] font-semibold uppercase tracking-wider text-[#848D97]">
            STRATEGY BREAKDOWN
          </span>
          <span className="font-mono text-[10px] text-[#484F58]">
            CLOSED + OPEN COUNT
          </span>
        </div>

        {strategyBreakdown.length === 0 ? (
          <div className="px-4 py-3 font-mono text-[11px] text-[#484F58]">
            Awaiting closed or active trades across Engine A/B and Polymarket modes.
          </div>
        ) : (
          <div className="grid grid-cols-1 sm:grid-cols-2 divide-y sm:divide-y-0 sm:divide-x divide-[#222832]">
            {strategyBreakdown.map((st) => {
              const pnlClass =
                st.total_pnl_usd > 0
                  ? "text-[#10B981]"
                  : st.total_pnl_usd < 0
                  ? "text-[#EF4444]"
                  : "text-[#848D97]";
              return (
                <div
                  key={`${st.strategy}-${st.venue}`}
                  className="px-4 py-2.5 flex items-center justify-between gap-2 border-b border-[#222832] last:border-b-0"
                >
                  <div className="min-w-0">
                    <div className="flex items-center gap-1.5">
                      <span className="font-mono text-[11px] font-semibold text-[#E6EDF3] truncate">
                        {shortStrategy(st.strategy)}
                      </span>
                      <span className="px-1 py-0.25 text-[9px] font-mono uppercase bg-[#161B22] border border-[#222832] text-[#848D97] rounded-[2px]">
                        {st.venue === "HYPERLIQUID" ? "HL" : "PM"}
                      </span>
                    </div>
                    <div className="font-mono text-[10px] text-[#848D97] tabular-nums mt-0.5">
                      {st.trade_count}C
                      {st.open_count > 0 ? ` / ${st.open_count}O` : ""} | WR{" "}
                      {st.trade_count > 0 ? `${st.win_rate_pct.toFixed(0)}%` : "--"} | PF{" "}
                      {st.profit_factor !== null
                        ? st.profit_factor >= 99
                          ? "INF"
                          : st.profit_factor.toFixed(2)
                        : "--"}
                    </div>
                  </div>
                  <div
                    className={`font-mono text-xs font-semibold tabular-nums shrink-0 ${pnlClass}`}
                  >
                    {formatUsd(st.total_pnl_usd, true)}
                  </div>
                </div>
              );
            })}
          </div>
        )}
      </div>
    </section>
  );
};
