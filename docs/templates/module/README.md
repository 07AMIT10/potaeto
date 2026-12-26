# <Module Title>

<One paragraph: what capability this module owns and why it exists.>

## Owned surfaces

| Surface | Paths |
|---|---|
| Backend | `apps/orchestrator/app/modules/<id>/` (router prefix `/v1/<id>`) |
| Backend tests | `apps/orchestrator/tests/test_<id>_*.py` |
| Frontend | `src/modules/<id>/`, `src/app/<route>/` (if applicable) |
| Native / deploy | `<paths from module.toml, or "none">` |
| Docs | `modules/<id>/` |

Repository docs (from the copied module location): `docs/ARCHITECTURE.md` ·
`docs/PATTERNS.md` · `docs/MODULE_GUIDE.md` · `docs/MODULES.md`.

## Public API and types

### Backend (`app.modules.<id>`)

- `__init__.py` exports (`__all__`): `<list the public symbols other modules
  and the kernel may import; keep this surface minimal>`.
- HTTP endpoints (`<prefix>`): `<method path — purpose>`.
- Agent tools (`module.toml`/`tools.py`): `<tool name — opt-in flags>`.
- Lifecycle (`module.py` / `runtime.py`): `<configure/startup/shutdown work>`.

### Frontend (`src/modules/<id>/`)

- `<lib/api.ts — API client/types>`
- `<components — screens/components>`
- `<index.ts — public barrel for other modules, if depended on>`

## Key concepts

- `<invariant or core concept>`
- `<invariant or core concept>`

## Commands

```bash
python3 scripts/modules.py test <id>
(cd apps/orchestrator && uv run --extra dev pytest tests/test_<id>_*.py -q)
npx vitest run src/modules/<id>            # if frontend exists
python3 scripts/modules.py check
python3 scripts/check_boundaries.py
bash scripts/check-pii.sh
```

## Docs index

- [DESIGN.md](DESIGN.md) — architecture, data model, flows, invariants.
- [PATTERNS.md](PATTERNS.md) — module-specific patterns and pitfalls.
- [AGENTS.md](AGENTS.md) — how an agent should work in this module.
- `docs/` — dated designs, specs, plans, and runbooks for this module.
