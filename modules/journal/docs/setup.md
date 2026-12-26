# Journal setup checklist (user-executed)

This checklist covers the browser/account steps only a human account holder
can do (spec §8.2/§8.3/§10.9). Everything here uses **placeholders** — never
commit real client secrets, refresh tokens, access keys, endpoints, or key
material to this repository. Real-environment acceptance (§14.8–9) is gated
on completing this list; until then the nightly jobs run against
mocks/fakes and hold their queues.

Costs must stay at zero: use free tiers only, no card-required plans.

## 1. Dedicated Google account

- [ ] Create (or designate) a **dedicated journal Google account**. It owns
      the YouTube offload channel and nothing else.
- [ ] Enable 2-Step Verification on it and store the recovery details in your
      password manager.

## 2. YouTube Data API project + published OAuth consent screen

- [ ] In the Google Cloud console (signed in as the dedicated account):
  create/select a project, enable **YouTube Data API v3**.
- [ ] Configure the OAuth consent screen for this account and **Publish**
      it. Publishing avoids the 7-day refresh-token expiry of Testing mode.
- [ ] Create an OAuth 2.0 client (Desktop app type) for the project.
- [ ] Obtain a refresh token once, in your browser, using the OAuth client:
  use Google's OAuth 2.0 playground (or an equivalent one-off local flow)
  with your client id/secret, request the YouTube management scope for the
  dedicated account, approve as the dedicated account, and exchange the
  returned code for a refresh token. Copy the refresh token straight into
  the env file on the host (step 4) — do not paste it into any repo file,
  issue, or chat.

## 3. Free-tier offsite backup bucket (S3-compatible)

- [ ] Create a free-tier, no-card S3-compatible bucket dedicated to journal
      backups (verify the current free terms at signup time; the design
      requires zero running cost).
- [ ] Create an access key pair scoped to that bucket only.
- [ ] Note the bucket name, region, endpoint URL and keys as placeholders
      below; secrets go only into the env file (step 4).

## 4. Env file (mode 0600, beside existing secrets)

On the host, add these lines to the existing `0600` env file
(`/opt/potaeto/.env` in the deploy layout). Replace every `<...>` locally;
the committed repo must keep placeholders only:

```dotenv
POTAETO_JOURNAL_YT_CLIENT_ID=<oauth-client-id>
POTAETO_JOURNAL_YT_CLIENT_SECRET=<oauth-client-secret>
POTAETO_JOURNAL_YT_REFRESH_TOKEN=<oauth-refresh-token>
POTAETO_JOURNAL_BACKUP_BUCKET=<bucket-name>
POTAETO_JOURNAL_BACKUP_ENDPOINT_URL=https://<endpoint-host-placeholder>
POTAETO_JOURNAL_BACKUP_REGION=<free-tier-region-placeholder>
POTAETO_JOURNAL_BACKUP_ACCESS_KEY_ID=<access-key-id>
POTAETO_JOURNAL_BACKUP_SECRET_ACCESS_KEY=<secret-access-key>
POTAETO_JOURNAL_BACKUP_KEY_FILE=/opt/potaeto/data/journal-backup.key
```

- [ ] `chmod 600 /opt/potaeto/.env` and confirm ownership by the service user.

## 5. Backup encryption key

Generate a Fernet key into a `0600` file, then record a copy in your own
password manager (losing it makes offsite bundles unreadable):

```bash
(umask 077; /opt/potaeto/apps/orchestrator/.venv/bin/python -c \
  "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())" \
  > /opt/potaeto/data/journal-backup.key)
chmod 600 /opt/potaeto/data/journal-backup.key
```

- [ ] Copy the key into your password manager under a "Potaeto journal
      backup" entry. Never commit it.

## 6. Install dependencies and the nightly units

These are systemd **user** units (install as the user that owns the Potaeto
install). Enable linger for that user so the timers run at boot and while
nobody is logged in:

```bash
cd /opt/potaeto/apps/orchestrator
.venv/bin/pip install -e .   # or `uv sync`, per deploy/README.md conventions
mkdir -p ~/.config/systemd/user
cp /opt/potaeto/deploy/potaeto-journal-offload.* ~/.config/systemd/user/
cp /opt/potaeto/deploy/potaeto-journal-backup.* ~/.config/systemd/user/
sudo loginctl enable-linger "$USER"
systemctl --user daemon-reload
systemctl --user enable --now potaeto-journal-offload.timer potaeto-journal-backup.timer
```

Timers run nightly (`OnCalendar` + `RandomizedDelaySec`, `Persistent=true`):
offload at ~02:00, backup/tombstones/prune at ~03:00 local time.

## 7. Run the offload smoke test (acceptance step)

```bash
cd /opt/potaeto/apps/orchestrator
.venv/bin/python -m app.modules.journal.offload_smoke
```

Expected: it generates one tiny test video, uploads it with
`privacyStatus=private` set explicitly, verifies `processed` + `private`,
deletes it, and verifies it is gone — printing `PASS`. With no env config
it prints a pointer to this document instead of a traceback. The smoke
video is deleted by the tool; double-check the dedicated channel's video
list afterwards.

## 8. Revoke on suspicion

If anything looks wrong, assume the dedicated account's tokens are exposed:

- [ ] Revoke the OAuth grant (Google Account → Security → Third-party
      access), then re-run step 2 to mint a fresh refresh token.
- [ ] Delete/rotate the backup bucket access keys at the storage provider.
- [ ] Disable the timers while rotating:
      `systemctl --user disable --now potaeto-journal-offload.timer potaeto-journal-backup.timer`
- [ ] For the backup key: rotating it makes existing bundles unreadable
      with the new key — keep the old key until bundles are re-created,
      or accept losing the offsite copies (local + YouTube copies remain).

## Known accepted risks (stated plainly)

- YouTube transcodes: there is no bit-exact original download. Upload-early /
  delete-late keeps two independent copies for years; when local videos are
  finally pruned under disk pressure (§8.2 triggers), the YouTube rendition
  is the surviving video copy. Audio + transcripts survive offsite regardless.
- One dedicated account owns both offsite copies; mitigations are private
  uploads by explicit flag, bundle encryption, scoped keys, and step 8.
- Between a device clearing its copy (after backup verification) and the
  YouTube copy verifying, a host-disk death could lose that entry's video
  while its words and voice survive offsite (§8.3 residual risk).
