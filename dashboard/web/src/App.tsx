import React, { useCallback, useEffect, useRef, useState } from "react";
import {
  UnauthorizedError,
  clearStoredToken,
  fetchSnapshot,
  getStoredToken,
  openTelemetryStream,
  setStoredToken,
} from "./lib/api";
import type {
  BtcRegimeState,
  BtcRegimeStatus,
  SnapshotResponse,
  StreamConnectionState,
  TelemetryEventItem,
} from "./types/telemetry";
import { HeaderBar } from "./components/HeaderBar";
import { MarketTickerStrip } from "./components/MarketTickerStrip";
import { DecisionPipeline } from "./components/DecisionPipeline";
import { EquityAndStrategyPanel } from "./components/EquityAndStrategyPanel";
import { PnlLeaderboardPanel } from "./components/PnlLeaderboardPanel";
import { PositionsAndTransactionsPanel } from "./components/PositionsAndTransactionsPanel";
import { DecisionFeedPanel } from "./components/DecisionFeedPanel";
import { TokenGate } from "./components/TokenGate";
import { useLiveMarketPrices } from "./hooks/useLiveMarketPrices";

function formatCountdownHms(targetIso: string | null, nowMs: number): string | null {
  if (!targetIso) return null;
  const targetMs = Date.parse(targetIso);
  if (!Number.isFinite(targetMs)) return null;
  const remSec = Math.max(0, Math.floor((targetMs - nowMs) / 1000));
  const hrs = Math.floor(remSec / 3600);
  const mins = Math.floor((remSec % 3600) / 60);
  const secs = remSec % 60;
  return `${String(hrs).padStart(2, "0")}:${String(mins).padStart(2, "0")}:${String(secs).padStart(2, "0")}`;
}

export const App: React.FC = () => {
  const [token, setToken] = useState<string>(() => getStoredToken());
  const [authRequired, setAuthRequired] = useState<boolean>(false);
  const [authError, setAuthError] = useState<string | null>(null);
  const [unlocking, setUnlocking] = useState<boolean>(false);

  const [snapshot, setSnapshot] = useState<SnapshotResponse | null>(null);
  const [events, setEvents] = useState<TelemetryEventItem[]>([]);
  const [latestLiveEvent, setLatestLiveEvent] =
    useState<TelemetryEventItem | null>(null);
  const [btcRegimeOverride, setBtcRegimeOverride] =
    useState<BtcRegimeStatus | null>(null);
  const [cbNowMs, setCbNowMs] = useState<number>(() => Date.now());
  const [streamState, setStreamState] =
    useState<StreamConnectionState>("OFFLINE");
  const [loadError, setLoadError] = useState<string | null>(null);

  const eventSourceRef = useRef<EventSource | null>(null);
  const reconnectTimerRef = useRef<number | null>(null);

  const loadSnapshot = useCallback(async (activeToken: string) => {
    try {
      const data = await fetchSnapshot(activeToken);
      setSnapshot(data);
      setEvents((prev) => {
        // Merge snapshot recent_events with any live SSE events received in-flight
        const byId = new Map<string, TelemetryEventItem>();
        for (const ev of data.recent_events) {
          byId.set(ev.event_id, ev);
        }
        for (const ev of prev) {
          if (!byId.has(ev.event_id)) {
            byId.set(ev.event_id, ev);
          }
        }
        return Array.from(byId.values()).slice(-120);
      });
      setAuthRequired(false);
      setAuthError(null);
      setLoadError(null);
      return true;
    } catch (err) {
      if (err instanceof UnauthorizedError) {
        setAuthRequired(true);
        setAuthError(
          activeToken
            ? "Invalid access token. Verify DASHBOARD_ACCESS_TOKEN and retry."
            : null
        );
        setStreamState("OFFLINE");
        return false;
      }
      setLoadError(
        err instanceof Error ? err.message : "Failed to load telemetry snapshot"
      );
      return false;
    }
  }, []);

  // Initial snapshot load & SSE lifecycle
  useEffect(() => {
    let cancelled = false;

    const closeStream = () => {
      if (reconnectTimerRef.current !== null) {
        window.clearTimeout(reconnectTimerRef.current);
        reconnectTimerRef.current = null;
      }
      if (eventSourceRef.current) {
        eventSourceRef.current.close();
        eventSourceRef.current = null;
      }
    };

    const connectStream = (activeToken: string) => {
      if (cancelled) return;
      closeStream();
      setStreamState("RECONNECTING");

      const es = openTelemetryStream(activeToken, {
        onOpen: () => {
          if (!cancelled) {
            setStreamState("CONNECTED");
          }
        },
        onEvent: (ev) => {
          if (cancelled) return;
          setEvents((prev) => {
            if (prev.some((p) => p.event_id === ev.event_id)) return prev;
            return [...prev.slice(-119), ev];
          });
          setLatestLiveEvent(ev);
          if (ev.stage === "REGIME_STATUS" && ev.metrics) {
            const rawState = String(ev.metrics.state || "NEUTRAL").toUpperCase();
            const validState: BtcRegimeState =
              rawState === "SEVERE_BEAR" || rawState === "SEVERE_BULL"
                ? rawState
                : "NEUTRAL";
            const chg6 =
              typeof ev.metrics.btc_6h_chg_pct === "number"
                ? ev.metrics.btc_6h_chg_pct
                : null;
            const chg24 =
              typeof ev.metrics.btc_24h_chg_pct === "number"
                ? ev.metrics.btc_24h_chg_pct
                : null;
            setBtcRegimeOverride({
              state: validState,
              btc_6h_chg_pct: chg6,
              btc_24h_chg_pct: chg24,
            });
          }
        },
        onPulse: () => {
          if (!cancelled) {
            void loadSnapshot(activeToken);
          }
        },
        onError: () => {
          if (cancelled) return;
          setStreamState("RECONNECTING");
          closeStream();
          reconnectTimerRef.current = window.setTimeout(() => {
            if (!cancelled) {
              void loadSnapshot(activeToken).then((ok) => {
                if (ok && !cancelled) {
                  connectStream(activeToken);
                }
              });
            }
          }, 4000);
        },
      });
      eventSourceRef.current = es;
    };

    void loadSnapshot(token).then((ok) => {
      if (ok && !cancelled) {
        connectStream(token);
      }
    });

    // Periodic safety refresh (60s) so heartbeat age stays fresh even if DB is idle
    const intervalId = window.setInterval(() => {
      if (!cancelled) {
        void loadSnapshot(token);
      }
    }, 60000);

    return () => {
      cancelled = true;
      window.clearInterval(intervalId);
      closeStream();
    };
  }, [token, loadSnapshot]);

  const handleUnlock = async (enteredToken: string) => {
    setUnlocking(true);
    setAuthError(null);
    const ok = await loadSnapshot(enteredToken);
    setUnlocking(false);
    if (ok) {
      setStoredToken(enteredToken);
      setToken(enteredToken);
    }
  };

  const handleLock = useCallback(() => {
    clearStoredToken();
    if (eventSourceRef.current) {
      eventSourceRef.current.close();
      eventSourceRef.current = null;
    }
    setToken("");
    setSnapshot(null);
    setEvents([]);
    setAuthRequired(true);
    setAuthError(null);
    setStreamState("OFFLINE");
  }, []);

  const {
    prices: livePrices,
    feedStatus: wsFeedStatus,
    watchlist,
    openSymbols,
  } = useLiveMarketPrices({
    token,
    enabled: !authRequired && Boolean(snapshot),
    onUnauthorized: handleLock,
  });

  const cbActive = Boolean(
    snapshot?.summary.circuit_breaker?.active ??
      snapshot?.summary.circuit_breaker_active
  );
  const cbReason =
    snapshot?.summary.circuit_breaker?.reason ??
    snapshot?.summary.circuit_breaker_reason ??
    "CIRCUIT_BREAKER_ACTIVE";
  const cbResumeAt =
    snapshot?.summary.circuit_breaker?.resume_at_utc ??
    snapshot?.summary.circuit_breaker_until_utc ??
    null;

  useEffect(() => {
    if (!cbActive || !cbResumeAt) return;
    setCbNowMs(Date.now());
    const id = window.setInterval(() => {
      setCbNowMs(Date.now());
    }, 1000);
    return () => {
      window.clearInterval(id);
    };
  }, [cbActive, cbResumeAt]);

  if (authRequired) {
    return (
      <TokenGate
        errorMessage={authError}
        submitting={unlocking}
        onUnlock={handleUnlock}
      />
    );
  }

  if (!snapshot) {
    return (
      <div className="min-h-screen bg-[#0A0C0F] text-[#E6EDF3] flex items-center justify-center p-4">
        <div className="w-full max-w-md bg-[#111419] border border-[#222832] rounded-[3px] p-5 space-y-2 font-mono text-xs">
          <div className="text-[#10B981] font-semibold tracking-wider">
            BOLT // v2.1.3 TELEMETRY
          </div>
          {loadError ? (
            <div className="text-[#EF4444]">
              CONNECTION ERROR: {loadError}
            </div>
          ) : (
            <div className="text-[#848D97]">
              SYNCHRONIZING READ-ONLY TELEMETRY SNAPSHOT...
            </div>
          )}
        </div>
      </div>
    );
  }

  const cbCountdown = cbActive ? formatCountdownHms(cbResumeAt, cbNowMs) : null;

  return (
    <div className="min-h-screen bg-[#0A0C0F] text-[#E6EDF3] flex flex-col">
      <HeaderBar
        summary={snapshot.summary}
        btcRegimeOverride={btcRegimeOverride}
        openPositions={snapshot.open_positions}
        livePrices={livePrices}
        streamState={streamState}
        wsFeedStatus={wsFeedStatus}
        hasToken={Boolean(token)}
        onLock={handleLock}
        onRefresh={() => void loadSnapshot(token)}
      />

      <MarketTickerStrip
        prices={livePrices}
        watchlist={watchlist}
        openSymbols={openSymbols}
        openPositions={snapshot.open_positions}
        feedStatus={wsFeedStatus}
      />

      {cbActive && (
        <div className="border-b border-[#EF4444]/60 bg-[#EF4444]/10 px-3 sm:px-5 py-1.5">
          <div className="max-w-[1600px] mx-auto flex flex-wrap items-center justify-between gap-2 font-mono text-[11px] tabular-nums text-[#EF4444]">
            <div className="flex items-center gap-2 min-w-0">
              <span className="inline-block w-1.5 h-1.5 rounded-full bg-[#EF4444] shrink-0" />
              <span className="font-semibold uppercase tracking-wider shrink-0">
                CIRCUIT BREAKER ACTIVE
              </span>
              <span className="text-[#E6EDF3]/80 truncate">{cbReason}</span>
            </div>
            <div className="flex items-center gap-2 shrink-0 text-[10px] uppercase tracking-wider">
              {cbCountdown !== null && (
                <span className="px-1.5 py-0.5 border border-[#EF4444]/50 bg-[#0A0C0F] text-[#EF4444] rounded-[2px]">
                  RESUME IN {cbCountdown}
                </span>
              )}
              {cbResumeAt && (
                <span className="text-[#848D97]">UNTIL {cbResumeAt}</span>
              )}
            </div>
          </div>
        </div>
      )}

      <main className="flex-1 max-w-[1600px] w-full mx-auto px-3 sm:px-5 py-3.5 space-y-3.5">
        {!snapshot.db_connected && (
          <div className="px-3.5 py-2 bg-[#D97706]/10 border border-[#D97706]/40 rounded-[3px] font-mono text-[11px] text-[#D97706]">
            WAITING FOR ENGINE DATABASE: SQLite WAL file not detected yet at configured mount path.
          </div>
        )}

        {/* HERO: Real-Time Decision Pipeline Visualizer */}
        <DecisionPipeline
          events={events}
          funnel24h={snapshot.funnel_24h}
          recentDecisions={snapshot.recent_decisions}
          latestLiveEvent={latestLiveEvent}
        />

        {/* MIDDLE ANALYTICS ROW: 60% Equity Curve / 40% PnL Leaderboard */}
        <div className="grid grid-cols-1 lg:grid-cols-12 gap-3.5 items-start">
          <div className="lg:col-span-7">
            <EquityAndStrategyPanel
              equityCurve={snapshot.equity_curve}
              startingEquityUsd={snapshot.summary.starting_equity_usd}
              currentEquityUsd={snapshot.summary.equity_usd}
              strategyBreakdown={snapshot.strategy_breakdown}
            />
          </div>
          <div className="lg:col-span-5">
            <PnlLeaderboardPanel
              topWinners={snapshot.top_winners}
              topLosers={snapshot.top_losers}
              allSymbols={snapshot.all_symbols}
            />
          </div>
        </div>

        {/* BOTTOM EXECUTION & AUDIT ROW: 2-Column Desktop / Stacked Mobile */}
        <div className="grid grid-cols-1 lg:grid-cols-12 gap-3.5 items-start">
          <div className="lg:col-span-7">
            <PositionsAndTransactionsPanel
              openPositions={snapshot.open_positions}
              recentTransactions={snapshot.recent_transactions}
              livePrices={livePrices}
            />
          </div>
          <div className="lg:col-span-5">
            <DecisionFeedPanel
              recentDecisions={snapshot.recent_decisions}
              recentEvents={events}
            />
          </div>
        </div>
      </main>

      <footer className="border-t border-[#222832] bg-[#111419] px-3 sm:px-5 py-2">
        <div className="max-w-[1600px] mx-auto flex flex-wrap items-center justify-between gap-2 font-mono text-[10px] text-[#484F58] tabular-nums">
          <span>
            BOLT v2.1.3 // READ-ONLY TELEMETRY SIDECAR // SCHEMA v{snapshot.schema_version}
          </span>
          <span>SNAPSHOT UTC: {snapshot.generated_at_utc}</span>
        </div>
      </footer>
    </div>
  );
};

export default App;
