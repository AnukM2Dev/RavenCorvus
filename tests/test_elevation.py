import pytest

from ha_mcp.elevation import Elevation, ElevationError, normalize, normalize_target
from ha_mcp.lights import in_quiet_hours
from ha_mcp.safety import GuardError, WriteGuard

from .conftest import make_settings

ESC = "From the World-Ash I call the unkindness: rise, and see all. hrafnkell"
ESC_SHORT = "from the world ash hrafnkell"
OVR = "One feather, quill"


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def elev(**kw):
    clock = Clock()
    s = make_settings(escalation_secret="Hrafnkell", override_secret="quill", **kw)
    return Elevation(s, clock=clock), clock, s


def test_normalize_folds_punctuation_and_case():
    assert normalize("From the World-Ash!") == "from the world ash"
    assert normalize_target("Lock") == "lock.*"
    assert normalize_target("automation/PANIC1") == "automation/panic1"


@pytest.mark.parametrize("spoken", [ESC, ESC_SHORT, "FROM THE WORLD-ASH... Hrafnkell"])
def test_escalation_opens_everything_then_expires(spoken):
    e, clock, _ = elev()
    assert e.permits(["lock.front_door"]) == ["lock.front_door"]
    out = e.invoke(spoken)
    assert out["tier"] == "escalation" and out["minutes"] == 15
    assert e.permits(["lock.front_door", "hassio.host_reboot"]) == []
    clock.t += 15 * 60 + 1
    assert e.permits(["lock.front_door"]) == ["lock.front_door"]


def test_opener_without_secret_or_wrong_secret_is_refused():
    e, _, _ = elev()
    with pytest.raises(ElevationError, match="not complete"):
        e.invoke("From the World Ash")
    with pytest.raises(ElevationError, match="not complete"):
        e.invoke("From the World Ash quill")  # the override secret does not escalate
    assert not e.escalated


def test_override_opens_only_its_target():
    e, clock, _ = elev()
    out = e.invoke(OVR, "lock.front_door")
    assert out == {"tier": "override", "scope": "lock.front_door", "minutes": 5}
    assert e.permits(["lock.front_door"]) == []
    assert e.permits(["lock.back_door"]) == ["lock.back_door"]
    clock.t += 5 * 60 + 1
    assert e.permits(["lock.front_door"]) == ["lock.front_door"]


def test_override_needs_a_target_and_cannot_be_global():
    e, _, _ = elev()
    with pytest.raises(ElevationError, match="target"):
        e.invoke(OVR)
    with pytest.raises(ElevationError, match="Escalation"):
        e.invoke(OVR, "*")


def test_domain_override_covers_the_domain():
    e, _, _ = elev()
    e.invoke(OVR, "lock")
    assert e.permits(["lock.front_door", "lock.back_door"]) == []


def test_corvus_dormit_ends_everything_without_a_secret():
    e, _, _ = elev()
    e.invoke(ESC)
    e.invoke(OVR, "lock.front_door")
    out = e.invoke("Corvus dormit.")
    assert out == {"tier": "stand_down", "ended": True}
    assert e.permits(["lock.front_door"]) == ["lock.front_door"]


def test_lockout_after_repeated_failures_even_with_right_secret():
    e, clock, _ = elev(max_failed_incantations=3, lockout_minutes=10)
    for _ in range(2):
        with pytest.raises(ElevationError):
            e.invoke("From the World Ash wrong")
    with pytest.raises(ElevationError, match="sealed"):
        e.invoke("From the World Ash wrong")
    with pytest.raises(ElevationError, match="sealed"):
        e.invoke(ESC)
    clock.t += 10 * 60 + 1
    assert e.invoke(ESC)["tier"] == "escalation"


def test_non_incantation_is_not_counted_as_a_guess():
    e, _, _ = elev(max_failed_incantations=1)
    with pytest.raises(ElevationError, match="not an incantation"):
        e.invoke("please unlock the door")
    assert e.invoke(ESC)["tier"] == "escalation"


def test_unconfigured_tier_fails_closed():
    e = Elevation(make_settings())
    with pytest.raises(ElevationError, match="not configured"):
        e.invoke("From the World Ash anything")
    with pytest.raises(ElevationError, match="not configured"):
        e.invoke("One feather anything", "lock.front_door")


# ------------------------------------------------------------------ guard integration
def g(**kw):
    e, clock, s = elev(**kw)
    return WriteGuard(s, e), e


def test_lock_needs_grant_and_names_the_target():
    guard, e = g()
    d = guard.check_service("lock", "unlock", {"entity_id": "lock.front_door"})
    assert not d.allowed and "target='lock.front_door'" in d.reason
    e.invoke(OVR, "lock.front_door")
    assert guard.check_service("lock", "unlock", {"entity_id": "lock.front_door"}).allowed


def test_lock_with_area_target_needs_domain_scope():
    guard, e = g()
    assert not guard.check_service("lock", "lock", {"area_id": "house"}).allowed
    e.invoke(OVR, "lock")
    assert guard.check_service("lock", "lock", {"area_id": "house"}).allowed


def test_cameras_off_is_restricted_but_on_is_not():
    guard, e = g()
    assert guard.check_service("camera", "turn_on", {"entity_id": "camera.kitchen"}).allowed
    assert not guard.check_service("camera", "turn_off", {"entity_id": "camera.kitchen"}).allowed
    assert not guard.check_service("switch", "turn_off", {"entity_id": "switch.kitchen_recordings"}).allowed
    assert guard.check_service("switch", "turn_on", {"entity_id": "switch.kitchen_recordings"}).allowed
    assert guard.check_service("switch", "turn_off", {"entity_id": "switch.fan"}).allowed


def test_host_reboot_restricted_core_restart_not():
    guard, e = g()
    assert guard.check_service("homeassistant", "restart", {}).allowed
    assert not guard.check_service("hassio", "host_reboot", {}).allowed
    e.invoke(ESC)
    assert guard.check_service("hassio", "host_reboot", {}).allowed


def test_panic_edit_needs_override_for_that_item():
    guard, e = g()
    d = guard.check_config_write("automation", "panic1", {"alias": "PANIC", "actions": []})
    assert not d.allowed and "automation/panic1" in d.reason
    e.invoke(OVR, "automation/panic1")
    assert guard.check_config_write("automation", "panic1", {"alias": "PANIC", "actions": []}).allowed


def test_denylist_beats_escalation():
    guard, e = g(denied_entities=frozenset({"lock.safe"}))
    e.invoke(ESC)
    assert not guard.check_service("lock", "unlock", {"entity_id": "lock.safe"}).allowed


def test_operator_can_unrestrict_a_domain():
    guard, _ = g(allow_sensitive=frozenset({"lock"}))
    assert guard.check_service("lock", "unlock", {"entity_id": "lock.front_door"}).allowed


# ------------------------------------------------------------------ quiet hours
def test_quiet_hours_wrap_midnight():
    from datetime import time

    assert in_quiet_hours("22:00-07:00", time(23, 0))
    assert in_quiet_hours("22:00-07:00", time(6, 59))
    assert not in_quiet_hours("22:00-07:00", time(12, 0))
    assert not in_quiet_hours("garbage", time(23, 0))
