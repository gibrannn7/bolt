import React, { useMemo } from "react";
import type {
  LivePriceEntry,
  MarketFeedStatus,
  OpenPositionItem,
} from "../types/telemetry";
import { formatPct, formatPrice } from "../lib/format";

interface MarketTickerStripProps {
  prices: Record<string, LivePriceEntry>;
  watchlist: string[];
  openSymbols: string[];
  openPositions: OpenPositionItem[];
  feedStatus: MarketFeedStatus;
}

export const MarketTickerStrip: React.FC<MarketTickerStripProps> = ({
  prices,
  watchlist,
  openSymbols,
  openPositions,
  feedStatus,
}) => {
  const { orderedSymbols, openDirBySymbol } = useMemo(() => {
    const dirMap = new Map<string, string>();
    const pinned: string[] = [];
    const seen = new Set<string>();

    for (const pos of openPositions) {
      if (pos.venue !== "HYPERLIQUID") continue;
      if (!dirMap.has(pos.symbol)) {
        dirMap.set(pos.symbol, pos.direction);
      }
      if (!seen.has(pos.symbol)) {
        seen.add(pos.symbol);
        pinned.push(pos.symbol);
      }
    }

    for (const sym of openSymbols) {
      if (!seen.has(sym)) {
        seen.add(sym);
        pinned.push(sym);
      }
    }

    const rest: string[] = [];
    for (const sym of watchlist) {
      if (!seen.has(sym)) {
        seen.add(sym);
        rest.push(sym);
      }
    }

    return {
      orderedSymbols: [...pinned, ...rest],
      openDirBySymbol: dirMap,
    };
  }, [openPositions, openSymbols, watchlist]);

  const statusDotClass =
    feedStatus === "LIVE"
      ? "bg-[#10B981]"
      : feedStatus === "CONNECTING" || feedStatus === "RECONNECTING"
      ? "bg-[#D97706]"
      : "bg-[#484F58]";

  return (
    <div
      className="h-8 bg-[#0D1015] border-b border-[#222832] w-full"
      aria-label="Live Hyperliquid market ticker strip"
    >
      <div className="max-w-[1600px] mx-auto h-full px-3 sm:px-5 flex items-center gap-0">
        {/* Static Feed Label */}
        <div className="shrink-0 pr-3 mr-1 h-full flex items-center gap-1.5 border-r border-[#222832] font-mono text-[10px] uppercase tracking-wider text-[#848D97]">
          <span className={`inline-block w-1.5 h-1.5 rounded-full ${statusDotClass}`} />
          <span>HL MIDS</span>
        </div>

        {/* Scrollable Monospace Ticker Rail */}
        <div className="flex-1 h-full flex items-center overflow-x-auto no-scrollbar divide-x divide-[#222832]/70">
          {orderedSymbols.map((sym) => {
            const entry = prices[sym];
            const openDir = openDirBySymbol.get(sym);
            const isOpen = openDir !== undefined || openSymbols.includes(sym);
            const isShortOpen = openDir === "SHORT" || openDir === "BUY_NO";

            const flashBg =
              entry?.flash === "up"
                ? "bg-[#10B981]/12"
                : entry?.flash === "down"
                ? "bg-[#EF4444]/12"
                : "bg-transparent";

            const priceColor =
              entry?.flash === "up"
                ? "text-[#10B981]"
                : entry?.flash === "down"
                ? "text-[#EF4444]"
                : "text-[#E6EDF3]";

            const pct = entry?.session_pct ?? 0;
            const pctColor =
              !entry || pct === 0
                ? "text-[#484F58]"
                : pct > 0
                ? "text-[#10B981]/85"
                : "text-[#EF4444]/85";

            return (
              <div
                key={sym}
                className={`shrink-0 h-full px-2.5 flex items-center gap-1.5 font-mono text-[11px] tabular-nums transition-colors duration-200 ${flashBg}`}
              >
                {isOpen && (
                  <span
                    title={
                      openDir
                        ? `Active ${openDir} position`
                        : "Active position"
                    }
                    className={`inline-block w-1.5 h-1.5 rounded-full ${
                      isShortOpen ? "bg-[#EF4444]" : "bg-[#10B981]"
                    }`}
                  />
                )}
                <span
                  className={`font-semibold tracking-tight ${
                    isOpen ? "text-[#E6EDF3]" : "text-[#848D97]"
                  }`}
                >
                  {sym}
                </span>
                <span className={`font-medium ${priceColor}`}>
                  {entry ? formatPrice(entry.mid) : "--"}
                </span>
                <span className={`text-[10px] ${pctColor}`}>
                  {entry ? formatPct(pct, true) : ""}
                </span>
              </div>
            );
          })}
        </div>
      </div>
    </div>
  );
};
