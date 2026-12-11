# Failover notices: planned by default, one mail per unplanned invocation; rollback starts the primary's wp-cron

## Why

- Every `wpops failover apply` and `rollback` recorded `failover.applied` / `failover.rolledback` and ran as a job
  named `failover.<action>`. The bot e-mails both the event and every finished job whose kind starts with
  `failover`, so each `--sites` batch of an operator's switch-back sent two mails to the helpdesk, and every mail
  became a ticket. wpops had no notion of a planned move.
- With `failover.cron_follows_traffic`, a rollback stopped wp-cron on the failover node but nothing started the
  primary's wp-cron again, and nothing said so.

## What changes

- `failover apply|rollback` take `--planned` (default) or `--unplanned`; the agent API takes `"mode"`. Planned runs
  record one `<kind>.planned` event per invocation (never e-mailed). An unplanned apply that switched sites records
  one `failover.applied` event per invocation (one mail). Failures are e-mailed in both modes, once per key within
  `notify.repeat_window_seconds` (default six hours); repeats are recorded as `<kind>.repeat`.
- Job kinds become `<mode>.failover.<action>`, which the bot's job mail rule no longer matches.
- Rollback returns `primary_cron` (node, stack, sites, command, status). When this node has a channel to the
  primary's agent (`failover.peer_agents.<node>.token_file`, a root-only file; optional `url`), it calls the new
  `POST /v1/cron/start` there and reports `started` or `failed` per stack; otherwise `not_started`. Anything but
  `started` is a `WARNING` in the job log and on stderr, with the command to run on the primary.

## Out of scope

- Changes to the bot (its rules already ignore the new kinds).
- Provisioning a peer token on any node.

## Rollout

Deploy on both nodes (standby first), restart `wpops-agent`, check `wpops failover --help` shows
`--planned | --unplanned`. No failover is run to test it.
