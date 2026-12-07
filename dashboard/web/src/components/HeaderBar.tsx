import React, { useMemo } from "react";
import type {
  LivePriceEntry,
  MarketFeedStatus,
  OpenPositionItem,
  StreamConnectionState,
  SummaryMetrics,
} from "../types/telemetry";
import { formatAgeCompact, formatPct, formatUsd } from "../lib/format";
import { computeTotalUnrealizedPnl } from "../lib/livePnl";

interface HeaderBarProps {
  summary: SummaryMetrics;
  openPositions: OpenPositionItem[];
  livePrices: Record<string, LivePriceEntry>;
  streamState: StreamConnectionState;
  wsFeedStatus: MarketFeedStatus;
  hasToken: boolean;
  onLock: () => void;
  onRefresh: () => void;
}

export const HeaderBar: React.FC<HeaderBarProps> = ({
  summary,
  openPositions,
  livePrices,
  streamState,
  wsFeedStatus,
  hasToken,
  onLock,
  onRefresh,
}) => {
  const { totalUnrealizedPnlUsd, liveOpenCount } = useMemo(
    () => computeTotalUnrealizedPnl(openPositions, livePrices),
    [openPositions, livePrices]
  );

  const hasLiveUpnl = liveOpenCount > 0;
  const floatingEquityUsd = hasLiveUpnl
    ? summary.equity_usd + totalUnrealizedPnlUsd
    : summary.equity_usd;

  const upnlColor =
    totalUnrealizedPnlUsd > 0
      ? "text-[#10B981]"
      : totalUnrealizedPnlUsd < 0
      ? "text-[#EF4444]"
      : "text-[#848D97]";

  const pnlPositive = summary.cumulative_net_pnl_usd >= 0;
  const pnlColor =
    summary.cumulative_net_pnl_usd > 0
      ? "text-[#10B981]"
      : summary.cumulative_net_pnl_usd < 0
      ? "text-[#EF4444]"
      : "text-[#E6EDF3]";

  const sseDotColor =
    streamState === "CONNECTED"
      ? "bg-[#10B981]"
      : streamState === "RECONNECTING"
      ? "bg-[#D97706]"
      : "bg-[#EF4444]";

  const wsDotColor =
    wsFeedStatus === "LIVE"
      ? "bg-[#10B981]"
      : wsFeedStatus === "CONNECTING" || wsFeedStatus === "RECONNECTING"
      ? "bg-[#D97706]"
      : "bg-[#EF4444]";

  const wsLabel =
    wsFeedStatus === "LIVE"
      ? "LIVE"
      : wsFeedStatus === "CONNECTING"
      ? "SYNC"
      : wsFeedStatus === "RECONNECTING"
      ? "RECONN"
      : "OFF";

  const modeBadgeClass =
    summary.execution_mode === "FULL_AUTO"
      ? "border-[#10B981]/60 text-[#10B981] bg-[#10B981]/10"
      : summary.execution_mode === "SEMI_AUTO"
      ? "border-[#D97706]/60 text-[#D97706] bg-[#D97706]/10"
      : "border-[#30363D] text-[#E6EDF3] bg-[#161B22]";

  const aiPct =
    summary.ai_calls_24h_cap > 0
      ? Math.min(100, (summary.ai_calls_24h_used / summary.ai_calls_24h_cap) * 100)
      : 0;

  const regimeState = summary.btc_regime?.state ?? "NEUTRAL";
  const regimeShort =
    regimeState === "SEVERE_BEAR"
      ? "BEAR"
      : regimeState === "SEVERE_BULL"
      ? "BULL"
      : "NEUTRAL";
  const regimeBadgeClass =
    regimeState === "SEVERE_BEAR"
      ? "border-[#EF4444]/60 text-[#EF4444] bg-[#EF4444]/10"
      : regimeState === "SEVERE_BULL"
      ? "border-[#10B981]/60 text-[#10B981] bg-[#10B981]/10"
      : "border-[#30363D] text-[#848D97] bg-[#0A0C0F]";
  const regimeTitle =
    summary.btc_regime?.btc_6h_chg_pct !== null &&
    summary.btc_regime?.btc_6h_chg_pct !== undefined
      ? `BTC Regime ${regimeState} | 6H: ${summary.btc_regime.btc_6h_chg_pct.toFixed(2)}% | 24H: ${(summary.btc_regime.btc_24h_chg_pct ?? 0).toFixed(2)}%`
      : `BTC Macro Regime: ${regimeState}`;

  const openRiskUsd = summary.portfolio_open_risk_usd ?? 0;
  const maxRiskUsd = summary.portfolio_max_risk_usd ?? 6.0;
  const riskRatio = maxRiskUsd > 0 ? openRiskUsd / maxRiskUsd : 0;
  const riskBadgeClass =
    riskRatio >= 0.9
      ? "border-[#EF4444]/60 text-[#EF4444] bg-[#EF4444]/10"
      : riskRatio >= 0.65
      ? "border-[#D97706]/60 text-[#D97706] bg-[#D97706]/10"
      : "border-[#30363D] text-[#E6EDF3] bg-[#0A0C0F]";

  const houseMode = summary.risk_regime_mode ?? "BASE";
  const houseBasePct = summary.risk_regime_base_pct ?? 1.5;
  const houseModeBadgeClass =
    houseMode === "DEFENSE"
      ? "border-[#EF4444]/60 text-[#EF4444] bg-[#EF4444]/10"
      : houseMode === "BEAST_2" || houseMode === "BEAST_1"
      ? "border-[#10B981]/60 text-[#10B981] bg-[#10B981]/10"
      : "border-[#30363D] text-[#E6EDF3] bg-[#0A0C0F]";

  const radarBias = summary.ai_radar?.macro_bias ?? "NEUTRAL";
  const radarBlCount = summary.ai_radar?.blacklist_count ?? 0;
  const radarBadgeClass =
    radarBias === "PANIC" || radarBias === "RISK_OFF"
      ? "border-[#EF4444]/60 text-[#EF4444] bg-[#EF4444]/10"
      : radarBias === "RISK_ON"
      ? "border-[#10B981]/60 text-[#10B981] bg-[#10B981]/10"
      : radarBlCount > 0
      ? "border-[#D97706]/60 text-[#D97706] bg-[#D97706]/10"
      : "border-[#30363D] text-[#848D97] bg-[#0A0C0F]";
  const radarTitle = summary.ai_radar?.summary
    ? `AI Radar: ${radarBias} | Blacklist (${radarBlCount}): ${summary.ai_radar.blacklisted_symbols.join(", ") || "NONE"} | ${summary.ai_radar.summary}`
    : `Async AI Radar: ${radarBias} | Blacklisted symbols: ${radarBlCount}`;

  const closedBeCount = summary.closed_be_count ?? 0;
  const runnerCount =
    (summary.closed_tp_runner_count ?? 0) + (summary.active_runners_count ?? 0);

  return (
    <header className="bg-[#111419] border-b border-[#222832]">
      {/* Top Status Bar */}
      <div className="max-w-[1600px] mx-auto px-3 sm:px-5 py-2.5 flex flex-wrap items-center justify-between gap-2 border-b border-[#222832]">
        <div className="flex items-center gap-2.5 flex-wrap">
          <div className="flex items-center gap-2">
            <span className="inline-block w-1.5 h-4 bg-[#10B981] rounded-[1px]" />
            <span className="font-mono text-xs sm:text-sm font-semibold tracking-wider text-[#E6EDF3]">
              BOLT // v3.0 TELEMETRY
            </span>
          </div>
          <span className="font-mono text-[10px] uppercase tracking-wider px-1.5 py-0.5 border border-[#30363D] bg-[#0A0C0F] text-[#848D97] rounded-[2px]">
            READ-ONLY
          </span>
          <span
            className={`font-mono text-[10px] uppercase tracking-wider px-1.5 py-0.5 border rounded-[2px] ${modeBadgeClass}`}
          >
            {summary.execution_mode}
          </span>
          <span
            title={`Anti-Martingale House-Money Risk Regime (${houseMode} base=${houseBasePct.toFixed(1)}%)`}
            className={`font-mono text-[10px] uppercase tracking-wider px-1.5 py-0.5 border rounded-[2px] tabular-nums ${houseModeBadgeClass}`}
          >
            {houseMode} {houseBasePct.toFixed(1)}%
          </span>
          <span
            title={radarTitle}
            className={`font-mono text-[10px] uppercase tracking-wider px-1.5 py-0.5 border rounded-[2px] tabular-nums ${radarBadgeClass}`}
          >
            RADAR: {radarBias} | BL:{radarBlCount}
          </span>
          <span
            title={regimeTitle}
            className={`font-mono text-[10px] uppercase tracking-wider px-1.5 py-0.5 border rounded-[2px] tabular-nums ${regimeBadgeClass}`}
          >
            BTC: {regimeShort}
          </span>
          <span
            title={`Dynamic Portfolio Open Risk Budget (${houseMode} regime cap)`}
            className={`font-mono text-[10px] uppercase tracking-wider px-1.5 py-0.5 border rounded-[2px] tabular-nums ${riskBadgeClass}`}
          >
            RISK: {formatUsd(openRiskUsd)} / {formatUsd(maxRiskUsd)}
          </span>
          {summary.circuit_breaker_active && (
            <span
              title={summary.circuit_breaker_reason}
              className="font-mono text-[10px] uppercase tracking-wider px-1.5 py-0.5 border border-[#EF4444] bg-[#EF4444]/15 text-[#EF4444] rounded-[2px]"
            >
              CB ACTIVE
            </span>
          )}
        </div>

        <div className="flex items-center gap-2.5 sm:gap-3 text-[11px] font-mono tabular-nums flex-wrap">
          <div className="flex items-center gap-1.5 text-[#848D97]">
            <span className={`inline-block w-2 h-2 rounded-full ${sseDotColor}`} />
            <span className="text-[#E6EDF3]">SSE:{streamState === "CONNECTED" ? "ON" : streamState}</span>
            <span className="text-[#484F58]">|</span>
            <span className={`inline-block w-2 h-2 rounded-full ${wsDotColor}`} />
            <span className="text-[#E6EDF3]">WS:{wsLabel}</span>
            <span className="text-[#484F58]">|</span>
            <span
              className={
                summary.engine_alive ? "text-[#10B981]" : "text-[#D97706]"
              }
            >
              HB {formatAgeCompact(summary.heartbeat_age_sec)}
            </span>
          </div>
          <button
            type="button"
            onClick={onRefresh}
            className="px-2 py-0.5 border border-[#222832] hover:border-[#30363D] bg-[#161B22] text-[#848D97] hover:text-[#E6EDF3] rounded-[2px] text-[10px] uppercase tracking-wider cursor-pointer transition-colors"
          >
            SYNC
          </button>
          {hasToken && (
            <button
              type="button"
              onClick={onLock}
              className="px-2 py-0.5 border border-[#222832] hover:border-[#EF4444]/60 bg-[#161B22] text-[#848D97] hover:text-[#EF4444] rounded-[2px] text-[10px] uppercase tracking-wider cursor-pointer transition-colors"
            >
              LOCK
            </button>
          )}
        </div>
      </div>

      {/* Compact 6-KPI Strip (6 cols desktop, 2x3 grid mobile) */}
      <div className="max-w-[1600px] mx-auto grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-6 divide-x divide-y lg:divide-y-0 divide-[#222832]">
        <div className="px-3.5 py-2.5">
          <div className="flex items-center justify-between gap-1">
            <span className="text-[10px] font-semibold uppercase tracking-wider text-[#848D97]">
              {hasLiveUpnl ? "FLOATING EQUITY" : "EQUITY"}
            </span>
            {hasLiveUpnl && (
              <span
                className={`font-mono text-[10px] font-semibold tabular-nums ${upnlColor}`}
              >
                uPnL {formatUsd(totalUnrealizedPnlUsd, true)}
              </span>
            )}
          </div>
          <div className="mt-0.5 font-mono text-sm sm:text-base font-semibold tabular-nums text-[#E6EDF3]">
            {formatUsd(floatingEquityUsd)}
          </div>
          <div className="text-[10px] font-mono tabular-nums text-[#848D97]">
            AVAIL {formatUsd(summary.available_margin_usd)}
            {hasLiveUpnl && (
              <span className="text-[#484F58]">
                {" "}
                | REAL {formatUsd(summary.equity_usd)}
              </span>
            )}
          </div>
        </div>

        <div className="px-3.5 py-2.5">
          <div className="text-[10px] font-semibold uppercase tracking-wider text-[#848D97]">
            NET PNL
          </div>
          <div
            className={`mt-0.5 font-mono text-sm sm:text-base font-semibold tabular-nums ${pnlColor}`}
          >
            {formatUsd(summary.cumulative_net_pnl_usd, true)}
          </div>
          <div
            className={`text-[10px] font-mono tabular-nums ${
              pnlPositive ? "text-[#10B981]/80" : "text-[#EF4444]/80"
            }`}
          >
            {formatPct(summary.cumulative_net_pnl_pct, true)} | 24H{" "}
            {formatUsd(summary.rolling_24h_pnl_usd, true)}
          </div>
        </div>

        <div className="px-3.5 py-2.5">
          <div className="text-[10px] font-semibold uppercase tracking-wider text-[#848D97]">
            WIN RATE
          </div>
          <div className="mt-0.5 font-mono text-sm sm:text-base font-semibold tabular-nums text-[#E6EDF3]">
            {summary.wins + summary.losses > 0
              ? `${summary.win_rate_pct.toFixed(1)}%`
              : "--"}
          </div>
          <div className="text-[10px] font-mono tabular-nums text-[#848D97]">
            {summary.wins}W / {summary.losses}L / {closedBeCount}BE
            <span className="text-[#10B981]"> | RUN:{runnerCount}</span>
          </div>
        </div>

        <div className="px-3.5 py-2.5">
          <div className="text-[10px] font-semibold uppercase tracking-wider text-[#848D97]">
            PROFIT FACTOR
          </div>
          <div
            className={`mt-0.5 font-mono text-sm sm:text-base font-semibold tabular-nums ${
              summary.profit_factor !== null && summary.profit_factor >= 1.25
                ? "text-[#10B981]"
                : summary.profit_factor !== null && summary.profit_factor < 1.0
                ? "text-[#EF4444]"
                : "text-[#E6EDF3]"
            }`}
          >
            {summary.profit_factor !== null
              ? summary.profit_factor >= 99
                ? "INF"
                : summary.profit_factor.toFixed(2)
              : "--"}
          </div>
          <div className="text-[10px] font-mono tabular-nums text-[#848D97]">
            BRIER{" "}
            {summary.mean_brier_score !== null
              ? summary.mean_brier_score.toFixed(4)
              : "--"}
          </div>
        </div>

        <div className="px-3.5 py-2.5">
          <div className="text-[10px] font-semibold uppercase tracking-wider text-[#848D97]">
            AI QUOTA (24H)
          </div>
          <div className="mt-0.5 font-mono text-sm sm:text-base font-semibold tabular-nums text-[#E6EDF3]">
            {summary.ai_calls_24h_used}
            <span className="text-[#848D97] text-xs">
              /{summary.ai_calls_24h_cap}
            </span>
          </div>
          <div className="mt-1 h-1 w-full bg-[#161B22] rounded-[1px] overflow-hidden">
            <div
              className={`h-full ${
                aiPct >= 85
                  ? "bg-[#EF4444]"
                  : aiPct >= 65
                  ? "bg-[#D97706]"
                  : "bg-[#10B981]"
              }`}
              style={{ width: `${aiPct}%` }}
            />
          </div>
        </div>

        <div className="px-3.5 py-2.5">
          <div className="text-[10px] font-semibold uppercase tracking-wider text-[#848D97]">
            OPEN SLOTS
          </div>
          <div className="mt-0.5 font-mono text-sm sm:text-base font-semibold tabular-nums text-[#E6EDF3]">
            {summary.open_positions_count}
            <span className="text-[#848D97] text-xs">
              /{summary.max_concurrent_positions}
            </span>
          </div>
          <div className="text-[10px] font-mono tabular-nums text-[#848D97]">
            FEES {formatUsd(summary.total_fees_paid_usd)}
          </div>
        </div>
      </div>
    </header>
  );
};
