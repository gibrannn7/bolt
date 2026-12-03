import React, { useMemo, useState } from "react";
import type { LeaderboardEntry } from "../types/telemetry";
import { formatUsd, shortSymbol } from "../lib/format";

interface PnlLeaderboardPanelProps {
  topWinners: LeaderboardEntry[];
  topLosers: LeaderboardEntry[];
  allSymbols: LeaderboardEntry[];
}

type LeaderboardTab = "WINNERS" | "LOSERS" | "ALL";

export const PnlLeaderboardPanel: React.FC<PnlLeaderboardPanelProps> = ({
  topWinners,
  topLosers,
  allSymbols,
}) => {
  const [tab, setTab] = useState<LeaderboardTab>("WINNERS");

  const rows = useMemo(() => {
    if (tab === "WINNERS") return topWinners;
    if (tab === "LOSERS") return topLosers;
    return allSymbols.slice(0, 15);
  }, [tab, topWinners, topLosers, allSymbols]);

  const maxAbsPnl = useMemo(() => {
    let maxVal = 0;
    for (const r of rows) {
      const a = Math.abs(r.total_pnl_usd);
      if (a > maxVal) maxVal = a;
    }
    return maxVal > 0 ? maxVal : 1;
  }, [rows]);

  return (
    <section className="bg-[#111419] border border-[#222832] rounded-[3px] flex flex-col">
      <div className="px-4 py-2 bg-[#161B22] border-b border-[#222832] flex flex-wrap items-center justify-between gap-2">
        <h2 className="text-[11px] font-semibold uppercase tracking-wider text-[#E6EDF3]">
          PNL LEADERBOARD
        </h2>
        <div className="inline-flex border border-[#222832] rounded-[2px] bg-[#0A0C0F] p-0.5">
          {(
            [
              ["WINNERS", `TOP 10 PROFIT (${topWinners.length})`],
              ["LOSERS", `TOP 10 LOSS (${topLosers.length})`],
              ["ALL", `ALL (${allSymbols.length})`],
            ] as const
          ).map(([key, label]) => {
            const active = tab === key;
            return (
              <button
                key={key}
                type="button"
                onClick={() => setTab(key)}
                className={`px-2 py-0.5 font-mono text-[10px] uppercase tracking-wider rounded-[2px] cursor-pointer transition-colors ${
                  active
                    ? key === "LOSERS"
                      ? "bg-[#EF4444]/20 text-[#EF4444]"
                      : key === "WINNERS"
                      ? "bg-[#10B981]/20 text-[#10B981]"
                      : "bg-[#222832] text-[#E6EDF3]"
                    : "text-[#848D97] hover:text-[#E6EDF3]"
                }`}
              >
                {label}
              </button>
            );
          })}
        </div>
      </div>

      <div className="flex-1 divide-y divide-[#222832] max-h-[348px] overflow-y-auto">
        {rows.length === 0 ? (
          <div className="p-6 text-center space-y-1">
            <div className="font-mono text-xs text-[#848D97]">
              {tab === "WINNERS"
                ? "NO REALIZED WINNERS RECORDED YET"
                : tab === "LOSERS"
                ? "NO REALIZED LOSERS RECORDED YET"
                : "NO CLOSED SYMBOL ATTRIBUTION YET"}
            </div>
            <div className="font-mono text-[10px] text-[#484F58]">
              Symbol PnL attribution populates automatically once positions close in SQLite.
            </div>
          </div>
        ) : (
          rows.map((entry, idx) => {
            const isProfit = entry.total_pnl_usd >= 0;
            const barWidth = Math.max(
              4,
              Math.min(100, (Math.abs(entry.total_pnl_usd) / maxAbsPnl) * 100)
            );
            return (
              <div
                key={`${entry.venue}-${entry.symbol}`}
                className="px-4 py-2 hover:bg-[#161B22]/60 transition-colors"
              >
                <div className="flex items-center justify-between gap-2">
                  <div className="flex items-center gap-2 min-w-0">
                    <span className="font-mono text-[10px] text-[#484F58] w-4 tabular-nums">
                      {String(idx + 1).padStart(2, "0")}
                    </span>
                    <span className="font-mono text-xs font-semibold text-[#E6EDF3] truncate">
                      {shortSymbol(entry.symbol, 16)}
                    </span>
                    <span className="px-1 py-0.25 text-[9px] font-mono uppercase bg-[#161B22] border border-[#222832] text-[#848D97] rounded-[2px]">
                      {entry.venue === "HYPERLIQUID" ? "HL" : "PM"}
                    </span>
                  </div>
                  <div
                    className={`font-mono text-xs font-semibold tabular-nums shrink-0 ${
                      isProfit ? "text-[#10B981]" : "text-[#EF4444]"
                    }`}
                  >
                    {formatUsd(entry.total_pnl_usd, true)}
                  </div>
                </div>

                {/* Proportional PnL Magnitude Bar */}
                <div className="mt-1.5 flex items-center gap-3">
                  <div className="flex-1 h-1.5 bg-[#0A0C0F] border border-[#222832] rounded-[1px] overflow-hidden">
                    <div
                      className={
                        isProfit ? "h-full bg-[#10B981]" : "h-full bg-[#EF4444]"
                      }
                      style={{ width: `${barWidth}%` }}
                    />
                  </div>
                  <div className="font-mono text-[10px] text-[#848D97] tabular-nums shrink-0">
                    {entry.trade_count}T | {entry.win_rate_pct.toFixed(0)}%W
                    {entry.avg_r_multiple !== null
                      ? ` | ${entry.avg_r_multiple >= 0 ? "+" : ""}${entry.avg_r_multiple.toFixed(2)}R`
                      : ` | ${
                          isProfit
                            ? `MFE ${entry.avg_mfe_pct.toFixed(1)}%`
                            : `MAE ${entry.avg_mae_pct.toFixed(1)}%`
                        }`}
                  </div>
                </div>
              </div>
            );
          })
        )}
      </div>
    </section>
  );
};
