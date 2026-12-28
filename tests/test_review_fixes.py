"""Findings of the QuicHarc vs HARC gap review (2026-12-01).

S1: pairing the owner's devices without asking is off unless chosen.
S3: service tokens need device sync turned on here, a current enrollment,
    and last 30 days; ten-year tokens from before are replaced.
R7: a staged HTTP change is promoted even when the entry can't set up.
S13: removing the integration deletes the home key (tested in test_init).
"""

from __future__ import annotations

from datetime import timedelta
import time
from unittest.mock import AsyncMock, patch

import pytest

from custom_components.quicharc.const import (
    CONF_AUTO_APPROVE_OWNER,
    CONF_ENVIRONMENT,
    CONF_EZLO_USER_UUID,
    CONF_HA_USER_ID,
    DOMAIN,
    ENVIRONMENTS,
)
from homeassistant.auth.models import TOKEN_TYPE_LONG_LIVED_ACCESS_TOKEN
from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component

from .harness import AiohttpClientMocker, MockConfigEntry
from .test_agent import AGENT_READY_TIMEOUT
from .test_init import (  # noqa: F401  (fixtures)
    API,
    DEVICE_SYNC_ENROLLMENT,
    HOME_ID,
    OWNER,
    _allow_device_sync,
    _data_dir,
    _emit,
    _grant,
    _mock_members,
    _requests,
    _wait_for,
    entry_minor_version,
    entry_options,
    mock_service,
    setup_entry,
)

SERVICE = "integrations-homeassistant"


def _token_answers(hass: HomeAssistant) -> list[dict]:
    return [
        r["params"]
        for r in _requests(_data_dir(hass))
        if r["method"] == "peer.send_token"
    ]


async def _request_token(
    hass: HomeAssistant, entry, request_id: str, peer_id: str = SERVICE
) -> dict:
    await _emit(
        entry,
        "token_request",
        {
            "request_id": request_id,
            "service": SERVICE,
            "peer_id": peer_id,
            "ezlo_user_uuid": OWNER,
        },
    )
    await _wait_for(
        lambda: any(a["request_id"] == request_id for a in _token_answers(hass))
    )
    return next(a for a in _token_answers(hass) if a["request_id"] == request_id)


# S1 ------------------------------------------------------------------------


@pytest.mark.parametrize("entry_options", [{"web_access": False}])
async def test_owner_device_waits_for_approval_by_default(
    hass: HomeAssistant, setup_entry
) -> None:
    """Without the option chosen, even the owner's device asks first."""
    await _emit(
        setup_entry,
        "pairing_request",
        {"device_id": "dev-1", "device_name": "Mine", "ezlo_user_uuid": OWNER},
    )
    await _wait_for(lambda: "dev-1" in setup_entry.runtime_data.pairing.pending)
    assert "dev-1" not in setup_entry.runtime_data.pairing.devices
    assert ir.async_get(hass).async_get_issue(DOMAIN, "pairing_dev-1") is not None


@pytest.mark.parametrize(
    ("entry_minor_version", "entry_options", "notified"),
    [
        (2, {"web_access": False, CONF_AUTO_APPROVE_OWNER: True}, True),
        (2, {"web_access": False}, True),
        (2, {"web_access": False, CONF_AUTO_APPROVE_OWNER: False}, False),
    ],
    ids=["on", "missing", "off"],
)
async def test_existing_entries_turn_auto_approval_off(
    hass: HomeAssistant, setup_entry, notified: bool
) -> None:
    """Entries before 1.3 move to off; the owner is told if it was on."""
    assert setup_entry.minor_version == 3
    assert setup_entry.options[CONF_AUTO_APPROVE_OWNER] is False
    notifications = persistent_notification._async_get_or_create_notifications(hass)
    assert (f"{DOMAIN}_auto_approve_off" in notifications) is notified


# S3 ------------------------------------------------------------------------


async def test_service_token_refused_without_device_sync(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker
) -> None:
    """No token unless device sync was turned on in Home Assistant."""
    mock_service.enrollments.append(DEVICE_SYNC_ENROLLMENT)
    answer = await _request_token(hass, setup_entry, "t-1")
    assert answer == {"request_id": "t-1", "error": "refused"}
    assert SERVICE not in setup_entry.runtime_data.data["service_tokens"]


async def test_service_token_waits_for_the_owner_to_decide(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker
) -> None:
    """Enrolled but not allowed here: not_allowed, so the service asks again later.

    A token it already had (restored with an older backup) is deleted too,
    so "Ezlo can't reach your devices until you choose" holds.
    """
    runtime = setup_entry.runtime_data
    _allow_device_sync(setup_entry, mock_service)
    await _request_token(hass, setup_entry, "t-0")
    await _wait_for(lambda: SERVICE in runtime.data["service_tokens"])
    token_id = runtime.data["service_tokens"][SERVICE]
    runtime.data["device_sync_allowed"] = False

    await runtime.async_refresh_config()
    assert hass.auth.async_get_refresh_token(token_id) is None
    assert not [c for c in mock_service.mock_calls if c[0] == "DELETE"]
    answer = await _request_token(hass, setup_entry, "t-1")
    assert answer == {"request_id": "t-1", "error": "not_allowed"}
    assert SERVICE not in setup_entry.runtime_data.data["service_tokens"]


async def test_service_token_refused_without_enrollment(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker
) -> None:
    """Turned on here but no longer enrolled in the cloud: no token."""
    setup_entry.runtime_data.data["device_sync_allowed"] = True
    answer = await _request_token(hass, setup_entry, "t-1")
    assert answer == {"request_id": "t-1", "error": "refused"}


async def test_service_token_lasts_thirty_days(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker
) -> None:
    """A delivered service token expires after SERVICE_TOKEN_LIFETIME."""
    _allow_device_sync(setup_entry, mock_service)
    answer = await _request_token(hass, setup_entry, "t-1")
    refresh = hass.auth.async_validate_access_token(answer["token"]["access_token"])
    assert refresh is not None
    assert refresh.access_token_expiration == timedelta(days=30)


async def test_ten_year_service_token_is_replaced(
    hass: HomeAssistant, setup_entry, hass_admin_user
) -> None:
    """A token minted with the old ten-year lifetime is deleted at start."""
    runtime = setup_entry.runtime_data
    runtime.data["device_sync_allowed"] = True
    old = await hass.auth.async_create_refresh_token(
        hass_admin_user,
        client_name="Ezlo cloud (QuicHarc 000000)",
        token_type=TOKEN_TYPE_LONG_LIVED_ACCESS_TOKEN,
        access_token_expiration=timedelta(days=3650),
    )
    runtime.data["service_tokens"][SERVICE] = old.id

    runtime.pairing.async_rotate_long_lived_service_tokens()

    assert hass.auth.async_get_refresh_token(old.id) is None
    assert SERVICE not in runtime.data["service_tokens"]


async def test_enrollment_without_local_choice_is_never_withdrawn_by_itself(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker, hass_client
) -> None:
    """Enrolled but not allowed here (an older backup restored): the owner decides.

    Withdrawing removes the devices from Ezlo and breaks Ezlo scenes for
    good, so a restart, reload or refresh never does it. Ezlo gets no token
    meanwhile; the repair offers Allow or Turn off.
    """
    runtime = setup_entry.runtime_data
    mock_service.enrollments.append(DEVICE_SYNC_ENROLLMENT)

    await runtime.async_refresh_config()
    # A restart: the setup's own refresh reads the enrollment again.
    await hass.config_entries.async_reload(setup_entry.entry_id)
    runtime = setup_entry.runtime_data
    await _wait_for(
        lambda: runtime.device_sync is not None and runtime._unsub_refresh is not None,
        AGENT_READY_TIMEOUT,
    )

    assert not [c for c in mock_service.mock_calls if c[0] == "DELETE"], (
        runtime.last_refresh_error
    )
    assert runtime.device_sync is True, runtime.last_refresh_error
    assert await runtime.async_service_token_allowed(SERVICE) is False
    assert ir.async_get(hass).async_get_issue(DOMAIN, "device_sync_unconfirmed")

    # The owner allows it: no withdrawal, tokens allowed again.
    mock_service.post(f"{API}/homes/{HOME_ID}/enrollments", status=201, json={})
    assert await async_setup_component(hass, "repairs", {})
    client = await hass_client()
    resp = await client.post(
        "/api/repairs/issues/fix",
        json={"handler": DOMAIN, "issue_id": "device_sync_unconfirmed"},
    )
    flow = await resp.json()
    resp = await client.post(
        f"/api/repairs/issues/fix/{flow['flow_id']}", json={"action": "allow"}
    )
    assert (await resp.json())["type"] == "create_entry"
    assert runtime.device_sync_allowed
    assert not [c for c in mock_service.mock_calls if c[0] == "DELETE"]
    assert ir.async_get(hass).async_get_issue(DOMAIN, "device_sync_unconfirmed") is None


async def test_unconfirmed_enrollment_turned_off_in_the_repair(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker, hass_client
) -> None:
    """The other choice: turn it off, which withdraws."""
    runtime = setup_entry.runtime_data
    mock_service.enrollments.append(DEVICE_SYNC_ENROLLMENT)
    mock_service.delete(f"{API}/homes/{HOME_ID}/enrollments/{SERVICE}", status=204)
    await runtime.async_refresh_config()

    assert await async_setup_component(hass, "repairs", {})
    client = await hass_client()
    resp = await client.post(
        "/api/repairs/issues/fix",
        json={"handler": DOMAIN, "issue_id": "device_sync_unconfirmed"},
    )
    flow = await resp.json()
    resp = await client.post(
        f"/api/repairs/issues/fix/{flow['flow_id']}", json={"action": "turn_off"}
    )
    assert (await resp.json())["type"] == "create_entry"
    assert any(
        c[0] == "DELETE" and str(c[1]).endswith(f"/enrollments/{SERVICE}")
        for c in mock_service.mock_calls
    )
    assert hass.states.get("switch.quicharc_ezlo_device_sync").state == "off"


async def test_withdrawal_elsewhere_deletes_the_token(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker
) -> None:
    """Withdrawn in the cloud: the token goes and the local choice is reset."""
    runtime = setup_entry.runtime_data
    _allow_device_sync(setup_entry, mock_service)
    await _request_token(hass, setup_entry, "t-1")
    await _wait_for(lambda: SERVICE in runtime.data["service_tokens"])
    token_id = runtime.data["service_tokens"][SERVICE]

    mock_service.enrollments.clear()
    await runtime.async_refresh_config()

    assert hass.auth.async_get_refresh_token(token_id) is None
    assert not runtime.device_sync_allowed


# R7 ------------------------------------------------------------------------


async def test_http_change_promoted_without_ezlo_session(
    hass: HomeAssistant,
    tmp_path,
    aioclient_mock: AiohttpClientMocker,
    hass_admin_user,
) -> None:
    """The staged HTTP change is promoted though the Ezlo session is refused."""
    hass.config.config_dir = str(tmp_path)
    aioclient_mock.post(
        ENVIRONMENTS["stg"].token_url, status=400, json={"error": "invalid_grant"}
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=OWNER,
        data={
            "auth_implementation": f"{DOMAIN}_stg",
            "token": {
                "access_token": "ezlo-access",
                "refresh_token": "ezlo-refresh",
                "expires_at": time.time() - 60,
                "expires_in": 600,
            },
            CONF_ENVIRONMENT: "stg",
            CONF_EZLO_USER_UUID: OWNER,
            CONF_HA_USER_ID: hass_admin_user.id,
        },
        options={"web_access": False},
        minor_version=3,
    )
    entry.add_to_hass(hass)
    promote = AsyncMock(return_value=True)
    with patch("custom_components.quicharc.http_store.async_promote_if_ours", promote):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_ERROR
    promote.assert_awaited()


async def test_http_change_promoted_when_agent_trusts(
    hass: HomeAssistant, setup_entry
) -> None:
    """The agent's forwarded-header check passing promotes a staged change."""
    promote = AsyncMock(return_value=True)
    with patch("custom_components.quicharc.http_store.async_promote_if_ours", promote):
        setup_entry.runtime_data.state.forwarded_headers_trusted = False
        await _emit(setup_entry, "state", {"forwarded_headers_trusted": True})
        await _wait_for(lambda: promote.await_count > 0)


async def test_confirmed_off_is_finished_after_a_failed_withdrawal(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker
) -> None:
    """The owner confirmed off but the DELETE failed: the next refresh finishes it.

    Only a confirmed off leaves this marker, so this is still the owner's
    explicit choice, never a restart's.
    """
    runtime = setup_entry.runtime_data
    _allow_device_sync(setup_entry, mock_service)
    await runtime.async_refresh_config()
    assert runtime.device_sync is True

    mock_service.delete(f"{API}/homes/{HOME_ID}/enrollments/{SERVICE}", status=503)
    with pytest.raises(Exception):  # noqa: B017 - QuicHarcConnectionError
        await runtime.async_set_device_sync(False)
    assert runtime.data["device_sync_withdraw_pending"] is True
    assert await runtime.async_service_token_allowed(SERVICE) is False

    mock_service.clear_requests()
    mock_service.post(f"{API}/homes/{HOME_ID}/grant", json=_grant())
    mock_service.get(
        f"{API}/homes/{HOME_ID}/devices?state=pending", json={"pairings": []}
    )
    mock_service.get(
        f"{API}/homes/{HOME_ID}/enrollments",
        json={"enrollments": [DEVICE_SYNC_ENROLLMENT]},
    )
    mock_service.delete(f"{API}/homes/{HOME_ID}/enrollments/{SERVICE}", status=204)
    _mock_members(mock_service)
    await runtime.async_refresh_config()

    assert any(
        c[0] == "DELETE" and str(c[1]).endswith(f"/enrollments/{SERVICE}")
        for c in mock_service.mock_calls
    )
    assert "device_sync_withdraw_pending" not in runtime.data
    assert runtime.device_sync is False
    assert ir.async_get(hass).async_get_issue(DOMAIN, "device_sync_unconfirmed") is None


async def test_reload_and_restart_never_turn_sync_off(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker
) -> None:
    """Enrolled and allowed: unload, reload and the stop event change nothing."""
    from homeassistant.const import EVENT_HOMEASSISTANT_STOP

    runtime = setup_entry.runtime_data
    mock_service.post(f"{API}/homes/{HOME_ID}/enrollments", status=201, json={})
    await hass.services.async_call(
        "switch",
        "turn_on",
        {"entity_id": "switch.quicharc_ezlo_device_sync"},
        blocking=True,
    )
    mock_service.enrollments.append(DEVICE_SYNC_ENROLLMENT)
    assert runtime.device_sync is True

    # Reloaded straight away, before any delayed save could have run.
    await hass.config_entries.async_reload(setup_entry.entry_id)
    runtime = setup_entry.runtime_data
    await _wait_for(
        lambda: runtime.device_sync is not None and runtime._unsub_refresh is not None,
        AGENT_READY_TIMEOUT,
    )
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()
    await hass.config_entries.async_unload(setup_entry.entry_id)
    await hass.async_block_till_done()

    assert not [c for c in mock_service.mock_calls if c[0] == "DELETE"]
    assert runtime.data["device_sync_allowed"] is True
    assert "device_sync_withdraw_pending" not in runtime.data
