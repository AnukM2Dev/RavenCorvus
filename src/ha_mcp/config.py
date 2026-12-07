"""Environment-driven settings.

The operator, not the agent, sets the safety boundary. Everything here is read
from environment variables so it can be pinned in the MCP server config.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field

# Restricted: a write here needs an Override (one function) or an Escalation (system wide).
DEFAULT_RESTRICTED_DOMAINS: frozenset[str] = frozenset({"lock", "alarm_control_panel"})
# Kept for backwards compatibility with older imports.
DEFAULT_SENSITIVE_DOMAINS = DEFAULT_RESTRICTED_DOMAINS
# Entities where switching *off* is restricted (camera recording/detection in Frigate).
DEFAULT_RESTRICTED_OFF: frozenset[str] = frozenset(
    {"camera.*", "switch.*_recordings", "switch.*_detect", "switch.*_snapshots"}
)
# Services that take the whole house down.
DEFAULT_RESTRICTED_SERVICES: frozenset[str] = frozenset(
    {"hassio.host_reboot", "hassio.host_shutdown", "homeassistant.stop"}
)
# The spoken openers. The secret word that follows is set by the operator.
DEFAULT_ESCALATION_OPENERS: tuple[str, ...] = (
    "From the World-Ash I call the unkindness: rise, and see all.",
    "From the World Ash",
)
DEFAULT_OVERRIDE_OPENERS: tuple[str, ...] = ("One feather",)
DEFAULT_STAND_DOWN: tuple[str, ...] = ("Corvus dormit",)

# The alarm response must never be edited by the agent.
DEFAULT_PROTECTED_CONFIG: frozenset[str] = frozenset({"*panic*"})

_TRUE = {"1", "true", "yes", "on"}


def _flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in _TRUE


def _phrases(name: str, default: tuple[str, ...]) -> tuple[str, ...]:
    """Phrases are '|'-separated because the openers themselves contain commas."""
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return tuple(p.strip() for p in raw.split("|") if p.strip())


def _num(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a number") from exc


def _csv(name: str) -> frozenset[str]:
    raw = os.environ.get(name, "")
    return frozenset(p.strip().lower() for p in raw.split(",") if p.strip())


class ConfigError(RuntimeError):
    """Raised when required configuration is missing or invalid."""


@dataclass(frozen=True)
class Settings:
    url: str
    token: str = field(repr=False)
    verify_tls: bool = True
    timeout: float = 15.0
    read_only: bool = False
    allowed_domains: frozenset[str] = frozenset()  # empty = every domain
    denied_entities: frozenset[str] = frozenset()  # never written, even when escalated
    # Domains the operator has taken out of the restricted tier (no incantation needed).
    allow_sensitive: frozenset[str] = frozenset()
    restricted_domains: frozenset[str] = DEFAULT_RESTRICTED_DOMAINS
    restricted_off: frozenset[str] = DEFAULT_RESTRICTED_OFF
    restricted_services: frozenset[str] = DEFAULT_RESTRICTED_SERVICES
    allow_config_writes: bool = True
    # Config items (id or alias globs) whose edit/delete is restricted, e.g. PANIC.
    protected_config: frozenset[str] = DEFAULT_PROTECTED_CONFIG
    # ---- Override / Escalation. An empty secret leaves that tier unavailable.
    escalation_secret: str = field(default="", repr=False)
    override_secret: str = field(default="", repr=False)
    escalation_openers: tuple[str, ...] = DEFAULT_ESCALATION_OPENERS
    override_openers: tuple[str, ...] = DEFAULT_OVERRIDE_OPENERS
    stand_down_phrases: tuple[str, ...] = DEFAULT_STAND_DOWN
    escalation_minutes: float = 15.0
    override_minutes: float = 5.0
    max_failed_incantations: int = 5
    lockout_minutes: float = 15.0
    # ---- Light response
    elevation_lights: bool = True
    accent_light: str = "light.family_room_wall_lamp"
    override_light: str = "light.kitchen_lights"
    quiet_areas: frozenset[str] = frozenset({"bedroom"})  # substring of an area name
    quiet_hours: str = "22:00-07:00"
    # ---- Maintenance
    supervisor_url: str = ""  # e.g. http://supervisor inside the add-on; empty = no Supervisor tools
    config_dir: str = ""  # HA config folder mounted in the add-on (/homeassistant); empty = no file tools

    @property
    def sensitive_domains(self) -> frozenset[str]:  # backwards-compatible name
        return self.restricted_domains

    @property
    def rest_base(self) -> str:
        return f"{self.url}/api"

    @property
    def ws_url(self) -> str:
        scheme = "wss" if self.url.startswith("https://") else "ws"
        host = self.url.split("://", 1)[1]
        if host.endswith("/core"):  # HA Supervisor proxy (add-on): ws://supervisor/core/websocket
            return f"{scheme}://{host}/websocket"
        return f"{scheme}://{host}/api/websocket"

    @classmethod
    def from_env(cls) -> "Settings":
        url = os.environ.get("HASS_URL", "").strip().rstrip("/")
        token = os.environ.get("HASS_TOKEN", "").strip()
        if not url:
            raise ConfigError("HASS_URL is not set (e.g. http://homeassistant.local:8123)")
        if not token:
            raise ConfigError("HASS_TOKEN is not set (create a long-lived access token)")
        if not url.startswith(("http://", "https://")):
            raise ConfigError("HASS_URL must start with http:// or https://")

        try:
            timeout = float(os.environ.get("HASS_TIMEOUT", "15"))
        except ValueError as exc:
            raise ConfigError("HASS_TIMEOUT must be a number of seconds") from exc

        restricted = _csv("HASS_RESTRICTED_DOMAINS") or DEFAULT_RESTRICTED_DOMAINS
        raw_sensitive = os.environ.get("HASS_ALLOW_SENSITIVE_DOMAINS", "").strip().lower()
        if raw_sensitive in _TRUE or raw_sensitive == "all":
            allow_sensitive = restricted
        else:
            allow_sensitive = _csv("HASS_ALLOW_SENSITIVE_DOMAINS")
        esc = os.environ.get("HASS_ESCALATION_SECRET", "").strip()
        ovr = os.environ.get("HASS_OVERRIDE_SECRET", "").strip()
        if esc and ovr and esc.lower() == ovr.lower():
            raise ConfigError("HASS_ESCALATION_SECRET and HASS_OVERRIDE_SECRET must differ")

        return cls(
            url=url,
            token=token,
            verify_tls=_flag("HASS_VERIFY_TLS", True),
            timeout=timeout,
            read_only=_flag("HASS_READ_ONLY", False),
            allowed_domains=_csv("HASS_ALLOWED_DOMAINS"),
            denied_entities=_csv("HASS_DENIED_ENTITIES"),
            allow_sensitive=allow_sensitive,
            allow_config_writes=_flag("HASS_ALLOW_CONFIG_WRITES", True),
            protected_config=(
                _csv("HASS_PROTECTED_CONFIG")
                if "HASS_PROTECTED_CONFIG" in os.environ
                else DEFAULT_PROTECTED_CONFIG
            ),
            restricted_domains=restricted,
            restricted_off=(
                _csv("HASS_RESTRICTED_OFF")
                if "HASS_RESTRICTED_OFF" in os.environ
                else DEFAULT_RESTRICTED_OFF
            ),
            restricted_services=(
                _csv("HASS_RESTRICTED_SERVICES")
                if "HASS_RESTRICTED_SERVICES" in os.environ
                else DEFAULT_RESTRICTED_SERVICES
            ),
            escalation_secret=esc,
            override_secret=ovr,
            escalation_openers=_phrases("HASS_ESCALATION_OPENERS", DEFAULT_ESCALATION_OPENERS),
            override_openers=_phrases("HASS_OVERRIDE_OPENERS", DEFAULT_OVERRIDE_OPENERS),
            stand_down_phrases=_phrases("HASS_STAND_DOWN_PHRASES", DEFAULT_STAND_DOWN),
            escalation_minutes=_num("HASS_ESCALATION_MINUTES", 15.0),
            override_minutes=_num("HASS_OVERRIDE_MINUTES", 5.0),
            max_failed_incantations=int(_num("HASS_MAX_FAILED_INCANTATIONS", 5)),
            lockout_minutes=_num("HASS_LOCKOUT_MINUTES", 15.0),
            elevation_lights=_flag("HASS_ELEVATION_LIGHTS", True),
            accent_light=os.environ.get("HASS_ACCENT_LIGHT", "light.family_room_wall_lamp").strip(),
            override_light=os.environ.get("HASS_OVERRIDE_LIGHT", "light.kitchen_lights").strip(),
            quiet_areas=(
                _csv("HASS_QUIET_AREAS") if "HASS_QUIET_AREAS" in os.environ else frozenset({"bedroom"})
            ),
            quiet_hours=os.environ.get("HASS_QUIET_HOURS", "22:00-07:00").strip(),
            supervisor_url=os.environ.get("HASS_SUPERVISOR_URL", "").strip().rstrip("/"),
            config_dir=os.environ.get("HASS_CONFIG_DIR", "").strip().rstrip("/"),
        )
