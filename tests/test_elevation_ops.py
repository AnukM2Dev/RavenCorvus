from datetime import time

import pytest

from ha_mcp.config import ConfigError, Settings
from ha_mcp.lights import BLUE, RED
from ha_mcp.safety import GuardError

ESC = "From the World Ash, hrafnkell"


async def _nosleep(_):
    return None


@pytest.fixture
def elevated_ops(make_ops):
    def _make(clock=time(12, 0), **kw):
        ops = make_ops(escalation_secret="hrafnkell", override_secret="quill",
                       accent_light="light.kitchen", override_light="light.kitchen", **kw)
        ops.inline_shows = True
        ops.lights.sleep = _nosleep
        ops.lights.now = lambda: clock
        return ops
    return _make


def colours(ha):
    return [c[2].get("rgb_color") for c in ha.service_calls if c[:2] == ("light", "turn_on")]


async def test_escalation_unlocks_and_pulses_red_then_accent(elevated_ops, ha):
    ops = elevated_ops()
    with pytest.raises(GuardError, match="RESTRICTED"):
        await ops.call_service("lock", "unlock", {"entity_id": "lock.front_door"})
    out = await ops.invoke(ESC)
    assert out["granted"] == "escalation"
    assert RED in colours(ha) and BLUE not in colours(ha)
    assert ("scene", "create") in [c[:2] for c in ha.service_calls]
    assert ("persistent_notification", "create") in [c[:2] for c in ha.service_calls]
    res = await ops.call_service("lock", "unlock", {"entity_id": "lock.front_door"})
    assert res["called"] == "lock.unlock"
    assert (await ops.ha_status())["elevation"]["escalated"] is True


async def test_stand_down_goes_calm_blue_and_relocks_policy(elevated_ops, ha):
    ops = elevated_ops()
    await ops.invoke(ESC)
    ha.service_calls.clear()
    out = await ops.invoke("Corvus dormit")
    assert out["stood_down"] and out["had_grants"]
    assert BLUE in colours(ha)
    assert ("persistent_notification", "dismiss") in [c[:2] for c in ha.service_calls]
    with pytest.raises(GuardError, match="RESTRICTED"):
        await ops.call_service("lock", "unlock", {"entity_id": "lock.front_door"})


async def test_override_pulses_only_the_override_light(elevated_ops, ha):
    ops = elevated_ops()
    out = await ops.invoke("One feather quill", target="lock.front_door")
    assert out["scope"] == "lock.front_door"
    targets = {str(c[2].get("entity_id")) for c in ha.service_calls if c[:2] == ("light", "turn_on")}
    assert targets == {"['light.kitchen']"}


async def test_bedroom_sits_out_during_quiet_hours(elevated_ops, ha):
    ops = elevated_ops(clock=time(23, 30))
    await ops.invoke(ESC)
    pulsed = [c[2]["entity_id"] for c in ha.service_calls if c[:2] == ("light", "turn_on")][0]
    assert "light.kitchen" in pulsed and "light.bedroom" not in pulsed


async def test_bedroom_included_by_day(elevated_ops, ha):
    ops = elevated_ops(clock=time(12, 0))
    await ops.invoke(ESC)
    pulsed = [c[2]["entity_id"] for c in ha.service_calls if c[:2] == ("light", "turn_on")][0]
    assert "light.bedroom" in pulsed


async def test_lights_can_be_switched_off(elevated_ops, ha):
    ops = elevated_ops(elevation_lights=False)
    await ops.invoke(ESC)
    assert colours(ha) == []


async def test_wrong_secret_surfaces_as_guard_error(elevated_ops):
    with pytest.raises(GuardError, match="not complete"):
        await elevated_ops().invoke("From the World Ash nope")


def test_settings_from_env(monkeypatch):
    monkeypatch.setenv("HASS_URL", "http://ha")
    monkeypatch.setenv("HASS_TOKEN", "t")
    monkeypatch.setenv("HASS_ESCALATION_SECRET", "a")
    monkeypatch.setenv("HASS_OVERRIDE_SECRET", "b")
    monkeypatch.setenv("HASS_ESCALATION_MINUTES", "20")
    monkeypatch.setenv("HASS_ESCALATION_OPENERS", "Rise, ravens|Wake")
    s = Settings.from_env()
    assert s.escalation_minutes == 20 and s.escalation_openers == ("Rise, ravens", "Wake")
    assert s.allow_config_writes is True
    monkeypatch.setenv("HASS_OVERRIDE_SECRET", "A")
    with pytest.raises(ConfigError, match="differ"):
        Settings.from_env()
