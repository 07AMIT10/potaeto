'use client';

/**
 * Minimal swarm status contract rendered by the tab. The drawer passes the
 * mapped `GET /v1/swarms/status` response; no placeholder values are added in
 * the component.
 */
export interface SwarmStatusView {
  max_concurrency: number;
  active_slots: number;
  available_slots?: number;
  subagents: Array<{ role: string; status: string; task_id?: string }>;
}

export interface SwarmsTabProps {
  status: SwarmStatusView | null;
  loading: boolean;
  error: string | null;
  onRefresh: () => void;
}

/** Static capability reference, not live status. */
const SUBAGENT_PROFILES = [
  {
    role: 'sub_research',
    icon: '🔬',
    accent: 'text-blue-400',
    turns: 'Max 6 turns',
    description: 'Rigorous scientific literature synthesis via Lens MCP, arXiv, and OpenAlex.',
    tools: 'lens_research, lens_fetch, academic_search',
  },
  {
    role: 'sub_coder',
    icon: '💻',
    accent: 'text-purple-400',
    turns: 'Max 6 turns',
    description: 'Isolated workspace refactoring with cryptographic approval checkpointing.',
    tools: 'read_workspace_file, write_workspace_file, run_command',
  },
  {
    role: 'sub_gardener',
    icon: '🌿',
    accent: 'text-emerald-400',
    turns: 'Max 4 turns',
    description: 'Autonomous memory graph consolidation, deduplication, and pruning.',
    tools: 'memory_search, memory_recall, memory_supersede',
  },
  {
    role: 'sub_actuator',
    icon: '⚡',
    accent: 'text-amber-400',
    turns: 'Max 4 turns',
    description: 'Deterministic hardware bus actuator and telemetry boundary validator.',
    tools: 'arduino_led, arduino_read, arduino_pattern',
  },
];

export function SwarmsTab({ status, loading, error, onRefresh }: SwarmsTabProps) {
  return (
    <div className="space-y-4 animate-fade-in" data-testid="swarms-tab-content">
      <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-2">
        <div>
          <h3 className="text-sm font-bold text-[var(--foreground)] flex items-center gap-2">
            <span>🐝</span> Swarm Coordinator & Long-Running Engine
          </h3>
          <p className="text-xs text-[var(--muted)]">
            Strict bounded host concurrency and lease-backed SQLite recovery.
          </p>
        </div>
        <button
          type="button"
          data-testid="swarm-refresh-btn"
          onClick={onRefresh}
          disabled={loading}
          className="text-xs text-potato-600 dark:text-potato-400 hover:underline"
        >
          {loading ? 'Refreshing…' : 'Refresh'}
        </button>
      </div>

      {error && (
        <div
          role="alert"
          data-testid="swarms-error"
          className="card p-3 text-xs border border-rose-300 dark:border-rose-900 bg-rose-500/10 text-rose-700 dark:text-rose-300"
        >
          ⚠️ {error}
        </div>
      )}

      {status ? (
        <>
          <div className="flex items-center justify-between">
            <h3 className="text-xs font-semibold uppercase tracking-wider text-[var(--muted)]">
              Live Slots
            </h3>
            <span className="text-xs font-mono px-2 py-0.5 rounded-full bg-blue-500/10 text-blue-400 border border-blue-500/20">
              Host Semaphore: {status.max_concurrency} slots
            </span>
          </div>

          <div className="card p-3.5 space-y-2 border border-[var(--card-border)]">
            <div className="flex items-center justify-between text-xs">
              <span className="font-semibold text-[var(--foreground)]">Active subagents</span>
              <span className="font-mono text-[var(--foreground)]" data-testid="swarm-slots">
                {status.active_slots} / {status.max_concurrency}
              </span>
            </div>
            <div className="space-y-2">
              {status.subagents.length > 0 ? (
                status.subagents.map((sub, index) => (
                  <div
                    key={`${sub.role}-${sub.task_id ?? index}`}
                    className="flex items-center justify-between text-xs border-t border-[var(--card-border)] pt-2"
                    data-testid={`swarm-subagent-${index}`}
                  >
                    <span className="font-mono text-[var(--foreground)]">{sub.role}</span>
                    <span className="text-[var(--muted)]">{sub.status}</span>
                    <span className="font-mono text-[10px] text-[var(--muted)]">
                      {sub.task_id ?? 'no task'}
                    </span>
                  </div>
                ))
              ) : (
                <div className="text-xs text-[var(--muted)] text-center py-1">
                  No subagents are running right now.
                </div>
              )}
            </div>
          </div>
        </>
      ) : (
        !loading && (
          <div className="card p-4 text-center text-xs text-[var(--muted)]">
            Swarm status unavailable.
          </div>
        )
      )}

      {/* Subagent Roster — static capability reference */}
      <div className="space-y-2">
        <h3 className="text-xs font-semibold uppercase tracking-wider text-[var(--muted)]">
          Profiles
        </h3>
        <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
          {SUBAGENT_PROFILES.map((profile) => (
            <div
              key={profile.role}
              className="card p-3 space-y-1.5 border border-[var(--card-border)]"
            >
              <div className="flex items-center justify-between">
                <span className="font-semibold text-xs text-[var(--foreground)] flex items-center gap-1.5">
                  {profile.icon} {profile.role}
                </span>
                <span className={`text-[10px] font-mono ${profile.accent}`}>{profile.turns}</span>
              </div>
              <p className="text-[11px] text-[var(--muted)]">{profile.description}</p>
              <div className="text-[10px] text-slate-400 font-mono">
                Tools: {profile.tools}
              </div>
            </div>
          ))}
        </div>
      </div>

      {/* Lease Engine Recovery Status */}
      <div className="card p-3.5 space-y-2 border border-slate-700 bg-slate-900/40">
        <div className="flex items-center justify-between text-xs">
          <span className="font-semibold text-[var(--foreground)] flex items-center gap-1.5">
            🛡️ Disconnect-Resilient SQLite Engine
          </span>
          <span
            className={`text-[10px] font-mono font-semibold ${
              status ? 'text-emerald-400' : 'text-[var(--muted)]'
            }`}
          >
            {status ? 'Reporting' : 'Unavailable'}
          </span>
        </div>
        <div className="grid grid-cols-3 gap-2 text-center pt-1 text-xs">
          <div className="p-2 rounded-lg bg-[var(--card)] border border-[var(--card-border)]">
            <div className="text-[10px] text-[var(--muted)]">Lease TTL</div>
            <div className="font-mono font-bold text-[var(--foreground)]">40s</div>
          </div>
          <div className="p-2 rounded-lg bg-[var(--card)] border border-[var(--card-border)]">
            <div className="text-[10px] text-[var(--muted)]">Heartbeat</div>
            <div className="font-mono font-bold text-[var(--foreground)]">10s</div>
          </div>
          <div className="p-2 rounded-lg bg-[var(--card)] border border-[var(--card-border)]">
            <div className="text-[10px] text-[var(--muted)]">Crash Recovery</div>
            <div className="font-mono font-bold text-emerald-400">Automatic</div>
          </div>
        </div>
      </div>
    </div>
  );
}
