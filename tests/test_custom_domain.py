"""The home's own domain (HARC-8): options flow, URLs, and the repair."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from custom_components.quicharc.api import CustomDomain
from custom_components.quicharc.const import DOMAIN
from custom_components.quicharc.custom_domain import normalize_domain, reason
from custom_components.quicharc.diagnostics import (
    async_get_config_entry_diagnostics,
)
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir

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

NAME = "ha.example.com"
QUICHARC_URL = f"https://{_home()['hostname']}"
DOMAIN_URL = f"{API}/homes/{HOME_ID}/domain"


def _domain(state: str = "pending_dns", code: str | None = None) -> dict:
    return {
        "domain": NAME,
        "state": state,
        "error": {"code": code, "message": f"service says {code}"} if code else None,
        "records": [
            {"type": "CNAME", "name": NAME, "value": _home()["hostname"]},
            {
                "type": "TXT",
                "name": f"_quicharc.{NAME}",
                "value": "quicharc-domain-verification=t0k3n",
            },
        ],
        "url": f"https://{NAME}",
        "certificate": None,
        "checked_at": "2026-12-06T17:00:00Z",
        "created_at": "2026-12-06T16:59:00Z",
    }


def _answer_grant(mock: AiohttpClientMocker, domain: dict | None) -> None:
    grant = _grant(web_access=True)
    grant["scopes"] = ["app", "web"]
    grant["home"]["domain"] = domain
    mock.clear_requests()
    mock.post(f"{API}/homes/{HOME_ID}/grant", json=grant)
    mock.get(f"{API}/homes/{HOME_ID}/devices?state=pending", json={"pairings": []})
    mock.get(f"{API}/homes/{HOME_ID}/enrollments", json={"enrollments": []})
    _mock_members(mock)


async def _web_on(hass: HomeAssistant, mock: AiohttpClientMocker) -> None:
    _mock_web_grant(mock, web=True, scope=True)
    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": "switch.quicharc_web_access"}, blocking=True
    )


async def _open(hass: HomeAssistant, entry) -> dict:
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert "domain" in result["menu_options"]
    return await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "domain"}
    )


def _issue(hass: HomeAssistant):
    return ir.async_get(hass).async_get_issue(DOMAIN, "domain_broken")


@pytest.mark.parametrize(
    ("typed", "expected"),
    [
        ("ha.example.com", "ha.example.com"),
        ("  HA.Example.COM. ", "ha.example.com"),
        ("https://ha.example.com/lovelace", "ha.example.com"),
        ("ha.example.com:8123", "ha.example.com"),
        ("localhost", None),
        ("ha example.com", None),
        ("-ha.example.com", None),
        ("192.168.1.10", None),
        ("", None),
    ],
)
def test_normalize_domain(typed: str, expected: str | None) -> None:
    """A pasted URL works; things that aren't hostnames don't."""
    assert normalize_domain(typed) == expected


def test_reasons_are_plain_words() -> None:
    """Known codes get our words, with the record to fix; others the service's."""
    lost = CustomDomain.from_dict(_domain("error", "cname_lost"))
    assert reason(lost) == (
        f"The CNAME record for {NAME} has disappeared, so QuicHarc stopped "
        f"serving it. Put it back, pointing to {_home()['hostname']}."
    )
    txt = CustomDomain.from_dict(_domain("pending_dns", "txt_missing"))
    assert f"_quicharc.{NAME}" in reason(txt)
    other = CustomDomain.from_dict(_domain("error", "brand_new_code"))
    assert reason(other) == "service says brand_new_code"
    assert reason(CustomDomain.from_dict(_domain())) is None


async def test_set_a_domain_shows_the_records(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker
) -> None:
    """The owner enters a domain and gets the exact records to create."""
    mock_service.get(DOMAIN_URL, status=404, json={"error": "not_found"})
    mock_service.put(
        DOMAIN_URL, status=201, json=_domain("pending_dns", "cname_missing")
    )

    result = await _open(hass, setup_entry)
    assert result["step_id"] == "domain"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"domain": "https://HA.example.com/"}
    )

    assert result["type"] is FlowResultType.MENU
    assert result["step_id"] == "domain_status"
    assert result["menu_options"] == ["domain_check", "domain_finish", "domain_remove"]
    placeholders = result["description_placeholders"]
    assert placeholders["state"] == "Waiting for the DNS records"
    assert f"`{_home()['hostname']}`" in placeholders["records"]
    assert "`quicharc-domain-verification=t0k3n`" in placeholders["records"]
    assert placeholders["reason"].startswith("There's no CNAME record")
    (put,) = [c for c in mock_service.mock_calls if c[0] == "PUT"]
    assert put[2] == {"domain": NAME}
    assert setup_entry.runtime_data.custom_domain.domain == NAME

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "domain_finish"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY


@pytest.mark.parametrize(
    ("status", "body", "error"),
    [
        (400, {"error": "invalid_domain"}, "invalid_domain"),
        (409, {"error": "domain_taken"}, "domain_taken"),
        (409, {"error": "limit_exceeded"}, "domain_limit_exceeded"),
        (403, {"error": "not_entitled"}, "not_entitled"),
        (503, {"error": "unavailable"}, "cannot_connect"),
    ],
)
async def test_set_a_domain_refused(
    hass: HomeAssistant,
    setup_entry,
    mock_service: AiohttpClientMocker,
    status: int,
    body: dict,
    error: str,
) -> None:
    """The service's refusals are explained on the form."""
    mock_service.get(DOMAIN_URL, status=404, json={"error": "not_found"})
    mock_service.put(DOMAIN_URL, status=status, json=body)
    result = await _open(hass, setup_entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"domain": NAME}
    )
    assert result["step_id"] == "domain"
    assert result["errors"] == {"base": error}


async def test_a_bad_name_is_caught_first(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker
) -> None:
    """Not a hostname: the form says so without calling the service."""
    mock_service.get(DOMAIN_URL, status=404, json={"error": "not_found"})
    result = await _open(hass, setup_entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"domain": "my home"}
    )
    assert result["errors"] == {"domain": "invalid_domain"}
    assert not [c for c in mock_service.mock_calls if c[0] == "PUT"]


async def test_check_now_waits_for_the_answer(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker
) -> None:
    """Check now asks the service, polls, and shows where it got to."""
    mock_service.get(DOMAIN_URL, json=_domain("verifying"))
    mock_service.post(f"{DOMAIN_URL}/check", status=202, json=_domain("verifying"))
    result = await _open(hass, setup_entry)
    assert result["step_id"] == "domain_status"

    mock_service.clear_requests()
    mock_service.post(f"{DOMAIN_URL}/check", status=202, json=_domain("verifying"))
    mock_service.get(DOMAIN_URL, json=_domain("issuing"))
    with patch("custom_components.quicharc.custom_domain.CHECK_POLL", 0.01):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "domain_check"}
        )
        if result["type"] is FlowResultType.SHOW_PROGRESS:
            await hass.async_block_till_done()
            result = await hass.config_entries.options.async_configure(
                result["flow_id"]
            )
    assert result["type"] is FlowResultType.MENU
    assert result["description_placeholders"]["state"] == "Getting a certificate"
    assert [c for c in mock_service.mock_calls if c[0] == "POST"]


async def test_active_domain_becomes_the_web_address(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker
) -> None:
    """Active: the sensor and external URL use it; broken: back, with a repair."""
    runtime = setup_entry.runtime_data
    await _web_on(hass, mock_service)
    assert hass.config.external_url == QUICHARC_URL

    _answer_grant(mock_service, _domain("active"))
    await runtime.async_refresh_config()
    await hass.async_block_till_done()
    assert hass.states.get(WEB_URL_SENSOR).state == f"https://{NAME}"
    assert hass.config.external_url == f"https://{NAME}"
    attributes = hass.states.get(WEB_URL_SENSOR).attributes
    assert attributes["custom_domain"] == NAME
    assert attributes["custom_domain_state"] == "active"
    assert attributes["webhook_url"] == f"https://{NAME}/api/webhook/"
    assert _issue(hass) is None

    # The CNAME is removed: the service stops serving it.
    _answer_grant(mock_service, _domain("error", "cname_lost"))
    await runtime.async_refresh_config()
    await hass.async_block_till_done()
    assert hass.states.get(WEB_URL_SENSOR).state == QUICHARC_URL
    assert hass.config.external_url == QUICHARC_URL
    issue = _issue(hass)
    assert issue is not None
    assert issue.translation_placeholders["fallback"] == QUICHARC_URL
    assert "has disappeared" in issue.translation_placeholders["reason"]
    diagnostics = await async_get_config_entry_diagnostics(hass, setup_entry)
    assert diagnostics["service"]["web"]["custom_domain"]["error_code"] == "cname_lost"

    # Fixed: active again, the repair goes.
    _answer_grant(mock_service, _domain("active"))
    await runtime.async_refresh_config()
    await hass.async_block_till_done()
    assert hass.config.external_url == f"https://{NAME}"
    assert _issue(hass) is None


async def test_removing_the_domain_falls_back(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker
) -> None:
    """Stop using it: DELETE, and web access is on the QuicHarc address again."""
    runtime = setup_entry.runtime_data
    await _web_on(hass, mock_service)
    _answer_grant(mock_service, _domain("active"))
    await runtime.async_refresh_config()
    await hass.async_block_till_done()
    assert hass.config.external_url == f"https://{NAME}"

    mock_service.clear_requests()
    mock_service.get(DOMAIN_URL, json=_domain("active"))
    mock_service.delete(DOMAIN_URL, status=204)
    result = await _open(hass, setup_entry)
    assert result["step_id"] == "domain_active"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "domain_remove"}
    )
    assert result["step_id"] == "domain_remove"
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert [c for c in mock_service.mock_calls if c[0] == "DELETE"]
    assert runtime.custom_domain is None
    assert hass.states.get(WEB_URL_SENSOR).state == QUICHARC_URL
    assert hass.config.external_url == QUICHARC_URL


async def test_a_grant_without_a_domain_field_changes_nothing(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker
) -> None:
    """Older services send no domain: no repair, the QuicHarc address."""
    await _web_on(hass, mock_service)
    assert setup_entry.runtime_data.custom_domain is None
    assert hass.states.get(WEB_URL_SENSOR).state == QUICHARC_URL
    assert _issue(hass) is None


async def test_the_domain_is_polled_until_active(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker
) -> None:
    """Grants are hours apart: a poll switches to the domain once it's active."""
    from datetime import timedelta

    from homeassistant.util import dt as dt_util

    from .harness import async_fire_time_changed

    runtime = setup_entry.runtime_data
    await _web_on(hass, mock_service)
    _answer_grant(mock_service, _domain("verifying"))
    await runtime.async_refresh_config()
    await hass.async_block_till_done()
    assert hass.config.external_url == QUICHARC_URL

    mock_service.get(DOMAIN_URL, json=_domain("active"))
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=121))
    await hass.async_block_till_done()
    assert hass.config.external_url == f"https://{NAME}"
    assert hass.states.get(WEB_URL_SENSOR).state == f"https://{NAME}"

    # Active: checked every 15 minutes; the CNAME goes, the repair comes.
    mock_service.clear_requests()
    mock_service.get(DOMAIN_URL, json=_domain("error", "cname_lost"))
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=1000))
    await hass.async_block_till_done()
    assert hass.config.external_url == QUICHARC_URL
    assert _issue(hass) is not None


async def test_check_now_on_an_active_domain_waits_for_the_result(
    hass: HomeAssistant, setup_entry, mock_service: AiohttpClientMocker
) -> None:
    """The service checks in the background: show that check, not the last one.

    Field-tested 2026-12-06: with the CNAME gone, Check now answered the
    previous check's "active" at once, and the result came seconds later.
    """
    mock_service.get(DOMAIN_URL, json=_domain("active"))
    result = await _open(hass, setup_entry)
    assert result["step_id"] == "domain_active"

    fresh = {**_domain("error", "cname_wrong"), "checked_at": "2099-01-01T00:00:00Z"}
    mock_service.clear_requests()
    mock_service.post(f"{DOMAIN_URL}/check", status=202, json=_domain("active"))
    mock_service.get(DOMAIN_URL, json=fresh)
    with patch("custom_components.quicharc.custom_domain.CHECK_POLL", 0.01):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "domain_check"}
        )
        if result["type"] is FlowResultType.SHOW_PROGRESS:
            await hass.async_block_till_done()
            result = await hass.config_entries.options.async_configure(
                result["flow_id"]
            )
    assert result["step_id"] == "domain_status"
    assert result["description_placeholders"]["state"] == "Not working"
    assert _issue(hass) is not None
