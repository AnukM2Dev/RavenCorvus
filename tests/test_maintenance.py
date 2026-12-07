import pytest

from ha_mcp.client import HAError
from ha_mcp.safety import GuardError

SUP = "http://supervisor.test"
OVR = "One feather quill"


@pytest.fixture
def mops(make_ops, tmp_path):
    def _make(**kw):
        ops = make_ops(supervisor_url=SUP, config_dir=str(tmp_path),
                       escalation_secret="hrafnkell", override_secret="quill",
                       elevation_lights=False, **kw)
        ops.inline_shows = True
        return ops
    return _make


# ------------------------------------------------------------------ supervisor
async def test_list_and_restart_addon(mops, ha):
    ops = mops()
    assert (await ops.list_addons())[0]["slug"] == "a0d7b954_adguard"
    out = await ops.addon_action("a0d7b954_adguard", "restart")
    assert out["state_after"] == "started"
    assert ("POST", "/addons/a0d7b954_adguard/restart", None) in ha.supervisor_calls


async def test_addon_logs_tail_and_range_header(mops, ha):
    text = await mops().addon_logs("a0d7b954_adguard", lines=2)
    assert text.splitlines()[-1].startswith("listening to udp")


async def test_addon_denylist_and_read_only(mops):
    with pytest.raises(GuardError, match="denylist"):
        await mops(denied_entities=frozenset({"addon.a0d7b954_adguard"})).addon_action("a0d7b954_adguard", "stop")
    with pytest.raises(GuardError, match="READ_ONLY"):
        await mops(read_only=True).addon_action("a0d7b954_adguard", "stop")


async def test_unknown_addon_is_a_clear_error(mops):
    with pytest.raises(HAError, match="does not exist"):
        await mops().addon_info("nope")


async def test_host_reboot_needs_grant(mops, ha):
    ops = mops()
    with pytest.raises(GuardError, match="RESTRICTED"):
        await ops.host_action("reboot")
    await ops.invoke(OVR, target="hassio.host_reboot")
    assert (await ops.host_action("reboot"))["host"] == "reboot"


async def test_background_backup_and_status(mops, ha):
    ops = mops()
    out = await ops.create_backup()
    assert out["job_id"] == "job123"
    assert ha.supervisor_calls[-1][2]["background"] is True
    st = await ops.backup_status(job_id="job123")
    assert st["job"]["progress"] == 40 and st["recent"][0]["name"] == "Nightly"


async def test_backup_falls_back_to_service_without_supervisor(make_ops, ha):
    out = await make_ops().create_backup()
    assert out["called"] == "backup.create_automatic"


# ------------------------------------------------------------------ integrations
async def test_options_flow_start_and_submit(mops, ha):
    ha.rest_extra[("POST", "/config/config_entries/options/flow")] = {
        "flow_id": "f1", "type": "form", "step_id": "init",
        "data_schema": [{"name": "host", "type": "string", "required": True, "default": "192.168.100.5"}],
    }
    ha.rest_extra[("POST", "/config/config_entries/options/flow/f1")] = lambda body: (
        {"flow_id": "f1", "type": "create_entry"} if body.get("host") == "10.77.0.5" else {}
    )
    ops = mops()
    start = await ops.integration_flow("e_tplink")
    assert start["flow_id"] == "f1" and start["fields"][0]["name"] == "host"
    done = await ops.integration_flow("e_tplink", flow_id="f1", user_input={"host": "10.77.0.5"})
    assert done["result"] == "saved" and "entry_state" in done


async def test_reconfigure_flow_passes_entry_id(mops, ha):
    seen = {}

    def start(body):
        seen.update(body)
        return {"flow_id": "r1", "type": "form", "step_id": "reconfigure", "data_schema": []}

    ha.rest_extra[("POST", "/config/config_entries/flow")] = start
    out = await mops().integration_flow("e_tplink", kind="reconfigure")
    assert seen == {"handler": "tplink", "entry_id": "e_tplink", "show_advanced_options": True}
    assert out["step_id"] == "reconfigure"


async def test_delete_integration_is_restricted(mops, ha):
    ha.rest_extra[("DELETE", "/config/config_entries/entry/e_blink")] = {"require_restart": False}
    ops = mops()
    dry = await ops.delete_integration("e_blink", dry_run=True)
    assert dry["allowed"] is False and "config_entry/e_blink" in dry["reason"]
    await ops.invoke(OVR, target="config_entry/e_blink")
    assert (await ops.delete_integration("e_blink"))["deleted"]["domain"] == "blink"


async def test_disable_integration_uses_ws(mops, ha):
    ha.ws_extra["config_entries/disable"] = {"require_restart": False}
    await mops().set_integration_enabled("e_tplink", False)
    sent = [m for m in ha.ws_sent if m["type"] == "config_entries/disable"][0]
    assert sent["disabled_by"] == "user"


# ------------------------------------------------------------------ registries
async def test_update_entity_only_sends_given_fields(mops, ha):
    ha.ws_extra["config/entity_registry/update"] = lambda m: {"entity_entry": {
        "entity_id": m["entity_id"], "name": m.get("name"), "area_id": None}}
    out = await mops().update_entity("light.kitchen", name="Kitchen Ceiling")
    sent = [m for m in ha.ws_sent if m["type"] == "config/entity_registry/update"][0]
    assert set(sent) - {"id", "type"} == {"entity_id", "name"}
    assert out["name"] == "Kitchen Ceiling"
    with pytest.raises(HAError, match="Nothing to change"):
        await mops().update_entity("light.kitchen")


async def test_remove_device_reports_refusals(mops, ha):
    ha.devices[0]["config_entries"] = ["e_hue", "e_tplink"]
    ha.ws_extra["config/device_registry/remove_config_entry"] = lambda m: (
        {} if m["config_entry_id"] == "e_hue" else RuntimeError("device still reachable")
    )
    out = await mops().remove_device("dev1")
    assert out["removed_from"] == ["e_hue"] and out["refused"][0]["config_entry"] == "e_tplink"


# ------------------------------------------------------------------ health
async def test_health_report(mops, ha):
    ha.states["sensor.tuya_plug"] = {"entity_id": "sensor.tuya_plug", "state": "unavailable", "attributes": {}}
    ha.entity_registry.append({"entity_id": "sensor.tuya_plug", "platform": "tuya", "device_id": None, "area_id": None})
    ha.ws_extra["repairs/list_issues"] = {"issues": [
        {"domain": "zha", "issue_id": "x", "severity": "warning", "translation_key": "k"},
        {"domain": "old", "issue_id": "y", "ignored": True},
    ]}
    rep = await mops().health_report()
    assert rep["unavailable"] == 1
    assert rep["worst_integrations"][0]["integration"] == "tuya"
    assert {e["domain"] for e in rep["integrations_not_loaded"]} == {"tplink", "blink"}
    assert [i["domain"] for i in rep["repairs"]] == ["zha"]


# ------------------------------------------------------------------ helpers / dashboards
async def test_helper_create_and_update(mops, ha):
    ha.ws_extra["input_boolean/create"] = lambda m: {"id": "guest_mode", "name": m["name"]}
    ha.ws_extra["input_boolean/update"] = lambda m: {"id": m["input_boolean_id"], "icon": m["icon"]}
    ops = mops()
    assert (await ops.helper("input_boolean", "create", config={"name": "Guest mode"}))["result"]["id"] == "guest_mode"
    out = await ops.helper("input_boolean", "update", helper_id="guest_mode", config={"icon": "mdi:account"})
    assert out["result"] == {"id": "guest_mode", "icon": "mdi:account"}
    with pytest.raises(HAError, match="Unknown helper"):
        await ops.helper("light", "create")


async def test_save_dashboard_returns_previous(mops, ha):
    ha.ws_extra["lovelace/config"] = {"views": [{"title": "Home"}]}
    ha.ws_extra["lovelace/config/save"] = None
    out = await mops().save_dashboard({"views": [{"title": "Home"}, {"title": "Raven"}]}, url_path="raven")
    assert out["previous"] == {"views": [{"title": "Home"}]}


# ------------------------------------------------------------------ files
async def test_file_write_needs_override_backs_up_and_checks(mops, ha, tmp_path):
    (tmp_path / "configuration.yaml").write_text("default_config:\n")
    ops = mops()
    assert (await ops.read_file("configuration.yaml"))["content"] == "default_config:\n"
    with pytest.raises(GuardError, match="file:configuration.yaml"):
        await ops.write_file("configuration.yaml", "default_config:\nlogger:\n")
    await ops.invoke(OVR, target="file:configuration.yaml")
    out = await ops.write_file("configuration.yaml", "default_config:\nlogger:\n")
    assert out["check_config"]["result"] == "valid"
    assert (tmp_path / out["backup"]).read_text() == "default_config:\n"
    restored = await ops.restore_file("configuration.yaml", out["backup"])
    assert restored["restored"] == "configuration.yaml"
    assert (tmp_path / "configuration.yaml").read_text() == "default_config:\n"


async def test_override_on_one_file_does_not_open_another(mops, tmp_path):
    ops = mops()
    await ops.invoke(OVR, target="file:configuration.yaml")
    with pytest.raises(GuardError, match="RESTRICTED"):
        await ops.write_file("automations.yaml", "[]\n")


async def test_secrets_read_is_restricted_and_paths_cannot_escape(mops, tmp_path):
    (tmp_path / "secrets.yaml").write_text("wifi: hunter2\n")
    ops = mops()
    with pytest.raises(GuardError, match="secrets"):
        await ops.read_file("secrets.yaml")
    with pytest.raises(HAError, match="escapes"):
        await ops.read_file("../etc/passwd")
    listing = await ops.list_files("")
    assert {"name": "secrets.yaml", "size": 14} in listing["items"]


async def test_file_tools_off_without_config_dir(make_ops):
    with pytest.raises(HAError, match="HASS_CONFIG_DIR"):
        await make_ops().list_files("")


# ------------------------------------------------------------------ raw
async def test_raw_api_needs_grant(mops, ha):
    ops = mops()
    with pytest.raises(GuardError, match="raw.api"):
        await ops.raw_api("ws", path_or_type="system_log/list")
    await ops.invoke("From the World Ash hrafnkell")
    out = await ops.raw_api("ws", path_or_type="system_log/list")
    assert out[0]["level"] == "WARNING"
