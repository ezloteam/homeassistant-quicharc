"""approve_device can wait for the request (an app approving its own phone)."""

from __future__ import annotations

import asyncio

import pytest
import voluptuous as vol

from custom_components.quicharc.const import DOMAIN
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.setup import async_setup_component

from .harness import AiohttpClientMocker
from .test_init import (  # noqa: F401  (fixtures)
    API,
    HOME_ID,
    _data_dir,
    _emit,
    _requests,
    entry_minor_version,
    entry_options,
    mock_service,
    setup_entry,
)

REQUEST = {
    "device_id": "dev-protect",
    "device_name": "Owner's iPhone",
    "platform": "ios",
    "ezlo_user_uuid": "someone",
}


def _approved(hass: HomeAssistant) -> list[dict]:
    return [r for r in _requests(_data_dir(hass)) if r["method"] == "device.approve"]


def _mock_report(mock: AiohttpClientMocker) -> None:
    mock.put(f"{API}/homes/{HOME_ID}/devices/dev-protect", json={})


async def test_approve_waits_for_the_request_over_rest(
    hass: HomeAssistant,
    setup_entry,
    mock_service: AiohttpClientMocker,
    hass_client,
    hass_admin_user,
) -> None:
    """Ezlo Protect approves before the request arrived; the call waits for it."""
    _mock_report(mock_service)
    assert await async_setup_component(hass, "api", {})
    client = await hass_client()
    call = asyncio.create_task(
        client.post(
            f"/api/services/{DOMAIN}/approve_device",
            json={"device_id": "dev-protect", "wait": 10},
        )
    )
    await asyncio.sleep(0.2)
    assert not call.done()
    assert not _approved(hass)

    await _emit(setup_entry, "pairing_request", REQUEST)
    resp = await asyncio.wait_for(call, 10)

    assert resp.status == 200
    (approve,) = _approved(hass)
    refresh = hass.auth.async_get_refresh_token_by_token(
        approve["params"]["token"]["refresh_token"]
    )
    # No ha_user_id: the owner's Home Assistant user, as from the repair.
    assert refresh.user.id == hass_admin_user.id
    assert "dev-protect" not in setup_entry.runtime_data.pairing.pending
    assert not setup_entry.runtime_data.pairing._waiters


async def test_approve_wait_times_out(hass: HomeAssistant, setup_entry) -> None:
    """No request within the wait: a clear error, nothing approved."""
    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(
            DOMAIN,
            "approve_device",
            {"device_id": "dev-protect", "wait": 0.2},
            blocking=True,
        )
    assert err.value.translation_key == "pairing_not_arrived"
    assert not _approved(hass)
    assert not setup_entry.runtime_data.pairing._waiters


async def test_approve_without_wait_still_fails_at_once(
    hass: HomeAssistant, setup_entry
) -> None:
    """The default stays: no pending request is an error straight away."""
    with pytest.raises(HomeAssistantError, match="No pending pairing request"):
        await hass.services.async_call(
            DOMAIN, "approve_device", {"device_id": "dev-protect"}, blocking=True
        )


@pytest.mark.parametrize("wait", [61, -1])
async def test_approve_wait_is_limited(
    hass: HomeAssistant, setup_entry, wait: float
) -> None:
    """At most a minute."""
    with pytest.raises(vol.Invalid):
        await hass.services.async_call(
            DOMAIN,
            "approve_device",
            {"device_id": "dev-protect", "wait": wait},
            blocking=True,
        )


async def test_an_arrived_request_is_approved_at_once(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker
) -> None:
    """Already pending: wait doesn't delay anything."""
    _mock_report(mock_service)
    await _emit(setup_entry, "pairing_request", REQUEST)
    await asyncio.sleep(0)
    async with asyncio.timeout(5):
        while "dev-protect" not in setup_entry.runtime_data.pairing.pending:
            await asyncio.sleep(0.02)
    async with asyncio.timeout(2):
        await hass.services.async_call(
            DOMAIN,
            "approve_device",
            {"device_id": "dev-protect", "wait": 60},
            blocking=True,
        )
    assert len(_approved(hass)) == 1
