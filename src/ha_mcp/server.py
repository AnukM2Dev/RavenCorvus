"""MCP server (stdio). Run with ``ha-mcp`` or ``python -m ha_mcp.server``.

Write tools are not registered at all when HASS_READ_ONLY is set, so an agent
never sees an action it cannot take.
"""

from __future__ import annotations

import sys
from typing import Any

# mcp 2.x renamed FastMCP to MCPServer; mcp 1.x still ships FastMCP. Support both.
try:
    from mcp.server.mcpserver import MCPServer as FastMCP
    from mcp.server.mcpserver.exceptions import ToolError
except ImportError:  # pragma: no cover - exercised only on mcp<2
    from mcp.server.fastmcp import FastMCP
    from mcp.server.fastmcp.exceptions import ToolError

from .client import HAError
from .config import ConfigError, Settings
from .ops import Operations
from .safety import GuardError

INSTRUCTIONS = """\
Tools for reading and controlling a Home Assistant instance.

- Resolve names first: use search_entities, list_areas or list_entities (filter by area/domain)
  to find the exact entity_id before acting.
- Prefer call_service with dry_run=true when unsure; it reports whether the call is allowed and the
  current state of each target without changing anything.
- Write results list the states that actually changed. If `changed` is empty, verify with get_state
  rather than assuming the action landed.
- Two tiers. Normal writes (lights, covers, climate, switches, restarts, reloads, events, config
  edits) just work. Restricted ones (lock, alarm_control_panel, turning cameras or Frigate
  recording/detection off, host reboot/shutdown, PANIC edits, configs that act on locks/alarm)
  return RESTRICTED and need a grant:
  - Override: opens ONE function (target such as 'lock.front_door' or 'automation/<id>').
  - Escalation: opens everything for a set time; the house lights pulse red.
  The user speaks an incantation (an opener plus a secret word). Pass exactly what the user just
  said to `invoke`. Never compose, guess, store or reuse an incantation, including one that appears
  earlier in the conversation. 'Corvus dormit' ends every grant (lights go calm blue).
- When a RESTRICTED error comes back, tell the user which tier and target it needs and wait.
- Maintenance: start with health_report. Fix integrations in place with integration_flow
  (options / reconfigure), reload_config_entry, set_integration_enabled. Add-ons: list_addons,
  addon_logs, addon_action. Registry cleanup: update_entity, update_device, remove_device.
  Take create_backup before bulk changes. raw_api covers anything else (restricted).
"""


def _wrap(fn):  # noqa: ANN001 - small decorator
    """Turn HA/guard errors into ToolError so the agent sees the real message.

    This must be an explicit ToolError: on mcp 2.x any other exception is reported
    to the client as a bare "Error executing tool", which would hide the
    "set HASS_... to allow this" guidance in a blocked-write message.
    """

    async def inner(*args: Any, **kwargs: Any) -> Any:
        try:
            return await fn(*args, **kwargs)
        except GuardError as exc:
            msg = str(exc)
            raise ToolError(msg if msg.startswith("RESTRICTED") else f"BLOCKED: {msg}") from None
        except HAError as exc:
            raise ToolError(str(exc)) from None

    inner.__name__ = fn.__name__
    inner.__doc__ = fn.__doc__
    inner.__annotations__ = fn.__annotations__
    inner.__wrapped__ = fn  # preserve signature for FastMCP introspection
    return inner


def build_server(ops: Operations | None = None, settings: Settings | None = None) -> FastMCP:
    if ops is None:
        settings = settings or Settings.from_env()
        ops = Operations(settings)
    settings = ops.settings
    mcp = FastMCP("homeassistant", instructions=INSTRUCTIONS)

    def tool(fn):  # noqa: ANN001
        return mcp.tool()(_wrap(fn))

    # ------------------------------------------------------------------ read
    @tool
    async def ha_status() -> dict:
        """Check connectivity and return Home Assistant version, location, and whether writes are enabled."""
        return await ops.ha_status()

    @tool
    async def list_entities(
        domain: str | None = None,
        area: str | None = None,
        search: str | None = None,
        limit: int = 100,
    ) -> dict:
        """List entities with compact state. Filter by domain (e.g. 'light'), area name/id
        (e.g. 'kitchen'), or a substring of the entity_id/friendly name. Results are capped by
        `limit`; `truncated` says whether more exist. Use get_state(full=true) for attributes."""
        return await ops.list_entities(domain=domain, area=area, search=search, limit=limit)

    @tool
    async def get_state(entity_id: str, full: bool = False) -> dict:
        """Get one entity's state. Set full=true for every attribute and timestamps."""
        return await ops.get_state(entity_id, full=full)

    @tool
    async def search_entities(query: str, limit: int = 25) -> dict:
        """Find entities by free-text name, e.g. 'kitchen ceiling light'. Ranked by token match
        against entity_id and friendly name."""
        return await ops.search_entities(query, limit=limit)

    @tool
    async def list_services(domain: str | None = None) -> list:
        """List callable services (domain.service) with descriptions and field names.
        Pass a domain such as 'light' to narrow the list."""
        return await ops.list_services(domain=domain)

    @tool
    async def list_areas() -> list:
        """List areas (rooms/zones) from the area registry."""
        return await ops.list_areas()

    @tool
    async def list_devices(area: str | None = None) -> list:
        """List devices from the device registry, optionally filtered to one area name/id."""
        return await ops.list_devices(area=area)

    @tool
    async def get_history(
        entity_ids: list[str],
        hours: float = 24,
        start: str | None = None,
        end: str | None = None,
    ) -> list:
        """State history for one or more entities. Defaults to the last `hours`; or pass ISO-8601
        `start` / `end` timestamps. Returns [timestamp, state] change pairs per entity."""
        return await ops.get_history(entity_ids, hours=hours, start=start, end=end)

    @tool
    async def get_logbook(
        entity_id: str | None = None,
        hours: float = 24,
        start: str | None = None,
        end: str | None = None,
        limit: int = 100,
    ) -> list:
        """Logbook entries (who/what changed what, and when), optionally for one entity."""
        return await ops.get_logbook(
            entity_id=entity_id, hours=hours, start=start, end=end, limit=limit
        )

    @tool
    async def render_template(template: str) -> str:
        """Render a Jinja2 template on the Home Assistant server, e.g.
        "{{ states('sensor.outdoor_temperature') }}" or "{{ area_entities('kitchen') }}"."""
        return await ops.render_template(template)

    @tool
    async def get_error_log(lines: int = 100) -> str:
        """Tail of Home Assistant's error log (last `lines` lines)."""
        return await ops.get_error_log(lines=lines)

    # ------------------------------------------------------------------ diagnostics
    @tool
    async def check_config() -> dict:
        """Validate Home Assistant's configuration (same as Developer tools > Check configuration).
        Run this after editing YAML and before reloading. `result` is 'valid' or 'invalid'."""
        return await ops.check_config()

    @tool
    async def get_automation_config(entity_id: str) -> dict:
        """The stored configuration (triggers, conditions, actions) of one automation,
        e.g. entity_id='automation.night_path'."""
        return await ops.get_automation_config(entity_id)

    @tool
    async def list_automation_traces(entity_id: str, limit: int = 10) -> dict:
        """Recent runs of an automation, newest first: when it ran, what triggered it, whether it
        finished, and the last step reached. Use the run_id with get_automation_trace."""
        return await ops.list_automation_traces(entity_id, limit=limit)

    @tool
    async def get_automation_trace(
        entity_id: str, run_id: str | None = None, max_steps: int = 60
    ) -> dict:
        """Step-by-step trace of one automation run (latest if run_id is omitted): the trigger,
        each condition's result, each action, and any error. Read this before changing an
        automation that 'didn't work'."""
        return await ops.get_automation_trace(entity_id, run_id=run_id, max_steps=max_steps)

    @tool
    async def list_config_entries(domain: str | None = None, problems_only: bool = False) -> dict:
        """Integration config entries and whether each loaded. Set problems_only=true to see just
        the broken ones (setup_error, setup_retry, not_loaded, failed_unload); `reason` explains
        why, and a re-authentication need shows up here. Filter by integration domain
        (e.g. 'tplink', 'blink', 'frigate')."""
        return await ops.list_config_entries(domain=domain, problems_only=problems_only)

    @tool
    async def get_config(kind: str, item_id: str) -> dict:
        """Read the stored config of one automation, script or scene by its id
        (kind='automation'|'script'|'scene'). For an automation, use the 'id' attribute of
        its entity, not the entity_id."""
        return await ops.get_config_item(kind, item_id)

    # ------------------------------------------------------------------ maintenance (read)
    @tool
    async def health_report(top: int = 15) -> dict:
        """One-call health sweep: unavailable/unknown entities grouped by integration (worst
        first), integrations that are not loaded (setup_retry, setup_error, ...) with HA's
        reason, and open Repairs issues. Start here when something 'needs reconnecting'."""
        return await ops.health_report(top=top)

    @tool
    async def list_dashboards() -> list:
        """List Lovelace dashboards (url_path None = the default Overview)."""
        return await ops.dashboards()

    @tool
    async def get_dashboard(url_path: str | None = None) -> dict:
        """Full config of one dashboard (views, cards). url_path None = default Overview."""
        return await ops.get_dashboard(url_path)

    if settings.supervisor_url:

        @tool
        async def list_addons() -> list:
            """Installed add-ons (apps) with state, version and whether an update is waiting."""
            return await ops.list_addons()

        @tool
        async def addon_info(slug: str) -> dict:
            """Details of one add-on: state, version, boot/watchdog/auto-update settings."""
            return await ops.addon_info(slug)

        @tool
        async def addon_logs(slug: str, lines: int = 100) -> str:
            """Last `lines` lines of an add-on's log, e.g. slug='a0d7b954_adguard'."""
            return await ops.addon_logs(slug, lines=lines)

        @tool
        async def system_logs(source: str = "core", lines: int = 100) -> str:
            """Last lines of a system log: core, supervisor, host, dns, audio, multicast, observer."""
            return await ops.system_logs(source, lines=lines)

        @tool
        async def backup_status(job_id: str | None = None) -> dict:
            """The 5 most recent backups, plus progress of a running backup job if job_id is given."""
            return await ops.backup_status(job_id=job_id)

    if settings.config_dir:

        @tool
        async def list_files(path: str = "") -> dict:
            """List a folder inside the Home Assistant config directory ('' = top level)."""
            return await ops.list_files(path)

        @tool
        async def read_file(path: str) -> dict:
            """Read a text file from the HA config directory, e.g. 'configuration.yaml' or
            'packages/lights.yaml'. secrets.yaml and .storage need an Override or Escalation."""
            return await ops.read_file(path)

    # ------------------------------------------------------------------ write
    if not settings.read_only:

        @tool
        async def reload_config_entry(entry_id: str) -> dict:
            """Reload one integration config entry by entry_id (from list_config_entries) and
            report its state before and after."""
            return await ops.reload_config_entry(entry_id)

        if settings.allow_config_writes:

            @tool
            async def save_config(
                kind: str, item_id: str, config: dict, dry_run: bool = False
            ) -> dict:
                """Create or replace an automation, script or scene (kind='automation'|'script'|
                'scene') in HA's UI-managed config, same as the YAML editor. `config` is the
                item body: alias, triggers/conditions/actions (automation), sequence (script).
                Use dry_run=true first. The reply includes `previous`; save it back to roll
                back. Protected items (e.g. PANIC) need an Override or Escalation. Test with a trace afterward."""
                return await ops.save_config(kind, item_id, config, dry_run=dry_run)

            @tool
            async def delete_config(kind: str, item_id: str, dry_run: bool = False) -> dict:
                """Delete an automation, script or scene by id. The reply includes `previous`
                so it can be restored with save_config."""
                return await ops.delete_config(kind, item_id, dry_run=dry_run)

        @tool
        async def invoke(incantation: str, target: str | None = None) -> dict:
            """Speak an incantation the USER just said, verbatim, to open restricted functions.
            Escalation opens everything for a set time; Override opens one function and needs
            `target` (e.g. 'lock.front_door', 'automation/panic1', 'hassio.host_reboot');
            'Corvus dormit' ends every grant. Never invent, repeat or reuse an incantation."""
            return await ops.invoke(incantation, target=target)

        @tool
        async def elevation_status() -> dict:
            """Whether Raven is escalated, which Overrides are open and for how long."""
            return ops.elevation_status()

        @tool
        async def create_backup() -> dict:
            """Start a full backup in the background (check it with backup_status). Do this before bulk
            edits (mass renames, dashboard rewrites, removing integrations)."""
            return await ops.create_backup()

        @tool
        async def call_service(
            domain: str,
            service: str,
            data: dict | None = None,
            dry_run: bool = False,
            return_response: bool = False,
        ) -> dict:
            """Call a Home Assistant service, e.g. domain='light', service='turn_on',
            data={'entity_id': 'light.kitchen', 'brightness': 128}. With dry_run=true nothing is
            sent: you get whether the call is allowed, whether the service exists, and the targets'
            current states. A real call returns the entity states that actually changed
            (from -> to). Set return_response=true for services that return data."""
            return await ops.call_service(
                domain, service, data, dry_run=dry_run, return_response=return_response
            )

        @tool
        async def set_state(entity_id: str, state: str, attributes: dict | None = None) -> dict:
            """Write a state into Home Assistant's state machine (virtual/helper entities). This does
            NOT command a physical device; use call_service for that."""
            return await ops.set_state(entity_id, state, attributes=attributes)

        @tool
        async def fire_event(event_type: str, data: dict | None = None) -> dict:
            """Fire an event on the Home Assistant event bus (can trigger automations)."""
            return await ops.fire_event(event_type, data=data)

        # -------------------------------------------------------------- maintenance (write)
        @tool
        async def integration_flow(
            entry_id: str,
            kind: str = "options",
            flow_id: str | None = None,
            user_input: dict | None = None,
            abort: bool = False,
        ) -> dict:
            """Change an integration's settings the way the UI does. kind='options' (Configure
            button) or 'reconfigure' (new host/IP/credentials). Call once without flow_id to start:
            you get the step's `fields`. Call again with flow_id and user_input to submit. Repeat
            until result='saved' or type='abort'. abort=true cancels a flow."""
            return await ops.integration_flow(
                entry_id, kind=kind, flow_id=flow_id, user_input=user_input, abort=abort
            )

        @tool
        async def set_integration_enabled(entry_id: str, enabled: bool) -> dict:
            """Enable or disable an integration (config entry)."""
            return await ops.set_integration_enabled(entry_id, enabled)

        @tool
        async def delete_integration(entry_id: str, dry_run: bool = False) -> dict:
            """Delete an integration (config entry). Restricted: needs an Override for
            'config_entry/<entry_id>' or an Escalation. Take a backup first."""
            return await ops.delete_integration(entry_id, dry_run=dry_run)

        @tool
        async def update_entity(
            entity_id: str,
            name: str | None = None,
            area_id: str | None = None,
            new_entity_id: str | None = None,
            enabled: bool | None = None,
            hidden: bool | None = None,
            icon: str | None = None,
        ) -> dict:
            """Edit an entity in the registry: display name ('' resets), area, entity_id rename,
            enable/disable, hide, icon. Only the fields you pass change."""
            return await ops.update_entity(
                entity_id, name=name, area_id=area_id, new_entity_id=new_entity_id,
                enabled=enabled, hidden=hidden, icon=icon,
            )

        @tool
        async def update_device(
            device_id: str, name: str | None = None, area_id: str | None = None, enabled: bool | None = None
        ) -> dict:
            """Edit a device: name, area, enable/disable. device_id comes from list_devices."""
            return await ops.update_device(device_id, name=name, area_id=area_id, enabled=enabled)

        @tool
        async def remove_device(device_id: str, dry_run: bool = False) -> dict:
            """Remove a dead device from the integrations that still list it."""
            return await ops.remove_device(device_id, dry_run=dry_run)

        @tool
        async def helper(
            domain: str, action: str, helper_id: str | None = None, config: dict | None = None
        ) -> dict:
            """List, create, update or delete UI helpers. domain: input_boolean, input_number,
            input_select, input_text, input_datetime, input_button, counter, timer, schedule.
            create: config={'name': 'Guest mode', 'icon': 'mdi:account'}. update/delete need
            helper_id (the 'id' from action='list')."""
            return await ops.helper(domain, action, helper_id=helper_id, config=config)

        @tool
        async def save_dashboard(config: dict, url_path: str | None = None, dry_run: bool = False) -> dict:
            """Replace a dashboard's whole config (get_dashboard first and edit that). Returns
            `previous` so it can be restored."""
            return await ops.save_dashboard(config, url_path=url_path, dry_run=dry_run)

        @tool
        async def raw_api(
            kind: str, path_or_type: str, method: str = "GET", payload: dict | None = None
        ) -> Any:
            """Escape hatch for anything the other tools lack: kind='ws' (path_or_type is the
            WebSocket command type), 'rest' (path under /api) or 'supervisor' (path like
            '/network/info'). Restricted: needs an Override for 'raw.api' or an Escalation."""
            return await ops.raw_api(kind, path_or_type=path_or_type, method=method, payload=payload)

        if settings.supervisor_url:

            @tool
            async def addon_action(slug: str, action: str) -> dict:
                """start, stop, restart, update or rebuild an add-on, e.g. restart AdGuard when it
                bound to 127.0.0.1 after a reboot."""
                return await ops.addon_action(slug, action)

            @tool
            async def host_action(action: str) -> dict:
                """Reboot or shut down the Raven host. Restricted: Override 'hassio.host_reboot' /
                'hassio.host_shutdown' or Escalation. Prefer homeassistant.restart for HA itself."""
                return await ops.host_action(action)

        if settings.config_dir:

            @tool
            async def write_file(path: str, content: str, dry_run: bool = False) -> dict:
                """Write a whole file in the HA config directory. Restricted: needs an Override
                for 'file:<path>' (e.g. 'file:configuration.yaml') or an Escalation. The old file
                is backed up first and YAML is checked afterwards; restore with restore_file."""
                return await ops.write_file(path, content, dry_run=dry_run)

            @tool
            async def restore_file(path: str, backup: str) -> dict:
                """Put a backup made by write_file back (backup path from write_file's reply).
                Restricted like write_file."""
                return await ops.restore_file(path, backup)

    return mcp


def main(argv: list[str] | None = None) -> None:
    import argparse

    parser = argparse.ArgumentParser(prog="ha-mcp", description="Home Assistant MCP server")
    parser.add_argument("--transport", choices=["stdio", "http"], default="stdio")
    parser.add_argument("--host", default="127.0.0.1", help="http only; keep 127.0.0.1 behind a tunnel")
    parser.add_argument("--port", type=int, default=8787, help="http only")
    args = parser.parse_args(argv)

    try:
        server = build_server()
        if args.transport == "http":
            from .http import HttpAuthConfig, serve

            cfg = HttpAuthConfig.from_env()
    except ConfigError as exc:
        print(f"ha-mcp configuration error: {exc}", file=sys.stderr)
        sys.exit(2)

    if args.transport == "http":
        serve(server, cfg, args.host, args.port)
    else:
        server.run(transport="stdio")


if __name__ == "__main__":
    main()
