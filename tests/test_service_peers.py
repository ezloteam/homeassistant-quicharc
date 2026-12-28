"""Service peers: a peer gets only its own token; a peer's own Home Assistant user."""

from __future__ import annotations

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


async def test_device_sync_tokens_stay_the_owners(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker, hass_admin_user
) -> None:
    """Until device sync has its own user, its token is the owner's."""
    runtime = setup_entry.runtime_data
    _on(setup_entry, mock_service)
    answer = await _request_token(hass, setup_entry, "d-1", PEER)
    assert answer["token"]["ha_user_id"] == hass_admin_user.id
    assert "device_sync_user_id" not in runtime.data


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
