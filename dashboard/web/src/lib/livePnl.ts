import type { LivePriceEntry, OpenPositionItem } from "../types/telemetry";

export interface LivePositionMetrics {
  markPrice: number;
  flash: "up" | "down" | null;
  unrealizedPnlUsd: number;
  unrealizedPnlPct: number;
  rMultiple: number | null;
  distToTpPct: number;
  distToSlPct: number;
  cursorPct: number;
}

export function isLongDirection(direction: string): boolean {
  return direction === "LONG" || direction === "BUY_YES";
}

export function computeLivePositionMetrics(
  pos: OpenPositionItem,
  livePrices: Record<string, LivePriceEntry>
): LivePositionMetrics | null {
  if (pos.venue !== "HYPERLIQUID") return null;
  const entry = livePrices[pos.symbol];
  if (!entry || !Number.isFinite(entry.mid) || entry.mid <= 0) return null;
  if (!Number.isFinite(pos.entry_price) || pos.entry_price <= 0) return null;

  const mid = entry.mid;
  const isLong = isLongDirection(pos.direction);
  const priceDelta = isLong ? mid - pos.entry_price : pos.entry_price - mid;

  const units =
    pos.position_size_units > 0
      ? pos.position_size_units
      : pos.position_size_usd / pos.entry_price;

  const unrealizedPnlUsd = priceDelta * units;
  const unrealizedPnlPct = (priceDelta / pos.entry_price) * 100;

  const initSl =
    pos.initial_stop_loss_price != null && Number.isFinite(pos.initial_stop_loss_price)
      ? pos.initial_stop_loss_price
      : pos.stop_loss_price;
  const riskDist = Math.abs(pos.entry_price - initSl);
  const rMultiple = riskDist > 0 ? priceDelta / riskDist : null;

  const distToTpPct = isLong
    ? ((pos.take_profit_price - mid) / mid) * 100
    : ((mid - pos.take_profit_price) / mid) * 100;

  const distToSlPct = isLong
    ? ((mid - pos.stop_loss_price) / mid) * 100
    : ((pos.stop_loss_price - mid) / mid) * 100;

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

  let rawCursorPct = entryPct;
  if (bracketSpan > 0) {
    rawCursorPct = isLong
      ? ((mid - barSlAnchor) / bracketSpan) * 100
      : ((barSlAnchor - mid) / bracketSpan) * 100;
  }
  const cursorPct = Math.min(100, Math.max(0, rawCursorPct));

  return {
    markPrice: mid,
    flash: entry.flash,
    unrealizedPnlUsd,
    unrealizedPnlPct,
    rMultiple,
    distToTpPct,
    distToSlPct,
    cursorPct,
  };
}

export function computeTotalUnrealizedPnl(
  openPositions: OpenPositionItem[],
  livePrices: Record<string, LivePriceEntry>
): { totalUnrealizedPnlUsd: number; liveOpenCount: number } {
  let totalUnrealizedPnlUsd = 0;
  let liveOpenCount = 0;
  for (const pos of openPositions) {
    const m = computeLivePositionMetrics(pos, livePrices);
    if (m) {
      totalUnrealizedPnlUsd += m.unrealizedPnlUsd;
      liveOpenCount += 1;
    }
  }
  return { totalUnrealizedPnlUsd, liveOpenCount };
}
