export function formatUsd(value: number, signed = false): string {
  const abs = Math.abs(value);
  const formatted = abs.toLocaleString("en-US", {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  });
  if (signed) {
    if (value > 0) return `+$${formatted}`;
    if (value < 0) return `-$${formatted}`;
    return `$${formatted}`;
  }
  return value < 0 ? `-$${formatted}` : `$${formatted}`;
}

export function formatPrice(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return "--";
  const abs = Math.abs(value);
  if (abs === 0) return "0.00";
  if (abs < 0.01) return value.toFixed(6);
  if (abs < 1) return value.toFixed(4);
  if (abs < 100) return value.toFixed(3);
  return value.toFixed(2);
}

export function formatPct(value: number, signed = false, digits = 2): string {
  const formatted = Math.abs(value).toFixed(digits);
  if (signed) {
    if (value > 0) return `+${formatted}%`;
    if (value < 0) return `-${formatted}%`;
  }
  return value < 0 ? `-${formatted}%` : `${formatted}%`;
}

export function formatShortTime(tsUtc: string | null | undefined): string {
  if (!tsUtc) return "--";
  const dt = new Date(tsUtc);
  if (Number.isNaN(dt.getTime())) return tsUtc.slice(11, 19) || tsUtc;
  const hh = String(dt.getUTCHours()).padStart(2, "0");
  const mm = String(dt.getUTCMinutes()).padStart(2, "0");
  const ss = String(dt.getUTCSeconds()).padStart(2, "0");
  return `${hh}:${mm}:${ss}Z`;
}

export function formatDateTime(tsUtc: string | null | undefined): string {
  if (!tsUtc) return "--";
  const dt = new Date(tsUtc);
  if (Number.isNaN(dt.getTime())) return tsUtc;
  const mo = String(dt.getUTCMonth() + 1).padStart(2, "0");
  const dd = String(dt.getUTCDate()).padStart(2, "0");
  const hh = String(dt.getUTCHours()).padStart(2, "0");
  const mm = String(dt.getUTCMinutes()).padStart(2, "0");
  return `${mo}-${dd} ${hh}:${mm}Z`;
}

export function formatAgeCompact(ageSec: number | null | undefined): string {
  if (ageSec === null || ageSec === undefined) return "NO HB";
  if (ageSec < 60) return `${ageSec}s`;
  if (ageSec < 3600) return `${Math.floor(ageSec / 60)}m ${ageSec % 60}s`;
  return `${Math.floor(ageSec / 3600)}h`;
}

export function formatHoldDuration(openedAtUtc: string): string {
  const dt = new Date(openedAtUtc);
  if (Number.isNaN(dt.getTime())) return "--";
  const diffMin = Math.max(0, Math.floor((Date.now() - dt.getTime()) / 60000));
  if (diffMin < 60) return `${diffMin}m`;
  const hrs = Math.floor(diffMin / 60);
  const rem = diffMin % 60;
  return `${hrs}h ${rem}m`;
}

export function shortStrategy(strategy: string): string {
  switch (strategy) {
    case "MOMENTUM_BREAKOUT":
      return "MOMENTUM";
    case "MEAN_REVERSION_SQUEEZE":
      return "MEAN_REV";
    case "CROSS_SECTIONAL_ROTATION":
      return "ROTATION";
    case "POLY_EVENT_SNIPER":
      return "PM_SNIPER";
    case "POLY_STRUCTURAL_ARB":
      return "PM_ARB";
    default:
      return strategy;
  }
}

export function shortEngineTag(strategy: string): string {
  switch (strategy) {
    case "MOMENTUM_BREAKOUT":
      return "ENG-A";
    case "MEAN_REVERSION_SQUEEZE":
      return "ENG-B";
    case "CROSS_SECTIONAL_ROTATION":
      return "ENG-C";
    case "POLY_STRUCTURAL_ARB":
      return "PM-ARB";
    case "POLY_EVENT_SNIPER":
      return "PM-EVT";
    default:
      return "QUANT";
  }
}

export function shortSymbol(symbol: string, maxLen = 14): string {
  if (!symbol) return "UNKNOWN";
  return symbol.length <= maxLen ? symbol : `${symbol.slice(0, maxLen - 2)}..`;
}
