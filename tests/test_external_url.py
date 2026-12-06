"""Webhooks and links use the QuicHarc address while web access is on (HARC-10).

Home Assistant builds webhook URLs (webhook.async_generate_url, used by
IFTTT, mobile_app and others) from its external URL. Before 0.2.28 the
integration never set it, so a home with web access on still handed out
internal addresses.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

from custom_components.quicharc import async_remove_entry
from custom_components.quicharc.diagnostics import (
    async_get_config_entry_diagnostics,
)
from homeassistant.components.webhook import async_generate_url
from homeassistant.core import HomeAssistant

from .harness import AiohttpClientMocker
from .test_init import (  # noqa: F401  (fixtures)
    API,
    HOME_ID,
    WEB_URL_SENSOR,
    _grant,
    _home,
    _mock_members,
    _mock_web_grant,
    entry_minor_version,
    entry_options,
    mock_service,
    setup_entry,
)

URL = f"https://{_home()['hostname']}"
SWITCH = "switch.quicharc_web_access"


async def _switch(hass: HomeAssistant, mock: AiohttpClientMocker, on: bool) -> None:
    _mock_web_grant(mock, web=on, scope=on)
    await hass.services.async_call(
        "switch", "turn_on" if on else "turn_off", {"entity_id": SWITCH}, blocking=True
    )
    await hass.async_block_till_done()


async def test_web_access_sets_the_external_url(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker
) -> None:
    """On: webhook URLs use the QuicHarc address; off: Home Assistant's is cleared."""
    assert hass.config.external_url is None

    await _switch(hass, mock_service, True)

    assert hass.config.external_url == URL
    assert async_generate_url(hass, "ifttt-1") == f"{URL}/api/webhook/ifttt-1"
    attributes = hass.states.get(WEB_URL_SENSOR).attributes
    assert attributes["webhook_url"] == f"{URL}/api/webhook/"
    assert attributes["external_url"] == "quicharc"
    diagnostics = await async_get_config_entry_diagnostics(hass, setup_entry)
    assert diagnostics["service"]["web"]["external_url"] == "quicharc"
    assert diagnostics["service"]["web"]["external_url_written"] is True

    await _switch(hass, mock_service, False)

    assert hass.config.external_url is None
    assert hass.states.get(WEB_URL_SENSOR).attributes["webhook_url"] is None


@pytest.mark.parametrize("gate", [True, False])
async def test_webhooks_skip_the_sign_in_gate(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker, gate: bool
) -> None:
    """With the gate on, the sensor and diagnostics say webhooks still work."""
    await _switch(hass, mock_service, True)
    _grant_with_gate(mock_service, gate)
    await setup_entry.runtime_data.async_refresh_config()
    await hass.async_block_till_done()

    attributes = hass.states.get(WEB_URL_SENSOR).attributes
    assert attributes["webhooks_skip_sign_in"] is gate
    diagnostics = await async_get_config_entry_diagnostics(hass, setup_entry)
    assert (
        diagnostics["service"]["web"]["webhooks"]
        == "through the edge without Ezlo sign-in"
    )


def _grant_with_gate(mock: AiohttpClientMocker, gate: bool) -> None:
    grant = _grant(web_access=True)
    grant["scopes"] = ["app", "web"]
    grant["home"]["gate_required"] = gate
    mock.clear_requests()
    mock.post(f"{API}/homes/{HOME_ID}/grant", json=grant)
    mock.get(f"{API}/homes/{HOME_ID}/devices?state=pending", json={"pairings": []})
    mock.get(f"{API}/homes/{HOME_ID}/enrollments", json={"enrollments": []})
    _mock_members(mock)


async def test_the_users_own_external_url_is_kept(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker
) -> None:
    """An address the user chose stays; the sensor says it isn't QuicHarc's."""
    await hass.config.async_update(external_url="https://ha.example.org")

    await _switch(hass, mock_service, True)
    assert hass.config.external_url == "https://ha.example.org"
    assert hass.states.get(WEB_URL_SENSOR).attributes["external_url"] == "own"
    diagnostics = await async_get_config_entry_diagnostics(hass, setup_entry)
    assert diagnostics["service"]["web"]["external_url"] == "own"
    assert diagnostics["service"]["web"]["own_external_url"] == "https://ha.example.org"
    assert diagnostics["service"]["web"]["external_url_written"] is False

    await _switch(hass, mock_service, False)
    assert hass.config.external_url == "https://ha.example.org"


async def test_an_older_quicharc_address_is_replaced(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker
) -> None:
    """A replaced home's address is QuicHarc's, so the new one takes its place."""
    await hass.config.async_update(
        external_url="https://0ldh0me0000000aa.quicharc.ezlo.com"
    )
    await _switch(hass, mock_service, True)
    assert hass.config.external_url == URL


async def test_a_changed_mind_is_respected(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker
) -> None:
    """The user replaces the written URL with theirs: it's theirs from then on."""
    runtime = setup_entry.runtime_data
    await _switch(hass, mock_service, True)
    await hass.config.async_update(external_url="https://ha.example.org")

    await runtime.async_refresh_config()
    assert hass.config.external_url == "https://ha.example.org"
    assert "external_url" not in runtime.data

    await _switch(hass, mock_service, False)
    assert hass.config.external_url == "https://ha.example.org"


async def test_a_failed_refresh_keeps_the_external_url(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker
) -> None:
    """A service outage doesn't take the address away from webhooks."""
    await _switch(hass, mock_service, True)
    mock_service.clear_requests()
    mock_service.post(f"{API}/homes/{HOME_ID}/grant", status=503, json={})
    await setup_entry.runtime_data.async_refresh_config()
    assert hass.config.external_url == URL


async def test_removing_quicharc_clears_its_external_url(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker
) -> None:
    """Deleting the integration takes back the address it wrote, and only that."""
    await _switch(hass, mock_service, True)
    await hass.config_entries.async_unload(setup_entry.entry_id)
    await hass.async_block_till_done()
    assert hass.config.external_url == URL

    mock_service.clear_requests()
    mock_service.delete(f"{API}/homes/{HOME_ID}", status=204)
    await async_remove_entry(hass, setup_entry)
    assert hass.config.external_url is None


async def test_nabu_casa_remote_access_is_kept(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker
) -> None:
    """With Home Assistant Cloud's remote URL on, webhooks already work: leave it."""
    with patch(
        "custom_components.quicharc.external_url.nabu_casa_url",
        return_value="https://abc.ui.nabu.casa",
    ):
        await _switch(hass, mock_service, True)
        assert hass.config.external_url is None
        attributes = hass.states.get(WEB_URL_SENSOR).attributes
        assert attributes["external_url"] == "nabu_casa"
        await _switch(hass, mock_service, False)
        assert hass.config.external_url is None


def test_nabu_casa_url_reads_the_cloud_state(hass: HomeAssistant) -> None:
    """Remote URL only while signed in to Home Assistant Cloud with remote on."""
    from types import SimpleNamespace

    from custom_components.quicharc.external_url import nabu_casa_url

    assert nabu_casa_url(hass) is None
    prefs = SimpleNamespace(remote_enabled=True, remote_domain="abc.ui.nabu.casa")
    cloud = SimpleNamespace(is_logged_in=True, client=SimpleNamespace(prefs=prefs))
    hass.data["cloud"] = cloud
    assert nabu_casa_url(hass) == "https://abc.ui.nabu.casa"
    prefs.remote_enabled = False
    assert nabu_casa_url(hass) is None
    prefs.remote_enabled = True
    cloud.is_logged_in = False
    assert nabu_casa_url(hass) is None
