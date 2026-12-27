# MNT-020 — Nebula Sync source reconciliation

This is a source-only adoption of the reinstated, existing deployment on
`svr-odin` (not a new Pi-hole installation). The two native Pi-hole replicas
are `svc-pihole` and `hml-pihole`. No additional Pi-hole hosts or retired
Forseti are eligible.

## What the source manages

- The captured official Nebula Sync image, pinned to its approved index digest,
  with local ARM64 identity verification and no pull.
- Two one-target Compose definitions, installed at the existing
  `/opt/docker/nebula-sync-wp01/reinstatement{,-hml}` paths.
- DNS synchronization limited to local hosts and CNAME records; no full
  synchronization, Gravity regeneration, filtering-policy or instance setting
  changes.
- The operator-supplied live `routine.py`, copied without functional changes.
- Public, independently verified node CAs. Each worker trust bundle contains
  just the Odin CA and its intended replica CA. Private keys and native
  certificates remain where they already exist.
- Existing credentials through the role's Vault variables, written to separate
  protected files. No credentials are committed. Existing credentials and
  webhook values must match the rendered values before any reconciliation.
- The already active 30-minute job and 08:00 local-time daily reporting-only job,
  represented by the approved cron definition. The role verifies the existing
  schedule; it does **not** activate a missing or disabled schedule.

The old normal and daily Compose synchronization definitions are superseded.
The daily execution is now the same routine in reporting-only mode, **not**
another Nebula Sync worker. Historical monthly log jobs and old on-host
deployment files are left alone. The new routine's protected logs, status,
receipts, worker recovery records and HOLD file are not replaced or cleared.

## Repository application and local validation

Review the patch before applying it; the base was commit `f4fadf9`.
Apply it in the local Ansible repository, not directly in production.
The full Pi-hole role contains unrelated installation and Gravity tasks.
**Never use the full role to apply this maintenance update.**

The dedicated playbook is `playbooks/maintenance/nebula-sync.yml`.
From the Ansible repository root on a controller with Ansible installed:

```sh
ansible-playbook playbooks/maintenance/nebula-sync.yml --syntax-check
```

Use your usual Vault password option if your installation requires it.
Syntax checking does not execute the playbook. With no extra variables the
playbook deliberately makes no deployment changes; check mode only checks
inventory authorization when the apply flag is specified, and does not stage
files or invoke the reconciler.

## Future separately authorized application — not authorized by this patch

The following is documented for an eventual authorized deployment, not an
instruction to run it now:

```sh
ansible-playbook playbooks/maintenance/nebula-sync.yml \
  --limit svr-odin \
  -e nebula_sync_apply=true \
  --ask-vault-pass
```

Use the existing Vault password configuration instead of `--ask-vault-pass`
if appropriate. If node passwords differ, the optional Vault variables
`nebula_sync_odin_password`, `nebula_sync_svc_password`,
`nebula_sync_hml_password` override the default `pihole_web_password`.
Similarly, set encrypted `nebula_sync_discord_success_url` and
`nebula_sync_discord_failure_url` only if actual currently approved webhook
values differ from the shared `discord_webhook_url`. Never supply real secrets
on the command line or in plaintext inventory.

The reconciler stages candidate artifacts privately, verifies the already
commissioned topology and protected files, obtains the same existing
`/tmp/nebula-sync.lock` without truncating it, refuses an operator HOLD or
unexpected active legacy cron/worker, checks the existing deployment manifest
and validates candidate Compose without invoking it. It refuses missing
commissioned paths, unapproved credential differences or a changed schedule.
The actual transfer happens under the lock, with protected backups of changed
files. The manifest is generated on Odin, not committed, and installed last.
On a reconciliation error, the helper attempts exact file-specific rollback;
failed rollback sets HOLD. No sync or notification is invoked by the role.
After an authorized apply, verify the routine's next normally scheduled
execution (and 08:00 report); do not manufacture DNS drift.

## Scope and verification limits

The Compose YAML is a source candidate built from the approved scope, captured
image, secret files, scoped trust bundle and native endpoints; exact deployed
Compose bytes were not supplied. Before authorizing live application, compare
its resolved configuration against the presently working Compose definitions,
including the network mode and trust mount destinations, without printing
credentials. Do not treat local patch validation as ARM64 runtime testing.

The routine is preserved rather than rewritten; it checks the accepted leaf
pins and minimum record counts, and Discord reports use an identified HTTP client and require a confirmed message
response. The daily receipt is created only after confirmed delivery, under a
report-only lock. A failed report can be retried explicitly; no automatic
additional daily invocation is scheduled. Certificate expiry/renewal and pin updates need
separate maintenance; this role does not generate or activate certificates.
The previous constrained worker redirect risk remains accepted as documented.
This is not a bare-metal bootstrap, production restore test or authority to
change the already approved schedule.
