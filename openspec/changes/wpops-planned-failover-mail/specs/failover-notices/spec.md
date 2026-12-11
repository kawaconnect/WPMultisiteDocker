# failover-notices

## ADDED Requirements

### Requirement: Planned is the default and is never e-mailed
`wpops failover apply` and `rollback` SHALL run as planned unless `--unplanned` (API `"mode": "unplanned"`) is given.
A planned run SHALL NOT record an event kind or a job kind that the bot e-mails.

#### Scenario: Planned switch-back in batches
- **WHEN** an operator runs `wpops failover rollback --sites <batch> --yes` several times without a mode flag
- **THEN** each run records one `failover.rolledback.planned` event, its job is `planned.failover.rollback`, and no
  mail is sent

### Requirement: One notice per unplanned invocation
An unplanned apply that switched sites SHALL record exactly one `failover.applied` event for all of its sites.

#### Scenario: Checker switches three sites
- **WHEN** the outage checker runs `wpops failover apply --sites a,b,c --to <node> --yes --unplanned`
- **THEN** one `failover.applied` event is recorded and one mail is sent

### Requirement: Failures are e-mailed once per window
A failed apply or rollback SHALL be e-mailed in either mode, at most once per key within
`notify.repeat_window_seconds`; repeats SHALL be recorded as `<kind>.repeat`.

#### Scenario: Two failing batches
- **WHEN** two rollback runs within six hours both fail
- **THEN** the first is e-mailed and the second is recorded as `failover.rolledback.repeat`

### Requirement: The primary's wp-cron is never silently left stopped
After a rollback with `failover.cron_follows_traffic`, the result SHALL list `primary_cron` per primary node and stack
with its sites, the command to run there and a status. The node SHALL start it through the primary's agent when a
channel is configured, and SHALL log a warning with the command for every entry that was not started.

#### Scenario: No channel to the primary
- **WHEN** no `failover.peer_agents.<node>.token_file` is configured
- **THEN** every entry has status `not_started`, the job log and stderr carry a `WARNING` with the command, and
  `primary_cron_pending` counts them

#### Scenario: Channel configured
- **WHEN** the token file is readable and the primary's agent answers `POST /v1/cron/start`
- **THEN** each stack's entry has status `started` or `failed` with the agent's error
