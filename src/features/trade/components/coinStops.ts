// Per-coin trailing-stop facts for the Coin Stats screen (pure: no React, no network).
// One row per tier (T1/T2/T3) that has a sell level or an armed stop:
//   sell level  the price the tier started watching for a sale (its "original" target)
//   armed       the price reached that level, so the trailing stop is following it up
//   high        the highest price since it armed
//   stop        the price the stop sells at = (high less the tier's pullback), but never below the sell level
//   above       how far today's price is above (+) or below (-) the sell level, in $ per coin and in %

export interface StopRow {
  tier: number;
  armed: boolean;
  sellLevel: number;
  high: number;
  stop: number;
  pullbackPct: number;
  aboveUsd: number;
  abovePct: number;
}

interface Inputs {
  code: string;
  price: number;
  armed: Record<string, { high: number }> | undefined;
  targets: Record<string, { sell?: number }> | undefined;
  plan: Record<string, { trail?: number }> | undefined;
  defaultPullbackPct: number;
}

export function buildCoinStops({ code, price, armed, targets, plan, defaultPullbackPct }: Inputs): StopRow[] {
  const rows: StopRow[] = [];
  for (const tier of [1, 2, 3]) {
    const key = `${code}:${tier}`;
    const sellLevel = Number(targets?.[key]?.sell) || 0;
    const high = Number(armed?.[key]?.high) || 0;
    if (!sellLevel && !high) continue;
    const pull = Number(plan?.[String(tier)]?.trail) || defaultPullbackPct || 5;
    const isArmed = high > 0;
    const stop = isArmed ? Math.max(high * (1 - pull / 100), sellLevel) : 0;
    rows.push({
      tier, armed: isArmed, sellLevel, high, stop, pullbackPct: pull,
      aboveUsd: sellLevel > 0 && price > 0 ? price - sellLevel : 0,
      abovePct: sellLevel > 0 && price > 0 ? (price / sellLevel - 1) * 100 : 0,
    });
  }
  return rows;
}

export const anyArmed = (rows: StopRow[]) => rows.some((r) => r.armed);

/** The highest armed stop and the highest high across tiers (what the chart's dashed line shows). */
export function chartStop(rows: StopRow[]): { high: number; stop: number } {
  const a = rows.filter((r) => r.armed);
  return { high: Math.max(0, ...a.map((r) => r.high)), stop: Math.max(0, ...a.map((r) => r.stop)) };
}
