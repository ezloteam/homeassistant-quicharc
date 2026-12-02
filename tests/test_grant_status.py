"""Why the home has no grant shows on a sensor, in diagnostics and in the log.

Field report 2026-12-02: an account without the remote access subscription
got 403 not_entitled on every grant. The agent showed Running, the edge
Disconnected, and Home Assistant's log said nothing about why.
"""

from __future__ import annotations

import logging

import pytest

from custom_components.quicharc.diagnostics import (
    async_get_config_entry_diagnostics,
)
from homeassistant.core import HomeAssistant

from .harness import AiohttpClientMocker
from .test_init import (  # noqa: F401  (fixtures)
    API,
    HOME_ID,
    _grant,
    _mock_members,
    entry_minor_version,
    entry_options,
    mock_service,
    setup_entry,
)

SENSOR = "sensor.quicharc_remote_access"


def _answer_grant(mock: AiohttpClientMocker, status: int = 200, **body) -> None:
    mock.clear_requests()
    if status == 200:
        mock.post(f"{API}/homes/{HOME_ID}/grant", json=_grant())
        mock.get(f"{API}/homes/{HOME_ID}/devices?state=pending", json={"pairings": []})
        mock.get(f"{API}/homes/{HOME_ID}/enrollments", json={"enrollments": []})
        _mock_members(mock)
    else:
        mock.post(f"{API}/homes/{HOME_ID}/grant", status=status, json=body)


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.WARNING and "can't connect" in r.getMessage()
    ]


async def test_ready_after_setup(hass: HomeAssistant, setup_entry) -> None:
    """A home with a grant says so."""
    assert hass.states.get(SENSOR).state == "ready"


@pytest.mark.parametrize(
    ("entitlement", "status", "words"),
    [
        ("none", "subscription_required", "no Home Assistant remote access"),
        ("lapsed", "subscription_lapsed", "has ended"),
    ],
)
async def test_no_subscription_is_shown_and_logged_once(
    hass: HomeAssistant,
    setup_entry,
    mock_service: AiohttpClientMocker,
    caplog: pytest.LogCaptureFixture,
    entitlement: str,
    status: str,
    words: str,
) -> None:
    """403 not_entitled: the sensor, diagnostics and one log line say why."""
    runtime = setup_entry.runtime_data
    _answer_grant(mock_service, 403, error="not_entitled", entitlement=entitlement)

    with caplog.at_level(logging.INFO):
        await runtime.async_refresh_config()
        await runtime.async_refresh_config()
        await hass.async_block_till_done()

    state = hass.states.get(SENSOR)
    assert state.state == status
    assert "not_entitled" in state.attributes["last_error"]
    (warning,) = _warnings(caplog)
    assert words in warning
    assert "Repairs" in warning
    diagnostics = await async_get_config_entry_diagnostics(hass, setup_entry)
    assert diagnostics["service"]["grant_status"] == status

    # Subscribed again: ready, and the log says it recovered.
    caplog.clear()
    _answer_grant(mock_service)
    with caplog.at_level(logging.INFO):
        await runtime.async_refresh_config()
        await hass.async_block_till_done()
    assert hass.states.get(SENSOR).state == "ready"
    assert any("has a grant again" in r.getMessage() for r in caplog.records)


async def test_service_error_is_shown(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker
) -> None:
    """Any other failure to get a grant shows as an error."""
    _answer_grant(mock_service, 503, error="unavailable")
    await setup_entry.runtime_data.async_refresh_config()
    await hass.async_block_till_done()
    assert hass.states.get(SENSOR).state == "error"
