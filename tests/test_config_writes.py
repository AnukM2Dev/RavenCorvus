"""Config entries and automation/script/scene config tools."""

from __future__ import annotations

import pytest

from ha_mcp.client import HAError
from ha_mcp.safety import GuardError

WATCHDOG = {
    "alias": "Watchdog - critical devices down",
    "triggers": [{"trigger": "time_pattern", "hours": "/3"}],
    "actions": [{"action": "notify.mobile_app_mikes_iphone", "data": {"message": "x"}}],
}


@pytest.fixture
def writable(make_ops):
    return lambda **kw: make_ops(allow_config_writes=True, **kw)


# ----------------------------------------------------------------- config entries
async def test_list_config_entries_problems_only(make_ops):
    out = await make_ops().list_config_entries(problems_only=True)
    ids = {e["entry_id"] for e in out["entries"]}
    assert ids == {"e_tplink", "e_blink"}  # loaded and user-disabled are not problems
    blink = next(e for e in out["entries"] if e["entry_id"] == "e_blink")
    assert blink["reason"] == "Invalid credentials"


async def test_list_config_entries_domain_filter(make_ops):
    out = await make_ops().list_config_entries(domain="HUE")
    assert [e["entry_id"] for e in out["entries"]] == ["e_hue"]


async def test_reload_config_entry_reports_before_after(make_ops, ha):
    out = await make_ops().reload_config_entry("e_tplink")
    assert out["state_before"] == "setup_retry" and out["state_after"] == "loaded"
    assert ha.reloaded == ["e_tplink"]


async def test_reload_unknown_entry(make_ops):
    with pytest.raises(HAError, match="No config entry"):
        await make_ops().reload_config_entry("nope")


async def test_reload_blocked_when_read_only_or_denied(make_ops, ha):
    with pytest.raises(GuardError):
        await make_ops(read_only=True).reload_config_entry("e_tplink")
    with pytest.raises(GuardError, match="denylist"):
        await make_ops(denied_entities=frozenset({"config_entry.tplink"})).reload_config_entry("e_tplink")
    assert ha.reloaded == []


# ----------------------------------------------------------------- save/delete
async def test_config_writes_can_be_turned_off(make_ops, ha):
    with pytest.raises(GuardError, match="HASS_ALLOW_CONFIG_WRITES"):
        await make_ops(allow_config_writes=False).save_config("automation", "wd1", WATCHDOG)
    assert ("automation", "wd1") not in ha.config_items


async def test_save_creates_and_reports_entity(writable, ha):
    out = await writable().save_config("automation", "wd1", WATCHDOG)
    assert out["created"] is True and out["previous"] is None
    assert out["entity_id"] == "automation.watchdog_critical_devices_down"
    assert ha.config_items[("automation", "wd1")] == WATCHDOG


async def test_save_update_returns_previous_for_rollback(writable, ha):
    ops = writable()
    await ops.save_config("automation", "wd1", WATCHDOG)
    changed = {**WATCHDOG, "alias": "Watchdog v2"}
    out = await ops.save_config("automation", "wd1", changed)
    assert out["created"] is False and out["previous"] == WATCHDOG
    await ops.save_config("automation", "wd1", out["previous"])  # roll back
    assert ha.config_items[("automation", "wd1")] == WATCHDOG


async def test_dry_run_changes_nothing(writable, ha):
    out = await writable().save_config("automation", "wd1", WATCHDOG, dry_run=True)
    assert out["dry_run"] and out["allowed"] and out["exists"] is False
    assert ("automation", "wd1") not in ha.config_items
    assert not any(r.method == "POST" and "/config/automation" in r.url.path for r in ha.requests)


async def test_panic_items_are_protected_by_id_and_alias(writable, ha):
    ops = writable()
    with pytest.raises(GuardError, match="RESTRICTED"):
        await ops.save_config("automation", "panic1", WATCHDOG)  # existing, by id
    with pytest.raises(GuardError, match="RESTRICTED"):
        await ops.save_config("automation", "new9", {**WATCHDOG, "alias": "PANIC lights"})
    with pytest.raises(GuardError, match="RESTRICTED"):
        await ops.delete_config("automation", "panic1")
    assert ("automation", "panic1") in ha.config_items


async def test_protected_patterns_are_operator_configurable(writable, ha):
    ops = writable(protected_config=frozenset({"night*"}))
    with pytest.raises(GuardError, match="RESTRICTED"):
        await ops.save_config("automation", "night1", WATCHDOG)
    # default PANIC pattern replaced, so PANIC is now editable: operator's call
    out = await ops.save_config("automation", "panic1", WATCHDOG, dry_run=True)
    assert out["allowed"]


async def test_sensitive_actions_blocked_until_opted_in(writable, ha):
    unlock = {"alias": "Let me in", "actions": [{"action": "lock.unlock", "target": {"entity_id": "lock.front_door"}}]}
    with pytest.raises(GuardError, match="RESTRICTED"):
        await writable().save_config("automation", "u1", unlock)
    out = await writable(allow_sensitive=frozenset({"lock"})).save_config("automation", "u1", unlock)
    assert out["saved"] == "automation/u1"


async def test_sensitive_entity_as_trigger_is_fine(writable):
    cfg = {
        "alias": "Door open alert",
        "triggers": [{"trigger": "state", "entity_id": "lock.front_door"}],
        "actions": [{"action": "notify.mobile_app_mikes_iphone", "data": {"message": "door"}}],
    }
    assert (await writable().save_config("automation", "d1", cfg, dry_run=True))["allowed"]


async def test_denylist_applies_inside_config(writable):
    cfg = {"alias": "Fan", "actions": [{"action": "switch.turn_on", "target": {"entity_id": "switch.fan"}}]}
    ops = writable(denied_entities=frozenset({"switch.fan"}))
    with pytest.raises(GuardError, match="denylist"):
        await ops.save_config("automation", "f1", cfg)


async def test_delete_roundtrip_and_missing(writable, ha):
    ops = writable()
    out = await ops.delete_config("automation", "night1")
    assert out["previous"]["alias"] == "Night Path"
    assert ("automation", "night1") not in ha.config_items
    with pytest.raises(HAError, match="No automation"):
        await ops.delete_config("automation", "night1")


async def test_unknown_kind_rejected(writable):
    with pytest.raises(GuardError, match="Unknown config kind"):
        await writable().save_config("blueprint", "x", WATCHDOG)


async def test_get_config_item(make_ops):
    out = await make_ops().get_config_item("automation", "night1")
    assert out["config"]["alias"] == "Night Path"
    with pytest.raises(HAError):
        await make_ops().get_config_item("automation", "missing")


# ----------------------------------------------------------------- server surface
async def test_server_registers_config_tools_by_setting(make_ops):
    from ha_mcp.server import build_server

    async def names(ops):
        return {t.name for t in await build_server(ops=ops).list_tools()}

    base = await names(make_ops())
    assert {"list_config_entries", "get_config", "reload_config_entry"} <= base
    assert {"save_config", "delete_config"} <= base  # on by default now
    off = await names(make_ops(allow_config_writes=False))
    assert "save_config" not in off and "delete_config" not in off
    ro = await names(make_ops(read_only=True, allow_config_writes=True))
    assert "reload_config_entry" not in ro and "save_config" not in ro
    assert {"list_config_entries", "get_config"} <= ro
