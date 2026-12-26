# Operator Runbooks

Practical runbooks for people hosting Potaeto on their own hardware. Module-
specific operational notes live with their modules (`modules/<id>/docs/`), and
the general install/backup/rollback runbook is [`deploy/README.md`](../../deploy/README.md).

- [renderer-memory-protocol.md](renderer-memory-protocol.md) — Android
  WebView renderer memory behavior, measurement protocol, and recovery.
- [packaging.md](packaging.md) — packaging/release build layout and artifact
  conventions.

Related deployment assets live in [`deploy/`](../../deploy/), service units in
`deploy/*.service`/`*.timer`, and module-scoped units are listed in each
module's `module.toml` under `paths.deploy`.
