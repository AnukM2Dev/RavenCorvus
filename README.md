# RavenCorvus

An MCP server (stdio) and a companion `ha` CLI that give an agent read/write access to a
[Home Assistant](https://www.home-assistant.io/) instance, with a write guard the **operator** controls.

## Why an MCP server

Home Assistant exposes two relevant APIs:

- **REST** (`/api/...`): states, services, history, logbook, template rendering, events, error log.
- **WebSocket** (`/api/websocket`): the only way to read the area / device / entity registries, which is
  what makes "turn off the lights in the kitchen" resolvable.

This package uses both. REST goes over one pooled `httpx` client; the registries are read over a short-lived
WebSocket session opened on demand. The `ha` CLI exposes the same operations so the capability is
reachable from a bare shell when MCP is not wired up.

## Install

```bash
cd RavenCorvus
uv sync            # Python >=3.11
uv run ha --help
```

Works with `mcp` 1.x (`FastMCP`) and 2.x (`MCPServer`); the server picks whichever is installed.

## Create a token

1. In Home Assistant, open your **user profile** (bottom of the sidebar) → **Security**.
2. Under **Long-lived access tokens**, choose **Create token**, name it (e.g. `agent`), and copy it. It is
   shown once.
3. Put it in `HASS_TOKEN`. Never commit it.

A token acts with the permissions of the user that created it. For anything beyond experiments, create a
**dedicated user** for the agent (non-administrator) and create the token from that account, so Home
Assistant's own permissions back up the settings below.

## Configuration (environment variables)

| Variable | Default | Purpose |
|---|---|---|
| `HASS_URL` | required | Base URL, e.g. `http://homeassistant.local:8123` |
| `HASS_TOKEN` | required | Long-lived access token |
| `HASS_VERIFY_TLS` | `1` | Set `0` for self-signed certificates |
| `HASS_TIMEOUT` | `15` | Seconds, per request and for WebSocket connect |
| `HASS_READ_ONLY` | off | `1` removes every write tool |
| `HASS_ALLOWED_DOMAINS` | every domain | Optional comma allowlist; when set, only these domains can be written |
| `HASS_DENIED_ENTITIES` | none | Comma list of entity ids or globs (`lock.safe`, `switch.server_*`, `event.*`) never written, **even when escalated** |
| `HASS_ALLOW_CONFIG_WRITES` | on | `0` removes `save_config` / `delete_config` |
| `HASS_PROTECTED_CONFIG` | `*panic*` | Globs on a config item's id/alias whose edit or delete is restricted |
| `HASS_RESTRICTED_DOMAINS` | `lock,alarm_control_panel` | Domains whose writes are restricted |
| `HASS_RESTRICTED_OFF` | `camera.*,switch.*_recordings,switch.*_detect,switch.*_snapshots` | Entities where turning **off** is restricted |
| `HASS_RESTRICTED_SERVICES` | `hassio.host_reboot,hassio.host_shutdown,homeassistant.stop` | Services that are restricted |
| `HASS_ALLOW_SENSITIVE_DOMAINS` | none | Take restricted domains out of the restricted tier: a comma list or `all` |
| `HASS_ESCALATION_SECRET` | none | Secret word that completes the Escalation incantation. Empty = Escalation unavailable |
| `HASS_OVERRIDE_SECRET` | none | Secret word that completes the Override incantation. Must differ from the Escalation secret |
| `HASS_ESCALATION_MINUTES` / `HASS_OVERRIDE_MINUTES` | `15` / `5` | How long a grant lasts |
| `HASS_ESCALATION_OPENERS` / `HASS_OVERRIDE_OPENERS` / `HASS_STAND_DOWN_PHRASES` | see below | `\|`-separated phrases |
| `HASS_MAX_FAILED_INCANTATIONS` / `HASS_LOCKOUT_MINUTES` | `5` / `15` | Failed incantations before both tiers are sealed, and for how long |
| `HASS_ELEVATION_LIGHTS` | on | `0` turns the light response off |
| `HASS_ACCENT_LIGHT` / `HASS_OVERRIDE_LIGHT` | `light.family_room_wall_lamp` / `light.kitchen_lights` | Glows red while escalated / pulses for an Override |
| `HASS_QUIET_AREAS` / `HASS_QUIET_HOURS` | `bedroom` / `22:00-07:00` | Lights in areas whose name contains these words sit the light response out during quiet hours |

## Safety model: two tiers

**Normal** writes just work: lights, switches, covers, climate, scenes, scripts, restarts and reloads,
events, automation/script/scene edits.

**Restricted** writes return `RESTRICTED` until a grant covers them:

- `lock.*` and `alarm_control_panel.*` (service calls, `set_state`, and configs whose actions touch them)
- turning cameras, Frigate recording, detection or snapshots **off**
- `hassio.host_reboot`, `hassio.host_shutdown`, `homeassistant.stop`
- editing or deleting a protected config item (default `*panic*`)

Two grants, each unlocked by an **incantation**: an opener followed by a secret word only the operator knows.

| Grant | Opener | Opens | Lasts | Lights |
|---|---|---|---|---|
| **Escalation** | *From the World-Ash I call the unkindness: rise, and see all.* (or *From the World Ash*) | every restricted function | 15 min | every light pulses red; the accent light glows red until it ends |
| **Override** | *One feather* | one `target`, e.g. `lock.front_door`, `lock` (whole domain), `automation/panic1`, `hassio.host_reboot` | 5 min | the override light pulses red |
| **Stand down** | *Corvus dormit* (no secret) | ends every grant | n/a | lights fade to a calm blue pulse, then back to how they were |

The agent passes what the user said to `invoke(incantation, target)`. The secret is compared server-side in
constant time; 5 wrong attempts seal both tiers for 15 minutes. Grants live in memory, so restarting the add-on
ends them. An Escalation that times out also gets the blue stand-down. The denylist beats every grant.

The secret word ends up in chat history whenever it is spoken, so rotate it in the add-on options when it may
have leaked.

## Tools

**Read:** `ha_status`, `list_entities` (filter by domain / area / substring), `get_state`, `search_entities`,
`list_services`, `list_areas`, `list_devices`, `get_history`, `get_logbook`, `render_template`,
`get_error_log`.

**Config:** `list_config_entries` (`problems_only=true` shows integrations in `setup_error`, `setup_retry` or
`not_loaded`, with HA's `reason`), `get_config` (stored body of an automation, script or scene),
`reload_config_entry`, `save_config` / `delete_config` (unless `HASS_ALLOW_CONFIG_WRITES=0`). Saves go through
HA's own config API, so HA validates the body and reloads the domain. Every save and delete supports `dry_run`
and returns `previous` so it can be rolled back by saving it again. The guard refuses configs naming denylisted
entities, and treats protected items (`HASS_PROTECTED_CONFIG`) and configs whose *actions* touch a restricted
domain as restricted (Override `automation/<id>` or Escalation). Triggers and conditions on a lock are fine.

**Write:** `call_service` (the single action path, with `dry_run`), `set_state`, `fire_event`, `create_backup`.

**Elevation:** `invoke` (Escalation, Override or stand-down), `elevation_status`. `ha_status` also reports it.

**Maintenance (0.6.0):**

| Area | Tools | Notes |
|---|---|---|
| Health | `health_report` | Unavailable/unknown entities grouped by integration, integrations not loaded, open Repairs |
| Integrations | `integration_flow`, `set_integration_enabled`, `delete_integration` | `integration_flow` drives the Configure (options) or Reconfigure (host/IP) dialog step by step. Deleting is restricted (`config_entry/<entry_id>`) |
| Registries | `update_entity`, `update_device`, `remove_device` | Rename, re-area, enable/disable, hide, change entity_id; remove dead devices |
| Helpers | `helper` | list/create/update/delete input_*, counter, timer, schedule |
| Dashboards | `list_dashboards`, `get_dashboard`, `save_dashboard` | Save returns `previous` |
| Add-ons (Supervisor) | `list_addons`, `addon_info`, `addon_logs`, `addon_action`, `system_logs` | Needs `HASS_SUPERVISOR_URL` (set automatically in the add-on, `hassio_role: manager`) |
| Host | `host_action` | reboot/shutdown, restricted (`hassio.host_reboot`) |
| Backups | `create_backup`, `backup_status` | Full backup in the background via the Supervisor, so it no longer times out |
| Files | `list_files`, `read_file`, `write_file`, `restore_file` | Needs `HASS_CONFIG_DIR` (the add-on maps `/homeassistant`). Writes are restricted per file (`file:configuration.yaml`), backed up to `.ravencorvus_backups/` first and followed by `check_config`. Reading `secrets.yaml`/`.storage` is restricted too |
| Escape hatch | `raw_api` | Direct WebSocket/REST/Supervisor call, restricted (`raw.api`) |

Listings are compacted (id, state, name, area, a few useful attributes) so they do not flood the agent's
context; `get_state(full=true)` returns every attribute. Write tools return the entity states that actually
changed (`from` -> `to`). An empty `changed` list is reported explicitly so the agent verifies with
`get_state` instead of assuming the action landed.

`call_service(..., dry_run=true)` sends nothing. It reports whether policy allows the call (with the
reason if not), whether the service exists, and the current state of each target.

## Use with Warp

**Local Warp agents**: add to `~/.warp/.mcp.json` (standard `mcpServers` stdio shape):

```json
{
  "mcpServers": {
    "homeassistant": {
      "command": "uv",
      "args": ["run", "--quiet", "--project", "/absolute/path/to/RavenCorvus", "ha-mcp"],
      "env": {
        "HASS_URL": "http://homeassistant.local:8123",
        "HASS_TOKEN": "<long-lived access token>",
        "HASS_READ_ONLY": "1"
      }
    }
  }
}
```

Start with `HASS_READ_ONLY=1`, confirm reads work, then remove it and add only the opt-ins you want
(for example `"HASS_DENIED_ENTITIES": "lock.*,script.*"`). The token sits in that file in plain text, so
keep the file private. If your Warp version expects a different schema, adjust the wrapper only; the
command, args and environment are what matter.

**Cloud agents**: pass the same server definition with `--mcp`. A cloud agent runs outside your network, so
`HASS_URL` must be reachable from the internet (Home Assistant Cloud / Nabu Casa remote URL, or a tunnel).
`homeassistant.local` will not resolve there. Treat an internet-reachable URL plus a token as sensitive and
use a dedicated low-privilege user.

## Remote access (StreamableHTTP)

For claude.ai / the mobile app / cloud agents, run the HTTP transport and put a tunnel in front of it.
It **refuses to start without authentication**:

| Variable | Purpose |
|---|---|
| `HA_MCP_PATH_SECRET` | Endpoint is served at `/<secret>/mcp`, every other path is 404. Use this for claude.ai custom connectors (they cannot send headers). 16+ chars. |
| `HA_MCP_AUTH_TOKEN` | Also require `Authorization: Bearer <token>`. For Claude Code / `mcp-remote` / curl. 16+ chars. |
| `HA_MCP_ALLOWED_HOSTS` | Optional comma list of public hostnames for DNS-rebinding protection. |

```bash
python -c "import secrets;print(secrets.token_urlsafe(32))"   # generate a secret
export HA_MCP_PATH_SECRET=...
uv run ha-mcp --transport http --host 127.0.0.1 --port 8787
# connector URL: https://ha-mcp.example.com/<secret>/mcp
```

Keep `--host 127.0.0.1`; the tunnel connects to it locally. Start with `HASS_READ_ONLY=1`.
The secret is part of the URL, so treat the URL like a password and prefer adding Cloudflare Access
or the bearer token on top.

## Home Assistant OS add-on (recommended for remote access)

On Home Assistant OS there is no host shell, so RavenCorvus ships as a local add-on that runs `ha-mcp`
(HTTP, loopback only) and `cloudflared` together. The repo root *is* the add-on (`config.yaml`,
`Dockerfile`, `run.sh`).

1. **Install:** with the Samba share add-on enabled, clone into the `addons` share:
   `git clone -b http-transport https://github.com/AnukM2Dev/RavenCorvus.git \\homeassistant.local\addons\ravencorvus`
   (or copy the repo folder there). In HA: Settings > Add-ons > Add-on store > menu > Check for updates;
   RavenCorvus appears under *Local add-ons*. Install it.
2. **Create a Cloudflare tunnel** (Zero Trust > Networks > Tunnels) with a published application routing your
   hostname to `http://localhost:8787`, and copy its connector token.
3. **Create an HA token:** profile > Security > Long-lived access tokens (preferably from a dedicated non-admin user).
4. **Configure the add-on:** set `tunnel_token`, `ha_token`, `public_hostname`. Leave `path_secret` empty to have
   one generated and kept across restarts. Leave `read_only` on to start.
5. **Start it** and open the Log tab: it prints the connector URL `https://<host>/<secret>/mcp`.
   Treat that URL like a password and add it in claude.ai under Settings > Connectors > Add custom connector.

**Cloudflare Access (recommended):** put an Access self-hosted application on the hostname, then set
`access_team` and `access_aud`. The server verifies the `Cf-Access-Jwt-Assertion` header, claude.ai signs
in through Access at `https://<host>/mcp`, and no secret travels in the URL. Anthropic's connector guidance
says credentials should not be passed in URLs. See `docs/SETUP.md`.

**Diagnostics tools:** `check_config`, `get_automation_config`, `list_automation_traces`,
`get_automation_trace` (read) and `create_backup` (write). CLI: `ha check-config`, `ha automation`,
`ha traces`, `ha trace`, `ha backup`.

Options: `denied_entities`, `allowed_domains`, `allow_sensitive_domains`, `escalation_secret`, `override_secret`,
`escalation_minutes`, `override_minutes`, `elevation_lights`, `accent_light`, `override_light`, `quiet_areas` and
`quiet_hours` map to the `HASS_*` variables above. Set both secrets before relying on Override/Escalation; until
then restricted actions simply stay blocked.
The add-on reaches HA at `http://homeassistant:8123` on the internal add-on network (`ha_url`).

## CLI

```bash
export HASS_URL=http://homeassistant.local:8123 HASS_TOKEN=...

ha status                               # live smoke test: connectivity + HA version
ha entities --domain light --area kitchen
ha state light.kitchen --full
ha search "attic fan"
ha services --domain light
ha areas ; ha devices --area kitchen
ha history sensor.outdoor_temp --hours 6
ha logbook --entity light.kitchen
ha template '{{ states("sensor.outdoor_temp") }}'
ha error-log --lines 50

ha call light turn_on -e light.kitchen -d '{"brightness": 128}' --dry-run
ha call light turn_on -e light.kitchen -d '{"brightness": 128}'
```

`-f json` forces JSON everywhere (pipe to `jq`). Listings default to tables. Exit codes: `0` ok, `1` Home
Assistant error, `2` blocked by policy or bad configuration/arguments.

## Verify against your instance

The test suite uses a fake Home Assistant, so run this once against the real one:

```bash
HASS_READ_ONLY=1 ha status
```

Expected output is JSON with `"ok": true`, your HA version and location name. `401` means the token is
wrong; "Cannot reach" means the URL or network is wrong.

## Development

```bash
uv run pytest          # 221 tests, no network needed
```

- `tests/conftest.py`: `FakeHA`, an `httpx.MockTransport` fake of the REST API plus a fake WebSocket for the
  registries.
- `tests/test_safety.py`, `tests/test_formatting.py`: unit tests for the guard and formatters.
- `tests/test_client.py`, `test_ops.py`, `test_server.py`, `test_cli.py`, `test_config.py`: the client,
  shared operations, MCP tool surface (including read-only registration), CLI exit codes, and settings.

Layout:

```
src/ha_mcp/
  config.py      environment-driven settings
  client.py      async httpx REST client + short-lived WebSocket registry reads, typed errors
  safety.py      write guard
  formatting.py  state/history/log compaction
  ops.py         operations shared by the server and the CLI
  server.py      MCP tool surface (ha-mcp)
  cli.py         the `ha` command
```

## House watch (optional)

Set `anthropic_api_key` (a console.anthropic.com key, `sk-ant-…`) in the add-on to enable `ha-watch`:
twice a day (`watch_times`) a read-only Claude agent checks the house and sends a notification through
`watch_notify_service` (e.g. `notify.mobile_app_yourphone`) only if something needs attention; nightly
(`watch_nightly_time`) it rewrites a short "what's normal here" note in `/data/house_memory.md` that later
checks use to avoid false alarms. Run one job on demand with `ha-watch --once watch` / `--once nightly`.
