import type { RearmOperation } from './rearm'

/** One drawdown metric as valued by the backend from fresh OKX books. */
export type DrawdownMetric = {
  pnl: string | null
  peak: string | null
  drawdown: string | null
  limit: string | null
  withinLimit: boolean | null
}

export type DrawdownValuation = {
  scope: string | null
  /** Reason code of the drawdown stop this receipt reviewed, when present. */
  haltCause: string | null
  controllers: { id: string; metric: DrawdownMetric }[]
  global: DrawdownMetric | null
  withinLimits: boolean | null
  marks: { id: string; midPrice: string | null }[]
  verifiedCheckpoint: boolean
}

function record(value: unknown): Record<string, unknown> | null {
  return value !== null && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : null
}

function decimal(value: unknown): string | null {
  return typeof value === 'string' && value.trim() ? value : null
}

function booleanOrNull(value: unknown): boolean | null {
  return typeof value === 'boolean' ? value : null
}

function metric(value: unknown): DrawdownMetric | null {
  const source = record(value)
  if (!source) return null
  return {
    pnl: decimal(source.pnl_quote),
    peak: decimal(source.peak_quote),
    drawdown: decimal(source.drawdown_quote),
    limit: decimal(source.limit_quote),
    withinLimit: booleanOrNull(source.within_limit),
  }
}

function controllerMetrics(value: unknown): { id: string; metric: DrawdownMetric }[] {
  const source = record(value)
  if (!source) return []
  return Object.entries(source)
    .filter(([, item]) => record(item) !== null)
    .map(([id, item]) => ({ id, metric: metric(item) }))
    .filter((row): row is { id: string; metric: DrawdownMetric } => row.metric !== null)
}

function marks(value: unknown): { id: string; midPrice: string | null }[] {
  const source = record(value)
  if (!source) return []
  return Object.entries(source)
    .map(([id, item]) => ({ id, midPrice: decimal(record(item)?.mid_price) }))
    .filter((row) => row.midPrice !== null)
}

/**
 * Present the server's drawdown verification payload from a re-arm receipt.
 * The receipt's verification is an open object; parse defensively and show
 * only fields the backend contract provides.
 */
export function deriveDrawdownValuation(operation: RearmOperation | undefined): DrawdownValuation | null {
  const verification = record(operation?.verification)
  const drawdown = record(verification?.drawdown)
  if (!drawdown) return null
  const haltCauseRecord = record(verification?.halt_cause)
  return {
    scope: typeof verification?.scope === 'string' ? verification.scope : null,
    haltCause: typeof haltCauseRecord?.reason_code === 'string' ? haltCauseRecord.reason_code : null,
    controllers: controllerMetrics(drawdown.controllers),
    global: metric(drawdown.global_drawdown),
    withinLimits: booleanOrNull(drawdown.within_limits),
    marks: marks(drawdown.marks),
    verifiedCheckpoint: verification?.scope === 'verified_checkpoint',
  }
}
