# Potaeto MCP deployment (blue/red, loopback only)

Read-only Potaeto context MCP server on the agent host. OpenCode on the
operator workstation uses stdio over a restricted SSH key; an optional HTTP
transport serves blue/red instances bound strictly to loopback.

## Topology

```text
operator workstation (OpenCode)
  | stdio over SSH (dedicated restricted key -> forced command)
  v
agent host: ~/potaeto-mcp/bin/run-stdio.sh -> ~/potaeto-mcp/blue
  |
  +-- blue HTTP 127.0.0.1:8020  (systemd user unit potaeto-mcp@blue)
  +-- red  HTTP 127.0.0.1:8021  (systemd user unit potaeto-mcp@red)
          |
          v read-only DatabaseAdapter
     ~/potaeto/data/{potaeto.db,telemetry.db,host.db,papers/papers.db}

~/potaeto-mcp/{releases,blue,red,bin,instances,venv}
```

- `blue` is production; `red` is the candidate slot. Both are symlinks to
  immutable `~/potaeto-mcp/releases/<sha>/` directories containing `app/`.
- Blue and red share the same SQLite files through the read-only database
  adapter. Neither instance writes Potaeto state, so sharing is safe. There is
  no scheduler or write path here: future write features must go through the
  core API, never through this MCP deployment.
- Both HTTP listeners bind only `127.0.0.1`. There is no Caddy/Tunnel route to
  MCP (the host's existing Caddy serves the unrelated web app and does not
  reference ports 8020/8021) and no LAN or public exposure.
- The stdio wrapper always resolves the `blue` symlink, so promoting blue
  updates both transports; existing sessions keep their process until the MCP
  client reconnects.

## Install (agent host)

1. Enable user lingering so the user units survive logout/reboot, then create
   the private layout (mode 700) and a Python 3.12 virtualenv. Do not reuse the
   core service virtualenv.

   ```bash
   loginctl enable-linger "$USER"
   umask 077
   install -d -m 0700 ~/potaeto-mcp ~/potaeto-mcp/releases \
     ~/potaeto-mcp/bin ~/potaeto-mcp/instances
   install -d -m 0755 ~/.config/systemd/user
   python3.12 -m venv ~/potaeto-mcp/venv
   ~/potaeto-mcp/venv/bin/pip install --upgrade pip
   ~/potaeto-mcp/venv/bin/pip install mcp==2.4.1
   # Alternatively install the orchestrator repo package into this venv.
   ```

2. Copy an `app/` release tree and point both slots at it initially.

   ```bash
   sha=<commit-sha>
   mkdir -p ~/potaeto-mcp/releases/"$sha"
   rsync -a apps/orchestrator/app/ ~/potaeto-mcp/releases/"$sha"/app/
   ln -sfn ~/potaeto-mcp/releases/"$sha" ~/potaeto-mcp/blue
   ln -sfn ~/potaeto-mcp/releases/"$sha" ~/potaeto-mcp/red
   install -m 0755 deploy/mcp/run-stdio.sh ~/potaeto-mcp/bin/run-stdio.sh
   install -m 0755 deploy/mcp/rollout.sh ~/potaeto-mcp/bin/rollout.sh
   ```

3. Create 0600 instance env files. Systemd `EnvironmentFile` does not expand
   `~`, so use your absolute home path in place of `/home/operator`.

   ```bash
   install -m 0600 /dev/null ~/potaeto-mcp/instances/blue.env
   install -m 0600 /dev/null ~/potaeto-mcp/instances/red.env
   ```

   `~/potaeto-mcp/instances/blue.env` (use port `8021` and role `red` in
   `red.env`; generate a fresh token per instance):

   ```dotenv
   POTAETO_MCP_ROLE=blue
   POTAETO_MCP_HOST=127.0.0.1
   POTAETO_MCP_PORT=8020
   POTAETO_MCP_TOKEN=<openssl rand -hex 32>
   POTAETO_MCP_ALLOWED_ORIGINS=
   POTAETO_USER_TZ=UTC
   POTAETO_DB_PATH=/home/operator/potaeto/data/potaeto.db
   POTAETO_TELEMETRY_DB_PATH=/home/operator/potaeto/data/telemetry.db
   POTAETO_HOST_DB_PATH=/home/operator/potaeto/data/host.db
   POTAETO_PAPERS_DB_PATH=/home/operator/potaeto/data/papers/papers.db
   ```

   Generate the token with `openssl rand -hex 32` and write it directly into
   the 0600 env file. Leave `POTAETO_MCP_ALLOWED_ORIGINS` empty to reject every
   request carrying an `Origin` header. Set `POTAETO_USER_TZ` to the operator's
   IANA timezone (date-only bounds in MCP tools use it; default is host zone).
   Never put tokens in git, the wrapper, command lines, or logs. The rollout
   script enforces mode 600, matching `POTAETO_MCP_ROLE`, and distinct blue/red
   ports.

4. Install and start the systemd user unit template.

   ```bash
   install -m 0644 deploy/mcp/potaeto-mcp@.service \
     ~/.config/systemd/user/potaeto-mcp@.service
   systemctl --user daemon-reload
   systemctl --user enable --now potaeto-mcp@blue potaeto-mcp@red
   ```

## Candidate rollout and rollback

Deploy a candidate to red first:

```bash
sha=<commit-sha>
mkdir -p ~/potaeto-mcp/releases/"$sha"
rsync -a apps/orchestrator/app/ ~/potaeto-mcp/releases/"$sha"/app/
~/potaeto-mcp/bin/rollout.sh red ~/potaeto-mcp/releases/"$sha"
```

From the operator workstation, open an SSH local-forward tunnel to red with
your normal operator SSH key (the restricted MCP key cannot forward ports) and
verify health, auth, and MCP tools:

```bash
ssh -N -L 18021:127.0.0.1:8021 agent-host
curl -fsS http://127.0.0.1:18021/healthz
curl -sS -o /dev/null -w '%{http_code}\n' http://127.0.0.1:18021/mcp
# Expect 401 without a bearer token; then exercise /mcp with the red token.
```

Run the MCP benchmark against red, confirm results and resource use, then
promote the same release to blue and re-verify through a tunnel to
`127.0.0.1:8020`:

```bash
~/potaeto-mcp/bin/rollout.sh blue ~/potaeto-mcp/releases/"$sha"
ssh -N -L 18020:127.0.0.1:8020 agent-host
curl -fsS http://127.0.0.1:18020/healthz
```

`rollout.sh` holds a per-role `flock`, requires the release directory to be
under `~/potaeto-mcp/releases/`, switches the role symlink atomically (`ln -s`
to a temporary name, then `mv -Tf`), restarts
`potaeto-mcp@<role>.service`, confirms the unit is active, polls loopback
`/healthz` for up to 15 seconds and requires `"status":"ok"`,
`"role":"<role>"`, and `"db_ok":true`, records the previous target in
`~/potaeto-mcp/.<role>.previous`, and restores the previous symlink (or
removes it if none existed) and restarts again when restart/health fails. Use
`--skip-health` only for setup/testing and `--base <dir>` for an alternate
layout.

Rollback a role:

```bash
~/potaeto-mcp/bin/rollout.sh blue --rollback
~/potaeto-mcp/bin/rollout.sh red --rollback
```

Rollback switches back to the previous target, restarts, and health-checks;
a successful rollback swaps the remembered pointer so repeating `--rollback`
toggles back. On a failed rollback, the current symlink is restored.

## SSH forced-command stdio (OpenCode)

1. On the operator workstation, generate a dedicated ed25519 key:

   ```bash
   ssh-keygen -t ed25519 -f ~/.ssh/id_ed25519_potaeto_mcp -C potaeto-mcp
   chmod 600 ~/.ssh/id_ed25519_potaeto_mcp
   ```

   The `run-stdio.sh` wrapper ignores caller `POTAETO_*` environment overrides
   and fixes role `blue`, its install base, and data paths under
   `$HOME/potaeto/data`; promote code through the `blue` symlink and reconnect
   OpenCode to pick up a new release. Test red candidates via the HTTP tunnel
   and the operator's normal SSH key.

2. On the agent host, add the public key to `~/.ssh/authorized_keys` with a
   forced command (replace the placeholder home path if the account differs,
   and paste the public key on one line):

   ```text
   restrict,command="/home/operator/potaeto-mcp/bin/run-stdio.sh" ssh-ed25519 <public-key> potaeto-mcp
   ```

   `restrict` disables shell, PTY, port forwarding, agent forwarding, X11,
   and user rc; the forced command means any SSH command, including `id`,
   only starts the read-only MCP stdio wrapper. Keep `authorized_keys` and the
   private key at mode 600.

3. Configure OpenCode global `~/.config/opencode/opencode.jsonc` (use
   absolute paths; add `StrictHostKeyChecking=yes` once the host key is known):

   ```jsonc
   {
     "$schema": "https://opencode.ai/config.json",
     "mcp": {
       "servers": {
         "potaeto": {
           "type": "local",
           "command": [
             "ssh",
             "-i", "/home/operator/.ssh/id_ed25519_potaeto_mcp",
             "-o", "IdentitiesOnly=yes",
             "-o", "BatchMode=yes",
             "-o", "StrictHostKeyChecking=yes",
             "-T",
             "-o", "LogLevel=ERROR",
             "agent-host"
           ],
           "cwd": "/home/operator",
           "pool": true
         }
       }
     }
   }
   ```

   `cwd` and `pool` are optional; `cwd` pins a shared local connection and
   `pool: true` shares it across directories. OpenCode defaults to Code Mode,
   so the server's tools are exposed under `tools.potaeto.*` (for example
   `tools.potaeto.search` and `tools.potaeto.recall`). After promoting a new
   blue release, reload OpenCode or start a new session so pooled stdio
   processes respawn from the new symlink target.

## Rotation and revocation

- **Rotate an HTTP bearer token:** generate a new 32-byte hex token, update the
  role's 0600 env file, run `systemctl --user restart potaeto-mcp@<role>`,
  verify `/healthz`, then update any tunnel client's header. There is no
  dual-token overlap window.
- **Rotate the SSH MCP key:** generate a new dedicated key on the workstation,
  append a second `restrict,command=...` line to `authorized_keys` (mode 600),
  update the OpenCode command to the new private key, verify a new session,
  then remove the old line.
- **Revoke the SSH MCP key:** remove its line from `authorized_keys`; existing
  stdio processes terminate when closed. Revoke/disable the HTTP units with
  `systemctl --user disable --now potaeto-mcp@blue potaeto-mcp@red` if needed.

## Security verification checklist

- **Loopback only:** `ss -ltnp | grep -E ':8020|:8021'` shows listeners on
  `127.0.0.1` only, never a wildcard or LAN address.
- **Health:** `curl -fsS http://127.0.0.1:8020/healthz` and the red port return
  HTTP 200 with JSON `"status":"ok"`, matching `"role"`, and `"db_ok":true`.
  `/healthz` needs no bearer token but still validates Host and any Origin
  header; unknown Host returns 421 and unapproved Origin returns 403.
- **Auth:** `/mcp` without a bearer token returns 401; a wrong token also
  returns 401.
- **Origin:** a request with a non-allowlisted `Origin` header returns 403,
  and no CORS `Access-Control-Allow-Origin` header is returned.
- **Restricted SSH key:** `ssh -i ~/.ssh/id_ed25519_potaeto_mcp \
  -o IdentitiesOnly=yes -o BatchMode=yes -T agent-host id` must not print a
  shell uid; it enters MCP JSON output and fails as a shell command. Port
  forwarding with this key must also fail.
- **Permissions:** base/instances directories are 700; instance env files
  (including tokens), the SSH private key, and `authorized_keys` are mode 600;
  the wrapper and rollout scripts are 755. The unit uses
  `InaccessiblePaths=%h/.ssh %h/potaeto-mcp/instances` so the MCP process
  cannot read its own tokens or SSH keys even though it runs in the user home.
- **No secret leakage:** tokens never appear in `ps`, systemd logs, rollout
  output, or repository files; `rollout.sh` parses only `POTAETO_MCP_PORT`
  from the env file without sourcing it.
- **Read-only data:** the unit runs with `ProtectHome=read-only`,
  `ProtectSystem=strict`, `NoNewPrivileges=true`, and a read-only SQLite
  adapter. Verify the database files are not modified by MCP traffic, and
  keep any future write path in the core API rather than here.
