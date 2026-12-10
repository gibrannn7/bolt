import React from "react";
import type {
  LivePriceEntry,
  OpenPositionItem,
  TransactionItem,
} from "../types/telemetry";
import {
  formatDateTime,
  formatHoldDuration,
  formatPct,
  formatPrice,
  formatUsd,
  shortStrategy,
  shortSymbol,
} from "../lib/format";
import { computeLivePositionMetrics } from "../lib/livePnl";

interface PositionsAndTransactionsPanelProps {
  openPositions: OpenPositionItem[];
  recentTransactions: TransactionItem[];
  livePrices: Record<string, LivePriceEntry>;
}

function computeRangeGeometry(pos: OpenPositionItem) {
  const isLong = pos.direction === "LONG" || pos.direction === "BUY_YES";
  const initSl =
    pos.initial_stop_loss_price != null && Number.isFinite(pos.initial_stop_loss_price)
      ? pos.initial_stop_loss_price
      : pos.stop_loss_price;
  const barSlAnchor = isLong
    ? Math.min(initSl, pos.stop_loss_price)
    : Math.max(initSl, pos.stop_loss_price);
  const slDist = Math.abs(pos.entry_price - barSlAnchor);
  const tpDist = Math.abs(pos.take_profit_price - pos.entry_price);
  const totalDist = slDist + tpDist;
  const entryPct = totalDist > 0 ? (slDist / totalDist) * 100 : 33.3;

  const bracketSpan = isLong
    ? pos.take_profit_price - barSlAnchor
    : barSlAnchor - pos.take_profit_price;
  let activeSlPct: number | null = null;
  if (bracketSpan > 0 && Math.abs(pos.stop_loss_price - barSlAnchor) > 1e-12) {
    const rawSlPct = isLong
      ? ((pos.stop_loss_price - barSlAnchor) / bracketSpan) * 100
      : ((barSlAnchor - pos.stop_loss_price) / bracketSpan) * 100;
    activeSlPct = Math.min(100, Math.max(0, rawSlPct));
  }

  // Map MFE (%) and MAE (%) proportionally onto the Initial SL <-> Entry <-> TP track
  const slPctPrice = pos.entry_price > 0 ? (slDist / pos.entry_price) * 100 : 1;
  const tpPctPrice = pos.entry_price > 0 ? (tpDist / pos.entry_price) * 100 : 2;
  const mfeFrac = tpPctPrice > 0 ? Math.min(1, Math.max(0, pos.mfe_pct / tpPctPrice)) : 0;
  const maeFrac = slPctPrice > 0 ? Math.min(1, Math.max(0, pos.mae_pct / slPctPrice)) : 0;

  const mfeWidth = mfeFrac * (100 - entryPct);
  const maeWidth = maeFrac * entryPct;
  return { entryPct, mfeWidth, maeWidth, activeSlPct };
}

function getRatchetStageBadge(pos: OpenPositionItem): { label: string; className: string } | null {
  const stage = pos.ratchet_stage ?? 0;
  if (stage >= 3) {
    return {
      label: "S3 RUNNER",
      className: "border-[#10B981]/60 bg-[#10B981]/15 text-[#10B981]",
    };
  }
  if (stage === 2) {
    return {
      label: "S2 LOCK",
      className: "border-[#10B981]/50 bg-[#10B981]/10 text-[#10B981]",
    };
  }
  if (stage === 1 || pos.trailing_be_activated) {
    return {
      label: "S1 BE LOCK",
      className: "border-[#D97706]/60 bg-[#D97706]/10 text-[#D97706]",
    };
  }
  return null;
}

export const PositionsAndTransactionsPanel: React.FC<
  PositionsAndTransactionsPanelProps
> = ({ openPositions, recentTransactions, livePrices }) => {
  return (
    <section className="bg-[#111419] border border-[#222832] rounded-[3px] flex flex-col">
      {/* Open Positions Header */}
      <div className="px-4 py-2.5 bg-[#161B22] border-b border-[#222832] flex items-center justify-between">
        <h2 className="text-[11px] font-semibold uppercase tracking-wider text-[#E6EDF3]">
          ACTIVE POSITIONS & EXECUTION LEDGER
        </h2>
        <span className="font-mono text-[10px] text-[#848D97] tabular-nums">
          OPEN: {openPositions.length} | RECENT: {recentTransactions.length}
        </span>
      </div>

      {/* Active Open Positions with Visual SL <-> Entry <-> TP Range Bar */}
      <div className="border-b border-[#222832]">
        <div className="px-4 py-1.5 bg-[#0A0C0F]/60 border-b border-[#222832] text-[10px] font-semibold uppercase tracking-wider text-[#848D97]">
          OPEN POSITIONS
        </div>
        {openPositions.length === 0 ? (
          <div className="px-4 py-3 font-mono text-[11px] text-[#484F58]">
            Flat book. Zero active positions open.
          </div>
        ) : (
          <div className="divide-y divide-[#222832]">
            {openPositions.map((pos) => {
              const { entryPct, mfeWidth, maeWidth, activeSlPct } =
                computeRangeGeometry(pos);
              const ratchetStage = pos.ratchet_stage ?? 0;
              const stageBadge = getRatchetStageBadge(pos);
              const isBull =
                pos.direction === "LONG" || pos.direction === "BUY_YES";
              const live = computeLivePositionMetrics(pos, livePrices);

              const markFlashColor =
                live?.flash === "up"
                  ? "text-[#10B981]"
                  : live?.flash === "down"
                  ? "text-[#EF4444]"
                  : "text-[#E6EDF3]";

              const upnlColor = !live
                ? "text-[#848D97]"
                : live.unrealizedPnlUsd > 0
                ? "text-[#10B981]"
                : live.unrealizedPnlUsd < 0
                ? "text-[#EF4444]"
                : "text-[#E6EDF3]";

              const cursorBg = !live
                ? "bg-[#E6EDF3]"
                : live.unrealizedPnlUsd > 0
                ? "bg-[#10B981]"
                : live.unrealizedPnlUsd < 0
                ? "bg-[#EF4444]"
                : "bg-[#E6EDF3]";

              return (
                <div key={pos.order_id} className="p-3.5 space-y-2 bg-[#0A0C0F]/40">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex items-center gap-2 font-mono text-xs flex-wrap">
                      <span
                        className={`px-1.5 py-0.5 text-[10px] rounded-[2px] border font-semibold ${
                          isBull
                            ? "border-[#10B981]/50 bg-[#10B981]/15 text-[#10B981]"
                            : "border-[#EF4444]/50 bg-[#EF4444]/15 text-[#EF4444]"
                        }`}
                      >
                        {pos.direction}
                      </span>
                      <span className="font-semibold text-[#E6EDF3]">
                        {shortSymbol(pos.symbol, 16)}
                      </span>
                      <span className="text-[10px] text-[#848D97]">
                        {shortStrategy(pos.strategy)}
                      </span>
                      <span className="px-1.5 py-0.25 text-[9px] border border-[#222832] bg-[#161B22] text-[#848D97] rounded-[2px]">
                        {pos.conviction_tier}
                      </span>
                      {stageBadge && (
                        <span
                          className={`px-1.5 py-0.25 text-[9px] border rounded-[2px] ${stageBadge.className}`}
                        >
                          {stageBadge.label}
                        </span>
                      )}
                      {ratchetStage >= 3 && pos.runner_peak_price != null && (
                        <span className="px-1.5 py-0.25 text-[9px] border border-[#10B981]/30 bg-[#0A0C0F] text-[#848D97] rounded-[2px]">
                          PK {formatPrice(pos.runner_peak_price)}
                        </span>
                      )}
                    </div>
                    <div className="font-mono text-[11px] tabular-nums text-[#E6EDF3]">
                      {formatUsd(pos.position_size_usd)}{" "}
                      <span className="text-[#848D97]">
                        ({pos.leverage.toFixed(1)}x | MGN {formatUsd(pos.margin_locked_usd)} |{" "}
                        {formatHoldDuration(pos.opened_at_utc)})
                      </span>
                    </div>
                  </div>

                  {/* Live Mark Price, Unrealized PnL, R-Multiple & TP/SL Distance Strip */}
                  {live && (
                    <div className="px-2.5 py-1.5 bg-[#111419] border border-[#222832] rounded-[2px] flex flex-wrap items-center justify-between gap-x-4 gap-y-1 font-mono text-[11px] tabular-nums">
                      <div className="flex items-center gap-3 flex-wrap">
                        <span>
                          <span className="text-[#848D97] text-[10px] mr-1">MARK</span>
                          <span
                            className={`font-semibold transition-colors duration-200 ${markFlashColor}`}
                          >
                            {formatPrice(live.markPrice)}
                          </span>
                        </span>
                        <span className={`font-semibold ${upnlColor}`}>
                          {formatUsd(live.unrealizedPnlUsd, true)}{" "}
                          <span className="text-[10px] font-normal">
                            ({formatPct(live.unrealizedPnlPct, true)})
                          </span>
                        </span>
                        {live.rMultiple !== null && (
                          <span className={`text-[10px] font-semibold ${upnlColor}`}>
                            {live.rMultiple >= 0 ? "+" : ""}
                            {live.rMultiple.toFixed(2)}R
                          </span>
                        )}
                      </div>
                      <div className="flex items-center gap-3 text-[10px] text-[#848D97]">
                        <span>
                          TO SL{" "}
                          <span className="text-[#EF4444]">
                            {live.distToSlPct.toFixed(2)}%
                          </span>
                        </span>
                        <span>
                          TO TP{" "}
                          <span className="text-[#10B981]">
                            {live.distToTpPct.toFixed(2)}%
                          </span>
                        </span>
                      </div>
                    </div>
                  )}

                  {/* SL <-> Entry <-> TP Visual Range Bar with MFE/MAE Progress + Live Mark Cursor */}
                  <div className="space-y-1">
                    <div className="relative h-2.5 bg-[#161B22] border border-[#222832] rounded-[2px] overflow-hidden">
                      {/* MAE crimson progress from Entry toward SL */}
                      {maeWidth > 0 && (
                        <div
                          className="absolute top-0 bottom-0 bg-[#EF4444]/40"
                          style={{
                            left: `${Math.max(0, entryPct - maeWidth)}%`,
                            width: `${maeWidth}%`,
                          }}
                        />
                      )}
                      {/* MFE emerald progress from Entry toward TP */}
                      {mfeWidth > 0 && (
                        <div
                          className="absolute top-0 bottom-0 bg-[#10B981]/45"
                          style={{
                            left: `${entryPct}%`,
                            width: `${mfeWidth}%`,
                          }}
                        />
                      )}
                      {/* Crisp Entry Anchor Hairline */}
                      <div
                        className="absolute top-0 bottom-0 w-[1px] bg-[#848D97]"
                        style={{ left: `${entryPct}%` }}
                      />
                      {/* Ratcheted Active SL Hairline when moved past initial SL */}
                      {activeSlPct !== null && (
                        <div
                          className={`absolute top-0 bottom-0 w-[2px] ${
                            ratchetStage >= 2 ? "bg-[#10B981]" : "bg-[#D97706]"
                          }`}
                          style={{ left: `${activeSlPct}%` }}
                        />
                      )}
                      {/* Smooth GPU-translated 2px Live Mark Cursor */}
                      {live && (
                        <div className="absolute top-0 bottom-0 left-0 right-[2px] pointer-events-none">
                          <div
                            className="w-full h-full transition-transform duration-250 ease-out will-change-transform"
                            style={{
                              transform: `translateX(${live.cursorPct}%)`,
                            }}
                          >
                            <div className={`w-[2px] h-full ${cursorBg}`} />
                          </div>
                        </div>
                      )}
                    </div>
                    <div className="flex items-center justify-between font-mono text-[10px] tabular-nums">
                      <span
                        className={
                          ratchetStage >= 2
                            ? "text-[#10B981]"
                            : ratchetStage === 1
                            ? "text-[#D97706]"
                            : "text-[#EF4444]"
                        }
                      >
                        {ratchetStage >= 1 ? `SL[S${ratchetStage}]` : "SL"}{" "}
                        {formatPrice(pos.stop_loss_price)} (MAE -{pos.mae_pct.toFixed(2)}%)
                      </span>
                      <span className="text-[#E6EDF3]">
                        ENT {formatPrice(pos.entry_price)}
                      </span>
                      <span className="text-[#10B981]">
                        TP {formatPrice(pos.take_profit_price)} (MFE +{pos.mfe_pct.toFixed(2)}%)
                      </span>
                    </div>
                  </div>
                </div>
              );
            })}
          </div>
        )}
      </div>

      {/* Recent Transactions (Table on md+, Dense Stacked Cards on Mobile) */}
      <div className="px-4 py-1.5 bg-[#0A0C0F]/60 border-b border-[#222832] text-[10px] font-semibold uppercase tracking-wider text-[#848D97]">
        RECENT TRANSACTIONS (LAST 30)
      </div>

      {recentTransactions.length === 0 ? (
        <div className="px-4 py-6 text-center font-mono text-[11px] text-[#484F58]">
          No executed transactions recorded in ledger yet.
        </div>
      ) : (
        <>
          {/* Desktop Table */}
          <div className="hidden md:block overflow-x-auto max-h-[380px] overflow-y-auto">
            <table className="w-full text-left border-collapse">
              <thead className="sticky top-0 bg-[#161B22] border-b border-[#222832] text-[10px] font-semibold uppercase tracking-wider text-[#848D97]">
                <tr>
                  <th className="py-2 px-3">TIME</th>
                  <th className="py-2 px-2">SYMBOL</th>
                  <th className="py-2 px-2">STRAT</th>
                  <th className="py-2 px-2">DIR</th>
                  <th className="py-2 px-2 text-right">ENT / EXIT</th>
                  <th className="py-2 px-2 text-right">SIZE</th>
                  <th className="py-2 px-2 text-right">NET PNL</th>
                  <th className="py-2 px-3">REASON</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-[#222832] font-mono text-[11px] tabular-nums">
                {recentTransactions.map((tx) => {
                  const isOpen = tx.status === "OPEN";
                  const isBe = tx.status === "CLOSED_BE";
                  const isTrailWin = tx.status === "CLOSED_TP_TRAIL";
                  const pnlColor = isOpen
                    ? "text-[#848D97]"
                    : isBe
                    ? "text-[#D97706]"
                    : isTrailWin || tx.realized_pnl_usd > 0
                    ? "text-[#10B981]"
                    : tx.realized_pnl_usd < 0
                    ? "text-[#EF4444]"
                    : "text-[#E6EDF3]";
                  const dirColor =
                    tx.direction === "LONG" || tx.direction === "BUY_YES"
                      ? "text-[#10B981]"
                      : "text-[#EF4444]";
                  return (
                    <tr
                      key={tx.order_id}
                      className="hover:bg-[#161B22]/60 transition-colors"
                    >
                      <td className="py-1.5 px-3 text-[#848D97] whitespace-nowrap">
                        {formatDateTime(tx.closed_at_utc || tx.opened_at_utc)}
                      </td>
                      <td className="py-1.5 px-2 font-semibold text-[#E6EDF3] whitespace-nowrap">
                        {shortSymbol(tx.symbol, 12)}
                      </td>
                      <td className="py-1.5 px-2 text-[#848D97] whitespace-nowrap text-[10px]">
                        {shortStrategy(tx.strategy)}
                      </td>
                      <td className={`py-1.5 px-2 whitespace-nowrap ${dirColor}`}>
                        {tx.direction}
                      </td>
                      <td className="py-1.5 px-2 text-right text-[#E6EDF3] whitespace-nowrap">
                        {formatPrice(tx.entry_price)}
                        <span className="text-[#484F58]"> / </span>
                        {tx.exit_price !== null ? formatPrice(tx.exit_price) : "OPEN"}
                      </td>
                      <td className="py-1.5 px-2 text-right text-[#848D97] whitespace-nowrap">
                        {formatUsd(tx.position_size_usd)}
                      </td>
                      <td
                        className={`py-1.5 px-2 text-right font-semibold whitespace-nowrap ${pnlColor}`}
                      >
                        {isOpen ? "--" : formatUsd(tx.realized_pnl_usd, true)}
                      </td>
                      <td className="py-1.5 px-3 text-[10px] text-[#848D97] whitespace-nowrap">
                        {tx.close_reason || tx.status}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>

          {/* Mobile Dense Cards */}
          <div className="md:hidden divide-y divide-[#222832] max-h-[380px] overflow-y-auto">
            {recentTransactions.map((tx) => {
              const isOpen = tx.status === "OPEN";
              const isBe = tx.status === "CLOSED_BE";
              const isTrailWin = tx.status === "CLOSED_TP_TRAIL";
              const pnlColor = isOpen
                ? "text-[#848D97]"
                : isBe
                ? "text-[#D97706]"
                : isTrailWin || tx.realized_pnl_usd > 0
                ? "text-[#10B981]"
                : tx.realized_pnl_usd < 0
                ? "text-[#EF4444]"
                : "text-[#E6EDF3]";
              return (
                <div key={tx.order_id} className="p-3 space-y-1 font-mono text-[11px] tabular-nums">
                  <div className="flex items-center justify-between gap-2">
                    <div className="flex items-center gap-1.5">
                      <span className="font-semibold text-[#E6EDF3]">
                        {shortSymbol(tx.symbol, 14)}
                      </span>
                      <span
                        className={
                          tx.direction === "LONG" || tx.direction === "BUY_YES"
                            ? "text-[#10B981]"
                            : "text-[#EF4444]"
                        }
                      >
                        {tx.direction}
                      </span>
                      <span className="text-[10px] text-[#848D97]">
                        {shortStrategy(tx.strategy)}
                      </span>
                    </div>
                    <span className={`font-semibold ${pnlColor}`}>
                      {isOpen ? "OPEN" : formatUsd(tx.realized_pnl_usd, true)}
                    </span>
                  </div>
                  <div className="flex items-center justify-between text-[10px] text-[#848D97]">
                    <span>
                      {formatPrice(tx.entry_price)} {"->"} {tx.exit_price !== null ? formatPrice(tx.exit_price) : "LIVE"} | {formatUsd(tx.position_size_usd)}
                    </span>
                    <span>{tx.close_reason || tx.status}</span>
                  </div>
                  <div className="text-[10px] text-[#484F58]">
                    {formatDateTime(tx.closed_at_utc || tx.opened_at_utc)}
                  </div>
                </div>
              );
            })}
          </div>
        </>
      )}
    </section>
  );
};
