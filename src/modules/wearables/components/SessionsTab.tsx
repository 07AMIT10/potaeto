'use client';

import { useRef, useState } from 'react';
import dynamic from 'next/dynamic';
import type { WearableSession, WearablesOverview } from '@/modules/wearables/lib/types';
import {
  ChartErrorBoundary,
  MetricTile,
  SkeletonBars,
  finiteNumber,
  formatCompactNumber,
  formatFloorsElevation,
  formatMinutes,
  formatShortTimestamp,
  humanizeProfile,
  sessionDurationLabel,
  type AnalysisState,
} from './helpers';

// Lazy chart chunk (uPlot): ssr:false is required for the static export and
// keeps the plotting library out of the route's initial bundle. The loading
// placeholder reserves the chart's 220px height so the layout does not jump.
const WearablesChart = dynamic(() => import('./WearablesChart').then((m) => m.WearablesChart), {
  ssr: false,
  loading: () => (
    <div
      role="status"
      className="flex min-h-[220px] items-center justify-center rounded-lg border border-dashed border-[var(--card-border)] text-xs text-[var(--muted)]"
    >
      Loading chart…
    </div>
  ),
});

export interface SessionsTabProps {
  overview: WearablesOverview | null;
  loading: boolean;
  error: string | null;
  selectedSessionId: string | null;
  analysisForSelected: AnalysisState | null;
  analyzing: boolean;
  onSelectSession: (sessionId: string) => void;
  onReanalyze: () => void | Promise<void>;
}

function sessionDurationSec(sess: WearableSession): number {
  const start = Date.parse(sess.started_at);
  const end = sess.ended_at ? Date.parse(sess.ended_at) : NaN;
  if (!Number.isFinite(start) || !Number.isFinite(end) || end <= start) return 0;
  return (end - start) / 1000;
}

export function isEmptyAbandoned(sess: WearableSession): boolean {
  return (
    sess.status === 'abandoned' &&
    sessionDurationSec(sess) < 60 &&
    (sess.analytics?.steps_delta ?? 0) === 0 &&
    sess.analytics?.hr_bpm_est == null
  );
}

function statusPillClass(status: string): string {
  switch (status) {
    case 'abandoned':
      return 'border-amber-500/40 text-amber-700 dark:text-amber-300 bg-amber-500/10';
    case 'analyzed':
      return 'border-emerald-500/40 text-emerald-700 dark:text-emerald-300 bg-emerald-500/10';
    default:
      return 'border-[var(--card-border)] text-[var(--muted)] bg-black/5 dark:bg-white/5';
  }
}

function stepsLabel(value: number | null | undefined): string | null {
  if (value == null || !Number.isFinite(value)) return null;
  const rounded = Math.round(value);
  return `${rounded.toLocaleString()} ${rounded === 1 ? 'step' : 'steps'}`;
}

const MAX_VISIBLE_SESSIONS = 5;

export function SessionsTab({
  overview,
  loading,
  error,
  selectedSessionId,
  analysisForSelected,
  analyzing,
  onSelectSession,
  onReanalyze,
}: SessionsTabProps) {
  const [showAllSessions, setShowAllSessions] = useState(false);
  const [hideEmptyAbandoned, setHideEmptyAbandoned] = useState(true);
  const detailRef = useRef<HTMLDivElement | null>(null);

  const sessions = overview?.sessions ?? [];
  const selectedSession = selectedSessionId
    ? sessions.find((s) => s.id === selectedSessionId)
    : undefined;
  const emptyAbandonedCount = sessions.filter(isEmptyAbandoned).length;

  const filteredSessions = hideEmptyAbandoned
    ? sessions.filter((s) => s.id === selectedSessionId || !isEmptyAbandoned(s))
    : sessions;

  let visibleSessions = filteredSessions;
  if (!showAllSessions && filteredSessions.length > MAX_VISIBLE_SESSIONS) {
    visibleSessions = filteredSessions.slice(0, MAX_VISIBLE_SESSIONS);
    if (selectedSessionId) {
      const selectedIndex = filteredSessions.findIndex((s) => s.id === selectedSessionId);
      if (selectedIndex >= MAX_VISIBLE_SESSIONS) {
        visibleSessions = [
          ...filteredSessions.slice(0, MAX_VISIBLE_SESSIONS - 1),
          filteredSessions[selectedIndex],
        ];
      }
    }
  }

  const analysisDisplayData =
    analysisForSelected?.status === 'ready'
      ? analysisForSelected.data
      : analysisForSelected?.status === 'pending'
        ? analysisForSelected.previousData
        : null;
  const analysisIsPending = analysisForSelected?.status === 'pending';

  function handleSelectSession(sessionId: string) {
    onSelectSession(sessionId);
    if (
      typeof window !== 'undefined' &&
      typeof window.matchMedia === 'function' &&
      window.matchMedia('(max-width: 1023px)').matches &&
      detailRef.current &&
      typeof detailRef.current.scrollIntoView === 'function'
    ) {
      const prefersReducedMotion = window.matchMedia(
        '(prefers-reduced-motion: reduce)',
      ).matches;
      detailRef.current.scrollIntoView({
        behavior: prefersReducedMotion ? 'auto' : 'smooth',
        block: 'start',
      });
    }
  }

  return (
    /* Sessions & Signal Inspector */
    <section className="grid grid-cols-1 lg:grid-cols-3 gap-4">
      <div
        className="card p-5 lg:col-span-2 space-y-4 order-1 lg:order-2 scroll-mt-[calc(env(safe-area-inset-top,0px)+4.5rem)]"
        ref={detailRef}
      >
        <div className="flex flex-wrap items-start justify-between gap-2">
          <div className="min-w-0 space-y-1">
            <h2 className="font-semibold text-base text-[var(--foreground)]">
              Session Signal Analytics
            </h2>
            {selectedSession && (
              <>
                <p className="text-xs text-[var(--muted)]">
                  {humanizeProfile(selectedSession.profile)} ·{' '}
                  {formatShortTimestamp(selectedSession.started_at)} · Battery{' '}
                  {selectedSession.battery_start ?? '—'}% → {selectedSession.battery_end ?? '—'}%
                </p>
                <span className="inline-flex max-w-full items-center gap-1 rounded-md border border-[var(--card-border)] bg-black/5 dark:bg-white/5 px-1.5 py-0.5 text-[10px] text-[var(--muted)]">
                  <span className="opacity-70">ID</span>
                  <span className="font-mono break-all">{selectedSession.id}</span>
                </span>
              </>
            )}
          </div>
          {selectedSessionId && (
            <button
              type="button"
              disabled={analyzing}
              onClick={() => void onReanalyze()}
              className="btn-secondary text-xs px-3 py-1.5 disabled:opacity-40"
            >
              {analyzing ? 'Analyzing…' : 'Re-analyze'}
            </button>
          )}
        </div>

        {!selectedSessionId ? (
          <p className="text-xs text-[var(--muted)]">
            Select a completed session to inspect waveforms and derived HRV metrics.
          </p>
        ) : !analysisForSelected ||
          analysisForSelected.status === 'idle' ||
          analysisForSelected.status === 'loading' ||
          (analysisForSelected.status === 'pending' && !analysisDisplayData) ? (
          <div aria-busy="true" className="space-y-2">
            <p className="text-xs text-[var(--muted)]" role="status">
              {analysisForSelected?.status === 'pending'
                ? `Recomputing analysis for ${selectedSessionId}…`
                : `Loading analysis for ${selectedSessionId}…`}
            </p>
            <SkeletonBars rows={2} rowClass="h-16" />
          </div>
        ) : analysisForSelected.status === 'error' ? (
          <div role="alert" className="text-xs text-red-500 space-y-2">
            <p>Analysis failed for {analysisForSelected.sessionId}: {analysisForSelected.message}</p>
            <button
              type="button"
              disabled={analyzing}
              onClick={() => void onReanalyze()}
              className="btn-secondary text-xs px-3 py-1.5 disabled:opacity-40"
            >
              Retry
            </button>
          </div>
        ) : analysisDisplayData ? (
          <>
            {analysisIsPending && (
              <p role="status" className="text-xs text-[var(--muted)]">
                Recalculating… showing previous results.
              </p>
            )}
            <div className="grid grid-cols-2 sm:grid-cols-6 gap-2 text-xs">
              <div className="p-2 rounded-lg bg-black/5 dark:bg-white/5">
                <span className="text-[var(--muted)] block">PPG HR Est</span>
                <span className="font-semibold">
                  {analysisDisplayData.hr_bpm_est != null
                    ? `${analysisDisplayData.hr_bpm_est} bpm`
                    : 'Not recorded'}
                </span>
              </div>
              <div className="p-2 rounded-lg bg-black/5 dark:bg-white/5">
                <span className="text-[var(--muted)] block">HRV RMSSD</span>
                <span className="font-semibold">
                  {analysisDisplayData.hrv_rmssd_ms != null
                    ? `${analysisDisplayData.hrv_rmssd_ms} ms`
                    : 'Not recorded'}
                </span>
              </div>
              <div className="p-2 rounded-lg bg-black/5 dark:bg-white/5">
                <span className="text-[var(--muted)] block">PPG SQI</span>
                <span className="font-semibold">
                  {analysisDisplayData.ppg_sqi != null
                    ? analysisDisplayData.ppg_sqi.toFixed(2)
                    : 'Not recorded'}
                </span>
              </div>
              <div className="p-2 rounded-lg bg-black/5 dark:bg-white/5">
                <span className="text-[var(--muted)] block">Motion RMS</span>
                <span className="font-semibold">
                  {analysisDisplayData.motion_rms != null
                    ? `${analysisDisplayData.motion_rms.toFixed(2)}`
                    : 'Not recorded'}
                </span>
              </div>
              <div className="p-2 rounded-lg bg-black/5 dark:bg-white/5">
                <span className="text-[var(--muted)] block">Steps / GPS</span>
                <span className="font-semibold">
                  {analysisDisplayData.steps_delta != null
                    ? analysisDisplayData.steps_delta
                    : 'Not recorded'}{' '}
                  /{' '}
                  {analysisDisplayData.gps_distance_m != null
                    ? `${analysisDisplayData.gps_distance_m}m`
                    : 'Not recorded'}
                </span>
              </div>
              <div className="p-2 rounded-lg bg-black/5 dark:bg-white/5">
                <span className="text-[var(--muted)] block">Markers</span>
                <span className="font-semibold">{analysisDisplayData.marker_count}</span>
              </div>
            </div>
            {(() => {
              const sSoloHr = finiteNumber(analysisDisplayData.solo_hr_bpm_median);
              const sSoloMae = finiteNumber(analysisDisplayData.ppg_vs_pah_hr_mae_bpm);
              const sLight = analysisDisplayData.ambient_light;
              const hasLight =
                sLight != null &&
                (sLight.sample_count > 0 ||
                  finiteNumber(sLight.median) != null ||
                  finiteNumber(sLight.daylight_min) != null);
              const sFloors = finiteNumber(analysisDisplayData.floors_est);
              const sElevGain = finiteNumber(analysisDisplayData.elevation_gain_m);
              const sPressure = finiteNumber(analysisDisplayData.pressure_hpa_median);
              const sGyroRms = finiteNumber(analysisDisplayData.gyro_rms_rad_s);
              const sGyroP95 = finiteNumber(analysisDisplayData.gyro_p95_rad_s);
              const sMagMedian = finiteNumber(analysisDisplayData.mag_ut_median);
              const sMagStd = finiteNumber(analysisDisplayData.mag_ut_std);
              const sRotActive = finiteNumber(analysisDisplayData.rot_active_min);
              const hasAnySensor =
                sSoloHr != null ||
                sSoloMae != null ||
                hasLight ||
                sFloors != null ||
                sElevGain != null ||
                sGyroRms != null ||
                sMagMedian != null ||
                sRotActive != null;
              if (!hasAnySensor) return null;
              const lightSubParts: string[] = [];
              if (finiteNumber(sLight?.p95) != null) {
                lightSubParts.push(`p95 ${formatCompactNumber(sLight!.p95!)} lx`);
              }
              if (finiteNumber(sLight?.daylight_min) != null) {
                lightSubParts.push(`Daylight ${formatMinutes(sLight!.daylight_min!)}`);
              }
              return (
                <div className="grid grid-cols-2 sm:grid-cols-3 gap-2 text-xs" aria-label="Session body-v5 sensors">
                  {(sSoloHr != null || sSoloMae != null) && (
                    <MetricTile
                      label="Solo HR"
                      value={
                        sSoloHr != null ? `${formatCompactNumber(sSoloHr)} bpm` : 'Not recorded'
                      }
                      sub={
                        sSoloMae != null
                          ? `±${formatCompactNumber(sSoloMae)} bpm vs PPG`
                          : undefined
                      }
                    />
                  )}
                  {hasLight && (
                    <MetricTile
                      label="Ambient Light"
                      value={
                        finiteNumber(sLight?.median) != null
                          ? `${formatCompactNumber(sLight!.median!)} lx`
                          : 'Not recorded'
                      }
                      sub={lightSubParts.length > 0 ? lightSubParts.join(' · ') : undefined}
                    />
                  )}
                  {(sFloors != null || sElevGain != null) && (
                    <MetricTile
                      label="Floors / Elevation"
                      value={formatFloorsElevation(sFloors, sElevGain)}
                      sub={sPressure != null ? `${formatCompactNumber(sPressure)} hPa` : undefined}
                    />
                  )}
                  {sGyroRms != null && (
                    <MetricTile
                      label="Gyro RMS"
                      value={`${sGyroRms.toFixed(2)} rad/s`}
                      sub={sGyroP95 != null ? `p95 ${sGyroP95.toFixed(2)} rad/s` : undefined}
                    />
                  )}
                  {sMagMedian != null && (
                    <MetricTile
                      label="Magnetometer"
                      value={`${formatCompactNumber(sMagMedian)} µT`}
                      sub={sMagStd != null ? `±${formatCompactNumber(sMagStd)} µT` : undefined}
                    />
                  )}
                  {sRotActive != null && (
                    <MetricTile label="Rotation Active" value={formatMinutes(sRotActive)} />
                  )}
                </div>
              );
            })()}
            <ChartErrorBoundary key={analysisDisplayData.session_id}>
              <WearablesChart analysis={analysisDisplayData} />
            </ChartErrorBoundary>
            {(() => {
              const sessionMarkers =
                Array.isArray(analysisDisplayData.markers) && analysisDisplayData.markers.length > 0
                  ? analysisDisplayData.markers
                  : Array.isArray(analysisDisplayData.series?.markers)
                    ? analysisDisplayData.series.markers
                    : [];
              if (sessionMarkers.length === 0) return null;
              return (
                <div className="text-xs text-[var(--muted)] flex flex-wrap items-center gap-2" aria-label="Session markers">
                  <span className="font-medium text-[var(--foreground)]">Marker timeline:</span>
                  {sessionMarkers.map((m, i) => (
                    <span
                      key={`${m.seq}-${m.t_s}-${i}`}
                      className="px-2 py-0.5 rounded bg-sky-500/10 text-sky-700 dark:text-sky-300 border border-sky-500/20"
                    >
                      {m.label ? m.label : `#${m.seq}`} @ {m.t_s}s
                    </span>
                  ))}
                </div>
              );
            })()}
          </>
        ) : null}
      </div>

      <div className="card p-4 space-y-2 order-2 lg:order-1">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h2 className="font-semibold text-sm text-[var(--foreground)]">
            Captured Sessions ({sessions.length})
          </h2>
          {emptyAbandonedCount > 0 && (
            <button
              type="button"
              aria-pressed={hideEmptyAbandoned}
              onClick={() => setHideEmptyAbandoned((hidden) => !hidden)}
              className="rounded-full border border-[var(--card-border)] px-2 py-0.5 text-[11px] text-[var(--muted)] transition-colors hover:border-potato-400/50 hover:text-[var(--foreground)]"
            >
              {hideEmptyAbandoned
                ? `Hide empty (${emptyAbandonedCount})`
                : `Show empty (${emptyAbandonedCount})`}
            </button>
          )}
        </div>
        {loading && !overview ? (
          <div aria-busy="true" className="space-y-2">
            <p role="status" className="text-xs text-[var(--muted)]">
              Loading sessions…
            </p>
            <SkeletonBars rows={3} />
          </div>
        ) : error && !overview ? (
          <p className="text-xs text-[var(--muted)]">
            Couldn&apos;t load sessions. Use Retry above to try again.
          </p>
        ) : sessions.length ? (
          <div className="space-y-2">
            <div className="space-y-1.5">
              {visibleSessions.length > 0 ? (
                visibleSessions.map((sess) => {
                  const active = sess.id === selectedSessionId;
                  const duration = sessionDurationLabel(sess);
                  const steps = stepsLabel(sess.analytics?.steps_delta);
                  const sqi =
                    sess.analytics?.ppg_sqi != null
                      ? `SQI ${sess.analytics.ppg_sqi.toFixed(2)}`
                      : null;
                  return (
                    <button
                      key={sess.id}
                      type="button"
                      aria-label={`${humanizeProfile(sess.profile)} (${sess.profile})`}
                      onClick={() => handleSelectSession(sess.id)}
                      className={`w-full text-left p-2.5 rounded-lg border text-xs transition-colors ${
                        active
                          ? 'border-potato-500 bg-potato-500/10'
                          : 'border-[var(--card-border)] hover:border-potato-400/50'
                      }`}
                    >
                      <div className="flex items-center justify-between gap-2">
                        <span className="font-semibold text-[var(--foreground)] truncate">
                          {humanizeProfile(sess.profile)}
                        </span>
                        <span
                          className={`shrink-0 rounded-full border px-1.5 py-0.5 text-[10px] font-medium ${statusPillClass(sess.status)}`}
                        >
                          {sess.status}
                        </span>
                      </div>
                      <div className="text-[11px] text-[var(--muted)] mt-1 flex flex-wrap items-center gap-x-1.5 gap-y-0.5">
                        <span>{formatShortTimestamp(sess.started_at)}</span>
                        {duration && (
                          <>
                            <span aria-hidden="true">·</span>
                            <span>{duration}</span>
                          </>
                        )}
                        {sess.analytics?.hr_bpm_est != null && (
                          <>
                            <span aria-hidden="true">·</span>
                            <span>~{sess.analytics.hr_bpm_est} bpm</span>
                          </>
                        )}
                        {steps && (
                          <>
                            <span aria-hidden="true">·</span>
                            <span>{steps}</span>
                          </>
                        )}
                        {sqi && (
                          <>
                            <span aria-hidden="true">·</span>
                            <span>{sqi}</span>
                          </>
                        )}
                      </div>
                    </button>
                  );
                })
              ) : (
                <p className="text-xs text-[var(--muted)]">No sessions match the current filter.</p>
              )}
            </div>
            {!showAllSessions && filteredSessions.length > MAX_VISIBLE_SESSIONS && (
              <button
                type="button"
                onClick={() => setShowAllSessions(true)}
                className="w-full rounded-lg border border-[var(--card-border)] px-3 py-1.5 text-xs font-medium text-[var(--muted)] transition-colors hover:border-potato-400/50 hover:text-[var(--foreground)]"
              >
                Show all ({filteredSessions.length})
              </button>
            )}
          </div>
        ) : (
          <p className="text-xs text-[var(--muted)]">No wearable sessions uploaded yet.</p>
        )}
      </div>
    </section>
  );
}
