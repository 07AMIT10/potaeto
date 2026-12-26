# <Module Title> — Design

## Purpose and scope

<What problem this module solves and what is explicitly out of scope.>

## Architecture

<Backend packages/services/repositories, frontend slice, native surfaces.
Describe how requests/data flow through the module.>

## Data model

<Owned tables and migrations. Existing tables come from baseline migrations;
new schema changes live in `apps/orchestrator/app/modules/<id>/migrations/` and
are tracked per module in `module_migrations`. State ownership boundaries and
cross-module references.>

## API contract

<HTTP endpoints/auth/scoping, request/response shapes, errors, agent tools and
their opt-in flags, frontend public API/types.>

## Flows and invariants

- `<behavioral invariant tests must preserve>`
- `<ordering/idempotency/scoping/security invariant>`
- `<failure/degradation behavior>`

## Flags and configuration

<Environment variables/settings helpers/defaults, feature flags and kill
switches, background jobs/workers and their enablement conditions.>

## Dependencies and integration points

- Backend module deps (`depends_on`): `<ids + imported public symbols>`.
- Frontend module deps (`frontend_depends_on`): `<ids + public entry>`.
- Kernel/platform contracts used: `<files or APIs>`.
- External binaries/services/datasets: `<sidecars, optional binaries, hosts>`
  with graceful degradation behavior.

## Known limitations and follow-ups

- `<documented gap or future work>`
