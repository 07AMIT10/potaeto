'use client';

import { useState } from 'react';
import Link from 'next/link';
import type { MonitorStatus, TaskSummary, TelemetryData } from '@/lib/core/types';
import {
  artifactCountLabel,
  formatTaskAge,
  isTaskLive,
  taskDisplayName,
  taskSegment,
  taskStatusChipClass,
  taskStatusDotClass,
  taskStatusLabel,
  type TaskSegmentKey,
} from '../taskFormat';

/** Mirrors the core's CPU temperature alert thresholds (alerts.py). */
export const CORE_TEMP_CRITICAL_C = 82;
export const CORE_TEMP_WARM_C = 75;

type TempStatus = 'critical' | 'warm' | 'normal' | 'unavailable';

/**
 * Derive the core temperature label from the reading instead of assuming a
 * healthy host. A missing reading is unavailable, not "Normal".
 */
export function coreTempStatus(temperatureC: number | null | undefined): {
  status: TempStatus;
  label: string;
} {
  if (temperatureC === null || temperatureC === undefined || !Number.isFinite(temperatureC)) {
    return { status: 'unavailable', label: 'Unavailable' };
  }
  if (temperatureC >= CORE_TEMP_CRITICAL_C) return { status: 'critical', label: 'Critical' };
  if (temperatureC >= CORE_TEMP_WARM_C) return { status: 'warm', label: 'Warm' };
  return { status: 'normal', label: 'Normal' };
}

const TEMP_STATUS_CLASS: Record<TempStatus, string> = {
  critical: 'text-rose-600 dark:text-rose-400',
  warm: 'text-amber-600 dark:text-amber-400',
  normal: 'text-emerald-600 dark:text-emerald-400',
  unavailable: 'text-[var(--muted)]',
};

export interface VitalsTabProps {
  monitorStatus: MonitorStatus | null;
  tasks: TaskSummary[];
  tasksLoading: boolean;
  tasksError: string | null;
  telemetry: TelemetryData | null;
  loading: boolean;
  error: string | null;
  approvalsResolving: Record<string, boolean>;
  onRefresh: () => void;
  onResolveApproval: (approvalId: string, decision: 'approved' | 'rejected') => void;
  /** Open the detail sheet for a task row. */
  onOpenTask: (task: TaskSummary) => void;
}

const TASK_SEGMENTS: Array<{
  key: TaskSegmentKey;
  label: string;
  empty: string;
}> = [
  { key: 'needs', label: 'Needs you', empty: 'Nothing needs you.' },
  { key: 'running', label: 'Running', empty: 'No tasks running.' },
  { key: 'done', label: 'Done', empty: 'No finished tasks yet.' },
];

export function VitalsTab({
  monitorStatus,
  tasks,
  tasksLoading,
  tasksError,
  telemetry,
  loading,
  error,
  approvalsResolving,
  onRefresh,
  onResolveApproval,
  onOpenTask,
}: VitalsTabProps) {
  const [segment, setSegment] = useState<TaskSegmentKey>('running');
  const tempStatus = coreTempStatus(monitorStatus?.temperature_c);
  const counts: Record<TaskSegmentKey, number> = { needs: 0, running: 0, done: 0 };
  for (const task of tasks) counts[taskSegment(task.status)] += 1;
  const visibleTasks = tasks.filter((task) => taskSegment(task.status) === segment);
  const activeSegment = TASK_SEGMENTS.find((item) => item.key === segment) ?? TASK_SEGMENTS[1];

  return (
    <div className="space-y-6 animate-fade-in" data-testid="vitals-tab-content">
      {error && (
        <div
          role="alert"
          data-testid="vitals-error"
          className="card p-3 text-xs border border-rose-300 dark:border-rose-900 bg-rose-500/10 text-rose-700 dark:text-rose-300"
        >
          ⚠️ {error}
        </div>
      )}

      {/* Vitals Summary Card */}
      <div className="card p-4 space-y-3 bg-potato-500/5 border-potato-200 dark:border-potato-800">
        <div className="flex items-center justify-between">
          <span className="text-xs font-semibold uppercase tracking-wider text-[var(--muted)]">
            Host Vitals
          </span>
          <div className="flex items-center gap-3">
            <Link
              href="/patterns"
              className="text-xs text-potato-600 dark:text-potato-400 hover:underline"
            >
              Patterns
            </Link>
            <button
              type="button"
              onClick={onRefresh}
              disabled={loading}
              className="text-xs text-potato-600 dark:text-potato-400 hover:underline flex items-center gap-1"
            >
              <svg
                className={`w-3.5 h-3.5 ${loading ? 'animate-spin' : ''}`}
                fill="none"
                stroke="currentColor"
                viewBox="0 0 24 24"
              >
                <path
                  strokeLinecap="round"
                  strokeLinejoin="round"
                  strokeWidth={2}
                  d="M4 4v5h.582m15.356 2A8.001 8.001 0 004.582 9m0 0H9m11 11v-5h-.581m0 0a8.003 8.003 0 01-15.357-2m15.357 2H15"
                />
              </svg>
              Refresh
            </button>
          </div>
        </div>

        <div className="grid grid-cols-3 gap-2 sm:gap-3 text-center">
          {/* CPU */}
          <div className="p-2 sm:p-3 rounded-xl bg-[var(--card)] border border-[var(--card-border)]" data-testid="cpu-stat">
            <div className="text-xs text-[var(--muted)] mb-1">CPU Load</div>
            <div className="text-lg font-bold font-mono text-[var(--foreground)]">
              {monitorStatus ? `${monitorStatus.cpu_pct}%` : '...'}
            </div>
            <div className="w-full bg-black/10 dark:bg-white/10 h-1.5 rounded-full mt-2 overflow-hidden">
              <div
                className="bg-potato-500 h-full rounded-full transition-all duration-500"
                style={{ width: `${Math.min(100, Math.max(5, monitorStatus?.cpu_pct ?? 10))}%` }}
              />
            </div>
          </div>

          {/* RAM */}
          <div className="p-2 sm:p-3 rounded-xl bg-[var(--card)] border border-[var(--card-border)]" data-testid="memory-stat">
            <div className="text-xs text-[var(--muted)] mb-1">Memory RSS</div>
            <div className="text-lg font-bold font-mono text-[var(--foreground)]">
              {monitorStatus ? `${monitorStatus.memory_rss_mb} MB` : '...'}
            </div>
            <div className="w-full bg-black/10 dark:bg-white/10 h-1.5 rounded-full mt-2 overflow-hidden">
              <div
                className="bg-blue-500 h-full rounded-full transition-all duration-500"
                style={{
                  width: `${Math.min(100, ((monitorStatus?.memory_rss_mb ?? 120) / 1024) * 100)}%`,
                }}
              />
            </div>
          </div>

          {/* Temp */}
          <div className="p-2 sm:p-3 rounded-xl bg-[var(--card)] border border-[var(--card-border)]" data-testid="temp-stat">
            <div className="text-xs text-[var(--muted)] mb-1">Core Temp</div>
            <div className="text-lg font-bold font-mono text-[var(--foreground)]">
              {monitorStatus?.temperature_c !== null && monitorStatus?.temperature_c !== undefined
                ? `${monitorStatus.temperature_c}°C`
                : '—'}
            </div>
            <div
              data-testid="temp-status"
              className={`text-[10px] font-semibold mt-1 ${TEMP_STATUS_CLASS[tempStatus.status]}`}
            >
              {tempStatus.label}
            </div>
          </div>
        </div>
      </div>

      {/* Background Tasks */}
      <div className="space-y-3">
        <div className="flex items-center justify-between gap-2">
          <h3 className="text-xs font-semibold uppercase tracking-wider text-[var(--muted)]">
            Background Tasks
          </h3>
          <span className="text-xs text-[var(--muted)] font-mono">
            {tasks.length} total
          </span>
        </div>

        <div
          role="group"
          aria-label="Task history filter"
          data-testid="task-segments"
          className="grid grid-cols-3 gap-1 p-1 rounded-xl bg-black/5 dark:bg-white/5"
        >
          {TASK_SEGMENTS.map((item) => {
            const selected = segment === item.key;
            return (
              <button
                key={item.key}
                type="button"
                aria-pressed={selected}
                data-testid={`task-segment-${item.key}`}
                onClick={() => setSegment(item.key)}
                className={`min-w-0 rounded-lg px-1 py-1.5 text-[11px] font-semibold transition-colors ${
                  selected
                    ? 'bg-[var(--card)] text-[var(--foreground)] shadow-sm'
                    : 'text-[var(--muted)] hover:text-[var(--foreground)]'
                }`}
              >
                <span className="truncate">{item.label}</span>{' '}
                <span
                  data-testid={`task-segment-count-${item.key}`}
                  className="font-mono text-[10px] opacity-70"
                >
                  {counts[item.key]}
                </span>
              </button>
            );
          })}
        </div>

        {tasksError && (
          <div
            role="alert"
            data-testid="tasks-error"
            className="card p-3 text-xs border border-rose-300 dark:border-rose-900 bg-rose-500/10 text-rose-700 dark:text-rose-300"
          >
            ⚠️ {tasksError}
          </div>
        )}

        <div className="space-y-2">
          {tasksLoading && tasks.length === 0 ? (
            <div className="card p-4 text-center text-xs text-[var(--muted)]">
              Loading tasks…
            </div>
          ) : visibleTasks.length > 0 ? (
            visibleTasks.map((task) => {
              const name = taskDisplayName(task);
              const title = task.title?.trim();
              const profile = task.profile?.trim();
              const age = formatTaskAge(
                task.started_at ?? task.created_at ?? task.finished_at ?? task.completed_at
              );
              const live = isTaskLive(task.status);
              const progress = task.progress ?? 0;
              const artifactCount = task.artifact_count ?? 0;
              return (
                <button
                  key={task.id}
                  type="button"
                  data-testid={`task-row-${task.id}`}
                  onClick={() => onOpenTask(task)}
                  className="card w-full min-w-0 overflow-hidden p-3 text-left space-y-2 border-l-4 border-l-potato-500 hover:bg-black/[0.02] dark:hover:bg-white/[0.03] transition-colors"
                >
                  <span className="flex items-start justify-between gap-2">
                    <span className="min-w-0 flex-1">
                      <span className="block break-words text-xs font-semibold text-[var(--foreground)]">
                        {name}
                      </span>
                      {title && title !== name && (
                        <span className="mt-0.5 block break-words text-[10px] text-[var(--muted)]">
                          {title}
                        </span>
                      )}
                    </span>
                    <span
                      data-testid={`task-status-${task.id}`}
                      className={`inline-flex shrink-0 items-center gap-1 rounded px-1.5 py-0.5 text-[10px] font-semibold ${taskStatusChipClass(task.status)}`}
                    >
                      <span
                        aria-hidden="true"
                        data-testid={`task-status-dot-${task.id}`}
                        className={`h-1.5 w-1.5 rounded-full ${taskStatusDotClass(task.status)}`}
                      />
                      {taskStatusLabel(task.status)}
                    </span>
                  </span>

                  <span className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1 text-[10px] text-[var(--muted)]">
                    {profile && (
                      <span
                        data-testid={`task-profile-${task.id}`}
                        className="inline-flex items-center rounded-full border border-[var(--card-border)] bg-black/5 px-1.5 py-0.5 font-mono font-semibold text-[var(--foreground)] dark:bg-white/10"
                      >
                        {profile}
                      </span>
                    )}
                    {age && (
                      <span data-testid={`task-age-${task.id}`} className="font-mono">
                        {age}
                      </span>
                    )}
                    <span data-testid={`task-artifacts-${task.id}`} className="font-mono">
                      {artifactCountLabel(artifactCount)}
                    </span>
                    {live && (
                      <span className="font-mono font-bold text-potato-600 dark:text-potato-400">
                        {progress}%
                      </span>
                    )}
                  </span>

                  {live && (
                    <span className="block h-1 w-full overflow-hidden rounded-full bg-black/10 dark:bg-white/10">
                      <span
                        className="block h-full rounded-full bg-potato-500 transition-all duration-300"
                        style={{ width: `${Math.min(100, Math.max(0, progress))}%` }}
                      />
                    </span>
                  )}

                  {task.error && (
                    <span className="block break-words text-[10px] text-rose-600 dark:text-rose-400">
                      {task.error}
                    </span>
                  )}
                </button>
              );
            })
          ) : !tasksError ? (
            <div
              data-testid="tasks-empty"
              className="card p-4 text-center text-xs text-[var(--muted)]"
            >
              {activeSegment.empty}
            </div>
          ) : null}
        </div>
      </div>

      {/* Scheduled Timers */}
      <div className="space-y-3">
        <div className="flex items-center justify-between">
          <h3 className="text-xs font-semibold uppercase tracking-wider text-[var(--muted)]">
            Scheduled Timers & Cron Jobs
          </h3>
          <span className="text-xs text-[var(--muted)] font-mono">
            {monitorStatus?.scheduled_timers?.length ?? 0} configured
          </span>
        </div>

        <div className="space-y-2">
          {monitorStatus?.scheduled_timers && monitorStatus.scheduled_timers.length > 0 ? (
            monitorStatus.scheduled_timers.map((timer) => {
              const timerEnabled = timer.enabled === true;
              return (
                <div
                  key={timer.id}
                  className="card p-3 flex items-center justify-between text-xs"
                  data-testid={`timer-${timer.id}`}
                >
                  <div>
                    <div className="font-medium text-[var(--foreground)]">{timer.name}</div>
                    <div className="text-[11px] font-mono text-[var(--muted)]">
                      Schedule: {timer.schedule}
                    </div>
                  </div>
                  <div className="text-right">
                    <span
                      data-testid={`timer-state-${timer.id}`}
                      className={`inline-flex items-center px-2 py-0.5 rounded text-[10px] font-semibold ${
                        timerEnabled
                          ? 'bg-blue-100 text-blue-800 dark:bg-blue-950 dark:text-blue-300'
                          : 'bg-black/5 text-[var(--muted)] dark:bg-white/10'
                      }`}
                    >
                      {timerEnabled ? 'Active' : 'Disabled'}
                    </span>
                    {timer.next_run && timerEnabled && (
                      <div className="text-[10px] text-[var(--muted)] mt-0.5">
                        Next: {timer.next_run}
                      </div>
                    )}
                  </div>
                </div>
              );
            })
          ) : error && !monitorStatus ? null : (
            <div className="card p-4 text-center text-xs text-[var(--muted)]">
              No cron timers scheduled.
            </div>
          )}
        </div>
      </div>

      {/* Pending Tool Approvals */}
      <div className="space-y-3">
        <div className="flex items-center justify-between">
          <h3 className="text-xs font-semibold uppercase tracking-wider text-[var(--muted)]">
            Pending Approvals
          </h3>
          <span className="text-xs text-[var(--muted)] font-mono">
            {monitorStatus?.pending_approvals?.length ?? 0} pending
          </span>
        </div>

        <div className="space-y-2">
          {monitorStatus?.pending_approvals && monitorStatus.pending_approvals.length > 0 ? (
            monitorStatus.pending_approvals.map((apprv) => {
              const isResolving = approvalsResolving[apprv.id] ?? false;
              return (
                <div
                  key={apprv.id}
                  className="card p-3.5 space-y-2.5 border-l-4 border-l-amber-500 bg-amber-500/5"
                  data-testid={`pending-approval-${apprv.id}`}
                >
                  <div className="flex items-center justify-between">
                    <span className="font-semibold text-xs text-[var(--foreground)] font-mono">
                      🔒 {apprv.tool_name}
                    </span>
                    <span className="text-[10px] text-amber-700 dark:text-amber-300 font-medium">
                      Awaiting Approval
                    </span>
                  </div>
                  <pre className="text-[11px] bg-black/5 dark:bg-black/30 p-2 rounded overflow-x-auto font-mono text-[var(--muted)]">
                    {JSON.stringify(apprv.arguments ?? {}, null, 2)}
                  </pre>
                  <div className="flex items-center justify-end gap-2 pt-1">
                    <button
                      type="button"
                      disabled={isResolving}
                      onClick={() => onResolveApproval(apprv.id, 'rejected')}
                      className="px-3 py-1 rounded-lg text-xs font-medium text-rose-600 hover:bg-rose-50 dark:hover:bg-rose-950/40 border border-rose-200 dark:border-rose-900 transition-colors"
                    >
                      Reject
                    </button>
                    <button
                      type="button"
                      disabled={isResolving}
                      onClick={() => onResolveApproval(apprv.id, 'approved')}
                      className="px-3 py-1 rounded-lg text-xs font-semibold bg-potato-500 text-white hover:bg-potato-600 shadow-sm transition-all"
                    >
                      Approve
                    </button>
                  </div>
                </div>
              );
            })
          ) : error && !monitorStatus ? null : (
            <div className="card p-4 text-center text-xs text-[var(--muted)]">
              No approvals currently pending. Autonomous agent running cleanly.
            </div>
          )}
        </div>
      </div>

      {/* Hardware Telemetry Card */}
      <div className="card p-3.5 space-y-2 border border-[var(--card-border)]">
        <div className="flex items-center justify-between text-xs">
          <span className="font-semibold text-[var(--foreground)] flex items-center gap-1.5">
            🔌 Arduino BLE Telemetry
          </span>
          <span
            className={`px-2 py-0.5 rounded text-[10px] font-semibold ${
              telemetry?.connected
                ? 'bg-emerald-100 text-emerald-800 dark:bg-emerald-950 dark:text-emerald-300'
                : 'bg-amber-100 text-amber-800 dark:bg-amber-950 dark:text-amber-300'
            }`}
          >
            {telemetry?.connected ? 'Connected' : 'Offline / Mock'}
          </span>
        </div>
        <div className="grid grid-cols-2 gap-2 text-xs text-[var(--muted)] pt-1">
          <div>
            Temp:{' '}
            <span className="font-mono text-[var(--foreground)] font-semibold">
              {telemetry?.temperature !== null && telemetry?.temperature !== undefined
                ? `${telemetry.temperature}°C`
                : 'N/A'}
            </span>
          </div>
          <div>
            Humidity:{' '}
            <span className="font-mono text-[var(--foreground)] font-semibold">
              {telemetry?.humidity !== null && telemetry?.humidity !== undefined
                ? `${telemetry.humidity}%`
                : 'N/A'}
            </span>
          </div>
          <div>
            Pressure:{' '}
            <span className="font-mono text-[var(--foreground)] font-semibold">
              {telemetry?.pressure !== null && telemetry?.pressure !== undefined
                ? `${telemetry.pressure} hPa`
                : 'N/A'}
            </span>
          </div>
          <div>
            Ambient Light:{' '}
            <span className="font-mono text-[var(--foreground)] font-semibold">
              {telemetry?.light !== null && telemetry?.light !== undefined
                ? `${telemetry.light} counts`
                : 'N/A'}
            </span>
          </div>
          {telemetry?.color_hex && (
            <div className="flex items-center gap-1.5">
              Color:
              <span
                className="w-3.5 h-3.5 rounded-full border border-black/20 dark:border-white/20 inline-block shrink-0"
                style={{ backgroundColor: telemetry.color_hex }}
                title={telemetry.color_name || telemetry.color_hex}
              />
              <span className="font-mono text-[var(--foreground)] font-semibold text-[11px]">
                {telemetry.color_hex}
              </span>
            </div>
          )}
          {telemetry?.sound !== null && telemetry?.sound !== undefined && (
            <div>
              Sound RMS:{' '}
              <span className="font-mono text-[var(--foreground)] font-semibold">
                {telemetry.sound}
              </span>
            </div>
          )}
          {telemetry?.proximity !== null && telemetry?.proximity !== undefined && (
            <div>
              Proximity:{' '}
              <span className="font-mono text-[var(--foreground)] font-semibold">
                {telemetry.proximity}
              </span>
            </div>
          )}
          {telemetry?.robot_state && (
            <div>
              Robot State:{' '}
              <span className="font-mono text-emerald-600 dark:text-emerald-400 font-semibold">
                {telemetry.robot_state}
              </span>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
