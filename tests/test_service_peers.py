"""Service peers: a peer gets only its own token; a peer's own Home Assistant user."""

from __future__ import annotations

import pytest

from custom_components.quicharc.const import DOMAIN
from custom_components.quicharc.service_peers import PeerAccess, PeerSpec
from custom_components.quicharc.tokens import async_selectable_users
from homeassistant.auth.const import GROUP_ID_USER
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from .harness import AiohttpClientMocker
from .test_init import (  # noqa: F401  (fixtures)
    HOME_ID,
    OWNER,
    _data_dir,
    _emit,
    _requests,
    _wait_for,
    entry_minor_version,
    entry_options,
    mock_service,
    setup_entry,
)

PEER = "integrations-homeassistant"


def _on(setup_entry, mock_service: AiohttpClientMocker) -> None:
    runtime = setup_entry.runtime_data
    runtime.data["device_sync_allowed"] = True
    runtime.device_sync = True
    mock_service.enrollments.append({"home_id": HOME_ID, "service_peer_id": PEER})


async def _request_token(hass, entry, request_id: str, peer_id: str | None) -> dict:
    await _emit(
        entry,
        "token_request",
        {
            "request_id": request_id,
            "service": "integrations/homeassistant",
            "peer_id": peer_id,
            "ezlo_user_uuid": OWNER,
        },
    )

    def answer():
        return next(
            (
                r["params"]
                for r in _requests(_data_dir(hass))
                if r["method"] == "peer.send_token"
                and r["params"]["request_id"] == request_id
            ),
            None,
        )

    await _wait_for(lambda: answer() is not None)
    return answer()


async def test_a_peer_gets_only_its_own_token(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker
) -> None:
    """The service a request names must be the peer its grant says it is."""
    _on(setup_entry, mock_service)
    for peer_id in ("integrations-property", "a-phone-device-id", None):
        answer = await _request_token(hass, setup_entry, f"x-{peer_id}", peer_id)
        assert answer["error"] == "refused"
    assert PEER not in setup_entry.runtime_data.data["service_tokens"]

    answer = await _request_token(hass, setup_entry, "ok", PEER)
    assert "token" in answer


async def test_device_sync_gets_its_own_non_admin_user(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker, hass_admin_user
) -> None:
    """Release B: device sync's token is for "Ezlo device sync", in system-users."""
    runtime = setup_entry.runtime_data
    _on(setup_entry, mock_service)
    answer = await _request_token(hass, setup_entry, "d-1", PEER)
    user = await hass.auth.async_get_user(runtime.data["device_sync_user_id"])
    assert answer["token"]["ha_user_id"] == user.id != hass_admin_user.id
    assert user.name == "Ezlo device sync"
    assert [g.id for g in user.groups] == [GROUP_ID_USER]
    assert not user.is_admin


async def test_the_owners_token_is_retired_after_the_update(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker, hass_admin_user
) -> None:
    """A token device sync still holds for the owner is retired at the next
    refresh, so it asks at once for one for its own user; never withdrawn."""
    from custom_components.quicharc.tokens import async_mint_service_token

    runtime = setup_entry.runtime_data
    _on(setup_entry, mock_service)
    owners, _ = await async_mint_service_token(hass, hass_admin_user.id, PEER)
    runtime.data["service_tokens"][PEER] = owners.id

    await runtime.async_refresh_config()
    assert hass.auth.async_get_refresh_token(owners.id) is None
    assert PEER not in runtime.data["service_tokens"]
    assert runtime.device_sync is True
    assert not [c for c in mock_service.mock_calls if c[0] == "DELETE"]

    answer = await _request_token(hass, setup_entry, "d-2", PEER)
    assert answer["token"]["ha_user_id"] == runtime.data["device_sync_user_id"]
    # Its own token isn't retired at the next refresh.
    await _wait_for(lambda: PEER in runtime.data["service_tokens"])
    own = runtime.data["service_tokens"][PEER]
    await runtime.async_refresh_config()
    assert runtime.data["service_tokens"][PEER] == own


async def test_a_peer_with_its_own_user(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker, hass_admin_user
) -> None:
    """Created at the first token, never pairable, recreated if lost, refused if
    deactivated, deleted on a confirmed off (what device sync's own user will do)."""
    runtime = setup_entry.runtime_data
    spec = PeerSpec(
        peer_id=PEER,
        key="device_sync",
        label="Ezlo device sync",
        allowed_key="device_sync_allowed",
        pending_key="device_sync_withdraw_pending",
        user_name="Ezlo device sync",
    )
    runtime.peers[PEER] = PeerAccess(runtime, spec)
    _on(setup_entry, mock_service)

    answer = await _request_token(hass, setup_entry, "u-1", PEER)
    user = await hass.auth.async_get_user(runtime.data["device_sync_user_id"])
    assert user.name == "Ezlo device sync"
    assert [g.id for g in user.groups] == [GROUP_ID_USER]
    assert answer["token"]["ha_user_id"] == user.id != hass_admin_user.id
    assert user.id not in {u.id for u in await async_selectable_users(hass)}

    await hass.auth.async_remove_user(user)
    await _request_token(hass, setup_entry, "u-2", PEER)
    again = await hass.auth.async_get_user(runtime.data["device_sync_user_id"])
    assert again is not None and again.id != user.id

    await hass.auth.async_deactivate_user(again)
    answer = await _request_token(hass, setup_entry, "u-3", PEER)
    assert answer["error"] == "not_allowed"
    assert ir.async_get(hass).async_get_issue(DOMAIN, "device_sync_user_inactive")

    mock_service.delete(
        f"https://api-cloud-stg.ezlo.com/api/v4/quicharc/1/homes/{HOME_ID}/enrollments/{PEER}",
        status=204,
    )
    await runtime.peers[PEER].async_set(False)
    assert await hass.auth.async_get_user(again.id) is None
    assert "device_sync_user_id" not in runtime.data


@pytest.mark.parametrize("signal", ["refresh", "revoked_event"])
async def test_a_withdrawal_from_an_app_is_taken_cleanly(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker, signal: str
) -> None:
    """The owner withdraws device sync in an Ezlo app: consent, token and user go,
    the switch shows off, any pending off-repair closes; nothing re-enrolls."""
    runtime = setup_entry.runtime_data
    _on(setup_entry, mock_service)
    await _request_token(hass, setup_entry, "w-1", PEER)
    await _wait_for(lambda: PEER in runtime.data["service_tokens"])
    user_id = runtime.data["device_sync_user_id"]
    runtime.async_request_device_sync_off()  # the owner had flipped the switch

    mock_service.enrollments[:] = [
        {
            "home_id": HOME_ID,
            "service_peer_id": PEER,
            "withdrawn_at": "2026-12-29T10:00:00Z",
        }
    ]
    if signal == "refresh":
        await runtime.async_refresh_config()
    else:
        await _emit(setup_entry, "revoked", {"device_id": PEER, "type": "enrollment"})
    await _wait_for(lambda: "device_sync_user_id" not in runtime.data)
    await hass.async_block_till_done()

    assert not runtime.device_sync_allowed
    assert runtime.device_sync is False
    assert PEER not in runtime.data["service_tokens"]
    assert await hass.auth.async_get_user(user_id) is None
    assert hass.states.get("switch.quicharc_ezlo_device_sync").state == "off"
    registry = ir.async_get(hass)
    assert registry.async_get_issue(DOMAIN, "device_sync_off") is None
    assert registry.async_get_issue(DOMAIN, "device_sync_unconfirmed") is None
    assert not [
        c
        for c in mock_service.mock_calls
        if c[0] in ("POST", "DELETE") and "/enrollments" in str(c[1])
    ]

    # The next refresh changes nothing: no repair loop, no re-enrolling.
    await runtime.async_refresh_config()
    assert registry.async_get_issue(DOMAIN, "device_sync_unconfirmed") is None
    assert not runtime.device_sync_allowed


async def test_a_withdrawal_while_offline_is_seen_on_reconnect(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker
) -> None:
    """Withdrawn in an app while the home was offline: no "revoked" event
    comes, so the plugin reads the enrollments when the edge reconnects."""
    runtime = setup_entry.runtime_data
    _on(setup_entry, mock_service)
    await _emit(setup_entry, "state", {"edge": "disconnected"})
    mock_service.enrollments[:] = [
        {
            "home_id": HOME_ID,
            "service_peer_id": PEER,
            "withdrawn_at": "2026-12-29T10:00:00Z",
        }
    ]
    await _emit(setup_entry, "state", {"edge": "connected"})
    await _wait_for(lambda: not runtime.device_sync_allowed)
    await hass.async_block_till_done()
    assert runtime.device_sync is False
    # Staying connected doesn't re-read them.
    reads = len([c for c in mock_service.mock_calls if "/enrollments" in str(c[1])])
    await _emit(setup_entry, "state", {"edge": "connected"})
    await hass.async_block_till_done()
    assert (
        len([c for c in mock_service.mock_calls if "/enrollments" in str(c[1])])
        == reads
    )


async def test_an_old_enrollment_revocation_in_the_grant_changes_nothing(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker
) -> None:
    """Withdrawn in an app, then turned on again here: the grant still lists
    the old enrollment revocation, and must not turn device sync off at every
    grant refresh (stg 2026-12-30 00:24Z: the "unconfirmed" repair, no token)."""
    from .harness import AiohttpClientMockResponse
    from .test_init import API, _grant, _mock_members

    runtime = setup_entry.runtime_data
    _on(setup_entry, mock_service)
    await _request_token(hass, setup_entry, "s-1", PEER)
    await _wait_for(lambda: PEER in runtime.data["service_tokens"])
    token_id = runtime.data["service_tokens"][PEER]
    user_id = runtime.data["device_sync_user_id"]

    grant = _grant()
    grant["revocations"] = [
        {
            "id": "r-1",
            "type": "enrollment",
            "home_id": HOME_ID,
            "subject": PEER,
            "revoked_at": "2026-12-29T18:24:09Z",
        }
    ]
    enrollments = mock_service.enrollments

    async def list_enrollments(method, url, data):
        return AiohttpClientMockResponse(
            method, url, json={"enrollments": list(enrollments)}
        )

    # The mocker answers with the first match: replace them all.
    mock_service.clear_requests()
    mock_service.post(f"{API}/homes/{HOME_ID}/grant", json=grant)
    mock_service.get(
        f"{API}/homes/{HOME_ID}/devices?state=pending", json={"pairings": []}
    )
    mock_service.get(f"{API}/homes/{HOME_ID}/enrollments", side_effect=list_enrollments)
    _mock_members(mock_service)
    await runtime.async_refresh_config()
    assert [c for c in mock_service.mock_calls if str(c[1]).endswith("/grant")]
    await hass.async_block_till_done()

    assert runtime.device_sync_allowed
    assert runtime.data["service_tokens"][PEER] == token_id
    assert hass.auth.async_get_refresh_token(token_id) is not None
    assert runtime.data["device_sync_user_id"] == user_id
    assert ir.async_get(hass).async_get_issue(DOMAIN, "device_sync_unconfirmed") is None


async def test_a_revoked_event_after_turning_on_again_keeps_it_on(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker
) -> None:
    """A revoked event the enrollments don't confirm (already turned on again)
    costs the token only: the peer asks again and gets one."""
    runtime = setup_entry.runtime_data
    _on(setup_entry, mock_service)
    await _request_token(hass, setup_entry, "s-2", PEER)
    await _wait_for(lambda: PEER in runtime.data["service_tokens"])
    old = runtime.data["service_tokens"][PEER]

    await _emit(setup_entry, "revoked", {"device_id": PEER, "type": "enrollment"})
    await _wait_for(lambda: PEER not in runtime.data["service_tokens"])
    await hass.async_block_till_done()
    assert hass.auth.async_get_refresh_token(old) is None
    assert runtime.device_sync_allowed
    assert ir.async_get(hass).async_get_issue(DOMAIN, "device_sync_unconfirmed") is None

    answer = await _request_token(hass, setup_entry, "s-3", PEER)
    assert answer["token"]["ha_user_id"] == runtime.data["device_sync_user_id"]
