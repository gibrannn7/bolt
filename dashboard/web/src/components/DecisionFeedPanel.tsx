import React, { useMemo, useState } from "react";
import type { DecisionItem, TelemetryEventItem } from "../types/telemetry";
import { formatDateTime, shortStrategy, shortSymbol } from "../lib/format";

interface DecisionFeedPanelProps {
  recentDecisions: DecisionItem[];
  recentEvents: TelemetryEventItem[];
}

type FeedFilter = "ALL" | "PASS" | "VETO_DROP";

export const DecisionFeedPanel: React.FC<DecisionFeedPanelProps> = ({
  recentDecisions,
  recentEvents,
}) => {
  const [filter, setFilter] = useState<FeedFilter>("ALL");
  const [expandedId, setExpandedId] = useState<string | null>(null);

  const items = useMemo(() => {
    // Prefer rich SQLite Gate 2 evaluations; supplement with live Shield/Gate 2 SSE events if DB is empty
    const base: DecisionItem[] = [...recentDecisions];
    if (base.length === 0 && recentEvents.length > 0) {
      const liveFiltered = recentEvents
        .filter(
          (e) =>
            e.stage === "GATE2_STEP2A" ||
            e.stage === "GATE2_STEP2B" ||
            e.stage === "SHIELD"
        )
        .slice(-25)
        .reverse();
      for (const ev of liveFiltered) {
        base.push({
          anomaly_id: ev.event_id,
          ts_utc: ev.ts_utc,
          venue: ev.venue,
          symbol: ev.symbol,
          strategy: ev.strategy,
          direction: ev.direction,
          outcome: ev.outcome,
          ev_r: typeof ev.metrics.ev_r === "number" ? ev.metrics.ev_r : null,
          conviction_tier:
            typeof ev.metrics.tier === "string" ? ev.metrics.tier : ev.stage,
          risk_multiplier: 0,
          final_confidence_score:
            typeof ev.metrics.score === "number" ? Math.round(ev.metrics.score) : 0,
          estimated_win_probability:
            typeof ev.metrics.win_prob === "number" ? ev.metrics.win_prob : 0,
          red_team_veto: ev.outcome === "VETO",
          ai_latency_ms:
            typeof ev.metrics.latency_ms === "number"
              ? Math.round(ev.metrics.latency_ms)
              : null,
          summary: ev.reason,
          flaws: [],
          rvol_ratio: typeof ev.metrics.rvol === "number" ? ev.metrics.rvol : null,
          vwap_zscore:
            typeof ev.metrics.vwap_z === "number" ? ev.metrics.vwap_z : null,
          clv_ratio: typeof ev.metrics.clv === "number" ? ev.metrics.clv : null,
        });
      }
    }

    if (filter === "PASS") {
      return base.filter((d) => d.outcome === "PASS");
    }
    if (filter === "VETO_DROP") {
      return base.filter((d) => d.outcome !== "PASS");
    }
    return base;
  }, [recentDecisions, recentEvents, filter]);

  return (
    <section className="bg-[#111419] border border-[#222832] rounded-[3px] flex flex-col">
      <div className="px-4 py-2 bg-[#161B22] border-b border-[#222832] flex flex-wrap items-center justify-between gap-2">
        <h2 className="text-[11px] font-semibold uppercase tracking-wider text-[#E6EDF3]">
          LIVE GATE 2 AI & REJECTION FEED
        </h2>
        <div className="inline-flex border border-[#222832] rounded-[2px] bg-[#0A0C0F] p-0.5">
          {(
            [
              ["ALL", "ALL"],
              ["PASS", "PASS"],
              ["VETO_DROP", "VETO / DROP"],
            ] as const
          ).map(([key, label]) => (
            <button
              key={key}
              type="button"
              onClick={() => setFilter(key)}
              className={`px-2 py-0.5 font-mono text-[10px] uppercase tracking-wider rounded-[2px] cursor-pointer transition-colors ${
                filter === key
                  ? key === "PASS"
                    ? "bg-[#10B981]/20 text-[#10B981]"
                    : key === "VETO_DROP"
                    ? "bg-[#EF4444]/20 text-[#EF4444]"
                    : "bg-[#222832] text-[#E6EDF3]"
                  : "text-[#848D97] hover:text-[#E6EDF3]"
              }`}
            >
              {label}
            </button>
          ))}
        </div>
      </div>

      <div className="divide-y divide-[#222832] max-h-[520px] overflow-y-auto">
        {items.length === 0 ? (
          <div className="p-6 text-center space-y-1">
            <div className="font-mono text-xs text-[#848D97]">
              NO GATE 2 AI DECISIONS IN CURRENT FILTER
            </div>
            <div className="font-mono text-[10px] text-[#484F58]">
              Evaluations from DeepSeek-V4.1-Flash and gemini-decision-1 stream here automatically.
            </div>
          </div>
        ) : (
          items.map((item) => {
            const expanded = expandedId === item.anomaly_id;
            const badgeClass =
              item.outcome === "PASS"
                ? "border-[#10B981]/50 bg-[#10B981]/15 text-[#10B981]"
                : item.outcome === "VETO"
                ? "border-[#EF4444]/50 bg-[#EF4444]/15 text-[#EF4444]"
                : "border-[#D97706]/50 bg-[#D97706]/15 text-[#D97706]";

            return (
              <div
                key={`${item.anomaly_id}-${item.ts_utc}`}
                className="hover:bg-[#161B22]/50 transition-colors"
              >
                <button
                  type="button"
                  onClick={() =>
                    setExpandedId(expanded ? null : item.anomaly_id)
                  }
                  className="w-full text-left px-3.5 py-2.5 space-y-1.5 cursor-pointer"
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex items-center gap-2 font-mono text-xs min-w-0">
                      <span
                        className={`px-1.5 py-0.25 text-[10px] rounded-[2px] border font-semibold shrink-0 ${badgeClass}`}
                      >
                        {item.outcome}
                      </span>
                      <span className="font-semibold text-[#E6EDF3] truncate">
                        {shortSymbol(item.symbol, 14)}
                      </span>
                      {item.direction !== "NONE" && (
                        <span
                          className={
                            item.direction === "LONG" ||
                            item.direction === "BUY_YES"
                              ? "text-[#10B981] text-[10px]"
                              : "text-[#EF4444] text-[10px]"
                          }
                        >
                          {item.direction}
                        </span>
                      )}
                      <span className="text-[10px] text-[#848D97]">
                        {shortStrategy(item.strategy)}
                      </span>
                    </div>

                    <div className="flex items-center gap-2 font-mono text-[10px] tabular-nums text-[#848D97] shrink-0">
                      {item.ev_r !== null && (
                        <span
                          className={
                            item.ev_r >= 0.45
                              ? "text-[#10B981]"
                              : item.ev_r < 0
                              ? "text-[#EF4444]"
                              : "text-[#E6EDF3]"
                          }
                        >
                          EV {item.ev_r >= 0 ? "+" : ""}
                          {item.ev_r.toFixed(2)}R
                        </span>
                      )}
                      <span>SCR {item.final_confidence_score}</span>
                      {item.ai_latency_ms !== null && (
                        <span>{item.ai_latency_ms}ms</span>
                      )}
                    </div>
                  </div>

                  <div className="flex items-start justify-between gap-2">
                    <p
                      className={`text-[11px] font-mono text-[#848D97] leading-snug ${
                        expanded ? "" : "line-clamp-2"
                      }`}
                    >
                      {item.summary || "No catalyst summary recorded."}
                    </p>
                    <span className="font-mono text-[10px] text-[#484F58] shrink-0 tabular-nums">
                      {formatDateTime(item.ts_utc)}
                    </span>
                  </div>
                </button>

                {expanded && (
                  <div className="px-3.5 pb-3 pt-0.5 space-y-2">
                    <div className="flex flex-wrap gap-1.5 font-mono text-[10px] tabular-nums">
                      <span className="px-2 py-0.5 bg-[#0A0C0F] border border-[#222832] rounded-[2px]">
                        <span className="text-[#848D97]">TIER: </span>
                        <span className="text-[#E6EDF3]">
                          {item.conviction_tier}
                        </span>
                      </span>
                      <span className="px-2 py-0.5 bg-[#0A0C0F] border border-[#222832] rounded-[2px]">
                        <span className="text-[#848D97]">P_WIN: </span>
                        <span className="text-[#E6EDF3]">
                          {(item.estimated_win_probability * 100).toFixed(1)}%
                        </span>
                      </span>
                      {item.rvol_ratio !== null && (
                        <span className="px-2 py-0.5 bg-[#0A0C0F] border border-[#222832] rounded-[2px]">
                          <span className="text-[#848D97]">RVOL: </span>
                          <span className="text-[#E6EDF3]">
                            {item.rvol_ratio.toFixed(2)}x
                          </span>
                        </span>
                      )}
                      {item.vwap_zscore !== null && (
                        <span className="px-2 py-0.5 bg-[#0A0C0F] border border-[#222832] rounded-[2px]">
                          <span className="text-[#848D97]">VWAP_Z: </span>
                          <span className="text-[#E6EDF3]">
                            {item.vwap_zscore >= 0 ? "+" : ""}
                            {item.vwap_zscore.toFixed(2)}
                          </span>
                        </span>
                      )}
                      {item.clv_ratio !== null && (
                        <span className="px-2 py-0.5 bg-[#0A0C0F] border border-[#222832] rounded-[2px]">
                          <span className="text-[#848D97]">CLV: </span>
                          <span className="text-[#E6EDF3]">
                            {item.clv_ratio.toFixed(2)}
                          </span>
                        </span>
                      )}
                    </div>

                    {item.flaws.length > 0 && (
                      <div className="p-2 bg-[#EF4444]/10 border border-[#EF4444]/30 rounded-[2px] space-y-1">
                        <div className="text-[9px] font-semibold uppercase tracking-wider text-[#EF4444]">
                          RED-TEAM FLAGS
                        </div>
                        {item.flaws.map((f, idx) => (
                          <div
                            key={idx}
                            className="font-mono text-[10px] text-[#E6EDF3]"
                          >
                            - {f}
                          </div>
                        ))}
                      </div>
                    )}
                  </div>
                )}
              </div>
            );
          })
        )}
      </div>
    </section>
  );
};
