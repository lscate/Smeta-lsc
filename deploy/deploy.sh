#!/usr/bin/env bash
# Build the web locally, copy the code to the server, reinstall and reload pm2.
# The server's .env and runtime/ (the database) are never touched by this script.
#   DEPLOY_HOST=user@c.nio.design deploy/deploy.sh
set -euo pipefail
HOST="${DEPLOY_HOST:?set DEPLOY_HOST=user@host}"
DIR="${DEPLOY_DIR:-ai_catering}"
cd "$(dirname "$0")/.."

(cd v2/web && npm ci --silent && npm run build)
rsync -az --delete --filter="merge deploy/rsync-filter" ./ "$HOST:$DIR/"
ssh "$HOST" "cd $DIR && bash deploy/remote.sh"
