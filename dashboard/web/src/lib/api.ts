import type {
  ChartInterval,
  PositionCandlesResponse,
  SnapshotResponse,
  TelemetryEventItem,
} from "../types/telemetry";

const TOKEN_STORAGE_KEY = "bolt_telemetry_access_token";

export function getApiBaseUrl(): string {
  const raw = (import.meta.env.VITE_API_BASE_URL as string | undefined) || "";
  return raw.replace(/\/+$/, "");
}

export function getStoredToken(): string {
  try {
    return (
      localStorage.getItem(TOKEN_STORAGE_KEY) ||
      sessionStorage.getItem(TOKEN_STORAGE_KEY) ||
      ""
    );
  } catch {
    return "";
  }
}

export function setStoredToken(token: string, remember = true): void {
  try {
    const cleaned = token.trim();
    if (!cleaned) {
      localStorage.removeItem(TOKEN_STORAGE_KEY);
      sessionStorage.removeItem(TOKEN_STORAGE_KEY);
      return;
    }
    if (remember) {
      localStorage.setItem(TOKEN_STORAGE_KEY, cleaned);
      sessionStorage.removeItem(TOKEN_STORAGE_KEY);
    } else {
      sessionStorage.setItem(TOKEN_STORAGE_KEY, cleaned);
      localStorage.removeItem(TOKEN_STORAGE_KEY);
    }
  } catch {
    // Ignore storage quota / private-mode restrictions
  }
}

export function clearStoredToken(): void {
  try {
    localStorage.removeItem(TOKEN_STORAGE_KEY);
    sessionStorage.removeItem(TOKEN_STORAGE_KEY);
  } catch {
    // Ignore
  }
}

export class UnauthorizedError extends Error {
  constructor(message = "Access token required") {
    super(message);
    this.name = "UnauthorizedError";
  }
}

export async function fetchSnapshot(token: string): Promise<SnapshotResponse> {
  const base = getApiBaseUrl();
  const headers: Record<string, string> = {
    Accept: "application/json",
  };
  if (token.trim()) {
    headers["Authorization"] = `Bearer ${token.trim()}`;
  }
  const resp = await fetch(`${base}/api/v1/snapshot`, {
    method: "GET",
    headers,
    cache: "no-store",
  });
  if (resp.status === 401) {
    throw new UnauthorizedError("HTTP 401 Unauthorized");
  }
  if (!resp.ok) {
    throw new Error(`Snapshot HTTP ${resp.status}`);
  }
  return (await resp.json()) as SnapshotResponse;
}

export async function fetchPositionCandles(
  token: string,
  orderId: string,
  interval: ChartInterval = "15m",
  limit = 60
): Promise<PositionCandlesResponse> {
  const base = getApiBaseUrl();
  const headers: Record<string, string> = {
    Accept: "application/json",
  };
  if (token.trim()) {
    headers["Authorization"] = `Bearer ${token.trim()}`;
  }
  const url = `${base}/api/v1/positions/${encodeURIComponent(
    orderId
  )}/candles?interval=${encodeURIComponent(interval)}&limit=${encodeURIComponent(
    String(limit)
  )}`;
  const resp = await fetch(url, {
    method: "GET",
    headers,
    cache: "no-store",
  });
  if (resp.status === 401) {
    throw new UnauthorizedError("HTTP 401 Unauthorized");
  }
  if (!resp.ok) {
    throw new Error(`Position chart HTTP ${resp.status}`);
  }
  return (await resp.json()) as PositionCandlesResponse;
}

export function openTelemetryStream(
  token: string,
  handlers: {
    onOpen: () => void;
    onEvent: (event: TelemetryEventItem) => void;
    onPulse: () => void;
    onError: () => void;
  }
): EventSource {
  const base = getApiBaseUrl();
  const qs = token.trim() ? `?token=${encodeURIComponent(token.trim())}` : "";
  const es = new EventSource(`${base}/api/v1/stream${qs}`);

  es.onopen = () => {
    handlers.onOpen();
  };

  es.addEventListener("telemetry", (evt: MessageEvent) => {
    try {
      const parsed = JSON.parse(String(evt.data)) as TelemetryEventItem;
      if (parsed && parsed.event_id) {
        handlers.onEvent(parsed);
      }
    } catch {
      // Ignore malformed SSE payload
    }
  });

  es.addEventListener("snapshot_pulse", () => {
    handlers.onPulse();
  });

  es.onerror = () => {
    handlers.onError();
  };

  return es;
}
