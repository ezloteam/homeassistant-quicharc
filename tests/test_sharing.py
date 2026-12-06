"""Sharing the home: invites, members, and naming members in pairing requests."""

from __future__ import annotations

import pytest

from custom_components.quicharc.const import CONF_AUTO_APPROVE_OWNER, DOMAIN
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir

from .harness import AiohttpClientMocker
from .test_init import (  # noqa: F401  (fixtures)
    API,
    HOME_ID,
    _emit,
    _wait_for,
    entry_minor_version,
    entry_options,
    mock_service,
    setup_entry,
)

ANNA = "4a1e0000-0000-4000-8000-00000000a11a"
INVITE_ID = "1b0c0000-0000-4000-8000-0000000001b0"
INVITES = f"{API}/homes/{HOME_ID}/invites"


def _invite(code: str | None = None, label: str = "Anna") -> dict:
    invite = {
        "id": INVITE_ID,
        "home_id": HOME_ID,
        "label": label,
        "created_at": "2026-12-02T13:00:00Z",
        "expires_at": "2026-12-09T13:00:00Z",
    }
    return {**invite, "code": code} if code else invite


async def _open(hass: HomeAssistant, entry, step: str) -> dict:
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.MENU
    assert result["menu_options"] == ["settings", "share", "members", "domain"]
    return await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": step}
    )


def _calls(mock: AiohttpClientMocker, method: str, suffix: str) -> list:
    return [
        c
        for c in mock.mock_calls
        if c[0] == method and str(c[1]).split("?")[0].endswith(suffix)
    ]


async def test_share_shows_the_code_once(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker
) -> None:
    """The owner names the person and gets the code to send them."""
    mock_service.post(INVITES, status=201, json=_invite(code="7KQ2-MXP4-HZ3W"))
    options = dict(setup_entry.options)

    result = await _open(hass, setup_entry, "share")
    assert result["step_id"] == "share"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"label": "  Anna   Smith "}
    )

    assert result["step_id"] == "invite"
    assert result["description_placeholders"]["code"] == "7KQ2-MXP4-HZ3W"
    assert result["description_placeholders"]["label"] == "Anna"
    (call,) = _calls(mock_service, "POST", "/invites")
    assert call[2] == {"label": "Anna Smith"}

    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert dict(setup_entry.options) == options


@pytest.mark.parametrize("label", ["   ", "x" * 65])
async def test_share_checks_the_name(
    hass: HomeAssistant,
    setup_entry,
    mock_service: AiohttpClientMocker,
    label: str,
) -> None:
    """A name the service would refuse is caught before calling it."""
    result = await _open(hass, setup_entry, "share")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"label": label}
    )
    assert result["errors"] == {"label": "invalid_label"}
    assert not _calls(mock_service, "POST", "/invites")


@pytest.mark.parametrize(
    ("status", "body", "error"),
    [
        (409, {"error": "limit_exceeded"}, "limit_exceeded"),
        (409, {"error": "sharing_unavailable"}, "sharing_unavailable"),
        (503, {"error": "unavailable"}, "cannot_connect"),
    ],
)
async def test_share_failures(
    hass: HomeAssistant,
    setup_entry,
    mock_service: AiohttpClientMocker,
    status: int,
    body: dict,
    error: str,
) -> None:
    """The service's refusals are explained on the form."""
    mock_service.post(INVITES, status=status, json=body)
    result = await _open(hass, setup_entry, "share")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"label": "Anna"}
    )
    assert result["step_id"] == "share"
    assert result["errors"] == {"base": error}


async def test_members_remove_and_withdraw(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker
) -> None:
    """The owner removes a member and withdraws an open invite."""
    mock_service.members.append(
        {
            "user_uuid": ANNA,
            "role": "member",
            "label": "Anna",
            "created_at": "2026-12-02T13:05:00Z",
        }
    )
    mock_service.invites.append(_invite(label="Bob"))
    mock_service.delete(f"{API}/homes/{HOME_ID}/members/{ANNA}", status=204)
    mock_service.delete(f"{INVITES}/{INVITE_ID}", status=204)

    result = await _open(hass, setup_entry, "members")
    assert result["step_id"] == "members"
    assert result["description_placeholders"] == {"members": "1", "invites": "1"}

    mock_service.members.clear()
    mock_service.invites.clear()
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"remove": [f"member:{ANNA}", f"invite:{INVITE_ID}"]}
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert _calls(mock_service, "DELETE", f"/members/{ANNA}")
    assert _calls(mock_service, "DELETE", f"/invites/{INVITE_ID}")
    assert ANNA not in setup_entry.runtime_data.member_labels


async def test_members_nothing_chosen_changes_nothing(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker
) -> None:
    """Submitting the list without a choice deletes nothing."""
    mock_service.invites.append(_invite(label="Bob"))
    result = await _open(hass, setup_entry, "members")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"remove": []}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert not [c for c in mock_service.mock_calls if c[0] == "DELETE"]


async def test_members_empty(hass: HomeAssistant, setup_entry) -> None:
    """Nobody to list: say how to share instead."""
    result = await _open(hass, setup_entry, "members")
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_members"


async def test_settings_still_work(hass: HomeAssistant, setup_entry) -> None:
    """The former options form is the Settings step."""
    result = await _open(hass, setup_entry, "settings")
    assert result["step_id"] == "settings"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_AUTO_APPROVE_OWNER: True, "edit_http_config": False},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert setup_entry.options[CONF_AUTO_APPROVE_OWNER] is True


@pytest.mark.parametrize("known", [True, False], ids=["known", "just_joined"])
async def test_member_device_named_in_the_request(
    hass: HomeAssistant,
    setup_entry,
    mock_service: AiohttpClientMocker,
    known: bool,
) -> None:
    """A member's device asks for approval, named by the invite they accepted."""
    runtime = setup_entry.runtime_data
    mock_service.members.append(
        {
            "user_uuid": ANNA,
            "role": "member",
            "label": "Anna",
            "created_at": "2026-12-02T13:05:00Z",
        }
    )
    if known:
        await runtime.async_refresh_members()

    await _emit(
        setup_entry,
        "pairing_request",
        {
            "device_id": "dev-1",
            "device_name": "Anna's iPhone",
            "ezlo_user_uuid": ANNA,
            "ezlo_user_email": "anna@example.com",
        },
    )

    def placeholder() -> str | None:
        issue = ir.async_get(hass).async_get_issue(DOMAIN, "pairing_dev-1")
        return issue.translation_placeholders["ezlo_user"] if issue else None

    await _wait_for(lambda: placeholder() == "anna@example.com, invited as Anna")
    assert "dev-1" not in runtime.pairing.devices
