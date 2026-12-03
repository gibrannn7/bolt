import { useEffect, useRef, useState } from "react";
import { getApiBaseUrl } from "../lib/api";
import type {
  LivePriceEntry,
  MarketFeedStatus,
  MarketWsMessage,
} from "../types/telemetry";

const FLASH_DURATION_MS = 350;
const HEARTBEAT_INTERVAL_MS = 25000;
const RECONNECT_BASE_MS = 1000;
const RECONNECT_MAX_MS = 15000;

const DEFAULT_WATCHLIST = [
  "BTC",
  "ETH",
  "SOL",
  "HYPE",
  "NEAR",
  "kPEPE",
  "kBONK",
  "XRP",
  "SUI",
  "DOGE",
];

function buildMarketWsUrl(token: string): string {
  const base = getApiBaseUrl();
  let wsOrigin: string;
  if (base) {
    wsOrigin = base.replace(/^https:/i, "wss:").replace(/^http:/i, "ws:");
  } else {
    const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
    wsOrigin = `${proto}//${window.location.host}`;
  }
  const qs = token.trim() ? `?token=${encodeURIComponent(token.trim())}` : "";
  return `${wsOrigin}/api/v1/ws/market${qs}`;
}

export interface UseLiveMarketPricesOptions {
  token: string;
  enabled: boolean;
  onUnauthorized?: () => void;
}

export interface UseLiveMarketPricesResult {
  prices: Record<string, LivePriceEntry>;
  feedStatus: MarketFeedStatus;
  watchlist: string[];
  openSymbols: string[];
  lastTickTs: string | null;
}

export function useLiveMarketPrices({
  token,
  enabled,
  onUnauthorized,
}: UseLiveMarketPricesOptions): UseLiveMarketPricesResult {
  const [prices, setPrices] = useState<Record<string, LivePriceEntry>>({});
  const [feedStatus, setFeedStatus] = useState<MarketFeedStatus>("OFFLINE");
  const [watchlist, setWatchlist] = useState<string[]>(DEFAULT_WATCHLIST);
  const [openSymbols, setOpenSymbols] = useState<string[]>([]);
  const [lastTickTs, setLastTickTs] = useState<string | null>(null);

  const onUnauthorizedRef = useRef(onUnauthorized);
  onUnauthorizedRef.current = onUnauthorized;

  useEffect(() => {
    if (!enabled) {
      setFeedStatus("OFFLINE");
      return;
    }

    let cancelled = false;
    let attempt = 0;
    let ws: WebSocket | null = null;
    let reconnectTimer: number | null = null;
    let heartbeatTimer: number | null = null;
    const flashTimers = new Map<string, number>();

    const clearFlashTimers = () => {
      for (const timerId of flashTimers.values()) {
        window.clearTimeout(timerId);
      }
      flashTimers.clear();
    };

    const stopHeartbeat = () => {
      if (heartbeatTimer !== null) {
        window.clearInterval(heartbeatTimer);
        heartbeatTimer = null;
      }
    };

    const scheduleFlashClear = (sym: string, stampedMs: number) => {
      const existing = flashTimers.get(sym);
      if (existing !== undefined) {
        window.clearTimeout(existing);
      }
      const tid = window.setTimeout(() => {
        flashTimers.delete(sym);
        if (cancelled) return;
        setPrices((prev) => {
          const cur = prev[sym];
          if (!cur || cur.updatedAtMs !== stampedMs || cur.flash === null) {
            return prev;
          }
          return {
            ...prev,
            [sym]: {
              ...cur,
              flash: null,
            },
          };
        });
      }, FLASH_DURATION_MS);
      flashTimers.set(sym, tid);
    };

    const connect = () => {
      if (cancelled) return;
      setFeedStatus(attempt === 0 ? "CONNECTING" : "RECONNECTING");

      const url = buildMarketWsUrl(token);
      let socket: WebSocket;
      try {
        socket = new WebSocket(url);
      } catch {
        setFeedStatus("OFFLINE");
        return;
      }
      ws = socket;

      socket.onopen = () => {
        if (cancelled) {
          socket.close();
          return;
        }
        attempt = 0;
        stopHeartbeat();
        heartbeatTimer = window.setInterval(() => {
          if (socket.readyState === WebSocket.OPEN) {
            try {
              socket.send("ping");
            } catch {
              // Ignore heartbeat send failure; onclose will handle reconnect
            }
          }
        }, HEARTBEAT_INTERVAL_MS);
      };

      socket.onmessage = (evt: MessageEvent) => {
        if (cancelled) return;
        const raw = typeof evt.data === "string" ? evt.data : "";
        if (!raw || raw === "pong") return;

        let msg: MarketWsMessage;
        try {
          msg = JSON.parse(raw) as MarketWsMessage;
        } catch {
          return;
        }

        if (msg.type === "feed_status") {
          setFeedStatus(msg.feed_status);
          return;
        }

        if (msg.type === "market_snapshot") {
          setFeedStatus(msg.feed_status);
          if (Array.isArray(msg.watchlist) && msg.watchlist.length > 0) {
            setWatchlist(msg.watchlist);
          }
          if (Array.isArray(msg.open_symbols)) {
            setOpenSymbols(msg.open_symbols);
          }
          setLastTickTs(msg.ts_utc);
          const nowMs = Date.now();
          setPrices((prev) => {
            const next: Record<string, LivePriceEntry> = { ...prev };
            for (const [sym, wire] of Object.entries(msg.prices || {})) {
              if (!wire || !Number.isFinite(wire.mid)) continue;
              next[sym] = {
                mid: wire.mid,
                prev: wire.prev,
                session_pct: wire.session_pct,
                flash: null,
                updatedAtMs: nowMs,
              };
            }
            return next;
          });
          return;
        }

        if (msg.type === "market_tick") {
          setFeedStatus(msg.feed_status);
          setLastTickTs(msg.ts_utc);
          const nowMs = Date.now();
          const flashedSymbols: string[] = [];

          setPrices((prev) => {
            const next: Record<string, LivePriceEntry> = { ...prev };
            for (const [sym, wire] of Object.entries(msg.prices || {})) {
              if (!wire || !Number.isFinite(wire.mid)) continue;
              const prevMid = prev[sym]?.mid ?? wire.prev;
              let flash: "up" | "down" | null = null;
              if (wire.mid > prevMid) {
                flash = "up";
              } else if (wire.mid < prevMid) {
                flash = "down";
              }
              next[sym] = {
                mid: wire.mid,
                prev: prevMid,
                session_pct: wire.session_pct,
                flash,
                updatedAtMs: nowMs,
              };
              if (flash !== null) {
                flashedSymbols.push(sym);
              }
            }
            return next;
          });

          for (const sym of flashedSymbols) {
            scheduleFlashClear(sym, nowMs);
          }
        }
      };

      socket.onerror = () => {
        if (
          socket.readyState === WebSocket.OPEN ||
          socket.readyState === WebSocket.CONNECTING
        ) {
          try {
            socket.close();
          } catch {
            // Ignore close errors
          }
        }
      };

      socket.onclose = (evt: CloseEvent) => {
        stopHeartbeat();
        if (ws === socket) {
          ws = null;
        }
        if (cancelled) return;

        if (evt.code === 4401) {
          setFeedStatus("OFFLINE");
          onUnauthorizedRef.current?.();
          return;
        }

        setFeedStatus("RECONNECTING");
        const delayMs = Math.min(
          RECONNECT_MAX_MS,
          RECONNECT_BASE_MS * 2 ** Math.min(attempt, 4)
        );
        attempt += 1;
        reconnectTimer = window.setTimeout(() => {
          reconnectTimer = null;
          connect();
        }, delayMs);
      };
    };

    connect();

    return () => {
      cancelled = true;
      stopHeartbeat();
      clearFlashTimers();
      if (reconnectTimer !== null) {
        window.clearTimeout(reconnectTimer);
        reconnectTimer = null;
      }
      if (ws) {
        ws.onopen = null;
        ws.onmessage = null;
        ws.onerror = null;
        ws.onclose = null;
        try {
          ws.close();
        } catch {
          // Ignore
        }
        ws = null;
      }
    };
  }, [token, enabled]);

  return {
    prices,
    feedStatus,
    watchlist,
    openSymbols,
    lastTickTs,
  };
}
