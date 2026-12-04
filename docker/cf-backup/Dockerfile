# Cloudflare DNS + tunnel config backup (scripts/cf-backup.sh), service
# cf-backup of the wpops tunnels project and of the legacy docker-compose.yml.
# Built once on the node; nothing is installed when the container starts.
# The scripts, config and backup folder are mounted at /app.
FROM alpine:3.25@sha256:69447917796609cfd4bc55d0e4989e311549510ca3c5ee4eb768e25dce5f78bc
RUN apk add --no-cache bash curl jq
WORKDIR /app
CMD ["/bin/sh", "-c", "while true; do bash /app/scripts/cf-backup.sh || true; sleep 21600; done"]
