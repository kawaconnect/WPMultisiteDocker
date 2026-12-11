# Tasks

- [x] 1. `--planned` / `--unplanned` (default planned) on the CLI, `"mode"` on the agent API
- [x] 2. One notice per invocation; planned runs record `<kind>.planned`; failures once per key and repeat window
- [x] 3. Job kinds `<mode>.failover.<action>`
- [x] 4. Rollback: `primary_cron` per primary stack, started through the primary's agent when a channel is configured, otherwise listed with the command; warnings in the job log and on stderr
- [x] 5. Agent `POST /v1/cron/start`
- [x] 6. Tests (mail mocked): planned apply and rollback send nothing; unplanned apply one mail per invocation; failures once per window; wp-cron started or listed; bot rules mirrored
- [x] 7. CHANGELOG, docs/wpops-design.md, version 0.2.14
- [ ] 8. Deploy on both nodes
