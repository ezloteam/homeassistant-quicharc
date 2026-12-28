"""quicharc.update_area and quicharc.automation_config (HARC-21 passthrough)."""

from __future__ import annotations

import pytest
import voluptuous as vol

from custom_components.quicharc.const import DOMAIN
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import (
    area_registry as ar,
    device_registry as dr,
    entity_registry as er,
)
from homeassistant.setup import async_setup_component

from .test_init import (  # noqa: F401  (fixtures)
    entry_minor_version,
    entry_options,
    mock_service,
    setup_entry,
)


async def _call(hass, user_id, service: str, **data):
    return await hass.services.async_call(
        DOMAIN,
        service,
        data,
        blocking=True,
        return_response=True,
        context=Context(user_id=user_id),
    )


def _device(hass: HomeAssistant, entry) -> dr.DeviceEntry:
    (device,) = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    return device


async def test_areas(hass: HomeAssistant, setup_entry, hass_admin_user) -> None:
    """Create, rename, assign a device and an entity, clear, delete."""
    admin = hass_admin_user.id
    created = await _call(hass, admin, "update_area", action="create", name="Lobby")
    area_id = created["area_id"]
    assert ar.async_get(hass).async_get_area(area_id).name == "Lobby"

    with pytest.raises(ServiceValidationError) as err:
        await _call(hass, admin, "update_area", action="create", name="Lobby")
    assert err.value.translation_key == "admin_change_refused"

    await _call(
        hass, admin, "update_area", action="rename", area_id=area_id, name="Hall"
    )
    assert ar.async_get(hass).async_get_area(area_id).name == "Hall"

    device = _device(hass, setup_entry)
    await _call(
        hass,
        admin,
        "update_area",
        action="assign",
        area_id=area_id,
        device_id=device.id,
    )
    assert dr.async_get(hass).async_get(device.id).area_id == area_id
    entity_id = "switch.quicharc_web_access"
    await _call(
        hass,
        admin,
        "update_area",
        action="assign",
        area_id=area_id,
        entity_id=entity_id,
    )
    assert er.async_get(hass).async_get(entity_id).area_id == area_id
    await _call(
        hass, admin, "update_area", action="assign", area_id=None, entity_id=entity_id
    )
    assert er.async_get(hass).async_get(entity_id).area_id is None

    await _call(hass, admin, "update_area", action="delete", area_id=area_id)
    assert ar.async_get(hass).async_get_area(area_id) is None
    assert dr.async_get(hass).async_get(device.id).area_id is None


@pytest.mark.parametrize(
    "data",
    [
        {"action": "rename", "area_id": "nope", "name": "X"},
        {"action": "delete", "area_id": "nope"},
        {"action": "assign", "area_id": None, "device_id": "nope"},
        {"action": "assign", "area_id": None, "entity_id": "light.nope"},
    ],
)
async def test_unknown_ids_are_refused(
    hass: HomeAssistant, setup_entry, hass_admin_user, data: dict
) -> None:
    """Never a silent no-op."""
    with pytest.raises(ServiceValidationError) as err:
        await _call(hass, hass_admin_user.id, "update_area", **data)
    assert err.value.translation_key == "rename_unknown"


@pytest.mark.parametrize(
    "data",
    [
        {"action": "create", "name": ""},
        {"action": "explode"},
        {"action": "assign", "area_id": None, "device_id": "a", "entity_id": "b.c"},
    ],
)
async def test_area_schema(
    hass: HomeAssistant, setup_entry, hass_admin_user, data: dict
) -> None:
    """Only the four shapes."""
    with pytest.raises(vol.Invalid):
        await _call(hass, hass_admin_user.id, "update_area", **data)


async def test_only_admins_and_device_sync(
    hass: HomeAssistant, setup_entry, hass_read_only_user
) -> None:
    """Anyone else is refused; device sync's own user may."""
    with pytest.raises(ServiceValidationError) as err:
        await _call(
            hass, hass_read_only_user.id, "update_area", action="create", name="X"
        )
    assert err.value.translation_key == "device_sync_caller"
    setup_entry.runtime_data.data["device_sync_user_id"] = hass_read_only_user.id
    created = await _call(
        hass, hass_read_only_user.id, "update_area", action="create", name="X"
    )
    assert created["area_id"]


async def test_automation_config(
    hass: HomeAssistant, setup_entry, hass_admin_user, tmp_path
) -> None:
    """Save creates and reloads it, get reads it back, delete removes it."""
    (tmp_path / "automations.yaml").write_text("[]\n")
    configuration = tmp_path / "configuration.yaml"
    configuration.write_text(
        configuration.read_text() + "automation: !include automations.yaml\n"
    )
    assert await async_setup_component(hass, "automation", {"automation": []})
    admin = hass_admin_user.id
    config = {
        "alias": "Lobby lights",
        "triggers": [{"trigger": "event", "event_type": "quicharc_test"}],
        "actions": [],
    }

    saved = await _call(
        hass, admin, "automation_config", action="save", id="lobby", config=config
    )
    assert saved == {"result": "ok"}
    await hass.async_block_till_done()
    assert hass.states.get("automation.lobby_lights") is not None
    assert "lobby" in (tmp_path / "automations.yaml").read_text()

    got = await _call(hass, admin, "automation_config", action="get", id="lobby")
    assert got["config"]["alias"] == "Lobby lights"
    assert got["config"]["id"] == "lobby"

    with pytest.raises(ServiceValidationError) as err:
        await _call(
            hass,
            admin,
            "automation_config",
            action="save",
            id="bad",
            config={"triggers": [{"trigger": "no_such_trigger"}]},
        )
    assert err.value.translation_key == "admin_change_refused"

    deleted = await _call(hass, admin, "automation_config", action="delete", id="lobby")
    assert deleted == {"result": "ok"}
    await hass.async_block_till_done()
    assert er.async_get(hass).async_get("automation.lobby_lights") is None
    with pytest.raises(ServiceValidationError):
        await _call(hass, admin, "automation_config", action="get", id="lobby")
