"""Maintenance operations: Supervisor (add-ons, logs, host, backups), integrations
(options / reconfigure flows, enable/disable, delete), registries, helpers, dashboards,
config files and a health report.

Mixed into ``ops.Operations``; every write goes through ``WriteGuard.check_maintenance``.
Restricted (Override or Escalation): deleting an integration, host reboot/shutdown,
writing any config file, reading secrets.yaml or .storage, and the raw API escape hatch.
"""

from __future__ import annotations

import shutil
import time
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .client import HAError, HANotFoundError
from .formatting import tail_text

if TYPE_CHECKING:  # pragma: no cover
    from .client import HAClient
    from .config import Settings
    from .safety import WriteGuard

HELPER_DOMAINS = (
    "input_boolean", "input_number", "input_select", "input_text", "input_datetime",
    "input_button", "counter", "timer", "schedule",
)
ADDON_ACTIONS = ("start", "stop", "restart", "update", "rebuild")
LOG_SOURCES = ("core", "supervisor", "host", "dns", "audio", "multicast", "observer")
BACKUP_DIR = ".ravencorvus_backups"
# Reading these puts passwords and tokens into the conversation, so they are restricted too.
SENSITIVE_FILES = ("secrets.yaml", ".storage/*", "*.pem", "*.key", ".cloud/*")
TEXT_SUFFIXES = {".yaml", ".yml", ".json", ".conf", ".txt", ".py", ".js", ".css", ".md", ".jinja", ".j2", ".toml", ".ini", ".sh", ""}
MAX_READ = 400_000


def _flow_summary(flow: dict[str, Any] | None) -> dict[str, Any]:
    """Keep what the agent needs to answer the next step."""
    if not flow:
        return {}
    out = {k: flow.get(k) for k in ("flow_id", "type", "step_id", "errors", "reason", "description_placeholders")}
    schema = flow.get("data_schema") or []
    out["fields"] = [
        {k: f.get(k) for k in ("name", "type", "required", "default", "options", "selector") if k in f}
        for f in schema
    ]
    if flow.get("type") == "create_entry":
        out["result"] = "saved"
    return {k: v for k, v in out.items() if v not in (None, [], {})}


class MaintenanceOps:
    client: "HAClient"
    settings: "Settings"
    guard: "WriteGuard"

    # ================================================================== Supervisor
    async def list_addons(self) -> list[dict[str, Any]]:
        data = await self.client.supervisor("GET", "/addons")
        return [
            {
                "slug": a.get("slug"),
                "name": a.get("name"),
                "state": a.get("state"),
                "version": a.get("version"),
                "update_available": a.get("update_available"),
            }
            for a in (data or {}).get("addons", [])
        ]

    async def addon_info(self, slug: str) -> dict[str, Any]:
        a = await self.client.supervisor("GET", f"/addons/{slug}/info")
        keep = ("name", "slug", "state", "version", "version_latest", "update_available", "boot",
                "watchdog", "auto_update", "ip_address", "ingress", "repository")
        return {k: a.get(k) for k in keep if k in a}

    async def addon_logs(self, slug: str, *, lines: int = 100) -> str:
        text = await self.client.supervisor(
            "GET", f"/addons/{slug}/logs", text=True,
            headers={"Accept": "text/plain", "Range": f"entries=:-{max(1, lines)}:"},
        )
        return tail_text(text, lines=lines)

    async def system_logs(self, source: str = "core", *, lines: int = 100) -> str:
        if source not in LOG_SOURCES:
            raise HAError(f"Unknown log source '{source}'. Use one of: {', '.join(LOG_SOURCES)}")
        text = await self.client.supervisor(
            "GET", f"/{source}/logs", text=True,
            headers={"Accept": "text/plain", "Range": f"entries=:-{max(1, lines)}:"},
        )
        return tail_text(text, lines=lines)

    async def addon_action(self, slug: str, action: str) -> dict[str, Any]:
        if action not in ADDON_ACTIONS:
            raise HAError(f"Unknown action '{action}'. Use one of: {', '.join(ADDON_ACTIONS)}")
        self.guard.check_maintenance(
            f"{action} add-on {slug}", names=[f"addon.{slug.lower()}"]
        ).raise_if_blocked()
        before = await self.addon_info(slug)
        await self.client.supervisor("POST", f"/addons/{slug}/{action}", json={} if action == "update" else None)
        after = await self.addon_info(slug)
        return {"addon": slug, "action": action, "state_before": before.get("state"),
                "state_after": after.get("state"), "version": after.get("version")}

    async def host_action(self, action: str) -> dict[str, Any]:
        if action not in ("reboot", "shutdown"):
            raise HAError("Host action must be 'reboot' or 'shutdown'.")
        self.guard.check_maintenance(
            f"host {action}", scopes=[f"hassio.host_{action}"]
        ).raise_if_blocked()
        await self.client.supervisor("POST", f"/host/{action}")
        return {"host": action, "note": "The Raven host is going down; this connector drops until it is back."}

    # ================================================================== backups
    async def create_backup(self) -> dict[str, Any]:  # overrides the service-based version
        if not self.settings.supervisor_url:
            return await self._create_backup_via_service()  # type: ignore[attr-defined]
        self.guard.check_maintenance("create backup").raise_if_blocked()
        name = f"Raven {datetime.now().strftime('%Y-%m-%d %H:%M')}"
        data = await self.client.supervisor(
            "POST", "/backups/new/full", json={"name": name, "background": True}
        )
        return {
            "started": name,
            "job_id": (data or {}).get("job_id"),
            "note": "Running in the background. Check with backup_status.",
        }

    async def backup_status(self, *, job_id: str | None = None) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if job_id:
            job = await self.client.supervisor("GET", f"/jobs/{job_id}")
            out["job"] = {k: (job or {}).get(k) for k in ("name", "done", "progress", "stage", "errors")}
        data = await self.client.supervisor("GET", "/backups")
        backups = sorted((data or {}).get("backups", []), key=lambda b: b.get("date", ""), reverse=True)
        out["recent"] = [
            {k: b.get(k) for k in ("slug", "name", "date", "type", "size", "location")} for b in backups[:5]
        ]
        return out

    # ================================================================== integrations
    async def _entry(self, entry_id: str) -> dict[str, Any]:
        for e in await self.client.list_config_entries():
            if e.get("entry_id") == entry_id:
                return e
        raise HANotFoundError(f"No config entry with id '{entry_id}'. Use list_config_entries.")

    async def integration_flow(
        self,
        entry_id: str,
        *,
        kind: str = "options",
        flow_id: str | None = None,
        user_input: dict[str, Any] | None = None,
        abort: bool = False,
    ) -> dict[str, Any]:
        """Drive an integration's options or reconfigure flow one step at a time."""
        if kind not in ("options", "reconfigure"):
            raise HAError("kind must be 'options' (settings) or 'reconfigure' (host/IP/credentials).")
        entry = await self._entry(entry_id)
        self.guard.check_maintenance(
            f"{kind} flow for {entry.get('domain')}", names=[f"config_entry.{entry.get('domain', '')}"]
        ).raise_if_blocked()
        if abort and flow_id:
            await self.client.flow_abort(kind, flow_id)
            return {"aborted": flow_id}
        if not flow_id:
            if kind == "options":
                flow = await self.client.options_flow_start(entry_id)
            else:
                flow = await self.client.config_flow_start(entry["domain"], entry_id)
        elif kind == "options":
            flow = await self.client.options_flow_step(flow_id, user_input or {})
        else:
            flow = await self.client.config_flow_step(flow_id, user_input or {})
        out = {"entry": entry.get("title"), "domain": entry.get("domain"), "kind": kind, **_flow_summary(flow)}
        if flow and flow.get("type") in ("create_entry", "abort"):
            after = await self._entry(entry_id) if flow.get("type") == "create_entry" else entry
            out["entry_state"] = after.get("state")
        return out

    async def set_integration_enabled(self, entry_id: str, enabled: bool) -> dict[str, Any]:
        entry = await self._entry(entry_id)
        self.guard.check_maintenance(
            f"{'enable' if enabled else 'disable'} {entry.get('domain')}",
            names=[f"config_entry.{entry.get('domain', '')}"],
        ).raise_if_blocked()
        await self.client.set_config_entry_disabled(entry_id, not enabled)
        after = await self._entry(entry_id)
        return {"entry": entry.get("title"), "enabled": enabled, "state": after.get("state")}

    async def delete_integration(self, entry_id: str, *, dry_run: bool = False) -> dict[str, Any]:
        entry = await self._entry(entry_id)
        decision = self.guard.check_maintenance(
            f"deleting integration '{entry.get('title')}' ({entry.get('domain')}) is restricted",
            scopes=[f"config_entry/{entry_id}"],
            names=[f"config_entry.{entry.get('domain', '')}"],
        )
        if dry_run:
            return {"dry_run": True, "would_delete": entry, "allowed": decision.allowed, "reason": decision.reason}
        decision.raise_if_blocked()
        await self.client.delete_config_entry(entry_id)
        return {"deleted": {k: entry.get(k) for k in ("entry_id", "domain", "title")}}

    # ================================================================== registries
    async def update_entity(
        self,
        entity_id: str,
        *,
        name: str | None = None,
        area_id: str | None = None,
        new_entity_id: str | None = None,
        enabled: bool | None = None,
        hidden: bool | None = None,
        icon: str | None = None,
    ) -> dict[str, Any]:
        self.guard.check_maintenance(f"update entity {entity_id}", names=[entity_id]).raise_if_blocked()
        payload: dict[str, Any] = {"entity_id": entity_id}
        if name is not None:
            payload["name"] = name or None  # "" resets to the default name
        if area_id is not None:
            payload["area_id"] = area_id or None
        if new_entity_id:
            payload["new_entity_id"] = new_entity_id
        if enabled is not None:
            payload["disabled_by"] = None if enabled else "user"
        if hidden is not None:
            payload["hidden_by"] = "user" if hidden else None
        if icon is not None:
            payload["icon"] = icon or None
        if len(payload) == 1:
            raise HAError("Nothing to change: pass name, area_id, new_entity_id, enabled, hidden or icon.")
        result = await self.client.ws_command("config/entity_registry/update", **payload)
        entry = (result or {}).get("entity_entry", result) or {}
        return {k: entry.get(k) for k in ("entity_id", "name", "area_id", "disabled_by", "hidden_by", "icon")}

    async def update_device(
        self,
        device_id: str,
        *,
        name: str | None = None,
        area_id: str | None = None,
        enabled: bool | None = None,
    ) -> dict[str, Any]:
        self.guard.check_maintenance(f"update device {device_id}", names=[f"device.{device_id}"]).raise_if_blocked()
        payload: dict[str, Any] = {"device_id": device_id}
        if name is not None:
            payload["name_by_user"] = name or None
        if area_id is not None:
            payload["area_id"] = area_id or None
        if enabled is not None:
            payload["disabled_by"] = None if enabled else "user"
        if len(payload) == 1:
            raise HAError("Nothing to change: pass name, area_id or enabled.")
        d = await self.client.ws_command("config/device_registry/update", **payload) or {}
        return {k: d.get(k) for k in ("id", "name", "name_by_user", "area_id", "disabled_by")}

    async def remove_device(self, device_id: str, *, dry_run: bool = False) -> dict[str, Any]:
        """Remove a dead device from each integration that still lists it."""
        devices = await self.client.list_devices()
        dev = next((d for d in devices if d.get("id") == device_id), None)
        if not dev:
            raise HANotFoundError(f"No device with id '{device_id}'. Use list_devices.")
        decision = self.guard.check_maintenance(f"remove device {device_id}", names=[f"device.{device_id}"])
        entries = dev.get("config_entries") or []
        if dry_run:
            return {"dry_run": True, "device": dev.get("name_by_user") or dev.get("name"),
                    "config_entries": entries, "allowed": decision.allowed, "reason": decision.reason}
        decision.raise_if_blocked()
        removed, refused = [], []
        for entry_id in entries:
            try:
                await self.client.ws_command(
                    "config/device_registry/remove_config_entry", device_id=device_id, config_entry_id=entry_id
                )
                removed.append(entry_id)
            except HAError as exc:
                refused.append({"config_entry": entry_id, "error": str(exc)})
        out: dict[str, Any] = {"device": dev.get("name_by_user") or dev.get("name"), "removed_from": removed}
        if refused:
            out["refused"] = refused
            out["note"] = "Some integrations refuse removal while the device is still reachable; delete it in that integration."
        return out

    # ================================================================== health
    async def health_report(self, *, top: int = 15) -> dict[str, Any]:
        states = await self.client.get_states()
        reg = await self.client.list_entity_registry()
        platform = {e["entity_id"]: e.get("platform") for e in reg}
        disabled = {e["entity_id"] for e in reg if e.get("disabled_by")}
        bad: dict[str, list[str]] = defaultdict(list)
        counts: Counter[str] = Counter()
        for s in states:
            eid = s["entity_id"]
            if s.get("state") in ("unavailable", "unknown") and eid not in disabled:
                key = platform.get(eid) or eid.split(".", 1)[0]
                counts[f"{s['state']}"] += 1
                bad[key].append(f"{eid} ({s['state']})")
        entries = await self.client.list_config_entries()
        failing = [
            {k: e.get(k) for k in ("entry_id", "domain", "title", "state", "reason")}
            for e in entries
            if e.get("state") not in ("loaded",) and not e.get("disabled_by")
        ]
        try:
            issues_raw = await self.client.ws_command("repairs/list_issues")
            issues = [
                {k: i.get(k) for k in ("domain", "issue_id", "severity", "translation_key")}
                for i in (issues_raw or {}).get("issues", [])
                if not i.get("dismissed_version") and not i.get("ignored")
            ]
        except HAError:
            issues = []
        by_integration = sorted(bad.items(), key=lambda kv: -len(kv[1]))
        return {
            "entities": len(states),
            "unavailable": counts["unavailable"],
            "unknown": counts["unknown"],
            "worst_integrations": [
                {"integration": k, "count": len(v), "examples": v[:5]} for k, v in by_integration[:top]
            ],
            "integrations_not_loaded": failing,
            "repairs": issues,
        }

    # ================================================================== helpers
    async def helper(
        self,
        domain: str,
        action: str,
        *,
        helper_id: str | None = None,
        config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Create, update, delete or list UI helpers (input_boolean, timer, schedule, ...)."""
        if domain not in HELPER_DOMAINS:
            raise HAError(f"Unknown helper type '{domain}'. Use one of: {', '.join(HELPER_DOMAINS)}")
        if action == "list":
            return {"helpers": await self.client.ws_command(f"{domain}/list")}
        if action not in ("create", "update", "delete"):
            raise HAError("action must be list, create, update or delete.")
        self.guard.check_maintenance(f"{action} {domain}", names=[f"{domain}.{helper_id or ''}"]).raise_if_blocked()
        if action == "create":
            result = await self.client.ws_command(f"{domain}/create", **(config or {}))
        elif not helper_id:
            raise HAError(f"{action} needs helper_id (the 'id' from action='list').")
        elif action == "update":
            result = await self.client.ws_command(f"{domain}/update", **{f"{domain}_id": helper_id}, **(config or {}))
        else:
            result = await self.client.ws_command(f"{domain}/delete", **{f"{domain}_id": helper_id})
        return {"action": action, "domain": domain, "result": result}

    # ================================================================== dashboards
    async def dashboards(self) -> list[dict[str, Any]]:
        rows = await self.client.ws_command("lovelace/dashboards/list") or []
        return [{"url_path": None, "title": "Overview (default)"}] + [
            {k: d.get(k) for k in ("url_path", "title", "mode", "icon")} for d in rows
        ]

    async def get_dashboard(self, url_path: str | None = None) -> dict[str, Any]:
        return await self.client.ws_command("lovelace/config", url_path=url_path or None, force=False)

    async def save_dashboard(
        self, config: dict[str, Any], *, url_path: str | None = None, dry_run: bool = False
    ) -> dict[str, Any]:
        decision = self.guard.check_maintenance(f"save dashboard {url_path or 'default'}")
        try:
            previous = await self.get_dashboard(url_path)
        except HAError:
            previous = None
        if dry_run:
            return {"dry_run": True, "allowed": decision.allowed, "reason": decision.reason,
                    "views_before": len((previous or {}).get("views", [])),
                    "views_after": len(config.get("views", []))}
        decision.raise_if_blocked()
        await self.client.ws_command("lovelace/config/save", url_path=url_path or None, config=config)
        return {"saved": url_path or "default", "previous": previous}

    # ================================================================== files
    def _root(self) -> Path:
        if not self.settings.config_dir:
            raise HAError("File access is not configured (HASS_CONFIG_DIR is empty).")
        return Path(self.settings.config_dir).resolve()

    def _resolve(self, rel: str) -> tuple[Path, str]:
        root = self._root()
        target = (root / rel.lstrip("/")).resolve()
        if target != root and root not in target.parents:
            raise HAError("Path escapes the Home Assistant config folder.")
        return target, str(target.relative_to(root)) if target != root else "."

    def _sensitive(self, rel: str) -> bool:
        from fnmatch import fnmatchcase

        return any(fnmatchcase(rel, p) or fnmatchcase(Path(rel).name, p) for p in SENSITIVE_FILES)

    async def list_files(self, path: str = "") -> dict[str, Any]:
        target, rel = self._resolve(path)
        if not target.is_dir():
            raise HAError(f"'{rel}' is not a folder.")
        items = []
        for child in sorted(target.iterdir()):
            if child.name == BACKUP_DIR:
                continue
            items.append({"name": child.name + ("/" if child.is_dir() else ""),
                          "size": child.stat().st_size if child.is_file() else None})
        return {"path": rel, "items": items}

    async def read_file(self, path: str) -> dict[str, Any]:
        target, rel = self._resolve(path)
        if self._sensitive(rel):
            self.guard.check_maintenance(
                f"reading '{rel}' puts secrets in the conversation, so it is restricted",
                scopes=[f"file:{rel}"],
            ).raise_if_blocked()
        if not target.is_file():
            raise HANotFoundError(f"No file '{rel}'.")
        if target.suffix.lower() not in TEXT_SUFFIXES:
            raise HAError(f"'{rel}' does not look like a text file.")
        data = target.read_bytes()[:MAX_READ]
        return {"path": rel, "content": data.decode("utf-8", errors="replace"),
                "truncated": target.stat().st_size > MAX_READ}

    async def write_file(self, path: str, content: str, *, dry_run: bool = False) -> dict[str, Any]:
        target, rel = self._resolve(path)
        decision = self.guard.check_maintenance(
            f"writing '{rel}' is restricted", scopes=[f"file:{rel}"], names=[f"file.{rel}"]
        )
        exists = target.is_file()
        if dry_run:
            return {"dry_run": True, "path": rel, "exists": exists, "allowed": decision.allowed,
                    "reason": decision.reason, "bytes": len(content.encode())}
        decision.raise_if_blocked()
        backup = None
        if exists:
            bdir = self._root() / BACKUP_DIR / Path(rel).parent
            bdir.mkdir(parents=True, exist_ok=True)
            backup = bdir / f"{target.name}.{time.strftime('%Y%m%d-%H%M%S')}"
            shutil.copy2(target, backup)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".ravencorvus.tmp")
        tmp.write_text(content, encoding="utf-8")
        tmp.replace(target)
        out: dict[str, Any] = {"written": rel, "bytes": len(content.encode()),
                               "backup": str(backup.relative_to(self._root())) if backup else None}
        if target.suffix.lower() in (".yaml", ".yml") and not rel.startswith(("www/", "custom_components/")):
            try:
                out["check_config"] = await self.check_config()  # type: ignore[attr-defined]
            except HAError as exc:
                out["check_config"] = {"error": str(exc)}
            if (out["check_config"] or {}).get("result") == "invalid":
                out["note"] = "Config is INVALID. Restore the backup (restore_file) before any restart."
        return out

    async def restore_file(self, path: str, backup: str) -> dict[str, Any]:
        """Put a backup made by write_file back in place."""
        target, rel = self._resolve(path)
        bpath, brel = self._resolve(backup)
        if not brel.startswith(BACKUP_DIR + "/") or not bpath.is_file():
            raise HAError(f"'{brel}' is not a RavenCorvus backup.")
        self.guard.check_maintenance(
            f"restoring '{rel}' is restricted", scopes=[f"file:{rel}"]
        ).raise_if_blocked()
        shutil.copy2(bpath, target)
        return {"restored": rel, "from": brel}

    # ================================================================== escape hatch
    async def raw_api(
        self,
        kind: str,
        *,
        path_or_type: str,
        method: str = "GET",
        payload: dict[str, Any] | None = None,
    ) -> Any:
        """Direct REST, WebSocket or Supervisor call for anything the other tools lack.
        Restricted (target 'raw.api'): it bypasses every other check."""
        self.guard.check_maintenance(
            "the raw API bypasses every other check, so it is restricted", scopes=["raw.api"]
        ).raise_if_blocked()
        if kind == "ws":
            return await self.client.ws_command(path_or_type, **(payload or {}))
        if kind == "rest":
            return await self.client._json(method.upper(), path_or_type, json=payload)  # noqa: SLF001
        if kind == "supervisor":
            return await self.client.supervisor(method.upper(), path_or_type, json=payload)
        raise HAError("kind must be ws, rest or supervisor.")
