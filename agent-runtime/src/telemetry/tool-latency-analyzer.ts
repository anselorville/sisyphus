/**
 * Tool Latency Analyzer (S1 free data analyzer in duplex-voice-architecture.md §6).
 *
 * Tracks rolling execution durations per tool name without any LLM calls,
 * providing p50 / p90 latency estimates for the Ticker's silence budget and ETA
 * reporting ("还要多久").
 */

export interface ToolLatencyStats {
  readonly toolName: string;
  readonly sampleCount: number;
  readonly p50Ms: number;
  readonly p90Ms: number;
}

const DEFAULT_MAX_SAMPLES = 50;

const COLD_PRIORS_MS: Readonly<Record<string, { p50: number; p90: number }>> = {
  web_search: { p50: 2_500, p90: 5_000 },
  web_fetch: { p50: 3_000, p90: 6_500 },
  mail_list: { p50: 2_000, p90: 4_500 },
  mail_search: { p50: 2_200, p90: 4_800 },
  mail_read: { p50: 1_800, p90: 4_000 },
  mail_send: { p50: 2_500, p90: 5_000 },
  device_status: { p50: 800, p90: 2_000 },
};

const FALLBACK_PRIOR_MS = { p50: 2_500, p90: 5_500 } as const;

function percentile(sorted: readonly number[], p: number): number {
  if (sorted.length === 0) return 0;
  const idx = Math.min(sorted.length - 1, Math.max(0, Math.ceil(p * sorted.length) - 1));
  return sorted[idx]!;
}

export class ToolLatencyAnalyzer {
  private readonly maxSamples: number;
  private readonly samples = new Map<string, number[]>();

  constructor(maxSamples = DEFAULT_MAX_SAMPLES) {
    this.maxSamples = Math.max(5, maxSamples);
  }

  /** Record one completed tool duration in milliseconds. */
  record(toolName: string, durationMs: number): void {
    const key = toolName.trim();
    if (!key || !Number.isFinite(durationMs) || durationMs < 0) return;
    let bucket = this.samples.get(key);
    if (!bucket) {
      bucket = [];
      this.samples.set(key, bucket);
    }
    bucket.push(Math.round(durationMs));
    if (bucket.length > this.maxSamples) {
      bucket.shift();
    }
  }

  /** Return empirical p50/p90 when samples exist, otherwise cold prior estimates. */
  stats(toolName: string): ToolLatencyStats {
    const key = toolName.trim();
    const bucket = this.samples.get(key);
    if (bucket && bucket.length > 0) {
      const sorted = [...bucket].sort((a, b) => a - b);
      return {
        toolName: key,
        sampleCount: sorted.length,
        p50Ms: percentile(sorted, 0.5),
        p90Ms: percentile(sorted, 0.9),
      };
    }
    const prior = COLD_PRIORS_MS[key] ?? FALLBACK_PRIOR_MS;
    return {
      toolName: key,
      sampleCount: 0,
      p50Ms: prior.p50,
      p90Ms: prior.p90,
    };
  }

  /** Estimate remaining milliseconds for an in-flight tool call. */
  estimateRemainingMs(toolName: string, elapsedMs: number): number {
    const st = this.stats(toolName);
    const target = elapsedMs <= st.p50Ms ? st.p50Ms : st.p90Ms;
    return Math.max(0, Math.round(target - elapsedMs));
  }

  /** Snapshot of all empirically observed tools for telemetry/inspection. */
  snapshot(): readonly ToolLatencyStats[] {
    return [...this.samples.keys()].sort().map((name) => this.stats(name));
  }
}
