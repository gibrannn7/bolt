import type { SnapshotResponse, TelemetryEventItem } from "../types/telemetry";

const TOKEN_STORAGE_KEY = "bolt_telemetry_access_token";

export function getApiBaseUrl(): string {
  const raw = (import.meta.env.VITE_API_BASE_URL as string | undefined) || "";
  return raw.replace(/\/+$/, "");
}

export function getStoredToken(): string {
  try {
    return sessionStorage.getItem(TOKEN_STORAGE_KEY) || "";
  } catch {
    return "";
  }
}

export function setStoredToken(token: string): void {
  try {
    const cleaned = token.trim();
    if (cleaned) {
      sessionStorage.setItem(TOKEN_STORAGE_KEY, cleaned);
    } else {
      sessionStorage.removeItem(TOKEN_STORAGE_KEY);
    }
  } catch {
    // Ignore storage quota / private-mode restrictions
  }
}

export function clearStoredToken(): void {
  try {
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
