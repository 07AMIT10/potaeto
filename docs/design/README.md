# Foundational Designs

These are the current cross-module design documents. Module-specific designs
live in `modules/<id>/docs/` and are indexed from each module's `README.md`.

- [sentient-agent.md](sentient-agent.md) — kernel architecture: FastAPI core,
  static PWA, durable memory, approvals/sandboxing, research, hardware, voice,
  proactive workflows.
- [autonomous-swarms-and-background-pipelines.md](autonomous-swarms-and-background-pipelines.md)
  — subagent/swarm concepts, DAG background tasks, and workflow execution.
- [real-agent-tasks.md](real-agent-tasks.md) — durable task engine, leases,
  goal/DAG runs, artifacts, recovery.
- [expression-system.md](expression-system.md) — parser/rig pipeline for
  in-chat avatar expressions.
- [residual-hardening.md](residual-hardening.md) — approval/sandbox fallback,
  voice auth mode, firmware LED compatibility, and hardening rules.
- [adr-0001-modular-monorepo.md](adr-0001-modular-monorepo.md) — why the repo
  is organized as a modular monolith with a declarative module catalog and how boundaries are
  enforced.
