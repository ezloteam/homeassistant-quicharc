"""The account's free first year of remote access: "Free until", and a notice."""

from __future__ import annotations

from datetime import timedelta

from custom_components.quicharc.const import DOMAIN
from custom_components.quicharc.diagnostics import (
    async_get_config_entry_diagnostics,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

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


def _answer(mock: AiohttpClientMocker, ends_in: timedelta | None) -> str | None:
    grant = _grant()
    ends = None
    if ends_in is not None:
        ends = (dt_util.utcnow() + ends_in).isoformat()
        grant["home"]["trial"] = True
        grant["home"]["trial_ends_at"] = ends
    mock.clear_requests()
    mock.post(f"{API}/homes/{HOME_ID}/grant", json=grant)
    mock.get(f"{API}/homes/{HOME_ID}/devices?state=pending", json={"pairings": []})
    mock.get(f"{API}/homes/{HOME_ID}/enrollments", json={"enrollments": []})
    _mock_members(mock)
    return ends


def _issue(hass: HomeAssistant):
    return ir.async_get(hass).async_get_issue(DOMAIN, "trial_ending")


async def test_free_year_shows_its_end(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker
) -> None:
    """In the free year: Ready, "Free until <date>", no repair yet."""
    ends = _answer(mock_service, timedelta(days=200))
    await setup_entry.runtime_data.async_refresh_config()
    await hass.async_block_till_done()

    state = hass.states.get(SENSOR)
    assert state.state == "ready"
    expected = dt_util.as_local(dt_util.parse_datetime(ends)).date().isoformat()
    assert state.attributes["free_until"] == expected
    assert _issue(hass) is None
    diagnostics = await async_get_config_entry_diagnostics(hass, setup_entry)
    assert diagnostics["service"]["config"]["trial"] is True


async def test_free_year_ending_raises_a_notice_and_paying_clears_it(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker
) -> None:
    """Two weeks before the end a repair says when; a subscription clears it."""
    runtime = setup_entry.runtime_data
    _answer(mock_service, timedelta(days=10))
    await runtime.async_refresh_config()
    await hass.async_block_till_done()
    issue = _issue(hass)
    assert issue is not None
    assert issue.severity is ir.IssueSeverity.WARNING
    assert issue.translation_placeholders["date"]

    # The account pays: the grant no longer says trial.
    _answer(mock_service, None)
    await runtime.async_refresh_config()
    await hass.async_block_till_done()
    assert _issue(hass) is None
    assert hass.states.get(SENSOR).attributes["free_until"] is None


async def test_no_trial_field_changes_nothing(hass: HomeAssistant, setup_entry) -> None:
    """A paying account (or an older service): no "Free until", no repair."""
    assert hass.states.get(SENSOR).attributes["free_until"] is None
    assert _issue(hass) is None
