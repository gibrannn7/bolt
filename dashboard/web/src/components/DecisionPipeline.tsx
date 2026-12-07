import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type {
  DecisionItem,
  Funnel24hMetrics,
  TelemetryEventItem,
} from "../types/telemetry";
import { formatShortTime, shortStrategy, shortSymbol } from "../lib/format";

interface DecisionPipelineProps {
  events: TelemetryEventItem[];
  funnel24h: Funnel24hMetrics;
  recentDecisions: DecisionItem[];
  latestLiveEvent: TelemetryEventItem | null;
}

type NodeId =
  | "SOURCE_HL"
  | "SOURCE_PM"
  | "GATE1"
  | "SHIELD"
  | "GATE2"
  | "GATE3"
  | "EXECUTION";

interface ActiveBeam {
  id: string;
  pathKey: string;
  kind: "PASS" | "DROP";
  targetNode: NodeId | "SINK";
  sourceNode: NodeId;
  event: TelemetryEventItem;
}

// Desktop orthogonal/chamfered circuit path geometry (viewBox 0 0 1160 256)
const DESKTOP_CONDUITS: Record<string, string> = {
  HL_TO_G1: "M 156 62 H 180 L 192 98 H 212",
  PM_TO_G1: "M 156 142 H 180 L 192 106 H 212",
  G1_TO_SHIELD: "M 370 102 H 404",
  SHIELD_TO_G2: "M 556 102 H 590",
  G2_TO_G3: "M 750 102 H 784",
  G3_TO_EXEC: "M 948 102 H 982",
  // Rejection Sink Spurs (branching downward to Sink Rail y=208)
  G1_DROP: "M 291 140 V 208",
  SHIELD_DROP: "M 480 140 V 208",
  G2_DROP: "M 670 140 V 208",
  G3_DROP: "M 866 140 V 208",
};

function mapEventToBeam(ev: TelemetryEventItem): Omit<ActiveBeam, "id"> {
  const isPass =
    ev.outcome === "PASS" || ev.outcome === "EXECUTE" || ev.outcome === "CLOSE";
  const isPm = ev.venue === "POLYMARKET";

  switch (ev.stage) {
    case "GATE1_SCAN":
      if (isPass) {
        return {
          pathKey: isPm ? "PM_TO_G1" : "HL_TO_G1",
          kind: "PASS",
          sourceNode: isPm ? "SOURCE_PM" : "SOURCE_HL",
          targetNode: "GATE1",
          event: ev,
        };
      }
      return {
        pathKey: "G1_DROP",
        kind: "DROP",
        sourceNode: "GATE1",
        targetNode: "SINK",
        event: ev,
      };
    case "GATE1_FILTER":
      return isPass
        ? {
            pathKey: "G1_TO_SHIELD",
            kind: "PASS",
            sourceNode: "GATE1",
            targetNode: "SHIELD",
            event: ev,
          }
        : {
            pathKey: "G1_DROP",
            kind: "DROP",
            sourceNode: "GATE1",
            targetNode: "SINK",
            event: ev,
          };
    case "SHIELD":
      return isPass
        ? {
            pathKey: "SHIELD_TO_G2",
            kind: "PASS",
            sourceNode: "SHIELD",
            targetNode: "GATE2",
            event: ev,
          }
        : {
            pathKey: "SHIELD_DROP",
            kind: "DROP",
            sourceNode: "SHIELD",
            targetNode: "SINK",
            event: ev,
          };
    case "GATE2_AI":
    case "GATE2_STEP2A":
    case "GATE2_STEP2B":
      return isPass
        ? {
            pathKey: "G2_TO_G3",
            kind: "PASS",
            sourceNode: "GATE2",
            targetNode: "GATE3",
            event: ev,
          }
        : {
            pathKey: "G2_DROP",
            kind: "DROP",
            sourceNode: "GATE2",
            targetNode: "SINK",
            event: ev,
          };
    case "GATE3_RISK":
      return isPass
        ? {
            pathKey: "G3_TO_EXEC",
            kind: "PASS",
            sourceNode: "GATE3",
            targetNode: "EXECUTION",
            event: ev,
          }
        : {
            pathKey: "G3_DROP",
            kind: "DROP",
            sourceNode: "GATE3",
            targetNode: "SINK",
            event: ev,
          };
    case "EXECUTION":
    default:
      return {
        pathKey: "G3_TO_EXEC",
        kind: "PASS",
        sourceNode: "GATE3",
        targetNode: "EXECUTION",
        event: ev,
      };
  }
}

function stageMatchesNode(stage: string, node: NodeId): boolean {
  if (node === "SOURCE_HL" || node === "SOURCE_PM") return stage === "GATE1_SCAN";
  if (node === "GATE1") return stage === "GATE1_SCAN" || stage === "GATE1_FILTER";
  if (node === "SHIELD") return stage === "SHIELD";
  if (node === "GATE2")
    return (
      stage === "GATE2_AI" ||
      stage === "GATE2_STEP2A" ||
      stage === "GATE2_STEP2B" ||
      stage === "AI_RADAR_UPDATE"
    );
  if (node === "GATE3") return stage === "GATE3_RISK";
  if (node === "EXECUTION") return stage === "EXECUTION";
  return false;
}

export const DecisionPipeline: React.FC<DecisionPipelineProps> = ({
  events,
  funnel24h,
  recentDecisions,
  latestLiveEvent,
}) => {
  const [activeBeams, setActiveBeams] = useState<ActiveBeam[]>([]);
  const [nodeFlash, setNodeFlash] = useState<
    Partial<Record<NodeId, { kind: "PASS" | "DROP"; seq: number }>>
  >({});
  const [selectedEvent, setSelectedEvent] = useState<TelemetryEventItem | null>(
    null
  );
  const [selectedNode, setSelectedNode] = useState<NodeId | null>(null);
  const [isReplaying, setIsReplaying] = useState(false);
  const [nowMs, setNowMs] = useState<number>(() => Date.now());

  const replayTimersRef = useRef<number[]>([]);
  const beamSeqRef = useRef(0);

  // 1-second tick for Gate 1 next-scan countdown pill
  useEffect(() => {
    const id = window.setInterval(() => {
      setNowMs(Date.now());
    }, 1000);
    return () => window.clearInterval(id);
  }, []);

  const fireBeam = useCallback((ev: TelemetryEventItem) => {
    if (ev.stage === "REGIME_STATUS" || ev.stage === "AI_RADAR_UPDATE") return;
    const mapped = mapEventToBeam(ev);
    const seq = ++beamSeqRef.current;
    const beamId = `beam-${seq}-${ev.event_id}`;
    const newBeam: ActiveBeam = { ...mapped, id: beamId };

    setActiveBeams((prev) => [...prev.slice(-10), newBeam]);

    const flashNode: NodeId =
      mapped.targetNode === "SINK" ? mapped.sourceNode : mapped.targetNode;
    setNodeFlash((prev) => ({
      ...prev,
      [flashNode]: { kind: mapped.kind, seq },
    }));

    window.setTimeout(() => {
      setActiveBeams((prev) => prev.filter((b) => b.id !== beamId));
    }, 860);
  }, []);

  // Trigger beam animation whenever a live SSE event arrives
  useEffect(() => {
    if (!latestLiveEvent) return;
    fireBeam(latestLiveEvent);
  }, [latestLiveEvent, fireBeam]);

  // Clear replay timers on unmount
  useEffect(() => {
    return () => {
      for (const t of replayTimersRef.current) {
        window.clearTimeout(t);
      }
    };
  }, []);

  // Build replayable cycle trace (prefers recent_events; falls back to recent_decisions if JSONL is empty)
  const replayTrace = useMemo<TelemetryEventItem[]>(() => {
    const pipelineEvents = events.filter(
      (e) => e.stage !== "REGIME_STATUS" && e.stage !== "AI_RADAR_UPDATE"
    );
    if (pipelineEvents.length > 0) {
      return pipelineEvents.slice(-12);
    }
    if (recentDecisions.length > 0) {
      return recentDecisions
        .slice(0, 6)
        .reverse()
        .flatMap((d) => {
          const baseMetrics: Record<string, unknown> = {
            rvol: d.rvol_ratio,
            vwap_z: d.vwap_zscore,
            clv: d.clv_ratio,
            ev_r: d.ev_r,
            score: d.final_confidence_score,
            tier: d.conviction_tier,
            latency_ms: d.ai_latency_ms,
          };
          return [
            {
              schema_version: "1.0",
              event_id: `replay-g1-${d.anomaly_id}`,
              ts_utc: d.ts_utc,
              venue: d.venue,
              symbol: d.symbol,
              strategy: d.strategy,
              stage: "GATE1_FILTER",
              outcome: "PASS",
              direction: d.direction,
              reason: `${shortStrategy(d.strategy)} passed Gate 1 quant thresholds`,
              metrics: baseMetrics,
            },
            {
              schema_version: "1.0",
              event_id: `replay-g2-${d.anomaly_id}`,
              ts_utc: d.ts_utc,
              venue: d.venue,
              symbol: d.symbol,
              strategy: d.strategy,
              stage: "GATE2_STEP2B",
              outcome: d.outcome,
              direction: d.direction,
              reason:
                d.outcome === "PASS"
                  ? d.summary || `Passed ${d.conviction_tier}`
                  : d.flaws[0] || d.summary || `Rejected (${d.conviction_tier})`,
              metrics: baseMetrics,
            },
          ];
        });
    }
    return [];
  }, [events, recentDecisions]);

  const handleReplay = () => {
    for (const t of replayTimersRef.current) {
      window.clearTimeout(t);
    }
    replayTimersRef.current = [];

    if (replayTrace.length === 0) return;
    setIsReplaying(true);

    replayTrace.forEach((ev, idx) => {
      const timerId = window.setTimeout(() => {
        fireBeam(ev);
        setSelectedEvent(ev);
        if (idx === replayTrace.length - 1) {
          const endTimer = window.setTimeout(() => setIsReplaying(false), 900);
          replayTimersRef.current.push(endTimer);
        }
      }, idx * 430);
      replayTimersRef.current.push(timerId);
    });
  };

  // Compute live node counters combining 24h DB funnel metrics + recent telemetry events
  const latestHlScan = useMemo(() => {
    for (let i = events.length - 1; i >= 0; i--) {
      if (events[i].stage === "GATE1_SCAN" && events[i].venue === "HYPERLIQUID") {
        return events[i];
      }
    }
    return null;
  }, [events]);

  const latestPmScan = useMemo(() => {
    for (let i = events.length - 1; i >= 0; i--) {
      if (events[i].stage === "GATE1_SCAN" && events[i].venue === "POLYMARKET") {
        return events[i];
      }
    }
    return null;
  }, [events]);

  const nextScanCountdown = useMemo<{ label: string; scanning: boolean }>(() => {
    const refEvent = latestHlScan ?? latestPmScan;
    if (!refEvent || !refEvent.ts_utc) {
      return { label: "NEXT SCAN --:--", scanning: false };
    }
    const lastMs = Date.parse(refEvent.ts_utc);
    if (Number.isNaN(lastMs)) {
      return { label: "NEXT SCAN --:--", scanning: false };
    }
    const remainingSec = Math.ceil((lastMs + 300_000 - nowMs) / 1000);
    if (remainingSec <= 0) {
      return { label: "SCANNING...", scanning: true };
    }
    const clamped = Math.min(300, remainingSec);
    const mm = String(Math.floor(clamped / 60)).padStart(2, "0");
    const ss = String(clamped % 60).padStart(2, "0");
    return { label: `NEXT SCAN ${mm}:${ss}`, scanning: false };
  }, [latestHlScan, latestPmScan, nowMs]);

  const hlEvalCount =
    typeof latestHlScan?.metrics?.evaluated_count === "number"
      ? latestHlScan.metrics.evaluated_count
      : funnel24h.hl_scanned;
  const pmEvalCount =
    typeof latestPmScan?.metrics?.evaluated_count === "number"
      ? latestPmScan.metrics.evaluated_count
      : funnel24h.pm_scanned;

  const gate1PassCount = funnel24h.hl_passed_gate1 + funnel24h.pm_passed_gate1;
  const shieldDropCount = funnel24h.pre_gate2_shield_blocked;
  const gate2Total = funnel24h.gate2_approved + funnel24h.gate2_vetoed;

  const gate3Stats = useMemo(() => {
    let passCount = 0;
    let dropCount = 0;
    const reasonCounts: Record<string, number> = {};
    for (const ev of events) {
      if (ev.stage !== "GATE3_RISK") continue;
      if (ev.outcome === "PASS" || ev.outcome === "EXECUTE") {
        passCount += 1;
      } else if (ev.outcome === "DROP" || ev.outcome === "VETO") {
        dropCount += 1;
        const metricCode =
          typeof ev.metrics?.drop_code === "string" && ev.metrics.drop_code.trim()
            ? ev.metrics.drop_code.trim().toUpperCase()
            : "";
        const reasonPrefix = ev.reason.includes(":")
          ? ev.reason.split(":")[0].trim().toUpperCase()
          : "";
        const code = metricCode || reasonPrefix || "DROP";
        reasonCounts[code] = (reasonCounts[code] || 0) + 1;
      }
    }
    if (passCount === 0 && funnel24h.trades_opened > 0) {
      passCount = funnel24h.trades_opened;
    }
    const topCodes = Object.entries(reasonCounts)
      .sort((a, b) => b[1] - a[1])
      .slice(0, 2)
      .map(([code]) => code);
    return {
      passCount,
      dropCount,
      topCodesLabel: topCodes.length > 0 ? topCodes.join(" / ") : "BETA<=3 / 4% SL",
    };
  }, [events, funnel24h.trades_opened]);

  const latestExecLatencyMs = useMemo<number | null>(() => {
    for (let i = events.length - 1; i >= 0; i--) {
      const m = events[i].metrics;
      if (typeof m?.total_exec_delay_ms === "number" && Number.isFinite(m.total_exec_delay_ms)) {
        return Math.round(m.total_exec_delay_ms);
      }
      if (
        events[i].stage === "GATE2_AI" &&
        typeof m?.latency_ms === "number" &&
        Number.isFinite(m.latency_ms)
      ) {
        return Math.round(m.latency_ms);
      }
    }
    return null;
  }, [events]);

  const rejectionPills = useMemo(() => {
    const drops = events
      .filter((e) => e.outcome === "DROP" || e.outcome === "VETO")
      .slice(-6)
      .reverse();
    if (drops.length > 0) return drops;
    return recentDecisions
      .filter((d) => d.outcome !== "PASS")
      .slice(0, 5)
      .map(
        (d): TelemetryEventItem => ({
          schema_version: "1.0",
          event_id: `db-veto-${d.anomaly_id}`,
          ts_utc: d.ts_utc,
          venue: d.venue,
          symbol: d.symbol,
          strategy: d.strategy,
          stage: "GATE2_STEP2B",
          outcome: d.outcome,
          direction: d.direction,
          reason: d.flaws[0] || d.summary || `Rejected (${d.conviction_tier})`,
          metrics: {
            ev_r: d.ev_r,
            score: d.final_confidence_score,
            tier: d.conviction_tier,
            latency_ms: d.ai_latency_ms,
          },
        })
      );
  }, [events, recentDecisions]);

  const nodeFilteredEvents = useMemo(() => {
    if (!selectedNode) return [];
    return events
      .filter((e) => {
        if (selectedNode === "SOURCE_HL")
          return e.venue === "HYPERLIQUID" && e.stage === "GATE1_SCAN";
        if (selectedNode === "SOURCE_PM")
          return e.venue === "POLYMARKET" && e.stage === "GATE1_SCAN";
        return stageMatchesNode(e.stage, selectedNode);
      })
      .slice(-6)
      .reverse();
  }, [events, selectedNode]);

  const getFlashClass = (node: NodeId) => {
    const f = nodeFlash[node];
    if (!f) return "";
    return f.kind === "PASS" ? "bolt-node-flash-pass" : "bolt-node-flash-drop";
  };

  const handleSelectNode = (node: NodeId) => {
    setSelectedNode((prev) => (prev === node ? null : node));
  };

  return (
    <section className="bg-[#111419] border border-[#222832] rounded-[3px]">
      {/* Section Header */}
      <div className="px-4 py-2.5 bg-[#161B22] border-b border-[#222832] flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-3">
          <h2 className="text-[11px] font-semibold uppercase tracking-wider text-[#E6EDF3]">
            LIVE DECISION PIPELINE SCHEMATIC
          </h2>
          <div className="hidden sm:flex items-center gap-3 font-mono text-[10px] text-[#848D97]">
            <span className="flex items-center gap-1">
              <span className="inline-block w-3 h-0.5 bg-[#10B981]" />
              PASS / EXEC BEAM
            </span>
            <span className="flex items-center gap-1">
              <span className="inline-block w-3 h-0.5 bg-[#EF4444]" />
              DROP / VETO SINK
            </span>
          </div>
        </div>
        <div className="flex items-center gap-2 flex-wrap">
          <span
            className={`px-2 py-0.5 border rounded-[2px] font-mono text-[10px] uppercase tracking-wider tabular-nums ${
              nextScanCountdown.scanning
                ? "border-[#D97706]/60 bg-[#D97706]/10 text-[#D97706]"
                : "border-[#222832] bg-[#0A0C0F] text-[#848D97]"
            }`}
          >
            {nextScanCountdown.label}
          </span>
          <span className="font-mono text-[10px] text-[#848D97] tabular-nums">
            EVENTS: {events.length}
          </span>
          <button
            type="button"
            onClick={handleReplay}
            disabled={replayTrace.length === 0 || isReplaying}
            className="px-2.5 py-1 border border-[#30363D] hover:border-[#10B981] disabled:border-[#222832] disabled:text-[#484F58] bg-[#0A0C0F] text-[#E6EDF3] font-mono text-[10px] uppercase tracking-wider rounded-[2px] cursor-pointer disabled:cursor-not-allowed transition-colors"
          >
            {isReplaying ? "REPLAYING..." : "REPLAY LAST CYCLE"}
          </button>
        </div>
      </div>

      {/* DESKTOP HORIZONTAL CIRCUIT SVG (>= md) */}
      <div className="hidden md:block p-3 overflow-x-auto">
        <svg
          viewBox="0 0 1160 256"
          className="w-full h-auto min-w-[900px] select-none"
          role="img"
          aria-label="BOLT live decision pipeline schematic"
        >
          {/* Strict interior clip paths so node text can never overflow card borders */}
          <defs>
            <clipPath id="clip-node-hl">
              <rect x="20" y="34" width="128" height="56" />
            </clipPath>
            <clipPath id="clip-node-pm">
              <rect x="20" y="114" width="128" height="56" />
            </clipPath>
            <clipPath id="clip-node-g1">
              <rect x="220" y="66" width="142" height="72" />
            </clipPath>
            <clipPath id="clip-node-shield">
              <rect x="412" y="66" width="136" height="72" />
            </clipPath>
            <clipPath id="clip-node-g2">
              <rect x="598" y="66" width="144" height="72" />
            </clipPath>
            <clipPath id="clip-node-g3">
              <rect x="792" y="66" width="148" height="72" />
            </clipPath>
            <clipPath id="clip-node-exec">
              <rect x="990" y="66" width="150" height="72" />
            </clipPath>
          </defs>

          {/* Base Steel Conduits */}
          <g fill="none" stroke="#30363D" strokeWidth="1.25">
            <path d={DESKTOP_CONDUITS.HL_TO_G1} />
            <path d={DESKTOP_CONDUITS.PM_TO_G1} />
            <path d={DESKTOP_CONDUITS.G1_TO_SHIELD} />
            <path d={DESKTOP_CONDUITS.SHIELD_TO_G2} />
            <path d={DESKTOP_CONDUITS.G2_TO_G3} />
            <path d={DESKTOP_CONDUITS.G3_TO_EXEC} />
          </g>

          {/* Rejection Sink Spurs & Rail */}
          <g fill="none" stroke="#222832" strokeWidth="1" strokeDasharray="3 3">
            <path d={DESKTOP_CONDUITS.G1_DROP} />
            <path d={DESKTOP_CONDUITS.SHIELD_DROP} />
            <path d={DESKTOP_CONDUITS.G2_DROP} />
            <path d={DESKTOP_CONDUITS.G3_DROP} />
          </g>
          <line
            x1="212"
            y1="208"
            x2="948"
            y2="208"
            stroke="#30363D"
            strokeWidth="1"
          />

          {/* Animated Laser Beams (60fps GPU-accelerated stroke-dashoffset) */}
          <g fill="none">
            {activeBeams.map((beam) => {
              const d = DESKTOP_CONDUITS[beam.pathKey];
              if (!d) return null;
              return (
                <path
                  key={beam.id}
                  d={d}
                  pathLength={100}
                  className={
                    beam.kind === "PASS" ? "bolt-laser-pass" : "bolt-laser-drop"
                  }
                />
              );
            })}
          </g>

          {/* Direction Arrowheads on Main Bus */}
          <g fill="#484F58">
            <polygon points="212,98 205,94 205,102" />
            <polygon points="212,106 205,102 205,110" />
            <polygon points="404,102 397,98 397,106" />
            <polygon points="590,102 583,98 583,106" />
            <polygon points="784,102 777,98 777,106" />
            <polygon points="982,102 975,98 975,106" />
          </g>

          {/* NODE 0A: HYPERLIQUID */}
          <g
            className="cursor-pointer"
            onClick={() => handleSelectNode("SOURCE_HL")}
          >
            <title>HYPERLIQUID PERPS FEED // {hlEvalCount} SCANNED</title>
            <rect
              key={`hl-${nodeFlash.SOURCE_HL?.seq ?? 0}`}
              x="12"
              y="32"
              width="144"
              height="60"
              rx="3"
              fill={selectedNode === "SOURCE_HL" ? "#161B22" : "#0A0C0F"}
              stroke={selectedNode === "SOURCE_HL" ? "#10B981" : "#222832"}
              strokeWidth="1"
              className={getFlashClass("SOURCE_HL")}
            />
            <g clipPath="url(#clip-node-hl)">
              <text
                x="22"
                y="50"
                fill="#848D97"
                fontSize="8.5"
                fontFamily="IBM Plex Sans, sans-serif"
                fontWeight="600"
                letterSpacing="0.06em"
              >
                FEED // PERPS
              </text>
              <text
                x="22"
                y="67"
                fill="#E6EDF3"
                fontSize="11"
                fontFamily="JetBrains Mono, monospace"
                fontWeight="600"
              >
                HYPERLIQUID
              </text>
              <text
                x="22"
                y="82"
                fill="#10B981"
                fontSize="9.5"
                fontFamily="JetBrains Mono, monospace"
              >
                {hlEvalCount} SCANNED
              </text>
            </g>
          </g>

          {/* NODE 0B: POLYMARKET */}
          <g
            className="cursor-pointer"
            onClick={() => handleSelectNode("SOURCE_PM")}
          >
            <title>POLYMARKET CLOB FEED // {pmEvalCount} MARKETS</title>
            <rect
              key={`pm-${nodeFlash.SOURCE_PM?.seq ?? 0}`}
              x="12"
              y="112"
              width="144"
              height="60"
              rx="3"
              fill={selectedNode === "SOURCE_PM" ? "#161B22" : "#0A0C0F"}
              stroke={selectedNode === "SOURCE_PM" ? "#10B981" : "#222832"}
              strokeWidth="1"
              className={getFlashClass("SOURCE_PM")}
            />
            <g clipPath="url(#clip-node-pm)">
              <text
                x="22"
                y="130"
                fill="#848D97"
                fontSize="8.5"
                fontFamily="IBM Plex Sans, sans-serif"
                fontWeight="600"
                letterSpacing="0.06em"
              >
                FEED // CLOB
              </text>
              <text
                x="22"
                y="147"
                fill="#E6EDF3"
                fontSize="11"
                fontFamily="JetBrains Mono, monospace"
                fontWeight="600"
              >
                POLYMARKET
              </text>
              <text
                x="22"
                y="162"
                fill="#10B981"
                fontSize="9.5"
                fontFamily="JetBrains Mono, monospace"
              >
                {pmEvalCount} MARKETS
              </text>
            </g>
          </g>

          {/* NODE 1: GATE 1 QUANT */}
          <g
            className="cursor-pointer"
            onClick={() => handleSelectNode("GATE1")}
          >
            <title>STAGE 01 // QUANT GATE 1 (ENG A/B) | ADX25 + DONCH20 + HTF | PASS 24H: {gate1PassCount}</title>
            <rect
              key={`g1-${nodeFlash.GATE1?.seq ?? 0}`}
              x="212"
              y="64"
              width="158"
              height="76"
              rx="3"
              fill={selectedNode === "GATE1" ? "#161B22" : "#0A0C0F"}
              stroke={selectedNode === "GATE1" ? "#10B981" : "#222832"}
              strokeWidth="1"
              className={getFlashClass("GATE1")}
            />
            <g clipPath="url(#clip-node-g1)">
              <text
                x="222"
                y="82"
                fill="#848D97"
                fontSize="8.5"
                fontFamily="IBM Plex Sans, sans-serif"
                fontWeight="600"
                letterSpacing="0.06em"
              >
                STAGE 01 // QUANT
              </text>
              <text
                x="222"
                y="100"
                fill="#E6EDF3"
                fontSize="10.5"
                fontFamily="JetBrains Mono, monospace"
                fontWeight="600"
              >
                GATE 1 (ENG A/B)
              </text>
              <text
                x="222"
                y="116"
                fill="#848D97"
                fontSize="8.5"
                fontFamily="JetBrains Mono, monospace"
              >
                ADX25 + DONCH20 + HTF
              </text>
              <text
                x="222"
                y="131"
                fill="#10B981"
                fontSize="9.5"
                fontFamily="JetBrains Mono, monospace"
              >
                PASS 24H: {gate1PassCount}
              </text>
            </g>
          </g>

          {/* NODE 2: PRE-GATE-2 SHIELD */}
          <g
            className="cursor-pointer"
            onClick={() => handleSelectNode("SHIELD")}
          >
            <title>STAGE 02 // &lt;1ms GUARD | HAZARD SHIELD | BLACKLIST / COOLDOWN / SLOTS | BLOCKED: {shieldDropCount}</title>
            <rect
              key={`sh-${nodeFlash.SHIELD?.seq ?? 0}`}
              x="404"
              y="64"
              width="152"
              height="76"
              rx="3"
              fill={selectedNode === "SHIELD" ? "#161B22" : "#0A0C0F"}
              stroke={selectedNode === "SHIELD" ? "#D97706" : "#222832"}
              strokeWidth="1"
              className={getFlashClass("SHIELD")}
            />
            <g clipPath="url(#clip-node-shield)">
              <text
                x="414"
                y="82"
                fill="#D97706"
                fontSize="8.5"
                fontFamily="IBM Plex Sans, sans-serif"
                fontWeight="600"
                letterSpacing="0.06em"
              >
                STAGE 02 // &lt;1ms GUARD
              </text>
              <text
                x="414"
                y="100"
                fill="#E6EDF3"
                fontSize="10.5"
                fontFamily="JetBrains Mono, monospace"
                fontWeight="600"
              >
                HAZARD SHIELD
              </text>
              <text
                x="414"
                y="116"
                fill="#848D97"
                fontSize="8.5"
                fontFamily="JetBrains Mono, monospace"
              >
                BLACKLIST / CD / SLOTS
              </text>
              <text
                x="414"
                y="131"
                fill="#D97706"
                fontSize="9.5"
                fontFamily="JetBrains Mono, monospace"
              >
                BLOCKED: {shieldDropCount}
              </text>
            </g>
          </g>

          {/* NODE 3: GATE 2 AI */}
          <g
            className="cursor-pointer"
            onClick={() => handleSelectNode("GATE2")}
          >
            <title>STAGE 03 // &lt;1ms CACHE | RADAR &amp; QUANT | {funnel24h.gate2_approved} PASS / {funnel24h.gate2_vetoed} VETO</title>
            <rect
              key={`g2-${nodeFlash.GATE2?.seq ?? 0}`}
              x="590"
              y="64"
              width="160"
              height="76"
              rx="3"
              fill={selectedNode === "GATE2" ? "#161B22" : "#0A0C0F"}
              stroke={selectedNode === "GATE2" ? "#10B981" : "#222832"}
              strokeWidth="1"
              className={getFlashClass("GATE2")}
            />
            <g clipPath="url(#clip-node-g2)">
              <text
                x="600"
                y="82"
                fill="#848D97"
                fontSize="8.5"
                fontFamily="IBM Plex Sans, sans-serif"
                fontWeight="600"
                letterSpacing="0.06em"
              >
                STAGE 03 // &lt;1ms CACHE
              </text>
              <text
                x="600"
                y="100"
                fill="#E6EDF3"
                fontSize="10.5"
                fontFamily="JetBrains Mono, monospace"
                fontWeight="600"
              >
                RADAR &amp; QUANT
              </text>
              <text
                x="600"
                y="116"
                fill="#848D97"
                fontSize="8.5"
                fontFamily="JetBrains Mono, monospace"
              >
                ASYNC RADAR + SCORE
              </text>
              <text
                x="600"
                y="131"
                fill="#E6EDF3"
                fontSize="9.5"
                fontFamily="JetBrains Mono, monospace"
              >
                <tspan fill="#10B981">{funnel24h.gate2_approved}P</tspan>
                <tspan fill="#484F58"> / </tspan>
                <tspan fill="#EF4444">{funnel24h.gate2_vetoed}V</tspan>
                <tspan fill="#848D97"> ({gate2Total})</tspan>
              </text>
            </g>
          </g>

          {/* NODE 4: GATE 3 RISK */}
          <g
            className="cursor-pointer"
            onClick={() => handleSelectNode("GATE3")}
          >
            <title>
              STAGE 04 // HOUSE-MONEY | GATE 3 &amp; BETA CAP | {gate3Stats.topCodesLabel} | {gate3Stats.passCount}P / {gate3Stats.dropCount}D
            </title>
            <rect
              key={`g3-${nodeFlash.GATE3?.seq ?? 0}`}
              x="784"
              y="64"
              width="164"
              height="76"
              rx="3"
              fill={selectedNode === "GATE3" ? "#161B22" : "#0A0C0F"}
              stroke={selectedNode === "GATE3" ? "#10B981" : "#222832"}
              strokeWidth="1"
              className={getFlashClass("GATE3")}
            />
            <g clipPath="url(#clip-node-g3)">
              <text
                x="794"
                y="82"
                fill="#848D97"
                fontSize="8.5"
                fontFamily="IBM Plex Sans, sans-serif"
                fontWeight="600"
                letterSpacing="0.06em"
              >
                STAGE 04 // HOUSE-MONEY
              </text>
              <text
                x="794"
                y="100"
                fill="#E6EDF3"
                fontSize="10.5"
                fontFamily="JetBrains Mono, monospace"
                fontWeight="600"
              >
                GATE 3 &amp; BETA CAP
              </text>
              <text
                x="794"
                y="116"
                fill={gate3Stats.dropCount > 0 ? "#D97706" : "#848D97"}
                fontSize="8.5"
                fontFamily="JetBrains Mono, monospace"
              >
                {gate3Stats.topCodesLabel.length > 22
                  ? `${gate3Stats.topCodesLabel.slice(0, 21)}...`
                  : gate3Stats.topCodesLabel}
              </text>
              <text
                x="794"
                y="131"
                fill="#E6EDF3"
                fontSize="9.5"
                fontFamily="JetBrains Mono, monospace"
              >
                <tspan fill="#10B981">{gate3Stats.passCount}P</tspan>
                <tspan fill="#484F58"> / </tspan>
                <tspan fill="#EF4444">{gate3Stats.dropCount}D</tspan>
                <tspan fill="#848D97"> ({gate3Stats.passCount + gate3Stats.dropCount})</tspan>
              </text>
            </g>
          </g>

          {/* NODE 5: EXECUTION LEDGER */}
          <g
            className="cursor-pointer"
            onClick={() => handleSelectNode("EXECUTION")}
          >
            <title>
              STAGE 05 // MAKER-FIRST EXEC | OPENED: {funnel24h.trades_opened}
              {latestExecLatencyMs !== null ? ` (${latestExecLatencyMs}ms)` : ""}
            </title>
            <rect
              key={`ex-${nodeFlash.EXECUTION?.seq ?? 0}`}
              x="982"
              y="64"
              width="166"
              height="76"
              rx="3"
              fill={selectedNode === "EXECUTION" ? "#161B22" : "#0A0C0F"}
              stroke={selectedNode === "EXECUTION" ? "#10B981" : "#222832"}
              strokeWidth="1"
              className={getFlashClass("EXECUTION")}
            />
            <g clipPath="url(#clip-node-exec)">
              <text
                x="992"
                y="82"
                fill="#10B981"
                fontSize="8.5"
                fontFamily="IBM Plex Sans, sans-serif"
                fontWeight="600"
                letterSpacing="0.06em"
              >
                STAGE 05 // MAKER-FIRST
              </text>
              <text
                x="992"
                y="100"
                fill="#E6EDF3"
                fontSize="10.5"
                fontFamily="JetBrains Mono, monospace"
                fontWeight="600"
              >
                MAKER-FIRST EXEC
              </text>
              <text
                x="992"
                y="116"
                fill="#848D97"
                fontSize="8.5"
                fontFamily="JetBrains Mono, monospace"
              >
                Alo / RUNNER + WAL
              </text>
              <text
                x="992"
                y="131"
                fill="#10B981"
                fontSize="9.5"
                fontFamily="JetBrains Mono, monospace"
              >
                OPENED: {funnel24h.trades_opened}
                {latestExecLatencyMs !== null ? ` (${latestExecLatencyMs}ms)` : ""}
              </text>
            </g>
          </g>

          {/* Rejection Sink Rail Label */}
          <text
            x="212"
            y="226"
            fill="#EF4444"
            fontSize="9"
            fontFamily="IBM Plex Sans, sans-serif"
            fontWeight="600"
            letterSpacing="0.08em"
          >
            REJECTION SINK RAIL // DROPPED & VETOED CANDIDATES
          </text>
          <text
            x="948"
            y="226"
            textAnchor="end"
            fill="#484F58"
            fontSize="9"
            fontFamily="JetBrains Mono, monospace"
          >
            CLICK NODE OR PILL TO INSPECT
          </text>
        </svg>
      </div>

      {/* MOBILE VERTICAL CONDUIT PIPELINE (< md) */}
      <div className="md:hidden p-3 space-y-1.5">
        {[
          {
            id: "SOURCE_HL" as NodeId,
            kicker: "FEED // HL + PM",
            title: "MARKET SCANNERS",
            sub: "TOP 30 LIQUID + OI/FUNDING",
            stat: `HL ${hlEvalCount} | PM ${pmEvalCount}`,
            accent: "text-[#10B981]",
          },
          {
            id: "GATE1" as NodeId,
            kicker: "STAGE 01 // QUANT",
            title: "GATE 1 (ENG A/B)",
            sub: "ADX25 + DONCH20 + 1H/4H HTF",
            stat: `PASS 24H: ${gate1PassCount}`,
            accent: "text-[#10B981]",
          },
          {
            id: "SHIELD" as NodeId,
            kicker: "STAGE 02 // <1ms GUARD",
            title: "HAZARD SHIELD",
            sub: "BLACKLIST / CD / SLOTS",
            stat: `BLOCKED: ${shieldDropCount}`,
            accent: "text-[#D97706]",
          },
          {
            id: "GATE2" as NodeId,
            kicker: "STAGE 03 // <1ms CACHE",
            title: "RADAR & QUANT",
            sub: "ASYNC RADAR + SCORE",
            stat: `${funnel24h.gate2_approved}P / ${funnel24h.gate2_vetoed}V`,
            accent: "text-[#E6EDF3]",
          },
          {
            id: "GATE3" as NodeId,
            kicker: "STAGE 04 // HOUSE-MONEY",
            title: "GATE 3 & BETA CAP",
            sub: gate3Stats.topCodesLabel,
            stat: `${gate3Stats.passCount}P / ${gate3Stats.dropCount}D`,
            accent: gate3Stats.dropCount > 0 ? "text-[#D97706]" : "text-[#E6EDF3]",
          },
          {
            id: "EXECUTION" as NodeId,
            kicker: "STAGE 05 // MAKER-FIRST",
            title: "MAKER-FIRST EXEC",
            sub: "Alo / RUNNER + WAL",
            stat: `OPENED: ${funnel24h.trades_opened}`,
            accent: "text-[#10B981]",
          },
        ].map((node, idx) => {
          const isFlashing = nodeFlash[node.id];
          const borderColor =
            selectedNode === node.id
              ? "border-[#10B981]"
              : isFlashing?.kind === "DROP"
              ? "border-[#EF4444]"
              : isFlashing?.kind === "PASS"
              ? "border-[#10B981]"
              : "border-[#222832]";
          return (
            <React.Fragment key={node.id}>
              {idx > 0 && (
                <div className="flex justify-center">
                  <div
                    className={`w-px h-3 ${
                      activeBeams.some(
                        (b) => b.targetNode === node.id && b.kind === "PASS"
                      )
                        ? "bg-[#10B981]"
                        : "bg-[#30363D]"
                    }`}
                  />
                </div>
              )}
              <button
                type="button"
                onClick={() => handleSelectNode(node.id)}
                title={`${node.title} — ${node.sub} (${node.stat})`}
                className={`w-full min-w-0 overflow-hidden text-left px-3 py-2 bg-[#0A0C0F] border ${borderColor} rounded-[3px] flex flex-wrap items-center justify-between gap-2 transition-colors`}
              >
                <div className="min-w-0 flex-1">
                  <div className="text-[9px] font-semibold uppercase tracking-wider text-[#848D97] truncate">
                    {node.kicker}
                  </div>
                  <div className="font-mono text-xs font-semibold text-[#E6EDF3] truncate">
                    {node.title}
                  </div>
                  <div
                    title={node.sub}
                    className="font-mono text-[10px] text-[#848D97] truncate"
                  >
                    {node.sub}
                  </div>
                </div>
                <div
                  title={node.stat}
                  className={`font-mono text-[11px] tabular-nums shrink-0 max-w-full truncate ${node.accent}`}
                >
                  {node.stat}
                </div>
              </button>
            </React.Fragment>
          );
        })}
      </div>

      {/* Live Rejection Sink Ticker Pills */}
      <div className="px-4 py-2.5 border-t border-[#222832] bg-[#0A0C0F]/70 flex flex-wrap items-center gap-2">
        <span className="text-[10px] font-semibold uppercase tracking-wider text-[#EF4444] shrink-0">
          SINK:
        </span>
        {rejectionPills.length === 0 ? (
          <span className="font-mono text-[11px] text-[#484F58]">
            No drops or vetoes recorded yet in current telemetry buffer.
          </span>
        ) : (
          rejectionPills.map((ev) => {
            const isSelected = selectedEvent?.event_id === ev.event_id;
            const isShield = ev.stage === "SHIELD";
            return (
              <button
                key={ev.event_id}
                type="button"
                onClick={() =>
                  setSelectedEvent(isSelected ? null : ev)
                }
                className={`px-2 py-0.5 rounded-[2px] border font-mono text-[10px] truncate max-w-[300px] cursor-pointer transition-colors ${
                  isSelected
                    ? "border-[#EF4444] bg-[#EF4444]/20 text-[#E6EDF3]"
                    : isShield
                    ? "border-[#D97706]/40 bg-[#D97706]/10 text-[#D97706] hover:border-[#D97706]"
                    : "border-[#EF4444]/40 bg-[#EF4444]/10 text-[#EF4444] hover:border-[#EF4444]"
                }`}
              >
                {shortSymbol(ev.symbol, 12)}
                {ev.direction !== "NONE" ? ` ${ev.direction}` : ""} // {ev.outcome}:{" "}
                {ev.reason || ev.stage}
              </button>
            );
          })
        )}
      </div>

      {/* Inline Decision Inspector Drawer (opens on clicking node or pill/replay) */}
      {(selectedEvent || selectedNode) && (
        <div className="px-4 py-3 border-t border-[#222832] bg-[#161B22] space-y-2.5">
          <div className="flex items-center justify-between gap-2">
            <span className="text-[10px] font-semibold uppercase tracking-wider text-[#848D97]">
              DECISION INSPECTOR{" "}
              {selectedNode ? `// NODE: ${selectedNode}` : ""}
            </span>
            <button
              type="button"
              onClick={() => {
                setSelectedEvent(null);
                setSelectedNode(null);
              }}
              className="font-mono text-[10px] text-[#848D97] hover:text-[#E6EDF3] uppercase cursor-pointer"
            >
              CLOSE [X]
            </button>
          </div>

          {selectedEvent && (
            <div className="p-3 bg-[#0A0C0F] border border-[#222832] rounded-[3px] space-y-2 min-w-0 overflow-hidden">
              <div className="flex flex-wrap items-center justify-between gap-2 min-w-0">
                <div className="flex flex-wrap items-center gap-2 font-mono text-xs min-w-0">
                  <span
                    className={`px-1.5 py-0.5 text-[10px] rounded-[2px] border shrink-0 ${
                      selectedEvent.outcome === "PASS" ||
                      selectedEvent.outcome === "EXECUTE" ||
                      selectedEvent.outcome === "CLOSE"
                        ? "border-[#10B981]/60 bg-[#10B981]/15 text-[#10B981]"
                        : selectedEvent.stage === "SHIELD"
                        ? "border-[#D97706]/60 bg-[#D97706]/15 text-[#D97706]"
                        : "border-[#EF4444]/60 bg-[#EF4444]/15 text-[#EF4444]"
                    }`}
                  >
                    {selectedEvent.outcome}
                  </span>
                  <span className="font-semibold text-[#E6EDF3] truncate max-w-[160px]">
                    {selectedEvent.symbol}
                  </span>
                  {selectedEvent.direction !== "NONE" && (
                    <span className="text-[#848D97] shrink-0">
                      {selectedEvent.direction}
                    </span>
                  )}
                  <span className="text-[#484F58]">|</span>
                  <span className="text-[#848D97] truncate">
                    {selectedEvent.stage} / {shortStrategy(selectedEvent.strategy)}
                  </span>
                </div>
                <span className="font-mono text-[10px] text-[#848D97] tabular-nums shrink-0">
                  {formatShortTime(selectedEvent.ts_utc)}
                </span>
              </div>
              <p className="font-mono text-[11px] text-[#E6EDF3] break-words">
                {selectedEvent.reason || "No detail reason attached."}
              </p>
              {Object.keys(selectedEvent.metrics).length > 0 && (
                <div className="flex flex-wrap gap-2 pt-1">
                  {Object.entries(selectedEvent.metrics)
                    .filter(([, v]) => v !== null && v !== undefined && typeof v !== "object")
                    .map(([k, v]) => (
                      <span
                        key={k}
                        title={`${k}: ${String(v)}`}
                        className="px-2 py-0.5 bg-[#161B22] border border-[#222832] rounded-[2px] font-mono text-[10px] tabular-nums max-w-full truncate"
                      >
                        <span className="text-[#848D97]">{k}: </span>
                        <span className="text-[#E6EDF3]">{String(v)}</span>
                      </span>
                    ))}
                </div>
              )}
            </div>
          )}

          {selectedNode && (
            <div className="space-y-1">
              {nodeFilteredEvents.length === 0 ? (
                <div className="font-mono text-[11px] text-[#484F58]">
                  No telemetry events captured for {selectedNode} yet.
                </div>
              ) : (
                nodeFilteredEvents.map((ev) => (
                  <button
                    key={ev.event_id}
                    type="button"
                    onClick={() => setSelectedEvent(ev)}
                    className="w-full text-left px-2.5 py-1.5 bg-[#0A0C0F] hover:bg-[#111419] border border-[#222832] rounded-[2px] flex items-center justify-between gap-2 font-mono text-[11px] cursor-pointer"
                  >
                    <div className="flex items-center gap-2 min-w-0">
                      <span
                        className={
                          ev.outcome === "PASS" ||
                          ev.outcome === "EXECUTE" ||
                          ev.outcome === "CLOSE"
                            ? "text-[#10B981]"
                            : "text-[#EF4444]"
                        }
                      >
                        [{ev.outcome}]
                      </span>
                      <span className="text-[#E6EDF3] font-medium shrink-0">
                        {shortSymbol(ev.symbol, 14)}
                      </span>
                      <span className="text-[#848D97] truncate">
                        {ev.reason}
                      </span>
                    </div>
                    <span className="text-[#484F58] text-[10px] shrink-0 tabular-nums">
                      {formatShortTime(ev.ts_utc)}
                    </span>
                  </button>
                ))
              )}
            </div>
          )}
        </div>
      )}
    </section>
  );
};
