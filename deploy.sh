#!/usr/bin/env bash
# deploy.sh <commit-sha>
#
# Deploys exactly the commit that passed CI to /srv/wowecon/app, then checks
# that the server answers. If anything fails, it goes back to the previous
# commit and restarts, so the old version keeps running.
#
# Runs as the `wowecon` user (via the self-hosted runner). The only thing it
# needs root for is restarting the service, allowed by /etc/sudoers.d/wowecon-deploy.
#
# Note on rollback: code is rolled back, migrations are not. Keep migrations
# additive (new tables/fields) and a rollback is safe; for destructive ones
# (dropping/renaming fields), deploy in two steps.

set -euo pipefail

SHA="${1:?usage: deploy.sh <commit-sha>}"
APP_DIR="${APP_DIR:-/srv/wowecon/app}"
SERVICE="wowecon"
HEALTH_URL="${HEALTH_URL:-http://localhost:8001/api/houses/}"
PY="$APP_DIR/.venv/bin/python"
PIP="$APP_DIR/.venv/bin/pip"

cd "$APP_DIR"
PREV="$(git rev-parse HEAD)"
echo "Deploying $SHA (currently on $PREV)"

restart() {
  sudo /usr/bin/systemctl restart "$SERVICE"
}

healthy() {
  # gunicorn needs a few seconds after a restart; try for ~30 s
  for _ in $(seq 1 15); do
    if curl -fsS -o /dev/null "$HEALTH_URL"; then
      return 0
    fi
    sleep 2
  done
  return 1
}

rollback() {
  echo "!! Deploy failed, rolling back to $PREV"
  git reset --hard "$PREV"
  "$PIP" install -q -r requirements.txt || true
  restart || true
  if healthy; then
    echo "Rolled back; $PREV is running again."
  else
    echo "!! Rollback did not come up healthy either. Check: journalctl -u $SERVICE -n 50"
  fi
  exit 1
}
trap rollback ERR

# Update the code. reset --hard leaves untracked files (.env, icons/, .venv/) alone.
git fetch --quiet origin
git reset --hard "$SHA"

"$PIP" install -q --upgrade pip
"$PIP" install -q -r requirements.txt
"$PY" manage.py migrate --noinput
"$PY" manage.py check --deploy --fail-level ERROR

restart
if ! healthy; then
  false   # triggers rollback via the ERR trap
fi

trap - ERR
echo "Deployed $SHA, server is healthy."