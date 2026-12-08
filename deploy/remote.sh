#!/usr/bin/env bash
# Runs on the server from the project directory (called by deploy.sh).
set -euo pipefail
cd "$(dirname "$0")/.."

test -f .env || { echo "Нет .env на сервере — см. docs/v2/10-deploy.md"; exit 1; }
chmod 600 .env
mkdir -p runtime && chmod 700 runtime
# The system python may be older than 3.11 (Ubuntu 20.04 has 3.8): uv brings its own
# interpreter into the user's home and touches nothing system-wide.
export PATH="$HOME/.local/bin:$PATH"
if [ ! -x .venv/bin/python ]; then
  command -v uv >/dev/null || curl -LsSf https://astral.sh/uv/install.sh | sh
  uv venv --python 3.11 .venv
fi
uv pip install -q --python .venv/bin/python -e .

pm2 startOrReload deploy/ecosystem.config.js --update-env
# No `pm2 save` here: the server runs other projects, and saving their current state is
# their owner's decision. Run it by hand once the list is right.
for _ in $(seq 30); do curl -fsS http://127.0.0.1:8900/api/health && echo && exit 0; sleep 1; done
echo "API не ответил за 30 с: pm2 logs catering-v2-api"; exit 1
