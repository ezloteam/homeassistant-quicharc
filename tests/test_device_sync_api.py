"""quicharc.rename and notifications by id, for device sync on a non-admin user."""

from __future__ import annotations

from unittest.mock import patch

import pytest
import voluptuous as vol

from custom_components.quicharc.const import DOMAIN, EVENT_NOTIFICATION
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import device_registry as dr, entity_registry as er

from .harness import async_capture_events
from .test_init import (  # noqa: F401  (fixtures)
    entry_minor_version,
    entry_options,
    mock_service,
    setup_entry,
)

EVENT_ENTITY = "event.quicharc_notification"


def _quicharc_device(hass: HomeAssistant, entry) -> dr.DeviceEntry:
    (device,) = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    return device


async def _rename(hass: HomeAssistant, user_id: str | None, **data) -> None:
    await hass.services.async_call(
        DOMAIN, "rename", data, blocking=True, context=Context(user_id=user_id)
    )


async def test_admin_renames_a_device_and_an_entity(
    hass: HomeAssistant, setup_entry, hass_admin_user
) -> None:
    """Only name_by_user and the entity name change."""
    device = _quicharc_device(hass, setup_entry)
    await _rename(hass, hass_admin_user.id, device_id=device.id, name="Hall hub")
    assert dr.async_get(hass).async_get(device.id).name_by_user == "Hall hub"
    assert dr.async_get(hass).async_get(device.id).name == "QuicHarc"

    entity_id = "switch.quicharc_web_access"
    await _rename(hass, hass_admin_user.id, entity_id=entity_id, name="Remote web")
    assert er.async_get(hass).async_get(entity_id).name == "Remote web"

    # null goes back to the integration's own name.
    await _rename(hass, hass_admin_user.id, device_id=device.id, name=None)
    assert dr.async_get(hass).async_get(device.id).name_by_user is None


async def test_device_sync_user_may_rename_others_may_not(
    hass: HomeAssistant, setup_entry, hass_admin_user, hass_read_only_user
) -> None:
    """A non-admin may only when device sync's tokens are minted for them."""
    device = _quicharc_device(hass, setup_entry)
    with pytest.raises(ServiceValidationError) as err:
        await _rename(hass, hass_read_only_user.id, device_id=device.id, name="X")
    assert err.value.translation_key == "device_sync_caller"
    with pytest.raises(ServiceValidationError):
        await _rename(hass, None, device_id=device.id, name="X")

    setup_entry.runtime_data.data["device_sync_user_id"] = hass_read_only_user.id
    await _rename(hass, hass_read_only_user.id, device_id=device.id, name="Hub")
    assert dr.async_get(hass).async_get(device.id).name_by_user == "Hub"


@pytest.mark.parametrize("target", [{"device_id": "nope"}, {"entity_id": "light.nope"}])
async def test_unknown_target_is_refused(
    hass: HomeAssistant, setup_entry, hass_admin_user, target: dict
) -> None:
    """An id this Home Assistant doesn't have fails cleanly, never silently."""
    with pytest.raises(ServiceValidationError) as err:
        await _rename(hass, hass_admin_user.id, **target, name="X")
    assert err.value.translation_key == "rename_unknown"


@pytest.mark.parametrize("bad", [{"name": ""}, {"name": "x" * 256}, {}])
async def test_rename_validates(
    hass: HomeAssistant, setup_entry, hass_admin_user, bad: dict
) -> None:
    """A name of 1 to 255 characters (or null), and exactly one target."""
    device = _quicharc_device(hass, setup_entry)
    data = {"device_id": device.id, **bad}
    if bad == {}:
        data = {"name": "X"}
    with pytest.raises(vol.Invalid):
        await _rename(hass, hass_admin_user.id, **data)


async def test_notification_by_id(
    hass: HomeAssistant, setup_entry, hass_admin_user, hass_read_only_user
) -> None:
    """The entity carries only an id; the payload is fetched, by allowed callers."""
    assert hass.states.get(EVENT_ENTITY).state == "unknown"  # nothing at setup
    legacy = async_capture_events(hass, EVENT_NOTIFICATION)

    await hass.services.async_call(
        "notify",
        "quicharc",
        {"message": "Door open", "title": "Home", "data": {"x": 1}, "target": ["a"]},
        blocking=True,
    )
    await hass.async_block_till_done()

    state = hass.states.get(EVENT_ENTITY)
    assert state.state != "unknown"
    assert set(state.attributes) - {"friendly_name", "event_types"} == {
        "event_type",
        "notification_id",
    }
    assert "Door open" not in str(state.attributes)
    notification_id = state.attributes["notification_id"]

    payload = await hass.services.async_call(
        DOMAIN,
        "get_notification",
        {"notification_id": notification_id},
        blocking=True,
        return_response=True,
        context=Context(user_id=hass_admin_user.id),
    )
    assert payload == {
        "title": "Home",
        "message": "Door open",
        "data": {"x": 1},
        "target": ["a"],
    }
    # Still fired for integrations that haven't moved to the entity.
    assert len(legacy) == 1

    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN,
            "get_notification",
            {"notification_id": notification_id},
            blocking=True,
            return_response=True,
            context=Context(user_id=hass_read_only_user.id),
        )


async def test_notification_expires(
    hass: HomeAssistant, setup_entry, hass_admin_user
) -> None:
    """After 10 minutes the payload is gone."""
    await hass.services.async_call(
        "notify", "quicharc", {"message": "Hello"}, blocking=True
    )
    notification_id = hass.states.get(EVENT_ENTITY).attributes["notification_id"]
    with (
        patch(
            "custom_components.quicharc.device_sync_api.time.monotonic",
            return_value=10**9,
        ),
        pytest.raises(ServiceValidationError) as err,
    ):
        await hass.services.async_call(
            DOMAIN,
            "get_notification",
            {"notification_id": notification_id},
            blocking=True,
            return_response=True,
            context=Context(user_id=hass_admin_user.id),
        )
    assert err.value.translation_key == "notification_gone"


async def test_event_entity_survives_a_reload_without_firing(
    hass: HomeAssistant, setup_entry
) -> None:
    """A reload restores the entity; it doesn't announce anything again."""
    await hass.services.async_call(
        "notify", "quicharc", {"message": "Hello"}, blocking=True
    )
    before = hass.states.get(EVENT_ENTITY)
    await hass.config_entries.async_reload(setup_entry.entry_id)
    await hass.async_block_till_done()
    after = hass.states.get(EVENT_ENTITY)
    assert after.state == before.state
    assert after.attributes.get("notification_id") == before.attributes.get(
        "notification_id"
    )
