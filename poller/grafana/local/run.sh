#!/usr/bin/env bash
# Local Grafana for the BayMesh dashboard, reading AMP with your own AWS profile.
#
#   grafana/local/run.sh start     # http://127.0.0.1:3000 (anonymous viewer)
#   grafana/local/run.sh stop | status | logs
#
# - Binds to 127.0.0.1 only; no usage reporting or update checks.
# - AMP endpoint: $BAYMESH_AMP_ENDPOINT, else `terraform output`, else the value
#   saved by the last successful start.
# - AWS auth: the data source reads a named profile from ~/.aws:
#   $BAYMESH_AWS_PROFILE, else $AWS_PROFILE, else "default". Plugin processes don't inherit AWS_* env vars, so
#   it has to be a named profile; `aws login` and SSO profiles both work. When
#   the session lapses, panels error until you `aws login` again.
# - All state lives in grafana/local/data/ (gitignored).
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/../.." && pwd)"
DATA="$HERE/data"
PIDFILE="$DATA/grafana.pid"
LOG="$DATA/log/grafana.log"
PLUGIN=grafana-amazonprometheus-datasource
GRAFANA_HOME="${GRAFANA_HOME:-$(brew --prefix grafana 2>/dev/null || echo /opt/homebrew/opt/grafana)}"
GRAFANA_BIN="$GRAFANA_HOME/bin/grafana"
PORT="${BAYMESH_GRAFANA_PORT:-3000}"
AWS_PROFILE_NAME="${BAYMESH_AWS_PROFILE:-${AWS_PROFILE:-default}}"

running() { [[ -f "$PIDFILE" ]] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null; }

start() {
  if running; then echo "already running (pid $(cat "$PIDFILE")): http://127.0.0.1:$PORT"; return; fi
  [[ -x "$GRAFANA_BIN" ]] || { echo "grafana not found; run: brew install grafana" >&2; exit 1; }
  local aws_bin; aws_bin="$(command -v aws)" || { echo "aws CLI v2 not found" >&2; exit 1; }
  mkdir -p "$DATA"/{plugins,log,dashboards}
  chmod 700 "$DATA"

  local endpoint="${BAYMESH_AMP_ENDPOINT:-}"
  if [[ -z "$endpoint" ]]; then
    endpoint="$("${TERRAFORM:-terraform}" -chdir="$ROOT/terraform" output -raw amp_prometheus_endpoint 2>/dev/null)" \
      || endpoint="$(cat "$DATA/amp-endpoint" 2>/dev/null)" \
      || { echo "set BAYMESH_AMP_ENDPOINT (terraform output failed, no saved endpoint)" >&2; exit 1; }
  fi
  printf '%s' "$endpoint" > "$DATA/amp-endpoint"
  local region; region="$(sed -E 's#https://aps-workspaces\.([a-z0-9-]+)\.amazonaws\.com/.*#\1#' <<<"$endpoint")"

  if [[ ! -d "$DATA/plugins/$PLUGIN" ]]; then
    "$GRAFANA_BIN" cli --homepath "$GRAFANA_HOME/share/grafana" --pluginsDir "$DATA/plugins" plugins install "$PLUGIN"
  fi

  local user_cfg="${AWS_CONFIG_FILE:-$HOME/.aws/config}"
  # Fail early (and visibly) if the profile can't produce credentials.
  AWS_CONFIG_FILE="$user_cfg" "$aws_bin" configure export-credentials --profile "$AWS_PROFILE_NAME" --format process >/dev/null \
    || { echo "profile '$AWS_PROFILE_NAME' has no valid credentials; run: aws login --profile $AWS_PROFILE_NAME" >&2; exit 1; }

  [[ -f "$DATA/admin-password" ]] || { python3 -c 'import secrets; print(secrets.token_urlsafe(18))' > "$DATA/admin-password"; chmod 600 "$DATA/admin-password"; }
  cp "$ROOT/grafana/baymesh-derived-health.json" "$DATA/dashboards/"

  (
    export BAYMESH_AMP_ENDPOINT="$endpoint" BAYMESH_AMP_REGION="$region"
    unset AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN
    export GF_PATHS_DATA="$DATA" GF_PATHS_LOGS="$DATA/log" GF_PATHS_PLUGINS="$DATA/plugins"
    export GF_PATHS_PROVISIONING="$HERE/provisioning"
    export GF_SERVER_HTTP_ADDR=127.0.0.1 GF_SERVER_HTTP_PORT="$PORT"
    export GF_SECURITY_ADMIN_USER=admin GF_SECURITY_ADMIN_PASSWORD="$(cat "$DATA/admin-password")"
    export GF_AUTH_ANONYMOUS_ENABLED=true GF_AUTH_ANONYMOUS_ORG_ROLE=Viewer
    export GF_ANALYTICS_REPORTING_ENABLED=false GF_ANALYTICS_CHECK_FOR_UPDATES=false
    export GF_ANALYTICS_CHECK_FOR_PLUGIN_UPDATES=false GF_PLUGINS_PREINSTALL_DISABLED=true
    export GF_NEWS_NEWS_FEED_ENABLED=false
    export GF_AWS_ALLOWED_AUTH_PROVIDERS=credentials BAYMESH_AWS_PROFILE="$AWS_PROFILE_NAME"
    export GF_DASHBOARDS_DEFAULT_HOME_DASHBOARD_PATH="$DATA/dashboards/baymesh-derived-health.json"
    cd "$DATA"
    nohup "$GRAFANA_BIN" server --homepath "$GRAFANA_HOME/share/grafana" >>"$LOG" 2>&1 &
    echo $! > "$PIDFILE"
  )
  for _ in $(seq 1 60); do
    if curl -fsS "http://127.0.0.1:$PORT/api/health" >/dev/null 2>&1; then
      echo "Grafana up: http://127.0.0.1:$PORT  (admin password: $DATA/admin-password)"; return
    fi
    running || { echo "grafana exited; see $LOG" >&2; tail -20 "$LOG" >&2; exit 1; }
    sleep 1
  done
  echo "grafana didn't answer in 60s; see $LOG" >&2; exit 1
}

stop() {
  if running; then kill "$(cat "$PIDFILE")"; rm -f "$PIDFILE"; echo stopped; else echo "not running"; fi
}

case "${1:-start}" in
  start) start ;;
  stop) stop ;;
  restart) stop; sleep 2; start ;;
  status) if running; then echo "running (pid $(cat "$PIDFILE")): http://127.0.0.1:$PORT"; else echo "not running"; fi ;;
  logs) tail -n "${2:-50}" "$LOG" ;;
  *) echo "usage: $0 {start|stop|restart|status|logs [n]}" >&2; exit 2 ;;
esac
