"""Version compatibility with the quicharc service (architecture §14).

The home grant answer can recommend a newer agent (agent_update), and the
service can refuse a version outright (426 update_required). The plugin
pins the agent, so both mean: update the integration.
"""

from __future__ import annotations

from unittest.mock import patch

from custom_components.quicharc import runtime as runtime_module
from custom_components.quicharc.agent_binary import AGENT_VERSION
from custom_components.quicharc.const import (
    DOMAIN,
    ISSUE_AGENT_UPDATE_RECOMMENDED,
    ISSUE_UPDATE_REQUIRED,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

from .harness import AiohttpClientMocker, AiohttpClientMockResponse
from .test_init import (  # noqa: F401  (fixtures)
    API,
    HOME_ID,
    _grant,
    entry_minor_version,
    entry_options,
    mock_service,
    setup_entry,
)

GRANT_URL = f"{API}/homes/{HOME_ID}/grant"


def _grant_answers(mock: AiohttpClientMocker, *answers: tuple[int, dict]) -> None:
    """Replace the grant endpoint with these answers in turn, then the last."""
    queue = list(answers)
    mock._mocks[:] = [m for m in mock._mocks if str(m._url) != GRANT_URL]

    async def side_effect(method, url, data):
        status, body = queue.pop(0) if len(queue) > 1 else queue[0]
        return AiohttpClientMockResponse(method, url, status=status, json=body)

    mock.post(GRANT_URL, side_effect=side_effect)


def _issue(hass: HomeAssistant, issue_id: str):
    return ir.async_get(hass).async_get_issue(DOMAIN, issue_id)


async def test_recommended_agent_raises_and_clears_repair(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker
) -> None:
    """agent_update raises the repair; a grant without it clears it."""
    runtime = setup_entry.runtime_data
    assert _issue(hass, ISSUE_AGENT_UPDATE_RECOMMENDED) is None

    def grant_with_update() -> dict:
        return {**_grant(), "agent_update": {"recommended_version": "0.5.0"}}

    _grant_answers(mock_service, (200, grant_with_update()), (200, _grant()))
    await runtime.async_refresh_config()

    issue = _issue(hass, ISSUE_AGENT_UPDATE_RECOMMENDED)
    assert issue is not None
    assert issue.severity is ir.IssueSeverity.WARNING
    assert issue.translation_placeholders["recommended_version"] == "0.5.0"
    assert issue.translation_placeholders["agent_version"] == AGENT_VERSION
    # Remote access goes on: the grant was applied.
    assert runtime.last_refresh_error is None
    assert runtime.home_config is not None

    await runtime.async_refresh_config()
    assert _issue(hass, ISSUE_AGENT_UPDATE_RECOMMENDED) is None


async def test_recommended_version_must_be_a_version(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker
) -> None:
    """Anything but a dotted version is ignored, not shown to the user."""
    _grant_answers(
        mock_service,
        (200, {**_grant(), "agent_update": {"recommended_version": "<b>x</b>"}}),
    )
    await setup_entry.runtime_data.async_refresh_config()
    assert _issue(hass, ISSUE_AGENT_UPDATE_RECOMMENDED) is None


async def test_update_required_raises_repair_without_fast_retry(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker
) -> None:
    """426 raises an error repair and isn't retried every five minutes."""
    runtime = setup_entry.runtime_data
    _grant_answers(
        mock_service,
        (
            426,
            {
                "error": "update_required",
                "component": "agent",
                "minimum_version": "0.5.0",
            },
        ),
        (200, _grant()),
    )
    before = dt_util.utcnow()
    with_timer = []
    real = runtime_module.async_track_point_in_utc_time

    def track(hass_, action, when):
        with_timer.append(when)
        return real(hass_, action, when)

    with patch.object(runtime_module, "async_track_point_in_utc_time", track):
        await runtime.async_refresh_config()

    issue = _issue(hass, ISSUE_UPDATE_REQUIRED)
    assert issue is not None
    assert issue.severity is ir.IssueSeverity.ERROR
    assert issue.translation_placeholders["minimum_version"] == "0.5.0"
    assert runtime.last_refresh_error == "426 update_required"
    (when,) = with_timer
    assert (when - before).total_seconds() >= 11 * 3600

    # Once the service accepts the version again, the repair goes.
    await runtime.async_refresh_config()
    assert _issue(hass, ISSUE_UPDATE_REQUIRED) is None
