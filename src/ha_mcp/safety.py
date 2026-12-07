"""Write guard: two tiers.

Normal writes go straight through. Restricted writes need an Override (one named function)
or an Escalation (system wide), granted by ``elevation.Elevation``. Order (first failure wins):

1. HASS_READ_ONLY        - every write is refused
2. HASS_DENIED_ENTITIES  - entity ids / globs never written, not even when escalated
3. HASS_ALLOWED_DOMAINS  - optional allowlist (empty = every domain)
4. restricted            - lock / alarm_control_panel, turning cameras or Frigate
                           recording/detection off, host reboot/shutdown, protected config
                           (PANIC) and configs that act on a restricted domain: need a grant

A restricted refusal says which incantation tier and which Override target would allow it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from typing import TYPE_CHECKING, Any, Iterable

from .config import Settings

if TYPE_CHECKING:  # pragma: no cover
    from .elevation import Elevation

# Services that switch something off (used for the "cameras off" rule).
_OFF_SERVICES = frozenset(
    {"turn_off", "toggle", "disable_motion_detection", "disable", "stop"}
)


class GuardError(PermissionError):
    """A write was blocked by policy. The message names what would permit it."""


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reason: str = ""
    entities: tuple[str, ...] = field(default_factory=tuple)
    domains: tuple[str, ...] = field(default_factory=tuple)
    # Restricted scopes the call touches (granted or not), e.g. ("lock.front_door",).
    restricted: tuple[str, ...] = field(default_factory=tuple)

    def raise_if_blocked(self) -> None:
        if not self.allowed:
            raise GuardError(self.reason)


def entity_domain(entity_id: str) -> str:
    return entity_id.split(".", 1)[0].strip().lower()


def extract_entity_ids(data: dict[str, Any] | None) -> list[str]:
    """Pull entity ids out of a service payload (top level or under ``target``)."""
    if not data:
        return []
    found: list[str] = []
    for container in (data, data.get("target") if isinstance(data.get("target"), dict) else None):
        if not container:
            continue
        raw = container.get("entity_id")
        if raw is None:
            continue
        if isinstance(raw, str):
            found.extend(p.strip() for p in raw.split(",") if p.strip())
        elif isinstance(raw, Iterable):
            found.extend(str(p).strip() for p in raw if str(p).strip())
    return found


def restricted_message(what: str, scopes: Iterable[str]) -> str:
    scopes = list(scopes)
    target = scopes[0] if len(scopes) == 1 else ", ".join(scopes)
    return (
        f"RESTRICTED: {what}. This needs an Override for '{target}' or an Escalation. Ask the user "
        "to speak the incantation, then call `invoke` with exactly what they said"
        + (f" and target='{scopes[0]}'" if len(scopes) == 1 else "")
        + ". Never reuse or guess an incantation."
    )


class WriteGuard:
    def __init__(self, settings: Settings, elevation: "Elevation | None" = None) -> None:
        self.s = settings
        self.elevation = elevation

    # ---------------------------------------------------------------- helpers
    def _denied(self, entity_id: str) -> str | None:
        eid = entity_id.lower()
        for pattern in self.s.denied_entities:
            if fnmatchcase(eid, pattern):
                return pattern
        return None

    def _restricted_domain(self, domain: str) -> bool:
        return domain in self.s.restricted_domains and domain not in self.s.allow_sensitive

    # Back-compat name used by older call sites.
    _sensitive_blocked = _restricted_domain

    def _block(self, reason: str, **kw: Any) -> Decision:
        return Decision(False, reason, **kw)

    def _gate(self, what: str, scopes: list[str], **ctx: Any) -> Decision:
        """Allow if no restricted scopes, or every one is covered by a grant."""
        scopes = sorted(dict.fromkeys(scopes))
        if not scopes:
            return Decision(True, "allowed", **ctx)
        missing = self.elevation.permits(scopes) if self.elevation else scopes
        if missing:
            return self._block(restricted_message(what, missing), restricted=tuple(scopes), **ctx)
        return Decision(True, "allowed (elevated)", restricted=tuple(scopes), **ctx)

    def _service_scopes(self, domain: str, service: str, entities: tuple[str, ...]) -> list[str]:
        scopes: list[str] = []
        full = f"{domain}.{service}"
        if full in self.s.restricted_services:
            scopes.append(full)
        named_domains = {entity_domain(e) for e in entities if "." in e}
        for e in entities:
            if "." in e and self._restricted_domain(entity_domain(e)):
                scopes.append(e.lower())
        if self._restricted_domain(domain) and domain not in named_domains:
            # e.g. lock.unlock with an area target: the whole domain is in play.
            scopes.append(f"{domain}.*")
        if service in _OFF_SERVICES:
            for e in entities:
                if any(fnmatchcase(e.lower(), p) for p in self.s.restricted_off):
                    scopes.append(e.lower())
            if domain == "camera" and not entities:
                scopes.append("camera.*")
        return scopes

    # ---------------------------------------------------------------- service calls
    def check_service(
        self, domain: str, service: str, data: dict[str, Any] | None = None
    ) -> Decision:
        domain = domain.strip().lower()
        service = service.strip().lower()
        entities = tuple(extract_entity_ids(data))
        domains = {domain, *(entity_domain(e) for e in entities if "." in e)}
        ctx = {"entities": entities, "domains": tuple(sorted(domains))}

        if self.s.read_only:
            return self._block(
                "Writes are disabled: HASS_READ_ONLY is set. Unset it to allow service calls.", **ctx
            )

        for eid in entities:
            pattern = self._denied(eid)
            if pattern:
                return self._block(
                    f"Entity '{eid}' is on the denylist (HASS_DENIED_ENTITIES matches '{pattern}'). "
                    "Remove that pattern to allow it.",
                    **ctx,
                )
        # HA also exposes scripts as services (script.<object_id>) with no entity_id in the
        # payload, so match the service name too: a 'script.*' pattern must stop those calls.
        pattern = self._denied(f"{domain}.{service}")
        if pattern:
            return self._block(
                f"Service '{domain}.{service}' is on the denylist (HASS_DENIED_ENTITIES matches "
                f"'{pattern}'). Remove that pattern to allow it.",
                **ctx,
            )

        if self.s.allowed_domains:
            for d in sorted(domains):
                if d not in self.s.allowed_domains and d != "homeassistant":
                    return self._block(
                        f"Domain '{d}' is not in HASS_ALLOWED_DOMAINS "
                        f"({', '.join(sorted(self.s.allowed_domains))}). Add it to allow it.",
                        **ctx,
                    )

        scopes = self._service_scopes(domain, service, entities)
        return self._gate(f"'{domain}.{service}' is a restricted action", scopes, **ctx)

    # ---------------------------------------------------------------- set_state
    def check_set_state(self, entity_id: str) -> Decision:
        """A forged lock/alarm state misleads automations and people, so it is restricted too."""
        domain = entity_domain(entity_id)
        return self.check_service(domain, "set_state", {"entity_id": entity_id})

    # ---------------------------------------------------------------- config items
    def check_config_write(
        self,
        kind: str,
        item_id: str,
        config: dict[str, Any] | None,
        existing: dict[str, Any] | None = None,
        *,
        delete: bool = False,
    ) -> Decision:
        """Guard for creating/changing/deleting an automation, script or scene."""
        verb = "delete" if delete else "write"
        if self.s.read_only:
            return self._block(
                f"Writes are disabled: HASS_READ_ONLY is set. Unset it to {verb} {kind} config."
            )
        if kind not in CONFIG_KINDS:
            return self._block(f"Unknown config kind '{kind}'. Use one of: {', '.join(CONFIG_KINDS)}.")
        if not self.s.allow_config_writes:
            return self._block(
                f"Config writes are off (HASS_ALLOW_CONFIG_WRITES=0). Turn them on to {verb} "
                "automations, scripts and scenes."
            )

        if config:
            for text in _walk_strings(config):
                low = text.strip().lower()
                if _DOTTED.match(low):
                    pattern = self._denied(low)
                    if pattern:
                        return self._block(
                            f"Config references '{low}', which is on the denylist "
                            f"(HASS_DENIED_ENTITIES matches '{pattern}')."
                        )

        scopes: list[str] = []
        names = [item_id]
        for body in (config, existing):
            if body and isinstance(body.get("alias"), str):
                names.append(body["alias"])
        for name in names:
            low = name.strip().lower()
            if any(fnmatchcase(low, p) for p in self.s.protected_config):
                scopes.append(f"{kind}/{item_id}".lower())
                break
        if config and not delete:
            for text in _walk_strings_in(config, _ACTION_KEYS):
                low = text.strip().lower()
                if _DOTTED.match(low) and self._restricted_domain(entity_domain(low)):
                    scopes.append(low)
        return self._gate(f"{verb} of {kind} '{item_id}' is restricted", scopes)

    def check_maintenance(
        self, what: str, *, scopes: Iterable[str] = (), names: Iterable[str] = ()
    ) -> Decision:
        """Generic guard for maintenance writes (add-ons, registries, flows, files).

        ``names`` are matched against the denylist (e.g. 'addon.core_adguard',
        'config_entry.tuya'); ``scopes`` are restricted scopes that need a grant.
        """
        if self.s.read_only:
            return self._block(f"Writes are disabled: HASS_READ_ONLY is set ({what}).")
        for name in names:
            pattern = self._denied(name)
            if pattern:
                return self._block(
                    f"'{name}' is on the denylist (HASS_DENIED_ENTITIES matches '{pattern}')."
                )
        return self._gate(what, list(scopes))

    def check_config_entry_reload(self, domain: str) -> Decision:
        if self.s.read_only:
            return self._block("Writes are disabled: HASS_READ_ONLY is set.")
        pattern = self._denied(f"config_entry.{domain.lower()}")
        if pattern:
            return self._block(
                f"Integration '{domain}' is on the denylist (HASS_DENIED_ENTITIES matches '{pattern}')."
            )
        return Decision(True, "allowed")

    # ---------------------------------------------------------------- fire_event
    def check_fire_event(self, event_type: str) -> Decision:
        if self.s.read_only:
            return self._block(
                "Writes are disabled: HASS_READ_ONLY is set. Unset it to allow firing events."
            )
        pattern = self._denied(f"event.{event_type.lower()}")
        if pattern:
            return self._block(
                f"Event '{event_type}' is on the denylist (HASS_DENIED_ENTITIES matches '{pattern}')."
            )
        return Decision(True, "allowed")


CONFIG_KINDS = ("automation", "script", "scene")

# Subtrees of a config body that perform actions (as opposed to triggers/conditions).
_ACTION_KEYS = ("actions", "action", "sequence", "entities")
_DOTTED = re.compile(r"^[a-z_]+\.[a-z0-9_]+$")


def _walk_strings(node: Any) -> Iterable[str]:
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for k, v in node.items():
            yield str(k)
            yield from _walk_strings(v)
    elif isinstance(node, (list, tuple)):
        for v in node:
            yield from _walk_strings(v)


def _walk_strings_in(config: dict[str, Any], keys: tuple[str, ...]) -> Iterable[str]:
    for key in keys:
        if key in config:
            yield from _walk_strings(config[key])
