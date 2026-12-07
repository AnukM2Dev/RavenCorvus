#!/bin/bash
# Home Assistant add-on entrypoint: runs ha-mcp (HTTP, loopback) and cloudflared side by side.
set -euo pipefail

OPTS=/data/options.json
opt() { jq -r --arg k "$1" '.[$k] // ""' "$OPTS"; }

TUNNEL_TOKEN="$(opt tunnel_token)"
HA_TOKEN="$(opt ha_token)"
HOST="$(opt public_hostname)"
SECRET="$(opt path_secret)"

# Default: talk to Home Assistant through the Supervisor proxy (no long-lived token needed).
if [ "$(opt use_supervisor_api)" != "false" ] && [ -n "${SUPERVISOR_TOKEN:-}" ]; then
  HA_URL="http://supervisor/core"
  HA_TOKEN="$SUPERVISOR_TOKEN"
  export HASS_SUPERVISOR_URL="http://supervisor"
else
  HA_URL="$(opt ha_url)"
fi

if [ -z "$TUNNEL_TOKEN" ] || [ -z "$HA_TOKEN" ] || [ -z "$HOST" ]; then
  echo "ERROR: tunnel_token and public_hostname must be set (and ha_token when use_supervisor_api is off)." >&2
  exit 1
fi

# Generate a path secret once and keep it across restarts if none was configured.
if [ -z "$SECRET" ]; then
  if [ ! -s /data/path_secret ]; then
    python -c 'import secrets;print(secrets.token_urlsafe(32))' > /data/path_secret
    chmod 600 /data/path_secret
  fi
  SECRET="$(cat /data/path_secret)"
fi

export HASS_URL="$HA_URL"
export HASS_TOKEN="$HA_TOKEN"
export HA_MCP_PATH_SECRET="$SECRET"
export HA_MCP_ALLOWED_HOSTS="$HOST"
ACCESS_TEAM="$(opt access_team)"
ACCESS_AUD="$(opt access_aud)"
if [ -n "$ACCESS_TEAM" ] && [ -n "$ACCESS_AUD" ]; then
  export HA_MCP_ACCESS_TEAM="$ACCESS_TEAM"
  export HA_MCP_ACCESS_AUD="$ACCESS_AUD"
fi
[ "$(opt read_only)" = "true" ] && export HASS_READ_ONLY=1
export HASS_DENIED_ENTITIES="$(opt denied_entities)"
export HASS_ALLOWED_DOMAINS="$(opt allowed_domains)"
export HASS_ALLOW_SENSITIVE_DOMAINS="$(opt allow_sensitive_domains)"
# Override / Escalation. Secrets go through the environment only, never the process list.
export HASS_ESCALATION_SECRET="$(opt escalation_secret)"
export HASS_OVERRIDE_SECRET="$(opt override_secret)"
export HASS_ESCALATION_MINUTES="$(opt escalation_minutes)"
export HASS_OVERRIDE_MINUTES="$(opt override_minutes)"
[ "$(opt elevation_lights)" = "false" ] && export HASS_ELEVATION_LIGHTS=0
export HASS_ACCENT_LIGHT="$(opt accent_light)"
export HASS_OVERRIDE_LIGHT="$(opt override_light)"
export HASS_QUIET_AREAS="$(opt quiet_areas)"
export HASS_QUIET_HOURS="$(opt quiet_hours)"
# HA config folder (mapped by config.yaml) for the file tools.
[ -d /homeassistant ] && export HASS_CONFIG_DIR=/homeassistant

if [ -n "${HA_MCP_ACCESS_TEAM:-}" ]; then
  echo "Auth: Cloudflare Access (${ACCESS_TEAM}). Connector URL: https://${HOST}/mcp"
else
  # Without Access the secret path is the credential; it is shown once per start so it can be copied.
  echo "Auth: path secret. Connector URL (keep private): https://${HOST}/${SECRET}/mcp"
  echo "Tip: set access_team/access_aud to sign in through Cloudflare Access instead."
fi
if [ "${HASS_READ_ONLY:-}" = "1" ]; then echo "Mode: READ-ONLY"; else echo "Mode: READ/WRITE (restricted tier needs Override/Escalation)"; fi
[ -n "$HASS_ESCALATION_SECRET" ] && echo "Escalation: configured" || echo "Escalation: not configured (set escalation_secret)"
[ -n "$HASS_OVERRIDE_SECRET" ] && echo "Override: configured" || echo "Override: not configured (set override_secret)"

ha-mcp --transport http --host 127.0.0.1 --port 8787 &
MCP_PID=$!

# Pass the token via the environment, not the process list.
TUNNEL_TOKEN="$TUNNEL_TOKEN" cloudflared tunnel --no-autoupdate run &
CF_PID=$!

# Optional house watch (needs an Anthropic API key). Restarts itself; never takes the tunnel down.
KEY="$(opt anthropic_api_key)"
if [ -n "$KEY" ]; then
  (
    export ANTHROPIC_API_KEY="$KEY"
    export ANTHROPIC_BASE_URL="$(opt anthropic_base_url)"
    export WATCH_MODEL="$(opt watch_model)"
    export WATCH_NOTIFY_SERVICE="$(opt watch_notify_service)"
    export WATCH_TIMES="$(opt watch_times)"
    export WATCH_NIGHTLY_TIME="$(opt watch_nightly_time)"
    while true; do ha-watch || true; sleep 60; done
  ) &
  echo "House watch: enabled"
else
  echo "House watch: disabled (set anthropic_api_key to enable)"
fi

# If either process exits, stop the other and let the supervisor restart the add-on.
trap 'kill "$MCP_PID" "$CF_PID" 2>/dev/null || true' TERM INT
wait -n "$MCP_PID" "$CF_PID"
STATUS=$?
echo "A process exited (status $STATUS); stopping." >&2
kill "$MCP_PID" "$CF_PID" 2>/dev/null || true
exit "$STATUS"
