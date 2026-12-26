# Modules

Each directory here is one feature module's catalog entry. It contains:

| File | Purpose |
|---|---|
| `module.toml` | Machine-checked manifest: id, title, status, order, backend/frontend deps, UI metadata/overlays, owned paths, test globs, docs |
| `README.md` | What the module owns, public APIs/surfaces, commands, docs index |
| `DESIGN.md` | Architecture, data model, flows, invariants, flags |
| `PATTERNS.md` | Module-specific implementation patterns, security rules, pitfalls |
| `AGENTS.md` | How an AI agent should read, work in, and verify this module |
| `docs/` | Dated designs, specs, runbooks, and historical plans for this module |

Start at [`../docs/MODULES.md`](../docs/MODULES.md) for the generated catalog and
dependency graph, [`../docs/ARCHITECTURE.md`](../docs/ARCHITECTURE.md) for the
module contract, or [`../docs/MODULE_GUIDE.md`](../docs/MODULE_GUIDE.md) to add
a module.

```bash
python3 scripts/modules.py list
python3 scripts/modules.py check
python3 scripts/modules.py test <module-id>
```

The backend code for module `<id>` is at
`apps/orchestrator/app/modules/<id>/`; its frontend slice (when present) is at
`src/modules/<id>/`; owned routes, native plugins, firmware, and deploy units
are listed in `module.toml` under `[paths]`.
