"""The house answers an incantation with its lights.

- Escalation: every light pulses red twice, then returns to how it was. The accent light then
  glows a dim red for as long as Escalation is open.
- Override: the override light (kitchen) pulses red twice.
- Stand-down or expiry: lights fade into a calm blue, pulse it, then return to how they were.

Lights in a quiet area (default: any area whose name contains "bedroom") sit it out during
quiet hours (default 22:00-07:00, house time). Everything is best effort: a light that fails
never blocks or fails the grant itself.
"""

from __future__ import annotations

import asyncio
import sys
from datetime import datetime, time as dtime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover
    from .client import HAClient
    from .config import Settings

RED = [255, 0, 0]
BLUE = [40, 90, 255]
SNAPSHOT = "raven_snapshot"
ACCENT_SNAPSHOT = "raven_accent"
NOTIFY_ID = "raven_elevation"


def _parse_hours(spec: str) -> tuple[dtime, dtime] | None:
    try:
        a, b = (p.strip() for p in spec.split("-", 1))
        return dtime.fromisoformat(a), dtime.fromisoformat(b)
    except (ValueError, AttributeError):
        return None


def in_quiet_hours(spec: str, now: dtime) -> bool:
    hours = _parse_hours(spec)
    if not hours:
        return False
    start, end = hours
    if start <= end:
        return start <= now < end
    return now >= start or now < end  # wraps midnight


class LightShow:
    def __init__(
        self,
        client: "HAClient",
        settings: "Settings",
        *,
        sleep=asyncio.sleep,  # noqa: ANN001 - injectable for tests
        now=None,  # noqa: ANN001 - callable returning house-local time
    ) -> None:
        self.client = client
        self.s = settings
        self.sleep = sleep
        self.now = now

    async def _svc(self, domain: str, service: str, data: dict[str, Any]) -> None:
        try:
            await self.client.call_service(domain, service, data)
        except Exception as exc:  # noqa: BLE001 - best effort by design
            print(f"ravencorvus lights: {domain}.{service} failed: {exc}", file=sys.stderr)

    async def _local_time(self) -> dtime:
        if self.now:
            return self.now()
        try:
            iso = await self.client.render_template("{{ now().isoformat() }}")
            return datetime.fromisoformat(str(iso).strip()).time()
        except Exception:  # noqa: BLE001
            return datetime.now().time()

    async def house_lights(self) -> list[str]:
        states = await self.client.get_states()
        lights = [
            s["entity_id"]
            for s in states
            if s["entity_id"].startswith("light.") and s.get("state") not in ("unavailable", "unknown")
        ]
        if self.s.quiet_areas and in_quiet_hours(self.s.quiet_hours, await self._local_time()):
            try:
                areas = await self.client.entity_area_map()
            except Exception:  # noqa: BLE001
                areas = {}
            quiet = {
                eid
                for eid, a in areas.items()
                if any(q in str(a.get("area", "")).lower() for q in self.s.quiet_areas)
            }
            lights = [e for e in lights if e not in quiet and not any(q in e for q in self.s.quiet_areas)]
        return lights

    async def _pulse(self, lights: list[str], rgb: list[int], *, times: int, fade: float = 0) -> None:
        if not lights:
            return
        await self._svc("scene", "create", {"scene_id": SNAPSHOT, "snapshot_entities": lights})
        for _ in range(times):
            await self._svc(
                "light", "turn_on",
                {"entity_id": lights, "rgb_color": rgb, "brightness": 230, "transition": fade},
            )
            await self.sleep(0.9 + fade)
            await self._svc(
                "light", "turn_on",
                {"entity_id": lights, "rgb_color": rgb, "brightness": 60, "transition": fade or 0.3},
            )
            await self.sleep(0.6 + fade)
        await self._svc("scene", "turn_on", {"entity_id": f"scene.{SNAPSHOT}", "transition": fade or 0.5})

    async def _log(self, message: str) -> None:
        await self._svc("logbook", "log", {"name": "Raven", "message": message})

    # ------------------------------------------------------------------ public
    async def escalation(self, minutes: float) -> None:
        await self._log(f"Escalation granted for {minutes:g} minutes")
        await self._svc(
            "persistent_notification", "create",
            {"notification_id": NOTIFY_ID, "title": "Raven is escalated",
             "message": f"Escalation open for {minutes:g} minutes. Say \"Corvus dormit\" to end it."},
        )
        if not self.s.elevation_lights:
            return
        await self._pulse(await self.house_lights(), RED, times=2)
        if self.s.accent_light:
            await self._svc(
                "scene", "create", {"scene_id": ACCENT_SNAPSHOT, "snapshot_entities": [self.s.accent_light]}
            )
            await self._svc(
                "light", "turn_on", {"entity_id": self.s.accent_light, "rgb_color": RED, "brightness": 40}
            )

    async def override(self, scope: str, minutes: float) -> None:
        await self._log(f"Override granted for {scope} ({minutes:g} minutes)")
        if self.s.elevation_lights and self.s.override_light:
            await self._pulse([self.s.override_light], RED, times=2)

    async def stand_down(self, *, escalation_ended: bool, reason: str = "stand-down") -> None:
        await self._log(f"Raven stands down ({reason})")
        await self._svc("persistent_notification", "dismiss", {"notification_id": NOTIFY_ID})
        if not self.s.elevation_lights:
            return
        if escalation_ended and self.s.accent_light:
            await self._svc("scene", "turn_on", {"entity_id": f"scene.{ACCENT_SNAPSHOT}"})
            await self.sleep(0.5)
        # Fade into calm blue, one slow pulse, then fade back to how things were.
        await self._pulse(await self.house_lights(), BLUE, times=1, fade=1.5)
